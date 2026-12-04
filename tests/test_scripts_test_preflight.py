"""Preflight stamp cache — gr514478.

The four stale-baked-venv checks (check-core-deps, check-dev-deps,
check-lock-pins, check-entry-points) run inside
``scripts/lib/pytest-inner.sh`` in the test
container. These tests run the real inner script against a fake ``python3``
on PATH that logs invocations, so the stamp behaviour — write on pass, skip
on hit, never stamp a failure or a heal — is checked against the shipped
bash, not a reimplementation.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the shipped bash script + fake python3 are POSIX-only",
)

REPO = Path(__file__).resolve().parent.parent

_FAKE_PY = r"""#!/usr/bin/env bash
set -u
printf '%s\n' "$*" >> "$FAKE_PY_LOG"
case "${1:-}" in
  scripts/lib/check-core-deps.py)     exit "${FAKE_FAIL_CORE:-0}" ;;
  scripts/lib/check-dev-deps.py)
    # FAKE_DEV_DEP emulates a dev-group dep missing from the baked image:
    # the check fails UNLESS the run is bridged by an AUTO_WITH --with
    # covering it (the autobridge overlay) — the gr519535 scenario.
    if [ -n "${FAKE_DEV_DEP:-}" ] \
      && [ "${AUTO_WITH:-}" != "--with ${FAKE_DEV_DEP}" ]; then exit 1; fi
    exit "${FAKE_FAIL_DEV:-0}"
    ;;
  scripts/lib/check-lock-pins.py)
    [ "${FAKE_LOCK_WARN:-0}" = "1" ] && echo "WARNING: stale precis-dev image" >&2
    exit "${FAKE_FAIL_LOCK:-0}"
    ;;
  scripts/lib/check-entry-points.py)
    [ "${FAKE_HEAL:-0}" = "1" ] && echo "precis-preflight: healed"
    exit "${FAKE_FAIL_EP:-0}"
    ;;
  scripts/lib/collect_count.py) echo 3; exit 0 ;;
esac
exit 0
"""


def _stage(tmp_path: Path) -> tuple[Path, Path]:
    tree = tmp_path / "tree"
    (tree / "scripts" / "lib").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "lib" / "pytest-inner.sh", tree / "scripts" / "lib")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    py = fakebin / "python3"
    py.write_text(_FAKE_PY, encoding="utf-8")
    py.chmod(0o755)
    return tree, fakebin


def _run(
    tmp_path: Path,
    *,
    key: str | None = "key1",
    stamp: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, list[str], Path]:
    """Run the staged inner script; return (rc, python3 arg log, stamp path)."""
    tree, fakebin = _stage(tmp_path)
    log = tmp_path / "py.log"
    log.write_text("", encoding="utf-8")
    stamp_path = tmp_path / "stamp"
    if stamp is not None:
        stamp_path.write_text(stamp, encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = f"{fakebin}{os.pathsep}{os.environ['PATH']}"
    env["FAKE_PY_LOG"] = str(log)
    env["PRECIS_PREFLIGHT_STAMP"] = str(stamp_path)
    env["PRECIS_AUTO_N"] = "0"
    # scripts/test exports AUTO_WITH on a stale image; the script under test
    # then neither skips on a hit nor stamps, whatever the case asks for.
    env.pop("AUTO_WITH", None)
    if key is not None:
        env["PRECIS_PREFLIGHT_KEY"] = key
    else:
        env.pop("PRECIS_PREFLIGHT_KEY", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(tree / "scripts" / "lib" / "pytest-inner.sh"), "tests/x.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return proc.returncode, log.read_text(encoding="utf-8").splitlines(), stamp_path


def _checks(log: list[str]) -> list[str]:
    return [line for line in log if line.startswith("scripts/lib/check-")]


def test_miss_runs_checks_and_writes_stamp(tmp_path: Path) -> None:
    rc, log, stamp_path = _run(tmp_path)
    assert rc == 0
    assert _checks(log) == [
        "scripts/lib/check-core-deps.py",
        "scripts/lib/check-dev-deps.py",
        "scripts/lib/check-lock-pins.py",
        "scripts/lib/check-entry-points.py --heal",
    ]
    assert log[-1].startswith("-P -m pytest")
    assert stamp_path.read_text(encoding="utf-8").strip() == "key1"


def test_hit_skips_checks(tmp_path: Path) -> None:
    rc, log, _ = _run(tmp_path, stamp="key1\n")
    assert rc == 0
    assert _checks(log) == []
    assert log[-1].startswith("-P -m pytest")


def test_key_change_rechecks_and_restamps(tmp_path: Path) -> None:
    rc, log, stamp_path = _run(tmp_path, key="key2", stamp="key1\n")
    assert rc == 0
    assert len(_checks(log)) == 4
    assert stamp_path.read_text(encoding="utf-8").strip() == "key2"


def test_failed_check_leaves_no_stamp_and_no_pytest(tmp_path: Path) -> None:
    rc, log, stamp_path = _run(tmp_path, extra_env={"FAKE_FAIL_CORE": "1"})
    assert rc == 1
    assert _checks(log) == ["scripts/lib/check-core-deps.py"]
    assert not any(line.startswith("-P -m pytest") for line in log)
    assert not stamp_path.exists()


def test_failed_dev_deps_check_leaves_no_stamp_and_no_pytest(tmp_path: Path) -> None:
    """gr519535: a missing dev-group package must stop the run BEFORE pytest —
    the gap used to surface only as quiet importorskip skips."""
    rc, log, stamp_path = _run(tmp_path, extra_env={"FAKE_FAIL_DEV": "1"})
    assert rc == 1
    assert _checks(log) == [
        "scripts/lib/check-core-deps.py",
        "scripts/lib/check-dev-deps.py",
    ]
    assert not any(line.startswith("-P -m pytest") for line in log)
    assert not stamp_path.exists()


def test_bridged_pass_writes_no_stamp_and_plain_run_rechecks(tmp_path: Path) -> None:
    """gr519535: an autobridged run passes the checks inside the --with
    overlay — the base venv still lacks the dep, so the pass must NOT
    stamp. The plain follow-up run hits no stamp, re-runs the checks and
    refuses on the same missing dep (the gripe's hole otherwise reopens)."""
    stamp = tmp_path / "shared-stamp"
    bridged = {
        "FAKE_DEV_DEP": "fake-dep",
        "AUTO_WITH": "--with fake-dep",
        "PRECIS_PREFLIGHT_STAMP": str(stamp),
    }
    rc, log, _ = _run(tmp_path / "bridged", extra_env=bridged)
    assert rc == 0
    assert log[-1].startswith("-P -m pytest")
    assert not stamp.exists()

    plain = {"FAKE_DEV_DEP": "fake-dep", "PRECIS_PREFLIGHT_STAMP": str(stamp)}
    rc2, log2, _ = _run(tmp_path / "plain", extra_env=plain)
    assert rc2 == 1
    assert _checks(log2) == [
        "scripts/lib/check-core-deps.py",
        "scripts/lib/check-dev-deps.py",
    ]
    assert not any(line.startswith("-P -m pytest") for line in log2)


def test_bridged_run_does_not_trust_a_plain_stamp(tmp_path: Path) -> None:
    """AUTO_WITH folds into the stamp key: a stamp written by a plain run
    is not a hit for a bridged run, so the overlay always rechecks."""
    rc, log, _ = _run(tmp_path, stamp="key1\n", extra_env={"AUTO_WITH": "--with x"})
    assert rc == 0
    assert len(_checks(log)) == 4


def test_heal_writes_no_stamp(tmp_path: Path) -> None:
    """A heal patched only the throwaway container — the next run must pay
    the checks again, so no stamp is written."""
    rc, log, stamp_path = _run(tmp_path, extra_env={"FAKE_HEAL": "1"})
    assert rc == 0
    assert len(_checks(log)) == 4
    assert log[-1].startswith("-P -m pytest")
    assert not stamp_path.exists()


def test_lock_pin_warning_is_shown_and_never_stamped(tmp_path: Path) -> None:
    """gr544137: check-lock-pins warns with exit 0 on version drift. A
    stamp written after that pass made the next run skip the check, so the
    drift went silent. The warning must reach stderr and leave no stamp."""
    stamp = tmp_path / "shared-stamp"
    env = {"FAKE_LOCK_WARN": "1", "PRECIS_PREFLIGHT_STAMP": str(stamp)}
    rc, log, _ = _run(tmp_path / "first", extra_env=env)
    assert rc == 0
    assert log[-1].startswith("-P -m pytest")
    assert not stamp.exists()

    rc2, log2, _ = _run(tmp_path / "second", extra_env=env)
    assert rc2 == 0
    assert "scripts/lib/check-lock-pins.py" in _checks(log2)


def test_lock_pin_warning_reaches_stderr(tmp_path: Path) -> None:
    tree, fakebin = _stage(tmp_path)
    log = tmp_path / "py.log"
    log.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = f"{fakebin}{os.pathsep}{os.environ['PATH']}"
    env.update(
        FAKE_PY_LOG=str(log),
        FAKE_LOCK_WARN="1",
        PRECIS_PREFLIGHT_STAMP=str(tmp_path / "stamp"),
        PRECIS_PREFLIGHT_KEY="key1",
        PRECIS_AUTO_N="0",
    )
    proc = subprocess.run(
        ["bash", str(tree / "scripts" / "lib" / "pytest-inner.sh"), "tests/x.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert "WARNING: stale precis-dev image" in proc.stderr


def test_no_key_runs_checks_without_stamping(tmp_path: Path) -> None:
    rc, log, stamp_path = _run(tmp_path, key=None)
    assert rc == 0
    assert len(_checks(log)) == 4
    assert not stamp_path.exists()
