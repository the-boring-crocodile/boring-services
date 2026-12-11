"""Private local status. A connected line alone never marks a backend ready."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

log = logging.getLogger(__name__)
INTERVAL = 10
FUTURE_SKEW_SECONDS = 2  # tolerate a small backward adjustment of wall time


def _status_path(config: Path) -> Path:
    return config.with_name(config.name + ".status")


def read_status(config: Path) -> dict:
    try:
        detail = json.loads(_status_path(config).read_text(encoding="utf-8"))
        updated = detail.get("updated") if isinstance(detail, dict) else None
        if type(updated) not in (int, float) or not math.isfinite(updated):
            return {"state": "unavailable"}
        age = time.time() - updated
    except (OSError, ValueError, OverflowError):
        return {"state": "unavailable"}
    if not -FUTURE_SKEW_SECONDS <= age <= 3 * INTERVAL:
        return {"state": "stale"}
    return {**detail, "state": "current"}


class Status:
    def __init__(self, names: Iterable[str], config: Path | None = None) -> None:
        self.path = _status_path(config) if config is not None else None
        self.connected = False
        self.backends = {name: "unchecked" for name in names}
        self.crashes: dict[str, tuple[int, float]] = {}
        self.write_error = False

    def cooling(self, name: str) -> bool:
        return name in self.crashes and time.monotonic() < self.crashes[name][1]

    def answered(self, name: str, *, recovered: bool = False) -> None:
        if recovered:
            self.crashes.pop(name, None)
        if self.backends[name] != "answered":
            self.backends[name] = "answered"
            self.publish()

    def failed(self, name: str, stdio: bool) -> None:
        if stdio:
            count, _ = self.crashes.get(name, (0, 0))
            count = min(count + 1, 6)
            self.crashes[name] = count, time.monotonic() + 2 ** (count - 1)
        self.backends[name] = "failed"
        self.publish()

    def connection(self, connected: bool) -> None:
        self.connected = connected
        self.backends = dict.fromkeys(self.backends, "unchecked")
        self.publish()

    def publish(self) -> None:
        if self.path is None:
            return
        try:
            fd, name = tempfile.mkstemp(prefix=".tender-status-", dir=self.path.parent)
            temporary = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump({"connected": self.connected, "backends": self.backends, "updated": time.time()}, out)
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
            self.write_error = False
        except OSError:
            if not self.write_error:
                log.warning("could not publish local Tender status")
                self.write_error = True

    async def heartbeat(self) -> None:
        if self.path is None:
            return
        while True:
            self.publish()
            await asyncio.sleep(INTERVAL)
