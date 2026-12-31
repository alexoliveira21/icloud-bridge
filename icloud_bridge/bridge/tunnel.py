"""Runs Tailscale inside this app and opens one door: public port 443 to this app's own server.

It uses Tailscale's userspace mode, so it needs no special rights and joins nothing else to the network.
"""

import asyncio
import datetime as dt
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("bridge.tunnel")

HOSTNAME = "pi-bridge"
LINK = re.compile(r"https://login\.tailscale\.com/[A-Za-z0-9/_?=&.%-]+")


@dataclass
class State:
    # starting, sign_in, approve_device, turn_on, ready
    stage: str = "starting"
    link: str | None = None
    host: str | None = None
    key_expires: dt.datetime | None = None
    problem: str | None = None


class Tunnel:
    def __init__(self, state_dir: Path, run_dir: Path, target: str, bin_dir: str = "/usr/local/bin"):
        self.state_dir = state_dir
        self.control = run_dir / "tailscaled.sock"
        self.target = target
        self.daemon_path = f"{bin_dir}/tailscaled"
        self.cli_path = f"{bin_dir}/tailscale"
        self.state = State()
        self.changed = asyncio.Event()

    async def _cli(self, *args: str, timeout: float = 20) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            self.cli_path, f"--socket={self.control}", *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        chunks: list[bytes] = []

        async def read() -> None:
            assert process.stdout is not None
            while chunk := await process.stdout.read(4096):
                chunks.append(chunk)

        try:
            await asyncio.wait_for(asyncio.gather(read(), process.wait()), timeout)
        except TimeoutError:
            pass  # some commands wait for the person; what they printed so far is what matters
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode or 0, b"".join(chunks).decode(errors="replace")

    def _set(self, **changes) -> None:
        new = State(**{**self.state.__dict__, "problem": None, "link": None, **changes})
        if new != self.state:
            if new.stage != self.state.stage:
                log.info("Tailscale: %s", new.stage.replace("_", " "))
            self.state = new
            self.changed.set()

    async def step(self) -> float:
        """Look at where things stand and do the next thing. Returns how long to wait before looking again."""
        _, text = await self._cli("status", "--json", "--peers=false")
        try:
            status = json.loads(text[text.index("{") :])
        except ValueError:
            self._set(stage="starting")
            return 2
        backend = status.get("BackendState")
        if backend in ("NeedsLogin", "Stopped"):
            link = status.get("AuthURL") or ""
            if not LINK.fullmatch(link):
                # Asks Tailscale for a sign-in link. It then waits for the person, so it is cut short.
                _, text = await self._cli(
                    "up", f"--hostname={HOSTNAME}", "--accept-dns=false", "--accept-routes=false", "--reset", timeout=12
                )
                found = LINK.search(text)
                link = found[0] if found else ""
            self._set(stage="sign_in", link=link or None, host=None)
            return 4
        if backend == "NeedsMachineAuth":
            self._set(stage="approve_device", link="https://login.tailscale.com/admin/machines")
            return 5
        if backend != "Running":
            self._set(stage="starting")
            return 2

        me = status.get("Self") or {}
        host = (me.get("DNSName") or "").rstrip(".").lower()
        expiry = me.get("KeyExpiry")
        expires = dt.datetime.fromisoformat(expiry) if expiry else None
        if not host:
            self._set(stage="turn_on", problem="Turn on MagicDNS in Tailscale's DNS settings.",
                      link="https://login.tailscale.com/admin/dns")
            return 10
        if not await self._is_open(host):
            _, text = await self._cli("funnel", "--bg", "--yes", "--https=443", self.target, timeout=12)
            if not await self._is_open(host):
                found = LINK.search(text)
                problem = None if found else (text.strip().splitlines() or ["Tailscale gave no reason."])[-1][:300]
                self._set(stage="turn_on", link=found[0] if found else None, host=host, key_expires=expires, problem=problem)
                return 4 if found else 15
        self._set(stage="ready", host=host, key_expires=expires)
        return 30

    async def _is_open(self, host: str) -> bool:
        _, text = await self._cli("funnel", "status", "--json")
        try:
            config = json.loads(text[text.index("{") :])
        except ValueError:
            return False
        door = f"{host}:443"
        site = ((config.get("Web") or {}).get(door) or {}).get("Handlers") or {}
        return bool((config.get("AllowFunnel") or {}).get(door)) and site == {"/": {"Proxy": self.target}}

    async def _watch(self) -> None:
        while True:
            try:
                wait = await self.step()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning("Could not check Tailscale (%s).", type(exc).__name__)
                wait = 10
            await asyncio.sleep(wait)

    async def run(self) -> None:
        """Keep the Tailscale daemon running until cancelled."""
        while True:
            self.control.unlink(missing_ok=True)
            daemon = await asyncio.create_subprocess_exec(
                self.daemon_path,
                "--tun=userspace-networking",
                f"--statedir={self.state_dir}",
                f"--socket={self.control}",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,  # chatty, and it names the devices on the network
                stderr=asyncio.subprocess.DEVNULL,
            )
            watcher = asyncio.create_task(self._watch())
            try:
                code = await daemon.wait()
                log.warning("Tailscale stopped (%s). Starting it again.", code)
                self._set(stage="starting")
            finally:
                watcher.cancel()
                if daemon.returncode is None:
                    daemon.terminate()
                    try:
                        await asyncio.wait_for(daemon.wait(), 5)
                    except TimeoutError:
                        daemon.kill()
            await asyncio.sleep(5)
