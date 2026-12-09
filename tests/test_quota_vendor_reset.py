"""gr8888343 part 3: the codex usage-limit notice's own reset is parsed.

Fixture: the codex session log line of job.run 8888280 (9 Dec 2026
14:40Z), quoted in the gripe — "ERROR: You've hit your usage limit ... try
again at Dec 10th, 2026 7:31 AM." — and the codex TUI banner form
"resets at 07:31 on 10 Dec". Before, neither matched a reset wording, so
the park used the fixed two-hour estimate and the lane was retried hourly
through the night. The claude and API wordings are unchanged.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from precis.utils.llm import quota
from precis.utils.llm.failure import classify_text
from precis.workers.job_types import run_slice

NOW = datetime(2026, 12, 9, 14, 40, tzinfo=UTC)
RESET = datetime(2026, 12, 10, 7, 31, tzinfo=UTC)

CODEX_LOG_LINE = (
    "ERROR: You've hit your usage limit ... try again at Dec 10th, 2026 7:31 AM."
)
CODEX_TUI_BANNER = "You've hit your usage limit · resets at 07:31 on 10 Dec"


@pytest.mark.parametrize("text", [CODEX_LOG_LINE, CODEX_TUI_BANNER])
def test_codex_notice_parses_to_its_named_reset(text: str) -> None:
    assert quota.named_reset_at(text, NOW) == RESET
    assert quota.quota_retry_at(text, now=NOW) == RESET
    found = classify_text(text, now=NOW)
    assert found.reason_class == "quota" and found.retry_at == RESET
    # The park is recorded as the provider's own reset, not an estimate.
    assert run_slice._reset_named(text, NOW)


def test_codex_pm_and_year_rollover_forms() -> None:
    assert quota.parse_vendor_reset_at(
        "try again at January 2nd, 2027 11:05 PM", NOW
    ) == datetime(2027, 1, 2, 23, 5, tzinfo=UTC)
    late = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
    assert quota.parse_vendor_reset_at("resets at 01:15 on 1 Jan", late) == datetime(
        2027, 1, 1, 1, 15, tzinfo=UTC
    )
    assert (
        quota.parse_vendor_reset_at("try again at Dec 40th, 2026 7:31 AM", NOW) is None
    )


def test_existing_claude_and_api_wordings_are_unchanged() -> None:
    clock = "You've hit your weekly limit · resets 11am (UTC)"
    assert quota.quota_retry_at(clock, now=NOW) == datetime(
        2026, 12, 9, 11, 0, tzinfo=UTC
    ) + timedelta(days=1)
    api = (
        "You have reached your specified API usage limits. You will regain "
        "access on 2026-12-12 at 00:00 UTC."
    )
    assert quota.quota_retry_at(api, now=NOW) == datetime(2026, 12, 12, tzinfo=UTC)
    bad_clock = "You've hit your session limit · resets soon"
    assert quota.quota_retry_at(bad_clock, now=NOW) == NOW + timedelta(hours=6)


def test_unparseable_quota_wording_falls_back_to_two_hours_and_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = "You've hit your usage limit. Try again later."
    quota._UNPARSED_SEEN.discard(" ".join(text.split()))
    with caplog.at_level(logging.WARNING, logger=quota.__name__):
        assert quota.quota_retry_at(text, now=NOW) == NOW + timedelta(hours=2)
        assert quota.quota_retry_at(text, now=NOW) == NOW + timedelta(hours=2)
    lines = [r for r in caplog.records if "names no parseable reset" in r.message]
    assert len(lines) == 1
    assert not run_slice._reset_named(text, NOW)


@pytest.mark.parametrize(
    "text",
    [
        "Scheduled maintenance; try again at Dec 10th, 2026 7:31 AM.",
        "Token resets at 07:31 on 10 Dec",
    ],
)
def test_a_vendor_date_without_quota_wording_is_no_quota_notice(text: str) -> None:
    """gr8888343 review S6: the codex date counts only beside quota wording
    — a maintenance notice must not park the account's pool as quota."""
    assert quota.quota_retry_at(text, now=NOW) is None
    assert quota.named_reset_at(text, NOW) is None
    assert classify_text(text, now=NOW).reason_class != "quota"
    # The bare clause still parses on its own.
    assert quota.parse_vendor_reset_at(text, NOW) == RESET


def test_a_29_february_banner_rolls_to_the_next_leap_year() -> None:
    """gr8888343 review S6: no year and 29 Feb in a non-leap year — the
    next year that has the date, not ``None``."""
    late = datetime(2027, 12, 31, 23, 0, tzinfo=UTC)
    assert quota.parse_vendor_reset_at("resets at 07:31 on 29 Feb", late) == datetime(
        2028, 2, 29, 7, 31, tzinfo=UTC
    )
