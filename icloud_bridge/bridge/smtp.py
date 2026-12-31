"""Hands one finished email to Apple's outgoing mail server. Only outbox.py calls this, after the owner's approval."""

import logging
import smtplib
import ssl
import time

from . import BridgeError
from .config import Settings

log = logging.getLogger("bridge.smtp")

HOST = "smtp.mail.me.com"  # https://support.apple.com/102525
PORT = 587
LOGIN_COOLDOWN = 600


class Unclear(BridgeError):
    """The line broke at the one moment when nobody can tell whether the mail was accepted."""


def _said(code: int, text: bytes | str) -> str:
    text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    return f"{code} " + "".join(c if c.isprintable() else " " for c in text)[:200]


class Sender:
    def __init__(self, settings: Settings, host: str = HOST, port: int = PORT, context: ssl.SSLContext | None = None):
        self.settings = settings
        self.host, self.port = host, port
        self.context = context or ssl.create_default_context()
        self.refused_until = 0.0

    def _connect(self) -> smtplib.SMTP:
        if problem := self.settings.problem:
            raise BridgeError(problem)
        if time.monotonic() < self.refused_until:
            raise BridgeError("Apple refused the sign-in for sending a few minutes ago. Check the app-specific password.")
        smtp = None
        try:
            # The name is fixed so that the mail does not carry this computer's own name.
            smtp = smtplib.SMTP(self.host, self.port, local_hostname="[127.0.0.1]", timeout=60)
            smtp.starttls(context=self.context)  # raises if the server does not offer it, so nothing goes unencrypted
            smtp.login(self.settings.mail_address, self.settings.app_password)
            return smtp
        except smtplib.SMTPAuthenticationError as exc:
            smtp.close()
            if exc.smtp_code >= 500:
                self.refused_until = time.monotonic() + LOGIN_COOLDOWN
            raise BridgeError(
                "Apple refused the sign-in for sending. Check the app-specific password, and put your full iCloud "
                "address in the iCloud Mail address setting."
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            if smtp:
                smtp.close()
            raise BridgeError("Apple's outgoing mail server could not be reached just now.") from exc

    def check(self) -> None:
        """Sign in and leave again. Sends nothing."""
        smtp = self._connect()
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            smtp.close()

    def send(self, sender: str, recipients: list[str], message: bytes) -> None:
        """All recipients or none. A plain BridgeError means that nothing was sent."""
        smtp = self._connect()
        try:
            try:
                code, text = smtp.mail(sender)
                if code != 250:
                    raise BridgeError(f"Apple did not accept the sender address {sender}: {_said(code, text)}")
                for address in recipients:
                    code, text = smtp.rcpt(address)
                    if code not in (250, 251):
                        raise BridgeError(f"Apple did not accept the recipient {address}: {_said(code, text)}")
            except (smtplib.SMTPException, OSError) as exc:
                raise BridgeError("The connection to Apple broke before the mail was handed over.") from exc
            try:
                code, text = smtp.data(message)
            except smtplib.SMTPDataError as exc:  # refused before any of the mail was handed over
                raise BridgeError(f"Apple did not accept the mail: {_said(exc.smtp_code, exc.smtp_error)}") from exc
            except (smtplib.SMTPException, OSError) as exc:
                raise Unclear("The connection broke while the mail was being handed over.") from exc
            if code != 250:
                raise BridgeError(f"Apple did not accept the mail: {_said(code, text)}")
            try:
                smtp.quit()
            except (smtplib.SMTPException, OSError):
                pass  # the mail is already accepted
        finally:
            smtp.close()
