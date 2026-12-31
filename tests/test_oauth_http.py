"""The whole public door, driven the way Claude and a phone browser would."""

import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from bridge import oauth, public
from bridge.oauth import Pairing, Provider
from bridge.store import Store
from starlette.testclient import TestClient

HOST = "pi-bridge.example.ts.net"
CLAUDE = "160.79.104.10"
PHONE = "203.0.113.9"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


class Door:
    def __init__(self, tmp_path, only_claude=True):
        self.path = tmp_path / "state.json"
        self.pairing = Pairing()
        self.open(only_claude)

    def open(self, only_claude=True):
        self.store = Store(self.path)
        self.provider = Provider(self.store, self.pairing, f"https://{HOST}")

        def tools(server):
            @server.tool()
            async def hello() -> str:
                return "hi"

        self.client = TestClient(public.build(tools, self.provider, only_claude), base_url=f"https://{HOST}", follow_redirects=False)

    def call(self, method, path, ip=CLAUDE, **kw):
        headers = {"x-forwarded-for": ip, **kw.pop("headers", {})}
        return self.client.request(method, path, headers=headers, **kw)

    def register(self, method="none", uris=(CALLBACK,)):
        return self.call("POST", "/register", json={
            "client_name": "Claude", "redirect_uris": list(uris), "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": method})

    def begin(self, client_id, **more):
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "s1",
                  "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"https://{HOST}/mcp", **more}
        return self.call("GET", "/authorize", ip=PHONE, params=params)

    def pair_page(self, client_id):
        reply = self.begin(client_id)
        assert reply.status_code == 302, reply.text
        page = self.call("GET", reply.headers["location"].removeprefix(f"https://{HOST}"), ip=PHONE)
        assert page.status_code == 200
        return re.search(r'name="r" value="([^"]+)"', page.text)[1]

    def submit(self, r, code):
        return self.call("POST", "/pair", ip=PHONE, data={"r": r, "code": code})

    def token(self, **data):
        return self.call("POST", "/token", data=data)

    def connect(self, method="none"):
        client = self.register(method).json()
        done = self.submit(self.pair_page(client["client_id"]), self.pairing.open())
        assert done.status_code == 303
        back = urlsplit(done.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CALLBACK
        query = parse_qs(back.query)
        assert query["state"] == ["s1"]
        extra = {"client_secret": client["client_secret"]} if method != "none" else {}
        got = self.token(grant_type="authorization_code", code=query["code"][0], redirect_uri=CALLBACK,
                         client_id=client["client_id"], code_verifier=VERIFIER, **extra)
        assert got.status_code == 200, got.text
        return client, got.json(), query["code"][0]

    def mcp(self, token=None, ip=CLAUDE, method="tools/list", params=None):
        headers = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        return self.call("POST", "/mcp", ip=ip, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


@pytest.fixture
def door(tmp_path):
    d = Door(tmp_path)
    with d.client:
        yield d


def test_discovery_matches_what_claude_needs(door):
    reply = door.mcp()
    assert reply.status_code == 401
    where = re.search(r'resource_metadata="([^"]+)"', reply.headers["www-authenticate"])[1]
    resource = door.call("GET", where.removeprefix(f"https://{HOST}")).json()
    assert resource["resource"] == f"https://{HOST}/mcp"
    issuer = resource["authorization_servers"][0]
    assert issuer.rstrip("/") == f"https://{HOST}"
    server = door.call("GET", "/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == issuer
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert "none" in server["token_endpoint_auth_methods_supported"]
    assert server["registration_endpoint"] == f"https://{HOST}/register"


@pytest.mark.parametrize("method", ["none", "client_secret_post"])
def test_connect_use_refresh_revoke(door, method):
    client, tokens, _ = door.connect(method)
    assert door.mcp(tokens["access_token"]).json()["result"]["tools"][0]["name"] == "hello"
    extra = {"client_secret": client["client_secret"]} if method != "none" else {}
    new = door.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], client_id=client["client_id"], **extra).json()
    assert door.mcp(new["access_token"]).status_code == 200
    (grant,) = door.store.grants
    door.provider.revoke_grant(grant)
    assert door.mcp(new["access_token"]).status_code == 401
    assert door.token(grant_type="refresh_token", refresh_token=new["refresh_token"], client_id=client["client_id"], **extra).json()["error"] == "invalid_grant"


def test_survives_a_restart(door, tmp_path):
    client, tokens, _ = door.connect()
    door.open()
    with door.client:
        assert door.mcp(tokens["access_token"]).status_code == 200
        assert door.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], client_id=client["client_id"]).status_code == 200


def test_no_tokens_or_codes_on_disk(door):
    _, tokens, _ = door.connect()
    saved = door.path.read_text()
    assert tokens["access_token"] not in saved and tokens["refresh_token"] not in saved
    assert tokens["access_token"].split(".")[1] not in saved
    assert door.path.stat().st_mode & 0o077 == 0


def test_every_way_in_without_a_code_is_shut(door):
    client = door.register().json()["client_id"]
    r = door.pair_page(client)
    assert door.submit(r, "").status_code == 403
    assert "No code is active" in door.submit(r, "ABCDEFGH").text
    good = door.pairing.open()
    for _ in range(oauth.CODE_TRIES):
        assert door.submit(r, "AAAAAAAA").status_code == 403
    assert not door.pairing.active
    assert door.submit(r, good).status_code == 403  # wrong guesses used it up
    assert not door.store.grants


def test_code_expires_and_works_once(door, monkeypatch):
    client = door.register().json()["client_id"]
    r = door.pair_page(client)
    code = door.pairing.open()
    now = time.time()
    monkeypatch.setattr(oauth.time, "time", lambda: now + oauth.CODE_SECONDS + 1)
    assert door.submit(r, code).status_code == 403
    monkeypatch.undo()
    code = door.pairing.open()
    assert door.submit(r, f"{code[:4].lower()}-{code[4:].lower()}").status_code == 303
    assert door.submit(r, code).status_code == 403


def test_authorization_code_works_once_and_needs_pkce(door):
    client, _, code = door.connect()
    again = door.token(grant_type="authorization_code", code=code, redirect_uri=CALLBACK, client_id=client["client_id"], code_verifier=VERIFIER)
    assert again.json()["error"] == "invalid_grant"
    done = door.submit(door.pair_page(client["client_id"]), door.pairing.open())
    code = parse_qs(urlsplit(done.headers["location"]).query)["code"][0]
    wrong = door.token(grant_type="authorization_code", code=code, redirect_uri=CALLBACK, client_id=client["client_id"], code_verifier="x" * 50)
    assert wrong.json()["error"] == "invalid_grant"


def test_only_claudes_redirects(door):
    assert door.register(uris=["https://evil.example/cb"]).status_code == 400
    assert door.register(uris=["https://claude.ai.evil.example/api/mcp/auth_callback"]).status_code == 400
    mixed = door.register(uris=["https://evil.example/cb", CALLBACK]).json()
    assert mixed["redirect_uris"] == [CALLBACK]
    assert door.begin(mixed["client_id"], redirect_uri="https://evil.example/cb").status_code == 400


def test_forged_ids_and_requests(door):
    client = door.register().json()["client_id"]
    body, mac = client.split(".")
    for bad in ("", "x", "x.y", body, f"{body}.", f"{body}A.{mac}", f"{body}.{mac[:-2]}AA", "é.é"):
        assert door.begin(bad).status_code == 400
        assert door.call("GET", "/pair", ip=PHONE, params={"r": bad}).status_code == 400
    assert door.call("GET", "/pair", ip=PHONE, params={"r": client}).status_code == 400  # signed for another purpose


def test_wrong_resource_refused(door):
    client = door.register().json()["client_id"]
    reply = door.begin(client, resource="https://other.example/mcp")
    assert "error=invalid_target" in reply.headers["location"]


@pytest.mark.parametrize("token", ["", "x", "x.y", "0123456789abcdef.zzz"])
def test_bad_tokens(door, token):
    assert door.mcp(token or None).status_code == 401


def test_expired_access_token(door, monkeypatch):
    _, tokens, _ = door.connect()
    now = time.time()
    monkeypatch.setattr(oauth.time, "time", lambda: now + oauth.ACCESS_SECONDS + 1)
    assert door.mcp(tokens["access_token"]).status_code == 401


def test_lost_refresh_reply_does_not_disconnect(door, monkeypatch):
    client, first, _ = door.connect()
    refresh = lambda t: door.token(grant_type="refresh_token", refresh_token=t, client_id=client["client_id"])  # noqa: E731
    assert refresh(first["refresh_token"]).status_code == 200  # this reply never reached Claude
    now = time.time()
    monkeypatch.setattr(oauth.time, "time", lambda: now + 7200)
    second = refresh(first["refresh_token"])
    assert second.status_code == 200
    assert door.mcp(second.json()["access_token"]).status_code == 200


def test_replayed_old_refresh_token_cuts_the_connection(door, monkeypatch):
    client, first, _ = door.connect()
    refresh = lambda t: door.token(grant_type="refresh_token", refresh_token=t, client_id=client["client_id"])  # noqa: E731
    second = refresh(first["refresh_token"]).json()
    assert door.mcp(second["access_token"]).status_code == 200  # proves Claude holds the new pair
    now = time.time()
    monkeypatch.setattr(oauth.time, "time", lambda: now + oauth.REUSE_GRACE + 5)
    assert refresh(first["refresh_token"]).json()["error"] == "invalid_grant"
    assert door.mcp(second["access_token"]).status_code == 401
    assert not door.store.grants


def test_refresh_token_belongs_to_its_client(door):
    _, tokens, _ = door.connect()
    other = door.register().json()["client_id"]
    assert door.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], client_id=other).json()["error"] == "invalid_grant"


def test_hourly_use_for_a_month_stays_small(door, monkeypatch):
    client, tokens, _ = door.connect()
    now = time.time()
    for hour in range(24 * 30):
        monkeypatch.setattr(oauth.time, "time", lambda h=hour: now + 3700 * (h + 1))
        tokens = door.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], client_id=client["client_id"]).json()
        if hour % 50 == 0:
            assert door.mcp(tokens["access_token"]).status_code == 200
    assert door.path.stat().st_size < 200_000


def test_gate(door):
    _, tokens, _ = door.connect()
    good = tokens["access_token"]
    assert door.mcp(good, ip="153.61.210.1").status_code == 200
    assert door.mcp(good, ip="::ffff:160.79.104.10").status_code == 200
    assert door.mcp(good, ip="::ffff:203.0.113.9").status_code == 403
    for ip in (PHONE, "100.64.0.7", "160.79.112.1", "", "nonsense"):
        assert door.mcp(good, ip=ip).status_code == 403
    for path in ("/", "/register", "/token", "/.well-known/oauth-authorization-server"):
        assert door.call("GET", path, ip=PHONE).status_code == 403
    assert door.call("GET", "/", headers={"host": "other.example"}).status_code == 421
    no_header = door.client.get("/.well-known/oauth-authorization-server")
    assert no_header.status_code == 403


def test_gate_can_be_widened(tmp_path):
    d = Door(tmp_path, only_claude=False)
    with d.client:
        assert d.mcp(ip=PHONE).status_code == 401  # still needs a token


def test_strangers_cannot_use_up_claudes_turn(door):
    codes = {door.call("GET", "/pair", ip=PHONE).status_code for _ in range(80)}
    assert 429 in codes
    assert door.mcp().status_code == 401


def test_headers_and_size_limit(door):
    page = door.call("GET", "/pair", ip=PHONE)
    assert page.headers["x-frame-options"] == "DENY" and "no-store" in page.headers["cache-control"]
    _, tokens, _ = door.connect()
    big = door.call("POST", "/mcp", headers={"authorization": f"Bearer {tokens['access_token']}", "accept": "application/json, text/event-stream", "content-type": "application/json"}, content=b'{"x":"' + b"a" * 400_000 + b'"}')
    assert big.status_code == 413


def test_pair_page_escapes(door):
    reply = door.call("GET", "/pair", ip=PHONE, params={"r": '"><script>alert(1)</script>'})
    assert "<script>" not in reply.text
