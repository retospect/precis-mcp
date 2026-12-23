"""Shared gated generation and repair turns for llm-v1 summaries."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from precis.derive.summary_prompt import (
    GIST_REPAIR_ATTEMPTS,
    GistRejectedError,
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
    """The model name a completion result carries, for rejection logs.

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
        from precis.utils.llm.local_client import LlmClient

        if isinstance(client, LlmClient):
            return client._config.model
    m = getattr(client, "model", None)
    return m if isinstance(m, str) and m else None


class SummaryInterrupted(Exception):
    """The worker stopped while a rejected summary was awaiting repair."""


def generate(
    client: Any,
    messages: list[dict[str, str]],
    *,
    claim: _Claimed,
    gate: Callable[[Any], bool | str],
    stopped: Callable[[], bool] | None = None,
) -> str:
    """Apply the same contract to the initial response and each repair."""
    for attempt in range(GIST_REPAIR_ATTEMPTS + 1):
        result = _complete_gated(client, messages, gate=gate)
        summary = parse_summary(result.text)
        reason = _reject_reason(summary, claim.text, cited_ids=claim.cited_ids)
        if reason is None:
            return summary
        log.warning(
            "llm_summarize: candidate rejected (%s) model=%s",
            reason,
            _result_model(client, result) or "unreported",
        )
        if attempt == GIST_REPAIR_ATTEMPTS:
            raise GistRejectedError(reason)
        if drain_requested() or (stopped is not None and stopped()):
            raise SummaryInterrupted("Summary generation interrupted before repair")
        messages = [
            *messages,
            {"role": "assistant", "content": result.text},
            _repair_message(reason),
        ]
    raise AssertionError("Summary attempt count must be positive")
