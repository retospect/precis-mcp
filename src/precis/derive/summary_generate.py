"""Shared gated generation and repair turns for llm-v1 summaries."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from precis.derive.summary_prompt import (
    _BRIEF_OVERRUN_PREFIX,
    GIST_REPAIR_ATTEMPTS,
    _Claimed,
    _reject_reason,
    _repair_message,
    parse_summary,
)
from precis.liveness import drain_requested
from precis.utils.llm.router import DispatchClient

log = logging.getLogger("precis.workers.llm_summarize")

#: Completion cap the worker's router client pins for a summary call. The
#: ``LlmConfig`` default (220) is fine for a non-reasoning model but a
#: reasoning one (local glm) spends all of it thinking and returns empty
#: content with ``finish_reason=length``. The gist stays short;
#: this is headroom. A pinned cap wins over a chain rung's ``max_tokens``, so
#: keep it at or above the largest rung value in ``llm.op.llm_summarize``.
SUMMARIZE_DISPATCH_MAX_TOKENS = 1600


def _complete_gated(
    client: Any,
    messages: list[dict[str, str]],
    *,
    gate: Callable[[Any], bool | str],
) -> Any:
    """``client.complete`` with the hard gate threaded in when the client
    routes: a :class:`DispatchClient` stamps ``features.gate_verdict`` on
    the attempt's row (and a multi-rung chain escalates the rejection);
    a bare ``LlmClient`` just completes, as it always has."""
    if isinstance(client, DispatchClient):
        return client.complete(messages, accept=gate)
    return client.complete(messages)


def _result_model(client: Any, result: Any) -> str | None:
    """The model name a completion result carries, for logs and health.

    Preference order: the router's ``LlmResult.model`` (the booked model
    of the rung that actually ran), the wire-observed ``response_model``
    / ``observed.model`` (what the backend says served it), then the
    client's own configured model. ``None`` when nothing reports one —
    the caller logs ``model=unreported`` rather than guessing.
    """
    for attr in ("model", "response_model"):
        m = getattr(result, attr, None)
        if isinstance(m, str) and m:
            return m
    observed = getattr(result, "observed", None)
    if isinstance(observed, dict):
        m = observed.get("model")
        if isinstance(m, str) and m:
            return m
    if hasattr(client, "_config"):
        from precis.workers.llm_summarize import LlmClient

        if isinstance(client, LlmClient):
            return client._config.model
    m = getattr(client, "model", None)
    return m if isinstance(m, str) and m else None


@dataclass
class _Gen:
    """One rung's gated generation sequence (first candidate + repair
    turns): the passing candidate, or the terminal rejection with its
    first + last trip reasons. ``drained`` marks a mid-sequence SIGTERM
    stop — the lease stays for the reaper. ``model`` is the name the
    FIRST result reported (``_result_model``) — the rung
    ``first_reason``'s verdict belongs to, so ``_RungHealth`` attributes
    the overrun to the model that produced it. ``last_model`` is the
    name the terminal-rejection result reported — a router can serve a
    different model on a repair turn mid-sequence, and the refusal log
    must name the model that actually failed, not the first."""

    summary: str | None = None
    total_tokens: int | None = None
    first_reason: str | None = None
    reason: str | None = None
    drained: bool = False
    model: str | None = None
    last_model: str | None = None


def _gen(
    client: Any,
    messages: list[dict[str, str]],
    *,
    claim: _Claimed,
    gate: Callable[[Any], bool | str],
    may_escalate: bool = False,
) -> _Gen:
    """One rung's generation sequence: the first candidate plus up to
    :data:`GIST_REPAIR_ATTEMPTS` repair turns, each dispatched under
    ``gate`` so its attempt's row records the verdict. Returns the
    passing candidate, ``drained``, or the terminal rejection reason.

    ``may_escalate`` says the caller has a bigger rung wired: a first
    candidate rejected as :data:`_BRIEF_OVERRUN_PREFIX` then skips the
    repair turns and returns the rejection — the rung cannot compress
    to the gist budget, so re-prompting it re-bills the same failure
    (output contract) and the caller escalates instead. ``False`` keeps the
    repair loop exactly as before."""
    result = _complete_gated(client, messages, gate=gate)
    model = _result_model(client, result)
    # The model that produced the candidate under review — refreshed per
    # repair turn so each warning names its own attempt's model, while
    # ``model`` stays the first result's for ``_RungHealth`` attribution
    # (a router can switch rungs mid-sequence).
    attempt_model = model
    summary = parse_summary(result.text)
    reason = _reject_reason(summary, claim.text, cited_ids=claim.cited_ids)
    if reason is None:
        return _Gen(summary=summary, total_tokens=result.total_tokens, model=model)
    first_reason = reason
    log.warning(
        "llm_summarize: chunk_id=%s candidate rejected (%s) model=%s: %r",
        claim.chunk_id,
        reason,
        attempt_model or "unreported",
        summary[:80],
    )
    if may_escalate and reason.startswith(_BRIEF_OVERRUN_PREFIX):
        return _Gen(reason=reason, first_reason=first_reason, model=model)
    convo = list(messages)
    for _repair in range(GIST_REPAIR_ATTEMPTS):
        if _repair:
            log.warning(
                "llm_summarize: chunk_id=%s candidate rejected (%s) model=%s: %r",
                claim.chunk_id,
                reason,
                attempt_model or "unreported",
                summary[:80],
            )
        if drain_requested():
            return _Gen(drained=True, first_reason=first_reason, model=model)
        convo += [
            {"role": "assistant", "content": result.text},
            _repair_message(reason),
        ]
        result = _complete_gated(client, convo, gate=gate)
        attempt_model = _result_model(client, result)
        summary = parse_summary(result.text)
        reason = _reject_reason(summary, claim.text, cited_ids=claim.cited_ids)
        if reason is None:
            return _Gen(
                summary=summary,
                total_tokens=result.total_tokens,
                first_reason=first_reason,
                model=model,
            )
    return _Gen(
        reason=reason,
        first_reason=first_reason,
        model=model,
        last_model=attempt_model,
    )
