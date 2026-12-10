"""``diagnose_scan`` — the minter half of ``diagnose_gripe``; the job
itself lives in :mod:`precis.workers.job_types.diagnose_gripe`.

Per pass: select open gripes with no diagnosis yet, mint up to
:data:`_CAP` ``diagnose_gripe`` jobs, dedup by ``idem_key =
f"diagnose:{gripe_id}"`` so a gripe is diagnosed at most once in v1 (no
staleness window / re-diagnosis — see the backlog's open-questions log).

Minting reuses the direct-``insert_ref`` pattern
:func:`precis.workers.materialize._mint_jobs` established (parentless —
no owning todo/build-subject exists for a scanner-minted diagnosis) and
:func:`precis.workers.draft_refresh_scan._mint`'s idem-key-guarded
existence check under the same connection as the insert (dedup on
existence, "any status" blocks a re-mint).

A gripe is skipped when its ``idem_key`` is already held (see below), when
it already carries a ``DIAGNOSIS (auto`` comment (the write-back
diagnose_gripe leaves — see
:data:`precis.workers.job_types.diagnose_gripe._DIAGNOSIS_PREFIX`), or when
it has the ``backlog_groom`` opt-out tag (``no-groom`` — a human who doesn't
want the autonomous-fixer substrate touching a gripe presumably doesn't want
it auto-diagnosed either; reused rather than inventing a second opt-out tag).

**The idem-key skip is load-bearing, not an optimization.** Selection and
dedup ask different questions: :func:`_already_diagnosed` looks for a
*comment*, :func:`_mint` keys on the *idem_key*. A gripe whose diagnose job
**failed** has neither — no comment, but a burned key — so it reads as
"undiagnosed" to selection and "already handled" to minting, forever. Since
:data:`_CAP` bounds *candidates selected* rather than jobs minted, three such
gripes at the head of the ``updated_desc`` window wedge the scanner
permanently: every pass re-selects the same three, mints nothing, and never
looks further down the list. That is exactly what happened 2026-08-16→21 —
17 failed jobs, and gripe 209915 (≈16th) was unreachable until hand-minted.
Filtering held keys out of *selection* means one failed job costs its own
gripe a re-diagnosis, not the whole queue behind it.

**On core** (``gripe`` in ``PRECIS_CORE_KINDS`` and ``PRECIS_JOB_RUN=1``, one
check shared with the job: :func:`~precis.workers.job_types.diagnose_gripe.layout`)
:func:`_core_select` reads open gripes and their comments from core content and
:func:`_core_mint` mints on ``job.run`` through ``mint_job_once``. The idem key
is unique only among *live* runs there, so selection also skips any gripe that
has a run of any state under its key (the status-blind rule above), and
"diagnosed" stays the one comment marker. A half switch raises
:class:`~precis.workers.job_types.diagnose_gripe.LayoutRefused`.

**One switch**: the ``diagnose_scan`` ``service_config`` priority lights this
pass (``precis service prio <host> diagnose_scan 5``; 0 or no row = off). The
pass registers on every worker (``registers_dark`` in ``workers/registry.py``)
and no env var gates it. Once armed, every fire spends up to :data:`_CAP`
BIG-tier ``claude -p`` calls, so it is enabled deliberately, like the
classifier and the groomer.

**No core writer, no mint.** On core the job writes its diagnosis through
``gripe_ops.comment_open_gripe`` (gr8887901). Until that exists every run
would be refused before spend yet keep its gripe's idem key forever, so the
pass mints nothing, lit or not: ``extra["blocked"] = "no core writer"``,
``extra["would_mint"] = []``, and ``extra["eligible"]`` names what a pass with
the writer would take.

**Dry run** (``PRECIS_DIAGNOSE_SCAN_DRY_RUN=1`` or ``dry_run=True``): the pass
selects exactly as it would and mints nothing. The ``BatchResult`` reports the
gripes it would mint for (``extra["would_mint"]``; empty without the core
writer, as above), whether ``gripe_ops`` has that writer (``extra["writer"]``)
and how many model calls those runs would make (``extra["would_call"]``).
Selection only reads, so a dry run is safe on a read-only connection.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from precis.jobrows.history import factory as jobrow_history
from precis.utils.env import env_flag
from precis.workers._mint import mint_background_job
from precis.workers.backlog_groom import _OPT_OUT_TAG
from precis.workers.job_types.diagnose_gripe import (
    DIAGNOSIS_MARKER,
    has_core_writer,
    layout,
)
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

_HANDLER_NAME = "diagnose_scan"

#: Hard cap on mints per pass — bounds the BIG-tier spend per fire (each
#: mint becomes one clone + claude -p call once dispatched).
_CAP = 3

#: Background priority — unattended maintenance, never ahead of
#: operator-facing work (mirrors materialize.py / draft_refresh_scan.py's
#: shared background prio).
_MINT_PRIO = 8

#: Selects and reports without minting (see the module docstring).
_DRY_RUN_ENV = "PRECIS_DIAGNOSE_SCAN_DRY_RUN"

#: The core writer the guard waits for (``diagnose_gripe._WRITER``).
_NO_WRITER_REF = "gripe_ops.comment_open_gripe, gr8887901"

#: Open gripes the core scan reads per page.
_PAGE = 200

#: The comment-text marker a live diagnosis leaves: one definition, owned by
#: the job that writes it (``diagnose_gripe.DIAGNOSIS_MARKER``).
_DIAGNOSIS_MARKER = DIAGNOSIS_MARKER


def _already_diagnosed(store: Store, gripe_id: int) -> bool:
    """True when ``gripe_id`` already carries a ``DIAGNOSIS (auto`` comment."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM chunks "
            "WHERE ref_id = %s AND chunk_kind = 'gripe_comment' "
            "AND retired_at IS NULL AND text LIKE %s LIMIT 1",
            (gripe_id, f"{_DIAGNOSIS_MARKER}%"),
        ).fetchone()
    return row is not None


def _keys_held(store: Store, gripe_ids: list[int]) -> set[int]:
    """The subset of ``gripe_ids`` whose ``diagnose:<id>`` idem-key is already
    held by a live job, in ONE round-trip.

    "Held" is status-blind, matching :func:`_mint`'s dedup: queued, running,
    succeeded and failed all count. Callers use this to keep a held gripe out
    of the candidate set entirely — see the module docstring on why spending a
    cap slot on one starves the rest of the queue.
    """
    if not gripe_ids:
        return set()
    keys = [f"diagnose:{gid}" for gid in gripe_ids]
    with store.pool.connection() as conn:
        rows = jobrow_history.diagnosis_keys(conn, idem_keys=keys)
    held: set[int] = set()
    for row in rows:
        raw = str(row[0] or "").split(":", 1)
        if len(raw) == 2 and raw[1].isdigit():
            held.add(int(raw[1]))
    return held


def _mint(store: Store, *, gripe_id: int, prio: int | None) -> bool:
    """Mint ONE ``diagnose_gripe`` job for ``gripe_id``. Returns ``True``
    iff a new job was inserted, ``False`` when its ``idem_key`` already
    exists (any status — the dedup working as intended, not an error)."""
    idem_key = f"diagnose:{gripe_id}"
    with store.pool.connection() as conn:
        existing = jobrow_history.diagnosis_key_exists(conn, idem_key=idem_key)
        if existing is not None:
            conn.commit()
            return False
        ref = mint_background_job(
            store,
            conn=conn,
            job_type="diagnose_gripe",
            executor="claude_inproc",
            title=f"diagnose_gripe (gripe:{gripe_id})",
            params={"gripe_id": gripe_id},
            idem_key=idem_key,
            prio=prio if prio is not None else _MINT_PRIO,
        )
        conn.commit()
    log.info(
        "diagnose_scan: minted diagnose_gripe job id=%d for gripe:%d",
        ref.id,
        gripe_id,
    )
    return True


def _core_select(store: Store, cap: int) -> list[tuple[int, int | None]]:
    """Open, undiagnosed, non-opted-out core gripes, newest first, up to ``cap``.

    The key check is status-blind on ``job.run`` like :func:`_keys_held` (a
    gripe whose run ended is not re-minted); "diagnosed" is the comment
    marker, the one thing a diagnosis leaves on either layout.
    """
    from precis.todocore import comments, read

    selected: list[tuple[int, int | None]] = []
    with store.pool.connection() as conn:
        content = read.reader(conn)
        offset = 0
        while len(selected) < cap:
            # Page on until the cap is full or the open gripes run out: a
            # first page of handled gripes must not hide an eligible later one.
            rows = content.find(
                types="gripe",
                tags=["STATUS:open"],
                order="-created",
                limit=_PAGE,
                offset=offset,
                mark=None,
            )
            assert isinstance(rows, list)
            for row in rows:
                if len(selected) >= cap:
                    break
                if _OPT_OUT_TAG in row.tags:
                    continue
                if _core_held(conn, row.id):
                    continue
                pieces = comments.pieces(content, row.id, "gripe_comment")
                if any(str(p.text or "").startswith(_DIAGNOSIS_MARKER) for p in pieces):
                    continue
                selected.append((row.id, read.priority(row)))
            if len(rows) < _PAGE:
                break
            offset += len(rows)
    return selected


def _core_held(conn: Any, gripe_id: int) -> bool:
    """Whether a run of any state holds the gripe's idem key on ``job.run``."""
    from precis import jobapi

    where = jobapi.Where(idem_key=f"diagnose:{gripe_id}")
    return any(group.n for group in jobapi.count(conn, where))


def _core_mint(store: Store, *, gripe_id: int, prio: int | None) -> bool:
    """Mint ONE ``diagnose_gripe`` run for ``gripe_id`` on ``job.run``;
    ``False`` when a run of any state already holds its idem key.

    The any-state check and the mint run under the key's advisory lock: the
    live-key constraint alone would let a second scan, which selected the
    gripe before the first run ended, mint again after it."""
    from precis.utils.idem import idem_lock_key
    from precis.workers._mint import mint_job_once

    idem_key = f"diagnose:{gripe_id}"
    with store.pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (idem_lock_key(idem_key),))
        if _core_held(conn, gripe_id):
            return False
        number, reused = mint_job_once(
            store,
            conn=conn,
            job_type="diagnose_gripe",
            executor="claude_inproc",
            title=f"diagnose_gripe (gripe:{gripe_id})",
            params={"gripe_id": gripe_id},
            idem_key=idem_key,
            prio=prio if prio is not None else _MINT_PRIO,
        )
    if reused:
        return False
    log.info(
        "diagnose_scan: minted diagnose_gripe run %d for gripe:%d", number, gripe_id
    )
    return True


def run_diagnose_scan_pass(
    store: Store, batch_size: int = _CAP, *, dry_run: bool | None = None
) -> BatchResult:
    """One scan tick: mint at most ``min(batch_size, _CAP)`` ``diagnose_gripe``
    jobs for open, undiagnosed, non-opted-out gripes.

    Counters mirror the other folded cadences (``backlog_groom`` /
    ``draft_refresh_scan``): ``claimed`` = candidates selected this pass,
    ``ok`` = jobs actually minted, ``failed`` = mints that raised (logged,
    skipped). Gripes whose idem_key is already held are filtered out before
    selection, so ``claimed`` no longer counts them and ``claimed > ok`` now
    means a genuine race (a concurrent pass minted between our key sweep and
    our insert), not the routine dedup it used to mean.

    ``dry_run`` (default: ``PRECIS_DIAGNOSE_SCAN_DRY_RUN``) selects the same
    gripes and mints none; see the module docstring for what it reports.
    """
    if dry_run is None:
        dry_run = env_flag(_DRY_RUN_ENV)
    cap = min(batch_size, _CAP) if batch_size and batch_size > 0 else _CAP
    # The one check, shared with the job: core needs gripe on core and
    # PRECIS_JOB_RUN=1 together; a half switch or a copied database on the old
    # layout raises LayoutRefused before anything is read or minted.
    on_core = layout(store) == "core"
    selected: list[tuple[int, int | None]] = []
    if on_core:
        selected = _core_select(store, cap)
    else:
        open_gripes = store.list_refs(
            kind="gripe",
            tags=["STATUS:open"],
            order_by="updated_desc",
            limit=200,
        )

        # Held keys first: it is an in-memory set lookup, so it also spares the
        # two per-gripe round-trips below for every already-handled candidate.
        held = _keys_held(store, [int(g.id) for g in open_gripes])

        for g in open_gripes:
            if len(selected) >= cap:
                break
            gid = int(g.id)
            if gid in held:
                continue
            if store.has_tag(gid, "OPEN", _OPT_OUT_TAG):
                continue
            if _already_diagnosed(store, gid):
                continue
            selected.append((gid, g.prio))

    # The guard: on core a run without gripe_ops' writer is refused before it
    # spends, yet its mint still holds the gripe's idem key forever (the
    # status-blind rule). So no writer, no mint, dry run or not.
    if on_core and not has_core_writer():
        return _no_writer_report(selected, dry_run=dry_run)

    if dry_run:
        return _dry_run_report(selected, on_core=on_core)

    if not selected:
        return BatchResult(handler=_HANDLER_NAME, claimed=0, ok=0, failed=0)

    minted = 0
    failed = 0
    mint = _core_mint if on_core else _mint
    for gripe_id, prio in selected:
        try:
            if mint(store, gripe_id=gripe_id, prio=prio):
                minted += 1
        except Exception:  # pragma: no cover - defensive
            log.exception("diagnose_scan: failed to mint job for gripe id=%d", gripe_id)
            failed += 1

    return BatchResult(
        handler=_HANDLER_NAME,
        claimed=len(selected),
        ok=minted,
        failed=failed,
    )


def _no_writer_report(
    selected: list[tuple[int, int | None]], *, dry_run: bool
) -> BatchResult:
    """The guard's pass on core without ``gripe_ops``' writer: no mint, no key.

    ``eligible`` names the gripes a pass with the writer would mint for."""
    eligible = [gid for gid, _ in selected]
    log.info(
        "diagnose_scan: %swould mint 0: no core writer (%s); %d eligible %s",
        "dry run, " if dry_run else "",
        _NO_WRITER_REF,
        len(eligible),
        eligible,
    )
    return BatchResult(
        handler=_HANDLER_NAME,
        claimed=0,
        ok=0,
        failed=0,
        extra={
            "dry_run": dry_run,
            "layout": "core",
            "would_mint": [],
            "writer": False,
            "would_call": 0,
            "blocked": "no core writer",
            "eligible": eligible,
        },
        # Nothing minted, the same gripes come back next cycle: idle sleep.
        report_only=True,
    )


def _dry_run_report(
    selected: list[tuple[int, int | None]], *, on_core: bool
) -> BatchResult:
    """The writes a real pass would make for ``selected``, made by none.

    Reached only with a writer (or off core): without one the guard in
    :func:`run_diagnose_scan_pass` reports "would mint 0" first."""
    would_mint = [gid for gid, _ in selected]
    extra: dict[str, Any] = {
        "dry_run": True,
        "layout": "core" if on_core else "old",
        "would_mint": would_mint,
        "writer": True,
        "would_call": len(would_mint),
    }
    log.info(
        "diagnose_scan: dry run, would mint %d diagnose_gripe run(s) %s; "
        "model calls=%d",
        len(would_mint),
        would_mint,
        extra["would_call"],
    )
    return BatchResult(
        handler=_HANDLER_NAME,
        claimed=len(would_mint),
        ok=0,
        failed=0,
        extra=extra,
        # Nothing is minted, so the same gripes come back next cycle: keep the
        # loop's idle sleep instead of spinning on them.
        report_only=True,
    )


__all__ = ["run_diagnose_scan_pass"]
