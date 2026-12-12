"""A fake lane adapter: the shape of a vendor module, driving the fake program.

The spec on top is plain values the registry reads from source; the
functions below are what the worker would call. The program prints JSON
lines and ends with one ``{"type": "result", ...}`` record, the way the
JSON-printing vendor CLIs do, and can exit 0 after it was denied an action,
so :func:`result` never trusts the exit code alone.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from precis.lane_adapters.declare import (
    Failure,
    LaneAdapterSpec,
    SessionResult,
    Terms,
)

SPEC = LaneAdapterSpec(
    name="fake_tree",
    program="fake-lane",
    label="fake",
    placement_token="fake_lane_bin",
    vendor_class=(("claude-", "claude"), ("*", "fake")),
    model_check="allowlist",
    mcp="read_scoped",
    budget="none",
    instructions_file="AGENTS.md",
    worker_verifies=True,
    pools=("llm:{account}:weekly", "llm:{account}:5h"),
    env_secrets=("FAKE_LANE_API_KEY",),
    confinement=("env_scrubbed", "network_off"),
    private_data=False,
    terms=Terms(
        headless="allowed",
        forbid_flags=("--yolo",),
        note="a test double; never a real vendor",
        source="tests/lane_adapter_fakes",
    ),
)

#: How long a probe waits for the program before calling it hung.
PROBE_TIMEOUT_S = 2.0
_GRANT_FILE = ".fake-grant"
_RESET = re.compile(r"resets at (\S+)")


def argv(
    brief: Path, model: str | None, effort: str | None, tree: Path, grant: str | None
) -> list[str]:
    """The command line: the brief arrives on stdin, the grant as a file in the tree."""
    command = [SPEC.program, "--print", "--output-format", "json"]
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]
    command += ["--cwd", str(tree)]
    if SPEC.mcp == "read_scoped" and grant is not None:
        command += ["--grant-file", str(tree / _GRANT_FILE)]
    return command


def stdin(brief: Path) -> Path | None:
    """The brief file goes in on stdin."""
    return brief


def _records(log: str) -> list[dict[str, object]]:
    """The JSON objects of the log, in order; other lines are skipped."""
    found: list[dict[str, object]] = []
    for line in log.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _final(log: str) -> dict[str, object] | None:
    results = [r for r in _records(log) if r.get("type") == "result"]
    return results[-1] if results else None


def result(log: str, exit_code: int | None) -> SessionResult:
    """``ok`` only on a success record with nothing denied, whatever the exit code."""
    final = _final(log)
    if final is None:
        return SessionResult(ok=False, text=None, is_error=True, authored=False)
    text = final.get("result")
    text = text if isinstance(text, str) and text.strip() else None
    status = final.get("status")
    ok = status == "success" and not final.get("denied_actions")
    return SessionResult(
        ok=ok,
        text=text,
        is_error=status != "success",
        authored=text is not None,
    )


def failure(log: str) -> Failure | None:
    """Why the session failed, read from everything but its own final message."""
    final = _final(log)
    if final is not None and final.get("finished_reason") == "timeout":
        return Failure("timeout", "fake_tree:timeout", "wall clock ran out")
    vendor: list[str] = []
    for line in log.splitlines():
        if line.strip().startswith("{"):
            continue
        vendor.append(line)
    for record in _records(log):
        error = record.get("error")
        if isinstance(error, str):
            vendor.append(error)
    text = "\n".join(vendor).lower()
    if "401" in text or "not logged in" in text:
        return Failure("auth", "fake_tree:auth", "log in again")
    if "rate limit" in text:
        reset = _RESET.search(text)
        return Failure("rate", "fake_tree:rate", reset.group(1) if reset else "")
    return None


def _whoami() -> tuple[str, str]:
    """Run the program's cheap login probe once, in lane_health's vocabulary."""
    import shutil
    import subprocess

    if shutil.which(SPEC.program) is None:
        return "unprobed", "cli-missing"
    try:
        proc = subprocess.run(
            [SPEC.program, "whoami"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "unprobed", "timeout"
    return ("ok", "fake_tree:ok") if proc.returncode == 0 else ("auth", "not-logged-in")


def login_present() -> bool:
    """Whether the program answers its login probe."""
    return _whoami()[0] == "ok"


def health() -> tuple[str, str]:
    """The probe's outcome and its key."""
    return _whoami()
