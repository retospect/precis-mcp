"""Runtime environment-isolation guard tests and minimal static ratchet (gr8889115).

Inside the gate container, ``/opt/venv`` is writable; any test or transitive
child process that launches ``uv run`` without ``UV_NO_SYNC=1`` can sync the
environment against ``uv.lock`` mid-suite under live xdist workers.

Protection is runtime-first, all tests-side:

1. ``tests/conftest.py`` sets ``os.environ["UV_NO_SYNC"] = "1"`` unconditionally
   at import time (early, before third-party/project imports and before any
   test), so every child process that inherits the environment has it.
2. ``tests/_env_guard.py``, wired into ``tests/conftest.py``'s
   ``pytest_sessionstart``, ``pytest_sessionfinish``, ``pytest_testnodedown``,
   and ``pytest_terminal_summary`` hooks, fingerprints every installed
   distribution ``(name, version)`` plus ``pyvenv.cfg`` mtime at session start
   and fails the run with the exact diff on any mutation — in every xdist
   worker, the xdist controller, and serial runs.
3. ``tests/_uv_scripts.py::run_uv_script`` stays the sanctioned helper for
   launching ``uv run`` scripts with ``UV_NO_SYNC="1"`` forced last.

The static ratchet here enforces one rule: ``conftest.py``'s ``UV_NO_SYNC``
default and the fingerprint guard are present and cannot be disabled (no skip,
no env switch that turns them off).
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._env_guard import (
    EnvironmentFingerprint,
    diff_fingerprints,
)
from tests._uv_scripts import build_uv_script_env, run_uv_script

ROOT = Path(__file__).resolve().parents[1]
CONFTEST_PATH = ROOT / "tests" / "conftest.py"
ENV_GUARD_PATH = ROOT / "tests" / "_env_guard.py"

_REQUIRED_CONFTEST_HOOKS: tuple[tuple[str, str], ...] = (
    ("pytest_sessionstart", "record_session_start"),
    ("pytest_sessionfinish", "verify_session_end"),
    ("pytest_testnodedown", "collect_worker_drift"),
    ("pytest_terminal_summary", "report_terminal_summary"),
)

_REQUIRED_GUARD_FUNCS: tuple[str, ...] = (
    "capture_environment_fingerprint",
    "diff_fingerprints",
    "record_session_start",
    "collect_worker_drift",
    "verify_session_end",
    "report_terminal_summary",
)

_SKIP_NAMES = frozenset({"skip", "skipif", "xfail"})


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
        and node.attr == "environ"
    )


def _is_uv_no_sync_subscript(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and _is_os_environ(node.value)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "UV_NO_SYNC"
    )


def _is_unconditional_uv_no_sync_assign(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and _is_uv_no_sync_subscript(stmt.targets[0])
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value == "1"
    )


def _is_env_guard_call(stmt: ast.stmt, attr: str) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and isinstance(stmt.value.func.value, ast.Name)
        and stmt.value.func.value.id == "_env_guard"
        and stmt.value.func.attr == attr
    )


def _stmt_can_exit_early(stmt: ast.stmt) -> bool:
    """True if executing ``stmt`` could return or raise out of the enclosing hook."""
    for child in ast.walk(stmt):
        if isinstance(child, (ast.Return, ast.Raise)):
            return True
    return False


def _node_mentions_skip(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr in _SKIP_NAMES:
            return True
        if isinstance(child, ast.Name) and child.id in _SKIP_NAMES:
            return True
    return False


def _is_third_party_or_project_import(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Import):
        return any(
            alias.name.split(".", 1)[0] in {"pytest", "precis"} for alias in stmt.names
        )
    if isinstance(stmt, ast.ImportFrom) and stmt.module:
        return stmt.module.split(".", 1)[0] in {"pytest", "precis", "_pytest"}
    return False


def check_env_guard_ratchet(conftest_src: str, guard_src: str) -> list[str]:
    """Return findings if ``tests/conftest.py`` or ``tests/_env_guard.py`` weakens
    or removes the ``UV_NO_SYNC=1`` default or environment fingerprint guard."""
    findings: list[str] = []
    conftest_tree = ast.parse(conftest_src, filename="tests/conftest.py")
    guard_tree = ast.parse(guard_src, filename="tests/_env_guard.py")

    # 1. conftest.py sets os.environ["UV_NO_SYNC"] = "1" unconditionally at module
    #    top level, early (before third-party/project imports), and never clears it.
    uv_assign_idx: int | None = None
    first_ext_import_idx: int | None = None
    for idx, stmt in enumerate(conftest_tree.body):
        if uv_assign_idx is None and _is_unconditional_uv_no_sync_assign(stmt):
            uv_assign_idx = idx
        if first_ext_import_idx is None and _is_third_party_or_project_import(stmt):
            first_ext_import_idx = idx

    if uv_assign_idx is None:
        findings.append(
            'tests/conftest.py must set os.environ["UV_NO_SYNC"] = "1" '
            "unconditionally at module top level (not setdefault, not behind an if)"
        )
    elif first_ext_import_idx is not None and uv_assign_idx > first_ext_import_idx:
        findings.append(
            'tests/conftest.py must set os.environ["UV_NO_SYNC"] = "1" '
            "before third-party/project imports"
        )

    for node in ast.walk(conftest_tree):
        if isinstance(node, ast.Delete) and any(
            _is_uv_no_sync_subscript(t) for t in node.targets
        ):
            findings.append(
                'tests/conftest.py must not delete os.environ["UV_NO_SYNC"]'
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and _is_os_environ(node.func.value)
            and node.func.attr == "pop"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "UV_NO_SYNC"
        ):
            findings.append('tests/conftest.py must not pop os.environ["UV_NO_SYNC"]')
        if isinstance(node, ast.Assign) and any(
            _is_uv_no_sync_subscript(t) for t in node.targets
        ):
            if not (isinstance(node.value, ast.Constant) and node.value.value == "1"):
                findings.append(
                    'tests/conftest.py must only assign "1" to os.environ["UV_NO_SYNC"]'
                )

    # 2. conftest.py wires all four fingerprint guard hooks unconditionally.
    conftest_funcs = {
        stmt.name: stmt
        for stmt in conftest_tree.body
        if isinstance(stmt, ast.FunctionDef)
    }
    for hook_name, guard_attr in _REQUIRED_CONFTEST_HOOKS:
        func = conftest_funcs.get(hook_name)
        if func is None:
            findings.append(f"tests/conftest.py is missing hook {hook_name}")
            continue
        if any(_node_mentions_skip(dec) for dec in func.decorator_list):
            findings.append(f"tests/conftest.py::{hook_name} must not have a skip mark")
        if _node_mentions_skip(func):
            findings.append(f"tests/conftest.py::{hook_name} must not skip")
        wired = False
        saw_early_exit = False
        for stmt in func.body:
            if _is_env_guard_call(stmt, guard_attr):
                if saw_early_exit:
                    findings.append(
                        f"tests/conftest.py::{hook_name} calls _env_guard.{guard_attr} "
                        "after a conditional return/raise (would skip some sessions)"
                    )
                wired = True
                break
            if _stmt_can_exit_early(stmt):
                saw_early_exit = True
        if not wired:
            findings.append(
                f"tests/conftest.py::{hook_name} must unconditionally call "
                f"_env_guard.{guard_attr}(...)"
            )

    # 3. tests/_env_guard.py defines the guard and contains no env switch or skip.
    guard_funcs = {
        stmt.name: stmt for stmt in guard_tree.body if isinstance(stmt, ast.FunctionDef)
    }
    for req_fn in _REQUIRED_GUARD_FUNCS:
        if req_fn not in guard_funcs:
            findings.append(f"tests/_env_guard.py is missing function {req_fn}")

    for node in ast.walk(guard_tree):
        if _is_os_environ(node):
            findings.append(
                "tests/_env_guard.py must not read os.environ (no env switch may disable the guard)"
            )
            break
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr == "getenv"
        ):
            findings.append(
                "tests/_env_guard.py must not call os.getenv (no env switch may disable the guard)"
            )
            break
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            imported = {alias.name for alias in node.names}
            if imported & {"environ", "getenv"}:
                findings.append(
                    "tests/_env_guard.py must not import environ/getenv from os"
                )
                break

    if _node_mentions_skip(guard_tree):
        findings.append("tests/_env_guard.py must not skip or xfail")

    cap_fn = guard_funcs.get("capture_environment_fingerprint")
    if cap_fn is not None:
        has_distributions = any(
            isinstance(n, ast.Attribute) and n.attr == "distributions"
            for n in ast.walk(cap_fn)
        )
        has_pyvenv_cfg = any(
            isinstance(n, ast.Constant) and n.value == "pyvenv.cfg"
            for n in ast.walk(cap_fn)
        )
        has_sys_prefix = any(
            isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name)
            and n.value.id == "sys"
            and n.attr == "prefix"
            for n in ast.walk(cap_fn)
        )
        if not (has_distributions and has_pyvenv_cfg and has_sys_prefix):
            findings.append(
                "tests/_env_guard.py::capture_environment_fingerprint must inspect "
                "importlib.metadata.distributions() and Path(sys.prefix)/'pyvenv.cfg'"
            )

    sets_tests_failed = any(
        isinstance(n, ast.Attribute) and n.attr == "TESTS_FAILED"
        for n in ast.walk(guard_tree)
    )
    if not sets_tests_failed:
        findings.append(
            "tests/_env_guard.py must fail the session with pytest.ExitCode.TESTS_FAILED on drift"
        )

    return findings


def _isolated_pytest_env() -> dict[str, str]:
    """Environment for an inner pytest subprocess isolated from outer pytest/xdist."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_")
        and k not in {"PRECIS_SLICE_ID", "PRECIS_TEST_AUTOBRIDGE"}
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    return env


def test_conftest_sets_uv_no_sync_for_session() -> None:
    """tests/conftest.py sets os.environ['UV_NO_SYNC'] = '1' unconditionally on
    import, even when the parent process starts with UV_NO_SYNC=0."""
    assert os.environ.get("UV_NO_SYNC") == "1"
    env = {**os.environ, "UV_NO_SYNC": "0", "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, tests.conftest; print(os.environ.get('UV_NO_SYNC'))",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc.stdout.strip() == "1"


def test_run_uv_script_always_forces_uv_no_sync_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tests/_uv_scripts.py::run_uv_script always sets UV_NO_SYNC=1 last, even
    when caller env or os.environ explicitly passes UV_NO_SYNC=0."""
    caller_env = {"UV_NO_SYNC": "0", "KEEP_ME": "yes"}
    built = build_uv_script_env(caller_env)
    assert built["UV_NO_SYNC"] == "1"
    assert built["KEEP_ME"] == "yes"
    assert caller_env["UV_NO_SYNC"] == "0"  # caller dict is not mutated

    proc = run_uv_script(
        sys.executable,
        "-c",
        "import os; print(os.environ.get('UV_NO_SYNC'), os.environ.get('KEEP_ME'))",
        env=caller_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc.stdout.strip() == "1 yes"

    monkeypatch.setenv("UV_NO_SYNC", "0")
    proc_default = run_uv_script(
        sys.executable,
        "-c",
        "import os; print(os.environ.get('UV_NO_SYNC'))",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc_default.stdout.strip() == "1"

    empty_built = build_uv_script_env({})
    assert empty_built == {"UV_NO_SYNC": "1"}


def test_env_guard_ratchet_passes_on_repo() -> None:
    """tests/conftest.py and tests/_env_guard.py keep UV_NO_SYNC=1 and the
    runtime fingerprint guard active with no skip or env opt-out."""
    assert CONFTEST_PATH.is_file()
    assert ENV_GUARD_PATH.is_file()
    findings = check_env_guard_ratchet(
        CONFTEST_PATH.read_text(encoding="utf-8"),
        ENV_GUARD_PATH.read_text(encoding="utf-8"),
    )
    assert findings == [], "\n".join(findings)


def test_env_guard_ratchet_rejects_removed_or_disabled_guards() -> None:
    """The ratchet fails if conftest's UV_NO_SYNC default or the fingerprint
    guard is removed, weakened to setdefault, gated by an env switch, or skipped."""
    conftest_src = CONFTEST_PATH.read_text(encoding="utf-8")
    guard_src = ENV_GUARD_PATH.read_text(encoding="utf-8")

    conftest_mutations: list[tuple[str, str]] = [
        (
            "removed_uv_no_sync",
            conftest_src.replace('os.environ["UV_NO_SYNC"] = "1"', "pass"),
        ),
        (
            "weakened_to_setdefault",
            conftest_src.replace(
                'os.environ["UV_NO_SYNC"] = "1"',
                'os.environ.setdefault("UV_NO_SYNC", "1")',
            ),
        ),
        (
            "gated_uv_no_sync_behind_env",
            conftest_src.replace(
                'os.environ["UV_NO_SYNC"] = "1"',
                'if not os.environ.get("ALLOW_SYNC"):\n    os.environ["UV_NO_SYNC"] = "1"',
            ),
        ),
        (
            "removed_sessionstart_guard",
            conftest_src.replace("_env_guard.record_session_start(session)", "pass"),
        ),
        (
            "sessionstart_guard_after_hang_armed_return",
            conftest_src.replace(
                "    _env_guard.record_session_start(session)\n", ""
            ).replace(
                "    if not _hang_armed(session.config):\n        return\n",
                "    if not _hang_armed(session.config):\n        return\n"
                "    _env_guard.record_session_start(session)\n",
            ),
        ),
        (
            "removed_sessionfinish_guard",
            conftest_src.replace("_env_guard.verify_session_end(session)", "pass"),
        ),
        (
            "gated_sessionfinish_guard_behind_env",
            conftest_src.replace(
                "    _env_guard.verify_session_end(session)",
                '    if not os.environ.get("SKIP_ENV_GUARD"):\n'
                "        _env_guard.verify_session_end(session)",
            ),
        ),
        (
            "removed_testnodedown_guard",
            conftest_src.replace("_env_guard.collect_worker_drift(node)", "pass"),
        ),
        (
            "removed_terminal_summary_guard",
            conftest_src.replace(
                "_env_guard.report_terminal_summary(terminalreporter, config)", "pass"
            ),
        ),
    ]
    for label, mutated in conftest_mutations:
        assert mutated != conftest_src, f"mutation {label} was a no-op"
        findings = check_env_guard_ratchet(mutated, guard_src)
        assert findings, f"{label}: expected ratchet failure, got none"

    guard_mutations: list[tuple[str, str]] = [
        (
            "env_switch_in_guard",
            guard_src.replace(
                "def verify_session_end(session: pytest.Session) -> list[tuple[str, list[str]]]:\n",
                "def verify_session_end(session: pytest.Session) -> list[tuple[str, list[str]]]:\n"
                '    if os.environ.get("ALLOW_DRIFT"):\n'
                "        return []\n",
            ),
        ),
        (
            "skip_in_guard",
            guard_src.replace(
                "def verify_session_end(session: pytest.Session) -> list[tuple[str, list[str]]]:\n",
                "def verify_session_end(session: pytest.Session) -> list[tuple[str, list[str]]]:\n"
                '    pytest.skip("off")\n',
            ),
        ),
        (
            "missing_tests_failed_exit",
            guard_src.replace("pytest.ExitCode.TESTS_FAILED", "pytest.ExitCode.OK"),
        ),
    ]
    for label, mutated in guard_mutations:
        assert mutated != guard_src, f"mutation {label} was a no-op"
        findings = check_env_guard_ratchet(conftest_src, mutated)
        assert findings, f"{label}: expected ratchet failure, got none"


def test_diff_fingerprints_formats_all_change_kinds(tmp_path: Path) -> None:
    """diff_fingerprints reports version changes, additions, removals, and
    pyvenv.cfg mtime changes in exact human-readable lines."""
    cfg = tmp_path / "pyvenv.cfg"
    before = EnvironmentFingerprint(
        distributions=(
            ("keep", "1.0"),
            ("oldpkg", "2.0"),
            ("pytest", "9.0.3"),
        ),
        pyvenv_cfg_path=cfg,
        pyvenv_cfg_mtime_ns=1000,
    )
    assert diff_fingerprints(before, before) == []

    after = EnvironmentFingerprint(
        distributions=(
            ("keep", "1.0"),
            ("newpkg", "1.0"),
            ("pytest", "9.1.1"),
        ),
        pyvenv_cfg_path=cfg,
        pyvenv_cfg_mtime_ns=2000,
    )
    assert diff_fingerprints(before, after) == [
        "+newpkg 1.0",
        "-oldpkg 2.0",
        "pytest 9.0.3 -> 9.1.1",
        "pyvenv.cfg mtime changed (1000 -> 2000)",
    ]


def test_session_guard_fails_on_distribution_mutation_serial(tmp_path: Path) -> None:
    """A fake distribution mutation during a serial pytest session fails the
    session with every changed package line printed."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        """\
import importlib.metadata
from pathlib import Path
from types import SimpleNamespace

import tests.conftest as _c

_c._HANG_DUMP_DIR = Path(__file__).parent / "hang-dumps"
_BASELINE = [
    SimpleNamespace(name="keep", version="1.0"),
    SimpleNamespace(name="oldpkg", version="2.0"),
    SimpleNamespace(name="pytest", version="9.0.3"),
]
setattr(importlib.metadata, "distributions", lambda *a, **kw: list(_BASELINE))

pytest_sessionstart = _c.pytest_sessionstart
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_terminal_summary = _c.pytest_terminal_summary
""",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(
        """\
import importlib.metadata
from types import SimpleNamespace

import pytest


@pytest.fixture
def mutate_installed_dists() -> None:
    mutated = [
        SimpleNamespace(name="keep", version="1.0"),
        SimpleNamespace(name="newpkg", version="1.0"),
        SimpleNamespace(name="pytest", version="9.1.1"),
    ]
    setattr(importlib.metadata, "distributions", lambda *a, **kw: list(mutated))


def test_passes_while_mutating_env(mutate_installed_dists: None) -> None:
    assert True
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=_isolated_pytest_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == int(pytest.ExitCode.TESTS_FAILED), combined
    assert "pytest 9.0.3 -> 9.1.1" in combined, combined
    assert "+newpkg 1.0" in combined, combined
    assert "-oldpkg 2.0" in combined, combined
    assert "keep 1.0" not in combined, combined


def test_session_guard_fails_on_pyvenv_cfg_mtime_touch_serial(tmp_path: Path) -> None:
    """Touching the environment's pyvenv.cfg marker during a session fails the
    session with 'pyvenv.cfg mtime changed'."""
    fake_venv = tmp_path / "fake-venv"
    fake_venv.mkdir()
    (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        f"""\
import sys
from pathlib import Path

import tests.conftest as _c

_c._HANG_DUMP_DIR = Path(__file__).parent / "hang-dumps"
sys.prefix = {str(fake_venv)!r}

pytest_sessionstart = _c.pytest_sessionstart
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_terminal_summary = _c.pytest_terminal_summary
""",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(
        """\
import os
import sys
from pathlib import Path

import pytest


@pytest.fixture
def touch_marker() -> None:
    cfg = Path(sys.prefix) / "pyvenv.cfg"
    st = cfg.stat()
    os.utime(cfg, (st.st_atime, st.st_mtime + 10))


def test_touches_pyvenv_cfg(touch_marker: None) -> None:
    assert (Path(sys.prefix) / "pyvenv.cfg").is_file()
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=_isolated_pytest_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == int(pytest.ExitCode.TESTS_FAILED), combined
    assert "pyvenv.cfg mtime changed" in combined, combined


def test_session_guard_fails_in_xdist_worker_and_controller(tmp_path: Path) -> None:
    """The environment guard runs independently in every xdist worker AND in
    the controller: a worker-only mutation or a controller-only mutation both
    fail the run with the changed line."""
    # Case A: mutation occurs inside xdist worker gw0 only; controller stays clean.
    worker_dir = tmp_path / "worker_case"
    worker_dir.mkdir()
    (worker_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (worker_dir / "conftest.py").write_text(
        """\
import importlib.metadata
from pathlib import Path
from types import SimpleNamespace

import tests.conftest as _c

_c._HANG_DUMP_DIR = Path(__file__).parent / "hang-dumps"
_BASELINE = [SimpleNamespace(name="pytest", version="9.0.3")]
setattr(importlib.metadata, "distributions", lambda *a, **kw: list(_BASELINE))

pytest_sessionstart = _c.pytest_sessionstart
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_testnodedown = _c.pytest_testnodedown
pytest_terminal_summary = _c.pytest_terminal_summary
""",
        encoding="utf-8",
    )
    (worker_dir / "test_probe.py").write_text(
        """\
import importlib.metadata
from types import SimpleNamespace


def test_worker_mutates_env(worker_id: str) -> None:
    assert worker_id == "gw0"
    mutated = [SimpleNamespace(name="pytest", version="9.1.1")]
    setattr(importlib.metadata, "distributions", lambda *a, **kw: list(mutated))
""",
        encoding="utf-8",
    )
    worker_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "no:cacheprovider",
            "-n1",
            "--max-worker-restart=0",
            "--basetemp",
            str(worker_dir / "worker-tmp"),
            "test_probe.py",
        ],
        cwd=worker_dir,
        env=_isolated_pytest_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    worker_out = worker_proc.stdout + worker_proc.stderr
    assert worker_proc.returncode == int(pytest.ExitCode.TESTS_FAILED), worker_out
    assert "[gw0]" in worker_out, worker_out
    assert "pytest 9.0.3 -> 9.1.1" in worker_out, worker_out
    assert "[controller]" not in worker_out, worker_out

    # Case B: mutation occurs inside xdist controller only; worker gw0 stays clean.
    ctrl_dir = tmp_path / "controller_case"
    ctrl_dir.mkdir()
    (ctrl_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (ctrl_dir / "conftest.py").write_text(
        """\
import importlib.metadata
from pathlib import Path
from types import SimpleNamespace

import pytest

import tests.conftest as _c

_c._HANG_DUMP_DIR = Path(__file__).parent / "hang-dumps"
_BASELINE = [SimpleNamespace(name="pytest", version="9.0.3")]
setattr(importlib.metadata, "distributions", lambda *a, **kw: list(_BASELINE))

pytest_sessionstart = _c.pytest_sessionstart
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_testnodedown = _c.pytest_testnodedown
pytest_terminal_summary = _c.pytest_terminal_summary


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: object) -> None:
    # Runs only in the xdist controller process, between sessionstart and sessionfinish.
    mutated = [
        SimpleNamespace(name="pytest", version="9.0.3"),
        SimpleNamespace(name="ctrlpkg", version="0.1"),
    ]
    setattr(importlib.metadata, "distributions", lambda *a, **kw: list(mutated))
""",
        encoding="utf-8",
    )
    (ctrl_dir / "test_probe.py").write_text(
        """\
def test_worker_is_clean(worker_id: str) -> None:
    assert worker_id == "gw0"
""",
        encoding="utf-8",
    )
    ctrl_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "no:cacheprovider",
            "-n1",
            "--max-worker-restart=0",
            "--basetemp",
            str(ctrl_dir / "worker-tmp"),
            "test_probe.py",
        ],
        cwd=ctrl_dir,
        env=_isolated_pytest_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    ctrl_out = ctrl_proc.stdout + ctrl_proc.stderr
    assert ctrl_proc.returncode == int(pytest.ExitCode.TESTS_FAILED), ctrl_out
    assert "[controller]" in ctrl_out, ctrl_out
    assert "+ctrlpkg 0.1" in ctrl_out, ctrl_out
    assert "[gw0]" not in ctrl_out, ctrl_out


def test_session_guard_passes_when_environment_unchanged(tmp_path: Path) -> None:
    """A clean session with no distribution or pyvenv.cfg changes exits 0."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        """\
from pathlib import Path

import tests.conftest as _c

_c._HANG_DUMP_DIR = Path(__file__).parent / "hang-dumps"

pytest_sessionstart = _c.pytest_sessionstart
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_terminal_summary = _c.pytest_terminal_summary
""",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(
        "def test_clean() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=_isolated_pytest_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "environment mutated" not in combined, combined


def test_capture_environment_fingerprint_handles_missing_pyvenv_cfg(
    tmp_path: Path,
) -> None:
    """capture_environment_fingerprint records None mtime if pyvenv.cfg is
    absent and detects if pyvenv.cfg is later created or deleted."""
    from tests._env_guard import capture_environment_fingerprint

    missing = capture_environment_fingerprint(
        distributions=[SimpleNamespace(name="pkg", version="1.0")],
        prefix=tmp_path,
    )
    assert missing.pyvenv_cfg_mtime_ns is None

    (tmp_path / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    present = capture_environment_fingerprint(
        distributions=[SimpleNamespace(name="pkg", version="1.0")],
        prefix=tmp_path,
    )
    assert present.pyvenv_cfg_mtime_ns is not None
    diffs = diff_fingerprints(missing, present)
    assert len(diffs) == 1
    assert diffs[0].startswith("pyvenv.cfg mtime changed (missing -> ")
