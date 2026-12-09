"""Model suitability evidence: beta-binomial rollups over logged calls.

Pure math + naming in this slice; the nightly rollup, drift decay and
card writes live in :func:`rollup` (S5 slice 6). Nothing here reads a
store, makes an LLM call, or feeds :func:`router.decide` — suitability
is dark to routing until S6.

Evidence model: per ``(model@adapter, task kind, difficulty band)`` a
Beta posterior starts from a prior set by the *best available*
capability evidence — observed telemetry outranks a measured precis
eval, which outranks published capability claims — and adds one
observation per validated production outcome. The 90% lower bound of
that posterior, plus headroom over the task's requirement, yields the
label a reviewer reads off the model card.

Thresholds are initial values (design D9) — tune them once real rows
have flowed, not before.

Build runs (gr761723): a factory build (``run_slice`` job on a code
todo) never writes ``llm_call_log``, so :func:`rollup` also reads the
run records themselves (:func:`build_runs`) — one validated outcome per
build job, keyed ``meta.model@meta.adapter``, folded by
:func:`precis.plans.outcome.build_signal_outcome` from the review
verdict and the land result stamped on the job (the newest wins; a
mechanical gate failure counts when neither came). A run whose model
was never named (an unpinned codex session whose config names none)
keys as :data:`UNNAMED_MODEL`. The same rows feed the build pick's
exploration input (:func:`build_explore_counts`: outcomes and tries) and the per-lane
model table (:func:`lane_model_outcomes`, printed by ``precis llm
suitability``).

On job.run the build runs come from ``jobapi.runs`` bounded by ``since`` and
the todos' ``task_class`` from core in one batch; the old content-id scan
floor belonged to the shared id space and has no part there.

Three inputs here can sit on the old ``refs``/``chunks`` tables: job rows
(without job.run), todo classes (without the todo core kind) and the ``llm``
model cards the rollup reads and writes (no core home yet). Those tables froze
at the copy, and a frozen read answers stale in a shape that looks valid:
missing jobs read as an empty window, missing todos as code builds. One gate,
:class:`_OldTables`, stands in front of every one of those reads and writes and
is the only reader of the copy ledger here. On a copied database it refuses
the job and todo reads with the switch to turn on, and the rollup takes the
no-card prior and stands a requested card write down. Core todos without
job.run still refuse on an uncopied database.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from precis import jobapi
from precis.jobrows.history import outside as job_history_outside
from precis.todocore import read as todocore_read

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)

__all__ = [
    "L_APPROPRIATE",
    "L_MARGINAL",
    "MIN_OBS",
    "OVERKILL_HEADROOM",
    "PRIOR_N_MEASURED",
    "PRIOR_N_PUBLISHED",
    "UNNAMED_MODEL",
    "BuildRun",
    "LaneModelRow",
    "SuitabilityRow",
    "band_for",
    "build_explore_counts",
    "build_runs",
    "busiest_task_kinds",
    "interval",
    "label",
    "lane_model_outcomes",
    "lower_bound",
    "offering_key",
    "prior",
    "rollup",
]

#: Label thresholds on the posterior's 90% lower bound (design D9,
#: initial values). ``lower < L_MARGINAL`` → not good enough;
#: ``L_MARGINAL <= lower < L_APPROPRIATE`` → marginal; ``>= L_APPROPRIATE``
#: → appropriate (or vast overkill with headroom).
L_MARGINAL = 0.5
L_APPROPRIATE = 0.75

#: Fewer outcomes than this, with no measured eval behind the prior,
#: leaves an offering ``unqualified`` — absence of evidence, not evidence
#: of inadequacy. An *unseen* offering reads the same way.
MIN_OBS = 5

#: Headroom (offering ordinal minus required ordinal) at or above which an
#: ``appropriate`` offering is ``vast overkill`` for the task kind.
OVERKILL_HEADROOM = 2

#: Effective prior sample size: a measured precis LLM eval is stronger
#: evidence than any published capability claim.
PRIOR_N_MEASURED = 6.0
PRIOR_N_PUBLISHED = 2.0


def lower_bound(a: float, b: float, q: float = 0.10) -> float:
    """Posterior ``q``-quantile of ``Beta(a, b)`` — the conservative end.

    scipy is imported inside the function: this module's pure helpers
    (``label``, ``band_for``, ``offering_key``) stay importable without
    the numeric stack.
    """
    from scipy.stats import beta as _beta

    return float(_beta.ppf(q, a, b))


def interval(a: float, b: float) -> tuple[float, float]:
    """The 80% credible interval ``(q10, q90)`` of ``Beta(a, b)``."""
    from scipy.stats import beta as _beta

    return float(_beta.ppf(0.10, a, b)), float(_beta.ppf(0.90, a, b))


def prior(
    ordinal: int | float | None,
    required: int | float | None,
    provenance: str | None,
) -> tuple[float, float, str]:
    """Beta prior ``(a0, b0, source)`` for one offering.

    - provenance ``measured-eval`` → effective n 6 (a precis eval we ran);
    - any other provenance that isn't ``observed-telemetry`` → n 2
      (published capability — vendor's own claim);
    - ``observed-telemetry`` or a missing ordinal → ``Beta(1, 1)`` uniform
      (observed telemetry IS the outcomes, not a prior; no ordinal means
      nothing to lean on).

    The prior mean is ``0.5 + 0.1 * (ordinal - required)`` clamped to
    ``[0.05, 0.95]`` when both ordinals are known — one ordinal step is a
    ten-point nudge, never a certainty — else ``0.5``.
    """
    if provenance == "observed-telemetry" or ordinal is None:
        return 1.0, 1.0, "uniform"
    n_eff = PRIOR_N_MEASURED if provenance == "measured-eval" else PRIOR_N_PUBLISHED
    m = 0.5
    if required is not None:
        m = min(0.95, max(0.05, 0.5 + 0.1 * (ordinal - required)))
    return n_eff * m, n_eff * (1 - m), provenance or "capability"


def label(
    n_obs: int,
    has_measured: bool,
    lower: float,
    headroom: float | None,
) -> str:
    """The reviewer-facing label for one posterior.

    ``unqualified`` for thin evidence (fewer than ``MIN_OBS`` outcomes and
    no measured eval behind the prior) — unseen is unqualified, not
    inadequate. Then the 90% lower bound: below ``L_MARGINAL`` not good
    enough, below ``L_APPROPRIATE`` marginal, at or above it appropriate —
    upgraded to ``vast overkill`` when the offering's headroom over the
    task requirement is ``OVERKILL_HEADROOM`` or more.
    """
    if n_obs < MIN_OBS and not has_measured:
        return "unqualified"
    if lower < L_MARGINAL:
        return "not good enough"
    if lower < L_APPROPRIATE:
        return "marginal"
    if headroom is not None and headroom >= OVERKILL_HEADROOM:
        return "vast overkill"
    return "appropriate"


def band_for(difficulty_prior: int | None) -> str:
    """A recipe's ``difficulty_prior`` (1-5) → its rollup band.

    ``None`` (no recipe, no prior) lands in ``any`` — the bucket for
    sources whose difficulty is unknown, kept apart from a real band so a
    mid-difficulty pass never borrows a hard-task outcome.
    """
    if difficulty_prior is None:
        return "any"
    if difficulty_prior <= 2:
        return "low"
    if difficulty_prior == 3:
        return "mid"
    return "high"


def offering_key(model: str, adapter: str) -> str:
    """``model@adapter`` — the offering the posterior describes.

    S6 joins on ``Offering.model`` + ``Offering.adapter`` (the log row's
    ``transport``); account and variant are not recoverable from a log
    row, so they are not part of the key.
    """
    return f"{model}@{adapter}"


# ── build runs (gr761723) ───────────────────────────────────────────────

#: The model key of a build run that recorded none — an unpinned session
#: on an account whose default this host could not name.
UNNAMED_MODEL = "default"


class BuildRun(NamedTuple):
    """One factory build run (a ``run_slice`` job on a code todo).

    ``source`` is the todo's task class — the recipe source its
    ``task_kind`` was stamped from, so :func:`band_for` of its recipe is
    the run's band. ``outcome`` is the run's one validated outcome
    (``True``/``False``) or ``None`` when no signal has come yet."""

    lane: str
    model: str
    adapter: str
    task_kind: str
    source: str
    day: date
    explored: bool
    outcome: bool | None


#: Build runs in the window: ``j.created_at`` past the cutoff is the
#: window's one exact bound. ``refs`` has no ``created_at`` index, so a
#: ``ref_id`` floor only prunes the scan: the scalar subquery walks a
#: ``ref_id``-leading btree (``refs_pkey`` or ``refs_ref_id_kind_key``)
#: backwards from the newest ref to the first one created a day before
#: the cutoff. ``j.ref_id > floor`` can use the outer index, including
#: the ``run_slice``/``land_slice`` partial index. PostgreSQL may also
#: apply the floor as a filter, depending on table statistics.
#:
#: The day of slack (:data:`_BUILD_RUNS_FLOOR_SLACK`, td763090) is what
#: keeps the floor from dropping an in-window build: ``created_at``
#: defaults to ``now()``, the *transaction's* start, while the id is drawn
#: when the row is inserted, so a transaction open across the cutoff
#: writes a pre-cutoff ``created_at`` on an id above in-window rows. With
#: the floor at the cutoff, that row would become the floor and silently
#: hide them; a day back, only a transaction open for over a day could.
#: The todo join reads the class off ``params.todo_id`` (the todo the job
#: executes, as the mint stamps do), guarded so a malformed id is no cast
#: error.
_BUILD_RUNS_FLOOR_SLACK = "1 day"
_BUILD_RUNS_SQL = job_history_outside.build_runs_sql(
    floor_slack=_BUILD_RUNS_FLOOR_SLACK
)


class _OldTables:
    """The one gate in front of the old ``refs``/``chunks`` tables here.

    After the copy (:func:`precis.content.is_copied`) the old tables are
    frozen: job rows stop at the copy (runs go to job.run), todos stop
    (they live on core) and ``llm`` cards stop (no core home yet). Every
    old-table read and write in this module asks :attr:`frozen` first, so
    the invariant "nothing here touches a frozen table" has one owner. The
    ledger is read at most once per gate and only when an old access is
    about to happen, so a call served wholly by job.run and core reads it
    never.
    """

    def __init__(self, store: Store) -> None:
        self._store = store
        self._copied: bool | None = None

    @property
    def frozen(self) -> bool:
        """Whether the old tables froze at a completed copy."""
        if self._copied is None:
            from precis import content

            self._copied = content.is_copied(self._store)
        return self._copied

    def require(self, what: str, switch: str) -> None:
        """Refuse an old read of ``what`` on a copied database, naming ``switch``."""
        if self.frozen:
            raise RuntimeError(
                "build_runs: this database was copied to the new layout, so the "
                f"old {what} froze at the copy; enable {switch} to read build runs"
            )


def build_runs(
    store: Store,
    *,
    window_days: int = 30,
    model: str | None = None,
    adapter: str | None = None,
    task_kind: str | None = None,
) -> list[BuildRun]:
    """The window's factory build runs, each with its one validated
    outcome (:func:`precis.plans.outcome.build_signal_outcome` over
    ``meta[BUILD_SIGNAL_KEY]``)."""
    return _build_runs(
        store,
        _OldTables(store),
        window_days=window_days,
        model=model,
        adapter=adapter,
        task_kind=task_kind,
    )


def _build_runs(
    store: Store,
    old: _OldTables,
    *,
    window_days: int,
    model: str | None,
    adapter: str | None,
    task_kind: str | None,
) -> list[BuildRun]:
    """:func:`build_runs` behind ``old``, the caller's old-table gate."""
    from precis.plans.outcome import BUILD_SIGNAL_KEY, build_signal_outcome

    native = jobapi.on_run()
    if not native:
        # Without job.run both job readers below (jobapi.runs and the SQL
        # join) read the old job refs, whatever the todo switch says.
        old.require("job rows", "job.run (PRECIS_JOB_RUN=1)")
    if native or todocore_read.on_core("todo"):
        return _native_build_runs(
            store,
            old,
            native=native,
            window_days=window_days,
            model=model,
            adapter=adapter,
            task_kind=task_kind,
        )
    filters = ""
    params: list[Any] = [UNNAMED_MODEL, BUILD_SIGNAL_KEY, window_days, window_days]
    if model is not None:
        filters += " AND COALESCE(NULLIF(j.meta->>'model', ''), %s) = %s"
        params += [UNNAMED_MODEL, model]
    if adapter is not None:
        filters += " AND j.meta->>'adapter' = %s"
        params.append(adapter)
    if task_kind is not None:
        filters += " AND j.meta->>'task_kind' = %s"
        params.append(task_kind)
    with store.pool.connection() as conn:
        raw = job_history_outside.build_runs(
            conn, filters=filters, params=params, floor_slack=_BUILD_RUNS_FLOOR_SLACK
        )
    return [
        BuildRun(
            lane=str(r[0]),
            model=str(r[1]),
            adapter=str(r[2]),
            task_kind=str(r[3]),
            source=str(r[4]),
            day=r[5],
            explored=bool(r[6]),
            outcome=build_signal_outcome(r[7], r[8], r[9]),
        )
        for r in raw
    ]


#: The old join's guard on ``params.todo_id``: digits only, at most 18,
#: so a malformed id joins no todo instead of failing a cast.
_TODO_ID_RE = re.compile(r"[0-9]{1,18}")


def _meta_text(meta: dict[str, Any], key: str) -> str | None:
    """The old ``meta->>key``: a string as is, null as None, else JSON text."""
    value = meta.get(key)
    if value is None or isinstance(value, str):
        return value
    return todocore_read._jsonb_text(value)


def _todo_id(meta: dict[str, Any]) -> int | None:
    """The todo a run executes (``params.todo_id``), or None when unparseable."""
    params = meta.get("params")
    raw = _meta_text(params, "todo_id") if isinstance(params, dict) else None
    return int(raw) if raw is not None and _TODO_ID_RE.fullmatch(raw) else None


def _native_build_runs(
    store: Store,
    old: _OldTables,
    *,
    native: bool,
    window_days: int,
    model: str | None,
    adapter: str | None,
    task_kind: str | None,
) -> list[BuildRun]:
    """:func:`build_runs` from job.run runs and core todos.

    Field by field the old projection (``build_runs_sql``): lane, model or
    :data:`UNNAMED_MODEL`, adapter, task kind or ``unknown``, the todo's
    ``task_class`` or ``code`` (only ``code`` rows count), the UTC day of
    ``created_at``, the ``explore`` stamp, and the outcome. ``since`` bounds
    the run scan; the old content-id floor was a device of the shared id
    space and has no part here. Todos are read in one batch.
    """
    from precis.plans.outcome import BUILD_SIGNAL_KEY, build_signal_outcome

    with store.pool.connection() as conn:
        clock = conn.execute("SELECT now()").fetchone()
        assert clock is not None and isinstance(clock[0], datetime)
        cutoff = clock[0] - timedelta(days=window_days)
        runs = jobapi.runs(conn, jobapi.Where(job_type="run_slice", since=cutoff))
        eligible: list[tuple[Any, dict[str, Any]]] = []
        for run in runs:
            if run.created_at <= cutoff:
                continue
            meta = jobapi.run_meta(run)
            if "lane" not in meta or _meta_text(meta, "adapter") is None:
                continue
            if (
                model is not None
                and (_meta_text(meta, "model") or UNNAMED_MODEL) != model
            ):
                continue
            if adapter is not None and _meta_text(meta, "adapter") != adapter:
                continue
            if task_kind is not None and _meta_text(meta, "task_kind") != task_kind:
                continue
            eligible.append((run, meta))
        if not eligible:
            return []
        if not native:
            raise RuntimeError("build_runs: core todo history requires job.run")
        ids = sorted({i for _, m in eligible if (i := _todo_id(m)) is not None})
        classes: dict[int, str | None] = {}
        core_todos = todocore_read.on_core("todo")
        if ids and core_todos:
            found = todocore_read.records(todocore_read.reader(conn), ids)
            classes = {
                id: todocore_read.text(row, "task_class")
                for id, row in found.items()
                if row.type == "todo"
            }
    if ids and not core_todos:
        # job.run beside old-layout todos. Frozen refs miss every todo made
        # since the copy: a validate todo absent there would read as code.
        old.require("todo refs", "the todo core kind (PRECIS_CORE_KINDS=todo)")
        refs = store.fetch_refs_by_ids(ids, include_deleted=True)
        classes = {
            id: _meta_text(ref.meta or {}, "task_class")
            for id, ref in refs.items()
            if ref.kind == "todo"
        }

    out: list[BuildRun] = []
    for run, meta in eligible:
        todo = _todo_id(meta)
        found_class = classes.get(todo) if todo is not None else None
        source = found_class if found_class is not None else "code"
        if source != "code":
            continue
        outcome = meta.get("outcome")
        out.append(
            BuildRun(
                lane=str(_meta_text(meta, "lane")),
                model=_meta_text(meta, "model") or UNNAMED_MODEL,
                adapter=str(_meta_text(meta, "adapter")),
                task_kind=kind
                if (kind := _meta_text(meta, "task_kind")) is not None
                else "unknown",
                source=source,
                day=run.created_at.astimezone(UTC).date(),
                explored=_meta_text(meta, "explore") == "true",
                outcome=build_signal_outcome(
                    meta.get(BUILD_SIGNAL_KEY),
                    outcome.get("gate_pass") if isinstance(outcome, dict) else None,
                    _meta_text(meta, "attempt_free"),
                ),
            )
        )
    return out


def _source_band(source: str, cache: dict[str, str]) -> str:
    """:func:`band_for` of ``source``'s recipe, memoised per call."""
    if source not in cache:
        from precis.utils.llm import recipes as _recipes

        rec = _recipes.lookup(source)
        cache[source] = band_for(rec.difficulty_prior if rec is not None else None)
    return cache[source]


def build_explore_counts(
    store: Store,
    *,
    adapter: str,
    task_kind: str,
    source: str,
    window_days: int = 30,
) -> tuple[dict[str, int], dict[str, int]]:
    """``({model: validated build outcomes}, {model: exploration runs})``
    on ``adapter`` for ``task_kind`` in ``source``'s band over the window
    — the counts the build pick explores by (gr761723). Exploration runs
    count whether or not they yielded an outcome (the pick's try bound).
    Read from the run records, the rollup's own input, not from the
    stored card posteriors: the lane models (``swe-2-*``) carry no llm
    card, and a cardless model's posterior is never stored, so a card
    read would leave it at zero forever. A model with no row is absent —
    the caller reads it as 0."""
    bands: dict[str, str] = {}
    band = _source_band(source, bands)
    outcomes: dict[str, int] = {}
    explored: dict[str, int] = {}
    for run in build_runs(
        store, window_days=window_days, adapter=adapter, task_kind=task_kind
    ):
        if _source_band(run.source, bands) != band:
            continue
        if run.explored:
            explored[run.model] = explored.get(run.model, 0) + 1
        if run.outcome is not None:
            outcomes[run.model] = outcomes.get(run.model, 0) + 1
    return outcomes, explored


class LaneModelRow(NamedTuple):
    """Builds of one lane model on one task kind: ``runs`` in the window,
    ``explored`` of them exploration picks, and the validated outcomes."""

    lane: str
    model: str
    adapter: str
    task_kind: str
    runs: int
    explored: int
    success: int
    failure: int


def lane_model_outcomes(store: Store, *, window_days: int = 30) -> list[LaneModelRow]:
    """Per ``(lane, model, task kind)``: build runs, exploration picks
    and validated outcomes — the ``precis llm suitability`` lane table
    (gr761723). Sorted by lane, model, kind."""
    acc: dict[tuple[str, str, str, str], list[int]] = {}
    for run in build_runs(store, window_days=window_days):
        cell = acc.setdefault(
            (run.lane, run.model, run.adapter, run.task_kind), [0] * 4
        )
        cell[0] += 1
        cell[1] += int(run.explored)
        cell[2] += int(run.outcome is True)
        cell[3] += int(run.outcome is False)
    return [LaneModelRow(*key, *cell) for key, cell in sorted(acc.items())]


# ── the nightly rollup (slice 6) ────────────────────────────────────────


class SuitabilityRow(NamedTuple):
    """One computed posterior bucket — ``(model@adapter, kind, band)``.

    ``n`` counts validated outcomes (unweighted); ``n_eff`` is their
    drift-discounted sum. ``identity``/``drift_at`` repeat the offering's
    fingerprint on each of its buckets. ``carded`` marks whether a model
    card exists; ``written`` whether this run updated its card.
    """

    model: str
    adapter: str
    task_kind: str
    band: str
    n: int
    n_eff: float
    alpha: float
    beta: float
    lower90: float
    upper90: float
    mean: float
    label: str
    headroom: float | None
    identity: dict[str, Any] | None
    drift_at: str | None
    carded: bool
    written: bool = False


#: The window aggregate. ``ts`` must stay a bare column in the WHERE —
#: the range predicate rides ``llm_call_log_ts_idx`` (``ts DESC``,
#: migration 0061); a function wrapped around the column would force a
#: seq scan over the whole log.
_ROLLUP_SQL = (
    "SELECT model, transport, "
    "COALESCE(features->>'task_kind', 'unknown'), "
    "COALESCE(source, ''), "
    "(ts AT TIME ZONE 'UTC')::date, "
    "features->'observed'->>'model', "
    "features->'observed'->>'provider', "
    "count(*), "
    "count(*) FILTER (WHERE (NOT errored AND data_parsed "
    "AND (features->>'gate_verdict') IS DISTINCT FROM 'rejected') "
    "OR features->>'gate_verdict' = 'pass'), "
    "count(*) FILTER (WHERE reason_class = 'unparseable' "
    "OR features->>'gate_verdict' = 'rejected') "
    "FROM llm_call_log "
    "WHERE ts > now() - (%s * interval '1 day') "
    "AND {not_gated} "
    "AND (features->>'paused') IS DISTINCT FROM 'true' "
    "AND model IS NOT NULL AND transport IS NOT NULL"
    "{model_filter} "
    "GROUP BY 1, 2, 3, 4, 5, 6, 7"
)


def _axis_evidence(value: Any) -> tuple[int | float | None, str | None]:
    """``meta.capability[axis]`` → ``(ordinal, provenance)``.

    The card stores a bare int (a claim with no tracked provenance —
    read as published-strength) or ``{score, confidence, provenance}``.
    """
    if isinstance(value, bool):
        return None, None
    if isinstance(value, int | float):
        return value, None
    if isinstance(value, dict):
        score = value.get("score")
        return (
            score
            if isinstance(score, int | float) and not isinstance(score, bool)
            else None
        ), value.get("provenance")
    return None, None


def rollup(
    store: Store,
    *,
    window_days: int = 30,
    write: bool = True,
    model: str | None = None,
) -> list[SuitabilityRow]:
    """Recompute suitability posteriors over ``llm_call_log``; optionally
    write them to model cards. Returns every bucket computed, carded or not.

    One aggregate groups the window's rows by ``model``, ``transport``
    (the adapter), task kind, source, UTC day and the observed identity
    the wire reported. A row is an *outcome* only when it was a validated
    production result: ``not errored and data_parsed`` is a success,
    ``reason_class = 'unparseable'`` a failure — and a caller hard gate's
    verdict overrides both: ``features.gate_verdict = 'rejected'`` counts
    the attempt a failure (the contract refused an error-free reply —
    the attempts ledger's outcome, gr595543), ``'pass'`` counts it a
    success even on a lite row where ``data_parsed`` is never set;
    every other row — quota,
    rate, budget, transport, content, unclassified — is no signal and is
    skipped. Gated rows (never ran) and paused rows (a window pause, not
    an outcome) are excluded in SQL, so they cannot move a posterior.

    Factory build runs join the same buckets (gr761723): each build job
    in the window with a validated outcome (:func:`build_runs` — the
    newest of its review verdict and land result, else a mechanical gate
    failure) adds exactly one, keyed by the job's ``model@adapter``,
    its ``task_kind`` and its todo class's band. A build job is one row
    however often it was reviewed or re-landed, so no run counts twice.

    Drift: per offering, the day-by-day modal ``(observed.model,
    observed.provider)`` fingerprint (rows carrying none don't vote).
    ``drift_at`` is the latest observed day whose modal differs from the
    previous observed day's; outcomes before it weigh 0.5, later ones 1.0.

    The write is idempotent: it recomputes from the window and wholesale
    replaces ``meta.suitability`` — never accumulates. A card whose
    offerings are unchanged is left untouched; one ``observed-telemetry``
    review is appended only when the (offering, kind, band, label) table
    differs from the card's last ``by='suitability'`` review. Models with
    no card are counted and logged, never an error. On a copied database
    (:class:`_OldTables`) the cards sit on frozen tables and are neither
    read nor written: every model takes the no-card prior, its rows come
    back ``carded=False``, and a requested write is stood down with one
    info line. The build runs and the cards share one gate, so the copy
    ledger is read at most once per rollup.
    """
    from precis import llm_catalog
    from precis.utils.llm import recipes as _recipes

    old = _OldTables(store)
    model_filter = " AND model = %s" if model is not None else ""
    params: list[Any] = [window_days]
    if model is not None:
        params.append(model)
    sql = _ROLLUP_SQL.format(
        not_gated=llm_catalog._NOT_GATED, model_filter=model_filter
    )
    with store.pool.connection() as conn:
        raw = conn.execute(sql, params).fetchall()

    class _Group(NamedTuple):
        model: str
        adapter: str
        task_kind: str
        source: str
        day: date
        obs_model: str | None
        obs_provider: str | None
        n_rows: int
        n_success: int
        n_failure: int

    groups = [_Group(*r) for r in raw]
    # Build runs carry no observed identity: they never vote on drift.
    groups += [
        _Group(
            b.model,
            b.adapter,
            b.task_kind,
            b.source,
            b.day,
            None,
            None,
            1,
            int(b.outcome is True),
            int(b.outcome is False),
        )
        for b in _build_runs(
            store,
            old,
            window_days=window_days,
            model=model,
            adapter=None,
            task_kind=None,
        )
        if b.outcome is not None
    ]

    recipe_cache: dict[str, Any] = {}

    def _recipe(source: str) -> Any:
        if source not in recipe_cache:
            recipe_cache[source] = _recipes.lookup(source)
        return recipe_cache[source]

    # ── drift + identity per offering ──
    # Day-by-day modal (obs_model, obs_provider) over rows that reported
    # an observed model; deterministic tiebreak on the fingerprint tuple.
    votes: dict[tuple[str, str], dict[date, dict[tuple[Any, Any], int]]] = {}
    for g in groups:
        if g.obs_model is None:
            continue
        per_day = votes.setdefault((g.model, g.adapter), {})
        fp = (g.obs_model, g.obs_provider)
        day_votes = per_day.setdefault(g.day, {})
        day_votes[fp] = day_votes.get(fp, 0) + g.n_rows

    offering_state: dict[
        tuple[str, str], tuple[date | None, dict[str, Any] | None]
    ] = {}
    for offer, per_day in votes.items():
        days = sorted(per_day)
        # Count, then a strings-only tie-break: a missing provider is
        # NULL in the aggregate and would TypeError a tuple compare.
        modal = {
            d: max(cnt.items(), key=lambda kv: (kv[1], kv[0][0], kv[0][1] or ""))[0]
            for d, cnt in per_day.items()
        }
        prev: tuple[Any, Any] | None = None
        drift_at: date | None = None
        for d in days:
            fp = modal[d]
            if prev is not None and fp != prev:
                drift_at = d
            prev = fp
        last = modal[days[-1]]
        offering_state[offer] = (
            drift_at,
            {"model": last[0], "provider": last[1]},
        )

    # ── accumulate outcomes into (offering, kind, band) buckets ──
    @dataclass
    class _Bucket:
        n: int = 0
        ws: float = 0.0
        wf: float = 0.0
        sources: dict[str, int] = field(default_factory=dict)

    buckets: dict[tuple[str, str, str, str], _Bucket] = {}
    for g in groups:
        if g.n_success + g.n_failure == 0:
            continue  # no-signal rows open no bucket
        rec = _recipe(g.source)
        band = band_for(rec.difficulty_prior if rec is not None else None)
        key = (g.model, g.adapter, g.task_kind, band)
        bucket = buckets.setdefault(key, _Bucket())
        drift_at, _identity = offering_state.get((g.model, g.adapter), (None, None))
        w = 0.5 if drift_at is not None and g.day < drift_at else 1.0
        bucket.n += g.n_success + g.n_failure
        bucket.ws += g.n_success * w
        bucket.wf += g.n_failure * w
        bucket.sources[g.source] = bucket.sources.get(g.source, 0) + g.n_rows

    # ── cards, posteriors, writes ──
    # ``llm`` cards live on the old refs/chunks tables (no core home yet):
    # ask the gate before the first card read, so a copied database neither
    # reads nor writes them. Every model then takes the no-card prior.
    copied = bool(buckets) and old.frozen
    if copied and write:
        log.info(
            "suitability rollup: card write stood down (llm cards are on the "
            "frozen old tables after the copy); %d bucket(s) computed",
            len(buckets),
        )
        write = False
    card_cache: dict[str, Any] = {}

    def _card(m: str) -> Any:
        if copied:
            return None
        if m not in card_cache:
            card_cache[m] = store.find_ref_by_meta(kind="llm", key="model_id", value=m)
        return card_cache[m]

    # Per-card assembled meta + per-row results.
    offerings_by_model: dict[str, dict[str, Any]] = {}
    pending: list[tuple[tuple[str, str, str, str], dict[str, Any]]] = []
    stamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    for (m, adapter, kind, band), bucket in sorted(buckets.items()):
        ref = _card(m)
        capability = (
            ((ref.meta or {}).get("capability") or {}) if ref is not None else {}
        )
        dom_src = max(bucket.sources.items(), key=lambda kv: (kv[1], kv[0]))[0]
        dom_rec = _recipe(dom_src)
        req = (dom_rec.requirement or {}) if dom_rec is not None else {}
        axis, required = req.get("axis"), req.get("min_ordinal")
        ordinal, provenance = _axis_evidence(
            capability.get(axis) if axis is not None else None
        )
        # A measured eval lifts thin evidence only on the axis the recipe
        # actually requires — eval strength elsewhere is a different task.
        has_measured = ordinal is not None and provenance == "measured-eval"
        headroom = (
            ordinal - required if ordinal is not None and required is not None else None
        )
        a0, b0, _src = prior(ordinal, required, provenance)
        a, b = a0 + bucket.ws, b0 + bucket.wf
        q10, q90 = interval(a, b)
        mean = a / (a + b)
        lab = label(bucket.n, has_measured, q10, headroom)
        drift_at, identity = offering_state.get((m, adapter), (None, None))
        cell = {
            "n": bucket.n,
            "n_eff": bucket.ws + bucket.wf,
            "alpha": a,
            "beta": b,
            "lower90": q10,
            "upper90": q90,
            "mean": mean,
            "label": lab,
            "headroom": headroom,
        }
        pending.append(((m, adapter, kind, band), cell))
        offerings = offerings_by_model.setdefault(m, {})
        okey = offering_key(m, adapter)
        entry = offerings.setdefault(
            okey,
            {
                "identity": identity,
                "drift_at": drift_at.isoformat() if drift_at is not None else None,
                "kinds": {},
            },
        )
        entry["kinds"].setdefault(kind, {})[band] = cell

    written_models: set[str] = set()
    cardless = 0
    if write:
        for m, offerings in sorted(offerings_by_model.items()):
            ref = _card(m)
            if ref is None:
                cardless += 1
                continue
            stored = ((ref.meta or {}).get("suitability") or {}).get("offerings") or {}
            if stored != offerings:
                store.update_ref(
                    ref.id,
                    meta_patch={
                        "suitability": {"offerings": offerings, "updated_at": stamp}
                    },
                )
                written_models.add(m)
            table = "\n".join(
                f"{okey} {kind} {band} {cell['label']}"
                for okey, oentry in sorted(offerings.items())
                for kind, bands in sorted(oentry["kinds"].items())
                for band, cell in sorted(bands.items())
            )
            last_text = None
            for chunk in reversed(llm_catalog.list_reviews(store, ref.id)):
                if (chunk.meta or {}).get("by") == "suitability":
                    last_text = chunk.text
                    break
            if table and table != last_text:
                llm_catalog.append_review(
                    store,
                    ref.id,
                    text=table,
                    review_type="observed-telemetry",
                    by="suitability",
                    provenance="llm_call_log",
                )
        if cardless:
            log.info(
                "suitability rollup: %d model(s) with outcomes have no llm card",
                cardless,
            )

    rows = [
        SuitabilityRow(
            model=m,
            adapter=adapter,
            task_kind=kind,
            band=band,
            n=cell["n"],
            n_eff=cell["n_eff"],
            alpha=cell["alpha"],
            beta=cell["beta"],
            lower90=cell["lower90"],
            upper90=cell["upper90"],
            mean=cell["mean"],
            label=cell["label"],
            headroom=cell["headroom"],
            identity=offerings_by_model[m][offering_key(m, adapter)]["identity"],
            drift_at=offerings_by_model[m][offering_key(m, adapter)]["drift_at"],
            carded=_card(m) is not None,
            written=m in written_models,
        )
        for (m, adapter, kind, band), cell in pending
    ]
    return rows


def busiest_task_kinds(
    store: Store, *, window_days: int = 7, limit: int = 10
) -> list[str]:
    """The ``limit`` busiest task kinds by logged call volume.

    All rows count — a kind whose calls mostly failed gates or paused is
    still busy work the reader should see. Volume only; the
    ``/suitability`` view pairs this list with the stored posteriors.
    """
    sql = (
        "SELECT COALESCE(features->>'task_kind', 'unknown'), count(*) "
        "FROM llm_call_log "
        "WHERE ts > now() - (%s * interval '1 day') "
        "GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT %s"
    )
    with store.pool.connection() as conn:
        rows = conn.execute(sql, (window_days, limit)).fetchall()
    return [str(r[0]) for r in rows]
