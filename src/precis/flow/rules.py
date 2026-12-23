"""How a chain moves: the pure rules of failure, escalation and bounds.

No I/O. A step runner reports what one attempt gave; ``decide`` answers with
the one move that the queue then writes in a single transaction.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from precis.flow.template import BLOCK, END_BLOCKED, END_DONE, Template

#: Sessions one start may use, vendor errors in a row, attempts at the top class.
MAX_SESSIONS = 20
MAX_VENDOR_ERRORS = 3
TOP_TRIES = 2

STATE_MARK = "flow-state: "

Q_FAILED = "The step failed its checks at every class. What should change?"
Q_VENDOR = "The vendor program failed three times in a row. Run the step again?"
Q_SESSIONS = "The chain used its sessions. Continue from this step?"
Q_VISITS = "The step gave its last allowed answer. Continue, or change the plan?"
Q_WAIT = "No model of the needed class became usable in time. Run the step again?"


@dataclass(frozen=True, slots=True)
class Chain:
    """Everything a queued step needs; it travels in the row's ``data``."""

    td: int
    flow: str
    #: The commit the chain started from, and the one the next step starts from.
    base: str
    head: str
    plan: Mapping[str, Any] | None = None
    #: The commit of the test step.
    tests_commit: str | None = None
    #: The vendor of the first code commit that passed; it writes every fix.
    writer_vendor: str | None = None
    #: Test file of the test step to the reason a later step changed it.
    named: Mapping[str, str] = field(default_factory=dict)
    findings: tuple[str, ...] = ()
    #: The runner's receipt of the previous step.
    receipt: Mapping[str, Any] | None = None
    sessions: int = 0
    visits: Mapping[str, int] = field(default_factory=dict)
    # The step now queued.
    floor: int = 0
    top_tries: int = 0
    vendor_errors: int = 0
    #: The runner's report of the failed previous attempt.
    report: str | None = None
    #: Offering key to the ISO time until which it is set aside.
    set_aside: Mapping[str, str] = field(default_factory=dict)
    first_queued_at: str | None = None
    wait_since: str | None = None

    def carried(self) -> dict[str, Any]:
        """The part that survives a block and a resume."""
        return {
            "base": self.base,
            "head": self.head,
            "plan": self.plan,
            "tests_commit": self.tests_commit,
            "writer_vendor": self.writer_vendor,
            "named": dict(self.named),
            "findings": list(self.findings),
        }

    def to_data(self) -> dict[str, Any]:
        return {
            "prev": self.receipt,
            "visits": dict(self.visits),
            "budget_left": MAX_SESSIONS - self.sessions,
            "first_queued_at": self.first_queued_at,
            "chain": self.carried(),
            "attempt": {
                "floor": self.floor,
                "top_tries": self.top_tries,
                "vendor_errors": self.vendor_errors,
                "report": self.report,
                "set_aside": dict(self.set_aside),
                "wait_since": self.wait_since,
            },
        }

    @classmethod
    def from_data(cls, td: int, flow: str, data: Mapping[str, Any]) -> Chain:
        kept, attempt = data["chain"], data.get("attempt") or {}
        return cls(
            td=td,
            flow=flow,
            base=kept["base"],
            head=kept["head"],
            plan=kept.get("plan"),
            tests_commit=kept.get("tests_commit"),
            writer_vendor=kept.get("writer_vendor"),
            named=dict(kept.get("named") or {}),
            findings=tuple(kept.get("findings") or ()),
            receipt=data.get("prev"),
            sessions=MAX_SESSIONS - int(data.get("budget_left", MAX_SESSIONS)),
            visits=dict(data.get("visits") or {}),
            floor=int(attempt.get("floor", 0)),
            top_tries=int(attempt.get("top_tries", 0)),
            vendor_errors=int(attempt.get("vendor_errors", 0)),
            report=attempt.get("report"),
            set_aside=dict(attempt.get("set_aside") or {}),
            first_queued_at=data.get("first_queued_at"),
            wait_since=attempt.get("wait_since"),
        )

    def state(self, owed: str) -> dict[str, Any]:
        """What the blocked comment carries, so that a resume needs no job row."""
        return {"flow": self.flow, "step": owed, **self.carried()}

    @classmethod
    def from_state(cls, td: int, state: Mapping[str, Any], now: str) -> Chain:
        """A resumed chain: counts and floors start fresh, the writer stays."""
        data = {"chain": state, "first_queued_at": now}
        return cls.from_data(td, state["flow"], data)


def start(td: int, flow: str, base: str, now: str) -> Chain:
    return Chain(td=td, flow=flow, base=base, head=base, first_queued_at=now)


@dataclass(frozen=True, slots=True)
class Attempt:
    """The offering one session ran on."""

    group: str
    offering: str
    vendor: str
    model: str


@dataclass(frozen=True, slots=True)
class Done:
    """The reply was the required answer and every runner check passed."""

    outcome: str
    summary: str
    #: Facts the runner established: commit, ref, check output, plan, findings.
    receipt: Mapping[str, Any] = field(default_factory=dict)
    #: BLOCK only: the model's one question.
    question: str = ""


@dataclass(frozen=True, slots=True)
class Failed:
    """A failed runner check, or a reply that is not the required answer."""

    report: str
    #: A change outside the allowed files.
    scope_breach: bool = False


@dataclass(frozen=True, slots=True)
class VendorError:
    """Crash, 429 or timeout of the vendor program: no fault of the model."""

    detail: str
    #: ISO time until which the offering is set aside.
    retry_at: str


Result = Done | Failed | VendorError


@dataclass(frozen=True, slots=True)
class Move:
    kind: Literal["next", "again", "done", "blocked"]
    #: The step to queue (next, again) or the step owed (blocked).
    label: str | None
    chain: Chain
    #: The attempt's event on the todo.
    event: Mapping[str, Any]
    summary: str
    reason: str = ""
    question: str = ""


def blocked(
    owed: str,
    chain: Chain,
    reason: str,
    question: str,
    event: Mapping[str, Any] | None = None,
) -> Move:
    return Move(
        kind="blocked",
        label=owed,
        chain=chain,
        event=dict(event or {"step": owed, "failure": reason}),
        summary=reason,
        reason=reason,
        question=question,
    )


def _queue(
    kind: Literal["next", "again"],
    label: str,
    chain: Chain,
    event: Mapping[str, Any],
    summary: str,
) -> Move:
    if chain.sessions >= MAX_SESSIONS:
        reason = f"{MAX_SESSIONS} sessions used"
        return blocked(label, chain, reason, Q_SESSIONS, event)
    return Move(kind=kind, label=label, chain=chain, event=event, summary=summary)


def decide(
    steps: Template, label: str, chain: Chain, attempt: Attempt, result: Result
) -> Move:
    """The move after one session of step ``label``."""
    step = steps[label]
    chain = replace(chain, sessions=chain.sessions + 1, wait_since=None)
    event: dict[str, Any] = {
        "step": label,
        "class": attempt.group,
        "vendor": attempt.vendor,
        "model": attempt.model,
        "offering": attempt.offering,
    }
    if isinstance(result, VendorError):
        errors = chain.vendor_errors + 1
        aside = {**chain.set_aside, attempt.offering: result.retry_at}
        chain = replace(chain, vendor_errors=errors, set_aside=aside)
        event["failure"] = f"vendor error: {result.detail}"
        if errors >= MAX_VENDOR_ERRORS:
            reason = f"step {label}: {errors} vendor errors in a row"
            return blocked(label, chain, reason, Q_VENDOR, event)
        return _queue("again", label, chain, event, event["failure"])
    if isinstance(result, Failed):
        top = len(step.classes) - 1
        used = step.classes.index(attempt.group)
        tries = chain.top_tries + (1 if used == top else 0)
        floor = top if result.scope_breach else min(used + 1, top)
        chain = replace(
            chain, floor=floor, top_tries=tries, vendor_errors=0, report=result.report
        )
        event["failure"] = "scope breach" if result.scope_breach else "failed check"
        if tries >= TOP_TRIES:
            reason = f"step {label} failed at its top class {TOP_TRIES} times"
            return blocked(label, chain, reason, Q_FAILED, event)
        return _queue("again", label, chain, event, event["failure"])
    if result.outcome not in step.next:
        raise ValueError(f"step {label} has no outcome {result.outcome}")
    event["outcome"] = result.outcome
    if "commit" in result.receipt:
        event["commit"] = result.receipt["commit"]
    if result.outcome == BLOCK:
        chain = replace(chain, vendor_errors=0)
        return blocked(label, chain, result.summary, result.question, event)
    chain = step.runner.carry(chain, attempt, result)
    visits = {**chain.visits, label: chain.visits.get(label, 0) + 1}
    chain = replace(
        chain,
        visits=visits,
        receipt=dict(result.receipt),
        floor=0,
        top_tries=0,
        vendor_errors=0,
        report=None,
    )
    target = step.next[result.outcome]
    if target == END_DONE:
        return Move("done", None, chain, event, result.summary)
    if target == END_BLOCKED:
        return blocked(label, chain, result.summary, result.question, event)
    if step.max_visits is not None and visits[label] >= step.max_visits:
        reason = f"step {label} answered {result.outcome} at visit {visits[label]}"
        return blocked(target, chain, reason, Q_VISITS, event)
    return _queue("next", target, chain, event, result.summary)


def blocked_comment(move: Move) -> str:
    """Step, reason, one question and the chain's state as one JSON line."""
    assert move.kind == "blocked" and move.label is not None
    state = json.dumps(move.chain.state(move.label), sort_keys=True)
    return (
        f"Blocked at step {move.label}: {move.reason}\n"
        f"Question: {move.question}\n"
        f"{STATE_MARK}{state}"
    )


def done_comment(move: Move) -> str:
    receipt = move.chain.receipt or {}
    return (
        f"{move.event.get('outcome', 'DONE')} by {move.event.get('vendor')} "
        f"({move.event.get('model')}) on commit {move.chain.head}"
        f"{' at ' + receipt['ref'] if receipt.get('ref') else ''}: {move.summary}"
    )


def read_state(comment: str) -> dict[str, Any]:
    """The state a blocked comment carries; raises ``ValueError`` without one."""
    for line in reversed(comment.splitlines()):
        if line.startswith(STATE_MARK):
            state = json.loads(line[len(STATE_MARK) :])
            if isinstance(state, dict) and "step" in state and "flow" in state:
                return state
    raise ValueError("the comment carries no chain state")
