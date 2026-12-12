"""Plan node shapes on todo ``meta`` (dark-factory, td542092).

A plan is a todo subtree; what a node *is* lives in five optional meta keys
(`me692430` § "Node kinds, on existing fields"):

==============  ==========================================================
``op``          str job_type name, or ``{type, params?}`` -- a task
``auto_close``  bool -- a phase: the tick closes it when every child is done
``gate``        ``{kind, args}``: ``sha-in-prod {sha}``,
                ``tests-green {range}``, ``answer``, ``not-before {ts}``,
                ``drc-clean {board}``
``loop``        ``{max, until: <gate spec>, body: <template name>}``
``generate``    ``{role: slicer|spec-writer|triage|reviewer|analyst|brief,
                from: <str>}``
==============  ==========================================================

A node carries at most one of ``gate`` / ``loop`` / ``generate``. A
``reviewer`` generator mints nothing itself: its session posts one
``review:`` verdict comment and the tick acts on it (``from`` is the
``td<id>`` of the node whose land it reviews). An ``analyst`` generator
also mints nothing: its session posts one ``analysis:`` comment (a
read-only look at an inbound pull request, ``from`` is ``pr:<n>``) and
the tick closes it once that comment is there. A ``brief`` generator
mints nothing and commits nothing either: its session ends with one
final message (a brief, or a refusal) that the tick reads; a clean exit
alone never closes it (``from`` is the source ``td<id>``).

This module only judges shape: :func:`validate_plan_meta` returns
human-readable problems (empty list = fine) and :func:`node_kind` names the
kind a meta dict describes. Evaluating gates, advancing loops and minting
children belong to the tick and the templates, not here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from mcp_dispatch_pg import Content

from precis.todo import TERMINAL_TODO_STATUSES

NodeKind = Literal["task", "phase", "gate", "loop", "generator"]

#: The dispatcher-owned current wait, with its reason and UTC since time.
#: ``refused: true`` marks the tick's own refusal — an unregistered
#: job_type or a params-schema rejection, an engine defect no ruling
#: answers, held and never rescued (gr764807). A ``validate_submit``
#: problem is deliberately not flagged: it can be an ordinary wait.
DISPATCH_HOLD_KEY = "dispatch_hold"

#: ``pg_advisory_xact_lock`` key (the "rescuep3" bytes) serialising the
#: rescue pass's mint/ask/re-arm writes AND the dispatcher's refusal
#: stamp, so an ask never files against a refusal that commits after its
#: read (gr764807).
RESCUE_PASS_LOCK_KEY = 0x7265736375657033

#: The meta keys this module owns -- the todo handler's edit allowlist
#: widens by exactly these.
PLAN_KEYS: tuple[str, ...] = ("op", "gate", "loop", "generate", "auto_close")

#: A node carries at most one of these (each makes it a different kind).
EXCLUSIVE_KEYS: tuple[str, ...] = ("gate", "loop", "generate")

GATE_KINDS: tuple[str, ...] = (
    "sha-in-prod",
    "tests-green",
    "answer",
    "not-before",
    "drc-clean",
)
GENERATE_ROLES: tuple[str, ...] = (
    "slicer",
    "spec-writer",
    "triage",
    "reviewer",
    "analyst",
    "brief",
)

#: job_type names that are accepted for ``op`` before they reach the
#: registry. ``run_slice`` lands with td542094 (the step 6 lane adapter);
#: drop it from here once ``get_job_type('run_slice')`` resolves.
_PENDING_JOB_TYPES: frozenset[str] = frozenset({"run_slice"})

#: Per gate kind: the args keys, all required. ``answer`` takes none.
_GATE_ARG_KEYS: dict[str, tuple[str, ...]] = {
    "sha-in-prod": ("sha",),
    "tests-green": ("range",),
    "answer": (),
    "not-before": ("ts",),
    "drc-clean": ("board",),
}

_SHA_RE = re.compile(r"[0-9a-f]{7,40}")
_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

#: Loop bodies that continue until their gate opens.
_UNCAPPED_BODIES = frozenset({"release-fix"})

#: The accepted shape per key, quoted in ``next=`` hints.
PLAN_SHAPES: dict[str, str] = {
    "op": "'<job_type name>' or {'type': '<job_type name>', 'params': {...}}",
    "auto_close": "true or false",
    "gate": (
        "{'kind': 'sha-in-prod', 'args': {'sha': '<hex sha>'}} | "
        "{'kind': 'tests-green', 'args': {'range': '<git range>'}} | "
        "{'kind': 'answer'} | "
        "{'kind': 'not-before', 'args': {'ts': 'YYYY-MM-DDTHH:MM:SSZ'}} | "
        "{'kind': 'drc-clean', 'args': {'board': 'pb<id>'}}"
    ),
    "loop": ("{'max': <int > 0>, 'until': <gate spec>, 'body': '<template name>'}"),
    "generate": (
        "{'role': 'slicer'|'spec-writer'|'triage'|'reviewer'|'analyst'|'brief', "
        "'from': '<md section | gripe | board | td<id> reviewed>'}"
    ),
}


class GateSpec(TypedDict):
    kind: Literal["sha-in-prod", "tests-green", "answer", "not-before", "drc-clean"]
    args: NotRequired[dict[str, str]]


class OpSpec(TypedDict):
    type: str
    params: NotRequired[dict[str, Any]]


class LoopSpec(TypedDict):
    max: int
    until: GateSpec
    body: str


#: Functional form: ``from`` is a keyword, so a class body cannot name it.
GenerateSpec = TypedDict(
    "GenerateSpec",
    {
        "role": Literal[
            "slicer", "spec-writer", "triage", "reviewer", "analyst", "brief"
        ],
        "from": str,
    },
)


def _job_type_known(name: str) -> bool:
    if name in _PENDING_JOB_TYPES:
        return True
    from precis.workers.job_types import get_job_type

    return get_job_type(name) is not None


def _unknown_keys(spec: dict[str, Any], allowed: tuple[str, ...]) -> str | None:
    extra = sorted(set(spec) - set(allowed))
    if extra:
        return f"unknown key(s) {extra}; allowed keys are {list(allowed)}"
    return None


def _op_problems(op: Any) -> list[str]:
    name: Any
    params: Any
    if isinstance(op, str):
        name, params = op, None
    elif isinstance(op, dict):
        bad = _unknown_keys(op, ("type", "params"))
        if bad:
            return [f"meta.op: {bad}"]
        raw_name, params = op.get("type"), op.get("params")
        if not isinstance(raw_name, str):
            return ["meta.op.type must be a job_type name (string)"]
        name = raw_name
    else:
        return [f"meta.op must be a string or a dict, got {type(op).__name__}"]
    out: list[str] = []
    if not name.strip() or not _job_type_known(name):
        from precis.workers.job_types import known_job_types

        known = sorted({*known_job_types(), *_PENDING_JOB_TYPES})
        out.append(f"meta.op: job_type {name!r} is not registered; known: {known}")
    if params is not None and not isinstance(params, dict):
        out.append(f"meta.op.params must be a dict, got {type(params).__name__}")
    return out


def _gate_problems(gate: Any, where: str) -> list[str]:
    if not isinstance(gate, dict):
        return [f"{where} must be a dict, got {type(gate).__name__}"]
    bad = _unknown_keys(gate, ("kind", "args"))
    if bad:
        return [f"{where}: {bad}"]
    kind = gate.get("kind")
    if kind not in GATE_KINDS:
        return [f"{where}.kind={kind!r}: allowed values are {list(GATE_KINDS)}"]
    args = gate.get("args", {})
    if not isinstance(args, dict):
        return [f"{where}.args must be a dict, got {type(args).__name__}"]
    want = _GATE_ARG_KEYS[kind]
    if set(args) != set(want):
        return [
            f"{where}.args for kind {kind!r} takes exactly "
            f"{list(want) or 'no keys'}, got {sorted(args)}"
        ]
    for key in want:
        value = args[key]
        if not isinstance(value, str) or not value.strip():
            return [f"{where}.args.{key} must be a non-empty string"]
    if kind == "sha-in-prod" and not _SHA_RE.fullmatch(args["sha"]):
        return [f"{where}.args.sha={args['sha']!r} must be 7-40 lowercase hex chars"]
    if kind == "not-before" and not _TS_RE.fullmatch(args["ts"]):
        return [
            f"{where}.args.ts={args['ts']!r} must be ISO-8601 UTC, YYYY-MM-DDTHH:MM:SSZ"
        ]
    return []


def _loop_problems(loop: Any) -> list[str]:
    if not isinstance(loop, dict):
        return [f"meta.loop must be a dict, got {type(loop).__name__}"]
    bad = _unknown_keys(loop, ("max", "until", "body", "count", "exhausted_ask"))
    if bad:
        return [f"meta.loop: {bad}"]
    out: list[str] = []
    cap = loop.get("max")
    uncapped = cap is None and loop.get("body") in _UNCAPPED_BODIES
    if not uncapped and (isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0):
        out.append(f"meta.loop.max={cap!r} must be an integer > 0")
    if "until" not in loop:
        out.append("meta.loop.until is required (a gate spec)")
    else:
        out.extend(_gate_problems(loop["until"], "meta.loop.until"))
    body = loop.get("body")
    if not isinstance(body, str) or not body.strip():
        out.append("meta.loop.body must be a template name (non-empty string)")
    if "count" in loop:
        n = loop["count"]
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            out.append(
                f"meta.loop.count={n!r} must be an integer >= 0 "
                "(the tick stores the iterations minted so far)"
            )
    if "exhausted_ask" in loop:
        a = loop["exhausted_ask"]
        if isinstance(a, bool) or not isinstance(a, int) or a <= 0:
            out.append(
                f"meta.loop.exhausted_ask={a!r} must be an integer > 0 "
                "(the legacy ruling ask the tick filed when the loop's automatic "
                "iterations ended, td573809)"
            )
    return out


def _generate_problems(gen: Any) -> list[str]:
    if not isinstance(gen, dict):
        return [f"meta.generate must be a dict, got {type(gen).__name__}"]
    bad = _unknown_keys(gen, ("role", "from"))
    if bad:
        return [f"meta.generate: {bad}"]
    out: list[str] = []
    if gen.get("role") not in GENERATE_ROLES:
        out.append(
            f"meta.generate.role={gen.get('role')!r}: allowed values are "
            f"{list(GENERATE_ROLES)}"
        )
    src = gen.get("from")
    if not isinstance(src, str) or not src.strip():
        out.append("meta.generate.from must be a non-empty string")
    return out


def plan_problems(meta: dict[str, Any] | None) -> list[tuple[str, str]]:
    """``(key, problem)`` pairs for the plan keys in ``meta``.

    ``key`` is the offending meta key, or ``'gate/loop/generate'`` for the
    at-most-one rule. Keys outside :data:`PLAN_KEYS` are not looked at.
    """
    if not meta:
        return []
    out: list[tuple[str, str]] = []
    if "op" in meta:
        out += [("op", p) for p in _op_problems(meta["op"])]
    if "auto_close" in meta and not isinstance(meta["auto_close"], bool):
        out.append(
            (
                "auto_close",
                f"meta.auto_close must be true or false, got {meta['auto_close']!r}",
            )
        )
    if "gate" in meta:
        out += [("gate", p) for p in _gate_problems(meta["gate"], "meta.gate")]
    if "loop" in meta:
        out += [("loop", p) for p in _loop_problems(meta["loop"])]
    if "generate" in meta:
        out += [("generate", p) for p in _generate_problems(meta["generate"])]
    held = [k for k in EXCLUSIVE_KEYS if meta.get(k) is not None]
    if len(held) > 1:
        out.append(
            (
                "gate/loop/generate",
                f"a node carries at most one of gate / loop / generate, got {held}",
            )
        )
    return out


def validate_plan_meta(meta: dict[str, Any] | None) -> list[str]:
    """Human-readable problems with the plan keys in ``meta`` (empty = fine)."""
    return [msg for _, msg in plan_problems(meta)]


def node_kind(meta: dict[str, Any] | None) -> NodeKind | None:
    """The plan node kind ``meta`` describes, or ``None`` for a plain todo.

    ``gate`` / ``loop`` / ``generate`` win over ``auto_close`` (a generator
    "afterwards behaves as a phase" -- that is the tick's business), and
    ``auto_close`` wins over ``op``. A phase is also any todo with children,
    but children are not in meta, so only ``auto_close`` marks one here.
    """
    if not meta:
        return None
    if meta.get("gate") is not None:
        return "gate"
    if meta.get("loop") is not None:
        return "loop"
    if meta.get("generate") is not None:
        return "generator"
    if meta.get("auto_close") is True:
        return "phase"
    if meta.get("op") is not None:
        return "task"
    return None


def plan_root(markers: Iterable[Sequence[Any]]) -> int | None:
    """The plan root a chain of ancestor markers sits under, any status.

    ``markers`` are ``(id, meta, status, self_root)`` rows, farthest
    ancestor first and the record itself last (todocore.plan.ancestor_markers,
    or the old table's todo_ancestors_with_plan_markers). The answer is the
    highest plan marker: a ``plan-root`` record or a gate / loop / generator
    / phase node, so a root inside another root's subtree folds into the
    outer. Status is not read: the todo door's placement refusal decides
    "is or is under a plan" here, live or closed, so reopening a plan never
    brings in a child placed while it was closed.
    """
    for rid, meta, _status, self_root in markers:
        if self_root or node_kind(dict(meta or {})) in (
            "gate",
            "loop",
            "generator",
            "phase",
        ):
            return int(rid)
    return None


def live_plan_root(markers: Iterable[Sequence[Any]]) -> int | None:
    """The live plan root a chain of ancestor markers sits under, or None.

    :func:`plan_root` over the markers whose status is not terminal: the
    plan tick's ``_plan_root_of`` (in_live_plan) decides "belongs to a live
    plan" here.
    """
    return plan_root(
        marker
        for marker in markers
        if str(marker[2] or "open") not in TERMINAL_TODO_STATUSES
    )


#: A slice's verdict when it correctly delivers nothing: the first non-empty
#: line of its result is ``no-op: <why>`` (nothing to add or change, the
#: plan goes on), ``moot: <why>`` (the plan's reason is gone -- the source
#: already resolved, closed or deleted) or, for a task that checks rather
#: than changes, ``validated: <why>`` (the check passed; gr561132 -- a
#: validation that found the fix correct used to count as a failed attempt
#: because it left no commit). A child-minting generator uses the first two
#: (gr548813). Any other childless or commit-less exit is a failed attempt.
GENERATOR_VERDICTS: tuple[str, ...] = ("no-op", "moot", "validated")

#: Open tag ``run_slice`` sets on a ``moot:`` generator; the tick closes the
#: plan on it (every open node and the root as won't-do) and drops it.
MOOT_TAG = "verdict:moot"

#: Open tag ``TodoHandler.put`` stamps on EVERY todo created inside a live
#: plan subtree, unconditionally (td603429 — the mint barrier): the put
#: commits the row open and linkless and the ``blocked-by`` links land in
#: later calls, so no ancestry, job, lease or principal inference decides
#: who is held — each inference the held-at-creation chain tried left a
#: hole a review found (td599743, td601023, td601626, td602770, td603427).
#: The ``waiting-for:`` prefix keeps the linkless child out of dispatch
#: until the minter finishes: the factory's own mint sequences end in
#: :func:`finish_mint`, an interactive minter removes the tag once its
#: links are settled (the me570515 contract enforced), a clean
#: ``run_slice`` exit finishes the settled mints its job window
#: produced (``plan_dispatch.release_session_mints``, gr603945), and a
#: minter that never comes back leaves it to plan_dispatch hygiene —
#: past ``MINT_STALE`` a settled mint's hold is released and an orphan
#: mint (no links, no body) files an ask on the plan root (gr574881).
MINT_HOLD_TAG = "waiting-for:mint"


def finish_mint(
    store: Any, todo_id: int, *, conn: Any = None, content: Content | None = None
) -> bool:
    """The mint barrier's completion call — the LAST write of a mint
    sequence, after the minted todo's ``blocked-by``/``part-of`` links
    and body are in (td603429): drops ``waiting-for:mint`` so the
    settled child can dispatch. Every factory mint site calls it
    (a put-stamped mint needs it; a store-direct mint that never
    carried the tag is a no-op — the call is the contract, so no
    site hand-rolls the removal and no new site forgets it). Returns
    whether the tag was present. ``conn`` joins the mint's own
    transaction where the site runs one."""
    from precis.store.types import Tag

    if content is not None:
        from precis.todocore.read import one

        row = one(content, todo_id)
        present = row is not None and MINT_HOLD_TAG in row.tags
        content.tag(todo_id, remove=[MINT_HOLD_TAG])
        return present
    return bool(store.remove_tag(todo_id, Tag.open(MINT_HOLD_TAG), conn=conn))


_VERDICT_RE = re.compile(r"^\s*(no-op|moot|validated):\s*(\S.*?)\s*$", re.IGNORECASE)

#: A leading list, heading or quote mark before a verdict line
#: (``- ``, ``* ``, ``+ ``, ``1. ``, ``# ``, ``> ``) — markdown dressing,
#: not prose (gr813018).
_LEAD_MARK_RE = re.compile(r"(?:>\s*|[-*+]\s+|#+\s+|\d+[.)]\s+)")

#: Wrapping pairs a verdict line can carry, longest first so ``**`` wins
#: over ``*`` and `` ``` `` over `` ` `` (gr813018): the briefs show the
#: verdict forms inside backticks and a lane that copies the example
#: literally produces a line the bare ``^\s*`` readers skip — a correct
#: commit-less `` `moot: …` `` exit then counted as a failed attempt.
_VERDICT_WRAPS: tuple[str, ...] = ("```", "``", "**", "`", "*", '"', "'")


def unwrap_verdict_line(line: str) -> str:
    """``line`` with markdown dressing stripped (gr813018): whitespace,
    leading list/quote marks and wrapping pairs of backticks, asterisks
    or quotes — the backticked `` `moot: …` `` a lane pastes straight out
    of its brief still reads as the verdict it meant."""
    text = line.strip()
    while text:
        lead = _LEAD_MARK_RE.match(text)
        if lead is not None:
            text = text[lead.end() :].lstrip()
            continue
        wrap = next(
            (
                w
                for w in _VERDICT_WRAPS
                if len(text) > 2 * len(w) and text.startswith(w) and text.endswith(w)
            ),
            None,
        )
        if wrap is None:
            break
        text = text[len(wrap) : -len(wrap)].strip()
    return text


def generator_verdict(result: str | None) -> tuple[str, str] | None:
    """``(kind, why)`` when the first non-empty line of ``result`` is one of
    :data:`GENERATOR_VERDICTS`, else ``None``. Named for the generator case
    it was built for; task slices use it the same way."""
    for line in (result or "").splitlines():
        text = unwrap_verdict_line(line)
        if text:
            m = _VERDICT_RE.match(text)
            return (m.group(1).lower(), m.group(2)) if m else None
    return None


def any_verdict(text: str | None) -> tuple[str, str] | None:
    """``(kind, why)`` of the first line in ``text`` carrying a
    :data:`GENERATOR_VERDICTS` verdict — :func:`generator_verdict`
    without the first-line rule (gr602896): the verdict in a ``handoff:``
    comment or a job's log tail may sit under prose."""
    for line in (text or "").splitlines():
        m = _VERDICT_RE.match(unwrap_verdict_line(line))
        if m:
            return (m.group(1).lower(), m.group(2))
    return None
