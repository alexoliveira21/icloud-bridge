"""The small file of sign-in state. Tokens are kept only as SHA-256 hashes."""

import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, Any] = json.loads(path.read_text())
        except FileNotFoundError:
            self.data = {}
        except ValueError:
            # A damaged file means nobody is connected. That is the safe reading.
            self.data = {}
        self.data.setdefault("grants", {})
        if not self.data.get("key"):
            self.data["key"] = secrets.token_hex(32)
            self.save()

    @property
    def key(self) -> bytes:
        return bytes.fromhex(self.data["key"])

    @property
    def grants(self) -> dict[str, dict[str, Any]]:
        return self.data["grants"]

    def save(self) -> None:
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")  # created 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
