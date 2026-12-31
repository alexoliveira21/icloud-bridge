"""The page inside Home Assistant: setup steps, the one-time code, and the off switches.

Home Assistant checks the person's sign-in and passes requests on from one fixed address. Nothing else may
open this page, and Tailscale never points at it.
"""

import datetime as dt
import hmac
import html
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings
from .approve import reveal
from .oauth import Pairing
from .outbox import Outbox
from .store import Store
from .tunnel import Tunnel

log = logging.getLogger("bridge.panel")

HOME_ASSISTANT = "172.30.32.2"

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>iCloud Bridge</title>{refresh}
<style>:root{{color-scheme:light dark;--line:#8884;--go:#1f6feb;--ok:#1a7f37;--bad:#d1242f}}
@media(prefers-color-scheme:dark){{:root{{--ok:#3fb950;--bad:#ff7b72}}}}
body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:0 auto;padding:1rem;background:Canvas;color:CanvasText}}
h1{{font-size:1.35rem;margin:.5rem 0 1rem}}h2{{font-size:1.05rem;margin:0 0 .4rem}}p{{margin:.4rem 0}}
section{{border:1px solid var(--line);border-radius:.8rem;padding:1rem;margin:0 0 1rem}}
button,a.button{{font:inherit;display:block;width:100%;box-sizing:border-box;text-align:center;text-decoration:none;
padding:.75rem;border-radius:.6rem;border:1px solid var(--line);background:transparent;color:inherit;margin-top:.6rem}}
.go,a.go{{background:var(--go);color:#fff;border:0}}.ok{{color:var(--ok)}}.bad{{color:var(--bad)}}.dim{{opacity:.75;font-size:.9rem}}
input[readonly]{{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;border-radius:.5rem;border:1px solid var(--line)}}
.code{{font:700 2rem/1.3 ui-monospace,monospace;letter-spacing:.12em;text-align:center;user-select:all}}</style>
<h1>iCloud Bridge</h1>{body}
<script>document.querySelectorAll("[data-copy]").forEach(b=>b.onclick=()=>{{const i=document.getElementById(b.dataset.copy);
i.focus();i.setSelectionRange(0,i.value.length);b.textContent=document.execCommand("copy")?"Copied":"Press and hold to copy"}})</script></html>"""


@dataclass
class Health:
    """The latest check of the Apple sign-in. A None result means not checked yet."""

    mail: str | None = None
    calendar: str | None = None
    sending: str | None = None
    busy: bool = False
    fine: set[str] = field(default_factory=set)


def _ago(stamp: float) -> str:
    seconds = max(0, time.time() - stamp)
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {name}{'s' if n > 1 else ''} ago"
    return "just now"


class OnlyHomeAssistant:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and (scope.get("client") or ("", 0))[0] != HOME_ASSISTANT:
            await PlainTextResponse("Open this page from Home Assistant.\n", 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build(
    settings: Settings, store: Store, pairing: Pairing, tunnel: Tunnel, health: Health,
    recheck: Callable[[], Awaitable[None]], disconnect: Callable[[str | None], None],
    outbox: Outbox | None = None,
) -> ASGIApp:
    form_key = secrets.token_urlsafe(24)
    e = html.escape

    def button(action: str, label: str, kind: str = "", value: str = "") -> str:
        return (
            f'<form method="post" action="{action}"><input type="hidden" name="key" value="{form_key}">'
            f'<input type="hidden" name="value" value="{e(value, quote=True)}"><button class="{kind}">{label}</button></form>'
        )

    def link(url: str, label: str) -> str:
        return f'<a class="button go" href="{e(url, quote=True)}" target="_blank" rel="noopener noreferrer">{label}</a>'

    def apple() -> str:
        out = "<section><h2>1. Apple</h2>"
        if settings.problem:
            return out + f'<p class="bad">{e(settings.problem)}</p></section>'
        rows = [("mail", health.mail), ("calendar", health.calendar)] + ([("sending", health.sending)] if outbox else [])
        for name, result in rows:
            if name in health.fine:
                out += f'<p class="ok">✓ {name.capitalize()} works{e(": " + result if result else "")}</p>'
            else:
                out += f'<p class="{"bad" if result else ""}">{name.capitalize()}: {e(result or "checking…")}</p>'
        if len(health.fine) < len(rows) and not health.busy:
            out += button("check", "Check again")
        return out + "</section>"

    def tailscale() -> str:
        s = tunnel.state
        out = "<section><h2>2. Tailscale</h2>"
        if s.problem:
            out += f'<p class="bad">{e(s.problem)}</p>'
        if s.stage == "ready":
            out += '<p class="ok">✓ Claude can reach this app. The rest of your home stays private.</p>'
        elif s.stage == "sign_in":
            out += "<p>Sign in to Tailscale, or make a free account, to give this app its own web address.</p>"
            out += link(s.link, "Sign in to Tailscale") if s.link else "<p>Getting a sign-in link…</p>"
        elif s.stage == "approve_device":
            out += "<p>Approve the device called pi-bridge in Tailscale.</p>" + link(s.link or "", "Open Tailscale")
        elif s.stage == "turn_on":
            out += "<p>One switch left. Allow Funnel, which lets Claude reach this one app.</p>"
            out += link(s.link, "Allow it in Tailscale") if s.link else ""
        else:
            out += "<p>Starting…</p>"
        if s.key_expires and s.stage in ("ready", "turn_on"):
            days = (s.key_expires - dt.datetime.now(dt.UTC)).days
            out += (
                f'<p class="{"bad" if days < 21 else ""}">Tailscale signs this app out in {max(days, 0)} days. To stop '
                "that, open Tailscale, tap ⋯ beside pi-bridge and choose <b>Disable key expiry</b>.</p>"
                + link("https://login.tailscale.com/admin/machines", "Open Tailscale")
            )
        return out + "</section>"

    def claude() -> str:
        out = "<section><h2>3. Claude</h2>"
        if tunnel.state.stage != "ready":
            return out + "<p>Finish step 2 first.</p></section>"
        address = f"https://{tunnel.state.host}/mcp"
        out += "<p>In Claude, add a custom connector with this address:</p>"
        out += f'<input id="address" readonly value="{e(address, quote=True)}"><button data-copy="address">Copy address</button>'
        if pairing.active:
            out += "<p>When Claude asks, type this code.</p>" + show_code(pairing, "cancel")
        else:
            out += "<p>Claude will ask for a one-time code:</p>" + button("code", "Get a code", "go")
        return out + "</section>"

    def show_code(code: Pairing, action: str) -> str:
        text, minutes = code.code or "", max(1, int((code.expires - time.time()) // 60))
        return (
            f'<p>It works once, for {minutes} more minutes.</p><p class="code">{e(text[:4])}-{e(text[4:])}</p>'
            + button(action, "Cancel this code")
        )

    def writing() -> str:
        if not outbox or tunnel.state.stage != "ready":
            return ""
        out = "<section><h2>4. Emails Claude writes</h2><p>Nothing is sent until you press Send on its page.</p>"
        waiting = outbox.waiting()
        for draft in waiting:
            out += f"<p><b><bdi>{reveal(draft.subject)[0]}</bdi></b><br>To {e(', '.join(draft.to + draft.cc))}, {_ago(draft.created)}</p>"
            out += link(f"https://{tunnel.state.host}/outbox/{draft.id}", "Read and decide")
        if not waiting:
            out += '<p class="dim">No mail is waiting for you.</p>'
        if outbox.pairing.active:
            out += "<p>Type this code on the approval page, in the browser you want to trust.</p>" + show_code(outbox.pairing, "trust-cancel")
        else:
            out += button("trust-code", "Trust a browser")
        for key, browser in outbox.browsers.items():
            since, until = (dt.datetime.fromtimestamp(browser[k], settings.zone).strftime("%b %-d, %Y") for k in ("created", "exp"))
            out += f'<p class="dim">A browser is trusted since {since}, until {until}.</p>' + button("untrust", "Stop trusting it", value=key[:16])
        return out + "</section>"

    def connected() -> str:
        if not store.grants:
            return ""
        out = "<section><h2>Connected</h2>"
        for grant_id, grant in store.grants.items():
            since = dt.datetime.fromtimestamp(grant["created"], settings.zone).strftime("%b %-d, %Y")
            out += f"<p>Claude, since {since}. Last used {_ago(grant['seen'])}.</p>" + button("disconnect", "Disconnect", value=grant_id)
        return out + '<p class="dim">Disconnecting works at once. Stopping the app closes its web address too.</p></section>'

    async def home(request: Request) -> Response:
        waiting = tunnel.state.stage != "ready" or health.busy or pairing.active or bool(outbox and outbox.pairing.active)
        refresh = '<meta http-equiv="refresh" content="6">' if waiting else ""
        return HTMLResponse(
            PAGE.format(refresh=refresh, body=apple() + tailscale() + claude() + writing() + connected()),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'self'",
            },
        )

    async def act(request: Request) -> Response:
        data = await request.form(max_files=0, max_fields=4)
        if not hmac.compare_digest(str(data.get("key") or "").encode(), form_key.encode()):
            return RedirectResponse("./", 303)  # an old page from before a restart: just show the new one
        action, value = request.url.path.rsplit("/", 1)[-1], str(data.get("value") or "")
        if action == "code" and tunnel.state.stage == "ready":
            pairing.open()
            log.info("A one-time code was made on the Home Assistant page.")
        elif action == "cancel":
            pairing.close()
        elif action == "trust-code" and outbox and tunnel.state.stage == "ready":
            outbox.pairing.open()
            log.info("A code to trust a browser was made on the Home Assistant page.")
        elif action == "trust-cancel" and outbox:
            outbox.pairing.close()
        elif action == "untrust" and outbox:
            outbox.untrust(value)
        elif action == "disconnect":
            disconnect(value)
        elif action == "check":
            await recheck()
        return RedirectResponse("./", 303)

    routes = [Route("/", home)] + [Route(f"/{a}", act, methods=["POST"]) for a in ("code", "cancel", "disconnect", "check", "trust-code", "trust-cancel", "untrust")]
    return OnlyHomeAssistant(Starlette(routes=routes))
