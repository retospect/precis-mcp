"""The runner classes of a template: one session, then the runner's checks."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from precis_load.pick import Pick, Wait, pick_offering

from precis import jobapi
from precis.flow import checks, engine, rules, transcript, tree, vendors
from precis.flow.brief import Todo, brief
from precis.flow.template import BLOCK, Step

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.flow.host import Host
    from precis.workers.executors._context import DispatchContext
    from precis.workers.job_types import JobTypeSpec

log = logging.getLogger(__name__)

REMOTE_ENV = "PRECIS_FLOW_REMOTE"
#: Longest a step waits for a usable offering before the chain ends blocked.
MAX_WAIT_S = 6 * 3600
#: Seconds between two lease renewals of a running session.
RENEW_S = 30.0
Q_RUNNER = "The runner could not do its part. Run the step again?"


class Stopped(Exception):
    """The session was stopped: the claim is gone or a cancel was asked."""


class RunnerError(RuntimeError):
    """The runner itself could not do its part."""


@dataclass(frozen=True, slots=True)
class Work:
    """Everything one attempt needs."""

    host: Host
    cmds: checks.Commands
    remote: str
    step: Step
    chain: rules.Chain
    todo: Todo
    pick: Pick
    run: int
    reclaims: int
    now: datetime
    tick: Callable[[], bool]
    ctx: DispatchContext | None = None


def _note(work: Work, writable: bool) -> str:
    """What this session starts from and how it runs the checks."""
    lines = [
        f"Step {work.step.label}, model class {work.pick.group}. The current "
        f"directory is a clone at commit {work.chain.head[:12]}."
    ]
    if not writable:
        return lines[0] + " It is read-only."
    pytest, ruff = " ".join(work.cmds.pytest), " ".join(work.cmds.ruff)
    lines += [
        f"Run tests with: {pytest} <paths>",
        f"Lint with: {ruff} check <files> and {ruff} format <files>",
        "Do not commit; the runner commits.",
    ]
    return "\n".join(lines)


def _summary(found: dict[str, Any]) -> str:
    return str(found.get("summary") or "")


def _test_files(host: Host, clone: Path, old: str, new: str) -> list[str]:
    """Test files that commit ``new`` has and that differ from ``old``."""
    out = tree.git(
        host, clone, "diff", "--name-only", "--diff-filter=AM", old, new, "--", "tests"
    )
    return [line for line in out.splitlines() if line.endswith(".py")]


def _paths(work: Work, clean: Path) -> list[str]:
    """The plan's test paths plus the test files the chain changed."""
    plan = work.chain.plan or {}
    changed = _test_files(work.host, clean, work.chain.base, "HEAD")
    return sorted({*(plan.get("test_paths") or ()), *changed})


class StepRunner:
    """One entry's behaviour. Subclasses are named by templates directly."""

    job_type: ClassVar[str]
    OUTCOMES: ClassVar[frozenset[str]] = frozenset({"OK", BLOCK})
    writable: ClassVar[bool] = False

    @staticmethod
    def carry(
        chain: rules.Chain, attempt: rules.Attempt, done: rules.Done
    ) -> rules.Chain:
        """The chain after this step's accepted outcome."""
        del attempt, done
        return chain

    @classmethod
    def vendors(cls, chain: rules.Chain) -> tuple[frozenset[str], str | None]:
        """The vendors this step must not use, and the only one it may."""
        del chain
        return frozenset(), None

    @classmethod
    def attempt(cls, work: Work) -> rules.Result:
        """One session on a fresh clone, then the runner's checks."""
        name = f"td{work.chain.td}-{work.step.label}"
        clone = tree.clone(work.host, work.remote, work.chain.head, name)
        try:
            return cls.work(work, clone)
        finally:
            work.host.remove(clone)

    @classmethod
    def work(cls, work: Work, clone: Path) -> rules.Result:
        raise NotImplementedError


class LlmStep(StepRunner):
    """A step whose work is one session of a vendor program."""

    @classmethod
    def ask(
        cls,
        work: Work,
        clone: Path,
        blocks: Sequence[tuple[str, str]] = (),
    ) -> dict[str, Any] | rules.Result:
        """The session's answer, or the result that ends the attempt early."""
        pick = work.pick
        argv = vendors.session_argv(
            pick.provider, pick.model, pick.effort, writable=cls.writable
        )
        prompt = brief(
            work.step, work.chain, work.todo, _note(work, cls.writable), blocks
        )
        # A worker brief includes viewerless comments. Only log the root.
        capture = transcript.start(work.ctx, pick, argv, lambda: work.todo.text)
        ran = work.host.confined(
            argv,
            cwd=clone,
            writable=cls.writable,
            timeout_s=work.step.timeout_s,
            stdin=prompt,
            tick=work.tick,
        )
        if ran.stopped == "tick":
            raise Stopped
        reply = (
            capture.reply(ran, work.now)
            if capture
            else vendors.read_reply(pick.provider, ran, work.now)
        )
        if reply.text is None:
            retry = reply.retry_at or work.now + timedelta(seconds=vendors.RETRY_S)
            return rules.VendorError(reply.error or "vendor error", retry.isoformat())
        found = vendors.answer(reply.text, cls.OUTCOMES)
        if found is None:
            return rules.Failed(
                "The reply must hold exactly one JSON object with an outcome of "
                f"{sorted(cls.OUTCOMES)}."
                + ("" if capture else f" It began: {reply.text[:300]}")
            )
        if found["outcome"] == BLOCK:
            summary = _summary(found) or "the step answered BLOCK"
            question = str(found.get("question") or summary)
            return rules.Done(BLOCK, summary, question=question)
        return found


class LlmReadOnlyStep(LlmStep):
    job_type = "llm_ro"


class PlanStep(LlmReadOnlyStep):
    """Simplify, then plan; the runner checks that every point is covered."""

    @staticmethod
    def carry(
        chain: rules.Chain, attempt: rules.Attempt, done: rules.Done
    ) -> rules.Chain:
        del attempt
        return replace(chain, plan=done.receipt["plan"])

    @classmethod
    def work(cls, work: Work, clone: Path) -> rules.Result:
        found = cls.ask(work, clone)
        if not isinstance(found, dict):
            return found
        plan = found.get("plan")
        problem = checks.plan_problem(work.todo.text, plan)
        if problem is not None:
            return rules.Failed(f"The plan was refused: {problem}")
        receipt = {"step": work.step.label, "plan": plan}
        return rules.Done("OK", _summary(found), receipt)


class CodeReviewStep(LlmReadOnlyStep):
    """Another vendor than the writer judges the commit."""

    OUTCOMES = frozenset({"LAND", "FIX", BLOCK})

    @staticmethod
    def carry(
        chain: rules.Chain, attempt: rules.Attempt, done: rules.Done
    ) -> rules.Chain:
        del attempt
        if done.outcome != "FIX":
            return chain
        return replace(chain, findings=tuple(done.receipt["findings"]))

    @classmethod
    def vendors(cls, chain: rules.Chain) -> tuple[frozenset[str], str | None]:
        writer = chain.writer_vendor
        return (frozenset({writer}) if writer else frozenset()), None

    @classmethod
    def work(cls, work: Work, clone: Path) -> rules.Result:
        chain, host = work.chain, work.host
        blocks = [
            (
                "Diff since the chain's base",
                tree.diff(host, clone, chain.base, chain.head),
            )
        ]
        if chain.tests_commit:
            tests = tree.diff(host, clone, chain.tests_commit, chain.head, ["tests"])
            blocks.append(("Diff of tests/ since the test step", tests or "(none)"))
        found = cls.ask(work, clone, blocks)
        if not isinstance(found, dict):
            return found
        receipt: dict[str, Any] = {
            "step": work.step.label,
            "commit": chain.head,
            "ref": (chain.receipt or {}).get("ref"),
        }
        if found["outcome"] == "FIX":
            listed = found.get("findings")
            findings = [str(f) for f in listed or () if str(f).strip()]
            if not isinstance(listed, list) or not findings:
                return rules.Failed("FIX needs findings: file:line and the defect.")
            receipt["findings"] = findings
        return rules.Done(found["outcome"], _summary(found), receipt)


class LlmCodeStep(LlmStep):
    """A session that changes files; the runner commits, checks and pushes."""

    job_type = "llm_code"
    writable = True
    #: The scope rule of ``checks.scope``.
    kind: ClassVar[str]

    @classmethod
    def before(cls, work: Work, clone: Path) -> Any:
        """Facts the checks need from before the session."""
        del work, clone

    @classmethod
    def judge(
        cls,
        work: Work,
        clean: Path,
        changes: Sequence[tree.Change],
        found: dict[str, Any],
        before: Any,
    ) -> checks.Checked:
        raise NotImplementedError

    @classmethod
    def work(cls, work: Work, clone: Path) -> rules.Result:
        chain, host, label = work.chain, work.host, work.step.label
        before = cls.before(work, clone)
        found = cls.ask(work, clone)
        if not isinstance(found, dict):
            return found
        changes = tree.stage(host, clone, chain.head)
        plan_files = (chain.plan or {}).get("files") or ()
        scope = checks.scope(cls.kind, changes, plan_files)
        if not scope.ok:
            return rules.Failed(scope.report, scope.scope_breach)
        message = f"td{chain.td} step {label} ({work.pick.key})"
        commit = tree.commit(host, clone, message)
        clean = tree.clone(host, str(clone), commit, f"td{chain.td}-{label}-check")
        try:
            checked = cls.judge(work, clean, changes, found, before)
        finally:
            host.remove(clean)
        if not checked.verdict.ok:
            return rules.Failed(checked.verdict.report, checked.verdict.scope_breach)
        ref = f"refs/cand/{work.run}/{work.reclaims}"
        tree.push(host, clone, work.remote, commit, ref)
        receipt = {
            "step": label,
            "commit": commit,
            "ref": ref,
            "started_from": chain.head,
            "files": [change.path for change in changes],
            **checked.facts,
        }
        return rules.Done("OK", _summary(found), receipt)


class WriteTestsStep(LlmCodeStep):
    """A separate session writes the failing tests."""

    kind = "tests"

    @staticmethod
    def carry(
        chain: rules.Chain, attempt: rules.Attempt, done: rules.Done
    ) -> rules.Chain:
        del attempt
        commit = done.receipt["commit"]
        return replace(chain, tests_commit=commit, head=commit)

    @classmethod
    def before(cls, work: Work, clone: Path) -> frozenset[str]:
        paths = (work.chain.plan or {}).get("test_paths") or ()
        return checks.collect_ids(work.host, clone, work.cmds, list(paths))

    @classmethod
    def judge(
        cls,
        work: Work,
        clean: Path,
        changes: Sequence[tree.Change],
        found: dict[str, Any],
        before: Any,
    ) -> checks.Checked:
        del found
        return checks.judge_tests(
            work.host,
            clean,
            work.cmds,
            paths=_paths(work, clean),
            old_ids=before,
            changes=changes,
        )


class CodeStep(LlmCodeStep):
    """Writes the change; a test of the test step changes only by name."""

    kind = "code"

    @staticmethod
    def carry(
        chain: rules.Chain, attempt: rules.Attempt, done: rules.Done
    ) -> rules.Chain:
        return replace(
            chain,
            head=done.receipt["commit"],
            writer_vendor=chain.writer_vendor or attempt.vendor,
            named=dict(done.receipt.get("named") or {}),
        )

    @classmethod
    def judge(
        cls,
        work: Work,
        clean: Path,
        changes: Sequence[tree.Change],
        found: dict[str, Any],
        before: Any,
    ) -> checks.Checked:
        del before
        chain = work.chain
        named = dict(chain.named)
        for entry in found.get("test_changes") or ():
            if isinstance(entry, dict) and entry.get("file"):
                named[str(entry["file"])] = str(entry.get("why") or "")
        written = (
            _test_files(work.host, clean, chain.base, chain.tests_commit)
            if chain.tests_commit
            else []
        )
        checked = checks.judge_code(
            work.host,
            clean,
            work.cmds,
            paths=_paths(work, clean),
            changes=changes,
            tests_commit=chain.tests_commit,
            tests_files=written,
            named=named,
        )
        kept = checked.facts.get("tests_of_step_200") or {}
        differing = {entry["file"] for entry in kept.get("changed") or ()}
        still = {file: why for file, why in named.items() if file in differing}
        return checks.Checked(checked.verdict, {**checked.facts, "named": still})


class FixStep(CodeStep):
    """The writer's vendor repairs the findings of a review."""

    kind = "fix"

    @classmethod
    def vendors(cls, chain: rules.Chain) -> tuple[frozenset[str], str | None]:
        return frozenset(), chain.writer_vendor


def _todo(conn: Connection[Any], td: int) -> Todo:
    from precis.todocore import comments
    from precis.todocore import read as todo_read

    content = todo_read.reader(conn)
    row = todo_read.one(content, td)
    if row is None:
        raise RunnerError(f"todo {td} is missing")
    pieces = comments.pieces(content, td, "todo_comment")
    return Todo(td, row.text or "", tuple(piece.text or "" for piece in pieces))


def _host() -> Host:
    from precis.flow.confine import BwrapHost
    from precis.utils import run_as

    account = run_as.run_as_account()
    if account is None:
        raise RunnerError(f"{run_as.RUN_AS_ENV} names no account for the sessions")
    return BwrapHost(account)


def _commands() -> checks.Commands:
    """The repository's check commands; one place to replace them in a test."""
    return checks.Commands()


def _remote() -> str:
    remote = os.environ.get(REMOTE_ENV, "").strip()
    if not remote:
        raise RunnerError(f"{REMOTE_ENV} names no repository")
    return remote


def _tick(ctx: DispatchContext) -> Callable[[], bool]:
    """Renew the lease now and then; False once the step must stop."""
    last = time.monotonic()

    def alive() -> bool:
        nonlocal last
        if time.monotonic() - last < RENEW_S:
            return True
        last = time.monotonic()
        if ctx.renew_lease is not None and not ctx.renew_lease():
            return False
        return not ctx.is_cancel_requested()

    return alive


def _move(ctx: DispatchContext, spec: JobTypeSpec) -> tuple[rules.Move, str | None]:
    """Run the step and return its move, with the runner error if one ended it."""
    from precis.flow.coding import TEMPLATES
    from precis.load import overlay_store
    from precis.utils.llm.accounts import list_pools

    store, run, now = ctx.store, ctx.ref_id, datetime.now(UTC)
    with store.pool.connection() as conn:
        label, chain = engine.read(conn, run)
        row = jobapi.get(conn, run)
        todo = _todo(conn, chain.td)
        overlay = overlay_store.read_overlay(conn)
    steps = TEMPLATES[chain.flow]
    step = steps[label]
    if step.runner.job_type != spec.name or row is None:
        raise RunnerError(f"step {label} does not run as {spec.name}")
    try:
        host = _host()
        exclude, only = step.runner.vendors(chain)
        picked = pick_offering(
            overlay,
            list_pools(store),
            now,
            classes=step.classes,
            floor=chain.floor,
            providers=vendors.installed(host),
            exclude_vendors=exclude,
            only_vendor=only,
            set_aside=chain.set_aside,
        )
        if isinstance(picked, Wait):
            since = datetime.fromisoformat(chain.wait_since or now.isoformat())
            if (now - since).total_seconds() < MAX_WAIT_S:
                raise _Waiting(chain, picked.until, now)
            reason = "no usable offering in time"
            return rules.blocked(label, chain, reason, rules.Q_WAIT), None
        attempt = rules.Attempt(picked.group, picked.key, picked.vendor, picked.model)
        work = Work(
            host=host,
            cmds=_commands(),
            remote=_remote(),
            step=step,
            chain=chain,
            todo=todo,
            pick=picked,
            run=run,
            reclaims=row.reclaims,
            now=now,
            tick=_tick(ctx),
            ctx=ctx,
        )
        result = step.runner.attempt(work)
    except Stopped:
        return rules.blocked(label, chain, "stopped", engine.Q_CANCEL), None
    except (RunnerError, tree.GitError, OSError) as exc:
        reason = f"runner error: {exc}"
        return rules.blocked(label, chain, reason, Q_RUNNER), str(exc)
    return rules.decide(steps, label, chain, attempt, result), None


class _Waiting(Exception):
    """No usable offering now: the row goes back to the queue with a due time."""

    def __init__(self, chain: rules.Chain, until: datetime, now: datetime) -> None:
        super().__init__("waiting for an offering")
        self.chain, self.until, self.now = chain, until, now


def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
    """The in-process entry of both job types: one step, one move."""
    from precis.flow.coding import TEMPLATES
    from precis.workers import claim_holds

    store, run = ctx.store, ctx.ref_id
    grant = claim_holds.captured(ctx.meta)
    try:
        try:
            move, error = _move(ctx, spec)
        except _Waiting as waiting:
            engine.wait(store, run, grant, waiting.chain, waiting.until, waiting.now)
            return
        job_type = None
        if move.kind in ("next", "again") and move.label is not None:
            job_type = TEMPLATES[move.chain.flow][move.label].runner.job_type
        engine.write(store, run, grant, move, job_type, error=error)
    except engine.LostClaim:
        log.warning("flow: run %d is no longer held; nothing was written", run)
