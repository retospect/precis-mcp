# ruff: noqa: F811
"""A build's terminal cause is classified once (gr8888086): the job state,
the attempt count, the deny cap and the stored ``meta.outcome`` all read
the same answer.

Each poll test drives one terminal situation through ``run_slice.poll``
with ``tests/test_run_slice.py``'s ``seams`` fixture and asserts the four
columns together on what the pass stored: the job status, the todo's
``attempt:`` tag, the ``deny_blocked`` cap stamp and ``meta.outcome``."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from precis.plans.lanes import Lane
from precis.workers.job_types import (
    _slice_adapters,
    _slice_ws,
    _terminal_cause,
    run_slice,
)
from precis.workers.job_types._slice_adapters import ADAPTERS
from tests._lane_rows import seed_lane, use_lanes
from tests.test_run_slice import (  # noqa: F401  (``seams`` is a fixture)
    _Ctx,
    _devin_lane_submit,
    _finish,
    _kimi_lane_submit,
    _parks,
    _poll_ctx,
    _pushed,
    _Store,
    _submit,
    seams,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: execs shell script scripts/test"
)


def _codex_code_lane() -> Lane:
    """The seed codex lane grown a ``code`` fit: its sandbox cannot write
    ``.git`` and it does not push (gr813194)."""
    return replace(seed_lane("codex"), task_classes=frozenset({"code"}))


def _claude_log(result: str) -> str:
    return json.dumps({"is_error": False, "result": result}) + "\n"


def _codex_log(result: str) -> str:
    return json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": result}}
    )


def _atif(path: Path, message: str) -> Path:
    """A Devin ATIF export whose terminal step is the agent's message."""
    path.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "steps": [{"step_id": 1, "source": "agent", "message": message}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _row(store: _Store, pctx: _Ctx) -> dict[str, Any]:
    """The four columns of one terminal pass, read from what it stored."""
    outcome = pctx.meta_set.get("outcome") or {}
    tags = store.tag_strings(42)
    return {
        "status": pctx.status,
        "attempt": "attempt:1" in tags,
        "attempt_free": pctx.meta_set.get(run_slice.ATTEMPT_FREE_KEY),
        "cap": pctx.meta_set.get(run_slice.DENY_BLOCK_KEY),
        "outcome": outcome.get("outcome"),
        "gate_pass": outcome.get("gate_pass"),
    }


def _poll(
    store: _Store,
    seams: dict[str, Any],
    result: str,
    *,
    exit_code: int = 0,
    lane: str | None = None,
    log: Any = _claude_log,
    handle_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"lane": lane} if lane else {}
    ctx, handle = _submit(store, seams, **params)
    assert handle is not None
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    handle.update(handle_extra or {})
    _finish(handle, exit_code, log(result))
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    return _row(store, pctx)


def test_read_only_git_lane_naming_scripts_test_gets_the_read_only_retry(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only ``.git`` lane whose ``blocked:`` line says its commit was
    refused and ``scripts/test`` would not run declared no write: it gets
    the attempt-free Git-writable retry, not a deny cap and a human ask."""
    use_lanes(monkeypatch, _codex_code_lane(), seed_lane("claude-sub"))
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: git commit refused (read-only .git), and `scripts/test` "
        "would not run\ntests: NOT RUN",
        lane="codex",
        log=_codex_log,
    )
    assert row == {
        "status": "failed",
        "attempt": False,
        "attempt_free": "git-readonly",
        "cap": None,
        "outcome": "error",
        "gate_pass": True,
    }


def test_declared_denied_write_fails_at_once_capped_and_says_deny(
    seams: dict[str, Any],
) -> None:
    """A declared denied write is a counted attempt, capped for the path,
    and its stored outcome says deny with ``gate_pass`` false — never
    ``error`` beside ``gate_pass=true``."""
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: `AGENTS.md` — the remaining fix is in that file\ntests: NOT RUN",
    )
    assert row == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": ["AGENTS.md"],
        "outcome": "deny",
        "gate_pass": False,
    }


def test_exempt_class_mentioning_a_denied_path_is_not_capped(
    seams: dict[str, Any],
) -> None:
    """A brief writer may name the path the builder will need; when it then
    fails an unrelated gate (here the budget stop) it is an ordinary failed
    attempt, not capped for that path."""
    store = _Store()
    store.add_todo(42, "Write the builder brief", meta={"task_class": "brief"})
    row = _poll(
        store,
        seams,
        "blocked: `AGENTS.md` — the fix requires an edit the builder lane "
        "may not write\ntests: NOT RUN",
        handle_extra={"budget_kill": {"usd": 3.0, "budget_usd": 1.0}},
    )
    assert row == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": None,
        "outcome": "error",
        "gate_pass": False,
    }


def test_blocker_with_a_non_zero_exit_is_the_blocker(seams: dict[str, Any]) -> None:
    """A final ``blocked:`` declaration that came with a non-zero exit is
    still the session's declared blocker: capped and stored as deny."""
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: `AGENTS.md` — the remaining fix is in that file\ntests: NOT RUN",
        exit_code=1,
    )
    assert row == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": ["AGENTS.md"],
        "outcome": "deny",
        "gate_pass": False,
    }


# ── rows that already agree: guards, green on main ─────────────────


def test_read_only_git_lane_refused_commit_is_attempt_free(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_lanes(monkeypatch, _codex_code_lane(), seed_lane("claude-sub"))
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "Could not lock ref 'HEAD'.\ntests: ran",
        lane="codex",
        log=_codex_log,
    )
    assert {k: row[k] for k in ("status", "attempt", "attempt_free", "cap")} == {
        "status": "failed",
        "attempt": False,
        "attempt_free": "git-readonly",
        "cap": None,
    }
    assert row["outcome"] == "error"


def test_session_error_naming_a_denied_path_is_no_deny(seams: dict[str, Any]) -> None:
    """An adapter-reported error is the vendor's text, not the session's
    declaration: a counted attempt, no cap."""
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: `AGENTS.md` — the remaining fix is in that file",
        exit_code=1,
        log=lambda r: json.dumps({"is_error": True, "result": r}) + "\n",
    )
    assert {k: row[k] for k in ("status", "attempt", "attempt_free", "cap")} == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": None,
    }
    assert row["outcome"] == "error" and row["gate_pass"] is False


def test_plain_failure_is_a_counted_attempt_without_a_cap(
    seams: dict[str, Any],
) -> None:
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(store, seams, "I could not reproduce it.\ntests: NOT RUN", exit_code=1)
    assert {k: row[k] for k in ("status", "attempt", "attempt_free", "cap")} == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": None,
    }
    assert row["outcome"] == "error"


# ── the constructor ────────────────────────────────────────────────

_DENY = ("scripts/test", "AGENTS.md", ".github/**")
_BASE: dict[str, Any] = {
    "deny_paths": _DENY,
    "is_error": False,
    "authored": True,
    "vanished": False,
    "human_only": False,
    "exempt": False,
    "empty_push": True,
    "git_blocked": False,
    "commit_blocked": True,
    "git_retry_ok": True,
}
_DECLARED = "blocked: `AGENTS.md` — the fix is in that file"


def _classify(result: str, **over: Any) -> _terminal_cause.TerminalCause:
    return _terminal_cause.classify(result, **{**_BASE, **over})


def test_a_declared_deny_wins_over_the_git_reading() -> None:
    cause = _classify(_DECLARED, git_blocked=True)
    assert cause == _terminal_cause.TerminalCause("deny", ("AGENTS.md",))
    assert cause.deny_cap == ["AGENTS.md"] and cause.attempt_free is None
    assert cause.outcome_denied == cause.failure
    assert cause.failure is not None and "`AGENTS.md`" in cause.failure


@pytest.mark.parametrize(
    "over", [{"exempt": True}, {"authored": False}, {"vanished": True}]
)
def test_no_deny_where_the_text_is_no_declaration(over: dict[str, Any]) -> None:
    cause = _classify(_DECLARED, empty_push=False, **over)
    assert cause.kind is None and cause.deny_cap == [] and cause.failure is None


def test_a_human_only_hit_keeps_its_own_stamp() -> None:
    assert _classify(_DECLARED, empty_push=False, human_only=True).kind is None


def test_git_kinds() -> None:
    assert _classify("x", git_blocked=True, commit_blocked=False).kind == "git_failed"
    # Review-1 #5: a read-only .git explains a fetch failure beside the
    # refused commit — the eligible attempt-free retry wins.
    assert _classify("x", git_blocked=True).kind == "git_readonly"
    assert _classify("x", git_blocked=True, git_retry_ok=False).kind == "git_failed"
    readonly = _classify("Commit blocked by read-only .git")
    assert readonly.kind == "git_readonly" and readonly.attempt_free == "git-readonly"
    assert readonly.git and readonly.outcome_denied is None
    assert _classify("x", git_retry_ok=False).kind is None
    assert _classify("x", empty_push=False).kind is None


def test_a_withheld_name_drops_the_declared_path() -> None:
    assert _classify(_DECLARED, empty_push=False, withheld=("AGENTS",)).kind is None


# ── review-1 reproductions ─────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "blocked: `scripts/test` would not run; git commit refused",
        "The work needs a lane that may edit `src/foo.py` and run `scripts/test`.",
        "blocked: the fix requires `scripts/test` to pass; git commit refused",
    ],
)
def test_a_path_named_as_a_command_is_no_write_target(text: str) -> None:
    """Review-1 #1: a deny path named as a command — at the front of the
    line or beside a real write object — is not declared."""
    assert _terminal_cause.declared_write_targets(text, _DENY) == []


def test_the_object_of_a_required_write_still_declares() -> None:
    text = "The work needs a lane that may edit `src/foo.py` and run `scripts/test`."
    assert _terminal_cause.declared_write_targets(text, ("src/**", *_DENY)) == [
        "src/foo.py"
    ]


def test_command_first_blocked_line_on_a_read_only_lane_gets_the_retry(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-1 #1 through the poll: no cap, attempt-free Git retry."""
    use_lanes(monkeypatch, _codex_code_lane(), seed_lane("claude-sub"))
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: `scripts/test` would not run; git commit refused\ntests: NOT RUN",
        lane="codex",
        log=_codex_log,
    )
    assert (row["status"], row["attempt"], row["attempt_free"], row["cap"]) == (
        "failed",
        False,
        "git-readonly",
        None,
    )


def test_kimi_blocker_with_a_non_zero_exit_keeps_its_cap(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-1 #2: Kimi marks its own assistant message an error on any
    non-zero exit; the message is still the session's declaration."""
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _kimi_lane_submit(store, seams, monkeypatch)
    assert handle is not None and ctx.meta_set["adapter"] == "kimi_tree"
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    message = {"role": "assistant", "content": "blocked: `AGENTS.md` — the fix is here"}
    _finish(handle, 1, json.dumps(message) + "\n")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    row = _row(store, pctx)
    assert (row["status"], row["attempt"], row["attempt_free"], row["cap"]) == (
        "failed",
        True,
        None,
        ["AGENTS.md"],
    )
    assert row["outcome"] == "deny" and row["gate_pass"] is False


def test_session_message_provenance_is_the_parse(tmp_path: Path) -> None:
    """Review-1 #2 / review-2 #4, #5: the adapter that picked the text says
    whether it is the session's own message, on any exit."""
    kimi = ADAPTERS["kimi_tree"]
    line = json.dumps({"role": "assistant", "content": "blocked: x"}) + "\n"
    assert kimi.parse_session(
        line, tmp_path, exit_code=1
    ) == _slice_adapters.SessionMessage("blocked: x", True, authored=True)
    assert not kimi.parse_session("", tmp_path, exit_code=1).authored
    claude = ADAPTERS["claude_p"]
    envelope = json.dumps({"is_error": True, "result": "vendor error"})
    assert not claude.parse_session(envelope, tmp_path).authored
    assert claude.parse_session(_claude_log("blocked: x"), tmp_path).authored
    devin = ADAPTERS["devin_tree"]
    export = _atif(tmp_path / "atif.json", "blocked: `AGENTS.md`")
    for code in (0, 1):
        assert devin.parse_session(
            "raw log", tmp_path, exit_code=code, export_path=export
        ) == _slice_adapters.SessionMessage(
            "blocked: `AGENTS.md`", code != 0, authored=True
        )
    assert devin.parse_session(
        "Error: boom", tmp_path, exit_code=1, export_path=None
    ) == _slice_adapters.SessionMessage("Error: boom", True, authored=False)


_STALE = (
    "Devin acceptance tests failed (exit 4)\n"
    "ERROR collecting\n"
    "Exit: refused: installed package(s) differ from uv.lock:\n"
    "  foo 1.0 != 1.1\n"
    f"{run_slice.BUILDER_IMAGE_STALE_MARK}"
)


def test_deny_with_a_stale_image_failure_spends_an_attempt_and_caps(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-1 #3: a declared deny beside the stale-image acceptance
    diagnostic is not attempt-free — the tick's cap reader skips
    attempt-free jobs, so the cap would be invisible."""
    assert run_slice._BUILDER_IMAGE_STALE_ACCEPTANCE_RE.search(_STALE)
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _devin_lane_submit(store, seams, monkeypatch)
    assert handle is not None
    monkeypatch.setattr(
        run_slice, "_devin_acceptance_tests", lambda *_a, **_kw: (True, _STALE)
    )
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    _finish(handle, 0, "blocked: `AGENTS.md` — the fix is in that file\ntests: ran")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    row = _row(store, pctx)
    assert (row["status"], row["attempt"], row["attempt_free"], row["cap"]) == (
        "failed",
        True,
        None,
        ["AGENTS.md"],
    )


def test_fetch_and_commit_failure_on_a_read_only_lane_is_attempt_free(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-1 #5: the mixed report keeps the attempt-free retry."""
    use_lanes(monkeypatch, _codex_code_lane(), seed_lane("claude-sub"))
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "git fetch failed and git commit was refused because .git is read-only"
        "\ntests: NOT RUN",
        lane="codex",
        log=_codex_log,
    )
    assert (row["status"], row["attempt"], row["attempt_free"], row["cap"]) == (
        "failed",
        False,
        "git-readonly",
        None,
    )
    assert row["outcome"] == "error"


# ── review-2 reproductions ─────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "blocked: git commit refused — I did not edit AGENTS.md",
        "blocked: git commit refused; the fix would edit AGENTS.md next",
        "blocked: `AGENTS.md` needs an edit — and git commit refused",
    ],
)
def test_only_a_bare_path_declaration_declares(text: str) -> None:
    """Review-2 #2: nothing after the declaration's separator is read, and
    a declaration with a word that is not a path declares nothing."""
    assert _terminal_cause.declared_write_targets(text, _DENY) == []


@pytest.mark.parametrize(
    ("text", "paths"),
    [
        ("blocked: `AGENTS.md` — the fix is in that file", ["AGENTS.md"]),
        ("blocked: AGENTS.md, scripts/test", ["AGENTS.md", "scripts/test"]),
        ("blocked: `.github/workflows/ci.yml`.", [".github/workflows/ci.yml"]),
        ("blocked: AGENTS.md; the HTTP 429 handling lives there", ["AGENTS.md"]),
        (
            "The fix needs to be in AGENTS.md, which this lane may not write.",
            ["AGENTS.md"],
        ),
        (
            "The change requires an edit this lane may not write: AGENTS.md",
            ["AGENTS.md"],
        ),
        ("The fix must change AGENTS.md, and this lane may not write it.", []),
        ("The work needs a lane that may edit `AGENTS.md`.", ["AGENTS.md"]),
    ],
)
def test_the_declaration_grammar(text: str, paths: list[str]) -> None:
    """The taught ``blocked: <paths> — <why>`` form, and the legacy prose
    only where the restriction directly qualifies the path list."""
    assert _terminal_cause.declared_write_targets(text, _DENY) == paths


def test_negated_edit_on_a_read_only_lane_gets_the_retry(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-2 #2 through the poll: attempt-free Git retry, no cap."""
    use_lanes(monkeypatch, _codex_code_lane(), seed_lane("claude-sub"))
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "blocked: git commit refused — I did not edit AGENTS.md\ntests: NOT RUN",
        lane="codex",
        log=_codex_log,
    )
    assert (row["status"], row["attempt"], row["attempt_free"], row["cap"]) == (
        "failed",
        False,
        "git-readonly",
        None,
    )
    assert row["outcome"] == "error"


def test_legacy_restricted_path_prose_is_capped(seams: dict[str, Any]) -> None:
    """Review-2 #3: the legacy account naming the path the restriction
    qualifies is a declared deny: capped, stored as deny."""
    store = _Store()
    store.add_todo(42, "Build")
    row = _poll(
        store,
        seams,
        "I stopped. The fix needs to be in AGENTS.md, which this lane may not "
        "write.\ntests: NOT RUN",
    )
    assert row == {
        "status": "failed",
        "attempt": True,
        "attempt_free": None,
        "cap": ["AGENTS.md"],
        "outcome": "deny",
        "gate_pass": False,
    }


def test_kimi_blocker_quoting_429_is_capped_not_parked(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-2 #4: Kimi's own message on exit 1 is not vendor text — its
    "429" wording parks no lane; the declaration caps."""
    parked = _parks(monkeypatch)
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _kimi_lane_submit(store, seams, monkeypatch)
    assert handle is not None
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    message = {
        "role": "assistant",
        "content": "blocked: AGENTS.md — the HTTP 429 handling instructions live there",
    }
    _finish(handle, 1, json.dumps(message) + "\n")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    assert parked == []
    row = _row(store, pctx)
    assert (row["status"], row["attempt"], row["cap"], row["outcome"]) == (
        "failed",
        True,
        ["AGENTS.md"],
        "deny",
    )


def test_kimi_vendor_rate_error_still_parks(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The genuine vendor 429 (no assistant line, the CLI's status) parks
    the lane attempt-free, with no cap."""
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _kimi_lane_submit(store, seams, monkeypatch)
    assert handle is not None
    _finish(handle, 1, json.dumps({"is_error": True, "api_error_status": 429}) + "\n")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is False  # parked, the job relaunches
    assert handle["outage"] == "rate"
    assert "attempt:1" not in store.tag_strings(42)
    assert run_slice.DENY_BLOCK_KEY not in pctx.meta_set


def test_devin_authored_blocker_on_exit_1_is_capped(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review-2 #5: Devin's exported terminal agent step is its message on
    a non-zero exit too; a declared deny there caps."""
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _devin_lane_submit(store, seams, monkeypatch)
    assert handle is not None
    _atif(Path(handle["atif"]), "blocked: `AGENTS.md` — the fix is in that file")
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    _finish(handle, 1, "progress line\nprocess exited 1\n")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    row = _row(store, pctx)
    assert (row["status"], row["attempt"], row["cap"], row["outcome"]) == (
        "failed",
        True,
        ["AGENTS.md"],
        "deny",
    )
    assert row["gate_pass"] is False


def test_devin_vendor_error_log_on_exit_1_is_no_deny(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a terminal agent step the raw process log is vendor text,
    even when it quotes a ``blocked:`` line."""
    store = _Store()
    store.add_todo(42, "Build")
    ctx, handle = _devin_lane_submit(store, seams, monkeypatch)
    assert handle is not None
    seams["pushed"] = _pushed(state=_slice_ws.EMPTY)
    _finish(handle, 1, "blocked: `AGENTS.md` — the fix is in that file\nError: x\n")
    pctx = _poll_ctx(store, ctx)
    assert run_slice.poll(pctx, handle) is True
    row = _row(store, pctx)
    assert (row["status"], row["attempt"], row["cap"]) == ("failed", True, None)
    assert row["outcome"] == "error"
