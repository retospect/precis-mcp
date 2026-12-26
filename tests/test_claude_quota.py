"""Tests for ``claude_quota.parse_rate_limits``.

Verifies the shape of Anthropic's rate-limit envelope as Claude Code
emits it via ``-p ... --output-format json`` is parsed into the
``QuotaSnapshot`` we persist + render. No subprocess invocation —
that's covered by integration smoke tests once the agent worker is
deployed; here we lock the parser surface.
"""

from __future__ import annotations

import json

from precis.utils.claude_quota import parse_rate_limits


def test_parse_returns_none_on_garbage() -> None:
    assert parse_rate_limits("not json") is None
    assert parse_rate_limits("") is None
    assert parse_rate_limits("[]") is None  # list, not dict


def test_parse_returns_none_when_rate_limits_absent() -> None:
    # Free-tier / non-OAuth runs omit the field entirely.
    payload = json.dumps({"result": "ok", "usage": {"input_tokens": 4}})
    assert parse_rate_limits(payload) is None


def test_parse_returns_none_when_windows_empty() -> None:
    payload = json.dumps({"rate_limits": {}})
    assert parse_rate_limits(payload) is None


def test_parse_extracts_five_hour_and_seven_day() -> None:
    payload = json.dumps(
        {
            "rate_limits": {
                "five_hour": {
                    "used_percentage": 13.4,
                    "resets_at": 1_750_005_540,
                },
                "seven_day": {
                    "used_percentage": 36.0,
                    "resets_at": 1_750_232_340,
                },
            }
        }
    )
    snap = parse_rate_limits(payload)
    assert snap is not None
    assert set(snap.windows.keys()) == {"five_hour", "seven_day"}
    assert snap.windows["five_hour"]["used_percentage"] == 13.4
    assert snap.windows["seven_day"]["used_percentage"] == 36.0
    # Reset times normalised to ISO 8601 UTC.
    assert snap.windows["five_hour"]["resets_at"].startswith("2025-")
    assert snap.windows["seven_day"]["resets_at"].endswith("+00:00")


def test_parse_handles_sonnet_only_weekly() -> None:
    payload = json.dumps(
        {
            "rate_limits": {
                "seven_day_sonnet": {
                    "used_percentage": 11.0,
                    "resets_at": 1_750_232_340,
                },
            }
        }
    )
    snap = parse_rate_limits(payload)
    assert snap is not None
    assert "seven_day_sonnet" in snap.windows


def test_parse_skips_window_missing_both_fields() -> None:
    payload = json.dumps(
        {
            "rate_limits": {
                "five_hour": {"used_percentage": 22.0, "resets_at": 1_700_000_000},
                # malformed entry — no used_percentage, no resets_at
                "seven_day": {"other_field": "ignored"},
            }
        }
    )
    snap = parse_rate_limits(payload)
    assert snap is not None
    assert "five_hour" in snap.windows
    assert "seven_day" not in snap.windows


def test_parse_tolerates_non_numeric_percentage() -> None:
    # If Anthropic ever ships a string-typed percentage by mistake we
    # still want the resets_at to land.
    payload = json.dumps(
        {
            "rate_limits": {
                "five_hour": {
                    "used_percentage": "not a number",
                    "resets_at": 1_750_005_540,
                },
            }
        }
    )
    snap = parse_rate_limits(payload)
    assert snap is not None
    assert "used_percentage" not in snap.windows["five_hour"]
    assert "resets_at" in snap.windows["five_hour"]


# ---- stream-json mode (T7.3) --------------------------------------


def test_parse_handles_nested_rate_limit_info_envelope() -> None:
    """Claude Code 2.1.x nests the rate-limit fields under
    ``rate_limit_info`` on the event. The parser must unwrap that and
    still find ``rateLimitType`` / ``resetsAt`` / ``status``."""
    stream = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "resetsAt": 1_781_657_400,
                "rateLimitType": "five_hour",
                "overageStatus": "rejected",
                "overageDisabledReason": "org_level_disabled",
                "isUsingOverage": False,
            },
            "uuid": "27108884-c174-482b-93aa-0a08c54fbf0e",
        }
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert "five_hour" in snap.windows
    assert snap.windows["five_hour"]["status"] == "allowed"
    assert snap.windows["five_hour"]["resets_at"].endswith("+00:00")


def test_parse_extracts_rate_limit_events_from_stream() -> None:
    """NDJSON stream — each non-empty line is a JSON event. We harvest
    ``rate_limit_event`` and project rateLimitType / resetsAt / status."""
    stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rateLimitType": "five_hour",
                    "resetsAt": 1_750_005_540,
                    "status": "active",
                }
            ),
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rateLimitType": "seven_day",
                    "resetsAt": 1_750_232_340,
                    "status": "warning",
                }
            ),
            json.dumps({"type": "result", "result": "ok"}),
        ]
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert set(snap.windows.keys()) == {"five_hour", "seven_day"}
    assert snap.windows["five_hour"]["status"] == "active"
    assert snap.windows["five_hour"]["resets_at"].endswith("+00:00")
    assert snap.windows["seven_day"]["status"] == "warning"
    # No used_percentage in stream events.
    assert "used_percentage" not in snap.windows["five_hour"]


def test_parse_stream_reads_unified_windows_utilization() -> None:
    """Claude Code 2.1.x reports every live window's ``utilization``
    (a 0..1 fraction) and ``resetsAt`` under
    ``rate_limit_info.unifiedWindows`` — the only percentage the stream
    shape offers. Fixture: a real event captured 2026-10-13."""
    stream = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "resetsAt": 1791915000,
                "rateLimitType": "five_hour",
                "overageStatus": "rejected",
                "overageDisabledReason": "org_level_disabled",
                "isUsingOverage": False,
                "unifiedWindows": {
                    "five_hour": {
                        "utilization": 0.55,
                        "resetsAt": 1791915000,
                    },
                    "seven_day": {
                        "utilization": 0.5,
                        "resetsAt": 1792126800,
                    },
                },
            },
            "uuid": "b15018cc-0d48-480c-a24e-95cfe96350b7",
        }
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert set(snap.windows) == {"five_hour", "seven_day"}
    # utilization 0..1 → used_percentage x100; the event's own window
    # keeps its status, the other unified window gets pct + reset.
    assert snap.windows["five_hour"]["used_percentage"] == 55.0
    assert snap.windows["five_hour"]["status"] == "allowed"
    assert snap.windows["seven_day"]["used_percentage"] == 50.0
    assert snap.windows["seven_day"]["resets_at"].endswith("+00:00")


def test_parse_stream_unified_windows_alone_yields_windows() -> None:
    """An event whose own ``rateLimitType`` is absent still contributes
    its ``unifiedWindows`` entries."""
    stream = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "seven_day": {"utilization": 0.97, "resetsAt": 1792126800}
                }
            },
        }
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert snap.windows["seven_day"]["used_percentage"] == 97.0


def test_parse_stream_tolerates_garbage_lines() -> None:
    stream = "\n".join(
        [
            "not json at all",
            "",
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rateLimitType": "five_hour",
                    "resetsAt": 1_750_005_540,
                    "status": "active",
                }
            ),
            "{ broken",
        ]
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert "five_hour" in snap.windows


def test_parse_stream_unwraps_nested_message() -> None:
    """Some Claude Code versions wrap the rate_limit_event under
    ``message``/``event``; the parser unwraps both."""
    stream = "\n".join(
        [
            json.dumps(
                {
                    "type": "system",
                    "message": {
                        "type": "rate_limit_event",
                        "rateLimitType": "seven_day_sonnet",
                        "resetsAt": 1_750_232_340,
                        "status": "active",
                    },
                }
            )
        ]
    )
    snap = parse_rate_limits(stream)
    assert snap is not None
    assert "seven_day_sonnet" in snap.windows


def test_parse_stream_falls_back_to_envelope_when_no_events() -> None:
    """An NDJSON-looking blob that carries no rate_limit_event events
    but does carry a final result with a ``rate_limits`` envelope still
    parses via the envelope path."""
    stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps({"type": "result", "result": "ok"}),
        ]
    )
    snap = parse_rate_limits(stream)
    # No rate_limits anywhere — None is correct.
    assert snap is None


def test_parse_stream_falls_back_to_single_envelope() -> None:
    """If the input is a single JSON envelope (legacy --output-format
    json shape), the envelope path still handles it."""
    payload = json.dumps(
        {
            "rate_limits": {
                "five_hour": {
                    "used_percentage": 13.4,
                    "resets_at": 1_750_005_540,
                },
            }
        }
    )
    snap = parse_rate_limits(payload)
    assert snap is not None
    assert snap.windows["five_hour"]["used_percentage"] == 13.4


# ── auth-failure classification (2026-07-12 OAuth alert) ──────────────


def test_looks_like_auth_failure_detects_signatures() -> None:
    from precis.utils.claude_quota import _looks_like_auth_failure

    assert _looks_like_auth_failure("API Error: 401 Invalid authentication credentials")
    assert _looks_like_auth_failure("", "Not logged in · Please run /login")
    assert _looks_like_auth_failure("Failed to authenticate.")
    assert not _looks_like_auth_failure("perfectly ordinary rate-limit payload")
    assert not _looks_like_auth_failure("")


class _FakeRes:
    def __init__(self, rc: int, out: str = "", err: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _quota_err(
    msg: str,
    *,
    rc: int | None = None,
    out: str = "",
    err: str = "",
    timed_out: bool = False,
    binary_missing: bool = False,
):
    from precis.utils._claude_subprocess import ClaudeProcessError

    return ClaudeProcessError(
        msg,
        stdout=out,
        stderr=err,
        returncode=rc,
        timed_out=timed_out,
        binary_missing=binary_missing,
    )


def test_refresh_snapshot_outcomes(monkeypatch) -> None:
    from precis.utils import claude_quota as cq
    from precis.utils.claude_quota import RefreshOutcome, refresh_snapshot

    # 401 → AUTH_FAILED (the pageable condition)
    def _auth(*a, **k):
        raise _quota_err(
            "exited 1", rc=1, out="API Error: 401 Invalid authentication credentials"
        )

    monkeypatch.setattr(cq, "run_claude", _auth)
    snap, outcome = refresh_snapshot(object())
    assert snap is None and outcome is RefreshOutcome.AUTH_FAILED

    # non-auth non-zero exit → UNAVAILABLE (don't flap the alert on a blip)
    def _glitch(*a, **k):
        raise _quota_err("exited 1", rc=1, out="network glitch")

    monkeypatch.setattr(cq, "run_claude", _glitch)
    _snap, outcome = refresh_snapshot(object())
    assert outcome is RefreshOutcome.UNAVAILABLE

    # clean exit, no rate_limits payload → NO_LIMITS (auth is fine)
    monkeypatch.setattr(cq, "run_claude", lambda *a, **k: _FakeRes(0, "{}"))
    _snap, outcome = refresh_snapshot(object())
    assert outcome is RefreshOutcome.NO_LIMITS

    # missing binary → UNAVAILABLE
    def _missing(*a, **k):
        raise _quota_err("claude binary not found", binary_missing=True)

    monkeypatch.setattr(cq, "run_claude", _missing)
    _snap, outcome = refresh_snapshot(object())
    assert outcome is RefreshOutcome.UNAVAILABLE

    # timeout → UNAVAILABLE
    def _slow(*a, **k):
        raise _quota_err("timed out", timed_out=True)

    monkeypatch.setattr(cq, "run_claude", _slow)
    _snap, outcome = refresh_snapshot(object())
    assert outcome is RefreshOutcome.UNAVAILABLE


def test_refresh_snapshot_probe_is_bounded_to_one_turn(monkeypatch) -> None:
    """``--max-turns 0`` is *unbounded* in Claude Code 2.1.x — the probe
    ran a full agentic session with tools. The refresh must run exactly
    one turn: enough for the API call that emits ``rate_limit_event``,
    nothing more."""
    from precis.utils import claude_quota as cq
    from precis.utils.claude_quota import refresh_snapshot

    seen: dict[str, list[str]] = {}

    def fake_run(argv: list[str], **kw: object) -> _FakeRes:
        seen["cmd"] = argv
        return _FakeRes(0, "{}")

    monkeypatch.setattr(cq, "run_claude", fake_run)
    refresh_snapshot(object())
    cmd = seen["cmd"]
    assert cmd[cmd.index("--max-turns") + 1] == "1"


def test_refresh_snapshot_pages_on_logged_out_clean_exit(monkeypatch) -> None:
    """A stale OAuth token makes ``claude -p`` exit 0 with "Not logged in" on
    stdout — the shape that ran two days dark in 2026-09, because a clean exit
    was read as proof of auth and the pass then RESOLVED its own auth alert."""
    from precis.utils import claude_quota as cq
    from precis.utils.claude_quota import RefreshOutcome, refresh_snapshot

    monkeypatch.setattr(
        cq,
        "run_claude",
        lambda *a, **k: _FakeRes(0, "Not logged in · Please run /login"),
    )
    snap, outcome = refresh_snapshot(object())
    assert snap is None and outcome is RefreshOutcome.AUTH_FAILED


def test_refresh_snapshot_tokenless_clean_exit_is_auth_failed(monkeypatch) -> None:
    """gr635459: a clean ``claude -p`` that ran WITHOUT the OAuth token
    authenticated a fallback credential — its windows, or a quiet
    no-limits reply, belong to another principal. Both the OK and
    NO_LIMITS reads require the subscription token; tokenless, the probe
    is AUTH_FAILED — nothing persists, and ``quota_check`` pages instead
    of clearing the shared auth alert."""
    from unittest.mock import Mock

    from precis.utils import claude_quota as cq
    from precis.utils.claude_quota import RefreshOutcome, refresh_snapshot

    monkeypatch.setattr(cq, "token_resolvable", lambda: False)

    # Tokenless + a parseable payload: the foreign window must not persist.
    store = Mock()
    payload = json.dumps(
        {"rate_limits": {"five_hour": {"used_percentage": 12, "resets_at": 1791915000}}}
    )
    monkeypatch.setattr(cq, "run_claude", lambda *a, **k: _FakeRes(0, payload))
    snap, outcome = refresh_snapshot(store)
    assert snap is None and outcome is RefreshOutcome.AUTH_FAILED
    store.record_claude_quota.assert_not_called()

    # Tokenless + a quiet no-limits reply: same — not NO_LIMITS.
    monkeypatch.setattr(cq, "run_claude", lambda *a, **k: _FakeRes(0, "{}"))
    snap, outcome = refresh_snapshot(store)
    assert snap is None and outcome is RefreshOutcome.AUTH_FAILED
    store.record_claude_quota.assert_not_called()


def test_refresh_snapshot_clean_payload_containing_401_is_not_auth_failure(
    monkeypatch,
) -> None:
    """The exit-0 probe uses the NARROW logged-out markers, not the loose
    auth-failure set: the latter matches the bare substring "401", which
    occurs inside ordinary numbers in a healthy quota payload."""
    from precis.utils import claude_quota as cq
    from precis.utils.claude_quota import RefreshOutcome, refresh_snapshot

    payload = json.dumps({"rate_limits": {"five_hour": {"utilization": 1401}}})
    monkeypatch.setattr(cq, "run_claude", lambda *a, **k: _FakeRes(0, payload))
    _snap, outcome = refresh_snapshot(object())
    assert outcome is not RefreshOutcome.AUTH_FAILED


def test_looks_like_logged_out_is_narrower_than_auth_failure() -> None:
    from precis.utils.claude_quota import (
        _looks_like_auth_failure,
        _looks_like_logged_out,
    )

    assert _looks_like_logged_out("Not logged in · Please run /login")
    # The loose set fires on a bare "401"; the narrow one must not.
    assert _looks_like_auth_failure("used 1401 tokens")
    assert not _looks_like_logged_out("used 1401 tokens")
    assert not _looks_like_logged_out("")
    # Plain-text lines only: the phrase inside a stream-json event is
    # CONTENT (a quoted gripe title, a tool result), not the CLI banner.
    assert not _looks_like_logged_out(
        '{"type":"user","message":{"content":[{"type":"tool_result",'
        '"content":"gr335305: Not logged in. Please run /login"}]}}\n'
        '{"type":"result","result":"ok"}\n'
    )
    assert _looks_like_logged_out(
        'Not logged in · Please run /login\n{"type":"result","result":""}\n'
    )


def test_parse_stream_extracts_fable_from_unified_and_usage_scopes() -> None:
    """Fable's separate 7d scope parses from unifiedWindows on Fable calls and
    from usageScopes.others on Haiku/Opus calls."""
    # Shape 1: Haiku/Opus probe emits Fable scope inside usageScopes.others.
    haiku_stream = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "rateLimitType": "seven_day",
                "resetsAt": 1_798_174_800,
                "unifiedWindows": {
                    "seven_day": {"utilization": 0.34, "resetsAt": 1_798_174_800}
                },
                "usageScopes": {
                    "others": {
                        "264d05e766ec": {
                            "utilization": 0.32,
                            "resets_at": 1_798_174_800,
                        }
                    }
                },
            },
        }
    )
    snap_h = parse_rate_limits(haiku_stream)
    assert snap_h is not None
    assert snap_h.windows["seven_day"]["used_percentage"] == 34.0
    assert snap_h.windows["seven_day_fable"]["used_percentage"] == 32.0
    assert snap_h.windows["seven_day_fable"]["resets_at"].endswith("+00:00")

    # Shape 2: Fable call emits unifiedWindows.seven_day_overage_included.
    fable_stream = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "seven_day": {"utilization": 0.34, "resetsAt": 1_798_174_800},
                    "seven_day_overage_included": {
                        "utilization": 0.45,
                        "resetsAt": 1_798_174_800,
                    },
                },
                "usageScopes": {
                    "claimed": {"utilization": 0.45, "resets_at": 1_798_174_800}
                },
            },
        }
    )
    snap_f = parse_rate_limits(fable_stream)
    assert snap_f is not None
    assert snap_f.windows["seven_day_fable"]["used_percentage"] == 45.0
    assert snap_f.windows["seven_day_fable"]["resets_at"].endswith("+00:00")
