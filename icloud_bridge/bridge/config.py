"""Settings, read once at start from the options Home Assistant saved."""

import json
import os
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from . import BridgeError

# Apple's app-specific passwords are four groups of four lowercase letters.
APP_PASSWORD = re.compile(r"[a-z]{4}-?[a-z]{4}-?[a-z]{4}-?[a-z]{4}")


@dataclass(frozen=True)
class Settings:
    apple_id: str
    app_password: str = field(repr=False)
    mail_username: str = ""
    default_calendar: str = ""
    allow_calendar_changes: bool = True
    only_claude_addresses: bool = True
    allow_email_writing: bool = True
    daily_send_limit: int = 20
    zone: ZoneInfo = ZoneInfo("UTC")

    @property
    def mail_address(self) -> str:
        """The full address that mail goes out from."""
        return self.mail_username or self.apple_id

    @property
    def problem(self) -> str | None:
        """Why these settings cannot be used, or None."""
        if not self.apple_id or not self.app_password:
            return "Add your Apple Account email and an app-specific password on the Configuration tab, then restart."
        if not APP_PASSWORD.fullmatch(self.app_password):
            # Refuse before anything is sent, so a normal Apple password never leaves this app.
            return (
                "That is not an app-specific password, so it was not used. It should look like abcd-efgh-ijkl-mnop. "
                "Do not use your normal Apple password here."
            )
        return None


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return ZoneInfo("UTC")


def _limit(value) -> int:
    try:
        return max(1, min(int(value), 100))
    except (TypeError, ValueError):
        return 20


def load(raw: str) -> Settings:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BridgeError("The app's settings could not be read.") from exc
    return Settings(
        apple_id=str(data.get("apple_id") or "").strip(),
        app_password=str(data.get("app_password") or "").strip().lower(),
        mail_username=str(data.get("mail_username") or "").strip(),
        default_calendar=str(data.get("default_calendar") or "").strip(),
        allow_calendar_changes=bool(data.get("allow_calendar_changes", True)),
        only_claude_addresses=bool(data.get("only_claude_addresses", True)),
        allow_email_writing=bool(data.get("allow_email_writing", True)),
        daily_send_limit=_limit(data.get("daily_send_limit")),
        zone=_zone(os.environ.get("TZ")),
    )
