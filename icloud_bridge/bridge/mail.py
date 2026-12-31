"""iCloud Mail over IMAP.

Folders are opened with EXAMINE and messages are fetched with BODY.PEEK, so looking never marks mail as read
and nothing here can send, move or delete it. The one thing that writes is `append`, which puts a mail the owner
decided about into their drafts or sent folder.
"""

import base64
import binascii
import datetime as dt
import email
import email.header
import email.parser
import email.policy
import email.utils
import html
import imaplib
import logging
import re
import ssl
import threading
import time
from email.message import Message
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from . import BridgeError
from .config import Settings

log = logging.getLogger("bridge.mail")

HOST = "imap.mail.me.com"
PORT = 993
APPLE_DOMAINS = ("icloud.com", "me.com", "mac.com")
SUMMARY_HEADERS = "FROM TO CC SUBJECT DATE CONTENT-TYPE CONTENT-TRANSFER-ENCODING"
PREVIEW_BYTES = 6000
LONG_PREVIEW_BYTES = 64_000  # for mail whose styling fills the first part
PREVIEW_ENOUGH = 40
WHOLE_MESSAGE_LIMIT = 4_000_000
LOGIN_COOLDOWN = 600
MESSAGE_ID = re.compile(r"<[!-;=?-~]{3,250}>")
OWN_FOLDERS = {  # what append may write to: the flag that marks the folder, then the names it usually has
    "drafts": ("\\drafts", ("drafts",)),
    "sent": ("\\sent", ("sent messages", "sent")),
}
SKIPPED_BY_ALL = ("trash", "deleted messages", "junk", "spam", "drafts")

imaplib._MAXLINE = 10_000_000  # long search results come back on one line


# Folder names travel in IMAP's modified UTF-7.
def _utf7_encode(text: str) -> str:
    def chunk(match: re.Match) -> str:
        if match[0] == "&":
            return "&-"
        return "&" + base64.b64encode(match[0].encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-"

    return re.sub(r"&|[^\x20-\x7e]+", chunk, text)


def _utf7_decode(text: str) -> str:
    def chunk(match: re.Match) -> str:
        if not match[1]:
            return "&"
        data = match[1].replace(",", "/")
        try:
            return base64.b64decode(data + "=" * (-len(data) % 4)).decode("utf-16-be")
        except (binascii.Error, UnicodeDecodeError):
            return match[0]

    return re.sub(r"&([^-]*)-", chunk, text)


def _quote(text: str) -> str:
    if re.search(r"[\r\n\0]", text):
        raise BridgeError("Search words cannot contain line breaks.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class _Text(HTMLParser):
    """HTML to plain text, leaving out what a reader would not see."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
    BLOCK = {"p", "div", "tr", "table", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section"}
    UNSEEN = {"script", "style", "head", "title", "template", "noscript"}
    HIDDEN = re.compile(
        r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])|opacity\s*:\s*0(?![.\d]*[1-9])", re.I
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[dict[str, str]] = []
        self.stack: list[tuple[str, bool]] = []
        self.link: dict[str, str] | None = None

    @property
    def hidden(self) -> bool:
        return bool(self.stack) and self.stack[-1][1]

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.out.append("\n")
        if tag in self.VOID:
            return
        a = dict(attrs)
        if tag in self.BLOCK:
            self.out.append("\n")
        unseen = tag in self.UNSEEN or "hidden" in a or bool(self.HIDDEN.search(a.get("style") or ""))
        self.stack.append((tag, self.hidden or unseen))
        if tag == "a" and not self.hidden and (a.get("href") or "").startswith(("http://", "https://")):
            self.link = {"text": "", "url": a["href"]}
            self.links.append(self.link)

    def handle_endtag(self, tag):
        if tag == "a":
            self.link = None
        if tag in self.BLOCK or tag == "td":
            self.out.append("\n" if tag in self.BLOCK else " ")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not self.hidden:
            data = re.sub(r"\s+", " ", data)
            self.out.append(data)
            if self.link:
                self.link["text"] = (self.link["text"] + data)[:200]


def tidy(text: str) -> str:
    """Drop invisible characters, which can hide text from a person, and squeeze blank space."""
    text = re.sub(r"[\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\u00ad\u034f\U000e0000-\U000e007f]", "", text)
    text = "".join(c for c in text.replace("\r\n", "\n").replace("\r", "\n") if c in "\n\t" or ord(c) >= 32)
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse(raw: bytes) -> Message:
    """A message split into its parts, also when its sender was careless about the rules.

    This uses the older parser on purpose: the newer one gives up on part separators such as ----=_1/2 when the sender
    left out the quotes, and then the whole mail looks empty.
    """
    message = email.message_from_bytes(raw, policy=email.policy.compat32)
    if not message.is_multipart():
        # Parts, but no usable word on what separates them. The first line shows it.
        body = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[-1]
        if m := re.match(rb"\s*--([^\r\n]{1,70})\r?\nContent-[A-Za-z-]+:", body):
            mark = m[1].rstrip().replace(b"\\", b"\\\\").replace(b'"', b'\\"')
            again = b'Content-Type: multipart/mixed; boundary="' + mark + b'"\r\n\r\n' + body.lstrip()
            message = email.message_from_bytes(again, policy=email.policy.compat32)
    return message


def _decode(part: Message) -> str:
    data = part.get_payload(decode=True) or b""
    for charset in (part.get_content_charset() or "utf-8", "utf-8"):
        try:
            return data.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8" if data.isascii() else "latin-1", "replace")


def _from_html(text: str) -> tuple[str, list[dict[str, str]]]:
    parser = _Text()
    parser.feed(text)
    parser.close()
    return "".join(parser.out), parser.links


LOOKS_LIKE_HTML = re.compile(r"\s*<(!doctype|html|head|body|style|table|div|meta|center)\b", re.I)
LEADING_CSS = re.compile(r"\s*(?:@[a-z-]+[^{}<>]{0,300}\{(?:[^{}]{0,300}\{[^{}]*\})*\s*\}|[^{}<>\n]{1,300}\{\s{0,20}[a-z-]{1,40}\s?:[^{}]{0,5000}(?:\}|\Z))", re.I)


def _from_plain(text: str) -> tuple[str, list[dict[str, str]]]:
    """Some senders fill the plain version with leftovers of the HTML one."""
    if LOOKS_LIKE_HTML.match(text):
        return _from_html(text)
    while m := LEADING_CSS.match(text):
        text = text[m.end() :]
    return html.unescape(text), []


def _filename(part: Message) -> str | None:
    name = part.get_filename()
    if name and "=?" in name:
        try:
            name = str(email.header.make_header(email.header.decode_header(name)))
        except (ValueError, LookupError):
            pass
    return name


def extract(message: Message) -> tuple[str, list[dict[str, str]], list[dict]]:
    """The readable text, its links, and the attachments' names."""
    plain: list[str] = []
    rich: list[str] = []
    links: list[dict[str, str]] = []
    files: list[dict] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        name = _filename(part)
        if part.get_content_disposition() == "attachment" or (name and not kind.startswith("text/")):
            size = len(part.get_payload(decode=True) or b"")
            files.append({"name": tidy(str(name or "unnamed"))[:200], "type": kind, "bytes": size})
        elif kind == "text/plain":
            text, found = _from_plain(_decode(part))
            plain.append(text)
            links += found
        elif kind == "text/html":
            text, found = _from_html(_decode(part))
            rich.append(text)
            links += found
    body = tidy("\n\n".join(plain))
    if len(body) < PREVIEW_ENOUGH and rich:  # some senders leave the plain version empty or as a stub
        body = tidy("\n\n".join(rich)) or body
    return body, links, files


def _header(message: Message, name: str) -> str:
    try:
        return tidy(str(message.get(name) or "")).replace("\n", " ")[:1000]
    except Exception:  # the parser can fail on badly broken headers, and one bad mail must not hide the rest
        return ""


class Mail:
    def __init__(self, settings: Settings, host: str = HOST, port: int = PORT, context: ssl.SSLContext | None = None):
        self.settings = settings
        self.host, self.port = host, port
        self.context = context or ssl.create_default_context()
        self.lock = threading.Lock()
        self.conn: imaplib.IMAP4_SSL | None = None
        self.username: str | None = None
        self.refused_until = 0.0

    @property
    def zone(self) -> ZoneInfo:
        return self.settings.zone

    # Connection

    def _usernames(self) -> list[str]:
        if self.username:
            return [self.username]
        full = self.settings.mail_username or self.settings.apple_id
        name, _, domain = full.partition("@")
        # Apple says to try the name alone first, and the whole address if that fails.
        return [name, full] if domain.lower() in APPLE_DOMAINS else [full]

    def _login(self) -> imaplib.IMAP4_SSL:
        if problem := self.settings.problem:
            raise BridgeError(problem)
        if time.monotonic() < self.refused_until:
            raise BridgeError("Apple refused the mail sign-in a few minutes ago. Check the app-specific password.")
        for username in self._usernames():
            conn = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=self.context, timeout=30)
            try:
                conn.login(username, self.settings.app_password)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                conn.shutdown()
                continue
            self.username = username
            return conn
        # Wait before trying again, so a wrong password cannot get the account locked.
        self.refused_until = time.monotonic() + LOGIN_COOLDOWN
        raise BridgeError(
            "Apple refused the mail sign-in. Check the Apple Account email and the app-specific password. If your "
            "iCloud Mail address differs from your Apple Account email, fill in the mail address setting too."
        )

    def _drop(self) -> None:
        conn, self.conn = self.conn, None
        if conn:
            try:
                conn.shutdown()
            except OSError:
                pass

    def _run(self, work):
        """Run `work(conn)` on the shared connection, reconnecting once if it had gone stale."""
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.conn is None:
                        self.conn = self._login()
                        attempt = 2
                    return work(self.conn)
                except (imaplib.IMAP4.abort, OSError) as exc:
                    self._drop()
                    if attempt == 2:
                        raise BridgeError("iCloud Mail could not be reached just now. Try again shortly.") from exc
                except imaplib.IMAP4.error as exc:
                    self._drop()
                    raise BridgeError("iCloud Mail did not accept that request.") from exc

    @staticmethod
    def _ok(reply):
        status, data = reply
        if status != "OK":
            raise BridgeError("iCloud Mail did not accept that request.")
        return data

    # Folders

    def _folder_names(self, conn) -> list[str]:
        return [name for _, name in self._folder_list(conn)]

    def _folder_list(self, conn) -> list[tuple[str, str]]:
        names = []
        for line in self._ok(conn.list()):
            if isinstance(line, tuple):  # a name sent as a literal
                flags, name = line[0].decode("ascii", "replace"), line[1].decode("ascii", "replace")
            elif line and (m := re.match(rb'(\([^)]*\)) (?:"(?:\\.|[^"])*"|NIL) (.+)$', line)):
                flags, name = m[1].decode("ascii", "replace"), m[2].decode("ascii", "replace")
                if name.startswith('"'):
                    name = re.sub(r"\\(.)", r"\1", name[1:-1])
            else:
                continue
            if "\\noselect" not in flags.lower():
                names.append((flags.lower(), _utf7_decode(name)))
        return names

    def _open(self, conn, folder: str) -> tuple[str, int]:
        match = next((n for n in self._folder_names(conn) if n.lower() == folder.lower()), None)
        if match is None:
            raise BridgeError(f"There is no mail folder called {folder!r}. Use list_mail_folders to see them.")
        self._ok(conn.select(_quote(_utf7_encode(match)), readonly=True))
        validity = conn.response("UIDVALIDITY")[1]
        return match, int(validity[0]) if validity and validity[0] else 0

    def folders(self) -> list[dict]:
        def work(conn):
            result = []
            for name in self._folder_names(conn):
                status, data = conn.status(_quote(_utf7_encode(name)), "(MESSAGES UNSEEN)")
                counts = dict(re.findall(rb"(MESSAGES|UNSEEN) (\d+)", data[0] or b"")) if status == "OK" else {}
                result.append(
                    {
                        "folder": name,
                        "messages": int(counts.get(b"MESSAGES", 0)),
                        "unread": int(counts.get(b"UNSEEN", 0)),
                    }
                )
            return result

        return self._run(work)

    # Search

    @staticmethod
    def _criteria(words: dict[str, str | None], since, before, unread, flagged) -> tuple[list[str], str | None]:
        """IMAP search terms, plus one value that must travel as a UTF-8 literal, if any."""
        terms: list[str] = []
        literal = None
        for key, value in words.items():
            if not value:
                continue
            if value.isascii():
                terms += [key, _quote(value)]
            elif literal is None:
                literal = (key, value)
            else:
                raise BridgeError("Use accents or non-English letters in one search field at a time.")
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        for key, day in (("SINCE", since), ("BEFORE", before)):
            if day:
                terms += [key, f"{day.day}-{months[day.month - 1]}-{day.year}"]
        if unread:
            terms.append("UNSEEN")
        if flagged:
            terms.append("FLAGGED")
        if literal:
            terms.append(literal[0])  # must come last: the literal follows it
        return terms or ["ALL"], literal[1] if literal else None

    def _find(self, conn, terms: list[str], literal: str | None) -> list[int]:
        if literal is not None:
            conn.literal = literal.encode()
            data = self._ok(conn.uid("SEARCH", "CHARSET", "UTF-8", *terms))
        else:
            data = self._ok(conn.uid("SEARCH", *terms))
        return sorted((int(n) for n in (data[0] or b"").split()), reverse=True)

    def search(
        self,
        folder: str = "INBOX",
        *,
        text: str | None = None,
        sender: str | None = None,
        to: str | None = None,
        subject: str | None = None,
        since: dt.date | None = None,
        before: dt.date | None = None,
        unread: bool = False,
        flagged: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        words = {"FROM": sender, "TO": to, "SUBJECT": subject, "TEXT": text}
        terms, literal = self._criteria(words, since, before, unread, flagged)

        def work(conn):
            if folder.lower() == "all":
                names = [n for n in self._folder_names(conn) if n.lower() not in SKIPPED_BY_ALL]
            else:
                names = [folder]
            total, items = 0, []
            for name in names:
                name, validity = self._open(conn, name)
                uids = self._find(conn, terms, literal)
                total += len(uids)
                items += self._summaries(conn, name, validity, uids[: offset + limit])
            items.sort(key=lambda item: item.pop("_when"), reverse=True)
            return total, items[offset : offset + limit]

        total, items = self._run(work)
        result = {"total_matches": total, "mail": items}
        if offset + len(items) < total and items:
            result["next_offset"] = offset + len(items)
        return result

    def _when(self, internal: bytes) -> dt.datetime:
        m = re.search(rb'INTERNALDATE "([^"]+)"', internal)
        parsed = email.utils.parsedate_to_datetime(re.sub(r"^\s*(\d+)-(\w+)-(\d+)", r"\1 \2 \3", m[1].decode())) if m else None
        return (parsed or dt.datetime(1970, 1, 1, tzinfo=dt.UTC)).astimezone(self.zone)

    def _summaries(self, conn, folder: str, validity: int, uids: list[int]) -> list[dict]:
        if not uids:
            return []
        found = self._fetch_starts(conn, uids, PREVIEW_BYTES)
        # Heavy styling can fill the first part. Only those mails are worth a longer look.
        short = [uid for uid, (_, _, text) in found.items() if len(text) < PREVIEW_ENOUGH]
        if short:
            found |= self._fetch_starts(conn, short, LONG_PREVIEW_BYTES)
        items = []
        for uid, (info, message, preview) in found.items():
            when = self._when(info)
            flags = (re.search(rb"FLAGS \(([^)]*)\)", info) or [b"", b""])[1].lower()
            items.append(
                {
                    "id": f"{validity}.{uid}.{base64.urlsafe_b64encode(folder.encode()).decode().rstrip('=')}",
                    "folder": folder,
                    "from": _header(message, "From"),
                    "to": _header(message, "To")[:300],
                    "subject": _header(message, "Subject"),
                    "received": when.isoformat(timespec="minutes"),
                    "unread": b"\\seen" not in flags,
                    "flagged": b"\\flagged" in flags,
                    "preview": " ".join(preview.split())[:240],
                    "_when": when,
                }
            )
        return items

    def _fetch_starts(self, conn, uids: list[int], size: int) -> dict[int, tuple[bytes, Message, str]]:
        """For each mail: its status line, its headers, and the text in its first `size` bytes."""
        numbers = ",".join(map(str, uids))
        query = f"UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({SUMMARY_HEADERS})]"
        try:
            data = self._ok(conn.uid("FETCH", numbers, f"({query} BODY.PEEK[TEXT]<0.{size}>)"))
        except imaplib.IMAP4.abort:
            raise
        except (BridgeError, imaplib.IMAP4.error):  # no partial reads here: do without previews
            data = self._ok(conn.uid("FETCH", numbers, f"({query})"))
        result = {}
        for info, head, body in _replies(data):
            uid = re.search(rb"UID (\d+)", info)
            if not uid:
                continue
            head = head.rstrip(b"\r\n") + b"\r\n\r\n"
            try:
                text = extract(parse(head + body))[0]
            except Exception:  # one badly broken mail must not hide the rest
                text = ""
            result[int(uid[1])] = (info, email.message_from_bytes(head, policy=email.policy.default), text)
        return result

    # Read

    def _open_mail(self, conn, mail_id: str) -> tuple[str, int]:
        """Open the folder that a mail id from search belongs to."""
        try:
            validity, uid, folder = mail_id.split(".", 2)
            folder = base64.urlsafe_b64decode(folder + "=" * (-len(folder) % 4)).decode()
            validity, uid = int(validity), int(uid)
        except ValueError as exc:
            raise BridgeError("That is not a mail id. Use an id from search_mail.") from exc
        name, now = self._open(conn, folder)
        if now != validity:
            raise BridgeError("That mail id is out of date. Search again.")
        return name, uid

    def read(self, mail_id: str, offset: int = 0, max_chars: int = 20_000, links: bool = False) -> dict:
        def work(conn):
            name, uid = self._open_mail(conn, mail_id)
            data = self._ok(conn.uid("FETCH", str(uid), "(UID FLAGS INTERNALDATE RFC822.SIZE)"))
            info = next((x if isinstance(x, bytes) else x[0] for x in data if x), None)
            if not info:
                raise BridgeError("That mail is no longer in this folder. Search again.")
            size = int((re.search(rb"RFC822\.SIZE (\d+)", info) or [0, 0])[1])
            # A Pi has little memory. The text comes first in a message, so its start is enough.
            section = "BODY.PEEK[]" if size <= WHOLE_MESSAGE_LIMIT else f"BODY.PEEK[]<0.{WHOLE_MESSAGE_LIMIT // 2}>"
            data = self._ok(conn.uid("FETCH", str(uid), f"(UID {section})"))
            raw = next((x[1] for x in data if isinstance(x, tuple)), b"")
            return name, info, size, raw

        name, info, size, raw = self._run(work)
        message = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(raw)
        body, found, files = extract(parse(raw))
        flags = (re.search(rb"FLAGS \(([^)]*)\)", info) or [b"", b""])[1].lower()
        offset, max_chars = max(0, offset), max(500, min(max_chars, 50_000))
        result = {
            "id": mail_id,
            "folder": name,
            **{key.lower().replace("-", "_"): _header(message, key) for key in ("From", "Reply-To", "To", "Cc", "Subject")},
            "received": self._when(info).isoformat(timespec="minutes"),
            "unread": b"\\seen" not in flags,
            "attachments": files,
            "text": body[offset : offset + max_chars],
        }
        if offset + max_chars < len(body):
            result["next_offset"] = offset + max_chars
        if size > WHOLE_MESSAGE_LIMIT:
            result["incomplete"] = "This mail is very large, so only its start was read. Some attachments may be missing."
        if links:
            result["links"] = found[:100]
        return result

    # Writing: called only once the owner has decided about a mail, except `thread`, which reads

    def thread(self, mail_id: str) -> dict[str, str]:
        """What a reply needs so that mail programs show it under the mail it answers."""

        def work(conn):
            _, uid = self._open_mail(conn, mail_id)
            fields = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES FROM SUBJECT)]"
            return self._ok(conn.uid("FETCH", str(uid), f"(UID {fields})"))

        raw = next((x[1] for x in self._run(work) if isinstance(x, tuple)), b"")
        old = email.message_from_bytes(raw, policy=email.policy.compat32)  # ids as written, without interpretation
        ids = {k: MESSAGE_ID.findall(str(old.get(k) or "")) for k in ("Message-ID", "References")}
        if not ids["Message-ID"]:
            raise BridgeError("That mail has no usable id, so a reply cannot be tied to it. Write it without reply_to_id.")
        shown = email.message_from_bytes(raw, policy=email.policy.default)
        return {
            "message_id": ids["Message-ID"][0],
            "references": " ".join(ids["References"][-10:]),
            "from": _header(shown, "From"),
            "subject": _header(shown, "Subject"),
        }

    def _own_folder(self, conn, kind: str) -> str:
        mark, usual = OWN_FOLDERS[kind]
        found = self._folder_list(conn)
        by_name = {name.lower(): name for _, name in found}
        name = next((n for flags, n in found if mark in flags.strip("()").split()), None)
        name = name or next((by_name[n] for n in usual if n in by_name), None)
        if name is None:
            raise BridgeError(f"There is no {kind} folder in iCloud Mail.")
        return name

    def append(self, kind: str, message: bytes) -> None:
        """Put a finished mail in the "drafts" or "sent" folder."""

        def work(conn):
            conn.noop()  # finds a stale connection now, while trying again is still harmless
            folder = _quote(_utf7_encode(self._own_folder(conn, kind)))
            flags = "(\\Draft \\Seen)" if kind == "drafts" else "(\\Seen)"
            try:
                self._ok(conn.append(folder, flags, imaplib.Time2Internaldate(time.time()), message))
            except (imaplib.IMAP4.abort, OSError) as exc:  # trying again could store it twice
                self._drop()
                raise BridgeError(f"The connection broke while saving. Look in the {kind} folder first.") from exc

        self._run(work)

    def in_sent(self, message_id: str) -> bool:
        def work(conn):
            self._open(conn, self._own_folder(conn, "sent"))
            return bool(self._find(conn, ["HEADER", "MESSAGE-ID", _quote(message_id)], None))

        return self._run(work)

    def check(self) -> None:
        """Raises if iCloud Mail does not work with these settings."""
        self._run(lambda conn: self._ok(conn.noop()))


def _replies(data) -> list[tuple[bytes, bytes, bytes]]:
    """Group imaplib's flat FETCH reply into (all info text, header literal, text literal), one per message."""
    result = []
    info, parts = b"", {}
    for item in data:
        if isinstance(item, tuple):
            info += item[0]
            which = "head" if b"HEADER" in item[0].rsplit(b"BODY[", 1)[-1] else "body"
            parts[which] = item[1]
        elif item is not None:
            info += item
            if item.rstrip().endswith(b")"):
                result.append((info, parts.get("head", b""), parts.get("body", b"")))
                info, parts = b"", {}
    return result
