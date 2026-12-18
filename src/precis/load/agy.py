"""agy (Antigravity): ``agy usage --json``, the CLI's own quota readout.

Standard library only. The CLI runs from a resolved, checked path with a
scrubbed environment, a timeout and a stdout byte cap. Each bucket is keyed
by its stable ``id`` and parsed on its own, so one bad bucket reads unknown
beside valid siblings. Every reason is a fixed code: raw stdout, paths and
environment values never reach a reading.
"""

from __future__ import annotations

import json
import os
import selectors
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from precis.load.readings import WindowReading, reading, unknown

SOURCE = "agy usage --json"
TIMEOUT_S = 20
MAX_STDOUT_BYTES = 262_144
_CHUNK = 65_536

#: Stable bucket id -> the cadence its ``window`` field must carry.
BUCKETS: Mapping[str, str] = MappingProxyType(
    {
        "gemini-weekly": "weekly",
        "gemini-5h": "5h",
        "3p-weekly": "weekly",
        "3p-5h": "5h",
    }
)

#: Environment the CLI inherits; everything else (vault and API keys,
#: session tokens) is dropped.
ENV_KEEP = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "SSH_CLIENT",
        "SSH_CONNECTION",
        "SSH_TTY",
    }
)
ENV_KEEP_PREFIX = "XDG_"

NOT_FOUND = "agy-not-found"
NOT_ALLOWED = "agy-executable-refused"
TIMED_OUT = "agy-timeout"
LAUNCH_FAILED = "agy-launch-failed"
EXIT_NONZERO = "agy-exit-nonzero"
TOO_LARGE = "agy-output-too-large"
NOT_UTF8 = "agy-output-not-utf8"
NOT_JSON = "agy-output-not-json"
BAD_SHAPE = "agy-output-shape"
MISSING = "agy-bucket-missing"
DUPLICATE = "agy-bucket-duplicate"
CADENCE = "agy-bucket-cadence-mismatch"
REASONS = frozenset(
    {
        NOT_FOUND,
        NOT_ALLOWED,
        TIMED_OUT,
        LAUNCH_FAILED,
        EXIT_NONZERO,
        TOO_LARGE,
        NOT_UTF8,
        NOT_JSON,
        BAD_SHAPE,
        MISSING,
        DUPLICATE,
        CADENCE,
    }
)


class OutputTooLarge(Exception):
    """The CLI wrote more than the byte cap; it was killed."""


#: ``run(argv, *, env, timeout, max_bytes) -> (returncode, stdout)``.
Runner = Callable[..., tuple[int, bytes]]


def scrubbed_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The allowlisted subset of ``source`` (default: this process's env)."""
    env = os.environ if source is None else source
    return {
        k: v for k, v in env.items() if k in ENV_KEEP or k.startswith(ENV_KEEP_PREFIX)
    }


def run_capped(
    argv: list[str], *, env: dict[str, str], timeout: float, max_bytes: int
) -> tuple[int, bytes]:
    """Run ``argv`` reading at most ``max_bytes`` of stdout within ``timeout``.

    Raises ``subprocess.TimeoutExpired`` or :class:`OutputTooLarge` after
    killing the child; stderr is discarded.
    """
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    ) as proc:
        assert proc.stdout is not None
        out = bytearray()
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            try:
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if not sel.select(left):
                        continue
                    chunk = os.read(proc.stdout.fileno(), _CHUNK)
                    if not chunk:
                        break
                    out += chunk
                    if len(out) > max_bytes:
                        raise OutputTooLarge
                code = proc.wait(timeout=max(deadline - time.monotonic(), 0.001))
            except BaseException:
                proc.kill()
                raise
    return code, bytes(out)


def _allowed(exe: str) -> bool:
    """``exe`` is named ``agy`` and resolves to a regular executable file."""
    path = Path(exe)
    if path.name != "agy" or not path.is_absolute():
        return False
    try:
        target = path.resolve(strict=True)
        mode = target.stat().st_mode
    except (OSError, RuntimeError):
        return False
    return stat.S_ISREG(mode) and os.access(target, os.X_OK)


class AgyProbe:
    vendor = "agy"

    def __init__(
        self,
        run: Runner = run_capped,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._run, self._which = run, which

    def _fail(self, reason: str) -> list[WindowReading]:
        return [unknown(self.vendor, bucket, SOURCE, reason) for bucket in BUCKETS]

    def read(self, now: datetime) -> list[WindowReading]:
        exe = self._which("agy")
        if exe is None:
            return self._fail(NOT_FOUND)
        if not _allowed(exe):
            return self._fail(NOT_ALLOWED)
        try:
            code, body = self._run(
                [exe, "usage", "--json"],
                env=scrubbed_env(),
                timeout=TIMEOUT_S,
                max_bytes=MAX_STDOUT_BYTES,
            )
        except subprocess.TimeoutExpired:
            return self._fail(TIMED_OUT)
        except OutputTooLarge:
            return self._fail(TOO_LARGE)
        except OSError:
            return self._fail(LAUNCH_FAILED)
        if code != 0:
            return self._fail(EXIT_NONZERO)
        if len(body) > MAX_STDOUT_BYTES:
            return self._fail(TOO_LARGE)
        try:
            doc = json.loads(body.decode("utf-8"))
        except UnicodeDecodeError:
            return self._fail(NOT_UTF8)
        except ValueError:
            return self._fail(NOT_JSON)
        buckets = _buckets(doc)
        if buckets is None:
            return self._fail(BAD_SHAPE)
        return [self._bucket(bid, buckets.get(bid), now) for bid in BUCKETS]

    def _bucket(
        self, bid: str, found: list[dict[str, Any]] | None, now: datetime
    ) -> WindowReading:
        if not found:
            return unknown(self.vendor, bid, SOURCE, MISSING)
        if len(found) > 1:
            return unknown(self.vendor, bid, SOURCE, DUPLICATE)
        (b,) = found
        if b.get("window", BUCKETS[bid]) != BUCKETS[bid]:
            return unknown(self.vendor, bid, SOURCE, CADENCE)
        return reading(
            self.vendor,
            bid,
            left_fraction=b.get("remaining_fraction"),
            resets_at=b.get("reset_time"),
            source=SOURCE,
            measured_at=now,
            now=now,
        )


def _buckets(doc: object) -> dict[str, list[dict[str, Any]]] | None:
    """Known bucket ids -> every bucket object carrying that id, or ``None``
    when the document is not ``{"command": {"data": {"groups": [...]}}}``.
    Malformed groups, buckets and unknown ids are skipped here; a known id
    they leave absent reads :data:`MISSING`."""
    data = doc.get("command") if isinstance(doc, dict) else None
    data = data.get("data") if isinstance(data, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    seen: dict[str, list[dict[str, Any]]] = {}
    for group in groups:
        items = group.get("buckets") if isinstance(group, dict) else None
        for b in items if isinstance(items, list) else ():
            bid = b.get("id") if isinstance(b, dict) else None
            if isinstance(bid, str) and bid in BUCKETS:
                seen.setdefault(bid, []).append(b)
    return seen
