"""The assembled app: a stand-in Tailscale, the Home Assistant page, and the official MCP client on the public side."""

import asyncio
import contextlib
import json
import re
import socket
import sys
import textwrap
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from bridge import __main__ as main_module
from bridge import panel
from bridge.config import Settings, load
from bridge.tunnel import Tunnel
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.oauth2 import AuthorizationCodeResult
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata

HOST = "pi-bridge.example.ts.net"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"

FAKE = """\
#!{python}
import json, pathlib, sys, time
args = [a for a in sys.argv[1:] if not a.startswith("--socket")]
home = pathlib.Path({home!r})
stage = (home / "stage").read_text().strip()
with open(home / "calls", "a") as f: f.write(" ".join(args) + "\\n")
if sys.argv[0].endswith("tailscaled"):
    time.sleep(3600)
if args[0] == "status":
    if stage == "down": print("failed to connect to local tailscaled"); sys.exit(1)
    if stage == "login": print(json.dumps({{"BackendState": "NeedsLogin", "AuthURL": ""}}))
    else: print(json.dumps({{"BackendState": "Running", "Self": {{"DNSName": "{host}.", "KeyExpiry": "2027-06-29T00:00:00Z"}}}}))
elif args[0] == "up":
    print("\\nTo authenticate, visit:\\n\\n\\thttps://login.tailscale.com/a/1a2b3c\\n", flush=True); time.sleep(3600)
elif args[:2] == ["funnel", "status"]:
    print((home / "serve").read_text() if (home / "serve").exists() else "{{}}")
elif args[0] == "funnel":
    if stage == "nofunnel":
        print("\\nFunnel is not enabled on your tailnet.\\nTo enable, visit:\\n\\n         https://login.tailscale.com/f/funnel?node=nABC\\n", flush=True); time.sleep(3600)
    (home / "serve").write_text(json.dumps({{"TCP": {{"443": {{"HTTPS": True}}}}, "Web": {{"{host}:443": {{"Handlers": {{"/": {{"Proxy": args[-1]}}}}}}}}, "AllowFunnel": {{"{host}:443": True}}}}))
"""


def free_port(host):
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class Rig:
    def __init__(self, tmp: Path, **settings):
        self.home = tmp
        for name in ("bin", "ts", "state"):
            (tmp / name).mkdir()
        for name in ("tailscale", "tailscaled"):
            (tmp / "bin" / name).write_text(FAKE.format(python=sys.executable, home=str(tmp), host=HOST))
            (tmp / "bin" / name).chmod(0o755)
        self.stage("login")
        self.door = ("127.0.0.2", free_port("127.0.0.2"))
        self.port = free_port("127.0.0.1")
        self.tunnel = Tunnel(tmp / "ts", tmp, "http://{}:{}".format(*self.door), bin_dir=str(tmp / "bin"))
        self.app = main_module.App(Settings(**{"apple_id": "", "app_password": "", **settings}), self.tunnel, tmp / "state" / "s.json", self.door)

    def stage(self, name):
        (self.home / "stage").write_text(name)

    def calls(self):
        return (self.home / "calls").read_text()

    @contextlib.asynccontextmanager
    async def running(self):
        job = asyncio.create_task(self.app.run(self.port))
        self.page = httpx2.AsyncClient(base_url=f"http://127.0.0.1:{self.port}", follow_redirects=True)
        try:
            yield self
        finally:
            await self.page.aclose()
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job

    async def see(self, text, seconds=20):
        end = time.time() + seconds
        body = ""
        while time.time() < end:
            with contextlib.suppress(httpx2.HTTPError):
                body = (await self.page.get("/")).text
                if text in body:
                    return body
            await asyncio.sleep(0.2)
        raise AssertionError(f"{text!r} never showed in: {re.sub('<style>.*?</style>', '', body, flags=re.S)}")

    async def press(self, action, value=""):
        key = re.search(r'name="key" value="([^"]+)"', (await self.page.get("/")).text)[1]
        return await self.page.post(f"/{action}", data={"key": key, "value": value})


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(panel, "HOME_ASSISTANT", "127.0.0.1")
    # waiting commands are cut short after some seconds in real life; here at once
    real = Tunnel._cli
    monkeypatch.setattr(Tunnel, "_cli", lambda self, *a, timeout=20: real(self, *a, timeout=min(timeout, 2)))
    return Rig(tmp_path)


class TailscaleEnd(httpx2.AsyncHTTPTransport):
    """Tailscale ends the encryption and hands plain HTTP to the app."""

    async def handle_async_request(self, request):
        headers = {**request.headers, "x-forwarded-for": self.caller}
        plain = httpx2.Request(request.method, request.url.copy_with(scheme="http", host=self.door[0], port=self.door[1]), headers=headers, stream=request.stream)
        return await super().handle_async_request(plain)


def through_the_tunnel(rig, ip, auth=None):
    transport = TailscaleEnd()
    transport.caller, transport.door = ip, rig.door
    return httpx2.AsyncClient(transport=transport, auth=auth, timeout=20)


def test_first_setup_from_start_to_connected(rig):
    async def go():
        async with rig.running():
            page = await rig.see("https://login.tailscale.com/a/1a2b3c")
            assert "Add your Apple Account email" in page and "Get a code" not in page
            rig.stage("nofunnel")
            await rig.see("https://login.tailscale.com/f/funnel?node=nABC")
            rig.stage("ok")
            page = await rig.see(f"https://{HOST}/mcp")
            assert "Disable key expiry" in page
            assert "funnel --bg --yes --https=443 http://127.0.0.2:" in rig.calls()

            class Memory:
                tokens = client = None

                async def get_tokens(self): return self.tokens
                async def set_tokens(self, t): self.tokens = t
                async def get_client_info(self): return self.client
                async def set_client_info(self, c): self.client = c

            answer = {}

            async def open_browser(url):  # the person's phone
                await rig.press("code")
                shown = re.search(r'class="code">([A-Z0-9-]+)<', (await rig.page.get("/")).text)[1]
                async with through_the_tunnel(rig, "203.0.113.5") as phone:
                    page = await phone.get(url, follow_redirects=True)
                    signed = re.search(r'name="r" value="([^"]+)"', page.text)[1]
                    done = await phone.post(f"https://{HOST}/pair", data={"r": signed, "code": shown})
                assert done.headers["location"].startswith(CALLBACK)
                answer.update({k: v[0] for k, v in parse_qs(urlsplit(done.headers["location"]).query).items()})

            async def callback():
                return AuthorizationCodeResult(code=answer["code"], state=answer["state"])

            store = Memory()
            auth = OAuthClientProvider(
                f"https://{HOST}/mcp",
                OAuthClientMetadata(client_name="Claude", redirect_uris=[CALLBACK], token_endpoint_auth_method="none"),
                store, open_browser, callback)
            async with through_the_tunnel(rig, "160.79.105.1", auth) as http:
                async with Client(streamable_http_client(f"https://{HOST}/mcp", http_client=http)) as claude:
                    tools = {t.name: t for t in (await claude.list_tools()).tools}
                    assert set(tools) == {"list_mail_folders", "search_mail", "read_mail", "list_calendars", "list_events",
                                          "get_event", "create_event", "update_event", "delete_event", "write_email",
                                          "written_email_status"}
                    assert tools["search_mail"].annotations.read_only_hint and tools["delete_event"].annotations.destructive_hint
                    result = await claude.call_tool("search_mail", {})
                    assert result.is_error and "Add your Apple Account email" in result.content[0].text

            page = await rig.see("Last used")
            assert "Get a code" in page  # the used code is gone
            grant = re.search(r'name="value" value="([0-9a-f]{16})"', page)[1]
            await rig.press("disconnect", grant)
            async with through_the_tunnel(rig, "160.79.105.1") as http:
                reply = await http.post(f"https://{HOST}/mcp", headers={"authorization": f"Bearer {store.tokens.access_token}"}, json={})
                assert reply.status_code == 401

    asyncio.run(go())


def test_waiting_mail_on_the_home_assistant_page(rig, tmp_path):
    (tmp_path / "two").mkdir()
    rig = Rig(tmp_path / "two", apple_id="sam@icloud.com", app_password="abcd-efgh-ijkl-mnop")
    rig.stage("ok")
    sent = []

    async def no_check():
        pass

    rig.app.check = no_check  # these settings must not be tried on Apple's servers
    rig.app.sender.send = lambda *mail: sent.append(mail)
    rig.app.mail.in_sent = lambda message_id: True

    async def go():
        async with rig.running():
            await rig.see("No mail is waiting")
            draft = await rig.app.outbox.add(["ann@example.com"], "Lunch <b>", "Shall we?")
            address = f"https://{HOST}/outbox/{draft.id}"
            page = await rig.see(address)
            assert "Lunch &lt;b&gt;" in page and "ann@example.com" in page
            await rig.press("trust-code")
            code = re.search(r'class="code">([A-Z0-9-]+)<', (await rig.page.get("/")).text)[1]
            assert not rig.app.pairing.active  # a different code from the one that connects Claude
            async with through_the_tunnel(rig, "203.0.113.5") as phone:
                assert "Trust this browser?" in (await phone.get(address)).text
                page = await phone.post(f"https://{HOST}/trust", data={"code": code, "next": draft.id}, follow_redirects=True)
                key = re.search(r'name="key" value="([^"]+)"', page.text)[1]
                await phone.post(address, data={"key": key, "do": "send"})
            await rig.see("No mail is waiting")
            assert len(sent) == 1 and draft.state == "sent"
            page = await rig.see("A browser is trusted since")
            await rig.press("untrust", re.search(r'action="untrust">.*?name="value" value="([0-9a-f]{16})"', page)[1])
            assert not rig.app.outbox.browsers
            other = await rig.app.outbox.add(["ann@example.com"], "Hi", "Text")
            rig.app.store.grants["ab"] = {"created": 0, "seen": 0}
            rig.app.disconnect("ab")
            assert other.state == "declined"

    asyncio.run(go())


def test_page_is_only_for_home_assistant(rig, monkeypatch):
    monkeypatch.setattr(panel, "HOME_ASSISTANT", "172.30.32.2")

    async def go():
        async with rig.running():
            for _ in range(50):
                with contextlib.suppress(httpx2.HTTPError):
                    reply = await rig.page.get("/")
                    assert reply.status_code == 403 and "Home Assistant" in reply.text
                    assert (await rig.page.post("/code", data={})).status_code == 403
                    return
                await asyncio.sleep(0.1)
            raise AssertionError("the page never came up")

    asyncio.run(go())


def test_forms_need_the_page_key(rig):
    async def go():
        rig.stage("ok")
        async with rig.running():
            await rig.see(f"https://{HOST}/mcp")
            await rig.page.post("/code", data={"key": "guess"})
            assert not rig.app.pairing.active
            await rig.press("code")
            assert rig.app.pairing.active
            await rig.press("cancel")
            assert not rig.app.pairing.active

    asyncio.run(go())


def test_settings():
    s = load(json.dumps({"apple_id": " a@icloud.com ", "app_password": "ABCD-efgh-ijkl-mnop", "default_calendar": None}))
    assert s.problem is None and s.apple_id == "a@icloud.com"
    assert "efgh" not in repr(s)
    assert load("{}").problem
    assert "not an app-specific" in load(json.dumps({"apple_id": "a@b.c", "app_password": "MyRealPassword1"})).problem


def test_read_only_calendars_hide_the_tools(tmp_path):
    from bridge import tools
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("x", log_level=None)
    tools.register(server, Settings("a", "b", allow_calendar_changes=False), None, None)
    names = {t.name for t in server._tool_manager.list_tools()}
    assert "list_events" in names and not names & {"create_event", "update_event", "delete_event"}


@pytest.mark.parametrize("text,why", [("boom secret text", "Something went wrong"), (None, "asked badly")])
def test_errors_do_not_leak(text, why, caplog):
    from bridge import BridgeError, tools

    async def bad():
        raise ValueError(text) if text else BridgeError(why)

    with pytest.raises(tools.ToolError, match=why) as caught:
        asyncio.run(tools._guarded(bad)())
    assert "secret" not in str(caught.value) + caplog.text
