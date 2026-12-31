"""The approval page: the only place from which a mail can be sent.

It is on the public address, so it shows nothing at all until the browser has been trusted with a one-time code from
the Home Assistant page. Claude's own servers are turned away before they get here.
"""

import hmac
import html
import logging
import re
import unicodedata

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .outbox import TRUST_SECONDS, Draft, Outbox, real_domain

log = logging.getLogger("bridge.approve")

COOKIE = "__Host-bridge"
DRAFT_ID = re.compile(r"[A-Za-z0-9_-]{22}")

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>iCloud Bridge mail</title>{refresh}
<style>:root{{color-scheme:light dark;--line:#8884;--bad:#d1242f}}@media(prefers-color-scheme:dark){{:root{{--bad:#ff7b72}}}}
body{{font:17px/1.5 system-ui,sans-serif;max-width:36rem;margin:0 auto;padding:1rem 1.25rem 3rem}}h1{{font-size:1.4rem}}
input,button{{font:inherit;width:100%;box-sizing:border-box;padding:.8rem;border-radius:.6rem;border:1px solid var(--line)}}
button{{background:transparent;color:inherit;margin-top:.7rem}}button.go{{background:#1f6feb;color:#fff;border:0}}
input[name=code]{{letter-spacing:.2em;text-transform:uppercase;text-align:center;margin:.5rem 0}}
dt{{opacity:.75;font-size:.9rem;margin-top:.7rem}}dd{{margin:0;overflow-wrap:anywhere}}
.address{{font-family:ui-monospace,monospace;display:block}}.bad{{color:var(--bad)}}.dim{{opacity:.75;font-size:.9rem}}
.text{{white-space:break-spaces;overflow-wrap:anywhere;border:1px solid var(--line);border-radius:.6rem;padding:.9rem;margin:1rem 0}}
mark{{background:#ffd33d;color:#000;font:.8em ui-monospace,monospace;border-radius:.2rem;padding:0 .2rem}}</style>
{body}</html>"""

# Characters that show nothing, or look like a plain space, though Unicode does not list them as formatting.
BLANK = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}


def _hidden(text: str, i: int) -> bool:
    c, n = text[i], ord(text[i])
    before, after = text[i - 1 : i], text[i + 1 : i + 2]
    if n == 0xFE0F and before and (unicodedata.category(before) in ("So", "Sm", "Po") or before in "#*0123456789"):
        return False  # an ordinary emoji
    if n == 0x200D and before and after and unicodedata.category(after) == "So":
        return unicodedata.category(before) not in ("So", "Sk") and before != "\ufe0f"  # a joined emoji
    if 0xFE00 <= n <= 0xFE0F or 0xE0100 <= n <= 0xE01EF or 0x180B <= n <= 0x180F or n in BLANK:
        return True
    if c in "\n\t \u00a0\u202f":
        return False
    return unicodedata.category(c) in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs")


def reveal(text: str) -> tuple[str, int]:
    """The text as safe HTML, with a visible label in place of each hidden character, and how many there were."""
    out, count = [], 0
    for i, c in enumerate(text):
        if _hidden(text, i):
            count += 1
            out.append(f"<mark>U+{ord(c):04X} {html.escape(unicodedata.name(c, 'unnamed').lower())}</mark>")
        else:
            out.append(html.escape(c))
    return "".join(out), count


def _page(body: str, status: int = 200, refresh: bool = False) -> HTMLResponse:
    again = '<meta http-equiv="refresh" content="3">' if refresh else ""
    return HTMLResponse(PAGE.format(body=body, refresh=again), status_code=status)


def _addresses(addresses: tuple[str, ...]) -> str:
    out = ""
    for address in addresses:
        out += f'<bdi class="address">{html.escape(address)}</bdi>'
        if shown := real_domain(address):
            out += (
                f'<span class="bad">This address has letters beyond a–z. A mail program may show it as '
                f"<bdi>{html.escape(shown)}</bdi>, which can imitate another name.</span>"
            )
    return out


DONE = {
    "sent": ("Sent", "This mail was sent."),
    "saved": ("Saved to Drafts", "Nothing was sent. The mail is in your iCloud Drafts folder."),
    "declined": ("Not sent", "This mail will not be sent."),
    "replaced": ("Replaced", "Claude wrote a newer version, so this one was not sent. Open the new link."),
    "unclear": (
        "It may have been sent",
        "The line broke at the wrong moment. Look in your Sent folder, or ask the recipient, before you send it again.",
    ),
}


def _show(outbox: Outbox, secret: str, draft: Draft) -> Response:
    if draft.state == "working":
        return _page("<h1>Working on it…</h1><p>This page updates by itself.</p>", refresh=True)
    if draft.state in DONE:
        title, text = DONE[draft.state]
        note = f"<p>{html.escape(draft.note)}</p>" if draft.note else ""
        return _page(
            f'<h1>{title}</h1><p>{text}</p>{note}<dl><dt>To</dt><dd>{_addresses(draft.to + draft.cc)}</dd>'
            f'<dt>Subject</dt><dd><bdi>{reveal(draft.subject)[0]}</bdi></dd></dl><p><a href="/outbox">Other waiting mail</a></p>'
        )
    subject, odd = reveal(draft.subject)
    text, more = reveal(draft.body)
    body = "<h1>Send this email?</h1>"
    if draft.problem:
        body += f'<p class="bad">Not done: {html.escape(draft.problem)}</p>'
    if odd + more:
        body += f'<p class="bad">This mail holds {odd + more} hidden characters. They are labelled below.</p>'
    body += f"<dl><dt>From</dt><dd>{_addresses((draft.sender,))}</dd><dt>To</dt><dd>{_addresses(draft.to)}</dd>"
    if draft.cc:
        body += f"<dt>Cc</dt><dd>{_addresses(draft.cc)}</dd>"
    if draft.reply:
        about = " · ".join(reveal(draft.reply[k])[0] for k in ("from", "subject") if draft.reply[k])
        body += f"<dt>In reply to</dt><dd><bdi>{about}</bdi></dd>"
    body += f'<dt>Subject</dt><dd><b><bdi>{subject}</bdi></b></dd></dl><div class="text" dir="auto">{text}</div>'
    body += f'<form method="post"><input type="hidden" name="key" value="{outbox.form_key(secret, draft)}">'
    body += '<button class="go" name="do" value="send">Send</button><button name="do" value="save">Save to Drafts</button>'
    body += '<button name="do" value="decline">Don\'t send</button></form>'
    return _page(body + '<p class="dim">That is the whole mail. To change it, ask Claude, and you will get a new link.</p>')


def add_pages(server: MCPServer, outbox: Outbox) -> None:
    def ask_for_code(draft_id: str, note: str = "", status: int = 200) -> Response:
        return _page(
            f"""<h1>Trust this browser?</h1><p>Only browsers you trust can see and approve the emails Claude writes.</p>{note}
<form method="post" action="/trust"><input type="hidden" name="next" value="{html.escape(draft_id, quote=True)}">
<label for="code">In Home Assistant, open iCloud Bridge, press <b>Trust a browser</b>, and type the code here</label>
<input id="code" name="code" autocomplete="off" autocapitalize="characters" maxlength="12" required autofocus>
<button class="go">Trust this browser</button></form>
<p class="dim">This lasts 90 days. Do this only in your own browser, never for someone else.</p>""", status)

    def foreign(request: Request) -> bool:
        return request.headers.get("sec-fetch-site", "same-origin") != "same-origin"

    @server.custom_route("/trust", methods=["POST"])
    async def trust(request: Request) -> Response:
        data = await request.form(max_files=0, max_fields=4)
        draft_id = str(data.get("next") or "")
        draft_id = draft_id if DRAFT_ID.fullmatch(draft_id) else ""
        if foreign(request):
            return ask_for_code(draft_id, status=403)
        secret = outbox.trust(str(data.get("code") or ""))
        if not secret:
            log.warning("A wrong or expired code was entered on the approval page.")
            note = '<p class="bad">That code is not right, or it has expired. If it fails again, get a new one.</p>'
            return ask_for_code(draft_id, note, 403)
        log.info("A browser was trusted with a one-time code.")
        reply = RedirectResponse(f"/outbox/{draft_id}" if draft_id else "/outbox", 303)
        # Lax, so that the link in a chat opens the mail. Other sites still cannot post with it.
        reply.set_cookie(COOKIE, secret, max_age=TRUST_SECONDS, path="/", secure=True, httponly=True, samesite="lax")
        return reply

    @server.custom_route("/outbox", methods=["GET"])
    async def waiting(request: Request) -> Response:
        if not outbox.trusts(request.cookies.get(COOKIE)):
            return ask_for_code("")
        items = "".join(
            f'<dt>To {html.escape(", ".join(d.to + d.cc))}</dt><dd><a href="/outbox/{d.id}"><bdi>{reveal(d.subject)[0]}</bdi></a></dd>'
            for d in outbox.waiting()
        )
        return _page("<h1>Waiting mail</h1>" + (f"<dl>{items}</dl>" if items else "<p>No mail is waiting for you.</p>"))

    @server.custom_route("/outbox/{id}", methods=["GET", "POST"])
    async def one(request: Request) -> Response:
        draft_id = request.path_params["id"]
        secret = request.cookies.get(COOKIE)
        if not secret or not outbox.trusts(secret):  # says the same whether or not such a mail exists
            return ask_for_code(draft_id if DRAFT_ID.fullmatch(draft_id) else "")
        draft = outbox.get(draft_id)
        if not draft:
            return _page(
                "<h1>This mail is not waiting any more</h1><p>Mail waits for 24 hours, and a restart of the app clears "
                "it. If you had pressed Send just before a restart, look in your Sent folder.</p>", 404)
        if request.method == "GET":
            return _show(outbox, secret, draft)
        data = await request.form(max_files=0, max_fields=4)
        if foreign(request) or not hmac.compare_digest(
            str(data.get("key") or "").encode(), outbox.form_key(secret, draft).encode()
        ):
            return _page("<h1>Nothing was done</h1><p>Open the link again and use the buttons there.</p>", 403)
        action = {"send": outbox.send, "save": outbox.save, "decline": outbox.decline}.get(str(data.get("do") or ""))
        if action:
            action(draft)
        return RedirectResponse(f"/outbox/{draft.id}", 303)
