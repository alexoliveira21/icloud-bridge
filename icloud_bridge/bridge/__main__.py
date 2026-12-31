"""Starts everything. Reads the settings as root, then gives up root for good."""

import asyncio
import logging
import os
import pwd
import signal
import sys
from pathlib import Path

import anyio.to_thread
import uvicorn

from . import BridgeError, config, panel, public, tools
from .caldav import Calendars
from .mail import Mail
from .oauth import Pairing, Provider
from .outbox import Outbox
from .smtp import Sender
from .store import Store
from .tunnel import Tunnel

log = logging.getLogger("bridge")

DATA = Path("/data")
RUN = Path("/run/bridge")
USER = "bridge"
# Tailscale's userspace mode passes calls from the owner's other Tailscale devices to 127.0.0.1. Listening on a
# different loopback address means that the only way in is the one door Tailscale is told to open.
DOOR = ("127.0.0.2", 8098)


def drop_root() -> None:
    """Hand the app's own folders to an ordinary user and become that user."""
    user = pwd.getpwnam(USER)
    for folder in (DATA / "state", DATA / "tailscale", RUN):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in (folder, *folder.rglob("*")):
            os.chown(path, user.pw_uid, user.pw_gid, follow_symlinks=False)
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    # Child processes get only what they need. Home Assistant's own token is not among it.
    keep = {k: os.environ[k] for k in ("PATH", "TZ") if k in os.environ}
    os.environ.clear()
    os.environ.update(keep, HOME=str(DATA / "tailscale"))


def _server(app, **where) -> uvicorn.Server:
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="warning", access_log=False, server_header=False, proxy_headers=False,
            timeout_graceful_shutdown=3, limit_concurrency=64, **where,
        )
    )
    server.install_signal_handlers = lambda: None
    return server


class App:
    def __init__(self, settings: config.Settings, tunnel: Tunnel, state_file: Path, door: tuple[str, int]):
        self.settings = settings
        self.tunnel = tunnel
        self.door = door
        self.store = Store(state_file)
        self.pairing = Pairing()
        self.health = panel.Health()
        self.mail = Mail(settings)
        self.calendars = Calendars(settings)
        self.sender = Sender(settings)
        self.outbox = Outbox(settings, self.store, self.mail, self.sender) if settings.allow_email_writing else None

    async def check(self) -> None:
        if self.settings.problem or self.health.busy:
            return
        self.health.busy = True
        self.health.fine.clear()
        self.health.mail = self.health.calendar = self.health.sending = None

        async def mail() -> None:
            self.mail.refused_until = 0.0
            await anyio.to_thread.run_sync(self.mail.check)
            self.health.fine.add("mail")

        async def calendar() -> None:
            count = await self.calendars.check()
            self.health.calendar = f"{count} calendars"
            self.health.fine.add("calendar")

        async def sending() -> None:  # signs in and out again, and sends nothing
            self.sender.refused_until = 0.0
            await anyio.to_thread.run_sync(self.sender.check)
            self.health.fine.add("sending")

        tests = [("mail", mail), ("calendar", calendar)] + ([("sending", sending)] if self.outbox else [])
        for name, test in tests:
            try:
                await test()
                log.info("Apple %s: works.", name)
            except BridgeError as exc:
                setattr(self.health, name, str(exc))
                log.warning("Apple %s: %s", name, exc)
            except Exception as exc:
                setattr(self.health, name, "Something went wrong. The log has the kind of error.")
                log.error("Apple %s: %s", name, type(exc).__name__)
        self.health.busy = False

    async def check_soon(self) -> None:
        self._checking = asyncio.create_task(self.check())
        await asyncio.sleep(0)

    def disconnect(self, grant_id: str | None) -> None:
        if grant_id in self.store.grants:
            del self.store.grants[grant_id]
            self.store.save()
            if self.outbox:  # what that connection wrote goes with it
                for draft in self.outbox.waiting():
                    self.outbox.decline(draft)
            log.info("A connection to Claude was removed.")

    async def serve_public(self) -> None:
        """Serve the public app for as long as the web address stays the same, and rebuild it when it changes."""
        host, server, task = None, None, None
        try:
            while True:
                self.tunnel.changed.clear()
                current = self.tunnel.state.host
                if task and task.done():
                    task.result()
                    raise RuntimeError("the public server stopped")
                if current and current != host:
                    if server and task:
                        server.should_exit = True
                        await task
                    host = current
                    url = f"https://{host}"
                    provider = Provider(self.store, self.pairing, url)
                    app = public.build(
                        lambda s, url=url: tools.register(s, self.settings, self.mail, self.calendars, self.outbox, url),
                        provider, self.settings.only_claude_addresses, self.outbox,
                    )
                    server = _server(app, host=self.door[0], port=self.door[1])
                    task = asyncio.create_task(server.serve())
                try:
                    await asyncio.wait_for(self.tunnel.changed.wait(), 10)
                except TimeoutError:
                    pass
        finally:
            if server and task and not task.done():
                server.should_exit = True
                await asyncio.wait([task], timeout=5)

    async def run(self, panel_port: int = 8099) -> None:
        page = panel.build(
            self.settings, self.store, self.pairing, self.tunnel, self.health, self.check_soon, self.disconnect,
            self.outbox,
        )
        await self.check_soon()
        inside = _server(page, host="0.0.0.0", port=panel_port)
        jobs = [asyncio.create_task(job) for job in (inside.serve(), self.tunnel.run(), self.serve_public())]
        stop = asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(number, stop.set)
        stopper = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait([stopper, *jobs], return_when=asyncio.FIRST_COMPLETED)
        inside.should_exit = True
        for job in jobs[1:]:
            job.cancel()
        await asyncio.wait(jobs, timeout=8)
        if self.outbox:
            await self.outbox.settle()
        if stopper not in done:
            failed = next(job for job in jobs if job in done)
            error = None if failed.cancelled() else failed.exception()
            log.error("Stopped because of an error: %s", type(error).__name__ if error else "a part ended early")
            sys.exit(1)  # Home Assistant's Watchdog switch starts the app again


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    for noisy in ("httpx2", "httpcore2", "mcp", "uvicorn"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    os.umask(0o077)
    settings = config.load((DATA / "options.json").read_text())
    if os.getuid() == 0:
        drop_root()
    if settings.problem:
        log.warning(settings.problem)
    tunnel = Tunnel(DATA / "tailscale", RUN, "http://{}:{}".format(*DOOR))
    asyncio.run(App(settings, tunnel, DATA / "state" / "bridge.json", DOOR).run())


if __name__ == "__main__":
    main()
