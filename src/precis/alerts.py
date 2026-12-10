"""Alert producer — the write side of ``kind='alert'``.

A small, store-only surface any worker can call to raise a
machine-detected operational / health condition. Peer to the
agent-facing :class:`precis.handlers.alert.AlertHandler` (the read /
ack side). Kept out of the handler so a background pass (nursery,
sweeper, quota_check, …) can raise an alert without going through the
seven-verb dispatch layer.

Lifecycle, all on the shared ``refs`` table. The dedup/lifecycle identity
(``alert_source``, ``fingerprint``, ``resolved_at``) lives in real ``refs``
columns (migration 0099) — not indexed jsonb ``meta`` keys — so the
partial unique index (0030) and the per-sighting dedup write don't touch
an indexed jsonb column; ``meta`` still carries ``severity`` / ``detail`` /
``seen_count`` (dual-written into the columns above too, for rollback
safety / uniform shape).

* **raise** — :func:`raise_alert` upserts on ``(alert_source,
  fingerprint)``. A first sighting inserts a new ``alert`` ref tagged
  ``alert-state:open`` + ``alert-source:<source>`` + ``severity:<sev>``.
  A repeat sighting of a still-open alert bumps ``meta.seen_count`` and
  ``updated_at`` instead of writing a duplicate — this is the dedup the
  old memory-digest fingerprint approximated, but per-condition rather
  than per-digest, so a single churning condition can't spam the table.
  That dedup write is itself throttled — see :func:`raise_alert`'s
  docstring — so an unchanged, still-open condition doesn't write every
  nursery pass either.
* **resolve** — :func:`resolve_stale_alerts` closes any open alert of a
  given source whose fingerprint is absent from the current live set
  (the condition cleared); :func:`resolve_alert_by_fingerprint` is the
  narrower single-condition sibling, for a source shared across
  unrelated alert families where a caller must not clear siblings it
  knows nothing about. The row is retained (``alert-state:resolved``)
  for history; the ``/alerts`` tab and :func:`list_open_alerts` filter
  on ``alert-state:open``.

Severity is advisory (``info`` / ``warn`` / ``critical``) — it drives
sort + colour in the UI, nothing gates on it.

**Failure ids.** ``(alert_source, fingerprint)`` is the failure id, spelt
``<source>/<fingerprint>`` (split on the first ``/`` — fingerprints may
contain one, sources never may; :func:`raise_alert` rejects a ``/`` in
``source`` and an empty fingerprint). Every emitted id belongs to a rule
in :mod:`precis.alert_ids`; ``raise_alert`` resolves the rule and stamps
``meta.rule_id`` on the row (unregistered → logged, not refused — the
registry's totality is enforced by ``tests/test_alert_ids.py``, and a
production raise must never fail on a catalogue gap). Recurrence is the
set of rows sharing the id (dedup is among *open* rows only, so a
resolve → re-raise mints a new row): :func:`alert_history` reads that
set for the agent-facing ``get(kind='alert', id='<source>/<fingerprint>')``.

Alerts are intentionally NOT embedded: the body lives in ``refs.title``
+ ``meta`` and no ``card_combined`` chunk is minted, so the embed /
chunk_keywords workers skip them and they never reach semantic search.

**Three layouts.** When ``alert`` is selected for core content
(``PRECIS_CORE_KINDS``, :func:`on_core`) every function here reads and
writes alert records through Content as the system actor; the record layout
and its deduplication name are declared in :mod:`precis.content.kinds.alert`.
Otherwise a copied database stands the producer down (:func:`stood_down`,
an in-process ledger and logs), and an uncopied one uses the old tables.
The ops message queue writes the ``message`` kind, which has no core
layout yet, so it follows the copy ledger whatever the kind switch says.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, cast

import psycopg

from precis import alert_ids
from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.store.types import Tag
from precis.utils.db_retry import retry_locked
from precis.utils.secret_scan import mask_secrets, mask_secrets_deep

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content, Record

log = logging.getLogger(__name__)

#: Open-namespace lifecycle tags. Alerts deliberately stay off the
#: ``STATUS:`` axis (which is restricted to the todo / job lifecycle and
#: its fixed value set) — an alert's open→resolved flip is its own
#: concern, queried as a flat open tag.
STATE_OPEN = "alert-state:open"
STATE_RESOLVED = "alert-state:resolved"

#: SQL predicate (alias ``r`` = ``refs``) true while an alert is acknowledged:
#: ``meta.acked_until`` is a future ISO timestamp. An ack is orthogonal to
#: lifecycle state — the row stays ``alert-state:open`` with ``resolved_at IS
#: NULL`` so dedup keeps bumping it and ``resolve_stale_alerts`` still closes
#: it. Only *readers* (open list, nav badge, backlog-rot check, remediation
#: router) filter on it; ``raise_alert`` / ``resolve_stale_alerts`` never do.
ACKED_SQL = "COALESCE((r.meta->>'acked_until')::timestamptz > now(), false)"

#: Valid severities, low→high. Anything else is coerced to ``warn``.
SEVERITIES = ("info", "warn", "critical")

#: Env var controlling the dedup-write throttle window (seconds) applied
#: to a repeat sighting of an already-open alert — see ``raise_alert``.
ALERT_RERAISE_THROTTLE_ENV = "PRECIS_ALERT_RERAISE_THROTTLE_SECONDS"
_DEFAULT_THROTTLE_SECONDS = 900  # 15 min


def _throttle_seconds() -> int:
    raw = os.environ.get(ALERT_RERAISE_THROTTLE_ENV, "")
    try:
        return int(raw) if raw else _DEFAULT_THROTTLE_SECONDS
    except ValueError:
        return _DEFAULT_THROTTLE_SECONDS


def _norm_severity(sev: str) -> str:
    return sev if sev in SEVERITIES else "warn"


# ── stood down: the database was copied to the new layout ──────────
#
# The ``alert`` kind lives in the old ``refs`` / ``ref_tags`` tables and has
# no core implementation (``precis.content.registry.entries``). The kind gate
# (``precis.kind_gate.gate``) closes such a kind once the copy ledger says
# the database was copied, whatever ``PRECIS_CORE_KINDS`` holds: from then on
# those tables are frozen and every write here would raise, so a health pass
# failed exactly when it had something to report. The same rule stands the
# producer down: it keeps an in-process ledger instead. A raise logs at
# warning (throttled like the old dedup write) and returns no id, a resolve
# drops the entry, and an ops push goes to the database-free spool when one
# is configured. Nothing writes the database.
#
# The ledger belongs to the store (one database), as the copy answer does:
# a raise against one database never makes another's first sighting a
# repeat, and a resolve on one never drops another's entry. It is still
# per process: two workers on one copied database each keep their own, so
# each logs and pages a new critical condition once.


@dataclass
class _Sighting:
    """One open condition in a store's ledger."""

    severity: str
    title: str
    detail: str
    #: Last warning line, on the :func:`time.monotonic` clock.
    logged_at: float
    first_seen: datetime
    last_seen: datetime
    count: int = 1
    #: A page not yet delivered (see :func:`notify_critical_alert`).
    page: dict[str, str] | None = None


#: store -> ``(source, fingerprint)`` -> sighting, held weakly like
#: :data:`_COPIED`.
_LEDGER: weakref.WeakKeyDictionary[Any, dict[tuple[str, str], _Sighting]] = (
    weakref.WeakKeyDictionary()
)
#: The same for stores without weak references, by ``id``.
_LEDGER_BY_ID: dict[int, dict[tuple[str, str], _Sighting]] = {}
_LEDGER_LOCK = threading.Lock()


def _ledger(store: Any) -> dict[tuple[str, str], _Sighting]:
    """The store's ledger; call with :data:`_LEDGER_LOCK` held."""
    try:
        return _LEDGER.setdefault(store, {})
    except TypeError:
        return _LEDGER_BY_ID.setdefault(id(store), {})


#: store -> ``(copied, read_at)``, held weakly: a store's answer dies with
#: it, so a later store (another database) is never read through an old
#: one's entry. A copy never reverts, so a copied answer is kept for the
#: store's life; an uncopied one is read again after this many seconds.
_COPIED: weakref.WeakKeyDictionary[Any, tuple[bool, float]] = (
    weakref.WeakKeyDictionary()
)
_COPIED_RECHECK_S = 60.0
_WARNED: set[str] = set()


def _first_warning(key: str) -> bool:
    """True the first time ``key`` is seen in this process (warn once)."""
    with _LEDGER_LOCK:
        if key in _WARNED:
            return False
        _WARNED.add(key)
    return True


def stood_down(store: Any) -> bool:
    """Whether the old alert tables are frozen for ``store``'s database.

    The kind gate's rule for a kind with no core implementation: frozen
    once the copy ledger reports a completed copy
    (:func:`precis.content.is_copied`). An unreadable ledger counts as
    frozen (warned once): writing frozen tables is the outcome to avoid.
    """
    from precis import content

    now = time.monotonic()
    try:
        cached = _COPIED.get(store)
    except TypeError:  # not weakly referable: read the ledger every time
        cached = None
    if cached is not None and (cached[0] or now - cached[1] < _COPIED_RECHECK_S):
        return cached[0]
    try:
        copied = content.is_copied(store)
    except Exception as error:
        # Any failure, typed or not, must stand the producer down: an alert
        # path never raises. The one warning carries the traceback.
        if _first_warning("ledger"):
            log.warning(
                "alerts: copy ledger unreadable (%s); old alert tables left alone",
                type(error).__name__,
                exc_info=True,
            )
        return True
    try:
        _COPIED[store] = (copied, now)
    except TypeError:
        pass
    return copied


def stood_down_on(conn: Any, *, unreadable: bool = True) -> bool:
    """:func:`stood_down` for a caller holding only a connection: reads the
    copy ledger on ``conn`` inside a savepoint, uncached.

    ``unreadable`` is the answer when the ledger read fails. A writer
    keeps the default (frozen: leave the old tables alone); a caller that
    would release something on a frozen answer passes False, so a
    statement timeout keeps its state instead of letting it go.
    """
    from precis.port.runner import Runner

    try:
        with conn.transaction():
            return bool(Runner().copied(conn))
    except Exception as error:
        if _first_warning(f"ledger-on:{unreadable}"):
            log.warning(
                "alerts: copy ledger unreadable (%s); %s",
                type(error).__name__,
                "old alert tables left alone"
                if unreadable
                else "read as not copied, state kept",
                exc_info=True,
            )
        return unreadable


def _ledger_raise(
    store: Any, source: str, fingerprint: str, title: str, detail: str, severity: str
) -> tuple[int | None, bool]:
    """Stood-down :func:`raise_alert`: log, remember, never raise.

    ``is_new`` is the first sighting for this store in this process; the
    id is ``None`` because no row exists, so a caller that needs a row must
    check it.
    """
    key = (source, fingerprint)
    now = time.monotonic()
    at = datetime.now(UTC)
    with _LEDGER_LOCK:
        ledger = _ledger(store)
        prior = ledger.get(key)
        changed = prior is None or (prior.severity, prior.title, prior.detail) != (
            severity,
            title,
            detail,
        )
        stale = prior is not None and now - prior.logged_at >= _throttle_seconds()
        write = changed or stale
        if prior is None:
            ledger[key] = _Sighting(severity, title, detail, now, at, at)
        else:
            prior.severity, prior.title, prior.detail = severity, title, detail
            prior.last_seen = at
            prior.count += 1
            if write:
                prior.logged_at = now
    if write:
        log.warning(
            "alert %s/%s [%s] %s%s (alert tables frozen after the copy: logged only)",
            source,
            fingerprint,
            severity,
            title,
            f" — {detail}" if detail else "",
        )
    return None, prior is None


def _ledger_resolve(store: Any, source: str, live: set[str]) -> int:
    """Drop the store's ledger entries of ``source`` whose fingerprint is
    not in ``live``; returns how many were dropped."""
    with _LEDGER_LOCK:
        ledger = _ledger(store)
        gone = [k for k in ledger if k[0] == source and k[1] not in live]
        for k in gone:
            del ledger[k]
    for src, fp in gone:
        log.info("alert %s/%s resolved (logged only)", src, fp)
    return len(gone)


# ── on core: alert records through Content ─────────────────────────
#
# Selected by ``PRECIS_CORE_KINDS``. The layout (data, tags, state and the
# deduplication name) is declared in :mod:`precis.content.kinds.alert`. Every
# write runs as the system actor in one borrowed transaction, without an
# embedder: alerts are not embedded, and a health pass must not wait on the
# embedding service. Copied open alerts carry no name; the first raise or
# resolve of their condition finds them by tag and data instead, and a
# raise gives them the name.

#: Core actor of every alert write, as for system-written memories.
SYSTEM_ACTOR = "system"


def on_core() -> bool:
    """Whether ``alert`` is selected for core content (``PRECIS_CORE_KINDS``).

    Boot refuses an unknown kind in the switch; here such a value reads as
    not selected, so a malformed environment cannot sink a raise.
    """
    from precis.content import core_kinds

    try:
        return "alert" in core_kinds()
    except ValueError:
        return False


@contextmanager
def _core(store: Any) -> Iterator[Content]:
    """One transaction on core content as :data:`SYSTEM_ACTOR`."""
    from mcp_dispatch_pg import Content

    with store.pool.connection() as connection, connection.transaction():
        yield Content(connection, actor=SYSTEM_ACTOR)


def _type() -> str:
    from precis.content.kinds.alert import AlertHandler

    return AlertHandler.type


def _name_value(source: str, fingerprint: str) -> str:
    return f"{source}/{fingerprint}"


def _data(row: Record) -> dict[str, Any]:
    return dict(row.data) if isinstance(row.data, dict) else {}


def _is_open(row: Record) -> bool:
    return row.retired_at is None and STATE_OPEN in row.tags


def _detail(row: Record) -> str:
    """The text; a copied alert still keeps its detail in data."""
    if row.text is not None:
        return row.text
    return str(_data(row).get("detail") or "")


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _seen(row: Record) -> tuple[int, datetime]:
    """Sightings and the last written one; a copied alert's come from data."""
    from precis.content.kinds.alert import SEEN

    seen = row.state.get(SEEN)
    if isinstance(seen, dict):
        count, at = seen.get("count"), _time(seen.get("at"))
        if isinstance(count, int) and at is not None:
            return count, at
    count = _data(row).get("seen_count")
    return (
        count if isinstance(count, int) else 1,
        row.edited_at or row.created_at,
    )


def _last_seen(row: Record) -> datetime:
    """The newest of the last written sighting and the last edit."""
    _, at = _seen(row)
    return max(at, row.edited_at or row.created_at)


def _seen_since(cutoff: datetime, row: Record) -> bool:
    return _last_seen(row) >= cutoff


def _acked_until(row: Record) -> datetime | None:
    from precis.content.kinds.alert import ACKED

    acked = row.state.get(ACKED)
    if isinstance(acked, dict):
        return _time(acked.get("until"))
    return _time(_data(row).get("acked_until"))


def _resolved_at(row: Record) -> datetime | None:
    from precis.content.kinds.alert import RESOLVED

    resolved = row.state.get(RESOLVED)
    if isinstance(resolved, dict):
        return _time(resolved.get("at"))
    return _time(_data(row).get("resolved_at"))


def _all(content: Content, **filters: Any) -> list[Record]:
    """Every alert matching ``filters``, paged through Content."""
    rows: list[Record] = []
    while True:
        page = content.find(types=_type(), limit=1000, offset=len(rows), **filters)
        assert isinstance(page, list)
        rows.extend(page)
        if len(page) < 1000:
            return rows


def _of(rows: Iterable[Record], source: str, fingerprint: str) -> list[Record]:
    return [
        row
        for row in rows
        if _data(row).get("alert_source") == source
        and _data(row).get("fingerprint") == fingerprint
    ]


def _named(content: Content, source: str, fingerprint: str) -> Record | None:
    """The record holding the condition's name, open or not."""
    from precis.content.kinds.alert import NAME_SCHEME

    handle = f"{NAME_SCHEME}:{_name_value(source, fingerprint)}"
    rows = content.get(handle, follow=False)
    return rows[0] if rows and rows[0].type == _type() else None


def _open_core(content: Content, source: str, fingerprint: str) -> Record | None:
    """The condition's open alert: the name's holder, else a copied one."""
    named = _named(content, source, fingerprint)
    if named is not None and _is_open(named):
        return named
    rows = _of(
        _all(content, tags=[STATE_OPEN, f"alert-source:{source}"]),
        source,
        fingerprint,
    )
    return max(rows, key=lambda row: row.created_at) if rows else None


def _release_name(content: Content, row: Record) -> None:
    """Take the condition's name off ``row`` if it holds it."""
    from precis.content.kinds.alert import NAME_SCHEME

    data = _data(row)
    source, fingerprint = data.get("alert_source"), data.get("fingerprint")
    if not isinstance(source, str) or not isinstance(fingerprint, str):
        return
    named = _named(content, source, fingerprint)
    if named is not None and named.id == row.id:
        content.name(row.id, NAME_SCHEME, _name_value(source, fingerprint), remove=True)


def _locked(content: Content, alert_id: int) -> Record | None:
    """Lock an alert record for the transaction and read it afresh.

    Every lifecycle change and every refresh of an open alert takes this
    lock first, so a decision read before it is checked again after it.
    """
    content.lock([alert_id], wait=True)
    rows = content.get(alert_id, follow=False)
    return rows[0] if rows and rows[0].type == _type() else None


def _flip_core(
    content: Content,
    row: Record,
    *,
    resolved_by: str = "",
    unless: Callable[[Record], bool] | None = None,
) -> bool:
    """Resolve one open alert: the tag, the resolution state and the name.

    Locks the record and reads it again first; returns False when it is no
    longer open or ``unless`` holds for the fresh record (a sighting that
    landed after the caller's scan).
    """
    from precis.content.kinds.alert import RESOLVED

    fresh = _locked(content, row.id)
    if fresh is None or not _is_open(fresh) or (unless is not None and unless(fresh)):
        return False
    row = fresh
    content.tag(row.id, add=[STATE_RESOLVED], remove=[STATE_OPEN])
    content.state(
        row.id, RESOLVED, {"at": datetime.now(UTC).isoformat(), "by": resolved_by}
    )
    _release_name(content, row)
    return True


def resolve_core(content: Content, alert_id: int, *, resolved_by: str = "") -> bool:
    """Resolve an open alert in the caller's Content transaction (the agent
    tag door and the producer share this). False when it is not open."""
    rows = content.get(alert_id, follow=False)
    if not rows or rows[0].type != _type():
        return False
    return _flip_core(content, rows[0], resolved_by=resolved_by)


def ack_core(
    content: Content, alert_id: int, *, until: datetime, acked_by: str
) -> bool:
    """:func:`ack_alert` in the caller's Content transaction."""
    return _ack_core(content, alert_id, until=until, acked_by=acked_by)


def reopen_core(content: Content, alert_id: int) -> bool:
    """Reopen a resolved alert in the caller's Content transaction."""
    return _reopen_core(content, alert_id)


def _ack_core(
    content: Content, alert_id: int, *, until: datetime, acked_by: str
) -> bool:
    """Silence one open alert until ``until`` (in the past: unsilence)."""
    from precis.content.kinds.alert import ACKED

    fresh = _locked(content, alert_id)
    if fresh is None or not _is_open(fresh):
        return False
    content.state(
        alert_id, ACKED, {"until": until.astimezone(UTC).isoformat(), "by": acked_by}
    )
    return True


def _reopen_core(content: Content, alert_id: int) -> bool:
    """Reopen a resolved alert and give it its condition's name back.

    Refused (BadInput) when another open alert holds the condition: the
    condition came back as that alert after this one was resolved. Returns
    False when the record is not a resolved alert.
    """
    from precis.content.kinds.alert import NAME_SCHEME, RESOLVED

    fresh = _locked(content, alert_id)
    if fresh is None or fresh.retired_at is not None or _is_open(fresh):
        return False
    data = _data(fresh)
    source, fingerprint = data.get("alert_source"), data.get("fingerprint")
    if isinstance(source, str) and isinstance(fingerprint, str):
        live = _open_core(content, source, fingerprint)
        if live is not None and live.id != fresh.id:
            raise BadInput(
                f"cannot reopen alert al{fresh.id}: the condition was re-raised "
                f"as al{live.id}, which is open now",
                next=f"triage the live alert instead: "
                f'get {{"path": "alert/get", "id": "al{live.id}"}}',
            )
        holder = _named(content, source, fingerprint)
        value = _name_value(source, fingerprint)
        if holder is not None and holder.id != fresh.id:
            content.name(holder.id, NAME_SCHEME, value, remove=True)
        if holder is None or holder.id != fresh.id:
            content.name(fresh.id, NAME_SCHEME, value)
    content.tag(fresh.id, add=[STATE_OPEN], remove=[STATE_RESOLVED])
    content.state(fresh.id, RESOLVED, None)
    return True


def _link_subject(content: Content, alert_id: int, subject_ref_id: int) -> None:
    """Best-effort ``related-to`` edge to the subject (as the old path)."""
    try:
        if any(
            subject_ref_id in (link.src, link.dst)
            for link in content.links(alert_id, types="related-to")
        ):
            return
        content.link(alert_id, "related-to", subject_ref_id)
    except (psycopg.Error, PermissionError, ValueError):
        # Content rolled its own savepoint back; the raise stands.
        log.warning(
            "raise_alert: subject link %s -> %s failed",
            alert_id,
            subject_ref_id,
            exc_info=True,
        )


def _refresh_core(
    content: Content,
    row: Record,
    *,
    title: str,
    detail: str,
    severity: str,
    wanted: dict[str, Any],
) -> None:
    """A repeat sighting: :func:`raise_alert`'s throttle, on core.

    A change of title, detail, severity or stored data edits the record; a
    sighting alone only moves its state, so the record's hash stays.
    """
    from precis.content.kinds.alert import SEEN

    count, at = _seen(row)
    now = datetime.now(UTC)
    data = _data(row)
    changes: dict[str, Any] = {}
    if title != row.title:
        changes["title"] = title
    if (row.text or "") != detail or "detail" in data:
        changes["text"] = detail or None
    patch = {key: value for key, value in wanted.items() if data.get(key) != value}
    if "detail" in data:
        # A copied alert's detail moves into the text with its first edit.
        patch["detail"] = None
    changed = (
        title != row.title or detail != _detail(row) or severity != data.get("severity")
    )
    stale = now - at >= timedelta(seconds=_throttle_seconds())
    if not (changed or count <= 1 or stale):
        return
    if changes or patch:
        if patch:
            changes["data"] = patch
        content.edit(row.id, **changes)
    if f"severity:{severity}" not in row.tags:
        content.tag(
            row.id,
            add=[f"severity:{severity}"],
            remove=[f"severity:{sev}" for sev in SEVERITIES if sev != severity],
        )
    content.state(row.id, SEEN, {"count": count + 1, "at": now.isoformat()})


def _raise_core(
    store: Any,
    *,
    source: str,
    fingerprint: str,
    title: str,
    detail: str,
    severity: str,
    wanted: dict[str, Any],
    subject_ref_id: int | None,
) -> tuple[int, bool]:
    """:func:`raise_alert` on core. Deduplicates on the condition's name.

    The name is unique, so a concurrent raise of the same condition fails
    to create a second record; it reads the name again and refreshes the
    winner. A name left on a closed alert (resolved or retired through the
    agent doors) is taken over under that record's lock, so a concurrent
    raise waits and then finds the new alert.
    """
    from precis.content.kinds.alert import NAME_SCHEME, SEEN

    value = _name_value(source, fingerprint)
    with _core(store) as content:
        for _ in range(3):
            holder = _named(content, source, fingerprint)
            if holder is not None and not _is_open(holder):
                content.lock([holder.id], wait=True)
                again = _named(content, source, fingerprint)
                if again is None or again.id != holder.id:
                    continue
                content.name(holder.id, NAME_SCHEME, value, remove=True)
                holder = None
            if holder is None:
                copied = _open_core(content, source, fingerprint)
                if copied is not None:
                    try:
                        content.name(copied.id, NAME_SCHEME, value)
                    except psycopg.Error:
                        continue
                    holder = copied
            if holder is not None:
                # Under the record's lock, as a resolve takes it: a resolve
                # that won the race leaves the record closed, and this
                # raise goes round again for a new alert.
                fresh = _locked(content, holder.id)
                if fresh is None or not _is_open(fresh):
                    continue
                _refresh_core(
                    content,
                    fresh,
                    title=title,
                    detail=detail,
                    severity=severity,
                    wanted=wanted,
                )
                if subject_ref_id is not None:
                    _link_subject(content, fresh.id, subject_ref_id)
                return fresh.id, False
            try:
                row = content.put(
                    _type(),
                    title=title,
                    text=detail or None,
                    data={"alert_source": source, "fingerprint": fingerprint} | wanted,
                    tags=[
                        STATE_OPEN,
                        f"alert-source:{source}",
                        f"severity:{severity}",
                    ],
                    names=[(NAME_SCHEME, value)],
                )
            except psycopg.Error:
                if _named(content, source, fingerprint) is None:
                    raise
                continue  # a concurrent raise created it first
            content.state(
                row.id, SEEN, {"count": 1, "at": datetime.now(UTC).isoformat()}
            )
            if subject_ref_id is not None:
                _link_subject(content, row.id, subject_ref_id)
            return row.id, True
    raise RuntimeError(f"raise_alert: {source}/{fingerprint} kept changing hands")


def _like(fingerprint: str, like: str) -> bool:
    """SQL ``LIKE`` over a name, as the old queries matched it."""
    pattern = "".join(
        ".*" if char == "%" else "." if char == "_" else re.escape(char)
        for char in like
    )
    return re.fullmatch(pattern, fingerprint, re.DOTALL) is not None


def _total(value: Any) -> int | None:
    """A caller's ``extra_meta`` ``total`` (a count before ``LIMIT``), as int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _row_dict(row: Record) -> dict[str, Any]:
    data = _data(row)
    count, at = _seen(row)
    subject = data.get("subject_ref_id")
    return {
        "ref_id": row.id,
        "title": row.title,
        "source": data.get("alert_source"),
        "fingerprint": data.get("fingerprint"),
        "severity": data.get("severity"),
        "detail": _detail(row),
        "subject_ref_id": int(subject) if isinstance(subject, int) else None,
        "total": _total(data.get("total")),
        "seen_count": count,
        "created_at": row.created_at,
        "updated_at": max(at, row.edited_at or row.created_at),
    }


#: A reader's filter: the records of a batch that reader may be shown.
Shown = Callable[[list["Record"]], list["Record"]]


def _every(rows: list[Record]) -> list[Record]:
    return rows


def open_core(
    content: Content, *, include_acked: bool = False, shown: Shown = _every
) -> list[dict[str, Any]]:
    """:func:`list_open_alerts` rows read through ``content`` (the agent
    door shares this with the producer).

    ``shown`` filters the records before anything is derived from them: the
    agent door passes the content gate's verdict, so an alert its caller may
    not read is never listed.
    """
    now = datetime.now(UTC)
    out = []
    for row in shown(_all(content, tags=[STATE_OPEN])):
        acked = _acked_until(row)
        live_ack = acked is not None and acked > now
        if live_ack and not include_acked:
            continue
        out.append(
            _row_dict(row)
            | {"acked_until": acked.isoformat() if live_ack and acked else None}
        )
    return _ranked(out)


def _history_core(store: Any, *, source: str, fingerprint: str) -> dict[str, Any]:
    with _core(store) as content:
        return history_core(content, source=source, fingerprint=fingerprint)


def history_core(
    content: Content, *, source: str, fingerprint: str, shown: Shown = _every
) -> dict[str, Any]:
    """:func:`alert_history` over every alert record of the condition.

    ``shown`` filters the records first (see :func:`open_core`): a record the
    reader may not see counts nowhere, not in the state, the recurrence nor
    any date.
    """
    rows = shown(
        _of(
            _all(content, tags=[f"alert-source:{source}"], retired=True),
            source,
            fingerprint,
        )
    )
    live = _open_core(content, source, fingerprint)
    if live is not None and not shown([live]):
        live = None
    seen = [_row_dict(row)["updated_at"] for row in rows]
    closes = [at for at in map(_resolved_at, rows) if at is not None]
    out: dict[str, Any] = {
        "source": source,
        "fingerprint": fingerprint,
        "state": "open" if live else ("resolved" if rows else "never"),
        "recurrence": len(rows),
        "first_seen": min((row.created_at for row in rows), default=None),
        "last_seen": max(seen, default=None),
        "last_resolved_at": max(closes, default=None),
        "open": None,
    }
    if live:
        entry = _row_dict(live)
        out["open"] = {
            key: entry[key]
            for key in (
                "ref_id",
                "title",
                "severity",
                "seen_count",
                "detail",
                "created_at",
                "updated_at",
            )
        }
    return out


def _ensure_subject_link(
    store: Store, conn: Any, alert_ref_id: int, subject_ref_id: int
) -> None:
    """Best-effort ``related-to`` edge alert → its subject ref (gr514321).

    The alert's ``meta.subject_ref_id`` alone left readers doing code
    archaeology to find the flagged todo; a real edge makes the subject
    followable from ``get``'s links section in either direction. The edge
    outlives the alert (resolve keeps the row + links), which is the point
    — the audit trail stays navigable.

    Never fails the raise: a stale/gone subject id, or any other link-layer
    refusal, is logged and skipped rather than sinking a production alert.
    """
    # Savepoint: a link-layer failure (FK, admission refusal) would
    # otherwise poison the caller's transaction and roll back the alert's
    # own dedup write with it.
    conn.execute("SAVEPOINT precis_alert_subject_link")
    try:
        subject = conn.execute(
            "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (subject_ref_id,),
        ).fetchone()
        if subject is None:
            return
        have = conn.execute(
            "SELECT 1 FROM links WHERE relation = 'related-to' "
            "AND ((src_ref_id = %s AND dst_ref_id = %s) "
            "     OR (src_ref_id = %s AND dst_ref_id = %s))",
            (alert_ref_id, subject_ref_id, subject_ref_id, alert_ref_id),
        ).fetchone()
        if have is not None:
            return
        store.add_link(
            src_ref_id=alert_ref_id,
            dst_ref_id=subject_ref_id,
            relation="related-to",
            set_by="system",
            conn=conn,
        )
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT precis_alert_subject_link")
        log.warning(
            "raise_alert: subject link %s -> %s failed",
            alert_ref_id,
            subject_ref_id,
            exc_info=True,
        )


def raise_alert(
    store: Store,
    *,
    source: str,
    fingerprint: str,
    title: str,
    detail: str = "",
    severity: str = "warn",
    subject_ref_id: int | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[int | None, bool]:
    """Raise (or refresh) an alert. Returns ``(alert_ref_id, is_new)``.

    ``is_new`` is ``True`` only on the first sighting (a fresh INSERT),
    ``False`` when this call bumped an already-open alert. Callers use it
    to fire a one-shot side effect — e.g. a Discord push for a *new*
    ``critical`` condition — exactly once per condition rather than every
    pass while it stays open (see :func:`notify_critical_alert`).

    When :func:`stood_down` (the database was copied to the new layout)
    nothing is written: the condition is logged at warning, throttled like
    the dedup write below, and remembered in this process. The return is
    ``(None, first sighting in this process)``: there is no row, so a
    caller that keeps state on the alert row must not proceed. A push
    still goes through the caller's :func:`notify_critical_alert`, which
    spools it.

    Dedup is on ``(source, fingerprint)`` among *open* alerts: a repeat
    sighting bumps ``seen_count`` + ``updated_at`` and refreshes the
    title / detail / severity rather than inserting a duplicate. The
    ``fingerprint`` is the caller's stable identity for the condition
    (e.g. ``"spin-loop:34888:chase"``); pick it so the same underlying
    problem always hashes to the same string.

    The dedup write itself is throttled: a repeat sighting whose title /
    severity / detail are unchanged, and whose prior ``seen_count`` is
    already ``> 1``, and whose ``updated_at`` is within
    ``PRECIS_ALERT_RERAISE_THROTTLE_SECONDS`` (default 900s / 15min) of
    now, is a pure no-op — the nursery calls this every minute for every
    still-open condition, and writing ``meta`` on every one of those
    passes is the reraise-storm this throttle exists to kill. A change in
    content, the *first* repeat sighting (so the seen_count>1 "seen more
    than once" display invariant holds by the second sighting), or a
    sighting stale enough to need a liveness refresh, always writes. Once
    throttled, ``seen_count`` / ``updated_at`` become coarse by design —
    nothing reads the exact count, only a ``seen_count > 1`` display
    boolean, so under-counting during a throttle window is harmless.

    ``extra_meta`` (e.g. a backlog detector's true pre-``LIMIT`` ``total``)
    is merged into the stored ``meta`` on both the first INSERT and any
    later refresh. It's subject to the same reraise throttle as ``detail``
    above, so a slowly-changing value can be up to the throttle window
    stale on a repeat sighting — fine for advisory signage.
    """
    if "/" in source:
        raise ValueError(
            f"alert source {source!r} may not contain '/': the composite id "
            "<source>/<fingerprint> splits on the first slash"
        )
    if not fingerprint:
        raise ValueError(f"alert fingerprint for source {source!r} must be non-empty")
    # Alert bodies are detector/forensics output that can echo a command line
    # or an env dump; nobody can rephrase them, so mask rather than refuse.
    title = mask_secrets(title)
    detail = mask_secrets(detail)
    extra_meta = mask_secrets_deep(extra_meta)
    severity = _norm_severity(severity)
    throttle = timedelta(seconds=_throttle_seconds())
    rule_id = alert_ids.rule_id(source, fingerprint)
    if rule_id is None:
        log.warning(
            "raise_alert: unregistered failure id %s/%s — add an AlertRule to "
            "precis.alert_ids",
            source,
            fingerprint,
        )
    if on_core():
        wanted: dict[str, Any] = {"severity": severity}
        if rule_id is not None:
            wanted["rule_id"] = rule_id
        if subject_ref_id is not None:
            wanted["subject_ref_id"] = int(subject_ref_id)
        wanted.update(extra_meta or {})
        core_id, is_new = retry_locked(
            lambda: _raise_core(
                store,
                source=source,
                fingerprint=fingerprint,
                title=title,
                detail=detail,
                severity=severity,
                wanted=wanted,
                subject_ref_id=None if subject_ref_id is None else int(subject_ref_id),
            ),
            label=f"raise_alert source={source}",
        )
        return _sighted(store, "core", source, fingerprint, core_id, is_new)
    if stood_down(store):
        ledger_id, is_new = _ledger_raise(
            store, source, fingerprint, title, detail, severity
        )
        return _sighted(store, "ledger", source, fingerprint, ledger_id, is_new)

    def _do() -> tuple[int, bool]:
        with store.tx() as conn:
            # Serialize concurrent raises of the SAME (source, fingerprint)
            # across the cluster's many nursery instances. The SELECT-then-
            # INSERT dedup below is not atomic on its own, so without this two
            # nodes could both miss the existing open alert and both INSERT —
            # which the partial unique index uq_alert_open_source_fingerprint
            # (migration 0030, rebuilt off columns by 0099) would then reject
            # with a violation. The transaction-scoped advisory lock makes the
            # check-then-insert atomic per fingerprint; it releases at
            # COMMIT/ROLLBACK.
            #
            # This lock BLOCKS (unlike an ``_try`` variant) — under prod's
            # ``lock_timeout=5s`` a burst of hosts raising the same
            # fingerprint in the same instant (e.g. a fleet-wide spin-loop
            # condition every nursery pass detects at once) can trip
            # ``LockNotAvailable`` here, so the whole ``with store.tx()``
            # block is wrapped in :func:`retry_locked` below — each retry
            # opens a brand new transaction (the lock is transaction-scoped,
            # so a fresh transaction is required anyway). The two-arg
            # (classid, objid) form hashes source and fingerprint
            # separately, so "a"+"bc" can't alias "ab"+"c" and there's no
            # NUL separator (PostgreSQL text rejects 0x00).
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (source, fingerprint),
            )
            # Rolling-deploy transition shim: the fleet deploys host-by-host
            # over minutes, so an old-code node can still be inserting open
            # alerts with alert_source/fingerprint COLUMNS NULL (it only wrote
            # meta) while this node is already running the column-based dedup.
            # The COALESCE fallback lets a new-code node still match that old
            # row instead of missing it and inserting a duplicate that then
            # never dedups or resolves. Drop the COALESCE once no open alert
            # row has NULL alert_source/fingerprint columns.
            existing = conn.execute(
                """
                SELECT r.ref_id, r.title, r.updated_at,
                       meta->>'severity' AS severity,
                       meta->>'detail' AS detail,
                       (meta->>'seen_count')::int AS seen_count
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'alert'
                   AND r.retired_at IS NULL
                   AND COALESCE(r.alert_source, r.meta->>'alert_source') = %s
                   AND COALESCE(r.fingerprint, r.meta->>'fingerprint') = %s
                   AND t.namespace = 'OPEN'
                   AND t.value = %s
                 ORDER BY r.created_at DESC
                 LIMIT 1
                """,
                (source, fingerprint, STATE_OPEN),
            ).fetchone()

            if existing is not None:
                ref_id = int(existing[0])
                prior_title = existing[1]
                prior_updated_at = existing[2]
                prior_severity = existing[3]
                prior_detail = existing[4] or ""
                prior_seen_count = int(existing[5] or 1)

                changed = (
                    title != prior_title
                    or severity != prior_severity
                    or detail != prior_detail
                )
                first_repeat = prior_seen_count <= 1
                stale = (datetime.now(UTC) - prior_updated_at) >= throttle
                write = changed or first_repeat or stale

                if write:
                    seen = prior_seen_count + 1
                    patch = {
                        "seen_count": seen,
                        "severity": severity,
                        "detail": detail,
                    }
                    if rule_id is not None:
                        patch["rule_id"] = rule_id
                    if extra_meta:
                        patch.update(extra_meta)
                    store.update_ref(ref_id, title=title, meta_patch=patch, conn=conn)
                    # Severity can change between sightings (a loop that gets
                    # worse); keep exactly one severity: tag.
                    _set_severity_tag(store, ref_id, severity, conn=conn)
                if subject_ref_id is not None:
                    # Backfill too: an alert minted before subject links
                    # existed picks its edge up on the next sighting.
                    _ensure_subject_link(store, conn, ref_id, int(subject_ref_id))
                return ref_id, False

            meta: dict[str, Any] = {
                "alert_source": source,
                "fingerprint": fingerprint,
                "severity": severity,
                "detail": detail,
                "seen_count": 1,
            }
            if rule_id is not None:
                meta["rule_id"] = rule_id
            if subject_ref_id is not None:
                meta["subject_ref_id"] = int(subject_ref_id)
            if extra_meta:
                meta.update(extra_meta)
            ref = store.insert_ref(
                kind="alert", slug=None, title=title, meta=meta, conn=conn
            )
            # Dual-write the dedup identity onto the real columns (migration
            # 0099) — the partial unique index and every subsequent dedup
            # lookup key off these, not the meta copy above (kept for
            # rollback safety / uniform shape).
            conn.execute(
                "UPDATE refs SET alert_source = %s, fingerprint = %s WHERE ref_id = %s",
                (source, fingerprint, ref.id),
            )
            for tag in (
                Tag.open(STATE_OPEN),
                Tag.open(f"alert-source:{source}"),
                Tag.open(f"severity:{severity}"),
            ):
                store.add_tag(ref.id, tag, set_by="system", conn=conn)
            if subject_ref_id is not None:
                _ensure_subject_link(store, conn, int(ref.id), int(subject_ref_id))
            return int(ref.id), True

    old_id, is_new = retry_locked(_do, label=f"raise_alert source={source}")
    return _sighted(store, "legacy", source, fingerprint, old_id, is_new)


def open_alert_severity(store: Store, *, source: str, fingerprint: str) -> str | None:
    """Return the ``severity`` of the currently-open alert for ``(source,
    fingerprint)``, or ``None`` if none is open.

    Read-only sibling of the dedup SELECT in :func:`raise_alert` (same
    ``COALESCE`` rolling-deploy shim, same ``t.namespace = 'OPEN'`` join,
    same ``ORDER BY created_at DESC LIMIT 1``) — a caller that needs to
    know the *prior* severity before calling ``raise_alert`` (e.g. to
    detect a warn→critical escalation, which bumps an existing open row
    rather than inserting a fresh one, so ``is_new`` alone can't signal
    it) reads it here first. Stood down, it reads this process's ledger.
    """
    if on_core():
        with _core(store) as content:
            found = _open_core(content, source, fingerprint)
            return None if found is None else _data(found).get("severity")
    if stood_down(store):
        with _LEDGER_LOCK:
            entry = _ledger(store).get((source, fingerprint))
        return entry.severity if entry is not None else None
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT meta->>'severity' AS severity
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert'
               AND r.retired_at IS NULL
               AND COALESCE(r.alert_source, r.meta->>'alert_source') = %s
               AND COALESCE(r.fingerprint, r.meta->>'fingerprint') = %s
               AND t.namespace = 'OPEN'
               AND t.value = %s
             ORDER BY r.created_at DESC
             LIMIT 1
            """,
            (source, fingerprint, STATE_OPEN),
        ).fetchone()
    return row[0] if row is not None else None


def resolve_alert_by_fingerprint(
    store: Store, *, source: str, fingerprint: str, resolved_by: str = ""
) -> bool:
    """Resolve the open alert (if any) for one exact ``(source,
    fingerprint)`` pair, leaving every other open alert under ``source``
    untouched. Returns ``True`` if an open alert was flipped.

    :func:`resolve_stale_alerts` closes everything under a source that
    isn't in a caller-supplied live set — sound when a source hosts
    exactly one alert family (the common case across this codebase's
    sweeps), but wrong when a source is shared across unrelated
    conditions (``nanopub_ots`` carries both the per-batch
    ``stuck-pending:<id>`` alerts and the single ``audit-mismatch``
    alert): a caller that only knows about one condition must not have
    the authority to silently resolve the other by omission. Same
    dedup lookup as :func:`raise_alert` / :func:`open_alert_severity`,
    same flip as :func:`resolve_alert`. Stood down, it drops the ledger
    entry and writes nothing.
    """
    if on_core():
        with _core(store) as content:
            found = _open_core(content, source, fingerprint)
            if found is None:
                return False
            return _flip_core(content, found, resolved_by=resolved_by)
    if stood_down(store):
        with _LEDGER_LOCK:
            had = _ledger(store).pop((source, fingerprint), None) is not None
        if had:
            log.info("alert %s/%s resolved (logged only)", source, fingerprint)
        return had
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert'
               AND r.retired_at IS NULL
               AND COALESCE(r.alert_source, r.meta->>'alert_source') = %s
               AND COALESCE(r.fingerprint, r.meta->>'fingerprint') = %s
               AND t.namespace = 'OPEN'
               AND t.value = %s
             ORDER BY r.created_at DESC
             LIMIT 1
            """,
            (source, fingerprint, STATE_OPEN),
        ).fetchone()
        if row is None:
            return False
        _flip_resolved(store, conn, int(row[0]), resolved_by=resolved_by)
    return True


def _flip_resolved(
    store: Store, conn: Any, ref_id: int, *, resolved_by: str = ""
) -> None:
    """Flip one open alert to resolved, inside the caller's transaction.

    The single place the safety-critical pairing lives: the
    ``alert-state`` tag swap and the ``resolved_at`` column (+ meta
    mirror) write move together, because the partial unique index
    (0099) keys off ``resolved_at IS NULL``, not the tag. Both
    :func:`resolve_stale_alerts` and :func:`resolve_alert` call this —
    keep them on it so the two writes can't drift apart.
    """
    store.remove_tag(ref_id, Tag.open(STATE_OPEN), conn=conn)
    store.add_tag(ref_id, Tag.open(STATE_RESOLVED), set_by="system", conn=conn)
    _stamp_resolved(conn, ref_id, resolved_by=resolved_by)


def _stamp_resolved(conn: Any, ref_id: int, *, resolved_by: str = "") -> None:
    """Set ``resolved_at`` (column + meta mirror) on one alert row."""
    conn.execute(
        "UPDATE refs SET resolved_at = now(), "
        "meta = meta || jsonb_build_object("
        "'resolved_at', to_char(now(), 'YYYY-MM-DD\"T\"HH24:MI:SSOF'))"
        + (" || jsonb_build_object('resolved_by', %s::text)" if resolved_by else "")
        + ", updated_at = now() WHERE ref_id = %s",
        ((resolved_by, ref_id) if resolved_by else (ref_id,)),
    )


def sync_resolved_at_with_tags(
    conn: Any, ref_id: int, *, resolved_by: str = ""
) -> None:
    """Reconcile ``refs.resolved_at`` with the alert-state tags.

    The safety hook behind the agent-facing ``tag`` verb: call it in the
    same transaction as a direct tag edit on an alert (``AlertHandler``
    does). The 0099 partial unique index keys off ``resolved_at IS
    NULL``, not the tag, so any tag flip that changes whether the alert
    is open must move the column too — a tag-only resolve used to leave
    the unique-index slot occupied, turning the next ``raise_alert`` of
    a still-live condition into a violation.

    Reconciles by *final* state, not by which tags the call passed, so
    ``remove=['alert-state:open']`` alone is as safe as the full swap:

    * open tag gone, ``resolved_at`` NULL → stamp it (manual resolve).
    * open tag present, ``resolved_at`` set → clear it (manual reopen) —
      unless another open alert now holds the same ``(alert_source,
      fingerprint)`` slot (the condition re-raised after the resolve),
      in which case raise :class:`BadInput`: that fresh row is the live
      one, and reopening history would violate the unique index.

    No-op for a non-alert / deleted ref or when tag and column already
    agree.
    """
    row = conn.execute(
        """
        SELECT r.resolved_at, r.alert_source, r.fingerprint,
               EXISTS (
                   SELECT 1 FROM ref_tags rt
                     JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN' AND t.value = %s
               ) AS is_open
          FROM refs r
         WHERE r.ref_id = %s AND r.kind = 'alert' AND r.retired_at IS NULL
        """,
        (STATE_OPEN, ref_id),
    ).fetchone()
    if row is None:
        return
    resolved_at, source, fingerprint, is_open = row
    if not is_open and resolved_at is None:
        _stamp_resolved(conn, ref_id, resolved_by=resolved_by)
    elif is_open and resolved_at is not None:
        conflict = conn.execute(
            """
            SELECT ref_id FROM refs
             WHERE kind = 'alert' AND retired_at IS NULL
               AND resolved_at IS NULL
               AND alert_source = %s AND fingerprint = %s
               AND ref_id <> %s
             LIMIT 1
            """,
            (source, fingerprint, ref_id),
        ).fetchone()
        if conflict is not None:
            raise BadInput(
                f"cannot reopen alert id={ref_id}: the condition was "
                f"re-raised as alert id={int(conflict[0])}, which now "
                "holds the open slot for this (source, fingerprint)",
                next=f"triage the live alert instead: {render_verb('get', 'alert', id=int(conflict[0]))}",
            )
        conn.execute(
            "UPDATE refs SET resolved_at = NULL, "
            "meta = meta - 'resolved_at' - 'resolved_by', "
            "updated_at = now() WHERE ref_id = %s",
            (ref_id,),
        )


def resolve_stale_alerts(
    store: Store,
    *,
    source: str,
    live_fingerprints: Iterable[str],
) -> int:
    """Resolve open alerts of ``source`` whose condition has cleared.

    An open alert whose fingerprint is not in ``live_fingerprints`` is
    flipped ``alert-state:open`` → ``alert-state:resolved`` and stamped
    ``resolved_at`` (both the real column and, dual-written, ``meta``).
    Returns the number resolved. The row is kept for history. Call this
    once per detector pass with the full current fingerprint set so a
    fixed problem disappears from the open list on the next pass. The
    tag flip and the ``resolved_at`` column write happen in the same
    transaction — the invariant is that they flip together, since the
    partial unique index (0099) keys off ``resolved_at IS NULL``, not
    the tag. Stood down, it drops this process's ledger entries instead.
    """
    live = set(live_fingerprints)
    if on_core():
        with _core(store) as content:
            stale = [
                row
                for row in _all(content, tags=[STATE_OPEN, f"alert-source:{source}"])
                if _data(row).get("alert_source") == source
                and _data(row).get("fingerprint") not in live
            ]
            return sum(_flip_core(content, row) for row in stale)
    if stood_down(store):
        return _ledger_resolve(store, source, live)
    resolved = 0
    with store.tx() as conn:
        # Rolling-deploy transition shim (same as raise_alert's dedup
        # SELECT): an old-code node may have left open alert rows with the
        # alert_source/fingerprint COLUMNS NULL (meta-only write). The
        # COALESCE fallback lets this pass still find and resolve them.
        # Drop once no open alert row has NULL alert_source/fingerprint
        # columns.
        rows = conn.execute(
            """
            SELECT r.ref_id, COALESCE(r.fingerprint, r.meta->>'fingerprint')
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert'
               AND r.retired_at IS NULL
               AND COALESCE(r.alert_source, r.meta->>'alert_source') = %s
               AND t.namespace = 'OPEN'
               AND t.value = %s
            """,
            (source, STATE_OPEN),
        ).fetchall()
        for ref_id_raw, fp in rows:
            if fp in live:
                continue
            _flip_resolved(store, conn, int(ref_id_raw))
            resolved += 1
    return resolved


#: Quiet window (seconds) after which an open alert whose raising probe has
#: not re-fired is auto-resolved (gr500373). Keyed by ``(alert_source,
#: fingerprint LIKE pattern)``. Only ``cap-hourly`` is listed for budget: an
#: hourly cap resets within the hour, so 2h of quiet means it cleared. The
#: breaker refreshes a standing trip every ``budget.breaker._ALERT_REFRESH_S``,
#: but only when a paid call reaches its gate, so ``cap-daily`` (which can
#: stand overnight with no calls) is NOT auto-resolved here. The off-lane-pin
#: alert is raised only when jobs are reaped (they are already failed) and
#: otherwise resolved on rejoin; a node still off-lane after 24h is closed
#: here as a reported incident, not as "cleared" -- re-reaping re-raises it.
QUIET_RESOLVE_BUDGET_S = 2 * 3600
QUIET_RESOLVE_OFF_LANE_S = 24 * 3600
QUIET_RESOLVE_WINDOWS: tuple[tuple[str, str, int], ...] = (
    ("budget", "cap-hourly", QUIET_RESOLVE_BUDGET_S),
    ("sweeper", "off-lane-pin:%", QUIET_RESOLVE_OFF_LANE_S),
)
#: ``resolved_by`` stamped on quiet auto-resolves (visible in alert history).
QUIET_RESOLVED_BY = "auto:quiet-window"


def resolve_quiet_alerts(
    store: Store,
    *,
    windows: Iterable[tuple[str, str, int]] = QUIET_RESOLVE_WINDOWS,
) -> int:
    """Auto-resolve open alerts whose probe has been quiet past its window.

    For each ``(source, fingerprint_like, quiet_s)``: an open alert whose
    ``updated_at`` (bumped by every non-throttled re-raise, so at most the
    reraise throttle stale while the condition holds) is older than
    ``quiet_s`` is resolved with ``resolved_by=QUIET_RESOLVED_BY`` and the
    resolve is logged. Alerts still firing are never touched. Returns the
    number resolved.

    Stood down (:func:`stood_down`) it resolves nothing: the alert tables
    are frozen, and a pre-copy open alert would only fail the UPDATE.
    """
    if on_core():
        resolved = 0
        with _core(store) as content:
            for source, like, quiet_s in windows:
                cutoff = datetime.now(UTC) - timedelta(seconds=quiet_s)
                for row in _all(content, tags=[STATE_OPEN, f"alert-source:{source}"]):
                    fp = _data(row).get("fingerprint")
                    last = _last_seen(row)
                    if (
                        _data(row).get("alert_source") != source
                        or not isinstance(fp, str)
                        or not _like(fp, like)
                        or last >= cutoff
                    ):
                        continue
                    # A detector may have sighted it since the scan: the
                    # flip checks the cutoff again under the record's lock.
                    if not _flip_core(
                        content,
                        row,
                        resolved_by=QUIET_RESOLVED_BY,
                        unless=partial(_seen_since, cutoff),
                    ):
                        continue
                    log.info(
                        "alerts: auto-resolved quiet alert %s/%s (id=%s): no re-fire "
                        "since %sZ (window %ds)",
                        source,
                        fp,
                        row.id,
                        last.astimezone(UTC).strftime("%Y-%m-%dT%H:%M"),
                        quiet_s,
                    )
                    resolved += 1
        return resolved
    if stood_down(store):
        return 0
    resolved = 0
    for source, like, quiet_s in windows:
        cutoff = datetime.now(UTC) - timedelta(seconds=quiet_s)
        with store.tx() as conn:
            rows = conn.execute(
                """
                SELECT r.ref_id, r.fingerprint, r.updated_at
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'alert'
                   AND r.retired_at IS NULL
                   AND r.resolved_at IS NULL
                   AND r.alert_source = %s
                   AND r.fingerprint LIKE %s
                   AND r.updated_at < %s
                   AND t.namespace = 'OPEN'
                   AND t.value = %s
                """,
                (source, like, cutoff, STATE_OPEN),
            ).fetchall()
            for ref_id, fp, updated_at in rows:
                _flip_resolved(store, conn, int(ref_id), resolved_by=QUIET_RESOLVED_BY)
                log.info(
                    "alerts: auto-resolved quiet alert %s/%s (id=%s): no re-fire "
                    "since %sZ (window %ds)",
                    source,
                    fp,
                    ref_id,
                    updated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M"),
                    quiet_s,
                )
                resolved += 1
    return resolved


def resolve_alert(store: Store, ref_id: int, *, resolved_by: str = "") -> bool:
    """Manually resolve (dismiss) one open alert. Returns ``True`` if flipped.

    The single-ref sibling of :func:`resolve_stale_alerts` — same flip
    (``alert-state:open`` → ``alert-state:resolved`` + ``resolved_at``
    column and meta mirror, one transaction) so the 0099 partial unique
    index invariant holds. The agent-facing ``tag`` verb is equally safe
    (``AlertHandler`` runs :func:`sync_resolved_at_with_tags` in the
    same transaction as the tag edit); this is the direct-store path for
    code that already holds a ``Store``, like the web dismiss route.

    ``resolved_by`` (e.g. ``"operator"``) is recorded in meta to keep
    manual dismissals distinguishable from detector auto-resolves in the
    history view. Dismissal is not suppression: a condition that still
    exists is re-raised as a fresh alert on the next detector pass.

    Returns ``False`` (no-op) when ``ref_id`` is not a live, open alert —
    covers the benign race of dismissing an alert a detector pass just
    auto-resolved.
    """
    if on_core():
        with _core(store) as content:
            rows = content.get(ref_id, follow=False)
            if not rows or rows[0].type != _type() or not _is_open(rows[0]):
                return False
            return _flip_core(content, rows[0], resolved_by=resolved_by)
    if stood_down(store):
        return False
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %s
               AND r.kind = 'alert'
               AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value = %s
            """,
            (ref_id, STATE_OPEN),
        ).fetchone()
        if row is None:
            return False
        _flip_resolved(store, conn, ref_id, resolved_by=resolved_by)
    return True


def ack_alert(
    store: Store,
    ref_id: int,
    *,
    until: datetime,
    acked_by: str = "",
) -> bool:
    """Silence one open alert until ``until`` without resolving it.

    Writes ``meta.acked_until`` (+ ``acked_by``) via ``update_ref`` — never
    via a tag, and the row keeps ``alert-state:open`` / ``resolved_at IS
    NULL`` (see :data:`ACKED_SQL`). Returns ``False`` when ``ref_id`` is not
    a live open alert. A resolve → re-raise mints a new row, so the ack does
    not carry over.
    """
    if until.tzinfo is None:
        raise ValueError("ack_alert: until must be timezone-aware (UTC)")
    if on_core():
        with _core(store) as content:
            return _ack_core(content, ref_id, until=until, acked_by=acked_by)
    if stood_down(store):
        # Old rows are frozen after the copy; the ledger has no rows to ack.
        return False
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %s AND r.kind = 'alert' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = %s
            """,
            (ref_id, STATE_OPEN),
        ).fetchone()
        if row is None:
            return False
        store.update_ref(
            ref_id,
            meta_patch={
                "acked_until": until.astimezone(UTC).isoformat(),
                "acked_by": acked_by,
            },
            conn=conn,
        )
    return True


def unack_alert(store: Store, ref_id: int) -> bool:
    """Clear an ack (``acked_until`` set to now) so the alert reads as live again."""
    return ack_alert(store, ref_id, until=datetime.now(UTC), acked_by="")


def list_open_alerts(
    store: Store, *, limit: int = 200, include_acked: bool = False
) -> list[dict[str, Any]]:
    """Open alerts, newest-first, with source / fingerprint / severity / counters.

    Acknowledged alerts (``meta.acked_until`` in the future) are skipped
    unless ``include_acked``; each row carries ``acked_until`` (or ``None``).

    Row contract, on every layout: ``ref_id``, ``title``, ``source``,
    ``fingerprint``, ``severity``, ``detail``, ``subject_ref_id``,
    ``seen_count``, ``created_at``, ``updated_at``, ``acked_until`` and
    ``total`` — the ``total`` a caller passed in ``extra_meta`` (a
    detector's true count before its ``LIMIT``) as an int, else ``None``
    (always ``None`` from the stood-down ledger, which keeps no
    ``extra_meta``).

    Shared read used by the ``/alerts`` web tab (and available to any
    operator preamble). Answered by the layout that took the raises: the
    core kind when selected, this process's ledger while stood down (no
    ``ref_id``; acks need a row, so none), else the old rows.
    """
    if on_core():
        with _core(store) as content:
            return open_core(content, include_acked=include_acked)[:limit]
    if stood_down(store):
        with _LEDGER_LOCK:
            entries = list(_ledger(store).items())
        return _ranked(
            [
                {
                    "ref_id": None,
                    "title": seen.title,
                    "source": source,
                    "fingerprint": fingerprint,
                    "severity": seen.severity,
                    "detail": seen.detail,
                    "subject_ref_id": None,
                    "seen_count": seen.count,
                    "created_at": seen.first_seen,
                    "updated_at": seen.last_seen,
                    "acked_until": None,
                    "total": None,
                }
                for (source, fingerprint), seen in entries
            ]
        )[:limit]
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id,
                   r.title,
                   r.alert_source            AS source,
                   COALESCE(r.fingerprint, r.meta->>'fingerprint')
                                             AS fingerprint,
                   r.meta->>'severity'       AS severity,
                   r.meta->>'detail'         AS detail,
                   r.meta->>'subject_ref_id' AS subject_ref_id,
                   COALESCE((r.meta->>'seen_count')::int, 1) AS seen_count,
                   r.created_at,
                   r.updated_at,
                   CASE WHEN {acked} THEN r.meta->>'acked_until' END,
                   r.meta->>'total'
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert'
               AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value = %s
               {filter}
             ORDER BY CASE r.meta->>'severity'
                        WHEN 'critical' THEN 0
                        WHEN 'warn' THEN 1
                        ELSE 2 END,
                      r.updated_at DESC
             LIMIT %s
            """.format(
                acked=ACKED_SQL,
                filter="" if include_acked else f"AND NOT {ACKED_SQL}",
            ),
            (STATE_OPEN, limit),
        ).fetchall()
    return [
        {
            "ref_id": int(r[0]),
            "title": r[1],
            "source": r[2],
            "fingerprint": r[3],
            "severity": r[4],
            "detail": r[5],
            "subject_ref_id": int(r[6]) if r[6] is not None else None,
            "seen_count": int(r[7]),
            "created_at": r[8],
            "updated_at": r[9],
            "acked_until": r[10],
            "total": _total(r[11]),
        }
        for r in rows
    ]


def _ranked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The old ``ORDER BY``: critical, warn, the rest; then newest first."""
    rank = {"critical": 0, "warn": 1}
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    rows.sort(key=lambda r: rank.get(r["severity"], 2))
    return rows


def open_alert_sources(store: Store, *, like: str = "%") -> list[str]:
    """Sources with an open alert whose name matches SQL ``like``, sorted.

    E.g. ``like="watchdog:%"``. Answered by the same layout as
    :func:`list_open_alerts`; acknowledged alerts count as open.
    """
    if on_core():
        with _core(store) as content:
            sources = {
                _data(row).get("alert_source")
                for row in _all(content, tags=[STATE_OPEN])
            }
    elif stood_down(store):
        with _LEDGER_LOCK:
            sources = {source for source, _ in _ledger(store)}
    else:
        sources = {
            row["source"]
            for row in list_open_alerts(store, limit=1_000_000, include_acked=True)
        }
    return sorted(s for s in sources if isinstance(s, str) and _like(s, like))


def alert_history(store: Store, *, source: str, fingerprint: str) -> dict[str, Any]:
    """Everything the failure id ``<source>/<fingerprint>`` has ever done.

    The agent-facing single-id read (``get(kind='alert',
    id='watchdog:discovery/embed')``): is it open *now*, and has it come
    back before? ``state`` is ``"open"`` when a live open row exists
    (``open`` carries that row's ref_id / severity / seen_count /
    timestamps), else ``"resolved"`` when only history exists, else
    ``"never"`` — a well-formed "not broken" answer, never NotFound, so
    "is X broken?" can be answered "no". ``recurrence`` counts every row
    sharing the id (open + resolved + retired); ``first_seen`` /
    ``last_seen`` span them; ``last_resolved_at`` is the newest close.
    """
    if on_core():
        return _history_core(store, source=source, fingerprint=fingerprint)
    with store.pool.connection() as conn:
        agg = conn.execute(
            """
            SELECT count(*), min(created_at), max(updated_at), max(resolved_at)
              FROM refs
             WHERE kind = 'alert'
               AND COALESCE(alert_source, meta->>'alert_source') = %s
               AND COALESCE(fingerprint, meta->>'fingerprint') = %s
            """,
            (source, fingerprint),
        ).fetchone()
        live = conn.execute(
            """
            SELECT r.ref_id, r.title, r.meta->>'severity',
                   COALESCE((r.meta->>'seen_count')::int, 1),
                   r.meta->>'detail', r.created_at, r.updated_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert' AND r.retired_at IS NULL
               AND COALESCE(r.alert_source, r.meta->>'alert_source') = %s
               AND COALESCE(r.fingerprint, r.meta->>'fingerprint') = %s
               AND t.namespace = 'OPEN' AND t.value = %s
             ORDER BY r.created_at DESC
             LIMIT 1
            """,
            (source, fingerprint, STATE_OPEN),
        ).fetchone()
    recurrence = int(agg[0]) if agg and agg[0] else 0
    out: dict[str, Any] = {
        "source": source,
        "fingerprint": fingerprint,
        "state": "open" if live else ("resolved" if recurrence else "never"),
        "recurrence": recurrence,
        "first_seen": agg[1] if agg else None,
        "last_seen": agg[2] if agg else None,
        "last_resolved_at": agg[3] if agg else None,
        "open": None,
    }
    if live:
        out["open"] = {
            "ref_id": int(live[0]),
            "title": live[1],
            "severity": live[2],
            "seen_count": int(live[3]),
            "detail": live[4],
            "created_at": live[5],
            "updated_at": live[6],
        }
    return out


def _set_severity_tag(store: Store, ref_id: int, severity: str, *, conn: Any) -> None:
    """Keep exactly one ``severity:`` open tag on an alert."""
    for sev in SEVERITIES:
        if sev != severity:
            store.remove_tag(ref_id, Tag.open(f"severity:{sev}"), conn=conn)
    store.add_tag(ref_id, Tag.open(f"severity:{severity}"), set_by="system", conn=conn)


#: Env var holding the Discord delivery target for critical-alert pushes — a
#: ``discord/<guild>/<channel>[/<thread>]`` string, the *same* channel the daily
#: news briefing is delivered to. Unset by default, so the push path merges
#: dark: alerts still land in the ``/alerts`` tab and agent triage surface, but
#: nothing is posted until an operator wires the channel. Set it to actually get
#: paged (the whole point of severity ``critical`` — a stalled planner or a dead
#: worker that would otherwise fester unseen for days). Delivery reuses the
#: asa_bot bot + ``pg_notify('precis.messages')`` path (there are no Discord
#: webhooks in this deployment — the bridge is a bot), so no new secret.
#: The value is a **Discord channel target** — ``discord/<guild>/<channel>`` —
#: NOT an outbound webhook URL. There are no Discord webhooks in this deployment
#: (the bridge is the asa_bot bot via ``pg_notify('precis.messages')``), so a
#: ``https://…`` URL here is silently undeliverable.
OPS_ALERT_TARGET_ENV = "PRECIS_OPS_ALERT_TARGET"


def _ops_alert_target() -> str:
    """Return the configured ops-alert **channel target** (not a webhook URL).

    ``PRECIS_OPS_ALERT_TARGET`` is the value (a Discord channel
    ``discord/<guild>/<channel>``) — NOT an outbound webhook, so a URL there
    won't deliver.
    """
    return os.environ.get(OPS_ALERT_TARGET_ENV, "")


#: Rule line heading every ops-channel post (gr491339). Discord has no
#: horizontal rule and collapses consecutive same-author posts under one
#: header, so successive doctor-report/alert pushes run together; a short
#: box-drawing rule marks where each post starts.
OPS_POST_DIVIDER = "─" * 24


def _ops_post_body(body: str, *, now: datetime | None = None) -> str:
    """Return ``body`` headed by the divider and a Discord timestamp line.

    ``<t:epoch:f>`` renders in the reader's locale from a UTC epoch
    stamped at queue time. Kept pure so the payload shape is unit-testable
    without a store.
    """
    epoch = int((now or datetime.now(UTC)).timestamp())
    return f"{OPS_POST_DIVIDER}\n<t:{epoch}:f>\n\n{body}"


@dataclass(frozen=True)
class OpsPush:
    """What :func:`queue_ops_message` did with one page.

    ``outcome`` is ``queued`` (a message row for asa_bot), ``spooled`` (a
    file on the ops spool), ``dropped`` (nowhere to put it), ``failed``
    (the spool write failed) or ``dark`` (no target configured). Truthy
    only when the page was written somewhere; ``why`` says why it was not
    queued.
    """

    outcome: str
    why: str = ""

    def __bool__(self) -> bool:
        return self.outcome in ("queued", "spooled")


def _page_key(reason: str, title: str, body: str) -> str:
    # The reason alone names a fingerprint but not its source, so two
    # sources sharing a fingerprint would overwrite each other's drop
    # before the drain. Keying on the whole page keeps distinct pages
    # apart; only an identical page repeated before the drain collapses.
    page = "\0".join((reason, title, body))
    return "ops-" + hashlib.sha256(page.encode()).hexdigest()[:16]


def push_ops_message(
    store: Store | None,
    title: str,
    body: str,
    *,
    reason: str = "",
    raise_on_error: bool = False,
    key: str | None = None,
    once: str | None = None,
) -> OpsPush:
    """Push ``body`` to the ops Discord channel; return what happened.

    The one delivery decision for an ops page. Queues a ``kind='message'``
    to the channel configured by ``PRECIS_OPS_ALERT_TARGET`` and fires
    ``pg_notify('precis.messages', …)`` in the same tx, as
    ``MessageHandler.put`` / ``briefing._deliver`` do — asa_bot (the one
    process holding a Discord socket) then posts it. The stored body is
    wrapped by :func:`_ops_post_body` — divider + ``<t:epoch:f>`` timestamp —
    so consecutive posts in the channel read as separate reports (gr491339).

    The database-free ops spool (:func:`spool_ops_message`) takes the page
    instead when there is no store, when :func:`stood_down` (the message
    kind has no core layout, so a copied database has frozen it, whatever
    the alert kind switch says; an unreadable ledger counts as frozen), or
    when the insert fails. The spool file is named by ``key`` (the
    Alertmanager receiver passes its group key) or by a hash of the page.
    ``once`` is a delivery key: a message row is queued once per key, so a
    retried page that already went out is acknowledged, not posted again.
    Title and body are masked for secrets before either is written.

    Returns an :class:`OpsPush`, falsy when nothing was written. Never
    raises by default: a failed push must not break the caller's pass. With
    ``raise_on_error`` a push that wrote nothing raises instead.
    """
    target = _ops_alert_target().strip()
    if not target:
        return OpsPush("dark", f"{OPS_ALERT_TARGET_ENV} unset")
    title, body = mask_secrets(title), mask_secrets(body)
    spool_key = key or _page_key(reason, title, body)
    if store is None:
        why = "no database"
    elif stood_down(store):
        why = "message tables frozen or copy ledger unreadable"
    else:
        try:
            _insert_ops_message(
                store, title, body, target=target, reason=reason, once=once
            )
        except Exception:
            log.warning("queue_ops_message: insert failed", exc_info=True)
            why = "db queue failed"
        else:
            return OpsPush("queued")
    return _spool_page(title, body, target, spool_key, why, raise_on_error)


def queue_ops_message(
    store: Store | None,
    title: str,
    body: str,
    *,
    reason: str = "",
    raise_on_error: bool = False,
    key: str | None = None,
) -> bool:
    """:func:`push_ops_message` for callers that only ask whether the page
    was written somewhere (queued or spooled)."""
    return bool(
        push_ops_message(
            store, title, body, reason=reason, raise_on_error=raise_on_error, key=key
        )
    )


def _insert_ops_message(
    store: Store,
    title: str,
    body: str,
    *,
    target: str,
    reason: str,
    once: str | None = None,
) -> None:
    """One message row for asa_bot and its notify, in one transaction.

    With ``once``, the key is taken under a transaction lock and the row is
    skipped when a message with that delivery key exists already.
    """
    from precis.store.types import ChunkInsert

    with store.tx() as conn:
        meta: dict[str, Any] = {
            "target": target,
            "status": "queued",
            "reason": reason or title,
            "author": "asa",
            "proactive": True,
        }
        if once:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('ops-page'), hashtext(%s))",
                (once,),
            )
            if store.find_ref_by_meta(kind="message", key="delivery_key", value=once):
                return
            meta["delivery_key"] = once
        ref = store.insert_ref(
            kind="message",
            slug=None,
            title=title[:200],
            meta=meta,
            conn=conn,
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text=_ops_post_body(body),
                    meta={"chunk_kind": "message_body"},
                )
            ],
            conn=conn,
        )
        conn.execute(
            "SELECT pg_notify('precis.messages', %s)",
            (json.dumps({"ref_id": ref.id, "target": target, "author": "asa"}),),
        )


#: Ops-alert spool — the DB-free fallback lane (gr814304 review).
#: ``queue_ops_message`` needs a Postgres write, so a full data volume (the
#: exact failure the backup alerts report) takes the whole path down: the
#: Alertmanager receiver's 500 only makes Alertmanager retry a queue that
#: cannot accept. When the DB write fails the receiver instead drops one
#: JSON file per alert group onto a share every node mounts; asa_bot's
#: spool drain posts it to the ops channel — NAS mount in, Discord socket
#: out, no DB anywhere. ``PRECIS_OPS_SPOOL_DIR`` names the dir; unset, it
#: derives from ``PRECIS_UPLOAD_STAGING`` (already in the receiver unit's
#: env via precis_identity_env) as a sibling dir on the same share. The
#: asa_common plist env wires the same path for the drain side.
OPS_SPOOL_DIR_ENV = "PRECIS_OPS_SPOOL_DIR"

#: Sibling of the upload staging dir, same share — keep the name in step
#: with ``deploy/roles/asa_common/defaults/main.yml`` (the drain side) and
#: the monitoring role's provisioning task.
_OPS_SPOOL_DIRNAME = "ops-alert-spool"


def ops_spool_dir() -> Path | None:
    """The ops-alert spool dir, or ``None`` when nothing names one.

    ``PRECIS_OPS_SPOOL_DIR`` wins; else the dir derives from
    ``PRECIS_UPLOAD_STAGING`` so the lane works wherever the identity env
    already lands, with no extra wiring.
    """
    explicit = os.environ.get(OPS_SPOOL_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit)
    staging = os.environ.get("PRECIS_UPLOAD_STAGING", "").strip()
    if staging:
        return Path(staging.rstrip("/")).parent / _OPS_SPOOL_DIRNAME
    return None


def _ops_spool_file(spool: Path, key: str) -> Path:
    """One file per alert-group dedupe key: an Alertmanager retry rewrites
    in place instead of doubling the drop."""
    safe = "".join(c for c in key if c.isalnum() or c in "-_")[:64] or "group"
    return spool / f"{safe}.json"


def spool_ops_message(title: str, body: str, *, target: str, key: str) -> Path:
    """Drop one alert group on the shared spool for asa_bot's drain.

    ``body`` is posted verbatim — callers wrap it with
    :func:`_ops_post_body` first so the spooled message reads exactly like a
    queued one. Atomic tmp+rename: the drain only ever sees complete files.
    The monitoring role provisions a setgid directory so drops inherit the
    bridge's group. Raises on failure so Alertmanager retries.
    """
    spool = ops_spool_dir()
    if spool is None:
        raise RuntimeError(f"{OPS_SPOOL_DIR_ENV} unset and not derivable")
    payload = {
        "v": 1,
        "key": key,
        "title": title,
        "body": body,
        "target": target,
        "queued_at": time.time(),
    }
    final = _ops_spool_file(spool, key)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=spool, prefix=".", delete=False
    ) as drop:
        tmp = Path(drop.name)
        try:
            json.dump(payload, drop, ensure_ascii=False)
            drop.close()
            tmp.chmod(0o640)
            tmp.replace(final)
        finally:
            tmp.unlink(missing_ok=True)
    return final


def _spool_page(
    title: str, body: str, target: str, key: str, why: str, raise_on_error: bool
) -> OpsPush:
    """:func:`queue_ops_message` when the queue cannot take the page."""
    if ops_spool_dir() is None:
        log.warning("ops push dropped (no ops spool; %s): %s", why, title[:200])
        if raise_on_error:
            raise RuntimeError(f"{OPS_SPOOL_DIR_ENV} unset and not derivable")
        return OpsPush("dropped", f"{why}; no ops spool")
    try:
        spool_ops_message(title[:200], _ops_post_body(body), target=target, key=key)
    except Exception as error:
        if raise_on_error:
            raise
        log.warning("queue_ops_message: spool push failed", exc_info=True)
        return OpsPush("failed", f"{why}; spool write failed: {error}")
    return OpsPush("spooled", why)


def remove_spooled_ops_message(key: str) -> None:
    """Drop ``key``'s spool file when the DB queue accepted the group —
    else the drain would post it a second time. Best-effort and silent on
    a missing dir/file."""
    spool = ops_spool_dir()
    if spool is None:
        return
    try:
        _ops_spool_file(spool, key).unlink(missing_ok=True)
    except OSError:
        pass


def notify_critical_alert(
    store: Store, title: str, detail: str = "", *, fingerprint: str = ""
) -> bool:
    """Best-effort proactive push for a newly-raised critical alert.

    Thin wrapper over :func:`push_ops_message` — see that function for the
    delivery mechanics. True when the page was queued or spooled (False
    while dark until an operator wires the channel). Call only on
    the *first* sighting of a ``critical`` alert (``raise_alert`` →
    ``is_new``), so a standing condition pages once, not every minute.

    Title and detail are masked like the alert itself before the page is
    kept or sent. Delivery is acknowledged apart from the sighting: when
    this page follows the :func:`raise_alert` of the same ``fingerprint``
    in this context, the page is kept pending on that incident and cleared
    only once it was queued or spooled. :func:`deliver_pending_pages`
    (run after every raise of any condition on the store) sends a pending
    page again; ``is_new`` keeps meaning first sighting.
    """
    title = mask_secrets(title)
    detail = mask_secrets(detail)
    title_with_siren = f"🚨 {title}"
    body = title_with_siren
    if detail:
        body += f"\n{detail}"
    reason = f"ops-alert {fingerprint or title}"
    incident = _INCIDENT.get()
    if incident is not None and (
        incident.store is not store or incident.fingerprint != fingerprint
    ):
        incident = None
    if incident is None or not _ops_alert_target().strip():
        return bool(push_ops_message(store, title_with_siren, body, reason=reason))
    page = {
        "title": title_with_siren,
        "body": body,
        "reason": reason,
        # The incident's delivery key: a retry, by any worker, of this page
        # names the same spool file and the same queued message.
        "key": _page_key(
            f"{incident.source}/{incident.fingerprint}#{incident.alert_id}",
            title_with_siren,
            body,
        ),
    }
    if not _keep_page(incident, page):
        return bool(push_ops_message(store, title_with_siren, body, reason=reason))
    return _deliver(incident)


# ── pending pages: delivery acknowledged apart from the sighting ────
#
# A page is kept on its incident before it is sent and dropped only once it
# was queued or spooled. Sending takes a claim first, so two workers never
# send one page at the same time: on core the alert record's lock (taken
# without waiting; a busy record is someone else's delivery), elsewhere
# the page is taken out of this process's ledger under its lock. Each page
# carries a delivery key: the spool file is named by it and a queued
# message row is written once per key, so a retry after a lost
# acknowledgement cannot post twice either. Core also lists the pending
# alerts in installation state (:data:`_PENDING`), so any raise on the
# store can retry them, not only the next sighting of the same condition.


@dataclass(frozen=True)
class _Incident:
    """The condition the last :func:`raise_alert` in this context sighted."""

    store: Any
    layout: str  # "core", "ledger" or "legacy"
    source: str
    fingerprint: str
    alert_id: int | None


_INCIDENT: ContextVar[_Incident | None] = ContextVar("alert_incident", default=None)

#: Installation state key prefix listing the core alerts with a pending page.
_PENDING = "alert.pending"

#: Pending pages of an uncopied database with alert off core, per store and
#: process (the old rows are not changed for them): a restart forgets them.
_PAGES: weakref.WeakKeyDictionary[Any, dict[tuple[str, str], dict[str, str]]] = (
    weakref.WeakKeyDictionary()
)
_PAGES_BY_ID: dict[int, dict[tuple[str, str], dict[str, str]]] = {}


def _pages(store: Any) -> dict[tuple[str, str], dict[str, str]]:
    """The store's pending pages; call with :data:`_LEDGER_LOCK` held."""
    try:
        return _PAGES.setdefault(store, {})
    except TypeError:
        return _PAGES_BY_ID.setdefault(id(store), {})


def _local_get(incident: _Incident) -> dict[str, str] | None:
    """A non-core incident's pending page; call with ``_LEDGER_LOCK`` held.

    Stood down, the page rides on the ledger entry (gone with a resolve).
    """
    key = (incident.source, incident.fingerprint)
    if incident.layout == "ledger":
        seen = _ledger(incident.store).get(key)
        return None if seen is None else seen.page
    return _pages(incident.store).get(key)


def _local_set(incident: _Incident, page: dict[str, str] | None) -> bool:
    """Set or clear a non-core pending page; ``_LEDGER_LOCK`` held.

    False when a stood-down incident has no ledger entry (it was resolved).
    """
    key = (incident.source, incident.fingerprint)
    if incident.layout == "ledger":
        seen = _ledger(incident.store).get(key)
        if seen is None:
            return False
        seen.page = page
    elif page is None:
        _pages(incident.store).pop(key, None)
    else:
        _pages(incident.store)[key] = page
    return True


def _keep_page(incident: _Incident, page: dict[str, str]) -> bool:
    """Keep ``page`` pending on the incident. False when it cannot be kept."""
    try:
        if incident.layout == "core":
            from precis.content.kinds.alert import PAGE

            if incident.alert_id is None:
                return False
            with _core(incident.store) as content:
                content.state(incident.alert_id, PAGE, cast(Any, page))
                content.state(None, f"{_PENDING}.{incident.alert_id}", True)
            return True
        with _LEDGER_LOCK:
            return _local_set(incident, page)
    except Exception:
        log.warning(
            "alerts: pending page of %s/%s not kept",
            incident.source,
            incident.fingerprint,
            exc_info=True,
        )
        return False


def _push_page(store: Any, page: dict[str, Any]) -> OpsPush:
    """Send one kept page under its delivery key. Never raises."""
    key = str(page.get("key") or "") or None
    try:
        return push_ops_message(
            store,
            str(page.get("title", "")),
            str(page.get("body", "")),
            reason=str(page.get("reason", "")),
            key=key,
            once=key,
        )
    except Exception as error:
        log.warning("alerts: page delivery failed", exc_info=True)
        return OpsPush("failed", str(error))


def _deliver_core(store: Any, alert_id: int) -> bool:
    """Claim a core alert's pending page, send it, drop it when delivered.

    Returns whether the page was delivered by this call. A record another
    transaction holds is skipped: its holder is delivering or refreshing.
    """
    from precis.content.kinds.alert import PAGE

    with _core(store) as content:
        if not content.lock([alert_id]):
            return False
        rows = content.get(alert_id, follow=False)
        page = rows[0].state.get(PAGE) if rows else None
        if not isinstance(page, dict):
            content.state(None, f"{_PENDING}.{alert_id}", None)
            return False
        if not _push_page(store, page):
            return False
        content.state(alert_id, PAGE, None)
        content.state(None, f"{_PENDING}.{alert_id}", None)
        return True


def _deliver_local(store: Any, layout: str, key: tuple[str, str]) -> bool:
    """Take a non-core page out of the ledger, send it, put it back on failure."""
    incident = _Incident(store, layout, key[0], key[1], None)
    with _LEDGER_LOCK:
        page = _local_get(incident)
        if page is not None:
            _local_set(incident, None)
    if page is None:
        return False
    if _push_page(store, page):
        return True
    with _LEDGER_LOCK:
        if _local_get(incident) is None:
            _local_set(incident, page)
    return False


def _deliver(incident: _Incident) -> bool:
    if incident.layout == "core":
        if incident.alert_id is None:
            return False
        return _deliver_core(incident.store, incident.alert_id)
    return _deliver_local(
        incident.store, incident.layout, (incident.source, incident.fingerprint)
    )


def deliver_pending_pages(store: Any) -> int:
    """Send every page still pending on ``store``; returns how many went.

    Run after each :func:`raise_alert`, so a page whose first push failed
    goes out on the next detector pass of any condition, even when its own
    detector never raises it again. Never raises.
    """
    sent = 0
    try:
        if on_core():
            with _core(store) as content:
                pending = content.states(_PENDING, prefix=True)
            for name in pending:
                alert_id = name.rsplit(".", 1)[-1]
                if alert_id.isdigit():
                    sent += _deliver_core(store, int(alert_id))
            return sent
        layout = "ledger" if stood_down(store) else "legacy"
        with _LEDGER_LOCK:
            if layout == "ledger":
                keys = [k for k, seen in _ledger(store).items() if seen.page]
            else:
                keys = list(_pages(store))
        for key in keys:
            sent += _deliver_local(store, layout, key)
    except Exception:
        log.warning("alerts: pending page delivery failed", exc_info=True)
    return sent


def _sighted(
    store: Any,
    layout: str,
    source: str,
    fingerprint: str,
    alert_id: int | None,
    is_new: bool,
) -> tuple[int | None, bool]:
    """Remember the incident for a following page; retry pending pages."""
    _INCIDENT.set(_Incident(store, layout, source, fingerprint, alert_id))
    if layout == "legacy" and is_new:
        with _LEDGER_LOCK:
            # A resolved incident's page went with it.
            _pages(store).pop((source, fingerprint), None)
    deliver_pending_pages(store)
    return alert_id, is_new


__all__ = [
    "ACKED_SQL",
    "ALERT_RERAISE_THROTTLE_ENV",
    "OPS_ALERT_TARGET_ENV",
    "OPS_POST_DIVIDER",
    "OPS_SPOOL_DIR_ENV",
    "SEVERITIES",
    "STATE_OPEN",
    "STATE_RESOLVED",
    "OpsPush",
    "ack_alert",
    "alert_history",
    "deliver_pending_pages",
    "list_open_alerts",
    "notify_critical_alert",
    "on_core",
    "open_alert_severity",
    "open_alert_sources",
    "ops_spool_dir",
    "push_ops_message",
    "queue_ops_message",
    "raise_alert",
    "remove_spooled_ops_message",
    "resolve_alert",
    "resolve_stale_alerts",
    "spool_ops_message",
    "stood_down",
    "stood_down_on",
    "sync_resolved_at_with_tags",
    "unack_alert",
]
