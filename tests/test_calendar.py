"""Calendars against a real CalDAV server (Radicale), which each run starts by itself."""

import asyncio
import datetime as dt
import socket
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import httpx2
import icalendar
import pytest
from bridge import BridgeError
from bridge.caldav import Calendars, _is_icloud, parse_moment
from bridge.config import Settings

ZONE = ZoneInfo("America/Los_Angeles")
PASSWORD = "abcd-efgh-ijkl-mnop"
USER = "sam"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("radicale")
    (folder / "users").write_text(f"{USER}:{PASSWORD}\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "radicale", "--config", "", f"--server-hosts=127.0.0.1:{port}", "--auth-type=htpasswd",
         f"--auth-htpasswd-filename={folder}/users", "--auth-htpasswd-encryption=plain", f"--storage-filesystem-folder={folder}/data"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}/"
    for _ in range(50):
        try:
            httpx2.get(base)
            break
        except httpx2.HTTPError:
            time.sleep(0.1)
    for path, name, kind in (("home", "Family &amp; Me", "VEVENT"), ("work", "Work", "VEVENT"), ("todo", "Reminders", "VTODO")):
        body = (
            '<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>'
            f'<d:displayname>{name}</d:displayname><c:supported-calendar-component-set><c:comp name="{kind}"/>'
            "</c:supported-calendar-component-set></d:prop></d:set></c:mkcalendar>"
        )
        assert httpx2.request("MKCALENDAR", f"{base}{USER}/{path}/", content=body, auth=(USER, PASSWORD)).status_code == 201
    yield base
    process.terminate()


class Sync:
    """The async client, called from plain tests."""

    def __init__(self, base, **settings):
        values = {"apple_id": USER, "app_password": PASSWORD, "zone": ZONE, "default_calendar": "Family & Me", **settings}
        self.base = base
        self.real = Calendars(Settings(**values), base, trusted=lambda url: url.startswith(base))

    def __getattr__(self, name):
        method = getattr(self.real, name)
        return lambda *a, **k: asyncio.run(method(*a, **k))

    def list(self, start, end, **k):
        first, last = parse_moment(start, ZONE), parse_moment(end, ZONE)
        return self.events(first, last, **k)

    def put(self, name, text, calendar="home"):
        body = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n" + text.strip().replace("\n", "\r\n") + "\r\nEND:VCALENDAR\r\n"
        reply = httpx2.put(f"{self.base}{USER}/{calendar}/{name}", content=body.encode(), auth=(USER, PASSWORD), headers={"Content-Type": "text/calendar"})
        assert reply.status_code == 201, reply.text

    def raw(self, event_id, calendar="home"):
        return httpx2.get(f"{self.base}{USER}/{calendar}/{event_id.split('/')[1]}", auth=(USER, PASSWORD)).text


@pytest.fixture
def cal(server):
    return Sync(server)


def test_calendars(cal):
    assert sorted(c.name for c in cal.calendars()) == ["Family & Me", "Work"]
    assert cal.check() == 2


def test_create_read_change_delete(cal):
    made = cal.create(None, "Dentist", "2027-02-02T09:00", end="2027-02-02T10:30", location="Main St", notes="Bring card", reminder_minutes=60)
    assert made["calendar"] == "Family & Me"
    assert (made["start"], made["end"]) == ("2027-02-02T09:00-08:00", "2027-02-02T10:30-08:00")
    assert made["reminders_minutes_before"] == [60] and made["can_change"] and made["location"] == "Main St"
    text = cal.raw(made["id"])
    assert "BEGIN:VTIMEZONE" in text and "DTSTART;TZID=America/Los_Angeles:20270202T090000" in text

    moved = cal.update(made["id"], start="2027-02-03T14:00", notes="")
    assert (moved["start"], moved["end"]) == ("2027-02-03T14:00-08:00", "2027-02-03T15:30-08:00")
    assert "notes" not in moved and moved["title"] == "Dentist" and moved["reminders_minutes_before"] == [60]
    assert [e["title"] for e in cal.list("2027-02-03", "2027-02-04")] == ["Dentist"]
    assert cal.list("2027-02-02", "2027-02-03") == []

    assert cal.delete(made["id"])["deleted"]["title"] == "Dentist"
    assert cal.list("2027-02-01", "2027-02-10") == []
    with pytest.raises(BridgeError, match="no longer there"):
        cal.get(made["id"])


def test_all_day_uses_the_last_day(cal):
    made = cal.create("work", "Trip", "2027-03-01", end="2027-03-03")
    assert made["all_day"] and (made["start"], made["end"]) == ("2027-03-01", "2027-03-03")
    assert "DTEND;VALUE=DATE:20270304" in cal.raw(made["id"], "work")
    assert [e["title"] for e in cal.list("2027-03-03", "2027-03-04")] == ["Trip"]
    assert cal.list("2027-03-04", "2027-03-05") == []
    single = cal.update(made["id"], start="2027-03-05", end="2027-03-05")
    assert (single["start"], single["end"]) == ("2027-03-05", "2027-03-05")
    cal.delete(made["id"])


def test_repeating_event_across_the_clock_change(cal):
    made = cal.create(None, "Swim", "2027-03-08T17:00", repeat="FREQ=WEEKLY;BYDAY=MO;COUNT=4")
    dates = cal.list("2027-03-01", "2027-04-30")
    assert [e["start"] for e in dates] == ["2027-03-08T17:00-08:00", "2027-03-15T17:00-07:00", "2027-03-22T17:00-07:00", "2027-03-29T17:00-07:00"]
    assert all(e["repeats"] for e in dates)
    with pytest.raises(BridgeError, match="repeats"):
        cal.delete(made["id"])
    with pytest.raises(BridgeError, match="repeats"):
        cal.update(made["id"], title="x")

    one = cal.update(made["id"], occurrence=dates[1]["occurrence"], start="2027-03-16T18:00", title="Swim (moved)")
    assert one["start"] == "2027-03-16T18:00-07:00" and one["end"] == "2027-03-16T19:00-07:00"
    cal.delete(made["id"], occurrence=dates[2]["occurrence"])
    now = cal.list("2027-03-01", "2027-04-30")
    assert [(e["title"], e["start"][:16]) for e in now] == [("Swim", "2027-03-08T17:00"), ("Swim (moved)", "2027-03-16T18:00"), ("Swim", "2027-03-29T17:00")]
    # the moved date can be found and changed again by its original time
    again = cal.update(made["id"], occurrence=now[1]["occurrence"], location="Pool 2")
    assert again["title"] == "Swim (moved)" and again["location"] == "Pool 2"
    with pytest.raises(BridgeError, match="no such date"):
        cal.delete(made["id"], occurrence=dates[2]["occurrence"])
    with pytest.raises(BridgeError, match="one by one"):
        cal.update(made["id"], whole_series=True, start="2027-03-08T18:00")
    named = cal.update(made["id"], whole_series=True, title="Swimming")
    assert named["title"] == "Swimming"
    cal.delete(made["id"], occurrence=now[1]["occurrence"])
    assert len(cal.list("2027-03-01", "2027-04-30")) == 2
    cal.delete(made["id"], whole_series=True)
    assert cal.list("2027-03-01", "2027-04-30") == []


def test_all_day_series(cal):
    made = cal.create(None, "Bins", "2027-05-04", repeat="FREQ=WEEKLY;COUNT=3")
    dates = cal.list("2027-05-01", "2027-06-01")
    assert [e["occurrence"] for e in dates] == ["2027-05-04", "2027-05-11", "2027-05-18"]
    cal.delete(made["id"], occurrence="2027-05-11")
    assert [e["start"] for e in cal.list("2027-05-01", "2027-06-01")] == ["2027-05-04", "2027-05-18"]
    whole = cal.delete(made["id"], whole_series=True)
    assert whole["deleted"]["repeat_rule"]


def test_moving_a_whole_series(cal):
    made = cal.create(None, "Yoga", "2027-05-05T08:00", repeat="FREQ=WEEKLY;BYDAY=WE")
    assert cal.update(made["id"], whole_series=True, start="2027-05-05T09:00")["start"].startswith("2027-05-05T09:00")
    with pytest.raises(BridgeError, match="does not include"):
        cal.update(made["id"], whole_series=True, start="2027-05-06T09:00")
    cal.delete(made["id"], whole_series=True)


GUESTS = """BEGIN:VEVENT
UID:g1
DTSTAMP:20270101T000000Z
DTSTART;TZID=Europe/Berlin:20270610T180000
DTEND;TZID=Europe/Berlin:20270610T190000
SUMMARY:Party
ORGANIZER;CN=Ann:mailto:ann@example.com
ATTENDEE;CN=Bob:mailto:bob@example.com
ATTENDEE:mailto:cy@example.com
END:VEVENT"""


def test_events_with_guests_are_left_alone(cal):
    cal.put("g1.ics", GUESTS)
    (event,) = cal.list("2027-06-10", "2027-06-11")
    assert event["guests"] == 2 and event["start"] == "2027-06-10T09:00-07:00"
    full = cal.get(event["id"])
    assert full["guests"] == ["Bob", "cy@example.com"] and not full["can_change"]
    for change in (lambda: cal.update(event["id"], title="x"), lambda: cal.delete(event["id"])):
        with pytest.raises(BridgeError, match="guests"):
            change()


def test_odd_events(cal):
    cal.put("f.ics", "BEGIN:VEVENT\nUID:f\nDTSTAMP:20270101T000000Z\nDTSTART:20270701T120000\nDURATION:PT45M\nSUMMARY:Floating\nEND:VEVENT")
    cal.put("u.ics", "BEGIN:VEVENT\nUID:u\nDTSTAMP:20270101T000000Z\nDTSTART:20270702T030000Z\nSUMMARY:No end\nEND:VEVENT")
    found = cal.list("2027-07-01", "2027-07-02")
    assert [(e["title"], e["start"], e["end"][:16]) for e in found] == [
        ("Floating", "2027-07-01T12:00-07:00", "2027-07-01T12:45"), ("No end", "2027-07-01T20:00-07:00", "2027-07-01T20:00")]
    moved = cal.update(found[0]["id"], start="2027-07-01T13:00")
    assert moved["end"] == "2027-07-01T13:45-07:00"


def test_search_words(cal):
    a = cal.create(None, "Piano lesson", "2027-08-01T09:00", notes="Blue door")
    b = cal.create(None, "Piano recital", "2027-08-02T08:00", end="2027-08-02T12:00")
    assert [e["title"] for e in cal.list("2027-07-15", "2027-08-15", query="piano")] == ["Piano lesson", "Piano recital"]
    assert [e["title"] for e in cal.list("2027-07-15", "2027-08-15", query="blue piano")] == ["Piano lesson"]
    assert cal.list("2027-07-15", "2027-08-15", calendar="Work") == []
    cal.delete(a["id"]), cal.delete(b["id"])


def test_a_change_made_elsewhere_is_not_overwritten(cal):
    made = cal.create(None, "Race", "2027-09-01T09:00")
    load = cal.real._load

    async def stale(event_id):
        found = await load(event_id)
        cal.real._load = load
        await cal.real.update(event_id, title="Changed on the phone")
        return found

    cal.real._load = stale
    with pytest.raises(BridgeError, match="somewhere else"):
        cal.update(made["id"], title="Lost update")
    assert cal.get(made["id"])["title"] == "Changed on the phone"
    cal.delete(made["id"])


@pytest.mark.parametrize(
    "kwargs,why",
    [
        ({"start": "tomorrow"}, "not a date"),
        ({"start": "2027-01-02T10:00", "end": "2027-01-02T09:00"}, "after the start"),
        ({"start": "2027-01-02", "end": "2027-01-02T09:00"}, "both"),
        ({"start": "2027-01-02", "repeat": "FREQ=SECONDLY"}, "repeat rule"),
        ({"start": "2027-01-02", "repeat": "nonsense"}, "repeat rule"),
        ({"start": "2027-01-02", "repeat": "FREQ=WEEKLY;BYDAY=MO"}, "does not include"),
        ({"start": "2027-01-02", "calendar": "Nope"}, "no calendar"),
        ({"start": "2027-01-02", "title": " "}, "title"),
    ],
)
def test_bad_input(cal, kwargs, why):
    kwargs = {"calendar": None, "title": "x", **kwargs}
    with pytest.raises(BridgeError, match=why):
        cal.create(**kwargs)


@pytest.mark.parametrize("bad", ["", "x", "x/", "../x", "a/b/c", "a/.."])
def test_bad_ids(cal, bad):
    with pytest.raises(BridgeError):
        cal.get(bad)


def test_line_breaks_cannot_add_fields(cal):
    made = cal.create(None, "A\r\nATTENDEE:mailto:x@example.com", "2027-10-01", notes="b\nATTENDEE:mailto:y@example.com")
    parsed = icalendar.Calendar.from_ical(cal.raw(made["id"]))
    assert "ATTENDEE" not in parsed.walk("VEVENT")[0]
    cal.delete(made["id"])
    with pytest.raises(BridgeError):
        cal.create(None, "x", "2027-10-01", repeat="FREQ=DAILY\r\nATTENDEE:mailto:x@example.com")


def test_no_default_calendar_asks(server):
    with pytest.raises(BridgeError, match="which calendar"):
        Sync(server, default_calendar="").create(None, "x", "2027-01-02")


def test_wrong_password_waits(server):
    bad = Sync(server, app_password="aaaa-bbbb-cccc-dddd")
    with pytest.raises(BridgeError, match="refused the calendar sign-in\\."):
        bad.calendars()
    with pytest.raises(BridgeError, match="few minutes ago"):
        bad.calendars()


def test_password_only_goes_to_apple():
    assert _is_icloud("https://caldav.icloud.com/") and _is_icloud("https://p42-caldav.icloud.com:443/1/calendars/")
    for url in ("http://caldav.icloud.com/", "https://caldav.icloud.com.evil.example/", "https://evilicloud.com/", "https://p42-caldav.icloud.com:8443/", "https://caldav.icloud.com@evil.example/"):
        assert not _is_icloud(url)


def test_redirect_away_from_apple_is_refused(server):
    c = Calendars(Settings(USER, PASSWORD, zone=ZONE), server, trusted=lambda url: False)
    with pytest.raises(BridgeError, match="not Apple"):
        asyncio.run(c.calendars())


def test_offset_times_are_converted():
    assert parse_moment("2027-01-06T16:00:00Z", ZONE) == dt.datetime(2027, 1, 6, 8, tzinfo=ZONE)
