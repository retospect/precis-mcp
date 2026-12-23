"""``DispatchContext`` — what plugin job_types receive.

The executor (``claude_inproc._run_one`` today, ``coordinator``
later) builds one of these per claimed job and hands it to the
job_type's ``dispatch(ctx, spec)`` callable. The context wraps the
store handle and ref state plus a small set of helpers that
plugins use to:

- Set ``STATUS:`` tags (``ctx.set_status``).
- Append ``job_event`` / ``job_summary`` / arbitrary chunks
  (``ctx.append_chunk``).
- Record a terminal failure with a one-line reason
  (``ctx.record_failure``).
- Merge fields into ``refs.meta`` (``ctx.set_meta``).
- Re-check cooperative cancel mid-flight
  (``ctx.is_cancel_requested``).
- Queue results for a successful finish (``ctx.result``), or append
  their text immediately on the legacy layout.
- Borrow Content in a short transaction (``ctx.content()``) on ``job.run``.

Results wait for finish so the holder check and terminal transition share
their transaction. Content blocks own separate transactions, leaving no
connection checked out during the rest of the dispatch.

These wrap the corresponding ``claude_inproc`` module-private
helpers via closures so the executor remains the only place that
actually knows how a chunk gets written. Plugin job_types depend
on this dataclass interface, not on ``claude_inproc`` internals.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

    from mcp_dispatch_pg import Content
    from psycopg import Connection

    from precis.store.store import Store


@dataclass(frozen=True)
class DispatchContext:
    """Per-job dispatch context passed to plugin ``dispatch(ctx, spec)``.

    Built by the executor immediately after the cancel-poll, before
    invoking the job_type's dispatcher. All callables are
    closures over the executor's store handle + ref_id so the
    plugin doesn't have to thread those itself.
    """

    #: The Store handle. Plugins occasionally need to issue
    #: side-band queries (e.g. find a linked ref by relation) that
    #: don't fit the helpers below.
    store: Store
    #: The claimed job's ref_id.
    ref_id: int
    #: ``refs.title`` at claim time.
    title: str
    #: ``refs.meta`` at claim time (mutable copies inside the
    #: dispatcher are fine; the canonical row is the DB).
    meta: dict[str, Any]

    #: Replace the current ``STATUS:`` tag with ``STATUS:<value>``.
    set_status: Callable[[str], None]
    #: Append a chunk: ``append_chunk(kind, text)``. Kind is
    #: typically ``'job_event'`` (forensics) or ``'job_summary'``
    #: (the agent-readable account).
    append_chunk: Callable[[str, str], None]
    #: Merge keyword fields into ``refs.meta``:
    #: ``set_meta(wall_seconds=42, branch='foo')``.
    set_meta: Callable[..., None]
    #: Terminal-failure recorder. Writes a ``job_event`` reason
    #: chunk, transitions to ``STATUS:failed``, and (Slice-5)
    #: bubbles the failure to the parent todo. Optional
    #: ``failure_class=`` keyword (e.g. ``"infra"`` vs
    #: ``"non-convergence"``) stamps ``refs.meta.failure_class`` so a
    #: downstream harvest can tell "the executor died" apart from
    #: "the compute ran and genuinely failed"; optional ``open_tag=``
    #: keyword (parked-leaf-recovery, docs/backlog/
    #: parked-leaf-recovery.md) stamps an ``OPEN:<open_tag>`` tag on the
    #: job before it's marked failed — a plugin that classified a
    #: subprocess death (killed by signal / exited without its result
    #: file) passes ``open_tag="infra:child-killed"`` to get the same
    #: bounded auto-retry a lease-expiry orphan gets — see
    #: :func:`precis.workers.executors._common.record_failure`.
    record_failure: Callable[..., None]
    #: Cooperative cancel check. Returns ``True`` when a
    #: ``STATUS:cancel_requested`` tag has been added since the
    #: job was claimed. Plugins running multi-phase work should
    #: poll this between phases.
    is_cancel_requested: Callable[[], bool]
    #: Lease keepalive for jobs that outlive the lease window. Returns
    #: ``True`` when the lease was extended; ``False`` when another worker
    #: generation has reclaimed the job — the caller must stop WITHOUT a
    #: terminal status (the executor then skips its own finalize). Call
    #: between work items, at least once per lease interval. ``None`` on
    #: contexts built outside the executor (tests).
    renew_lease: Callable[[], bool] | None = None
    #: Window-pause parker (gr482938). ``defer(wake_at, note)`` parks the
    #: job as ``STATUS:waiting_time`` + ``meta.wake_when`` (``at_time``) —
    #: this lane's equivalent of a coordinator ``Yield``: the wake_runner
    #: re-queues it once ``wake_at`` passes (``None`` → the executor's
    #: default backoff). For a window-scoped LLM pause (quota taper,
    #: dollar cap, saturated local slot) that must re-run later — never
    #: ``record_failure``. Returns ``False`` past the park cap
    #: (:data:`precis.workers.executors._common.MAX_PAUSE_PARKS`) so the
    #: caller can still fail a never-lifting pause. ``None`` on contexts
    #: built outside the executor (tests).
    defer: Callable[[datetime | None, str], bool] | None = None

    #: Monotonic timestamp (``time.monotonic()``) after which the
    #: claiming pass is out of wall budget — stamped by the coordinator
    #: executor from ``PRECIS_COORDINATOR_PASS_BUDGET_S`` (gr549215).
    #: A cooperative dispatcher polls :meth:`budget_exhausted` between
    #: units and returns a short ``Yield`` with its checkpoint rather
    #: than holding the worker rotation for a whole multi-minute run.
    #: ``None`` = unbounded (contexts built outside the pass, e.g.
    #: tests).
    pass_deadline: float | None = None

    #: Executor-observed completion stamp in the current transaction.
    #: Reap hooks can use this when their own connection cannot yet see
    #: a poison-guard terminal write. Never inferred from claim-time meta.
    completion_stamped: bool = False

    #: A blocked native dead-holder takeover may observe/settle, never launch.
    #: The executor rechecks reserve and the claim's pause predicate each pass.
    watch_only: bool = False

    #: The host object of the job's kind (documents, catalogue, jobs or
    #: models), when the kind has one: what a job type calls instead of
    #: the store. Set by the service that builds the context; ``None``
    #: where there is none. The executors never read it.
    host: Any = None

    #: Queue a result for successful completion: ``result(type, *, title=None,
    #: text=None, data=None, under=None)``. Returns None in both layouts;
    #: legacy dispatches append the text-only ``job_result`` piece immediately.
    result: Callable[..., None] | None = None

    #: Open a short transaction with Content bound to the worker actor.
    #: No connection is held between blocks. Legacy dispatches receive None.
    content: Callable[[], AbstractContextManager[Content]] | None = None

    #: Arguments retained until a successful finish writes them atomically
    #: with the terminal transition. Failed and yielded dispatches discard them.
    pending_results: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def _require_current(self, conn: Connection) -> None:
        """Check the dispatch grant inside the transaction that will write."""
        from precis.workers import claim_holds, run_state

        if not run_state.current(conn, self.ref_id, claim_holds.captured(self.meta)):
            self.meta["_lease_lost"] = True
            raise RuntimeError("dispatch lost its claim")

    def _parent_record(self, conn: Connection) -> int:
        """A coordinator retry may have a run id distinct from its parent record."""
        from precis import jobapi

        self._require_current(conn)
        run = jobapi.get(conn, self.ref_id)
        if run is None or run.record is None or run.state != "running":
            raise RuntimeError("dispatch has no active parent record")
        return run.record

    def _check_parent(self, conn: Connection, parent: int) -> None:
        if self._parent_record(conn) != parent:
            raise RuntimeError("dispatch parent changed before child submission")

    def spawn_child(
        self,
        job_type: str,
        params: dict[str, Any],
        *,
        model: str | None = None,
        executor: str = "claude_inproc",
        idem_key: str | None = None,
    ) -> int:
        """Mint a child ``kind='job'`` parented on this job.

        The coordinator fan-out primitive (good-search design §Gaps 1):
        a campaign slice spawns triage / verify children under itself
        (under its record, riding the intent-vs-compute job lanes job-parent
        extension — the parent must therefore be a *coordinator* job or
        ``JobHandler.put`` rejects) and later observes their terminal
        status on resume. Routed through :meth:`JobHandler.put` so
        submit-time validation (job_type registry, executor
        compatibility, params schema) and ``idem_key`` dedupe stay in
        one place. Deliberately injects **no** ``auto_check`` onto
        anything and requires no link — the coordinator reads child
        status itself; children must not auto-close or bubble onto
        anybody's todo.

        ``model`` folds into ``params['model']`` (per-child model rides
        in params; ``put(model=…)`` is the retry-only surface). Returns
        the child job's ref id — the in-flight job's id when
        ``idem_key`` deduped onto an existing non-terminal submit.
        """
        # Local imports: the handler layer imports the executors
        # package for the registry constants, so a module-level
        # import here would be a cycle.
        from precis.dispatch import Hub
        from precis.handlers.job import JobHandler

        merged = dict(params)
        if model is not None:
            merged["model"] = model
        with self.store.pool.connection() as conn:
            parent = self._parent_record(conn)
        handler = JobHandler(hub=Hub(store=self.store), check_parent=self._check_parent)
        resp = handler.put(
            job_type=job_type,
            executor=executor,
            params=merged,
            parent_id=parent,
            idem_key=idem_key,
        )
        if resp.ref_id is None:  # pragma: no cover — put always reports the id
            raise RuntimeError(
                f'spawn_child: job create {{"path": "job/put"}} returned no ref_id: {resp.body!r}'
            )
        return resp.ref_id

    def cas_meta(self, key: str, expected: Any, new: Any) -> bool:
        """Compare-and-set ONE key of this job's meta (``expected`` ``None``
        = absent): :func:`precis.workers.executors._common.cas_meta` on a
        connection of its own, committed before it returns."""
        from precis.workers.executors._common import cas_meta

        with self.store.pool.connection() as conn:
            self._require_current(conn)
            return cas_meta(conn, self.ref_id, key, expected, new)

    def meta_now(self) -> dict[str, Any] | None:
        """This job's meta as committed now — the re-read after a
        :meth:`cas_meta` mismatch (``self.meta`` is the claim-time
        snapshot). ``None`` when the job row is gone."""
        from precis.workers.executors._common import meta_now

        with self.store.pool.connection() as conn:
            return meta_now(conn, self.ref_id)

    def budget_exhausted(self) -> bool:
        """True once the claiming pass's wall deadline has passed.

        Poll between units (a chunk, a review, a spawned step). On
        ``True`` the dispatcher should checkpoint and ``Yield`` with a
        near-immediate ``at_time`` wake — the wake_runner re-queues the
        job for the next rotation, which resumes it from the checkpoint.
        ``False`` when the context carries no deadline.
        """
        return self.pass_deadline is not None and time.monotonic() >= self.pass_deadline
