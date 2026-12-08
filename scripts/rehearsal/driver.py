"""Core plans and tasks, native job reads, ticks and outcome waits.

The Store supplies the scratch connection pool; Content reads its records
and jobapi reads native runs. ``plans.templates.mint_spec_build`` mints the build
task with its pre-land review exactly as ``create {"path": "todo/put", "mode": "plan",
"template": "spec-build", ...}`` does. Repository reads use plain git.
A tick is a
``plan_dispatch`` job the real worker claims through its ``job_inproc`` pass.
(An in-process ``run_pass`` was removed: it ran the engine in the harness's
own process with the operator's home and PATH and skipped the claim path.)

Readers return plain dicts and lists so a scenario's assertions read as
data.
"""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import procguard
from .safety import assert_scratch_dsn
from .worker import CORE_ENV
from .world import World

TERMINAL = ("succeeded", "failed", "cancelled")

if TYPE_CHECKING:
    from precis.jobapi import Run


def _job_meta(run: Run) -> dict[str, Any]:
    """Project native compute columns for the scenario assertions."""
    from precis import jobapi

    meta = jobapi.run_meta(run)
    if run.target_host is not None:
        meta["params"] = {**(run.params or {}), "target_node": run.target_host}
    if run.handle is not None:
        meta["compute_handle"] = run.handle
        meta["compute_handle_released"] = not run.handle_open
    return meta


class Timeout(AssertionError):
    """A wait ran out; the message says for what and what was seen last."""


@dataclass(frozen=True)
class Plan:
    """What ``mint_spec_build`` made."""

    root: int
    build: int
    review: int


def kill_record(
    record: dict[str, Any], run_dir: Path, sig: int = signal.SIGKILL
) -> int:
    """Signal the process group a session record names, only when the process
    table shows it belongs to this run (:mod:`.procguard`). Raises
    :class:`AssertionError` when the record has no usable group or the group
    is not this run's."""
    pgid = int(record.get("pgid") or 0)
    if pgid <= 1:
        raise AssertionError(
            f"session record has no process group: {record.get('_path')}"
        )
    if not procguard.signal_group(pgid, sig, run_dir):
        raise AssertionError(
            f"process group {pgid} of {record.get('_path')} is gone or does not "
            "belong to this run; nothing was signalled"
        )
    return pgid


class Driver:
    """One connection to the scratch database plus the world it rehearses."""

    def __init__(self, world: World, dsn: str) -> None:
        assert_scratch_dsn(dsn)
        os.environ.update(CORE_ENV)
        from precis.store import Store

        self.world = world
        self.dsn = dsn
        self.store = Store.connect(dsn)
        self._tick_n = 0
        self.events: list[str] = []

    # ── lanes ───────────────────────────────────────────────────────

    def configure_lanes(self, enabled: Mapping[str, int | None]) -> None:
        """Enable exactly the named ``llm_account`` lanes (``{name: cap}``,
        ``None`` keeps the seeded cap) and disable every other one."""
        with self.store.tx() as conn:
            conn.execute("UPDATE llm_account SET enabled = false")
            for name, cap in enabled.items():
                if cap is None:
                    conn.execute(
                        "UPDATE llm_account SET enabled = true WHERE name = %s", (name,)
                    )
                else:
                    conn.execute(
                        "UPDATE llm_account SET enabled = true, concurrency = %s WHERE name = %s",
                        (cap, name),
                    )

    # ── minting ─────────────────────────────────────────────────────

    def mint_build(self, name: str, *, lane: str | None = None) -> Plan:
        """A spec-build plan: root, build task and its pre-land reviewer.
        ``name`` only labels the spec address (``docs/rehearsal/<name>.md``)."""
        from precis.plans import templates

        mint = templates.mint_spec_build(
            self.store, section=f"docs/rehearsal/{name}.md~Probe", lane=lane
        )
        plan = Plan(
            root=mint.root_id, build=mint.ids["build"], review=mint.ids["review"]
        )
        self.note(
            f"minted plan td{plan.root}: build td{plan.build}, pre-land review td{plan.review}"
        )
        return plan

    # ── reads ───────────────────────────────────────────────────────

    def retire_plan(self, root: int) -> int:
        """Retire the plan's todo subtree, leaving runs to settle."""
        from precis.todocore import plan, read

        with self.store.pool.connection() as conn, conn.transaction():
            content = read.reader(conn)
            ids = [row.id for row in plan.members(content, root)]
            content.retire(ids)
            return len(ids) - 1

    def _q(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self.store.pool.connection() as conn:
            return [tuple(r) for r in conn.execute(sql, params).fetchall()]

    def meta(self, ref_id: int) -> dict[str, Any]:
        from precis.todocore import read

        with self.store.pool.connection() as conn:
            row = read.one(read.reader(conn), ref_id)
            return read.meta(row) if row is not None else {}

    def tags(self, ref_id: int) -> list[str]:
        from precis.todocore import read

        with self.store.pool.connection() as conn:
            row = read.one(read.reader(conn), ref_id)
            return list(row.tags) if row is not None else []

    def status(self, ref_id: int) -> str:
        from precis.todocore import read, status

        with self.store.pool.connection() as conn:
            row = read.one(read.reader(conn), ref_id)
            return (status.status(row) or "") if row is not None else ""

    def comments(self, ref_id: int) -> list[str]:
        from precis.todocore import comments, read

        with self.store.pool.connection() as conn:
            content = read.reader(conn)
            row = read.one(content, ref_id)
            if row is None:
                return []
            return [
                piece.text or ""
                for piece in comments.pieces(content, ref_id, f"{row.type}_comment")
            ]

    def job_events(self, job_id: int) -> list[tuple[str, str]]:
        """Job event names and payloads, oldest first."""
        from precis import jobapi

        with self.store.pool.connection() as conn:
            return [
                (event.event, json.dumps(event.payload))
                for event in jobapi.history(conn, [job_id])
            ]

    def job_state(self, job_id: int) -> tuple[str, dict[str, Any]]:
        """A run's status and metadata, separately from content ids."""
        from precis import jobapi

        with self.store.pool.connection() as conn:
            run = jobapi.get(conn, job_id)
            return (run.state, _job_meta(run)) if run else ("", {})

    def jobs(
        self, todo: int | None = None, job_type: str | None = None
    ) -> list[dict[str, Any]]:
        """Job rows (newest last): ``{id, type, status, meta, parent}``.
        ``todo`` selects jobs parented to that todo."""
        from precis import jobapi

        with self.store.pool.connection() as conn:
            return [
                {
                    "id": run.id,
                    "type": run.job_type,
                    "status": run.state,
                    "meta": _job_meta(run),
                    "parent": run.parent,
                }
                for run in jobapi.runs(
                    conn,
                    jobapi.Where(parent=todo, job_type=job_type),
                    order="oldest",
                    limit=10000,
                )
            ]

    def open_asks(self) -> list[int]:
        """Todos carrying an ask (``meta.ask``) that is not closed."""
        from precis.todocore import read, status

        found: list[int] = []
        offset = 0
        with self.store.pool.connection() as conn:
            content = read.reader(conn)
            while True:
                rows = content.find(types="todo", limit=1000, offset=offset)
                assert isinstance(rows, list)
                found.extend(
                    row.id
                    for row in rows
                    if isinstance(read.value(row, "ask"), dict)
                    and status.status(row) not in ("done", "won't-do", "auto-timeout")
                )
                if len(rows) < 1000:
                    return sorted(found)
                offset += len(rows)

    def advertised(self) -> set[str]:
        rows = self._q(
            "SELECT resource FROM resource_slots WHERE capacity > 0 AND host = %s",
            (self.host,),
        )
        return {str(r[0]) for r in rows}

    host = "rehearsal-host"

    def slot_holds(self, resources: tuple[str, ...]) -> list[dict[str, Any]]:
        """The ``resource_slot_holds`` rows of ``resources`` (oldest first):
        ``{id, holder, host, resource, units, acquired_at}``."""
        rows = self._q(
            "SELECT id, holder, host, resource, units, acquired_at "
            "FROM resource_slot_holds WHERE resource = ANY(%s) "
            "ORDER BY acquired_at, id",
            (list(resources),),
        )
        return [
            {
                "id": int(hold_id),
                "holder": str(h),
                "host": str(host),
                "resource": str(res),
                "units": int(units),
                "acquired_at": at,
            }
            for hold_id, h, host, res, units, at in rows
        ]

    def slot_rows(self, resources: tuple[str, ...]) -> list[dict[str, Any]]:
        """``resource_slots`` rows of ``resources``: ``{host, resource,
        capacity, free}``."""
        rows = self._q(
            "SELECT host, resource, capacity, free FROM resource_slots "
            "WHERE resource = ANY(%s) ORDER BY host, resource",
            (list(resources),),
        )
        return [
            {"host": str(h), "resource": str(r), "capacity": int(c), "free": int(f)}
            for h, r, c, f in rows
        ]

    # ── sessions (written by the shim) ──────────────────────────────

    def sessions(self, todo: int) -> list[dict[str, Any]]:
        """The shim's records for a todo, attempt order."""
        recs = []
        for p in sorted(
            self.world.sessions.glob(f"td{todo}-n*.json"),
            key=lambda p: int(p.stem.rsplit("-n", 1)[1]),
        ):
            try:
                data = json.loads(p.read_text(encoding="utf-8") or "{}")
            except ValueError:
                data = {}
            if data:
                data["_path"] = str(p)
                recs.append(data)
        return recs

    def kill_session(
        self, todo: int, attempt: int | None = None, sig: int = signal.SIGKILL
    ) -> int:
        """Signal the process group of a session (the newest one of ``todo``
        unless ``attempt`` is given); returns the group id. The group is the
        one the worker's launcher made, so the shim and everything it
        started (its commit and the hook it runs) die together."""
        recs = self.sessions(todo)
        if not recs:
            raise AssertionError(f"no session record for td{todo}")
        rec = recs[-1] if attempt is None else recs[attempt - 1]
        return kill_record(rec, self.world.run_dir, sig)

    def brief(self, todo: int, attempt: int) -> str:
        p = self.world.run_dir / "briefs" / f"td{todo}-n{attempt}.md"
        return p.read_text(encoding="utf-8") if p.is_file() else ""

    def write_script(
        self, todo: int, attempts: list[dict[str, Any]], *, repeat_last: bool = False
    ) -> Path:
        """Write the per-task session script (see ``shim.py``)."""
        self.world.scripts.mkdir(parents=True, exist_ok=True)
        path = self.world.scripts / f"td{todo}.json"
        path.write_text(
            json.dumps({"attempts": attempts, "repeat_last": repeat_last}, indent=1),
            encoding="utf-8",
        )
        return path

    # ── ticks and waits ─────────────────────────────────────────────

    def note(self, text: str) -> None:
        self.events.append(f"{time.strftime('%H:%M:%S')} {text}")

    def tick(self, *, timeout: float = 120.0) -> dict[str, Any]:
        """One wake pass, then one dispatcher pass. Returns ``{status, counts}``.

        The wake pass stands in for a deployed worker's wake thread, which
        ``--only`` cannot select (``worker.py``): it re-queues a parked job
        whose wake is due, such as a review that found its lane full and was
        pulled forward when the slot freed.
        """
        self._tick_n += 1
        from precis.workers._mint import mint_job_once
        from precis.workers.wake_runner import run_wake_pass

        run_wake_pass(self.store)

        key = f"rehearsal-tick-{int(time.time())}-{self._tick_n}"
        with self.store.tx() as conn:
            job_id, _ = mint_job_once(
                self.store,
                conn=conn,
                job_type="plan_dispatch",
                executor="job_inproc",
                title=f"plan_dispatch tick {self._tick_n} (rehearsal)",
                params={},
                idem_key=key,
            )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, meta = self.job_state(job_id)
            if st in TERMINAL:
                counts = meta.get("plan_dispatch") or {}
                if st != "succeeded":
                    raise RuntimeError(
                        f"plan_dispatch tick failed: {meta}; {self.job_events(job_id)}"
                    )
                return {"status": st, "counts": counts, "job": job_id}
            time.sleep(0.3)
        raise Timeout(
            f"plan_dispatch tick job {job_id} still {self.job_state(job_id)[0]!r} after {timeout:.0f}s"
        )

    def wait_until(
        self,
        predicate: Callable[[], Any],
        *,
        timeout: float,
        what: str,
        tick_every: float | None = 3.0,
        poll: float = 0.5,
        health: Callable[[], None] | None = None,
    ) -> Any:
        """Poll ``predicate`` until truthy (its value is returned), ticking
        the dispatcher every ``tick_every`` seconds (``None``: never).
        ``health`` runs each round and raises when the world is broken (the
        worker died). Raises :class:`Timeout` naming ``what``."""
        deadline = time.monotonic() + timeout
        last_tick = 0.0
        while True:
            if health is not None:
                health()
            val = predicate()
            if val:
                return val
            now = time.monotonic()
            if now > deadline:
                raise Timeout(f"timed out after {timeout:.0f}s waiting for {what}")
            if tick_every is not None and now - last_tick >= tick_every:
                self.tick()
                last_tick = time.monotonic()
                continue
            time.sleep(poll)

    def describe(self, *todos: int) -> str:
        """A failure message body: each todo's status and build_ref, its jobs
        and their newest event lines, the hub's attempt refs."""
        lines: list[str] = []
        for todo in todos:
            meta = self.meta(todo)
            lines.append(
                f"td{todo}: {self.status(todo)} tags={self.tags(todo)} "
                f"build_ref={(meta.get('build_ref') or {}).get('ref')} "
                f"pending_land={'yes' if meta.get('pending_land') else 'no'} "
                f"conflict={'yes' if meta.get('conflict') else 'no'}"
            )
            for job in self.jobs(todo):
                lines.append(f"  jo{job['id']} {job['type']} {job['status']}")
                for kind, text in self.job_events(job["id"])[-4:]:
                    lines.append(f"    [{kind or '-'}] {text[:240]}")
            lines.append(f"  hub refs: {sorted(self.hub_refs(todo))}")
        return "\n".join(lines)

    # ── world reads the assertions use ──────────────────────────────

    def hub_refs(self, todo: int) -> dict[str, str]:
        return self.world.hub_refs(f"refs/factory/build/{todo}/")

    def folders(self, todo: int) -> list[str]:
        return [
            p.name
            for p in self.world.attempt_folders()
            if p.name.startswith(f"slice-td{todo}-")
        ]

    def close(self) -> None:
        self.store.close()
