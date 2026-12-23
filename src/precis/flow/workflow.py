"""Post-pilot flows. One lazy row per step and one transaction per transition."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from precis import jobapi, jobrun
from precis.errors import PrecisError
from precis.flow import engine, steps, tree, vendors, verification
from precis.flow.archetypes import BUDGET, TEMPLATES, Step
from precis.flow.execution import IO, _commit
from precis.flow.runners import ComputeStep, Inputs, Json, Outcome, blocked
from precis.flow.template import END_BLOCKED, END_DONE
from precis.todocore import read, write
from precis.utils.llm.accounts import list_pools
from precis.utils.secret_scan import mask_secrets
from precis.workers import claim_holds, run_state, state_runs

log = logging.getLogger(__name__)
MAX_RECLAIMS = 3
VERSION = 2


def put(conn: Any, td: int, flow: str, step: Step, data: Json) -> tuple[int, bool]:
    return jobrun.put(
        conn,
        step.runner_cls.job_type,
        step.runner_cls.executor,
        jobapi.WORKER_ACTOR,
        params={"flow": flow, "pc": str(step.label)},
        parent=td,
        thing=False,
        idem_key="flow:garden" if flow == "memory_garden" else engine.key(td),
        prio=8 if step.work_class == "background" else 5,
        data={
            **data,
            "workflow_version": VERSION,
            "footprint_req": dict(engine.FOOTPRINT),
        },
    )


def start(conn: Any, td: int, flow: str, **options: Any) -> int:
    if flow not in TEMPLATES:
        raise ValueError("Unknown template")
    if not read.one(read.reader(conn), td):
        raise ValueError("Choose a live todo")
    if flow not in ("triage", "coding"):
        _dispatchable(conn, td)
    run, created = queue(conn, td, flow, options)
    if not created:
        raise ValueError(f"td{td} has a live step: {run}")
    return run


def queue(conn: Any, td: int, flow: str, options: Json) -> tuple[int, bool]:
    if flow in {"coding", "code_review"}:
        _commit(options.get("base"))
    if flow == "code_review":
        _commit(options.get("candidate"))
    if flow == "memory_garden":
        notes = options.get("notes")
        if (
            not isinstance(notes, list)
            or not 1 <= len(notes) <= 10
            or not all(
                isinstance(n, dict)
                and type(n.get("id")) is int
                and n["id"] > 0
                and isinstance(n.get("expect"), str)
                and len(n["expect"]) == 64
                for n in notes
            )
            or len({n["id"] for n in notes}) != len(notes)
        ):
            raise ValueError("Choose one to ten distinct memory revisions")
    if flow == "sim" and not options.get("simulation"):
        raise ValueError("Choose an installed simulation")
    if flow == "paper_read" and not options.get("paper"):
        raise ValueError("Choose an extracted paper")
    data = {
        "prev": {"sha": options.get("candidate")} if flow == "code_review" else None,
        "options": options,
        "visits": {"100": 1},
        "budget_left": BUDGET,
        "first_queued_at": datetime.now(UTC).isoformat(),
    }
    return put(conn, td, flow, TEMPLATES[flow][100], data)


def _dispatchable(conn: Any, td: int) -> None:
    from precis.content.daily import require_dispatchable

    require_dispatchable(conn, td)


def locked(
    conn: Any, run: int, grant: jobrun.Claim, previous: jobrun.Run | None = None
) -> jobrun.Run:
    row = jobrun.hold(conn, run)
    if (
        row is None
        or row.state not in {"running", "cancel_requested"}
        or row.parent is None
        or not jobrun.owns(conn, run, grant)
    ):
        raise engine.LostClaim(f"No live claim for {run}")
    if previous and (row.claimed_by, row.claimed_at, row.reclaims) != (
        previous.claimed_by,
        previous.claimed_at,
        previous.reclaims,
    ):
        raise engine.LostClaim("The step has been reclaimed")
    return row


def advance(
    step: Step, flow: str, data: Json, outcome: Outcome
) -> tuple[str | int, Json]:
    """Only trusted receipts cross the boundary. A queued step counts as a visit."""
    target = step.next[outcome.key]
    visits = dict(data["visits"])
    budget = data["budget_left"] - 1
    if isinstance(target, int):
        visits[str(target)] = visits.get(str(target), 0) + 1
        if budget <= 0 or visits[str(target)] > TEMPLATES[flow][target].max_visits:
            target = END_BLOCKED
    prev = {**outcome.receipt, "outcome": outcome.key, "summary": outcome.summary}
    if flow == "paper_read":
        passages = (data.get("prev") or {}).get("passages")
        if passages:
            prev["passages"] = passages
    return target, {
        "prev": prev,
        "options": data["options"],
        "visits": visits,
        "budget_left": budget,
        "first_queued_at": data["first_queued_at"],
    }


def _terminal(
    conn: Any, td: int, flow: str, summary: str, done: bool, *, noise: bool = False
) -> None:
    content = read.reader(conn)
    status = "done" if done else "blocked"
    write.append_comment(content, td, f"{flow} {status}. {summary}")
    if not (done and (noise or flow == "triage")):
        write.put_status(content, td, status, connection=conn, event=False)
        if done:
            from precis.content import side

            side.event(conn, td, "status:done", {}, actor=jobapi.WORKER_ACTOR)


def cancel_queued(conn: Any, run: int) -> None:
    row = jobrun.hold(conn, run)
    if (
        row is None
        or row.state not in {"queued", "yielded"}
        or not row.parent
        or (row.data or {}).get("workflow_version") != VERSION
    ):
        raise ValueError("Choose a queued workflow")
    if state_runs.cancel(conn, run) != "cancelled":
        raise engine.LostClaim("Cancellation declined")
    if row.params["flow"] == "memory_garden":
        jobrun.event(
            conn,
            run,
            engine.EVENT,
            jobapi.WORKER_ACTOR,
            {"run": run, "outcome": "cancelled"},
            record=row.parent,
        )
        return
    _terminal(
        conn, row.parent, row.params["flow"], "Cancelled before execution.", False
    )


def finish(
    conn: Any,
    row: jobrun.Run,
    grant: jobrun.Claim,
    step: Step,
    outcome: Outcome,
    *,
    failure: bool = False,
) -> str | int:
    live = locked(conn, row.id, grant, row)
    td = live.parent
    assert td is not None
    flow = live.params["flow"]
    cancelled = live.state == "cancel_requested"
    if cancelled:
        outcome = blocked("Cancelled by request.")
    if (
        step.skill_or_fn == "gripe-triage"
        and outcome.key in ("OK", "NOISE")
        and not failure
        and outcome.receipt.get("triage_snapshot")
    ):
        from precis.content.daily import complete_triage

        try:
            complete_triage(
                conn,
                td,
                outcome.key,
                mask_secrets(outcome.summary) or "",
                outcome.receipt,
            )
        except PrecisError:
            outcome = blocked(
                "Triage could not confirm the original report, anchor or target plan."
            )
    target, data = advance(step, flow, live.data, outcome)
    summary = mask_secrets(outcome.summary) or "No summary"
    if (
        target == END_BLOCKED
        and outcome.key != "BLOCK"
        and isinstance(step.next[outcome.key], int)
    ):
        summary = "Visit or session limit reached. " + summary
    if flow == "memory_garden" and not cancelled and not failure:
        from precis.flow import garden

        if target == END_DONE and step.label == 300 and outcome.key == "OK":
            verdict = live.data["prev"]
            if verdict.get("outcome") != "OK":
                raise ValueError("Missing affirmative garden verification")
            garden.apply(conn, live.data["options"]["notes"], verdict, verdict)
        elif outcome.key == "BLOCK":
            garden.apply(conn, live.data["options"]["notes"], {}, {"outcome": "BLOCK"})
    if not jobrun.data_put(
        conn, row.id, {"receipt": outcome.receipt, "outcome": outcome.key}
    ):
        raise engine.LostClaim("Step data refused")
    state = "cancelled" if cancelled else "failed" if failure else "succeeded"
    if not state_runs.finish(
        conn, row.id, grant, state, summary=summary, error=summary if failure else None
    ):
        raise engine.LostClaim("Step finish refused")
    jobrun.event(
        conn,
        row.id,
        engine.EVENT,
        jobapi.WORKER_ACTOR,
        {
            "step": step.label,
            "flow": flow,
            "outcome": outcome.key,
            "target": target,
            "summary": summary,
            "run": row.id,
            "sha": outcome.receipt.get("sha"),
            "target_plan": outcome.receipt.get("target_plan"),
            "code_anchor": outcome.receipt.get("code_anchor"),
            "offering": live.data.get("offering_key"),
        },
        record=td,
    )
    if isinstance(target, int):
        _, created = put(conn, td, flow, TEMPLATES[flow][target], data)
        if not created:
            raise RuntimeError("The workflow successor was not created")
    elif flow != "memory_garden" and not (
        step.skill_or_fn == "gripe-triage" and target == END_DONE
    ):
        _terminal(
            conn, td, flow, summary, target == END_DONE, noise=outcome.key == "NOISE"
        )
    return target


def defer(
    conn: Any,
    row: jobrun.Run,
    grant: jobrun.Claim,
    step: Step,
    until: datetime,
    offering: str | None,
    adapter: str | None = None,
) -> bool:
    live = locked(conn, row.id, grant, row)
    now = datetime.now(UTC)
    first = datetime.fromisoformat(live.data.get("wait_since") or now.isoformat())
    limit = timedelta(seconds=300 if step.work_class == "interactive" else 21600)
    if live.state == "cancel_requested" or now - first >= limit:
        return False
    aside = dict(live.data.get("set_aside", {}))
    if offering:
        aside[offering] = until.isoformat()
    patch = {
        "set_aside": aside,
        "wait_since": first.isoformat(),
        "flow_account": None,
        "flow_adapter": adapter,
    }
    wake = min(now + timedelta(minutes=15), max(until, now + timedelta(minutes=1)))
    if not jobrun.data_put(conn, row.id, patch) or not state_runs.give_back(
        conn, row.id, grant, due_at=wake
    ):
        raise engine.LostClaim("Step deferral refused")
    return True


def _attempt(io: IO, grant: jobrun.Claim) -> Outcome:
    row, step, store = io.row, io.step, io.ctx.store
    runner = step.runner_cls
    inputs = runner.pre(
        Inputs(step.skill_or_fn, row.data["prev"] or {}, row.data["options"])
    )
    if isinstance(inputs, Outcome):
        return inputs
    if row.params["flow"] == "triage" and io.snapshot is None:
        return Outcome("NOISE", "Already moved out of quarantine.")
    if step.skill_or_fn != "gripe-triage" and row.params["flow"] != "memory_garden":
        with store.tx() as conn:
            _dispatchable(conn, row.parent)
    if not issubclass(runner, ComputeStep):
        io.host = steps._host()
        providers = vendors.installed(io.host)
        pools = list_pools(store)
        with store.tx() as conn:
            live = locked(conn, row.id, grant, row)
            if live.state != "running":
                return blocked("Cancelled before execution.")
            io.pick = verification.choose(
                conn,
                pools,
                providers,
                inputs.exclude_vendors,
                tiers=step.ladder(row.data["visits"][str(step.label)]),
                work_class=step.work_class,
                run=row.id,
                aside=row.data.get("set_aside"),
            )
            io.context, io.meta = verification.notes(conn, io.pick)
            if io.snapshot:
                io.meta["triage_snapshot"] = io.snapshot
            if not jobrun.data_put(conn, row.id, io.meta):
                raise engine.LostClaim("Provenance update refused")
    facts = runner.run(inputs, io)
    io.left()
    outcome = runner.post(inputs, facts)
    return Outcome(
        outcome.key,
        outcome.summary,
        {**outcome.receipt, "outcome": outcome.key, "summary": outcome.summary},
    )


def dispatch(ctx: Any, spec: Any) -> None:
    store = ctx.store
    grant = run_state.proof(claim_holds.captured(ctx.meta))
    try:
        with store.tx() as conn:
            row = locked(conn, ctx.ref_id, grant)
            step = TEMPLATES[row.params["flow"]][int(row.params["pc"])]
            if step.runner_cls.job_type != spec.name:
                raise ValueError("Step and job type disagree")
            assert row.parent is not None
            snapshot = None
            if step.skill_or_fn == "gripe-triage":
                from precis.content.daily import quarantine_root, triage_snapshot

                if quarantine_root(conn, row.parent) is not None:
                    snapshot = triage_snapshot(conn, row.parent)
            if row.params["flow"] == "memory_garden":
                subject = task_text = "Check the listed memory revisions."
            else:
                todo = steps._todo(conn, row.parent)
                task_text = todo.text
                subject = "\n".join([f"td{row.parent}", todo.text, *todo.comments])
        io = IO(
            ctx,
            row,
            step,
            time.monotonic() + step.timeout_s,
            subject,
            snapshot=snapshot,
            task_text=task_text,
        )
        failed = False
        if row.reclaims >= MAX_RECLAIMS:
            failed = True
            outcome = blocked("Reclaim limit reached.")
        elif row.state == "cancel_requested":
            outcome = blocked("Cancelled before execution.")
        else:
            try:
                outcome = _attempt(io, grant)
            except verification.Deferred as wait:
                with store.tx() as conn:
                    if defer(
                        conn,
                        row,
                        grant,
                        step,
                        wait.until,
                        io.pick.key if io.pick else None,
                        wait.adapter,
                    ):
                        return
                outcome = blocked(
                    f"Offering wait expired. Earliest retry {wait.until.isoformat()}"
                )
            except (
                PrecisError,
                ValueError,
                KeyError,
                TypeError,
                OSError,
                tree.GitError,
                steps.RunnerError,
            ) as exc:
                failed = True
                outcome = blocked(
                    f"Step failed ({type(exc).__name__}). Check the step inputs and worker configuration."
                )
        with store.tx() as conn:
            target = finish(conn, row, grant, step, outcome, failure=failed)
        if target == END_BLOCKED:
            from precis.alerts import _notify_open

            _notify_open(
                store,
                "flow",
                str(row.id),
                f"td{row.parent} blocked",
                mask_secrets(outcome.summary) or "",
            )
    except engine.LostClaim:
        log.warning("Lost grant for workflow %s", ctx.ref_id)
