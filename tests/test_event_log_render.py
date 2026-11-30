"""``rate_limited`` fetcher events name their provider and limiter (gr491589)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import pytest

from precis.handlers._event_log_render import _summarise
from tests._refs import insert_gripe

if TYPE_CHECKING:
    from precis.runtime import PrecisRuntime


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"arxiv": "2401.00001", "provider": "arxiv", "limiter": "shared"},
            "arXiv rate limit hit (limiter=shared)",
        ),
        (
            {"doi": "10.1/x", "provider": "crossref", "limiter": "shared"},
            "Crossref rate limit hit (limiter=shared)",
        ),
        (
            {"doi": "10.1/x", "provider": "openalex", "limiter": "shared"},
            "OpenAlex rate limit hit (limiter=shared)",
        ),
        # Legacy Unpaywall HTTP 429: no provider, no limiter.
        ({"doi": "10.1/x", "retry_after": "60"}, "Unpaywall rate limit hit"),
    ],
)
def test_rate_limited_names_provider_and_limiter(
    payload: dict[str, str], expected: str
) -> None:
    assert _summarise("fetcher:fetch_oa", "rate_limited", payload, None) == expected


def test_rate_limited_unknown_provider_shows_raw_key() -> None:
    payload = {"provider": "zenodo", "limiter": "shared"}
    assert (
        _summarise("fetcher:fetch_oa", "rate_limited", payload, None)
        == "zenodo rate limit hit (limiter=shared)"
    )


def test_job_minted_renders_handle_not_bare_id() -> None:
    """gr769707: a bare ``job_id=N`` in the todo log taught callers to
    paste N into ``get(kind='todo', id=N)`` — the summary must carry the
    ``jo<N>`` handle instead."""
    payload = {
        "job_id": 753644,
        "job_type": "taproot_backfill",
        "executor": "claude_inproc",
    }
    for source in ("minter", "dispatch", "plan_dispatch"):
        assert (
            _summarise(source, "job-minted", payload, None)
            == "jo753644 taproot_backfill executor=claude_inproc"
        )


def test_job_minted_unknown_id_falls_back_to_raw() -> None:
    payload = {"job_id": "abc", "job_type": "taproot_backfill"}
    assert (
        _summarise("minter", "job-minted", payload, None)
        == "job_id='abc' taproot_backfill"
    )


def test_job_minted_unicode_digit_id_falls_back_to_raw() -> None:
    """``'²'``.isdigit() is True but ``int('²')`` raises — the renderer
    must show the raw id, not fail the whole log read."""
    payload = {"job_id": "²", "job_type": "taproot_backfill"}
    assert (
        _summarise("minter", "job-minted", payload, None)
        == "job_id='²' taproot_backfill"
    )


def test_job_minted_summary_stays_one_line_and_bounded() -> None:
    """The job-minted arm shares the one-line, 384-character contract:
    multiline values and a large raw-id fallback must not break the
    table row."""
    payload = {
        "job_id": "x" * 500,
        "job_type": "taproot\nbackfill",
        "executor": "claude_inproc",
    }
    summary = _summarise("minter", "job-minted", payload, None)
    assert "\n" not in summary
    assert len(summary) <= 384


@pytest.mark.parametrize("kind", ["todo", "gripe", "quest", "memory", "llm", "job"])
@pytest.mark.parametrize(
    "reason",
    ["Long ruling: " + "漢" * 8000, "Escaped ruling: " + '\t\n\\"' * 400 + "END"],
)
def test_log_recovers_the_stored_retag_reason(
    runtime_with_store: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    reason: str,
) -> None:
    # td821302 review: the continuation must reach the drilldown on the
    # kinds whose get owns an ``offset`` — gripe's ``/holds`` kwarg and
    # quest's declared args= key — so the paging key is ``payload_offset``.
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "4096")
    runtime = runtime_with_store
    store = runtime.hub.live_store
    if kind == "gripe":
        ref = insert_gripe(store, "Retag audit")
    else:
        ref = store.insert_ref(kind=kind, slug=None, title="Retag audit")
    runtime.dispatch(
        "tag", {"kind": kind, "id": ref.id, "add": ["audit"], "reason": reason}
    )
    (event,) = store.events_for(ref.id, source="agent", event="retagged")
    log_args = {"kind": kind, "id": ref.id, "view": "log"}
    log = runtime.dispatch("get", log_args)
    assert "retagged" in log
    assert "event_id" in log
    assert f"args={{'event_id': {event.event_id}}}" in log

    offset = 0
    pages: list[str] = []
    while True:
        page = runtime.dispatch(
            "get",
            {
                **log_args,
                "__extras__": {
                    "event_id": event.event_id,
                    "payload_offset": offset,
                },
            },
        )
        match = re.search(r"payload characters (\d+):(\d+) of (\d+)\n", page)
        assert match is not None, page
        start, end, total = map(int, match.groups())
        assert start == offset < end <= total
        pages.append(page[match.end() : match.end() + end - start])
        if end == total:
            break
        assert f"'payload_offset': {end}" in page
        offset = end

    assert json.loads("".join(pages))["reason"] == reason
    if len(reason) > 2000:
        assert len(pages) > 1
