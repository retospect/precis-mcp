"""``autocatpath_seed`` job_type — run ONE ``(model, seed)`` unit of a
pathway exploration and stash the resulting JSON partial on its own job
meta.

§B-1 (gr180096, the GPU-node wedge fix): ``autocatpath_explore`` ran the whole
network x N seeds x full NEB as one ~90-min in-process blob, un-
interruptible and SIGTERM-deaf — it overran its lease and took the worker
down. This job_type is the fan-out unit instead: minutes-scale (one seed of
one model), so a kill loses only that seed and the worker stays
SIGTERM-responsive by construction — no new mechanism needed, it falls out
of the jobs being short.

Minted directly (synchronously) by ``quest.compute.dispatch_autocatpath``,
one per ``(model, seed)`` pair, each parented on its own per-seed todo
(``meta.auto_check={'type': 'child_job_succeeded'}``) so the sibling
``autocatpath_aggregate`` node can gate on "every seed todo under me is
done" via the dispatch worker's existing live-child-todo candidacy gate —
see ``quest.compute.dispatch_autocatpath``'s docstring for the full tree
shape and why the per-seed todo layer (not a bare job) is load-bearing.

Registered via the ``precis.job_types`` entry point (``autocatpath_seed =
precis_pathway.seed_job:SPEC``). Needs no host capability; the node pin
(``target_node``, same seam as ``autocatpath_explore``) routes it to a box
with autocatpath + the backend installed.

**Detached submit/poll (§H piece 4, gr187627).** ``_dispatch`` above stays
as the legacy blocking fallback (a mixed-version window where an older
``ssh_node`` build only knows ``dispatch`` still works), but ``ssh_node``
prefers ``_submit``/``_poll``/``_kill`` when both ``submit`` and ``poll``
are set: ``_submit`` parses/validates params exactly like ``_dispatch``
then launches :func:`precis_pathway.runner.submit_seed_partial_detached`
(a detached child, NOT docker — no autocatpath image exists, and the child
process already provides gr191351's MACE/CUDA isolation) and returns its
handle without blocking; ``_poll`` calls
:func:`~precis_pathway.runner.poll_seed_partial_detached` each pass and, on
a terminal result, does exactly ``_dispatch``'s post-run tail (same
``set_meta`` shape, same ``job_summary`` chunk) so a caller reading
``meta.partial`` can't tell which protocol produced it; ``_kill`` is the
wall-clock backstop ``ssh_node`` calls past ``meta.deadline``.

The weights seam is NOT here: which checkpoint a unit loads is resolved
inside ``runner.run_seed_partial`` (``resolve_backend`` +
``make_calculator``); ``precis_pathway.manifest`` hashes that file for the
validation manifest (``weights_sha256``).

**Retention (gr543776, Reto 2026-11-01 "keep everything").** The child
writes each finished band / saddle / relax — and, since items 3–6, the
step-retry full run (``full-run.json``), hidden-intermediate minima and
segment bands, every discarded NEB attempt (multistart starts, denser
and auto retries, pool calls), and reseat desorbed/failed geometries
with the ``diag`` heights — incrementally into its scratch
``checkpoints/`` AND returns the same payloads in the result envelope's
``artifacts``. The succeeded paths (``_dispatch`` / ``_poll``) land the
envelope's in the job artifact store (:mod:`precis.store.job_artifacts`,
``meta.artifacts`` pointers — never the bytes); ``_reap_scratch``
harvests whatever checkpoints exist before deleting the dir, which is the
only copy a killed or failed seed leaves. ``meta.bands`` / ``meta.ts``
carry the small profiles and saddle stamps.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from precis import jobapi
from precis.jobrows import held as jobrow_held
from precis.workers.job_types import JobTypeSpec

if TYPE_CHECKING:
    from .types import DetachedHandle

log = logging.getLogger(__name__)

NAME = "autocatpath_seed"

#: ``meta.failure_class`` of a seed whose candidate placement autocatpath's
#: geometry validation rejected (gr496915). Deterministic: the same
#: candidate fails the same way on every retry, so the sweeper's unpark
#: phase latches ``child-failed-final`` instead of burning its 12 h cool-down
#: retries. Keep in step with ``precis.workers.sweeper.INVALID_GEOMETRY_CLASS``.
INVALID_GEOMETRY_CLASS = "invalid-geometry"

#: The one validation error that class covers, matched on its own wording
#: ("placement {...} puts H 1.10 A from Pd33 in the slab -- inside it, not on
#: it"), not on ``ValueError`` in general: other errors may be transient.
_INVALID_PLACEMENT_RE = re.compile(
    r"placement \{[^}]*\} puts \S+ [\d.]+ A from \S+ in the slab -- "
    r"inside it, not on it"
)


def _geometry_failure_class(reason: str) -> str | None:
    """:data:`INVALID_GEOMETRY_CLASS` when ``reason`` carries the placement
    validation error, else ``None`` (the failure keeps its unclassified,
    retried shape)."""
    return INVALID_GEOMETRY_CLASS if _INVALID_PLACEMENT_RE.search(reason) else None


_PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        # The (base) reaction config; run_seed_partial re-derives the
        # per-model spec at model_index from it.
        "config": {"type": "object"},
        # An externally-prepared slab (the precis `structure` seam) as
        # extxyz; null -> autocatpath builds an fcc(111) slab from the
        # config label.
        "slab_extxyz": {"type": ["string", "null"]},
        # Which cfg.search.seeds entry this unit runs.
        "seed": {"type": "integer"},
        # Which cfg.mlip.specs() entry this unit runs.
        "model_index": {"type": "integer"},
        # Provenance: the pathway ref this seed feeds (stamped onto the job's
        # own meta as ``pathway_ref`` so the pathway page can link the per-seed
        # run_log). Absent on pre-existing queued rows.
        "pathway_ref_id": {"type": ["integer", "null"]},
        # Backend override; null -> run the config's own mlip.backend.
        "force_backend": {"type": ["string", "null"]},
        # Content address (matches dispatch_autocatpath's per-seed key).
        "content_key": {"type": "string"},
        # The node this job pins itself to (claim gate -> runs here).
        "target_node": {"type": ["string", "null"]},
        # Step-level retry (precis_pathway.step_retry): record ONLY these
        # step(s) of the network run, and name the failed measurement this
        # unit replaces so the aggregate can prune it.
        "only_steps": {"type": ["array", "null"], "items": {"type": "string"}},
        "step_retry": {
            "type": ["object", "null"],
            "properties": {
                "step": {"type": "string"},
                "from_seed": {"type": "integer"},
            },
            "required": ["step", "from_seed"],
        },
    },
    "required": ["config", "seed", "model_index"],
    "additionalProperties": True,
}

COMPATIBLE_EXECUTORS = frozenset({"ssh_node"})
#: Same as autocatpath_explore: empty ⊆ any executor's PROVIDES; the
#: target_node pin routes it to the box with the backend installed.
REQUIRES: frozenset[str] = frozenset()
DESCRIPTION = (
    "Run one (model, seed) unit of a pathway exploration "
    "(autocatpath run_one_seed); stash the JSON partial for the sibling "
    "autocatpath_aggregate job."
)


def _provenance_meta(params: dict[str, Any]) -> dict[str, Any]:
    """``{"pathway_ref": <int>}`` when the mint carried ``pathway_ref_id``,
    else empty — pre-existing queued rows (minted before the param existed)
    stamp nothing rather than a null. A step retry additionally stamps its
    ``step_retry`` marker, the aggregate's cue to replace the measurement
    it names (:func:`precis_pathway.step_retry.apply_step_replacements`)."""
    pref = params.get("pathway_ref_id")
    out: dict[str, Any] = {"pathway_ref": pref} if isinstance(pref, int) else {}
    marker = params.get("step_retry")
    if isinstance(marker, dict):
        out["step_retry"] = dict(marker)
    return out


def _only_steps(params: dict[str, Any]) -> list[str] | None:
    steps = params.get("only_steps")
    return [str(s) for s in steps] if isinstance(steps, list) and steps else None


def _retry_suffix(params: dict[str, Any]) -> str:
    marker = params.get("step_retry")
    if not isinstance(marker, dict):
        return ""
    return f" — step retry of {marker.get('step')} (replaces seed {marker.get('from_seed')})"


def _store_result(
    ctx: Any,
    params: dict[str, Any],
    seed: int,
    model_index: int,
    result: Mapping[str, Any],
) -> None:
    """Keep seed evidence under its pathway so run retention cannot remove it."""
    fields = {
        "content_key": params.get("content_key"),
        "seed": seed,
        "model_index": model_index,
        "model": result["model"],
        "partial": result["partial"],
        "lattice": result.get("lattice") or {},
        "structures": result.get("structures") or {},
        "weights_sha256": result.get("weights_sha256"),
        "bands": result.get("bands") or {},
        "ts": result.get("ts") or {},
        **_provenance_meta(params),
    }
    if jobapi.on_run():
        pathway = params.get("pathway_ref_id")
        if not isinstance(pathway, int) or isinstance(pathway, bool):
            raise ValueError("Pass pathway_ref_id to store seed evidence")
        ctx.result(
            "job_result",
            under=pathway,
            data={
                "kind": "pathway.seed",
                "run": ctx.ref_id,
                "job_type": NAME,
                "params": params,
                **fields,
            },
        )
    else:
        ctx.set_meta(**fields)


def _record_requested_seed(ctx: Any, seed: int) -> None:
    """Record intent before launch without changing the compute outcome."""
    try:
        ctx.set_meta(
            requested_seeds=[seed],
            executed_seeds=(ctx.meta or {}).get("executed_seeds") or [],
        )
    except Exception:
        log.warning("autocatpath_seed: requested-seed diagnostic failed", exc_info=True)


def _record_started_seed(ctx: Any, seed: int) -> None:
    """A spawned child counts even if it later fails; diagnostics never own it.

    The pathway union happens in one UPDATE so concurrent model/seed starts
    cannot overwrite each other's observations. Job and pathway telemetry
    fail independently; neither exception may discard a launched handle.
    """
    try:
        ctx.set_meta(executed_seeds=[seed])
    except Exception:
        log.warning("autocatpath_seed: executed-seed diagnostic failed", exc_info=True)
    try:
        pathway_ref_id = ((ctx.meta or {}).get("params") or {}).get("pathway_ref_id")
        if not isinstance(pathway_ref_id, int) or isinstance(pathway_ref_id, bool):
            return
        with ctx.store.pool.connection() as conn:
            conn.execute(
                """
                UPDATE refs
                   SET meta = meta || jsonb_build_object(
                       'executed_seeds', (
                           SELECT jsonb_agg(DISTINCT value ORDER BY value)
                             FROM jsonb_array_elements(
                                 CASE WHEN jsonb_typeof(meta->'executed_seeds') = 'array'
                                      THEN meta->'executed_seeds'
                                      ELSE '[]'::jsonb END
                                 || jsonb_build_array(%s::int)
                             ) AS seeds(value)
                       )
                   )
                 WHERE ref_id = %s AND kind = 'pathway' AND retired_at IS NULL
                """,
                (seed, pathway_ref_id),
            )
            conn.commit()
    except Exception:
        log.warning("autocatpath_seed: pathway seed diagnostic failed", exc_info=True)


def _dispatch(ctx: Any, spec: Any) -> None:
    """Plugin dispatcher invoked by ``ssh_node`` for a claimed job. Runs one
    ``run_one_seed`` unit and writes the partial onto this job's OWN meta —
    the aggregate job reads it back via the seed-todo tree, not a shared
    file.

    Only the detached submit/poll protocol (``_poll`` below) persists a
    ``run_log`` chunk from the child's captured output — this blocking
    fallback runs in-process (``run_seed_partial_subprocess``) and doesn't
    go through :func:`~precis_pathway.runner.poll_seed_partial_detached`'s
    scratch-dir tail capture."""
    params = (ctx.meta or {}).get("params") or {}
    try:
        config = dict(params["config"])
        seed = int(params["seed"])
        model_index = int(params["model_index"])
    except (KeyError, TypeError, ValueError) as exc:
        ctx.record_failure(f"autocatpath_seed: malformed params ({exc})")
        return
    _record_requested_seed(ctx, seed)
    from precis_pathway import runner as _runner

    config = _runner.drop_unsupported_spectators(config)
    force_backend = params.get("force_backend")
    slab_extxyz = params.get("slab_extxyz")
    # Kill the compute at its OWN declared wall budget (default 5400s). The
    # ssh_node lease sits a full margin above this (max(7200, wall+3600)), so a
    # timeout-kill always precedes any reclaim/double-claim window.
    resources = params.get("resources") or {}
    try:
        timeout_s = int(resources.get("wall_seconds") or 0)
    except (TypeError, ValueError):
        timeout_s = 0
    cpuset = resources.get("cpuset")

    ctx.append_chunk(
        "job_event",
        f"autocatpath_seed: {config.get('name', '?')} seed={seed} model#{model_index}"
        + _retry_suffix(params),
    )

    try:
        from precis_pathway import runner

        # Out-of-process (gr191351): loading MACE/CUDA in the long-lived worker
        # deadlocks on the GPU node and wedges every system pass (cast_audio
        # included) until SIGKILL; a fresh child process loads it in seconds and
        # a genuine hang is killed at the wall budget instead of holding the pass
        # for the whole lease horizon.
        kw: dict[str, Any] = {
            "force_backend": force_backend,
            "slab_extxyz": slab_extxyz,
            "on_started": lambda: _record_started_seed(ctx, seed),
        }
        if timeout_s > 0:
            kw["timeout"] = timeout_s
        if cpuset:
            kw["cpuset"] = cpuset
        if _only_steps(params):
            kw["only_steps"] = _only_steps(params)
        result = runner.run_seed_partial_subprocess(config, seed, model_index, **kw)
        _record_artifacts(ctx, result)
    except runner.ChildKilledError as exc:
        # INFRA-class (parked-leaf-recovery, docs/backlog/
        # parked-leaf-recovery.md): the child died by signal (SIGKILL/OOM)
        # or exited without writing its result envelope — the compute
        # produced no usable result. Tag at this generic call site (not per
        # job_type) so the bounded infra-retry in ``_job_bubble.bubble_job_failure``
        # applies instead of an immediate content-class latch.
        log.warning("autocatpath_seed: run failed (child killed)", exc_info=True)
        exit_meta = {
            k: v
            for k, v in (
                ("exit_code", exc.exit_code),
                ("exit_signal", exc.exit_signal),
            )
            if v is not None
        }
        if exit_meta:
            ctx.set_meta(**exit_meta)
        ctx.record_failure(
            f"autocatpath_seed: run failed: {exc}",
            open_tag="infra:child-killed",
            failure_class="infra",
        )
        return
    except Exception as exc:  # pragma: no cover - env/compute dependent
        log.warning("autocatpath_seed: run failed", exc_info=True)
        reason = f"autocatpath_seed: run failed: {exc}"
        ctx.record_failure(reason, failure_class=_geometry_failure_class(reason))
        return

    partial = result["partial"]
    # The aggregate job's whole input: seed/model identity + the raw
    # run_one_seed partial + any lattice this unit relaxed + the per-state
    # geometry (``structures``, model_index==0 units only — this is how the
    # relaxed extxyz crosses the job boundary to the aggregate's
    # ``structures_extxyz`` merge; dropping it here is exactly how pathway
    # geometry silently vanished from the whole fan-out era). Top-level job
    # meta (not params) — mirrors autocatpath_explore's own contract.
    _store_result(ctx, params, seed, model_index, result)
    n_states = len(partial.get("states") or {})
    n_warnings = len(partial.get("warnings") or [])
    ctx.append_chunk(
        "job_summary",
        f"autocatpath_seed: seed={seed} model={result['model']}: "
        f"{n_states} state(s), {n_warnings} warning(s).",
    )
    ctx.set_status("succeeded")


def _record_artifacts(ctx: Any, result: Any) -> int:
    """Land the seed child's kept geometries (gr543776 — NEB bands, TS
    saddles, finished relaxes) in the job artifact store: each
    ``result["artifacts"]`` entry becomes one file under
    ``PRECIS_JOB_ARTIFACT_ROOT`` plus one ``meta.artifacts`` row. Never
    fails the unit — a lost artifact is logged, the run's result already
    landed."""
    from precis.store import job_artifacts

    artifacts = result.get("artifacts") or {}
    n = 0
    for name, text in artifacts.items():
        try:
            data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
            with ctx.store.pool.connection() as conn:
                job_artifacts.write_artifact(conn, ctx.ref_id, name, data)
                conn.commit()
            n += 1
        except Exception:
            log.warning(
                "autocatpath_seed: artifact write failed for %s", name, exc_info=True
            )
    if n:
        ctx.append_chunk(
            "job_event",
            f"autocatpath_seed: kept {n} artifact(s) (NEB bands, TS geometry, relaxes)",
        )
    return n


def _run(*_a: Any, **_k: Any) -> Any:
    raise NotImplementedError("autocatpath_seed runs via dispatch(), not run()")


def _submit(ctx: Any, spec: Any) -> DetachedHandle | None:
    """Detached submit half (§H piece 4) — same param parsing/validation as
    ``_dispatch``; malformed params fail the SAME way, ``ctx.record_failure``
    + return ``None``. ``ssh_node._run_one`` still stamps
    ``meta.compute_handle=None`` + a deadline right after a submit that
    returns ``None``, but that's harmless: ``record_failure`` already drove
    the row to ``STATUS:failed``, so it drops out of ``_polling_jobs``'
    ``STATUS:running`` selection and nothing ever polls the null handle.

    Must NOT call ``ctx.set_status`` on the happy path (the executor
    contract, ``JobTypeSpec.submit``'s docstring) — the row stays
    ``STATUS:running`` (already set by the claim) until ``_poll`` drives it
    terminal."""
    params = (ctx.meta or {}).get("params") or {}
    try:
        config = dict(params["config"])
        seed = int(params["seed"])
        model_index = int(params["model_index"])
    except (KeyError, TypeError, ValueError) as exc:
        ctx.record_failure(f"autocatpath_seed: malformed params ({exc})")
        return None
    _record_requested_seed(ctx, seed)
    force_backend = params.get("force_backend")
    slab_extxyz = params.get("slab_extxyz")

    ctx.append_chunk(
        "job_event",
        f"autocatpath_seed: {config.get('name', '?')} seed={seed} "
        f"model#{model_index} (detached submit)" + _retry_suffix(params),
    )

    try:
        from precis_pathway import runner

        submit_kw: dict[str, Any] = {}
        cpuset = (params.get("resources") or {}).get("cpuset")
        if cpuset:
            submit_kw["cpuset"] = cpuset
        if _only_steps(params):
            submit_kw["only_steps"] = _only_steps(params)
        handle = runner.submit_seed_partial_detached(
            config,
            seed,
            model_index,
            force_backend=force_backend,
            slab_extxyz=slab_extxyz,
            **submit_kw,
        )
    except Exception as exc:  # pragma: no cover - spawn/env dependent
        log.warning("autocatpath_seed: submit failed", exc_info=True)
        ctx.record_failure(
            f"autocatpath_seed: submit failed: {exc}",
            open_tag="infra:child-killed",
            failure_class="infra",
        )
        return None
    _record_started_seed(ctx, seed)
    return handle


def _job_stamped(ctx: Any) -> bool:
    """True once the job row carries its completion stamp
    (``meta.finished_at``, written with the terminal ``STATUS:`` by
    ``store.add_tag``). Reads the row fresh — ``ctx.meta`` is the claim-time
    snapshot. A reap inside the executor's terminal transaction may carry
    its freshly observed stamp explicitly; another connection cannot see
    that write until commit."""
    if getattr(ctx, "completion_stamped", False):
        return True
    with ctx.store.pool.connection() as conn:
        row = jobrow_held.seed_completion_stamped(conn, job_id=ctx.ref_id)
    return bool(row and row[0])


def _harvest_scratch(ctx: Any, handle: Any) -> tuple[int, list[str]]:
    """Salvage whatever the child left under ``<scratch>/checkpoints/``
    before the dir is reaped (gr543776 item 2): a killed or failed seed
    returns nothing, so its finished relaxes and NEB bands only ever
    existed as these incremental checkpoint files — land each in the job
    artifact store. Filenames already recorded on the job (the succeeded
    path wrote the same artifacts from the result envelope) are skipped,
    so a re-reap stays idempotent; meta is re-read fresh because
    ``ctx.meta`` is the claim-time snapshot.

    Returns ``(n_kept, failed)`` — every file that could not be read or
    recorded lands in ``failed``; :func:`_reap_scratch` keeps the dir
    whenever it is non-empty rather than deleting a measurement's only
    copy."""
    from precis.store import job_artifacts

    scratch_dir = (handle or {}).get("dir")
    if not scratch_dir:
        return 0, []
    ckpt = os.path.join(scratch_dir, "checkpoints")
    if not os.path.isdir(ckpt):
        return 0, []
    with ctx.store.pool.connection() as conn:
        row = jobrow_held.seed_artifact_meta(conn, job_id=ctx.ref_id)
    existing = {
        a.get("name")
        for a in ((row[0] if row and isinstance(row[0], list) else []) or [])
        if isinstance(a, dict)
    }
    n = 0
    failed: list[str] = []
    for fname in sorted(os.listdir(ckpt)):
        fpath = os.path.join(ckpt, fname)
        if (
            fname.endswith(".tmp")  # keep._record's atomic-write scratch
            or fname in existing
            or not os.path.isfile(fpath)
            or os.path.islink(fpath)
        ):
            continue
        try:
            with open(fpath, "rb") as fh:
                data = fh.read()
        except OSError:
            failed.append(fname)
            continue
        try:
            with ctx.store.pool.connection() as conn:
                job_artifacts.write_artifact(conn, ctx.ref_id, fname, data)
                conn.commit()
            n += 1
        except Exception:
            log.warning(
                "autocatpath_seed: artifact harvest of %s failed",
                fname,
                exc_info=True,
            )
            failed.append(fname)
    if n:
        ctx.append_chunk(
            "job_event",
            f"autocatpath_seed: harvested {n} artifact(s) from the scratch dir",
        )
    return n, failed


def _reap_scratch(ctx: Any, handle: Any, *, failed: bool) -> None:
    """Delete the compute dir, but only after the job's ``finished_at`` /
    ``wall_s`` / ``node`` stamp has landed (gr496403): a dir that vanishes
    first takes the only wall-time record of the run with it. An unstamped
    job keeps its dir (and logs it) rather than losing the evidence.

    Before the delete, harvest the child's ``checkpoints/`` into the job
    artifact store (gr543776) and drain this job's local spool toward the
    shared root — the ruling's "keep them locally and move them in the
    job's cleanup step". Any file the harvest could not land keeps the
    dir: deleting it would discard a measurement's only copy."""
    from precis_pathway import scratch

    if not _job_stamped(ctx):
        log.warning(
            "autocatpath_seed: job %s has no finished_at yet — keeping %s",
            ctx.ref_id,
            (handle or {}).get("dir"),
        )
        return
    missed: list[str] = []
    try:
        _kept, missed = _harvest_scratch(ctx, handle)
    except Exception:
        log.warning("autocatpath_seed: scratch harvest failed", exc_info=True)
        missed = ["<harvest raised>"]
    try:
        from precis.store import job_artifacts

        job_artifacts.drain_spool(ctx.ref_id)
    except Exception:
        log.warning("autocatpath_seed: spool drain failed", exc_info=True)
    if missed:
        log.warning(
            "autocatpath_seed: keeping %s — %d checkpoint file(s) not harvested: %s",
            (handle or {}).get("dir"),
            len(missed),
            ", ".join(missed[:5]),
        )
        return
    scratch.finalize_seed_partial_detached(handle, failed=failed)


def _poll(ctx: Any, handle: Any) -> bool:
    """Detached poll half (§H piece 4) — on "done", does exactly
    ``_dispatch``'s post-run tail (same ``set_meta`` fields, same
    ``job_summary`` chunk shape) so the aggregate job's read of
    ``meta.partial`` can't tell which protocol produced it. ``content_key``/
    ``seed``/``model_index`` come from ``ctx.meta['params']`` — the executor
    rebuilds ``ctx`` fresh from the DB row every poll tick
    (``ssh_node._polling_jobs``), so this always sees the row's current
    params, not a submit-time snapshot."""
    from precis_pathway import runner

    status = runner.poll_seed_partial_detached(handle, defer_cleanup=True)
    state = status.get("state")
    if state == "running":
        return False

    # The runner observed completion; historical terminal rows must never
    # authorize an orphan kill after their process-group number is reused.
    ctx.set_meta(compute_handle_released=True)

    if state == "failed":
        tail = status.get("tail") or ""
        reason = f"autocatpath_seed: run failed: {status.get('error')}"
        stderr_tail = status.get("stderr_tail") or ""
        if stderr_tail:
            reason = f"{reason}\n--- stderr (warnings removed) ---\n{stderr_tail}"
        if tail:
            reason = f"{reason}\n--- tail ---\n{tail}"
        # The no-envelope error text already spells out
        # ``exit_code``/``exit_signal`` every time; the structured meta
        # copy is for a harvester that reads fields, not prose (the
        # gripe filer's failure detail — gr522921).
        status_d = dict(status)
        exit_meta = {
            k: status_d[k]
            for k in ("exit_code", "exit_signal")
            if status_d.get(k) is not None
        }
        if exit_meta:
            ctx.set_meta(**exit_meta)
        # INFRA-class (parked-leaf-recovery, docs/backlog/
        # parked-leaf-recovery.md): ``poll_seed_partial_detached`` sets
        # ``"infra"`` only on its no-envelope branch (the child exited
        # without writing result.json) — mirrors the blocking dispatch
        # path's ``ChildKilledError`` above, just observed from the
        # detached side where a returncode was never captured.
        open_tag = "infra:child-killed" if status.get("infra") else None
        # ``failure_class="infra"`` on the same branch mirrors the reason
        # into ``meta.error`` (``_common.record_failure`` only stamps it
        # alongside a class) — the no-envelope child-kill otherwise leaves
        # meta.error empty even though the ``job_event`` chunk carries the
        # reason (al480803's "empty error" failures).
        ctx.record_failure(
            reason,
            open_tag=open_tag,
            failure_class=(
                "infra" if status.get("infra") else _geometry_failure_class(reason)
            ),
        )
        _reap_scratch(ctx, handle, failed=True)
        return True

    # state == "done"
    params = (ctx.meta or {}).get("params") or {}
    try:
        seed = int(params["seed"])
        model_index = int(params["model_index"])
    except (KeyError, TypeError, ValueError) as exc:
        # Poll already observed completion, so release precedes even this
        # failure path; malformed persisted params must not strand the row.
        ctx.record_failure(f"autocatpath_seed: malformed params ({exc})")
        _reap_scratch(ctx, handle, failed=True)
        return True
    result = status["result"]
    partial = result["partial"]
    _record_artifacts(ctx, result)
    _store_result(ctx, params, seed, model_index, result)
    tail = (status.get("tail") or "")[-4000:]
    if tail:
        ctx.append_chunk(
            "run_log",
            f"run log (seed={seed}, model#{model_index}, last {len(tail)} chars):\n{tail}",
        )
    n_states = len(partial.get("states") or {})
    n_warnings = len(partial.get("warnings") or [])
    ctx.append_chunk(
        "job_summary",
        f"autocatpath_seed: seed={seed} model={result['model']}: "
        f"{n_states} state(s), {n_warnings} warning(s).",
    )
    ctx.set_status("succeeded")
    # Scratch cleanup LAST — the poll's "done" branch leaves the envelope on
    # disk so that anything raising above (a persist failure) retries on the
    # next poll instead of losing the finished run (see
    # runner.finalize_seed_partial_detached). Retried chunks may duplicate;
    # a duplicated run_log beats a discarded result.
    _reap_scratch(ctx, handle, failed=False)
    return True


def _kill(ctx: Any, handle: Any) -> None:
    """``ssh_node`` wall-clock kill hook (§H piece 2) — best-effort SIGKILL
    of the detached child's process group. The scratch dir stays until
    :func:`_reap` runs after the terminal write has stamped the job."""
    from precis_pathway import scratch

    if scratch.kill_seed_partial_detached(handle, keep_scratch=True) is False:
        raise RuntimeError("unsafe pgid")


def _reap(ctx: Any, handle: Any) -> None:
    """``ssh_node`` post-terminal hook — remove the killed run's dir."""
    _reap_scratch(ctx, handle, failed=True)


SPEC = JobTypeSpec(
    name=NAME,
    params_schema=_PARAMS_SCHEMA,
    compatible_executors=COMPATIBLE_EXECUTORS,
    requires=REQUIRES,
    description=DESCRIPTION,
    run=_run,
    dispatch=_dispatch,
    submit=_submit,
    poll=_poll,
    kill=_kill,
    reap=_reap,
)


def load() -> JobTypeSpec:
    return SPEC


__all__ = ["NAME", "SPEC", "load"]
