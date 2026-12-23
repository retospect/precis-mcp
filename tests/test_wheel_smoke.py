"""Verify the installed Memory, intake and worker surfaces in a fresh venv."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="POSIX-only: execs the scripts/wheel-smoke bash script",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[1]
WHEEL_SMOKE = REPO_ROOT / "scripts" / "wheel-smoke"

# Substrings of a uv/pip failure that mean "no route to PyPI", not "the wheel
# is broken" — detected from the failure text itself (there is no reliable
# network probe that wouldn't itself be a flaky network call), so the test
# skips instead of failing when the *environment*, not the artifact, is the
# reason the install couldn't complete.
_NETWORK_ERROR_MARKERS = (
    "could not connect",
    "network is unreachable",
    "temporary failure in name resolution",
    "failed to fetch",
    "connection refused",
    "connection reset",
    "timed out",
    "no such host",
    "name or service not known",
    "ssl handshake",
    "dns error",
)


def test_wheel_smoke() -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH")

    proc = subprocess.run(
        [str(WHEEL_SMOKE)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
    )
    if proc.returncode != 0:
        combined = (proc.stdout + proc.stderr).lower()
        # A network marker only means "no route to PyPI" while the script
        # was still building/installing; once it printed this line the
        # install had succeeded, so the failure is the artifact's — fail,
        # never skip (gr841534).
        checking_wheel = "wheel-smoke: checking installed wheel" in proc.stdout
        if not checking_wheel and any(
            marker in combined for marker in _NETWORK_ERROR_MARKERS
        ):
            pytest.skip(
                "scripts/wheel-smoke needs network access to PyPI; "
                f"tail: {(proc.stdout + proc.stderr)[-1000:]}"
            )
        pytest.fail(
            f"scripts/wheel-smoke exited {proc.returncode}\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    assert "wheel-smoke ok" in proc.stdout
    assert "wheel-smoke: Memory, intake, job and worker imports ok" in proc.stdout
