"""Validate job parents and settings when a caller enqueues a job."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput, NotFound
from precis.store._todo_sql import todo_root_sql
from precis.todorows import identity as todorow_identity
from precis.utils import handle_registry
from precis.utils.llm.router import PLANNER_MODEL_ALIASES as _PLANNER_ALIASES

if TYPE_CHECKING:
    from precis.store import Store
_LLM_TIER_VALUES: frozenset[str] = frozenset(_PLANNER_ALIASES)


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


_LLM_SELECT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"placement", "thinking", "effort", "temperature"}
)
_LLM_SELECT_PLACEMENT_VALUES: frozenset[str] = frozenset({"local", "cloud"})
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


def _caller_source() -> str:
    """Return the caller's source identity, lower-cased and stripped.

    Reads ``PRECIS_SOURCE`` from the environment. The deployment
    pattern (precis-web-plan, asa-bot modes) is to set this once per
    process. Defaults to ``cli`` so an interactive ``precis`` session
    or a unit test runs as owner.
    """
    return (os.environ.get("PRECIS_SOURCE") or "cli").strip().lower()


ASK_KINDS: tuple[str, ...] = ("design-verdict", "ruling", "approval")
_ASK_KEYS: frozenset[str] = frozenset({"kind", "options", "blocks", "context"})
_ASK_NEXT = 'create {"path": "todo/put", "text": "<the question>", "tags": ["ask-user"], "meta": {"ask": {"kind": "ruling", "options": ["yes", "no"], "blocks": "<td<id>|nothing>", "context": "<short>"}}}'
_ASK_OPTION_CAP = 200
_ASK_CONTEXT_CAP = 600
_ASK_MAX_OPTIONS = 12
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
        row = todorow_identity.parent_record_identity(conn, parent_id=parent_id)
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


__all__ = [
    "check_ask_meta",
    "check_job_parent_exists",
    "check_llm_select_meta",
    "check_llm_tier_meta",
    "todo_root_sql",
]
