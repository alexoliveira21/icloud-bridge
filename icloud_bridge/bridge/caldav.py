"""iCloud Calendar over CalDAV.

Events that have guests are never changed here, and guests are never added. Apple mails guests about changes,
so this keeps the whole app without any way to send something to another person.
"""

import copy
import datetime as dt
import hashlib
import logging
import re
import ssl
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, unquote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx2
import icalendar
import recurring_ical_events
from dateutil.rrule import rrulestr

from . import BridgeError
from .config import Settings

log = logging.getLogger("bridge.calendar")

HOME = "https://caldav.icloud.com/"
CACHE_SECONDS = 600
MAX_DAYS = 800
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "cs": "http://calendarserver.org/ns/"}
DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
Moment = dt.date | dt.datetime


@dataclass(frozen=True)
class Calendar:
    id: str
    name: str
    url: str
    writable: bool


def _is_icloud(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and parts.port in (None, 443) and (host == "icloud.com" or host.endswith(".icloud.com"))


def is_day(value: Moment) -> bool:
    return not isinstance(value, dt.datetime)


def parse_moment(text: str, zone: ZoneInfo) -> Moment:
    """'2027-01-06' is a day. '2027-01-06T08:00' is a time in `zone`. An offset is honoured, then converted."""
    text = text.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return dt.date.fromisoformat(text)
        value = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise BridgeError(f"{text!r} is not a date like 2027-01-06 or a time like 2027-01-06T08:00.") from exc
    return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)


class Calendars:
    def __init__(self, settings: Settings, home: str = HOME, context: ssl.SSLContext | None = None, trusted=_is_icloud):
        self.settings = settings
        self.home = home
        self.trusted = trusted
        self.context = context or ssl.create_default_context()
        self._cache: list[Calendar] = []
        self._cached_at = -CACHE_SECONDS * 2.0
        self._refused_until = 0.0

    @property
    def zone(self) -> ZoneInfo:
        return self.settings.zone

    # HTTP

    async def _request(self, method: str, url: str, body: str | bytes | None = None, ok=(200, 201, 204, 207), **headers):
        if problem := self.settings.problem:
            raise BridgeError(problem)
        if time.monotonic() < self._refused_until:
            raise BridgeError("Apple refused the calendar sign-in a few minutes ago. Check the app-specific password.")
        headers = {k.replace("_", "-"): v for k, v in headers.items() if v is not None}
        if body is not None:
            headers.setdefault("Content-Type", "application/xml; charset=utf-8")
        try:
            async with httpx2.AsyncClient(verify=self.context, timeout=30, follow_redirects=False, trust_env=False) as http:
                for _ in range(4):
                    # The password goes to Apple and nowhere else, whatever an answer points at.
                    if not self.trusted(url):
                        raise BridgeError("The calendar server pointed somewhere that is not Apple, so I stopped.")
                    reply = await http.request(
                        method, url, content=body, headers=headers,
                        auth=(self.settings.apple_id, self.settings.app_password),
                    )
                    if reply.status_code not in (301, 302, 307, 308):
                        break
                    url = urljoin(url, reply.headers.get("location", ""))
        except httpx2.HTTPError as exc:
            raise BridgeError("iCloud Calendar could not be reached just now. Try again shortly.") from exc
        if reply.status_code == 401:
            self._refused_until = time.monotonic() + CACHE_SECONDS
            raise BridgeError("Apple refused the calendar sign-in. Check the Apple Account email and the app-specific password.")
        if reply.status_code == 404:
            raise BridgeError("That event or calendar is no longer there. List the events again.")
        if reply.status_code == 412:
            raise BridgeError("That event was changed somewhere else in the meantime. Read it again first.")
        if reply.status_code not in ok:
            log.warning("iCloud Calendar answered %s to %s.", reply.status_code, method)
            raise BridgeError(f"iCloud Calendar did not accept that (error {reply.status_code}).")
        return reply

    async def _multistatus(self, method: str, url: str, body: str, depth: str) -> tuple[str, list[ET.Element]]:
        reply = await self._request(method, url, body, Depth=depth)
        try:
            return str(reply.url), ET.fromstring(reply.content).findall("d:response", NS)
        except ET.ParseError as exc:
            raise BridgeError("iCloud Calendar sent an answer that could not be read.") from exc

    # Calendars

    async def _href(self, url: str, prop: str) -> str:
        body = f'<d:propfind xmlns:d="DAV:" xmlns:c="{NS["c"]}"><d:prop><{prop}/></d:prop></d:propfind>'
        base, responses = await self._multistatus("PROPFIND", url, body, "0")
        for response in responses:
            found = response.find(f".//{prop}/d:href", NS)
            if found is not None and found.text:
                return urljoin(base, found.text.strip())
        raise BridgeError("iCloud Calendar did not say where this account's calendars are.")

    async def calendars(self, fresh: bool = False) -> list[Calendar]:
        if not fresh and self._cache and time.monotonic() - self._cached_at < CACHE_SECONDS:
            return self._cache
        home = await self._href(await self._href(self.home, "d:current-user-principal"), "c:calendar-home-set")
        body = (
            f'<d:propfind xmlns:d="DAV:" xmlns:c="{NS["c"]}"><d:prop><d:displayname/><d:resourcetype/>'
            "<d:current-user-privilege-set/><c:supported-calendar-component-set/></d:prop></d:propfind>"
        )
        base, responses = await self._multistatus("PROPFIND", home, body, "1")
        found = []
        for response in responses:
            kind = response.find(".//d:resourcetype", NS)
            subscribed = kind is not None and kind.find("cs:subscribed", NS) is not None
            if kind is None or (kind.find("c:calendar", NS) is None and not subscribed):
                continue
            parts = [c.get("name") for c in response.iterfind(".//c:supported-calendar-component-set/c:comp", NS)]
            if parts and "VEVENT" not in parts:
                continue
            url = urljoin(base, response.findtext("d:href", "", NS).strip()).rstrip("/") + "/"
            rights = {p.tag for e in response.iterfind(".//d:privilege", NS) for p in e}
            can_write = not rights or bool(rights & {"{DAV:}all", "{DAV:}write", "{DAV:}write-content"})
            name = (response.findtext(".//d:displayname", "", NS) or "").strip() or "Untitled"
            found.append(Calendar(hashlib.sha256(urlsplit(url).path.encode()).hexdigest()[:10], name, url, can_write and not subscribed))
        self._cache, self._cached_at = found, time.monotonic()
        return found

    async def pick(self, wanted: str) -> Calendar:
        """One calendar by id or by name."""
        for fresh in (False, True):
            every = await self.calendars(fresh)
            exact = [c for c in every if c.id == wanted]
            named = exact or [c for c in every if c.name.casefold() == wanted.strip().casefold()]
            if len(named) == 1:
                return named[0]
            if named:
                raise BridgeError(f"There is more than one calendar called {wanted!r}. Use its id from list_calendars.")
        names = ", ".join(c.name for c in every)
        raise BridgeError(f"There is no calendar called {wanted!r}. The calendars are: {names}.")

    # Reading

    def _show(self, value: Moment) -> str:
        if is_day(value):
            return value.isoformat()
        value = value.replace(tzinfo=self.zone) if value.tzinfo is None else value.astimezone(self.zone)
        return value.isoformat(timespec="minutes")

    def _describe(self, event: icalendar.Event, calendar: Calendar, event_id: str, recurring: bool, full: bool) -> dict:
        start, end = _span(event)
        text = lambda key: str(event.get(key) or "").strip()  # noqa: E731
        day = is_day(start)
        result = {
            "id": event_id,
            "calendar": calendar.name,
            "title": text("SUMMARY") or "(no title)",
            "start": self._show(start),
            # Files store the day after an all-day event ends. People mean the last day.
            "end": self._show(max(start, end - dt.timedelta(days=1)) if day else end),
            "all_day": day,
        }
        if text("LOCATION"):
            result["location"] = text("LOCATION")[:500]
        if text("STATUS").upper() == "CANCELLED":
            result["cancelled"] = True
        if recurring:
            result["repeats"] = True
            if "RECURRENCE-ID" in event:
                result["occurrence"] = self._show(event.decoded("RECURRENCE-ID"))
        guests = _people(event)
        if guests:
            result["guests"] = guests if full else len(guests)
        notes = text("DESCRIPTION")
        if notes:
            result["notes"] = notes[:10_000] if full else notes[:200]
        if full:
            if text("URL"):
                result["url"] = text("URL")[:1000]
            if "RRULE" in event:
                result["repeat_rule"] = event["RRULE"].to_ical().decode()
            result["reminders_minutes_before"] = _reminders(event)
            result["can_change"] = calendar.writable and not guests
        return result

    def _id(self, calendar: Calendar, url: str) -> str:
        return f"{calendar.id}/{unquote(urlsplit(url).path.rsplit('/', 1)[-1])}"

    async def events(self, start: Moment, end: Moment, calendar: str | None = None, query: str | None = None) -> list[dict]:
        """Events that overlap [start, end), repeats included, soonest first."""
        first, last = (_midnight(v, self.zone) for v in (start, end))
        if not first < last <= first + dt.timedelta(days=MAX_DAYS):
            raise BridgeError(f"The end must come after the start, by at most {MAX_DAYS} days.")
        stamp = lambda v: v.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")  # noqa: E731
        body = (
            f'<c:calendar-query xmlns:d="DAV:" xmlns:c="{NS["c"]}"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{stamp(first - dt.timedelta(days=1))}" end="{stamp(last + dt.timedelta(days=1))}"/>'
            "</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
        )
        words = (query or "").casefold().split()
        found = []
        for cal in [await self.pick(calendar)] if calendar else await self.calendars():
            base, responses = await self._multistatus("REPORT", cal.url, body, "1")
            for response in responses:
                data = response.findtext(".//c:calendar-data", None, NS)
                if not data:
                    continue
                url = urljoin(base, response.findtext("d:href", "", NS).strip())
                try:
                    parsed = icalendar.Calendar.from_ical(data)
                    recurring = _is_recurring(parsed)
                    hits = recurring_ical_events.of(parsed, skip_bad_series=True).between(first, last)
                    for event in hits:
                        item = self._describe(event, cal, self._id(cal, url), recurring, full=False)
                        haystack = " ".join(str(event.get(k) or "") for k in ("SUMMARY", "LOCATION", "DESCRIPTION")).casefold()
                        if all(word in haystack for word in words):
                            found.append((_midnight(_span(event)[0], self.zone), item))
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    log.warning("Skipped an event that could not be read (%s).", type(exc).__name__)
        found.sort(key=lambda pair: pair[0])
        return [item for _, item in found]

    async def _load(self, event_id: str) -> tuple[Calendar, str, str | None, icalendar.Calendar]:
        cal_id, _, name = event_id.partition("/")
        if not name or "/" in name or name in (".", ".."):
            raise BridgeError("That is not an event id. Use an id from list_events.")
        calendar = await self.pick(cal_id)
        url = calendar.url + quote(name, safe="@:+,;=!$&'()*~-._")
        reply = await self._request("GET", url)
        try:
            return calendar, url, reply.headers.get("etag"), icalendar.Calendar.from_ical(reply.text)
        except ValueError as exc:
            raise BridgeError("That event could not be read.") from exc

    async def get(self, event_id: str) -> dict:
        calendar, _, _, parsed = await self._load(event_id)
        return self._describe(_master(parsed), calendar, event_id, _is_recurring(parsed), full=True)

    # Changing

    async def _put(self, url: str, parsed: icalendar.Calendar, **condition) -> None:
        parsed.add_missing_timezones()
        await self._request("PUT", url, parsed.to_ical(), Content_Type="text/calendar; charset=utf-8", **condition)

    def _writable(self, calendar: Calendar, parsed: icalendar.Calendar | None = None) -> None:
        if not calendar.writable:
            raise BridgeError(f"The calendar {calendar.name!r} is read-only.")
        if parsed is not None and any(_people(e) or "ORGANIZER" in e for e in parsed.walk("VEVENT")):
            raise BridgeError("That event has guests, and Apple would mail them. Change it in the Calendar app instead.")

    def _apply(self, event: icalendar.Event, changes: dict) -> None:
        """Set the given fields. An empty string clears a text field."""
        for key, field in (("SUMMARY", "title"), ("LOCATION", "location"), ("DESCRIPTION", "notes"), ("URL", "url")):
            value = changes.get(field)
            if value is not None:
                event.pop(key, None)
                if value.strip():
                    event.add(key, value.strip())
        if changes.get("start") or changes.get("end"):
            old_start, old_end = _span(event) if "DTSTART" in event else (None, None)
            start = parse_moment(changes["start"], self.zone) if changes.get("start") else old_start
            if changes.get("end"):
                end = parse_moment(changes["end"], self.zone)
                if is_day(start) != is_day(end):
                    raise BridgeError("Give both start and end as days, or both as times.")
                if is_day(end):
                    end += dt.timedelta(days=1)
            elif old_start is not None and is_day(old_start) == is_day(start):
                end = start + (old_end - old_start)
            else:
                end = start + (dt.timedelta(days=1) if is_day(start) else dt.timedelta(hours=1))
            if end <= start:
                raise BridgeError("The end must come after the start.")
            for key in ("DTSTART", "DTEND", "DURATION"):
                event.pop(key, None)
            event.add("DTSTART", start)
            event.add("DTEND", end)
        if changes.get("repeat") is not None:
            event.pop("RRULE", None)
            if changes["repeat"].strip():
                event.add("RRULE", _rule(changes["repeat"], event.decoded("DTSTART")))
        if changes.get("reminder_minutes") is not None:
            event.subcomponents = [c for c in event.subcomponents if c.name != "VALARM"]
            if changes["reminder_minutes"] >= 0:
                alarm = icalendar.Alarm()
                alarm.add("ACTION", "DISPLAY")
                alarm.add("DESCRIPTION", "Reminder")
                alarm.add("TRIGGER", dt.timedelta(minutes=-changes["reminder_minutes"]))
                alarm.add("UID", str(uuid.uuid4()).upper())
                event.add_component(alarm)
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        for key in ("DTSTAMP", "LAST-MODIFIED"):
            event.pop(key, None)
            event.add(key, now)

    async def create(self, calendar: str | None, title: str, start: str, **changes) -> dict:
        wanted = calendar or self.settings.default_calendar
        if not wanted:
            names = ", ".join(c.name for c in await self.calendars() if c.writable)
            raise BridgeError(f"Say which calendar to use: {names}.")
        cal = await self.pick(wanted)
        self._writable(cal)
        if not title.strip():
            raise BridgeError("The event needs a title.")
        event = icalendar.Event()
        name = str(uuid.uuid4()).upper()
        event.add("UID", name)
        event.add("CREATED", dt.datetime.now(dt.UTC).replace(microsecond=0))
        event.add("SEQUENCE", 0)
        self._apply(event, {**changes, "title": title, "start": start})
        parsed = icalendar.Calendar()
        parsed.add("VERSION", "2.0")
        parsed.add("PRODID", "-//iCloud Bridge//EN")
        parsed.add("CALSCALE", "GREGORIAN")
        parsed.add_component(event)
        await self._put(f"{cal.url}{name}.ics", parsed, If_None_Match="*")
        return await self.get(f"{cal.id}/{name}.ics")

    async def update(self, event_id: str, occurrence: str | None = None, whole_series: bool = False, **changes) -> dict:
        if all(value is None for value in changes.values()):
            raise BridgeError("Say what to change.")
        calendar, url, etag, parsed = await self._load(event_id)
        self._writable(calendar, parsed)
        master = _master(parsed)
        _which(parsed, occurrence, whole_series)
        if occurrence:
            if changes.get("repeat") is not None:
                raise BridgeError("The repeat rule belongs to the whole series, not to one date.")
            target = self._override(parsed, master, occurrence)
        else:
            target = master
            if _is_recurring(parsed) and (changes.get("start") or changes.get("end") or changes.get("repeat") is not None):
                if len(parsed.walk("VEVENT")) > 1 or "EXDATE" in master or "RDATE" in master:
                    raise BridgeError(
                        "Some dates of this series were changed or removed one by one, and moving the whole series "
                        "would lose track of them. Change it in the Calendar app, or change single dates here."
                    )
        self._apply(target, changes)
        if target is master and "RRULE" in master and changes.get("start"):
            _rule(master["RRULE"].to_ical().decode(), master.decoded("DTSTART"))  # still fits the new day?
        sequence = int(target.get("SEQUENCE", 0)) + 1
        target.pop("SEQUENCE", None)
        target.add("SEQUENCE", sequence)
        await self._put(url, parsed, If_Match=etag)
        _, _, _, after = await self._load(event_id)
        if occurrence:
            when = target.decoded("RECURRENCE-ID")
            shown = next((e for e in after.walk("VEVENT") if "RECURRENCE-ID" in e and _same(e.decoded("RECURRENCE-ID"), when)), None)
            if shown is None:
                raise BridgeError("iCloud took the change but does not show it yet. List the events to check.")
            return self._describe(shown, calendar, event_id, True, full=True)
        return self._describe(_master(after), calendar, event_id, _is_recurring(after), full=True)

    async def delete(self, event_id: str, occurrence: str | None = None, whole_series: bool = False) -> dict:
        calendar, url, etag, parsed = await self._load(event_id)
        self._writable(calendar, parsed)
        master = _master(parsed)
        _which(parsed, occurrence, whole_series)
        gone = self._describe(master, calendar, event_id, _is_recurring(parsed), full=True)
        if not occurrence:
            await self._request("DELETE", url, If_Match=etag)
            return {"deleted": gone}
        target = self._override(parsed, master, occurrence)
        gone = self._describe(target, calendar, event_id, True, full=True)
        parsed.subcomponents.remove(target)
        master.add("EXDATE", target.decoded("RECURRENCE-ID"))
        sequence = int(master.get("SEQUENCE", 0)) + 1
        master.pop("SEQUENCE", None)
        master.add("SEQUENCE", sequence)
        await self._put(url, parsed, If_Match=etag)
        return {"deleted": gone}

    def _override(self, parsed: icalendar.Calendar, master: icalendar.Event, occurrence: str) -> icalendar.Event:
        """The separate entry for one date of a series, made if it is not there yet."""
        wanted = parse_moment(occurrence, self.zone)
        for event in parsed.walk("VEVENT"):
            if "RECURRENCE-ID" in event and _same(event.decoded("RECURRENCE-ID"), wanted):
                return event
        around = _midnight(wanted, self.zone)
        day = dt.timedelta(days=1)
        for hit in recurring_ical_events.of(parsed).between(around - day, around + day):
            if "RECURRENCE-ID" in hit and _same(hit.decoded("RECURRENCE-ID"), wanted):
                break
        else:
            raise BridgeError("The series has no such date. Use the occurrence value from list_events.")
        start, end = _span(master)
        # Write the date the way the series itself does: same kind, same time zone.
        original = wanted if is_day(start) else (wanted.astimezone(start.tzinfo) if start.tzinfo else wanted.replace(tzinfo=None))
        event = copy.deepcopy(master)
        for key in ("RRULE", "RDATE", "EXDATE", "DTSTART", "DTEND", "DURATION"):
            event.pop(key, None)
        event.add("RECURRENCE-ID", original)
        event.add("DTSTART", original)
        event.add("DTEND", original + (end - start))
        parsed.add_component(event)
        return event

    async def check(self) -> int:
        """Raises if iCloud Calendar does not work with these settings. Returns how many calendars there are."""
        self._refused_until = 0.0
        return len(await self.calendars(fresh=True))


def _midnight(value: Moment, zone: ZoneInfo) -> dt.datetime:
    """A comparable moment for a day or a time."""
    if is_day(value):
        return dt.datetime(value.year, value.month, value.day, tzinfo=zone)
    return value.replace(tzinfo=zone) if value.tzinfo is None else value


def _same(a: Moment, b: Moment) -> bool:
    if is_day(a) != is_day(b):
        return False
    if is_day(a):
        return a == b
    if a.tzinfo is None or b.tzinfo is None:
        return a.replace(tzinfo=None) == b.replace(tzinfo=None)
    return a == b


def _span(event: icalendar.Event) -> tuple[Moment, Moment]:
    start = event.decoded("DTSTART")
    if "DTEND" in event:
        return start, event.decoded("DTEND")
    if "DURATION" in event:
        return start, start + event.decoded("DURATION")
    return start, start + dt.timedelta(days=1 if is_day(start) else 0)


def _master(parsed: icalendar.Calendar) -> icalendar.Event:
    events = parsed.walk("VEVENT")
    if not events:
        raise BridgeError("That is not an event.")
    return next((e for e in events if "RECURRENCE-ID" not in e), events[0])


def _is_recurring(parsed: icalendar.Calendar) -> bool:
    return any("RRULE" in e or "RDATE" in e or "RECURRENCE-ID" in e for e in parsed.walk("VEVENT"))


def _which(parsed: icalendar.Calendar, occurrence: str | None, whole_series: bool) -> None:
    """A repeating event needs a clear choice between one date and all of them."""
    if occurrence and whole_series:
        raise BridgeError("Choose either one occurrence or the whole series, not both.")
    if occurrence and not _is_recurring(parsed):
        raise BridgeError("That event does not repeat, so leave out occurrence.")
    if _is_recurring(parsed) and not occurrence and not whole_series:
        raise BridgeError(
            "That event repeats. Pass occurrence (from list_events) for one date, or whole_series=true for all of them."
        )


def _people(event: icalendar.Event) -> list[str]:
    value = event.get("ATTENDEE", [])
    people = value if isinstance(value, list) else [value]
    return [str(p.params.get("CN") or str(p).removeprefix("mailto:"))[:200] for p in people][:100]


def _reminders(event: icalendar.Event) -> list[int]:
    result = []
    for alarm in event.walk("VALARM"):
        trigger = alarm.decoded("TRIGGER") if "TRIGGER" in alarm else None
        if isinstance(trigger, dt.timedelta) and trigger <= dt.timedelta(0):
            result.append(int(-trigger.total_seconds() // 60))
    return sorted(set(result))


def _rule(text: str, start: Moment) -> icalendar.vRecur:
    text = text.strip().upper().removeprefix("RRULE:")
    try:
        rule = icalendar.vRecur.from_ical(text)
        if "FREQ" not in rule or rule["FREQ"][0] not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
            raise ValueError
        naive = dt.datetime(start.year, start.month, start.day)
        check = re.sub(r"(UNTIL=\d{8})T\d{6}Z?", r"\1", text)
        first = next(iter(rrulestr(check, dtstart=naive)), None)
    except (ValueError, TypeError, KeyError) as exc:
        raise BridgeError("That repeat rule is not valid. Use a rule like FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10.") from exc
    if first != naive:
        raise BridgeError(f"The repeat rule does not include the first day, {start.strftime('%A, %B %d')}. Make them match.")
    return rule
