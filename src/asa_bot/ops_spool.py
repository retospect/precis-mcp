"""Ops-alert spool drain — the DB-free lane (gr814304 review).

The monitoring node's Alertmanager receiver delivers to the ops channel by
queueing a ``kind='message'`` ref (:func:`precis.alerts.queue_ops_message`) —
a Postgres write. A full data volume is exactly what the backup alerts
report, so on those nights the queue cannot accept the alert: the receiver
drops one ``<dedupe-key>.json`` per group onto a shared dir instead, and
this drain posts it to Discord — NAS mount in, Discord socket out, no DB
anywhere in the path.

File contract (writer: :func:`precis.alerts.spool_ops_message`):

* ``<key>.json`` — ``{"v": 1, "key", "title", "body", "target",
  "queued_at"}``; ``body`` is already wrapped for Discord (divider +
  ``<t:…:f>`` line) and ``target`` is the conv slug form
  ``discord/<guild>/<channel>[/<thread>]``.
* The writer tmp-renames, so a visible file is complete.
* A posted file is unlinked; a file that can never post is renamed
  ``*.dead`` so one bad drop cannot starve the queue — an operator can
  read it back or delete it.

Config: ``PRECIS_OPS_SPOOL_DIR`` (the asa_common plist env wires
``<papers>/ops-alert-spool``, a sibling of the upload staging dir on the
share every node mounts); unset, it derives from ``PRECIS_UPLOAD_STAGING``
the same way the writer does. Neither set → no drain.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: Env var naming the shared spool dir (writer: ``precis.alerts``).
OPS_SPOOL_DIR_ENV = "PRECIS_OPS_SPOOL_DIR"
_OPS_SPOOL_DIRNAME = "ops-alert-spool"

#: Seconds between drain passes — cheap `iterdir`, so short.
POLL_SECONDS = 20.0
#: One pass posts at most this many files (Discord send rate is bounded).
MAX_FILES_PER_PASS = 10
#: A file above this is not an alert group someone meant to send.
MAX_FILE_BYTES = 256 * 1024
#: Transient post failures per file before it is retired to ``.dead``.
MAX_ATTEMPTS = 5


class Undeliverable(Exception):
    """The poster says this file can never go out — retire it, no retry."""


def spool_dir() -> Path | None:
    """The shared spool dir, or ``None`` when nothing names one.

    ``PRECIS_OPS_SPOOL_DIR`` wins; else derives from
    ``PRECIS_UPLOAD_STAGING`` exactly like the writer, so both sides agree
    on the default without a second knob.
    """
    explicit = os.environ.get(OPS_SPOOL_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit)
    staging = os.environ.get("PRECIS_UPLOAD_STAGING", "").strip()
    if staging:
        return Path(staging.rstrip("/")).parent / _OPS_SPOOL_DIRNAME
    return None


def _retire(path: Path) -> None:
    """Rename ``path`` to ``*.dead`` (delete outright if the rename can't)."""
    try:
        path.rename(path.with_suffix(".dead"))
    except OSError:
        path.unlink(missing_ok=True)


def _load(path: Path) -> dict[str, Any]:
    with path.open("rb") as drop:
        raw = drop.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise Undeliverable(f"{path.name} exceeds {MAX_FILE_BYTES} bytes")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Undeliverable(f"{path.name} is not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise Undeliverable(f"{path.name} is not an object")
    if (
        not str(data.get("target") or "").strip()
        or not str(data.get("body") or "").strip()
    ):
        raise Undeliverable(f"{path.name} lacks target/body")
    return data


def _pending(spool: Path) -> list[Path]:
    return sorted(
        p for p in spool.iterdir() if p.suffix == ".json" and not p.name.startswith(".")
    )[:MAX_FILES_PER_PASS]


async def drain_once(
    spool: Path,
    post: Callable[[str, str], Awaitable[None]],
    *,
    attempts: dict[str, int] | None = None,
) -> int:
    """Post up to ``MAX_FILES_PER_PASS`` pending drops; return the count.

    ``post(target, body)`` raises :class:`Undeliverable` for a drop that can
    never go out and any other exception for a transient failure (retired
    after ``MAX_ATTEMPTS`` tries across passes). ``attempts`` carries the
    per-file transient-failure count between passes.
    """
    if attempts is None:
        attempts = {}
    try:
        files = await asyncio.to_thread(_pending, spool)
    except OSError:
        return 0  # mount gone this pass — the poll retries
    posted = 0
    for path in files:
        try:
            data = await asyncio.to_thread(_load, path)
            await post(str(data["target"]), str(data["body"]))
        except Undeliverable as exc:
            log.warning("ops spool: retiring %s (%s)", path.name, exc)
            await asyncio.to_thread(_retire, path)
        except Exception:
            attempts[path.name] = attempts.get(path.name, 0) + 1
            if attempts[path.name] >= MAX_ATTEMPTS:
                log.warning(
                    "ops spool: retiring %s after %d failed posts",
                    path.name,
                    attempts[path.name],
                )
                await asyncio.to_thread(_retire, path)
            else:
                log.exception("ops spool: post of %s failed; will retry", path.name)
        else:
            attempts.pop(path.name, None)
            await asyncio.to_thread(path.unlink, missing_ok=True)
            posted += 1
    return posted


__all__ = [
    "MAX_ATTEMPTS",
    "MAX_FILES_PER_PASS",
    "MAX_FILE_BYTES",
    "OPS_SPOOL_DIR_ENV",
    "POLL_SECONDS",
    "Undeliverable",
    "drain_once",
    "spool_dir",
]
