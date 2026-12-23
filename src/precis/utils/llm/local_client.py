"""OpenAI-compatible chat completions used by the local and remote router rungs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from precis.utils.llm.openai_tools import HttpTransport as Transport
from precis.utils.llm.openai_tools import _UrllibTransport


@dataclass(frozen=True)
class LlmConfig:
    """Connection and sampling defaults for the loopback summarizer alias."""

    url: str = "http://127.0.0.1:4000/v1"
    model: str = "summarizer"
    api_key: str = "dummy"  # loopback litellm has no master_key
    max_tokens: int = 220
    # None omits the field, leaving the choice to the provider.
    temperature: float | None = 0
    timeout: float = 120.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> LlmConfig:
        e = env if env is not None else dict(os.environ)
        return cls(
            url=e.get("PRECIS_SUMMARIZE_LLM_URL") or cls.url,
            model=e.get("PRECIS_SUMMARIZE_MODEL") or cls.model,
            api_key=e.get("PRECIS_SUMMARIZE_LLM_KEY") or cls.api_key,
            max_tokens=int(e.get("PRECIS_SUMMARIZE_MAX_TOKENS") or cls.max_tokens),
            timeout=float(e.get("PRECIS_SUMMARIZE_TIMEOUT") or cls.timeout),
        )


@dataclass
class LlmResult:
    """A completion plus its token accounting.

    ``prompt_tokens`` / ``completion_tokens`` carry the OpenAI ``usage`` split
    so the router can price an OSS/OpenRouter call (which reports tokens, not
    dollars) via :mod:`precis.budget.pricing`. ``None`` when the backend omits
    the field. ``cost_usd`` carries a provider-returned dollar cost when one is
    present (OpenRouter reports ``usage.cost``); the router prefers it over the
    token-table estimate.
    """

    text: str
    total_tokens: int | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    #: The choice's ``finish_reason``, whether the message carried
    #: ``tool_calls`` and whether it carried an explicit ``refusal`` — lets a
    #: caller tell an empty-but-fine reply from an empty completion with
    #: nothing usable (gr464672).
    finish_reason: str | None = None
    has_tool_calls: bool = False
    has_refusal: bool = False
    #: Wire-reported identity: the response body's ``model``/``provider``
    #: fields, when the backend returns them (OpenRouter stamps both; a
    #: plain local server may return neither). Read by the router into
    #: ``LlmResult.observed`` — the logged *observed* identity, kept apart
    #: from the requested/booked one. ``None`` when unreported.
    response_model: str | None = None
    response_provider: str | None = None


class LlmClient:
    """OpenAI ``/v1/chat/completions`` client."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        transport: Transport | None = None,
        limiter_row: str | None = None,
    ) -> None:
        self._config = config
        # ``limiter_row`` names the provider-entry limiter row
        # (``llm:<profile>:rate``) a profile-pinned dispatch parks and
        # counts refusals on, instead of the shared ``host:<netloc>``
        # row — one login route's 429 must not park its siblings
        # (gr595548).
        self._transport: Transport = transport or _UrllibTransport(
            limiter_row=limiter_row
        )

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        extra_body: dict[str, Any] | None = None,
    ) -> LlmResult:
        """POST ``messages`` and return the assistant text + usage.

        ``extra_body`` is merged into the request payload — the seam the router
        uses to pin an OpenRouter variant (``provider:{order,quantizations,…}`` +
        ``reasoning:{effort}``, gripe 162624) without this client knowing about
        booking. Absent on the loopback / summarizer path.

        Raises on transport error or a malformed response so the pass
        marks the chunk failed and moves on.
        """
        url = self._config.url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": messages,
            "max_tokens": self._config.max_tokens,
        }
        # `None` omits the field entirely (the provider's own default) — the
        # Capability tiers + placement chains gen-param passthrough's MEDIUM/BIG/FRONTIER-tier default.
        # The class default (0) reproduces this client's previous hardcoded
        # `"temperature": 0` for every caller that doesn't override it.
        if self._config.temperature is not None:
            payload["temperature"] = self._config.temperature
        if extra_body:
            payload.update(extra_body)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
        }
        body = self._transport.post_json(
            url, payload, headers=headers, timeout=self._config.timeout
        )
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:  # pragma: no cover - defensive
            raise RuntimeError(f"summarizer returned no completion: {body!r}") from exc
        # A reasoning model can return null / omitted `content` (its output lands
        # in a separate `reasoning` field, or the token budget was spent before
        # any content). Normalize to "" — NOT the old str(None) = "None", a
        # 4-char pseudo-answer that slipped past every empty-check (parse_summary
        # saw a non-blank string; classify's JSON extract choked on it) and
        # failed silently while the HTTP call looked clean. As "" it flows into
        # each caller's existing empty-handling: the summarize pass's
        # parse_summary raises EmptySummaryError (its transient in-place retry),
        # and classify's JSON extraction cleanly yields no value.
        content = message.get("content") if isinstance(message, dict) else None
        text = content if isinstance(content, str) else ""
        usage = body.get("usage") or {}
        total = usage.get("total_tokens")
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        # OpenRouter returns a real dollar cost in ``usage.cost`` (some
        # deployments at the top level); prefer it over the token-table
        # estimate. Absent on the loopback proxy / plain OpenAI wire.
        cost = usage.get("cost")
        if cost is None:
            cost = body.get("cost")
        # Wire-reported identity (observed, never the request's model pin).
        resp_model = body.get("model")
        resp_provider = body.get("provider")
        return LlmResult(
            text=str(text),
            total_tokens=int(total) if total is not None else None,
            prompt_tokens=int(prompt) if prompt is not None else None,
            completion_tokens=int(completion) if completion is not None else None,
            cost_usd=float(cost) if cost is not None else None,
            finish_reason=_finish_reason(body),
            has_tool_calls=isinstance(message, dict)
            and bool(message.get("tool_calls")),
            has_refusal=isinstance(message, dict) and bool(message.get("refusal")),
            response_model=resp_model if isinstance(resp_model, str) else None,
            response_provider=(
                resp_provider if isinstance(resp_provider, str) else None
            ),
        )


def _finish_reason(body: dict[str, Any]) -> str | None:
    fr = body["choices"][0].get("finish_reason")
    return fr if isinstance(fr, str) else None
