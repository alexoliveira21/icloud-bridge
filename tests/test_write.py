"""Writing mail: a stand-in SMTP server, the approval page as a phone and Claude would meet it, and (where it runs) Dovecot."""

import asyncio
import datetime as dt
import email
import email.policy
import imaplib
import re
import socketserver
import ssl
import threading
import time
import uuid

import pytest
from bridge import BridgeError, outbox as outbox_module, public, tools
from bridge.approve import reveal
from bridge.config import Settings, load
from bridge.mail import Mail
from bridge.oauth import Pairing, Provider
from bridge.outbox import Outbox, clean_address
from bridge.smtp import Sender, Unclear
from bridge.store import Store
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from starlette.testclient import TestClient
from test_mail import CONTEXT, PASSWORD, PORT, message, raw

HOST = "pi-bridge.example.ts.net"
CLAUDE, PHONE = "160.79.104.10", "203.0.113.9"
SETTINGS = Settings("sam@icloud.com", PASSWORD)


# A stand-in for Apple's outgoing server


class Smtp(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, folder, **behaviour):
        super().__init__(("127.0.0.1", 0), Talk)
        self.behaviour = behaviour
        self.got, self.logins = [], []
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = dt.datetime.now(dt.UTC)
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256())
        )
        self.pem = folder / "smtp.pem"
        self.pem.write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(self.pem)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def sender(self, settings=SETTINGS, trusted=True):
        context = ssl.create_default_context(cafile=str(self.pem) if trusted else None)
        return Sender(settings, "localhost", self.server_address[1], context)

    def handle_error(self, *_):
        pass


class Talk(socketserver.StreamRequestHandler):
    def say(self, text):
        self.wfile.write(text.encode() + b"\r\n")

    def handle(self):
        does = self.server.behaviour
        secure, sender, to = False, None, []
        self.say("220 stand-in")
        while line := self.rfile.readline():
            text = line.decode().strip()
            word = text.upper()
            if word.startswith("EHLO"):
                self.say("250-hi")
                self.say("250 AUTH PLAIN" if secure else ("250 SIZE" if does.get("no_tls") else "250 STARTTLS"))
            elif word == "STARTTLS":
                self.say("220 go")
                self.request = self.server.tls.wrap_socket(self.request, server_side=True)
                self.rfile, self.wfile = self.request.makefile("rb"), self.request.makefile("wb", 0)
                secure = True
            elif word.startswith("AUTH"):
                self.server.logins.append(text)
                self.say("535 no" if does.get("no_login") else "235 ok")
            elif word.startswith("MAIL"):
                sender, to = text[10:].partition(">")[0].lstrip("<"), []
                self.say("250 ok")
            elif word.startswith("RCPT"):
                address = text[8:].strip("<>")
                if address == does.get("refuse"):
                    self.say("550 5.1.1 no such user")
                else:
                    to.append(address)
                    self.say("250 ok")
            elif word == "DATA":
                self.say("354 go")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += self.rfile.readline()
                time.sleep(does.get("slow", 0))
                if does.get("reject"):
                    self.say("554 5.7.1 looks like spam")
                    continue
                self.server.got.append((sender, to, data[:-3].replace(b"\r\n..", b"\r\n.")))
                if does.get("hang_up"):
                    return
                self.say("250 ok")
            elif word == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("250 ok")


@pytest.fixture
def smtp(tmp_path):
    made = []

    def make(**behaviour):
        made.append(Smtp(tmp_path, **behaviour))
        return made[-1]

    yield make
    for server in made:
        server.shutdown()
        server.server_close()


class FakeMail:
    """Stands in for IMAP where a test is about something else."""

    def __init__(self, files_copy=False):
        self.kept, self.files_copy = [], files_copy

    def thread(self, mail_id):
        return {"message_id": "<old@example.com>", "references": "", "from": "Ann <ann@example.com>", "subject": "Lunch <b>?"}

    def in_sent(self, message_id):
        return self.files_copy

    def append(self, kind, data):
        self.kept.append((kind, data))


# Handing over to the server


def test_handover_is_encrypted_and_exact(smtp):
    server = smtp()
    server.sender().send("sam@icloud.com", ["a@example.com", "b@example.com"], b"Subject: x\r\n\r\n.dot\r\nend\r\n")
    assert server.got == [("sam@icloud.com", ["a@example.com", "b@example.com"], b"Subject: x\r\n\r\n.dot\r\nend\r\n")]


def test_wrong_certificate_or_no_encryption_gets_no_password(smtp):
    for server, trusted in ((smtp(), False), (smtp(no_tls=True), True)):
        with pytest.raises(BridgeError, match="could not be reached"):
            server.sender(trusted=trusted).check()
        assert not server.logins


def test_refused_login_is_not_repeated(smtp):
    server = smtp(no_login=True)
    sender = server.sender()
    for _ in range(3):
        with pytest.raises(BridgeError, match="refused the sign-in"):
            sender.check()
    assert len({*server.logins}) == len(server.logins) == 1


@pytest.mark.parametrize("behaviour,words", [({"refuse": "b@example.com"}, "recipient b@example.com: 550"), ({"reject": True}, "554")])
def test_refusal_sends_to_nobody(smtp, behaviour, words):
    server = smtp(**behaviour)
    with pytest.raises(BridgeError, match=words) as caught:
        server.sender().send("sam@icloud.com", ["a@example.com", "b@example.com"], b"x\r\n")
    assert not server.got and not isinstance(caught.value, Unclear)


def test_broken_line_is_reported_as_unclear(smtp):
    with pytest.raises(Unclear):
        smtp(hang_up=True).sender().send("sam@icloud.com", ["a@example.com"], b"x\r\n")


# What a mail may hold


@pytest.mark.parametrize("bad", ["", "sam", "a@b", "Ann <ann@example.com>", "a@example.com, b@example.com", "a@example.com\r\nBcc: x@example.com",
                                 "a@example.com>", "á@example.com", "a b@example.com", "a@-x.com", ".a@example.com", "a@exa\u200bmple.com"])
def test_bad_addresses(bad):
    with pytest.raises(BridgeError):
        clean_address(bad)


def test_lookalike_domain_travels_in_plain_letters():
    assert clean_address("Sam@Example.com") == "Sam@example.com"
    assert clean_address("ann@\u0435xample.com").startswith("ann@xn--")


def make(tmp_path, sender, mail=None, **settings):
    s = Settings("sam@icloud.com", PASSWORD, **settings)
    return Outbox(s, Store(tmp_path / "s.json"), mail or FakeMail(), sender)


@pytest.mark.parametrize("subject,body", [("Hi\r\nBcc: x@example.com", "text"), ("Hi\nthere", "text"), ("a\x00", "text"), ("Hi", "a\x1b[2J"),
                                          ("=?utf-8?q?Other?=", "text"), ("", "text"), ("Hi", "  "), ("x" * 251, "text"), ("a\u2028b", "text")])
def test_bad_text(tmp_path, subject, body):
    box = make(tmp_path, None)
    with pytest.raises(BridgeError):
        asyncio.run(box.add(["a@example.com"], subject, body))
    assert not box.all()


@pytest.mark.parametrize("body", ["Hello", "Grüße 😀\n\n.\n..x\n\tTabs", "word " * 3000, "x" * 3000 + "\nFrom me", "日本語" * 500, "a\u202eb"])
@pytest.mark.parametrize("subject", ["Plain", "Straße & \"quotes\", <b>", "日本語 " * 30, "word " * 45])
def test_what_goes_out_is_what_was_written(tmp_path, subject, body):
    box = make(tmp_path, None)
    draft = asyncio.run(box.add(["a@example.com", "a@example.com"], subject, body, ["b@example.com", "a@example.com"], "some-id"))
    raw_mail = draft.message()
    assert raw_mail.isascii() and max(map(len, raw_mail.split(b"\r\n"))) <= 998 and b"\n" not in raw_mail.replace(b"\r\n", b"")
    m = email.message_from_bytes(raw_mail, policy=email.policy.default)
    assert m["Subject"] == subject.strip() and m.get_content().replace("\r\n", "\n") == body.rstrip() + "\n"
    assert (m["To"], m["Cc"], m["From"]) == ("a@example.com", "b@example.com", "sam@icloud.com")
    assert m["In-Reply-To"] == m["References"] == "<old@example.com>"
    assert m.get_content_type() == "text/plain" and set(m.keys()) == {
        "From", "To", "Cc", "Subject", "Date", "Message-ID", "In-Reply-To", "References", "Content-Type", "Content-Transfer-Encoding", "MIME-Version"}


def test_hidden_characters_are_labelled():
    shown, count = reveal("pay\u200b \u202e<b>\u3164")
    assert count == 3 and "U+200B" in shown and "U+202E" in shown and "U+3164" in shown and "&lt;b&gt;" in shown
    for plain in ("Grüße 👨‍👩‍👧 ❤️ 1️⃣", "a\n\tb", "prix : 5\u00a0€"):
        assert reveal(plain)[1] == 0


# The public door


class Door:
    def __init__(self, tmp_path, sender, mail=None, **settings):
        self.box = make(tmp_path, sender, mail, **settings)
        self.mail = self.box.mail
        self.url = f"https://{HOST}"
        self.pairing = Pairing()
        provider = Provider(self.box.store, self.pairing, self.url)
        app = public.build(lambda s: tools.register(s, self.box.settings, self.mail, None, self.box, self.url), provider, True, self.box)
        self.client = TestClient(app, base_url=self.url, follow_redirects=False)

    def go(self, method, path, ip=PHONE, headers=None, **kw):
        return self.client.request(method, path, headers={"x-forwarded-for": ip, **(headers or {})}, **kw)

    def write(self, **kw):
        kw = {"to": ["ann@example.com"], "subject": "Lunch", "body": "Shall we meet?", **kw}
        return self.client.portal.call(lambda: self.box.add(**kw))

    def trust(self, code=None, next=""):
        return self.go("POST", "/trust", data={"code": code or self.box.pairing.open(), "next": next})

    def key(self, draft):
        return re.search(r'name="key" value="([0-9a-f]+)"', self.go("GET", f"/outbox/{draft.id}").text)[1]

    def press(self, draft, do="send", key=None, **kw):
        return self.go("POST", f"/outbox/{draft.id}", data={"key": key or self.key(draft), "do": do}, **kw)

    def wait(self, draft, state):
        end = time.time() + 5
        while draft.state != state and time.time() < end:
            time.sleep(0.02)
        assert draft.state == state


@pytest.fixture
def door(tmp_path, smtp, monkeypatch):
    monkeypatch.setattr(outbox_module, "SENT_COPY_WAITS", (0, 0))
    made = []

    def build(mail=None, settings=None, **behaviour):
        server = smtp(**behaviour)
        d = Door(tmp_path, server.sender(), mail, **(settings or {}))
        d.server = server
        d.client.__enter__()
        made.append(d)
        return d

    yield build
    for d in made:
        d.client.__exit__(None, None, None)


def settled(d):
    end = time.time() + 5
    while d.box.tasks and time.time() < end:
        time.sleep(0.02)


def test_nothing_is_sent_or_shown_without_a_trusted_browser(door):
    d = door()
    draft = d.write()
    page = d.go("GET", f"/outbox/{draft.id}")
    assert "Trust this browser?" in page.text and "ann@" not in page.text and "Lunch" not in page.text
    assert page.text.replace(draft.id, "") == d.go("GET", f"/outbox/{'x' * 22}").text.replace("x" * 22, "")  # does not tell if it exists
    assert "Lunch" not in d.go("GET", "/outbox").text
    assert "Trust" in d.go("POST", f"/outbox/{draft.id}", data={"do": "send", "key": "x"}).text
    d.client.cookies.set("__Host-bridge", "made-up", domain=HOST)
    assert "Trust" in d.go("POST", f"/outbox/{draft.id}", data={"do": "send", "key": "x"}).text
    assert draft.state == "waiting" and not d.server.got


def test_trust_send_once_and_file_a_copy(door):
    d = door(slow=0.3)
    draft = d.write(cc=["bo@example.com"], reply_to="some-id")
    done = d.trust(next=draft.id)
    assert done.status_code == 303 and done.headers["location"] == f"/outbox/{draft.id}"
    cookie = done.headers["set-cookie"].lower()
    assert all(x in cookie for x in ("__host-", "httponly", "secure", "samesite=lax", "path=/"))
    page = d.go("GET", f"/outbox/{draft.id}").text
    for part in ("ann@example.com", "bo@example.com", "Lunch", "Shall we meet?", "sam@icloud.com", "Lunch &lt;b&gt;?"):
        assert part in page
    assert not d.server.got  # looking sends nothing
    key = d.key(draft)
    for _ in range(3):
        assert d.press(draft, key=key).status_code == 303
    assert "Working" in d.go("GET", f"/outbox/{draft.id}").text
    d.wait(draft, "sent")
    settled(d)
    d.press(draft, key=key)
    ((sender, to, data),) = d.server.got
    assert sender == "sam@icloud.com" and to == ["ann@example.com", "bo@example.com"] and b"Shall we meet?" in data
    assert d.mail.kept == [("sent", data)]
    assert "This mail was sent" in d.go("GET", f"/outbox/{draft.id}").text and draft.body == ""


def test_no_second_copy_when_apple_files_one(door):
    d = door(FakeMail(files_copy=True))
    d.trust()
    draft = d.write()
    d.press(draft)
    d.wait(draft, "sent")
    settled(d)
    assert not d.mail.kept


def test_save_and_decline_send_nothing(door):
    d = door()
    d.trust()
    one, two = d.write(), d.write()
    d.press(one, "save")
    d.press(two, "decline")
    d.wait(one, "saved")
    assert two.state == "declined" and not d.server.got and [k for k, _ in d.mail.kept] == ["drafts"]


def test_buttons_work_only_from_that_page(door):
    d = door()
    d.trust()
    one, two = d.write(), d.write()
    assert d.press(one, key=d.key(two)).status_code == 403  # another mail's key
    assert d.press(one, key="é").status_code == 403
    assert d.press(one, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert d.go("GET", f"/outbox/{one.id}?do=send&key={d.key(one)}").status_code == 200
    key = d.key(one)
    d.client.cookies.clear()
    d.trust()
    assert d.press(one, key=key).status_code == 403  # another browser's key
    assert one.state == two.state == "waiting" and not d.server.got


def test_edit_needs_a_new_approval(door):
    d = door()
    d.trust()
    old = d.write()
    key = d.key(old)
    new = d.write(body="Changed", replaces=old.id)
    d.press(old, key=key)
    assert old.state == "replaced" and new.state == "waiting" and not d.server.got
    with pytest.raises(BridgeError):
        d.write(replaces=old.id)


def test_claudes_servers_never_reach_the_page(door):
    d = door()
    draft = d.write()
    d.trust()
    for ip in (CLAUDE, "153.61.210.1", f"::ffff:{CLAUDE}"):
        assert d.go("GET", "/outbox", ip=ip).status_code == 403
        assert d.go("GET", f"/outbox/{draft.id}", ip=ip).status_code == 403
        assert d.go("POST", "/trust", ip=ip, data={"code": d.box.pairing.open()}).status_code == 403
        assert d.press(draft, ip=ip).status_code == 403
    assert draft.state == "waiting"


def test_codes_are_not_interchangeable(door):
    d = door()
    assert d.trust(d.pairing.open()).status_code == 403
    d.box.pairing.open()
    assert not d.pairing.redeem(d.box.pairing.code)
    code = d.box.pairing.open()
    assert d.trust(code).status_code == 303 and d.trust(code).status_code == 403
    d.box.pairing.open()
    for _ in range(5):
        d.trust("AAAAAAAA")
    assert not d.box.pairing.active


def test_trust_ends(door, monkeypatch):
    d = door()
    d.trust()
    draft = d.write()
    saved = d.box.store.path.read_text()
    assert d.client.cookies["__Host-bridge"] not in saved
    assert "Send this email?" in d.go("GET", f"/outbox/{draft.id}").text
    d.box.untrust(next(iter(d.box.browsers))[:16])
    assert "Trust this browser?" in d.go("GET", f"/outbox/{draft.id}").text
    d.trust()
    now = time.time()
    monkeypatch.setattr(outbox_module.time, "time", lambda: now + outbox_module.TRUST_SECONDS + 1)
    assert "Trust this browser?" in d.go("GET", "/outbox").text


def test_a_clean_failure_can_be_tried_again(door):
    d = door(refuse="ann@example.com")
    d.trust()
    draft = d.write()
    d.press(draft)
    settled(d)
    assert draft.state == "waiting" and "550" in d.go("GET", f"/outbox/{draft.id}").text and d.box.sent_today() == 0
    d.server.behaviour.clear()
    d.press(draft)
    d.wait(draft, "sent")
    assert len(d.server.got) == 1


def test_an_unclear_send_is_never_repeated(door):
    d = door(hang_up=True)
    d.trust()
    draft = d.write()
    key = d.key(draft)
    d.press(draft)
    d.wait(draft, "unclear")
    d.press(draft, key=key)
    settled(d)
    assert len(d.server.got) == 1 and "may have been sent" in d.go("GET", f"/outbox/{draft.id}").text


def test_limits(door, tmp_path, monkeypatch):
    d = door(settings={"daily_send_limit": 1})
    d.trust()
    one, two = d.write(), d.write()
    d.press(one)
    d.wait(one, "sent")
    d.press(two)
    assert two.state == "waiting" and "limit of 1" in d.go("GET", f"/outbox/{two.id}").text and len(d.server.got) == 1
    assert Store(tmp_path / "s.json").data["sent"]  # a restart does not reset it
    for _ in range(outbox_module.MAX_WAITING - 1):
        d.write()
    with pytest.raises(BridgeError, match="already waiting"):
        d.write()
    with pytest.raises(BridgeError, match="at most"):
        d.write(to=[f"a{i}@example.com" for i in range(21)], replaces=two.id)
    now = time.time()
    monkeypatch.setattr(outbox_module.time, "time", lambda: now + outbox_module.KEEP_SECONDS + 1)
    assert not d.box.all() and "not waiting any more" in d.go("GET", f"/outbox/{two.id}").text


def test_page_escapes_and_warns(door):
    d = door()
    d.trust()
    draft = d.write(to=["ann@\u0435xample.com"], subject="<script>x</script>\u200b", body="</div><form action=//evil>\u202e")
    page = d.go("GET", f"/outbox/{draft.id}").text
    assert "<script>" not in page and "<form action=//evil>" not in page
    assert "2 hidden characters" in page and "xn--" in page and "letters beyond" in page


def test_tools_say_and_do_only_what_they_may(tmp_path):
    from mcp.server.mcpserver import MCPServer

    async def go():
        box = make(tmp_path, None)
        server = MCPServer("x", log_level=None)
        tools.register(server, SETTINGS, box.mail, None, box, "https://h.example")
        found = {t.name: t for t in server._tool_manager.list_tools()}
        assert not found["write_email"].annotations.read_only_hint and found["written_email_status"].annotations.read_only_hint
        assert found["search_mail"].annotations.read_only_hint
        made = await found["write_email"].fn(["a@example.com"], "Hi", "Text")
        assert made["status"] == "waiting" and made["approval_link"] == f"https://h.example/outbox/{made['id']}"
        assert (await found["written_email_status"].fn(made["id"]))["status"] == "waiting"
        assert len((await found["written_email_status"].fn())["emails"]) == 1

    asyncio.run(go())


def test_switch_and_settings():
    s = load('{"apple_id": "a@b.c"}')
    assert s.allow_email_writing and s.daily_send_limit == 20
    assert load('{"daily_send_limit": 9999}').daily_send_limit == 100
    assert not load('{"allow_email_writing": false}').allow_email_writing


def test_own_folders_are_found_by_flag_or_by_apples_names():
    box = Mail(SETTINGS)
    box._folder_list = lambda conn: conn
    assert box._own_folder([("(\\hasnochildren)", "INBOX"), ("()", "Sent Messages"), ("()", "Drafts")], "sent") == "Sent Messages"
    assert box._own_folder([("()", "Drafts"), ("(\\drafts)", "Entwürfe")], "drafts") == "Entwürfe"
    with pytest.raises(BridgeError):
        box._own_folder([("()", "INBOX")], "drafts")


# Against a real IMAP server


def test_drafts_sent_copy_and_threads():
    user = f"sam{uuid.uuid4().hex[:8]}"
    try:
        conn = raw()
    except OSError:
        pytest.skip("no test IMAP server")
    conn.login(user, PASSWORD)
    conn.append("INBOX", "", imaplib.Time2Internaldate(time.time()), message("Lunch?", "Ann <ann@example.com>", "Hi"))
    box = Mail(Settings(f"{user}@icloud.com", PASSWORD), "127.0.0.1", PORT, CONTEXT)
    about = box.thread(box.search()["mail"][0]["id"])
    assert about["subject"] == "Lunch?" and re.fullmatch(r"<\S+@\S+>", about["message_id"])
    data = b"Subject: Copy\r\nMessage-ID: <abc@icloud.com>\r\n\r\nText\r\n"
    assert not box.in_sent("<abc@icloud.com>")
    box.append("sent", data)
    box.append("drafts", data)
    assert box.in_sent("<abc@icloud.com>") and not box.in_sent("<other@icloud.com>")
    assert box.search("Drafts")["total_matches"] == box.search("Sent")["total_matches"] == 1
    conn.select("Drafts")
    assert b"\\Draft" in conn.fetch("1", "(FLAGS)")[1][0]
    box.conn.shutdown()  # a line that went stale is replaced before anything is stored
    box.append("sent", data)
    assert box.search("Sent")["total_matches"] == 2
    conn.logout()
