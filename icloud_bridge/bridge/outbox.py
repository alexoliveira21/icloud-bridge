"""Email that Claude wrote and that waits for the owner.

- `add` is all that Claude can reach. It stores a mail in memory and sends nothing.
- A stored mail never changes. A new version is a new mail with a new id, so what was shown is what goes out.
- `send` is called from one place: the approval page, for a browser the owner trusted with a one-time code.
"""

import asyncio
import datetime as dt
import email.policy
import email.utils
import hashlib
import hmac
import logging
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from email.message import EmailMessage

import anyio.to_thread
import idna

from . import BridgeError
from .config import Settings
from .mail import Mail
from .oauth import Pairing
from .smtp import Sender, Unclear
from .store import Store, digest

log = logging.getLogger("bridge.outbox")

KEEP_SECONDS = 86400
MAX_WAITING = 20
MAX_RECIPIENTS = 20
MAX_SUBJECT = 250
MAX_BODY = 50_000
TRUST_SECONDS = 90 * 86400
MAX_BROWSERS = 10
# Apple does not say whether it files a copy of mail sent this way, so look first and add one only if there is none.
SENT_COPY_WAITS = (3, 6)

LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
DOMAIN = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
POLICY = email.policy.SMTP.clone(cte_type="7bit")


def clean_address(text: str) -> str:
    """One bare address in the plain ASCII form that travels, or an error."""
    local, at, domain = text.strip().rpartition("@")
    try:
        domain = domain.lower() if domain.isascii() else idna.encode(domain.lower()).decode()
    except idna.IDNAError:
        domain = ""
    if not at or len(local) > 64 or len(domain) > 253 or not LOCAL.fullmatch(local) or not DOMAIN.fullmatch(domain):
        raise BridgeError(f"{text[:100]!r} is not a plain email address. Give addresses alone, like sam@example.com, without names.")
    return f"{local}@{domain}"


def real_domain(address: str) -> str | None:
    """How a mail program may show the domain, if it holds letters beyond a-z. Those can imitate another name."""
    domain = address.rpartition("@")[2]
    if "xn--" not in domain:
        return None
    try:
        return idna.decode(domain)
    except idna.IDNAError:
        return "letters that cannot be shown"


def _clean_text(text: str, what: str, allowed: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") and c not in allowed for c in text):
        raise BridgeError(f"The {what} holds line breaks or control characters that do not belong there.")
    return text


@dataclass
class Draft:
    sender: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    reply: dict[str, str] | None = None  # message_id, references, from, subject
    id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    created: float = field(default_factory=time.time)
    # waiting, working, sent, saved, declined, replaced, unclear
    state: str = "waiting"
    problem: str | None = None
    note: str | None = None
    message_id: str = ""

    def __post_init__(self) -> None:
        self.message_id = f"<{secrets.token_hex(16)}@{self.sender.rpartition('@')[2]}>"

    def finish(self, state: str) -> None:
        self.state, self.problem, self.body = state, None, ""  # the text is kept no longer than needed

    def message(self) -> bytes:
        m = EmailMessage(policy=POLICY)
        m["From"] = self.sender
        m["To"] = ", ".join(self.to)
        if self.cc:
            m["Cc"] = ", ".join(self.cc)
        m["Subject"] = self.subject
        m["Date"] = email.utils.format_datetime(dt.datetime.now(dt.UTC))
        m["Message-ID"] = self.message_id
        if self.reply:
            m["In-Reply-To"] = self.reply["message_id"]
            m["References"] = f"{self.reply['references']} {self.reply['message_id']}".strip()
        m.set_content(self.body, charset="utf-8")
        return m.as_bytes()


class Outbox:
    def __init__(self, settings: Settings, store: Store, mail: Mail, sender: Sender):
        self.settings = settings
        self.store = store
        self.mail = mail
        self.sender = sender
        self.pairing = Pairing()  # its codes only trust a browser; they cannot connect Claude, nor the reverse
        self.drafts: dict[str, Draft] = {}
        self.tasks: set[asyncio.Task] = set()
        store.data.setdefault("browsers", {})
        store.data.setdefault("sent", [])

    # What Claude can reach

    async def add(self, to: list[str], subject: str, body: str, cc: list[str] | None = None,
                  reply_to: str | None = None, replaces: str | None = None) -> Draft:
        if problem := self.settings.problem:
            raise BridgeError(problem)
        try:
            sender = clean_address(self.settings.mail_address)
        except BridgeError:
            raise BridgeError("The owner needs to put their full iCloud address in the iCloud Mail address setting.") from None
        everyone = list(dict.fromkeys(clean_address(a) for a in to))
        others = [a for a in dict.fromkeys(clean_address(a) for a in cc or []) if a not in everyone]
        if not everyone:
            raise BridgeError("Give at least one address in `to`.")
        if len(everyone) + len(others) > MAX_RECIPIENTS:
            raise BridgeError(f"One mail can go to {MAX_RECIPIENTS} addresses at most.")
        subject, body = _clean_text(subject, "subject", "").strip(), _clean_text(body, "text", "\n\t").rstrip()
        if re.search(r"=\?.*\?=", subject):  # mail programs would turn this into other words than the page showed
            raise BridgeError("The subject cannot hold =?...?= codes. Write it as plain text.")
        if not body or not subject:
            raise BridgeError("A mail needs a subject and a text.")
        if len(subject) > MAX_SUBJECT or len(body) > MAX_BODY:
            raise BridgeError(f"The subject can have {MAX_SUBJECT} characters at most, and the text {MAX_BODY}.")
        reply = await anyio.to_thread.run_sync(self.mail.thread, reply_to) if reply_to else None
        # Nothing below waits, so no approval can slip in between.
        waiting = self.waiting()
        old = None
        if replaces:
            old = self.get(replaces)
            if not old or old.state != "waiting":
                raise BridgeError("The mail to replace is no longer waiting. Check it with written_email_status.")
        elif len(waiting) >= MAX_WAITING:
            raise BridgeError(f"{MAX_WAITING} mails are already waiting for the owner. They need to decide on some first.")
        draft = Draft(sender, tuple(everyone), tuple(others), subject, body, reply)
        if old:
            old.finish("replaced")
        self.drafts[draft.id] = draft
        log.info("A mail is waiting for approval.")
        return draft

    def _tidy(self) -> None:
        limit = time.time() - KEEP_SECONDS
        self.drafts = {k: d for k, d in self.drafts.items() if d.created > limit or d.state == "working"}

    def all(self) -> list[Draft]:
        self._tidy()
        return sorted(self.drafts.values(), key=lambda d: d.created, reverse=True)

    def get(self, draft_id: str) -> Draft | None:
        self._tidy()
        return self.drafts.get(draft_id)

    def waiting(self) -> list[Draft]:
        return [d for d in self.all() if d.state == "waiting"]

    # What only the approval page calls. Each checks and changes the state in one step, so a second press does nothing.

    def decline(self, draft: Draft) -> None:
        if draft.state == "waiting":
            draft.finish("declined")

    def save(self, draft: Draft) -> None:
        if draft.state == "waiting":
            self._start(draft, self._save(draft))

    def sent_today(self) -> int:
        limit = time.time() - 86400
        self.store.data["sent"] = [t for t in self.store.data["sent"] if t > limit]
        return len(self.store.data["sent"])

    def send(self, draft: Draft) -> None:
        if draft.state != "waiting":
            return
        if self.sent_today() >= self.settings.daily_send_limit:
            draft.problem = f"The limit of {self.settings.daily_send_limit} mails in 24 hours is reached. Try again later."
            return
        stamp = time.time()
        self.store.data["sent"].append(stamp)  # counted first, so a crash cannot get around the limit
        self.store.save()
        self._start(draft, self._send(draft, stamp))

    def _start(self, draft: Draft, work) -> None:
        # Its own task: closing the page or a slow line must not cut a send in half.
        draft.state, draft.problem = "working", None
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _send(self, draft: Draft, stamp: float) -> None:
        try:
            message = draft.message()
            await anyio.to_thread.run_sync(self.sender.send, draft.sender, [*draft.to, *draft.cc], message)
        except Unclear as exc:
            draft.finish("unclear")
            draft.problem = str(exc)
            log.warning("It is unclear whether an approved mail was sent.")
            return
        except BridgeError as exc:
            draft.state, draft.problem = "waiting", str(exc)
            if stamp in self.store.data["sent"]:
                self.store.data["sent"].remove(stamp)
                self.store.save()
            log.warning("An approved mail was not sent.")
            return
        except Exception as exc:
            draft.finish("unclear")
            draft.problem = "Something went wrong while sending."
            log.error("Sending failed: %s", type(exc).__name__)
            return
        draft.finish("sent")
        log.info("An approved mail was sent.")
        try:
            for wait in SENT_COPY_WAITS:
                await asyncio.sleep(wait)
                if await anyio.to_thread.run_sync(self.mail.in_sent, draft.message_id):
                    log.info("Apple filed the sent copy itself.")
                    return
            await anyio.to_thread.run_sync(self.mail.append, "sent", message)
            log.info("The sent copy was added to the sent folder.")
        except Exception as exc:
            draft.note = "It was sent, but the copy in your sent folder may be missing."
            log.warning("The sent copy could not be checked or added: %s", type(exc).__name__)

    async def _save(self, draft: Draft) -> None:
        try:
            await anyio.to_thread.run_sync(self.mail.append, "drafts", draft.message())
            draft.finish("saved")
        except BridgeError as exc:
            draft.state, draft.problem = "waiting", str(exc)
        except Exception as exc:
            draft.state, draft.problem = "waiting", "Something went wrong while saving the draft."
            log.error("Saving a draft failed: %s", type(exc).__name__)

    async def settle(self) -> None:
        """Before the app stops, give a send that has begun a little time to end."""
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=6)

    # Trusted browsers

    @property
    def browsers(self) -> dict[str, dict]:
        now = time.time()
        found = self.store.data["browsers"]
        for key in [k for k, b in found.items() if b["exp"] <= now]:
            del found[key]
        return found

    def trust(self, typed: str) -> str | None:
        """Trade the right one-time code for a browser's secret. Only its hash is kept."""
        if not self.pairing.redeem(typed):
            return None
        secret, now, found = secrets.token_urlsafe(32), int(time.time()), self.browsers
        while len(found) >= MAX_BROWSERS:
            del found[min(found, key=lambda k: found[k]["created"])]
        found[digest(secret)] = {"created": now, "exp": now + TRUST_SECONDS}
        self.store.save()
        return secret

    def trusts(self, secret: str | None) -> bool:
        return bool(secret) and digest(secret) in self.browsers

    def untrust(self, start: str) -> None:
        for key in [k for k in self.browsers if start and k.startswith(start)]:
            del self.browsers[key]
            self.store.save()
            log.info("A browser is no longer trusted.")

    def form_key(self, secret: str, draft: Draft) -> str:
        """Ties a page's buttons to one browser and one mail, so no other site can press them."""
        return hmac.new(self.store.key, f"approve:{digest(secret)}:{draft.id}".encode(), hashlib.sha256).hexdigest()
