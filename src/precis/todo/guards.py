"""Write-time guards for the todo tree (Slice 1 of the closed todo-tree-plan spec).

Three orthogonal checks fire on every ``put`` that wires a child under
a parent (and on facet mutations via ``tag(meta=...)``):

* **parent-exists** — ``parent_id`` must point at a live ``todo`` ref.
* **cycle** — the new edge must not create a loop. Cycles in a tree
  with self-referencing FK are not prevented by the DB; the agent
  layer must check.
* **depth** — the ancestor chain may not exceed ``MAX_DEPTH=10``.
  Pathological splitting (Allen's "procrastinating-by-planning"
  failure mode) stops here.
* **level gradient** — ``meta.rotation_root`` and ``meta.worker_mintable
  is False`` (the §M facet-normalized replacement for the old
  ``level:strategic``/``level:tactical`` tags) are owner-only. Workers
  (``asa-chatter``/``asa-worker``/``asa-dreamer`` MCP sources) cannot
  create, edit, or delete these tiers. The authority gradient is the
  most load-bearing control in the design.

Identity routing
================

The "who is calling?" verdict is read from ``$PRECIS_SOURCE`` at
guard time (Hub doesn't carry config today; we read env directly).

* unset / empty / ``cli`` / ``user`` → **owner** (interactive operator)
* starts with ``web:`` → **owner** (the precis-web UI passes
  ``web:owner`` per the precis-web plan)
* starts with ``asa-`` → **worker** (chatter / worker / dreamer all
  share the same authority verdict — they're all asa)
* starts with ``fleet-`` → **worker** (the fleet coordinator kit,
  e.g. ``scripts/fleet-wave`` claiming a plan todo's lease on behalf of
  a builder tree — a claim must CAS-refuse a live lease another tree
  holds, not owner-takeover it; review td706868)
* anything else → **owner** (forward-compatible — unknown sources
  are not silently demoted to worker)

The MCP critic flagged silent-demotion as a footgun in adjacent
identity work; we err toward owner so a typo in ``PRECIS_SOURCE``
shows up as "the strategic guard didn't fire" rather than as
"strategic writes started failing in production."
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.store._todo_sql import todo_root_sql
from precis.store.types import Tag
from precis.utils import handle_registry
from precis.utils.llm.router import PLANNER_MODEL_ALIASES as _PLANNER_ALIASES

if TYPE_CHECKING:
    from precis.store import Store


#: Hard depth cap on the ancestor chain. See knob #3 in
#: the closed todo-tree-plan spec: dreamer + worker + chatter all
#: push depth, so 10 catches the procrastinating-by-planning failure
#: mode without strangling a legitimate
#: strategic→tactical→section→subsection→paragraph→sentence chain.
MAX_DEPTH = 10


#: §M facet normalization (migration 0102): the old ``level:`` 3-enum
#: (``strategic`` / ``tactical`` / ``subtask``) is now two explicit
#: boolean ``meta`` fields on the ref instead of a tag. ``rotation_root``
#: marks a strategic root (the picks-7d rotation unit, the nursery's
#: orphan-ancestor anchor); ``worker_mintable`` says whether a
#: non-owner source may create/hold this tier — defaults to ``True``
#: when absent (matches the old "omit level:* entirely" = subtask
#: behaviour). The 2×2 space maps the 3 real tiers plus one unused
#: combination:
#:
#:   rotation_root=True,  worker_mintable=True   → strategic (owner-only root; workers mint under it)
#:   rotation_root=False, worker_mintable=False  → tactical  (owner-only, non-root)
#:   rotation_root=False, worker_mintable=True   → subtask   (default; worker-mintable)
#:   rotation_root=True,  worker_mintable=False  → (unused)
#:
#: ``level:recurring`` is dropped outright — it was redundant with
#: ``meta.schedule`` (Slice 4); readers now key on schedule presence
#: (``meta ? 'schedule'``) instead of a tag. ``level:proposed-tactical``
#: had no reader behaviour tied to it (a free worker-settable suggestion
#: label, never gated or queried) — it survives as the plain open tag
#: ``proposed-tactical`` (prefix dropped so it falls outside the
#: retired ``level:`` axis).
META_ROTATION_ROOT = "rotation_root"
META_WORKER_MINTABLE = "worker_mintable"
#: The un-gated worker-suggestion tag (replaces ``level:proposed-tactical``
#: — never owner-only, so it needed no facet, just a prefix drop).
PROPOSED_TACTICAL = "proposed-tactical"


# ── auto-run policy fields (closed-vocab values, ``meta``-side) ────


#: Allowed values for ``meta.llm_tier``. §M facet normalization demotes
#: the old ``LLM:<model>`` open tag to this single ``meta`` field — its
#: mere presence flips a todo into the dispatch worker's candidate set
#: (planner-coroutine slice); the value picks the *capability tier* the
#: tick runs on (``local`` = the cluster's served OSS model, the cloud
#: triad = claude). Closed vocab so a typo (``opos``) is rejected at
#: write time rather than producing a silent dispatch miss or a budget
#: burn against a wrong model. Single-sourced from the router's planner
#: alias map so this guard and the web model-picker never drift.
_LLM_TIER_VALUES: frozenset[str] = frozenset(_PLANNER_ALIASES)


#: Allowed values for the ``executor:<runner>`` open tag — runners that
#: are NOT an LLM (deterministic code paths). v1 has none registered;
#: future entries: ``fetch`` (web-search + ingest), ``ingest``
#: (file → corpus), ``calc`` (sympy). Same closed-vocab discipline as
#: ``meta.llm_tier`` so unknown values reject at write time.
_EXECUTOR_TAG_VALUES: frozenset[str] = frozenset()


def _check_namespaced_tag(
    tags: list[str] | None,
    *,
    prefix: str,
    allowed: frozenset[str],
) -> None:
    """Reject ``prefix:<value>`` tags whose value isn't in ``allowed``.

    Used by the ``executor:`` guard (``meta.llm_tier`` moved to
    :func:`check_llm_tier_meta` below, off the tag surface entirely).
    """
    if not tags:
        return
    if not allowed:
        # Nothing registered yet — let the tag through. The namespace
        # is reserved but its vocab is being grown over time. Without
        # this short-circuit, the FIRST writer of the namespace hits a
        # 100% rejection wall, which is worse than letting the tag
        # land and rejecting at dispatch time if needed.
        return
    for t in tags:
        if not t.startswith(prefix):
            continue
        value = t.removeprefix(prefix)
        if value not in allowed:
            sorted_allowed = ", ".join(sorted(allowed))
            raise BadInput(
                f"{t!r}: unknown {prefix}<value>; allowed values are "
                f"[{sorted_allowed}]",
                next=(
                    f"use one of [{sorted_allowed}] or omit the {prefix}* tag "
                    "if this work isn't dispatchable"
                ),
            )


#: ``meta.budget_usd`` — per-todo cost-cap override consumed by
#: :func:`precis.workers.planner_guardrails.check_parent`. Unlike
#: ``llm_tier``'s closed vocab, this is an open non-negative number:
#: the grant, not a category. Validated here (write-time reject on a
#: malformed value) rather than in the guardrail module, which instead
#: treats a bad *stored* value defensively (ignore + warn) since a
#: value can predate this check or be written by a path that bypasses
#: it.
def check_budget_usd_meta(meta: dict[str, Any] | None) -> None:
    """Reject ``meta.budget_usd`` when it isn't a non-negative number.

    A valid grant may be larger OR smaller than the fleet's
    ``PRECIS_MAX_TODO_USD`` default — a smaller value is a legitimate
    tightening of one todo's per-todo cost cap, not just a raise.
    """
    if not meta or "budget_usd" not in meta:
        return
    value = meta.get("budget_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadInput(
            f"meta.budget_usd must be a number, got {value!r}",
            next="meta={'budget_usd': 8.0}",
        )
    if value < 0:
        raise BadInput(
            f"meta.budget_usd={value!r} must be >= 0",
            next="meta={'budget_usd': 8.0}",
        )


def check_llm_tier_meta(meta: dict[str, Any] | None) -> None:
    """Reject ``meta.llm_tier`` when it isn't a registered model tier."""
    if not meta or "llm_tier" not in meta:
        return
    value = meta.get("llm_tier")
    if value not in _LLM_TIER_VALUES:
        sorted_allowed = ", ".join(sorted(_LLM_TIER_VALUES))
        raise BadInput(
            f"meta.llm_tier={value!r}: unknown tier; allowed values are "
            f"[{sorted_allowed}]",
            next=(
                f"use one of [{sorted_allowed}] or omit meta.llm_tier "
                "if this work isn't dispatchable"
            ),
        )


#: Allowed keys under ``meta.llm_select`` — an OPTIONAL sibling of
#: ``meta.llm_tier`` (the alias string) carrying a finer-grained
#: (placement, thinking, effort, temperature) selection that threads onto
#: the dispatcher's :class:`~precis.utils.llm.router.LlmRequest`. Every key
#: is optional; absence of the whole dict means "auto / chain-default",
#: same as today.
_LLM_SELECT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"placement", "thinking", "effort", "temperature"}
)
#: ``meta.llm_select.placement`` closed vocab — mirrors
#: :class:`~precis.utils.llm.router.LlmRequest.placement`'s strict
#: local/cloud rung filter.
_LLM_SELECT_PLACEMENT_VALUES: frozenset[str] = frozenset({"local", "cloud"})
#: ``meta.llm_select.effort`` closed vocab — mirrors
#: :func:`~precis.utils.llm.router.reasoning_to_knobs`'s reasoning levels.
_LLM_SELECT_EFFORT_VALUES: frozenset[str] = frozenset({"low", "medium", "high"})


def check_llm_select_meta(meta: dict[str, Any] | None) -> None:
    """Reject ``meta.llm_select`` when it isn't a valid structured selection.

    Unlike ``meta.llm_tier``'s single closed-vocab string, ``llm_select`` is
    a dict of independently-optional knobs — validate the dict shape, reject
    any key outside the allowlist, and validate each present key against its
    own closed vocab / range. A typo'd knob is rejected outright here rather
    than silently dropped, so a caller never believes a write landed that
    didn't (mirrors :func:`check_meta_keys_promotable`'s reject-the-whole-
    call stance).
    """
    if not meta or "llm_select" not in meta:
        return
    value = meta.get("llm_select")
    if not isinstance(value, dict):
        raise BadInput(
            f"meta.llm_select must be a dict, got {type(value).__name__}",
            next="meta={'llm_select': {'placement': 'local', 'effort': 'high'}}",
        )
    extra = set(value) - _LLM_SELECT_ALLOWED_KEYS
    if extra:
        sorted_allowed = ", ".join(sorted(_LLM_SELECT_ALLOWED_KEYS))
        raise BadInput(
            f"meta.llm_select key(s) {sorted(extra)} are unknown; "
            f"allowed keys are [{sorted_allowed}]",
            next=f"use only [{sorted_allowed}] under meta.llm_select",
        )
    if "placement" in value and value["placement"] not in _LLM_SELECT_PLACEMENT_VALUES:
        sorted_allowed = ", ".join(sorted(_LLM_SELECT_PLACEMENT_VALUES))
        raise BadInput(
            f"meta.llm_select.placement={value['placement']!r}: unknown "
            f"placement; allowed values are [{sorted_allowed}]",
            next=(
                f"use one of [{sorted_allowed}] or omit placement for "
                "auto/chain-default"
            ),
        )
    if "thinking" in value and not isinstance(value["thinking"], bool):
        raise BadInput(
            f"meta.llm_select.thinking must be a bool, got {value['thinking']!r}",
            next="meta.llm_select.thinking=True or False",
        )
    if "effort" in value and value["effort"] not in _LLM_SELECT_EFFORT_VALUES:
        sorted_allowed = ", ".join(sorted(_LLM_SELECT_EFFORT_VALUES))
        raise BadInput(
            f"meta.llm_select.effort={value['effort']!r}: unknown effort; "
            f"allowed values are [{sorted_allowed}]",
            next=f"use one of [{sorted_allowed}]",
        )
    if "temperature" in value:
        temperature = value["temperature"]
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise BadInput(
                f"meta.llm_select.temperature must be a number, got {temperature!r}",
                next="meta.llm_select.temperature=<0..2>",
            )
        if not (0 <= temperature <= 2):
            raise BadInput(
                f"meta.llm_select.temperature={temperature!r} out of "
                "range; must be 0 <= t <= 2",
                next="pick a temperature between 0 and 2",
            )


#: ``meta.rung`` — a roadmap rung's ledger contract (the roadmap quest body,
#: ``bootstrap-roadmap-quest.md``). ``consumes`` entries are requirements
#: (no evidence); ``produces`` entries are claims and MUST cite finding
#: handles — "no number, no rung". Validated at write time on both the
#: ``put()`` and ``tag()`` paths so a rung can update its ``produces`` on
#: completion without a re-put.
_RUNG_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"pathway", "consumes", "produces", "benign"}
)
_RUNG_ENTRY_KEYS: frozenset[str] = frozenset({"capability", "key", "value"})
_RUNG_PRODUCES_KEYS: frozenset[str] = _RUNG_ENTRY_KEYS | {"evidence"}
_RUNG_NEXT = (
    "meta={'rung': {'pathway': 'qu<id>', 'consumes': [{'capability': "
    "'qu<id>', 'key': 'axis', 'value': 1.0}], 'produces': [{'capability': "
    "'qu<id>', 'key': 'axis', 'value': 2.0, 'evidence': ['fi<id>']}]}}"
)

#: Allowed values for ``meta.rung.benign`` (roadmap-tick.py's terminal-rung
#: "benign gate" — `me691652` §"Terminal
#: vs intermediate rungs"). ``"required"`` is the only value with meaning:
#: :func:`~precis.quest.roadmap_tick.rung_is_terminal` honours it as an
#: upward-only override — present it forces a rung terminal even when its
#: ``produces`` is consumed elsewhere, but its ABSENCE never forces a rung
#: non-terminal (that stays the derived read). There is no "not required" /
#: "optional" value that would override downward, so the vocab is closed to
#: this one string rather than a bool or an open enum.
_RUNG_BENIGN_VALUES: frozenset[str] = frozenset({"required"})


def _is_quest_handle(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("qu") and value[2:].isdigit()


def _check_rung_entry(entry: Any, *, where: str, produces: bool) -> None:
    allowed = _RUNG_PRODUCES_KEYS if produces else _RUNG_ENTRY_KEYS
    if not isinstance(entry, dict):
        raise BadInput(
            f"meta.rung.{where} entries must be dicts, got {type(entry).__name__}",
            next=_RUNG_NEXT,
        )
    extra = set(entry) - allowed
    if extra:
        sorted_allowed = ", ".join(sorted(allowed))
        raise BadInput(
            f"meta.rung.{where} entry key(s) {sorted(extra)} are unknown; "
            f"allowed keys are [{sorted_allowed}]",
            next=_RUNG_NEXT,
        )
    missing = _RUNG_ENTRY_KEYS - set(entry)
    if missing:
        raise BadInput(
            f"meta.rung.{where} entry is missing {sorted(missing)}",
            next=_RUNG_NEXT,
        )
    if not _is_quest_handle(entry["capability"]):
        raise BadInput(
            f"meta.rung.{where}[].capability={entry['capability']!r} must be "
            "a quest handle ('qu<id>')",
            next=_RUNG_NEXT,
        )
    key = entry["key"]
    if not isinstance(key, str) or not key.strip():
        raise BadInput(
            f"meta.rung.{where}[].key must be a non-empty string (a "
            f"rubric_objectives axis key), got {key!r}",
            next=_RUNG_NEXT,
        )
    value = entry["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadInput(
            f"meta.rung.{where}[].value must be a number, got {value!r}",
            next=_RUNG_NEXT,
        )
    if produces:
        evidence = entry.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise BadInput(
                f"meta.rung.produces[] for key={key!r} has no evidence — no "
                "number, no rung: a produced value must cite at least one "
                "finding handle (evidence=['fi<id>', ...])",
                next=_RUNG_NEXT,
            )
        # Well-formed handles, not merely non-empty strings — see the twin
        # gate in ``handlers/quest.py::_check_supply_meta`` for why: a rung
        # claiming ``evidence=['trust me']`` would otherwise satisfy "no
        # number, no rung" while citing nothing.
        bad = [
            h
            for h in evidence
            if not isinstance(h, str)
            or "~" in h.strip()
            or not handle_registry.is_well_formed(h.strip())
        ]
        if bad:
            raise BadInput(
                f"meta.rung.produces[] for key={key!r}: evidence entries must "
                f"be handles (fi<id> / pa<id> / …), got {bad[:3]!r}",
                next=_RUNG_NEXT,
            )


def check_rung_meta(meta: dict[str, Any] | None) -> None:
    """Reject ``meta.rung`` unless it is a well-formed roadmap rung.

    Shape: ``{pathway: 'qu<id>', consumes: [{capability, key, value}],
    produces: [{capability, key, value, evidence: ['fi<id>', ...]}]}``.
    ``consumes`` entries carry no evidence (they are requirements);
    every ``produces`` entry MUST cite a non-empty ``evidence`` list — a
    produced number with no citation is exactly what the roadmap body
    exists to prevent (**no number, no rung**). Reject the whole call
    rather than drop a malformed entry, mirroring
    :func:`check_llm_select_meta`.
    """
    if not meta or "rung" not in meta:
        return
    value = meta.get("rung")
    if not isinstance(value, dict):
        raise BadInput(
            f"meta.rung must be a dict, got {type(value).__name__}",
            next=_RUNG_NEXT,
        )
    extra = set(value) - _RUNG_ALLOWED_KEYS
    if extra:
        sorted_allowed = ", ".join(sorted(_RUNG_ALLOWED_KEYS))
        raise BadInput(
            f"meta.rung key(s) {sorted(extra)} are unknown; allowed keys "
            f"are [{sorted_allowed}]",
            next=_RUNG_NEXT,
        )
    if not _is_quest_handle(value.get("pathway")):
        raise BadInput(
            f"meta.rung.pathway={value.get('pathway')!r} must be a quest "
            "handle ('qu<id>') naming the pathway this rung serves",
            next=_RUNG_NEXT,
        )
    if "benign" in value and value["benign"] not in _RUNG_BENIGN_VALUES:
        sorted_allowed = ", ".join(sorted(_RUNG_BENIGN_VALUES))
        raise BadInput(
            f"meta.rung.benign={value['benign']!r}: unknown value; allowed "
            f"values are [{sorted_allowed}]",
            next=(
                f"use benign='{sorted_allowed}' (an upward-only override — "
                "forces the rung terminal for the benign gate) or omit "
                "meta.rung.benign to let it derive from the graph"
            ),
        )
    for where in ("consumes", "produces"):
        entries = value.get(where, [])
        if not isinstance(entries, list):
            raise BadInput(
                f"meta.rung.{where} must be a list, got {type(entries).__name__}",
                next=_RUNG_NEXT,
            )
        for entry in entries:
            _check_rung_entry(entry, where=where, produces=where == "produces")


def check_executor_tag(tags: list[str] | None) -> None:
    """Reject ``executor:<value>`` where value is not a registered runner."""
    _check_namespaced_tag(tags, prefix="executor:", allowed=_EXECUTOR_TAG_VALUES)


def has_auto_run_signal(
    tags: list[str] | None,
    meta: dict[str, object] | None,
) -> bool:
    """True when a todo carries something the dispatcher can act on.

    The dispatch worker (``workers/dispatch.py``) only considers a todo
    a candidate if it carries one of three auto-run signals:
    ``meta.llm_tier``, an ``executor:<runner>`` tag, or a legacy
    ``meta.executor`` key. Without any of them the todo is inert — it
    never spawns a ``plan_tick`` job and therefore never gets children.
    Mirror the dispatcher's candidate predicate here so the create-time
    reminder agrees exactly with what would (not) be dispatched.
    """
    for t in tags or []:
        if t.startswith("executor:"):
            return True
    if not meta:
        return False
    return "llm_tier" in meta or "executor" in meta


def strategic_lacks_auto_run(
    meta: dict[str, object] | None,
    tags: list[str] | None = None,
) -> bool:
    """True for a ``meta.rotation_root`` todo with no auto-run signal.

    The reminder condition for the soft create-time hint: a strategic
    planner brief is just inert prose unless it carries an auto-run
    signal, so flag the gap. Non-strategic todos and strategics that
    already carry a signal return ``False`` (no nudge).
    """
    if not meta or meta.get(META_ROTATION_ROOT) is not True:
        return False
    return not has_auto_run_signal(tags, meta)


def _caller_source() -> str:
    """Return the caller's source identity, lower-cased and stripped.

    Reads ``PRECIS_SOURCE`` from the environment. The deployment
    pattern (precis-web-plan, asa-bot modes) is to set this once per
    process. Defaults to ``cli`` so an interactive ``precis`` session
    or a unit test runs as owner.
    """
    return (os.environ.get("PRECIS_SOURCE") or "cli").strip().lower()


def is_owner(source: str | None = None) -> bool:
    """True when ``source`` has owner authority over the tree.

    Used by ``_check_level_tags``; exposed so future call sites (the
    web UI's own guard) can reuse the same verdict without
    re-implementing the rule.
    """
    s = source if source is not None else _caller_source()
    if not s or s in ("cli", "user"):
        return True
    if s.startswith("web:"):
        return True
    if s.startswith("asa-"):
        return False
    if s.startswith("fleet-"):
        return False
    # Forward-compatible default: unknown sources are owners. See
    # module docstring — we'd rather a typo'd $PRECIS_SOURCE leave
    # the guard inert than silently demote a production worker.
    return True


# ── meta.ask: a question for the owner ─────────────────────────────

#: ``meta.ask.kind`` closed vocabulary (td541979).
ASK_KINDS: tuple[str, ...] = ("design-verdict", "ruling", "approval")
_ASK_KEYS: frozenset[str] = frozenset({"kind", "options", "blocks", "context"})
_ASK_NEXT = 'create {"path": "todo/put", "text": "<the question>", "tags": ["ask-user"], "meta": {"ask": {"kind": "ruling", "options": ["yes", "no"], "blocks": "<td<id>|nothing>", "context": "<short>"}}}'
_ASK_OPTION_CAP = 200
_ASK_CONTEXT_CAP = 600
_ASK_MAX_OPTIONS = 12

#: An ask poses a decision between concrete options, never delegated
#: work (gr595189): a question or option whose LEADING verb hands the
#: scoping back upward — "scope the initiative", "prioritize this",
#: "have a human decide" — is refused. Rewrite as a bounded choice:
#: "approve X at cost Y, or Z". ``decide`` only trips when it takes an
#: object ("decide the initiative"); "decide whether X or Y" already
#: poses the choice.
_ASK_DELEGATE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:"
    r"scope|prioriti[sz]e|own|delegate|escalate|"
    r"decide\s+(?:the|this|that|these|those|a|an)\b|"
    r"have\s+(?:a|the)\s+(?:human|owner)\b|"
    r"ask\s+(?:the\s+)?(?:owner|reto|a\s+human)\b|"
    r"hand\s+(?:off|over)\b"
    r")",
    re.IGNORECASE,
)
_ASK_DELEGATE_NEXT = (
    "an ask poses a decision between options — rewrite as 'approve X "
    "at cost Y, or Z' with the options in meta.ask.options"
)


def _check_ask_delegate(text: str, *, where: str) -> None:
    """Refuse an ask surface that delegates the work upward instead of
    posing a choice (gr595189)."""
    if _ASK_DELEGATE_RE.match(text):
        raise BadInput(
            f"meta.ask {where} delegates work upward ({text.strip()[:80]!r}) "
            "instead of posing a decision",
            next=_ASK_DELEGATE_NEXT,
        )


def check_ask_meta(
    meta: dict[str, Any] | None, *, question: str | None = None
) -> int | None:
    """Validate ``meta.ask``; return the todo id its ``blocks`` names.

    Shape: ``{kind: design-verdict|ruling|approval, options: [str, ...],
    blocks: 'td<id>'|'nothing', context: str}``. ``kind`` and ``blocks``
    are required; ``options`` and ``context`` are optional. Unknown keys
    are refused rather than dropped. ``question`` is the ask's surface
    text (the todo's title at mint) — a leading delegation verb
    (``scope``, ``prioritize``, ``own``, ``decide the…``) is refused
    there and on each option (gr595189). Returns ``None`` when there is
    no ``meta.ask`` or ``blocks`` is ``'nothing'``.
    """
    if not meta or "ask" not in meta:
        return None
    ask = meta["ask"]
    if not isinstance(ask, dict):
        raise BadInput(
            f"meta.ask must be a dict, got {type(ask).__name__}", next=_ASK_NEXT
        )
    extra = set(ask) - _ASK_KEYS
    if extra:
        raise BadInput(
            f"meta.ask key(s) {sorted(extra)} are unknown; allowed keys are "
            f"[{', '.join(sorted(_ASK_KEYS))}]",
            next=_ASK_NEXT,
        )
    if ask.get("kind") not in ASK_KINDS:
        raise BadInput(
            f"meta.ask.kind={ask.get('kind')!r}: unknown kind; allowed values "
            f"are [{', '.join(ASK_KINDS)}]",
            next=_ASK_NEXT,
        )
    if question is not None:
        _check_ask_delegate(str(question), where="question")
    options = ask.get("options", [])
    if (
        not isinstance(options, list)
        or len(options) > _ASK_MAX_OPTIONS
        or any(
            not isinstance(o, str) or not o.strip() or len(o) > _ASK_OPTION_CAP
            for o in options
        )
    ):
        raise BadInput(
            "meta.ask.options must be a list of at most "
            f"{_ASK_MAX_OPTIONS} non-empty strings of at most "
            f"{_ASK_OPTION_CAP} chars each (recommended option first)",
            next=_ASK_NEXT,
        )
    for o in options:
        _check_ask_delegate(o, where="option")
    context = ask.get("context", "")
    if not isinstance(context, str) or len(context) > _ASK_CONTEXT_CAP:
        raise BadInput(
            f"meta.ask.context must be a string of at most {_ASK_CONTEXT_CAP} "
            "chars; longer argument goes in body= or a comment",
            next=_ASK_NEXT,
        )
    blocks = ask.get("blocks")
    if blocks == "nothing":
        return None
    parsed = handle_registry.parse(blocks) if isinstance(blocks, str) else None
    if parsed is None or parsed[0] != "todo" or parsed[1]:
        raise BadInput(
            f"meta.ask.blocks={blocks!r} must be a todo handle ('td<id>') "
            "naming the slice that waits on the answer, or 'nothing'",
            next=_ASK_NEXT,
        )
    return parsed[2]


def check_ask_blocks_target(
    store: Store, blocks_id: int, *, self_id: int | None
) -> None:
    """The slice ``meta.ask.blocks`` names must be a live todo, not the ask."""
    if self_id is not None and blocks_id == self_id:
        raise BadInput(
            "meta.ask.blocks names the question itself",
            next="name the slice that waits on the answer, or 'nothing'",
        )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT kind, retired_at FROM refs WHERE ref_id = %s", (blocks_id,)
        ).fetchone()
    if row is None or row[0] != "todo" or row[1] is not None:
        raise NotFound(
            f"meta.ask.blocks=td{blocks_id}: no live todo with that id",
            next="name a live slice ('td<id>') or 'nothing'",
        )


def has_ask_user_tag(tags: list[str] | None) -> bool:
    """True when ``tags`` carries the bare ``ask-user`` (or ``ask-user:<q>``) tag."""
    return any(t == "ask-user" or t.startswith("ask-user:") for t in tags or [])


#: meta key under which a lane-breaker ask carries its trip record
#: (:data:`precis.plans.lane_breaker.BREAKER_KEY` — restated as a literal:
#: that module imports ``precis.todo``, so a guards → lane_breaker import
#: would cycle; a rename must touch both).
BREAKER_META_KEY = "breaker"
#: Open-tag prefix of a release review-wait ask
#: (:data:`precis.todo.release_view._WAIT_TAG` — restated for the same reason).
REVIEW_WAIT_PREFIX = "release-review-wait:"


def ask_answer_refusal(
    tags: list[str] | tuple[str, ...], meta: dict[str, Any] | None
) -> str | None:
    """Why THIS source may not answer the ask in a batch put, else ``None``
    (gr735227).

    Owner sources answer anything. A worker source gets the Reto-reserved
    asks refused in the batch and named — a lane-breaker ask (closing it
    resets the breaker and resumes dispatch on the lanes it names), a
    ``release-review-wait:`` ask, or an ``approval`` ask (the release
    view's ``_who`` names the same two) — while the rest of the list goes
    through: the batch is a convenience, never a new permission. The
    per-ask guards the one-at-a-time ``put(id=N, text=...)`` runs (claim
    CAS, ``STATUS:done`` artifact evidence) still fire on each answered
    ask inside the batch.
    """
    if is_owner():
        return None
    if isinstance((meta or {}).get(BREAKER_META_KEY), dict):
        return (
            "a lane-breaker ask — reserved for the owner; closing it resets "
            "the breaker and resumes dispatch on the lanes it names"
        )
    if any(str(t).startswith(REVIEW_WAIT_PREFIX) for t in tags):
        return "a release-review-wait ask — the owner's answer"
    ask = (meta or {}).get("ask")
    if isinstance(ask, dict) and ask.get("kind") == "approval":
        return "an approval ask — reserved for the owner"
    return None


# ── parent / cycle / depth ─────────────────────────────────────────


def check_parent_exists(store: Store, parent_id: int) -> int:
    """Resolve ``parent_id`` to a live ``todo`` ref or raise.

    Returns the parent's id on success (so the caller can chain into
    a depth walk that needs it). Raises :class:`NotFound` when the
    parent is missing or soft-deleted, :class:`BadInput` when it's a
    live ref of the wrong kind. The kind check is what stops a
    caller from accidentally rooting a todo under a paper.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT kind, retired_at FROM refs WHERE ref_id = %s",
            (parent_id,),
        ).fetchone()
    if row is None:
        raise NotFound(
            f"parent todo id={parent_id} not found",
            next=(
                'get {"path": "todo/get", "id": "/recent"} to find the parent\'s actual id'
            ),
        )
    kind, retired_at = row[0], row[1]
    if retired_at is not None:
        raise NotFound(
            f"parent todo id={parent_id} was soft-deleted",
            next="pick a live parent or omit parent_id= for a root",
        )
    if kind != "todo":
        raise BadInput(
            f"parent_id={parent_id} is a {kind!r} ref, not a todo",
            next="parent_id must address another todo",
        )
    return parent_id


def check_job_parent_exists(
    store: Store, parent_id: int, *, allowed_kinds: frozenset[str]
) -> tuple[int, str]:
    """Resolve a job's ``parent_id`` to a live ref of an allowed kind.

    A job's parent is polymorphic: a ``todo`` (the *intent*
    lane — rotation + the ``child-failed`` bubble) or an artifact such
    as ``structure`` / ``cad`` / ``draft`` (the *compute* lane — an
    idempotent, cache-fillable build step whose owner is the artifact,
    not a task). Both are enforced here; behaviour downstream branches
    on the returned ``kind`` (the bubble targets the requesting todo for
    a compute-lane job, the artifact has no rotation to enter).

    Returns ``(parent_id, kind)`` on success. Raises :class:`NotFound`
    for a missing / soft-deleted parent, :class:`BadInput` for a live
    ref whose kind is outside ``allowed_kinds``.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT kind, retired_at FROM refs WHERE ref_id = %s",
            (parent_id,),
        ).fetchone()
    if row is None:
        raise NotFound(
            f"job parent id={parent_id} not found",
            next='get {"path": "todo/get", "id": "/recent"} to find the parent\'s actual id',
        )
    kind, retired_at = row[0], row[1]
    if retired_at is not None:
        raise NotFound(
            f"job parent id={parent_id} was soft-deleted",
            next="pick a live parent todo (or the subject artifact for a derived job)",
        )
    if kind not in allowed_kinds:
        raise BadInput(
            f"parent_id={parent_id} is a {kind!r} ref; a job parents on a "
            f"todo (intent) or a build subject ({', '.join(sorted(k for k in allowed_kinds if k != 'todo'))})",
            next="parent_id must address a todo or the artifact the job builds",
        )
    return parent_id, kind


def check_no_cycle(store: Store, *, child_id: int, parent_id: int) -> None:
    """Reject a parent assignment that would create a loop.

    The "child = parent" case is the trivial loop and is checked
    inline. The longer case (parent's ancestry already contains
    child) is checked via a recursive CTE — Postgres detects the
    cycle for us when ``CYCLE`` is declared, but writing the same
    short walk by hand keeps the SQL portable.

    Only meaningful on a re-parent operation (today: never — Slice 1
    creates leaves and never moves them). Exposed here so the
    re-parent path slated for Slice 2's web UI tree editor doesn't
    have to invent its own walk.
    """
    if child_id == parent_id:
        raise BadInput(
            f"todo id={child_id} cannot be its own parent",
            next="pick a different parent or omit parent_id=",
        )
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            WITH RECURSIVE ancestors AS (
                SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id
                  FROM refs r
                  JOIN ancestors a ON r.ref_id = a.parent_id
            )
            SELECT 1 FROM ancestors WHERE ref_id = %s LIMIT 1
            """,
            (parent_id, child_id),
        ).fetchone()
    if row is not None:
        raise BadInput(
            f"cycle: todo id={parent_id} is already a descendant of todo id={child_id}",
            next="pick a parent that is not under this todo",
        )


def check_depth_under(store: Store, parent_id: int) -> int:
    """Return the depth of ``parent_id`` (root = 0); raise at MAX_DEPTH-1.

    A new child at depth N+1 is rejected when the parent is already
    at depth ``MAX_DEPTH - 1`` — the resulting tree would be
    ``MAX_DEPTH+1`` deep. Hand the caller the exact recovery hint
    spelled out in the plan: attach a ``waiting-for:`` or a
    ``blocks`` link instead of splitting further.
    """
    depth = _depth_of(store, parent_id)
    if depth >= MAX_DEPTH - 1:
        raise BadInput(
            f"depth limit hit (todo id={parent_id} is at depth "
            f"{depth}, max is {MAX_DEPTH})",
            next=(
                "either do the work, or attach a waiting-for:<x> tag "
                "or rel='blocks' link to record the dependency without "
                "splitting further"
            ),
        )
    return depth


def check_reparent_depth(store: Store, *, child_id: int, new_parent_id: int) -> None:
    """Reject a move that would push the moved subtree past MAX_DEPTH.

    ``check_depth_under`` only measures the *parent* — correct when a
    leaf is being created. A re-parent moves a whole subtree, so the
    deepest resulting node is::

        depth(new_parent) + 1 + height(subtree under child)

    where ``height`` is 0 for a leaf. Rejected on the same boundary
    as the create-time check (``>= MAX_DEPTH``) so a leaf move and a
    leaf create behave identically.
    """
    new_parent_depth = _depth_of(store, new_parent_id)
    height = _subtree_height(store, child_id)
    deepest = new_parent_depth + 1 + height
    if deepest >= MAX_DEPTH:
        raise BadInput(
            f"move rejected: todo id={child_id} has a subtree {height} deep; "
            f"under id={new_parent_id} (depth {new_parent_depth}) the deepest "
            f"node would reach depth {deepest} (max is {MAX_DEPTH})",
            next=(
                "pick a shallower parent, or flatten the subtree first "
                "(record dependencies via rel='blocks' instead of nesting)"
            ),
        )


def _subtree_height(store: Store, ref_id: int) -> int:
    """Return the height of the subtree rooted at ``ref_id`` (leaf → 0).

    Descends ``parent_id`` the other way (children of children), so
    the cost is bounded by the subtree size. Soft-deleted rows are
    excluded — a tombstoned branch doesn't constrain a move.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            WITH RECURSIVE sub(ref_id, lvl) AS (
                SELECT ref_id, 0
                  FROM refs WHERE ref_id = %s AND retired_at IS NULL
                UNION ALL
                SELECT r.ref_id, s.lvl + 1
                  FROM refs r
                  JOIN sub s ON r.parent_id = s.ref_id
                 WHERE r.retired_at IS NULL
            )
            SELECT max(lvl) FROM sub
            """,
            (ref_id,),
        ).fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _depth_of(store: Store, ref_id: int) -> int:
    """Return ``ref_id``'s depth from the strategic root (root → 0).

    Implemented as a recursive CTE walking up ``parent_id``. Cheap
    even at the depth cap (10 rows, one index lookup per). The walk
    counts **todo ancestors only**: a folder above the
    strategic root is placement, not tree depth, so folder levels
    never consume the MAX_DEPTH budget.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            WITH RECURSIVE walk(ref_id, parent_id, lvl) AS (
                SELECT ref_id, parent_id, 0
                  FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id, w.lvl + 1
                  FROM refs r
                  JOIN walk w ON r.ref_id = w.parent_id
                 WHERE r.kind = 'todo'
            )
            SELECT max(lvl) FROM walk
            """,
            (ref_id,),
        ).fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


# ── level / authority ──────────────────────────────────────────────


def _is_one_shot_schedule(spec: object) -> bool:
    """True when a ``meta.schedule`` value is the one-shot ``at`` shape.

    A dict carrying ``at`` (and none of the recurring keys ``cron`` /
    ``every``) fires exactly once and retires itself — bounded, single
    fire. Anything else (``cron`` / ``every``, or a mixed shape that
    write-time validation will refuse) is recurring. The guard calls
    this BEFORE :func:`check_schedule_in_meta` runs on the tag path, so
    the recurring-key exclusion keeps a malformed mixed shape falling
    through to the owner-only wall rather than the one-shot door.
    """
    return (
        isinstance(spec, dict)
        and "at" in spec
        and "cron" not in spec
        and "every" not in spec
    )


def _facet_violation(meta: dict[str, Any]) -> str | None:
    """Return the owner-only facet key set by ``meta``, or ``None``.

    A worker source may not set ``rotation_root=True`` (mint a strategic
    root), ``worker_mintable=False`` (mint a tactical — the owner-only,
    non-root tier), or ``schedule`` (mint scheduled/recurring work —
    the old ``level:recurring`` gate, now keyed on ``meta.schedule``
    presence rather than a tag). Absence of a key, or a value that
    matches the worker-mintable default, is never a violation.

    gr632810 (Reto ruling 2026-11-11): the ONE-SHOT ``at`` shape of
    ``meta.schedule`` is the deliberate exception — an agent scheduling
    a single future check ("check on job 632755 in two days") mints its
    own one-shot node, which fires once and self-retires. The recurring
    shapes stay owner-only: a ``cron``/``every`` root mints unbounded
    repeated work, which is the load this gate exists to keep scarce.
    """
    if meta.get(META_ROTATION_ROOT) is True:
        return META_ROTATION_ROOT
    if meta.get(META_WORKER_MINTABLE) is False:
        return META_WORKER_MINTABLE
    if "schedule" in meta and not _is_one_shot_schedule(meta.get("schedule")):
        return "schedule"
    return None


def check_facets_on_create(meta: dict[str, Any] | None) -> None:
    """Reject an owner-only facet from worker sources at create.

    The plan calls this the single most load-bearing control: workers
    physically cannot mint strategic or tactical refs, or scheduled
    (recurring) work. ``proposed-tactical`` (the plain open tag) stays
    open to everyone so workers / dreamers can suggest promotions for
    owner triage. The one-shot ``meta.schedule.at`` shape is the
    gr632810 exception (see :func:`_facet_violation`).
    """
    if not meta:
        return
    if is_owner():
        return
    violation = _facet_violation(meta)
    if violation is not None:
        next_step = (
            f"propose via tag='{PROPOSED_TACTICAL}' instead, "
            "or run from a non-worker source (web:owner / cli)"
        )
        if violation == "schedule":
            next_step = (
                "mint a NEW todo with meta={'schedule': {'at': "
                "'<ISO-8601>'}} instead — a one-shot fire-at is "
                "worker-settable (gr632810); recurring cron/every "
                "schedules stay owner-only"
            )
        raise BadInput(
            f"meta.{violation!r} is owner-only; the current source has "
            "worker authority",
            next=next_step,
        )


#: The facet keys the level/schedule authority gradient governs.
#: ``tag(meta=...)`` touching any of these from a worker source is
#: rejected outright, in *either* direction — mirrors the old
#: tag-gradient guard, which rejected both ``add`` AND ``remove`` of an
#: owner-only level tag from a worker (a worker could neither promote a
#: subtask to strategic nor demote a strategic by yanking the tag).
_TAG_TIME_OWNER_ONLY_KEYS: frozenset[str] = frozenset(
    {META_ROTATION_ROOT, META_WORKER_MINTABLE, "schedule"}
)


def check_recurring_params_edit(
    touches_params: bool, target_meta: dict[str, Any] | None
) -> None:
    """Reject a worker ``edit(meta={'params': …})`` on a recurring todo.

    A recurring root's owner-only gradient (the ``schedule`` / facet keys
    at ``tag``, :func:`check_facets_on_tag`) covers what the root *spawns*
    too: the schedule worker copies ``meta.params`` onto every tick's
    child, so rewriting it is the same authority class as rewriting the
    schedule itself. A plain (non-recurring) todo's params pass — an
    executor leaf's job config is worker-minted config, the same as at
    ``put()`` time.
    """
    if not touches_params or is_owner():
        return
    if (target_meta or {}).get("schedule"):
        raise BadInput(
            "meta.'params' on a recurring todo is owner-only; the current "
            "source has worker authority",
            next="run from a non-worker source (web:owner / cli)",
        )


def check_facets_on_tag(meta: dict[str, Any] | None) -> None:
    """Reject any facet-gradient mutation from worker sources at ``tag``.

    ``tag(meta=...)`` is the promotion surface (§M facet normalization
    — meta fields replaced the old level tag; ``tag()`` already carries
    non-tag state via ``prio=``, so this follows the same precedent).
    Unlike :func:`check_facets_on_create` (which only blocks the
    *owner-tier* value at mint time), this blocks a worker from
    touching ``rotation_root`` / ``worker_mintable`` / ``schedule`` at
    all post-creation — promoting AND demoting are both owner-only.
    The gr632810 one-shot ``at`` exception is CREATE-only
    (:func:`check_facets_on_create`): attaching a self-retiring
    schedule to an existing ref would let a worker close an owner's
    todo by side channel, so the tag wall stays whole. The
    ``proposed-tactical`` open tag stays freely mutable for anyone via
    ``add=``/``remove=``.
    """
    if not meta or is_owner():
        return
    touched = set(meta) & _TAG_TIME_OWNER_ONLY_KEYS
    if touched:
        key = sorted(touched)[0]
        next_step = (
            f"propose via tag='{PROPOSED_TACTICAL}' instead, "
            "or run from a non-worker source (web:owner / cli)"
        )
        if key == "schedule":
            # gr632810: touching `schedule` on an EXISTING ref stays
            # owner-only at `tag()` even for the one-shot shape — a
            # worker converting someone else's live todo into a
            # self-retiring scheduled node (the root tags itself
            # STATUS:done on fire, bypassing the done-artifact guard)
            # is the demote-by-stealth edge the facet wall exists for.
            # The worker door is create-only: mint a fresh one-shot.
            next_step = (
                "mint a NEW todo with meta={'schedule': {'at': "
                "'<ISO-8601>'}} instead — a one-shot fire-at is "
                "worker-settable at create (gr632810); touching "
                "`schedule` on an existing ref is owner-only"
            )
        raise BadInput(
            f"meta.{key!r} is owner-only; the current source has worker authority",
            next=next_step,
        )


#: Agent-facing tier vocabulary (todo-surface-naming, approved
#: 2026-09-06): one ``meta.tier`` enum instead of asking writers to
#: reason in facet booleans ("worker_mintable=false means tactical").
#: The booleans stay the STORED form — every SQL read
#: (``_level_label``, nursery orphan walk, dispatch) is untouched;
#: ``tier`` is translated at the write boundary and never persisted.
TIER_TO_FACETS: dict[str, dict[str, bool]] = {
    "strategic": {META_ROTATION_ROOT: True, META_WORKER_MINTABLE: True},
    "tactical": {META_ROTATION_ROOT: False, META_WORKER_MINTABLE: False},
    "subtask": {META_ROTATION_ROOT: False, META_WORKER_MINTABLE: True},
}


def normalize_tier_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """Translate ``meta['tier']`` into the stored facet booleans.

    Runs BEFORE the facet guards on both ``put()`` and ``tag()``, so the
    owner-only gate sees the derived booleans and a worker writing
    ``tier='strategic'`` is rejected exactly like one writing
    ``rotation_root=True``. Explicit values are always written for both
    facets (a demotion must overwrite the old promotion). ``tier``
    itself never persists.
    """
    if not meta or "tier" not in meta:
        return meta
    tier = meta["tier"]
    if tier not in TIER_TO_FACETS:
        extra = (
            " ('recurring' is not a settable tier — it is derived from "
            "meta.schedule presence)"
            if tier == "recurring"
            else ""
        )
        raise BadInput(
            f"meta.tier {tier!r} is not a valid tier{extra}",
            options=sorted(TIER_TO_FACETS),
            next="tier='strategic' | 'tactical' | 'subtask'",
        )
    overlap = sorted(set(meta) & {META_ROTATION_ROOT, META_WORKER_MINTABLE})
    if overlap:
        raise BadInput(
            f"meta.tier conflicts with explicit facet key(s) {overlap} in "
            "the same write",
            next=(
                "pass tier= alone — it derives both "
                f"{META_ROTATION_ROOT}/{META_WORKER_MINTABLE}"
            ),
        )
    out = {k: v for k, v in meta.items() if k != "tier"}
    out.update(TIER_TO_FACETS[tier])
    return out


#: The closed set of keys ``tag(meta=...)`` is allowed to promote.
#: ``tag()`` is a post-creation *mutation* surface, not a general meta
#: bag — anything not on this list (notably ``deliver``, the cron-folded-into-recurring
#: push-notification target, and ``workspace``, the sandbox root) must
#: go through ``put()``/``create()``, which run their own validation.
#: Reject the whole call rather than silently dropping an unpromotable
#: key, so a caller never believes a write landed that didn't.
TAG_META_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        META_ROTATION_ROOT,
        META_WORKER_MINTABLE,
        "tier",  # normalized away before this check; listed for teaching
        "schedule",
        "llm_tier",
        "llm_select",
        "budget_usd",
        "rung",  # a roadmap rung's produces is updated on completion
        "fix",  # a code todo's prod-check line (td570413; check_fix_meta)
    }
)


def check_meta_keys_promotable(meta: dict[str, Any] | None) -> None:
    """Reject any ``tag(meta=...)`` key outside :data:`TAG_META_ALLOWED_KEYS`."""
    if not meta:
        return
    extra = set(meta) - TAG_META_ALLOWED_KEYS
    if extra:
        sorted_allowed = ", ".join(sorted(TAG_META_ALLOWED_KEYS))
        raise BadInput(
            f"meta key(s) {sorted(extra)} cannot be set via "
            'create {"path": "todo/tag"}; '
            f"the promotable allowlist is [{sorted_allowed}]",
            next=(
                'use create {"path": "todo/put"} to set other meta fields (e.g. deliver, '
                "workspace) at create time or via a full meta rewrite"
            ),
        )


#: The one meta.fix key a todo write may carry — the prod-check line the
#: ``gripe_autoclose`` pass runs on the gripe this todo ``fixes``
#: (td570413). The landed sha is not here: it comes from the todo's
#: ``landed:`` comment (land-notify's land record). ``check_failed_at``
#: appears inside the same dict but is worker-written, never agent-written.
_FIX_META_KEYS: frozenset[str] = frozenset({"check"})

_FIX_META_NEXT = (
    'create {"path": "todo/tag", "id": "<N>", "meta": {"fix": {"check": "<line>"}}} — the line '
    "is the gripe_autoclose grammar: "
    'read <kind> <id> contains "<substring>" · '
    "count <kind> [with <pred>…] <cmp> <n>"
)


def check_fix_meta(meta: dict[str, Any] | None) -> None:
    """Validate a ``meta.fix`` write on a todo (td570413).

    The code todo's prod-check line is the ``gripe_autoclose`` closed
    grammar, so ``parse_check`` must accept it at write time — same
    contract ``edit(kind='gripe', mode='fix', args={'check': …})``
    applies to the legacy gripe-side line. ``fix`` is a closed bag:
    ``{'check': '<line>'}`` to set, ``{'check': None}`` or ``None`` to
    clear; anything else refuses rather than landing a key nothing
    reads. Runs on both ``put()`` (create) and ``tag(meta=...)``.

    Note the write replaces the whole ``fix`` dict (``stamp_ref_meta``'s
    top-level ``meta ||`` merge), so re-tagging the line also clears
    the worker's ``check_failed_at`` marker — intended: a new line is
    a fresh evaluation with a fresh failure clock.
    """
    if not meta or "fix" not in meta:
        return
    fix = meta["fix"]
    if fix is None:
        return  # {'fix': None} clears the whole key
    if not isinstance(fix, dict):
        raise BadInput(
            "meta.fix must be a dict like {'check': '<line>'}, got "
            f"{type(fix).__name__}",
            next=_FIX_META_NEXT,
        )
    extra = set(fix) - _FIX_META_KEYS
    if extra:
        raise BadInput(
            f"meta.fix on a todo only carries 'check' (the prod-check "
            f"line), not {sorted(extra)} — the landed sha comes from the "
            "todo's landed: comment",
            next=_FIX_META_NEXT,
        )
    check = fix.get("check")
    if check is None:
        return  # {'check': None} clears the line
    if not isinstance(check, str):
        raise BadInput(
            f"meta.fix.check must be a string, got {type(check).__name__}",
            next=_FIX_META_NEXT,
        )
    # Lazy like handlers/_gripe_fix.py: workers sit below handlers in
    # the import order, so the grammar module loads at call time.
    from precis.workers.gripe_autoclose import CheckError, parse_check

    try:
        parse_check(check)
    except (CheckError, BadInput) as e:
        raise BadInput(
            f"meta.fix.check does not parse: {e}",
            next=_FIX_META_NEXT,
        ) from e


def check_memory_review_done(
    store: Store, todo_id: int, added: list[Tag], reason: str | None
) -> None:
    """Refuse ``STATUS:done`` on a ``memory-review`` todo while its review
    is unrecorded (gr759109).

    Every live memory the todo links ``raises-concern-about`` must carry a
    ``consider`` act whose ``payload.kg_review.verdict`` is ``ok|fixed``,
    recorded no earlier than the todo and against the memory's current
    content sha — a later edit voids the stamp, so the close re-asks for
    a fresh one. The stamp grammar and the ledger it lands in live one
    hop out: :mod:`precis.store.revision_context` (``KG_REVIEW_PREFIX``,
    :func:`parse_kg_review`) and the ``revisions.trust_acts`` ledger in
    :mod:`precis.store._review_ops`.

    ``reason='repo-check-unavailable: <why>'`` is the audited hop-out for
    the documented corroboration close: a review settled without the repo
    check cannot assert a kg-review verdict, so an explicit ``tag()``
    reason stands in for the stamp (a ``put`` close cannot carry one).
    """
    from precis.utils.memory_hubs import REVIEW_TAG

    done = Tag.closed("STATUS", "done")
    if done not in added:
        return
    current = store.tags_for(todo_id)
    if done in current or Tag.open(REVIEW_TAG) not in (*current, *added):
        return
    with store.tx() as conn:
        rows = conn.execute(
            "SELECT m.ref_id, m.trust_confidence = 'considered' AND EXISTS ("
            "SELECT 1 FROM revisions rev "
            "CROSS JOIN LATERAL jsonb_array_elements(rev.trust_acts) act "
            "WHERE rev.target_kind = 'ref' AND rev.target_id = m.ref_id "
            "AND rev.at >= t.created_at "
            "AND act->>'action' = 'consider' "
            "AND act->'payload'->'kg_review'->>'verdict' IN ('ok', 'fixed') "
            "AND act->>'expected_sha' = precis_target_sha('ref', m.ref_id)) "
            "FROM refs t JOIN links l ON l.src_ref_id = t.ref_id "
            "JOIN refs m ON m.ref_id = l.dst_ref_id "
            "WHERE t.ref_id = %s AND l.relation = 'raises-concern-about' "
            "AND m.kind = 'memory' AND m.retired_at IS NULL "
            "ORDER BY m.ref_id",
            (todo_id,),
        ).fetchall()
    if not rows:
        raise BadInput(
            "memory review has no live memory linked by raises-concern-about",
            next="link the memory under review or close with STATUS:won't-do",
        )
    # The documented corroboration fallback cannot assert a kg-review verdict.
    # Require an explicit, audited reason on tag(), separate from ordinary prose.
    prefix, _, explanation = (reason or "").partition(":")
    if prefix == "repo-check-unavailable" and explanation.strip():
        return
    missing = [f"me{memory_id}" for memory_id, stamped in rows if not stamped]
    if missing:
        raise BadInput(
            f"memory review needs a current kg-review trust stamp on {', '.join(missing)}",
            next='record create {"path": "memory/edit", "mode": "trust"} with confidence=\'considered\', '
            "the current expected_sha and reason='kg-review:<model>:<YYYY-MM-DD>:ok|fixed', "
            "then close the todo. If corroboration settled the review without the repo "
            'check, comment the evidence and use create {"path": "todo/tag", '
            '"id": "<id>", "add": ["STATUS:done"], '
            '"reason": "repo-check-unavailable: <why>"}',
        )


def check_status_done_artifact(
    store: Store,
    ref_id: int,
    add: list[str] | None,
) -> None:
    """Reject ``STATUS:done`` from worker sources when no artifact landed.

    The planner-coroutine cascade can "cheat" by tagging itself
    ``STATUS:done`` without producing any durable output. The parent then moves on
    without the deliverable. Workers must leave evidence before closing.

    Evidence is any one of:

    * **A memory or draft chunk produced by the todo** and linked
      to it with ``derived-into`` or its inverse ``derived-from``.
    * **A citation minted that points at this todo** — any
      ``kind='citation'`` ref linked from this todo or sharing its
      project tag.
    * **A successful child job** under this todo — at least one
      ``kind='job'`` ref with ``STATUS='succeeded'``.
    * **All live child todos are done** — the parent's role is
      stitching, not writing; if its children resolved, it can close.

    Owner callers pass straight through — the owner can declare
    anything done manually. Workers are bound by the evidence rule.

    Wired into ``TodoHandler.tag`` so it fires on every tag-add by
    workers. Raises :class:`BadInput` when evidence is absent so the
    LLM sees a structured "no, you didn't do the work yet" rather
    than the tag silently sticking.
    """
    if is_owner():
        return
    if not add or "STATUS:done" not in add:
        return
    with store.pool.connection() as conn:
        # 1. Successful child job under this todo?
        cur = conn.execute(
            """
            SELECT 1 FROM refs c
              JOIN ref_tags rt ON rt.ref_id = c.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE c.parent_id = %s
               AND c.kind = 'job'
               AND c.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'succeeded'
             LIMIT 1
            """,
            (ref_id,),
        ).fetchone()
        if cur:
            return
        # 2. All live child todos are STATUS:done / won't-do (stitching role)?
        cur = conn.execute(
            """
            SELECT count(*) FILTER (WHERE c.kind = 'todo' AND c.retired_at IS NULL
                                     AND COALESCE(
                                       (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                                         WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                                       'open'
                                     ) NOT IN ('done', 'won''t-do')) AS open_kids,
                   count(*) FILTER (WHERE c.kind = 'todo' AND c.retired_at IS NULL) AS total_kids
              FROM refs c WHERE c.parent_id = %s
            """,
            (ref_id,),
        ).fetchone()
        assert cur is not None
        open_kids = int(cur[0] or 0)
        total_kids = int(cur[1] or 0)
        if total_kids > 0 and open_kids == 0:
            return
        # 3. Citation minted under the same project tag?
        cur = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM refs cit
                  JOIN ref_tags rt_cit ON rt_cit.ref_id = cit.ref_id
                  JOIN tags t_cit ON t_cit.tag_id = rt_cit.tag_id
                 WHERE cit.kind = 'citation'
                   AND cit.retired_at IS NULL
                   AND t_cit.namespace = 'OPEN'
                   AND t_cit.value LIKE 'project:%%'
                   AND t_cit.value IN (
                       SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = %s AND t.namespace = 'OPEN'
                           AND t.value LIKE 'project:%%'
                   )
                   AND cit.created_at > now() - interval '24 hours'
            )
            """,
            (ref_id,),
        ).fetchone()
        if cur and cur[0]:
            return
        # 4. Mesh output linked to this specific todo?
        cur = conn.execute(
            """
            SELECT 1
              FROM (
                  SELECT dst_ref_id AS output_ref, dst_chunk_id AS output_chunk
                    FROM links WHERE src_ref_id = %s AND relation = 'derived-into'
                  UNION ALL
                  SELECT src_ref_id, src_chunk_id
                    FROM links WHERE dst_ref_id = %s AND relation = 'derived-from'
              ) outputs
              JOIN refs r ON r.ref_id = outputs.output_ref
             WHERE r.retired_at IS NULL
               AND (r.kind = 'memory'
                    OR (r.kind = 'draft' AND outputs.output_chunk IS NOT NULL))
             LIMIT 1
            """,
            (ref_id, ref_id),
        ).fetchone()
        if cur:
            return
    raise BadInput(
        f"STATUS:done rejected on todo id={ref_id}: no artifact found "
        "(no linked memory or draft chunk, no recent project citation, no successful child job, "
        "no resolved child todos)",
        next=(
            "link from this todo to the produced memory or draft chunk with rel='derived-into' "
            'OR create {"path": "citation/put", "text": "<claim>", "source_handle": "..."} '
            'OR mint subtasks via create {"path": "todo/put", "meta": {"llm_tier": "<model>"}} '
            "and let them resolve. Yield via ask-user:<question> if blocked. "
            "Halt via halt:<reason> if structurally stuck. STATUS:done means "
            "your deliverable EXISTS — not that you thought about it."
        ),
    )


def check_halt_remove(remove: list[str] | None) -> None:
    """Reject ``remove=['halt']`` / ``halt:<reason>`` from worker sources.

    Asymmetric to the level-gradient guard: workers MAY add ``halt`` /
    ``halt:<reason>`` (an escalation — "I think this needs human eyes,"
    or a self-imposed brake like ``halt:cost-cap``) but only the owner
    may remove it (the resume decision). Adds are unrestricted so a
    worker that hits something it can't handle can stop the bleeding
    without waiting for human attention.

    The doable view and dispatch worker both honour ``halt`` /
    ``halt:*`` via the shared ``_DOABLE_EXCLUSION_TAGS`` registry in
    ``_todo_views``; this guard just protects the resume edge.
    """
    if is_owner():
        return
    if not remove:
        return
    for t in remove:
        if t == "halt" or t.startswith("halt:"):
            raise BadInput(
                f"removing {t!r} is owner-only; workers may add halt but not clear it",
                next=(
                    "the halt marker is the owner's resume edge — run from "
                    "a non-worker source (web:owner / cli) to lift it"
                ),
            )


# ── ref-level authority check (delete / re-parent) ─────────────────


def check_owner_only_ref(store: Store, ref_id: int) -> None:
    """Reject a destructive op on a ref carrying an owner-only level.

    Called from ``delete`` and from any future ``re-parent`` path —
    workers must not soft-delete strategic / tactical refs. Owner
    callers pass straight through. The reverse check (workers can
    delete their own subtasks) is the default; this function is the
    veto, not the gate.
    """
    if is_owner():
        return
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT COALESCE((meta->>%s)::boolean, false) AS rotation_root,
                   COALESCE((meta->>%s)::boolean, true) AS worker_mintable
              FROM refs WHERE ref_id = %s
            """,
            (META_ROTATION_ROOT, META_WORKER_MINTABLE, ref_id),
        ).fetchone()
    if row is None:
        return
    rotation_root, worker_mintable = bool(row[0]), bool(row[1])
    if rotation_root or not worker_mintable:
        tier = "strategic" if rotation_root else "tactical"
        raise BadInput(
            f"todo id={ref_id} is {tier!r} (owner-only)",
            next="run this from a non-worker source (web:owner / cli)",
        )


# ── builtin (Watches umbrella, etc.) ───────────────────────────────


def check_not_builtin(store: Store, ref_id: int) -> None:
    """Reject destructive ops on refs flagged ``meta.builtin`` non-null.

    Slice 4 footgun protection: the seeded Watches umbrella root
    carries ``meta.builtin='watches-root'`` and would orphan every
    recurring beneath it if deleted. Any future seeded "folder" ref
    (a structural anchor the system depends on) carries the same
    marker and gets the same protection — the check is on the
    presence of the key, not on a specific value, so adding new
    builtins doesn't need a new guard.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'builtin' FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    if row is None:
        return
    builtin = row[0]
    if builtin:
        raise BadInput(
            f"todo id={ref_id} is the {builtin!r} builtin and cannot be deleted",
            next=(
                "this ref is a structural anchor (e.g. the Watches umbrella). "
                "If you really need to retire it, clear meta.builtin first "
                "via an explicit DB write."
            ),
        )


# ── schedule (Slice 4) ─────────────────────────────────────────────


def check_schedule_in_meta(meta: dict[str, object] | None):
    """Validate ``meta.schedule`` if present; return the canonical block.

    Returns ``None`` when no schedule is set. Returns the parsed
    :class:`~precis.workers.schedule.parse.Schedule` so the handler can
    rewrite ``meta.schedule`` to its canonical form (``every:``
    shorthand translated to cron) before persistence. Raises
    :class:`BadInput` on any malformed input.

    Kept here next to the level-recurring guard so the two pieces of
    Slice 4 write-time policy live together.
    """
    if not meta:
        return None
    spec = meta.get("schedule")
    if spec is None:
        return None
    # Local import — workers and handlers are imported in either order
    # depending on the entry point, and the parser module is the
    # leaf, so this stays cycle-safe.
    from precis.workers.schedule.parse import validate_schedule

    return validate_schedule(spec)


# ── deliver (cron-folded-into-recurring — folded from kind='cron') ───────────────────


def check_deliver_in_meta(meta: dict[str, object] | None) -> dict[str, str] | None:
    """Validate ``meta.deliver`` if present; return the canonical block.

    ``meta.deliver = {'target': 'conv:discord/<g>/<c>/<t>'}`` marks a
    recurring todo (``meta.schedule`` set — or one of its ticks) for
    **push** delivery —
    a synthetic prompt fired at asa_bot via ``pg_notify('precis.cron', ...)``
    — instead of (or as well as, for a folder-level automation) minting a
    subtask into the doable queue. This is the delivery-address field the
    retired ``kind='cron'`` push mechanism was folded onto.

    Returns ``None`` when no deliver target is set. Raises
    :class:`BadInput` on a malformed shape.
    """
    if not meta:
        return None
    spec = meta.get("deliver")
    if spec is None:
        return None
    if not isinstance(spec, dict):
        raise BadInput(
            f"meta.deliver must be a dict, got {type(spec).__name__}",
            next="meta={'deliver': {'target': 'conv:discord/<g>/<c>/<t>'}}",
        )
    extra = set(spec) - {"target"}
    if extra:
        raise BadInput(
            f"unknown meta.deliver keys: {sorted(extra)}",
            options=["target"],
        )
    target = spec.get("target")
    if not isinstance(target, str) or not target.strip():
        raise BadInput(
            "meta.deliver.target is required (where to push the synthetic prompt)",
            next="meta={'deliver': {'target': 'conv:discord/<g>/<c>/<t>'}}",
        )
    return {"target": target.strip()}


#: ``claimed-by:`` lease constants (shared with the exclusion clause in
#: :mod:`precis.todo.views` and the expiry stamp in
#: :meth:`TodoHandler._after_tag_mutation`).
CLAIM_PREFIX = "claimed-by:"
CLAIM_TTL_HOURS = 4


def check_claim_takeover(
    store: Store,
    ref_id: int,
    add: list[str] | None,
    *,
    kind: str = "todo",
    elsewhere: str = "pick another leaf from view='doable'",
) -> None:
    """CAS guard: reject claiming a leaf whose live lease another holds.

    ``claimed-by:<handle>`` is a *lease*, not a permanent mark — the tag
    row carries ``expires_at`` (stamped ``now() + CLAIM_TTL_HOURS`` by
    ``_after_tag_mutation``; re-claiming refreshes it). This guard makes
    the claim a compare-and-set for worker sources: a second claimer
    hitting a live, differently-held lease gets a BadInput naming the
    holder instead of silently double-claiming (the pre-lease behaviour
    — two open tags coexisting, both agents believing they own the
    leaf). Expired leases and legacy rows (``expires_at IS NULL`` —
    minted before the lease semantics) are free to take over, and owner
    sources always may. Gripes take the same lease (gr541800):
    ``kind``/``elsewhere`` only reword the refusal.
    """
    claims = [
        t for t in (add or []) if isinstance(t, str) and t.startswith(CLAIM_PREFIX)
    ]
    if not claims:
        return
    if len(set(claims)) > 1:
        raise BadInput(
            "pass at most one claimed-by: tag per call",
            next=render_verb("tag", kind, id=ref_id, add=[str(claims[-1])]),
        )
    holder = claims[0]
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
            " WHERE rt.ref_id = %s AND t.namespace = 'OPEN'"
            "   AND t.value LIKE 'claimed-by:%%' AND t.value <> %s"
            "   AND rt.expires_at IS NOT NULL AND rt.expires_at > now()"
            " LIMIT 1",
            (ref_id, holder),
        ).fetchone()
    if row is not None and not is_owner():
        current = str(row[0])[len(CLAIM_PREFIX) :]
        raise BadInput(
            f"{kind} id={ref_id} is already claimed by {current!r} (live lease)",
            next=(
                f"{elsewhere}, or retry later — a "
                f"claim lease expires {CLAIM_TTL_HOURS}h after its last "
                "re-assert; owner sources may take over by re-claiming"
            ),
        )


def stamp_claim_lease(conn: Any, ref_id: int, added: list[Any]) -> bool:
    """Lease upkeep for a freshly-(re)added ``claimed-by:<x>``, run on the
    tag write's connection (``_after_tag_mutation``).

    The new holder becomes the *only* claim row (other holders' rows —
    expired, or overridden by an owner source — are dropped) and gets its
    lease stamped ``expires_at = now() + CLAIM_TTL_HOURS``. ``add_tag``'s
    ON CONFLICT path resets ``expires_at`` to NULL on a re-add, so this
    stamp is what makes re-claiming *extend* the lease. Returns whether a
    claim was in ``added``.
    """
    claim_vals = [str(t) for t in added if str(t).startswith(CLAIM_PREFIX)]
    if not claim_vals:
        return False
    holder = claim_vals[-1]
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%' AND t.value <> %s",
        (ref_id, holder),
    )
    conn.execute(
        "UPDATE ref_tags rt"
        "   SET expires_at = now() + make_interval(hours => %s)"
        "  FROM tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN' AND t.value = %s",
        (CLAIM_TTL_HOURS, ref_id, holder),
    )
    return True


def release_claims(conn: Any, ref_id: int) -> None:
    """Drop every ``claimed-by:`` row on ``ref_id`` — a finished ref does
    not accumulate stale leases."""
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%'",
        (ref_id,),
    )


__all__ = [
    "BREAKER_META_KEY",
    "CLAIM_PREFIX",
    "CLAIM_TTL_HOURS",
    "MAX_DEPTH",
    "META_ROTATION_ROOT",
    "META_WORKER_MINTABLE",
    "PROPOSED_TACTICAL",
    "REVIEW_WAIT_PREFIX",
    "TAG_META_ALLOWED_KEYS",
    "TIER_TO_FACETS",
    "ask_answer_refusal",
    "check_budget_usd_meta",
    "check_claim_takeover",
    "check_deliver_in_meta",
    "check_depth_under",
    "check_executor_tag",
    "check_facets_on_create",
    "check_facets_on_tag",
    "check_fix_meta",
    "check_halt_remove",
    "check_llm_select_meta",
    "check_llm_tier_meta",
    "check_meta_keys_promotable",
    "check_no_cycle",
    "check_not_builtin",
    "check_owner_only_ref",
    "check_parent_exists",
    "check_recurring_params_edit",
    "check_reparent_depth",
    "check_schedule_in_meta",
    "check_status_done_artifact",
    "has_auto_run_signal",
    "is_owner",
    "normalize_tier_meta",
    "release_claims",
    "stamp_claim_lease",
    "strategic_lacks_auto_run",
    "todo_root_sql",
]
