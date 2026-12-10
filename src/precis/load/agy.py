"""agy (Antigravity): ``agy usage --json``, the CLI's own quota readout."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime
from typing import Any

from precis.load.readings import WindowReading, reading, unknown

SOURCE = "agy usage --json"
TIMEOUT_S = 20


class AgyProbe:
    vendor = "agy"

    def __init__(
        self,
        run: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._run, self._which = run, which

    def _fail(self, reason: str) -> list[WindowReading]:
        return [unknown(self.vendor, "usage", SOURCE, reason)]

    def read(self, now: datetime) -> list[WindowReading]:
        exe = self._which("agy")
        if exe is None:
            return self._fail("agy binary not found")
        try:
            done = self._run(
                [exe, "usage", "--json"],
                capture_output=True,
                timeout=TIMEOUT_S,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return self._fail(f"agy usage timed out after {TIMEOUT_S}s")
        except OSError as exc:
            return self._fail(f"agy could not run ({type(exc).__name__})")
        if done.returncode != 0:
            return self._fail(f"agy usage exited {done.returncode}")
        try:
            body = done.stdout
            if isinstance(body, bytes):  # decoded here so bad bytes fail closed
                body = body.decode("utf-8")
            groups = json.loads(body)["command"]["data"]["groups"]
            out: list[WindowReading] = []
            for group in groups:
                for b in group["buckets"]:
                    out.append(
                        reading(
                            self.vendor,
                            f"{group.get('name', 'group')}/{b['id']}",
                            left_fraction=b.get("remaining_fraction"),
                            resets_at=b.get("reset_time"),
                            source=SOURCE,
                            measured_at=now,
                            now=now,
                        )
                    )
        except (ValueError, KeyError, TypeError, AttributeError):
            return self._fail("agy usage output not parseable")
        return out or self._fail("agy usage lists no buckets")
