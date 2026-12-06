"""``mint_background_job`` — the one insert door for system-minted jobs.

Every ``kind='job'`` row carries ``meta.origin``, the scheduling class
job-scheduling-fairness slice 1 stamps (``me691338`` D1): ``human`` for a logged-in web write,
``agent`` for an MCP put — a chat agent's put is agent, not human
(ruled 2026-10-23) — ``recurring`` for a job the dispatch worker mints
under a todo (``meta.dispatched_from_todo``) and ``background`` for a
system minter's standing, idem-keyed work. ``JobHandler.put`` stamps
the first two from the write's producer; this module is the door for
the other two so a new minter can't forget the stamp —
``tests/test_job_origin_contract.py`` refuses a direct
``insert_ref(kind='job')`` anywhere else in ``src/``.

The class is *derived*, never caller-supplied: ``dispatched_from_todo``
in the meta marks a recurring row, everything else through this door is
background. ``origin=`` exists for exactly one caller — a bounded retry
re-minting under its failed parent's class
(``job_types/graph_garden._on_failed``) — not for picking a lane.

gr595539 adds the rest of the mint-time stamps — ``meta.share_key``
(the fair-share axis: a ``run_slice`` chain job's ``task_recipes``
``lane_class`` for the todo ``params.todo_id`` executes, else
``<job_type>[:<params.pass>]``), ``meta.task_kind``/``meta.consequence``
(run_slice's recipe row), ``meta.size`` (the type's named size
parameter, the ``(job_type, meta.size)`` footprint-table key of
`me695459` Pillar 3b) and
``meta.submitter`` (the bound MCP session + client). Both doors call
:func:`job_mint_marks` so the row carries the same matrix whichever way
it was minted.

``meta.lane`` is deliberately absent from the mint stamps: on a
``run_slice`` row it is the *execution* lane ``submit`` records after
its pick — read as a lane name by ``plans.lanes``' live counts,
backoffs and ``freed_lane``, the ``plan_dispatch`` ladder and the work
boards. Minting the lane class under that key had a queued slice pose
as a slot-holder on a lane named after its class, and submit's own
stamp destroyed the fairness mark (td652988 review, td653075).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from precis import jobapi, jobrun
from precis.jobapi import WORKER_ACTOR
from precis.store.types import Tag
from precis.utils.idem import idem_lock_key

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.store.types import Ref

#: The scheduling classes a job row's ``meta.origin`` may carry, in
#: claim-rank order (D2: human first, background last). The put handler
#: stamps the first two; this module derives the last two.
JOB_ORIGINS: tuple[str, ...] = ("human", "agent", "recurring", "background")

#: Terminal job statuses for the idem-key reuse check — a queued /
#: running / parked job with the key blocks a re-mint; a terminal one
#: doesn't. Same tuple ``handlers.job`` keeps for ``_lookup_idem``.
JOB_TERMINAL_STATUSES: tuple[str, ...] = (
    "succeeded",
    "failed",
    "cancelled",
    "timed-out",
)

#: ``job_type`` → the ``params`` key carrying its work-size driver —
#: stamped as ``meta.size = {name, value}`` at mint (gr595539) so the
#: ``(job_type, meta.size)`` footprint rollup buckets like work together
#: (``me695459`` Pillar 3b). A list-valued parameter folds
#: to its length — ``cite_resolve``'s ``ref_ids`` size is how many refs,
#: not which ones. A type with no single driver stamps nothing and the
#: rollup groups it under ``(none)``.
_SIZE_PARAMS: dict[str, str] = {
    "embed_batch": "limit",
    "derived_drain": "limit",
    "graph_garden": "limit",
    "pcb_argue": "limit",
    "pcb_place": "iters",
    "cite_resolve": "ref_ids",
    "youtube_bulk": "ids",
    "elsevier_abstract_backfill": "ref_ids",
    "ci_watch": "lookback_runs",
    "good_search": "max_children",
    "run_slice": "effort",
}

#: ``run_slice``'s task_class fallback when the parent todo carries none —
#: mirrors ``job_types/run_slice._DEFAULT_TASK_CLASS`` (kept as a literal
#: here so this door never imports the job-type registry).
_DEFAULT_TASK_CLASS = "code"


def active_job_id(conn: Any, idem_key: str) -> int | None:
    """The newest live job carrying ``meta.idem_key`` in a non-terminal
    STATUS, else ``None``. Runs on the caller's ``conn`` — inside the
    ``pg_advisory_xact_lock`` window when serialized minting matters.

    A missing STATUS blocks a mint, as does any status outside the
    terminal vocabulary. A key can carry thousands of finished attempts,
    so the states are counted first and only the unfinished rows are read.
    """
    where = jobapi.Where(idem_key=idem_key)
    states = [
        group.key[0]
        for group in jobapi.count(conn, where, by=("state",))
        if group.n and group.key and group.key[0] not in JOB_TERMINAL_STATUSES
    ]
    if not states:
        return None
    if None in states:
        # No state to select on: read the key's attempts and filter here.
        rows = jobapi.runs(conn, where, order="newest")
        rows = [row for row in rows if row.state not in JOB_TERMINAL_STATUSES]
    else:
        rows = jobapi.runs(
            conn,
            jobapi.Where(idem_key=idem_key, states=states),
            order="newest",
            limit=1,
        )
    return rows[0].id if rows else None


def latest_job_for_idem(
    conn: Any, idem_key: str
) -> tuple[int, str | None, str | None, str | None] | None:
    """The newest job carrying ``meta.idem_key`` — any STATUS, terminal or
    live — as ``(ref_id, status, finished_at, error)``, else ``None``.

    Complements :func:`active_job_id` for a caller that also needs the
    terminal record: the retry gate that refuses a re-mint while the last
    attempt's failure is still fresh (``paper_ingest``'s DOI window,
    gr551840). ``status``/``finished_at``/``error`` are ``None``-safe
    mirrors of the row's tags and meta. ``finished_at`` falls back to the
    terminal row's ``updated_at``/``created_at`` stamp: every terminal write
    through ``add_tag`` stamps ``meta.finished_at``, but a STATUS written by
    another path or a hand-edit can leave it absent, and a terminal job
    with no readable stamp still ends the window on its row timestamp."""
    rows = jobapi.runs(conn, jobapi.Where(idem_key=idem_key), order="newest", limit=1)
    if not rows:
        return None
    row = rows[0]
    return (
        row.id,
        row.state,
        row.finished_at.isoformat() if row.finished_at is not None else None,
        row.error,
    )


def meta_marked_mints_24h(
    conn: Any, *, job_type: str, meta_key: str, meta_value: str
) -> int:
    """``kind='job'`` rows minted in the rolling 24 h carrying
    ``meta.<meta_key> = <meta_value>`` — the count a mint-side daily cap
    checks (``paper_ingest``'s get-origin cap on ``discovered_via='get'``,
    gr551840 review; the ``struct_neb_quest_mints_24h`` shape). ``conn``
    runs the count inside the caller's mint-lock transaction so the check
    and the insert serialize."""
    rows = jobapi.count(
        conn,
        jobapi.Where(
            job_type=job_type,
            data={meta_key: meta_value},
            time="created_at",
            since=datetime.now(UTC) - timedelta(hours=24),
        ),
    )
    return rows[0].n


def _submitter_mark() -> dict[str, Any] | None:
    """``{session_id, client}`` for a mint running inside a bound MCP
    session — ``None`` outside one (worker ticks, CLI, tests), in which
    case ``meta.submitter`` stays off the row entirely."""
    from precis.tool_ledger import _session_id, current_client

    sid = _session_id()
    client = current_client()
    if sid is None and client is None:
        return None
    return {"session_id": sid, "client": client}


def _task_class_of(conn: Any, ref_id: int | None) -> str:
    """The ``meta.task_class`` of the todo a chain job executes (``code``
    default) — its lane-class selector. ``ref_id`` is the executed
    todo: a ``run_slice`` runs ``params.todo_id``, so that id wins over
    ``parent_id`` — a coordinator-parented or differently parented
    slice still stamps the class of its real target (td652988 review).
    A non-todo ref (coordinator job, build artifact) or a missing one
    carries no task_class and reads as the default, same as
    ``run_slice``'s own submit path."""
    if jobapi.on_run():
        from precis.content import bind

        records = [] if ref_id is None else bind(conn, actor=WORKER_ACTOR).get(ref_id)
        if records and isinstance(records[0].data, dict):
            return str(records[0].data.get("task_class") or _DEFAULT_TASK_CLASS)
        return _DEFAULT_TASK_CLASS
    if ref_id is None:
        return _DEFAULT_TASK_CLASS
    row = conn.execute(
        "SELECT meta->>'task_class' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    return _DEFAULT_TASK_CLASS


def job_mint_marks(
    conn: Any,
    *,
    job_type: str,
    params: dict[str, Any] | None,
    parent_id: int | None = None,
) -> dict[str, Any]:
    """The derived mint stamps every job row carries (gr595539) — merge
    the result into the job's ``meta`` before insert.

    * ``share_key`` — the fair-share axis the claim order keys on next
      (``me691338``): a ``run_slice`` chain job's
      ``task_recipes`` ``lane_class`` for the ``task_class`` of the
      todo it executes — ``params.todo_id``, not ``parent_id`` — (the
      class itself when the recipe has none or reads ``'none'``), else
      ``<job_type>[:<params.pass>]`` mirroring
      ``executors._common._share_key_of`` so the stamped key is the one
      the claim already shares capacity on. Named ``share_key``, never
      ``lane``: ``meta.lane`` is the execution lane ``run_slice.submit``
      stamps once it has picked one.
    * ``task_kind`` / ``consequence`` — ``run_slice`` only, off the same
      recipe row; ``unknown.<class>`` / ``medium`` when the class has
      no recipe (the ``route_log`` unknown-source convention).
    * ``size`` — ``{name, value}`` off :data:`_SIZE_PARAMS` when the
      type declares a size parameter and the put supplied it; a
      list-valued parameter stamps its length.
    * ``submitter`` — ``{session_id, client}`` when the mint runs
      inside a bound MCP session; absent otherwise.

    Reads run on the caller's ``conn`` so the stamps join the mint's
    transaction.
    """
    if jobapi.on_run():
        return _run_mint_marks(
            conn, job_type=job_type, params=params, parent_id=parent_id
        )
    marks: dict[str, Any] = {}
    p = params if isinstance(params, dict) else {}
    if job_type == "run_slice":
        # The class lives on the todo the job EXECUTES — params.todo_id,
        # not parent_id: a coordinator-parented or differently parented
        # slice still stamps the recipe row of its real target.
        todo_id = p.get("todo_id")
        ref_id = (
            int(todo_id)
            if isinstance(todo_id, int)
            and not isinstance(todo_id, bool)
            and todo_id > 0
            else parent_id
        )
        task_class = _task_class_of(conn, ref_id)
        share_key = task_class
        recipe = conn.execute(
            "SELECT task_kind, lane_class, consequence FROM task_recipes "
            "WHERE source = %s",
            (task_class,),
        ).fetchone()
        if recipe is not None:
            marks["task_kind"] = str(recipe[0])
            if recipe[1] and str(recipe[1]) != "none":
                share_key = str(recipe[1])
            marks["consequence"] = str(recipe[2])
        else:
            marks["task_kind"] = f"unknown.{task_class}"
            marks["consequence"] = "medium"
        marks["share_key"] = share_key
    else:
        params_pass = p.get("pass")
        marks["share_key"] = (
            f"{job_type}:{params_pass}" if params_pass is not None else job_type
        )
    size_key = _SIZE_PARAMS.get(job_type)
    if size_key is not None and p.get(size_key) is not None:
        raw = p[size_key]
        value: Any = len(raw) if isinstance(raw, (list, tuple, dict)) else raw
        marks["size"] = {"name": size_key, "value": value}
    submitter = _submitter_mark()
    if submitter is not None:
        marks["submitter"] = submitter
    return marks


def _run_mint_marks(
    conn: Any,
    *,
    job_type: str,
    params: dict[str, Any] | None,
    parent_id: int | None,
) -> dict[str, Any]:
    """Derive core-backed marks; task_kind and consequence have no core recipe source."""
    p = params if isinstance(params, dict) else {}
    if job_type == "run_slice":
        todo_id = p.get("todo_id")
        ref_id = (
            todo_id
            if isinstance(todo_id, int)
            and not isinstance(todo_id, bool)
            and todo_id > 0
            else parent_id
        )
        share_key = _task_class_of(conn, ref_id)
    else:
        params_pass = p.get("pass")
        share_key = f"{job_type}:{params_pass}" if params_pass is not None else job_type
    marks: dict[str, Any] = {"share_key": share_key}
    size_key = _SIZE_PARAMS.get(job_type)
    if size_key is not None and p.get(size_key) is not None:
        raw = p[size_key]
        marks["size"] = {
            "name": size_key,
            "value": len(raw) if isinstance(raw, (list, tuple, dict)) else raw,
        }
    submitter = _submitter_mark()
    if submitter is not None:
        marks["submitter"] = submitter
    return marks


def _put_run(
    *,
    conn: Any,
    job_type: str,
    executor: str,
    title: str,
    params: dict[str, Any] | None,
    idem_key: str | None,
    prio: int | None,
    parent_id: int | None,
    status: str,
    origin: str | None,
    meta_extra: dict[str, Any] | None,
) -> tuple[int, bool]:
    """Mint a queued run with scheduling columns separated from scratch data."""
    if status != "queued":
        raise NotImplementedError("mint in a waiting state")
    meta = dict(meta_extra or {})
    if origin is None:
        origin = (
            "recurring"
            if meta.get("dispatched_from_todo") is not None
            else "background"
        )
    elif origin not in JOB_ORIGINS:
        raise ValueError(f"origin must be one of {JOB_ORIGINS}, got {origin!r}")
    marks = job_mint_marks(conn, job_type=job_type, params=params, parent_id=parent_id)
    meta.update(marks)
    # Keep the put-owned fields out of scratch data.
    data = {
        key: value
        for key, value in meta.items()
        if key
        not in (
            "job_type",
            "executor",
            "params",
            "origin",
            "idem_key",
            "requires",
            "share_key",
            "deadline",
            "score",
        )
    }
    data["title"] = title
    return jobrun.put(
        conn,
        job_type,
        executor,
        WORKER_ACTOR,
        params=params or {},
        origin=origin,
        prio=prio or 5,
        idem_key=idem_key,
        parent=parent_id,
        requires=meta.get("requires"),
        share_key=marks["share_key"],
        target_host=(params or {}).get("target_node"),
        deadline=meta.get("deadline"),
        score=meta.get("score"),
        data=data,
    )


def mint_job_once(
    store: Store,
    *,
    conn: Any,
    job_type: str,
    executor: str,
    title: str,
    params: dict[str, Any] | None = None,
    parent_id: int | None = None,
    idem_key: str,
    prio: int | None = None,
    status: str = "queued",
    origin: str | None = None,
    meta_extra: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Mint one job under ``idem_key``, or reuse the active one —
    ``(job_ref_id, reused)``.

    Serializes on a transaction-scoped advisory lock keyed on the idem
    string, then re-checks for an active job before minting — the same
    race-safe shape ``JobHandler.put`` uses, so two concurrent mints
    with the same key can never both insert. Callers wrap this in
    ``store.tx()``.
    """
    if jobapi.on_run():
        number, created = _put_run(
            conn=conn,
            job_type=job_type,
            executor=executor,
            title=title,
            params=params,
            parent_id=parent_id,
            idem_key=idem_key,
            prio=prio,
            status=status,
            origin=origin,
            meta_extra=meta_extra,
        )
        return number, not created
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (idem_lock_key(idem_key),))
    existing = active_job_id(conn, idem_key)
    if existing is not None:
        return existing, True
    ref = mint_background_job(
        store,
        conn=conn,
        job_type=job_type,
        executor=executor,
        title=title,
        params=params,
        parent_id=parent_id,
        idem_key=idem_key,
        prio=prio,
        status=status,
        origin=origin,
        meta_extra=meta_extra,
    )
    return int(ref.id), False


def mint_background_job(
    store: Store,
    *,
    conn: Any,
    job_type: str,
    executor: str,
    title: str,
    params: dict[str, Any] | None = None,
    idem_key: str | None = None,
    prio: int | None = None,
    parent_id: int | None = None,
    status: str = "queued",
    origin: str | None = None,
    meta_extra: dict[str, Any] | None = None,
) -> Ref | jobrun.Run:
    """Insert one ``kind='job'`` row with ``meta.origin`` and a STATUS tag.

    Wraps ``store.insert_ref`` + ``store.add_tag(STATUS:<status>)`` on
    the caller's ``conn`` so the mint joins the caller's transaction.
    ``origin`` defaults to ``recurring`` when ``meta_extra`` carries
    ``dispatched_from_todo`` (a todo-dispatched row), else
    ``background``; pass it only to carry a parent's class onto a
    retry. ``meta_extra`` merges site-specific keys (``requires``,
    ``wake_when``, ``retry_of``) into ``meta`` — an ``origin`` smuggled
    in there is overwritten by the derived one.
    """
    if jobapi.on_run():
        number, _created = _put_run(
            conn=conn,
            job_type=job_type,
            executor=executor,
            title=title,
            params=params,
            parent_id=parent_id,
            idem_key=idem_key,
            prio=prio,
            status=status,
            origin=origin,
            meta_extra=meta_extra,
        )
        run = jobrun.get(conn, number)
        assert run is not None
        return run
    meta: dict[str, Any] = {
        "job_type": job_type,
        "executor": executor,
        "params": params or {},
        **(meta_extra or {}),
    }
    if idem_key is not None:
        meta["idem_key"] = idem_key
    if origin is None:
        origin = (
            "recurring"
            if meta.get("dispatched_from_todo") is not None
            else "background"
        )
    elif origin not in JOB_ORIGINS:
        raise ValueError(f"origin must be one of {JOB_ORIGINS}, got {origin!r}")
    meta["origin"] = origin
    meta.update(
        job_mint_marks(conn, job_type=job_type, params=params, parent_id=parent_id)
    )
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title=title,
        meta=meta,
        parent_id=parent_id,
        prio=prio,
        conn=conn,
    )
    store.add_tag(
        ref.id,
        Tag.closed("STATUS", status),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    return ref


__all__ = [
    "JOB_ORIGINS",
    "JOB_TERMINAL_STATUSES",
    "active_job_id",
    "idem_lock_key",
    "job_mint_marks",
    "latest_job_for_idem",
    "meta_marked_mints_24h",
    "mint_background_job",
    "mint_job_once",
]
