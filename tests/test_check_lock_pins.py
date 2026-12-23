"""scripts/lib/check-lock-pins.py refuses an image whose packages differ from uv.lock.

gr494988: the precis-dev image carried autocatpath 0.30.0 while uv.lock pinned
0.31.0, so engine-versioned tests went red with no pointer at the environment.
The guard is pure (lock text + an injected installed-state lookup); no docker.
"""

from __future__ import annotations

import importlib.util
import sys
from importlib import metadata
from pathlib import Path
from types import ModuleType

import pytest
from _pytest.outcomes import Exit

REPO = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "check_lock_pins", REPO / "scripts" / "lib" / "check-lock-pins.py"
)
assert _SPEC and _SPEC.loader
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

COMMIT = "239654c82a99834e732b0b436edcfeaecd150541"
LOCK = f"""
[[package]]
name = "autocatpath"
version = "0.31.0"
source = {{ git = "https://example.invalid/catpath?rev={COMMIT}#{COMMIT}" }}

[[package]]
name = "torch"
version = "2.5.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "numpy"
version = "1.26.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "numpy"
version = "2.1.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "ruff"
version = "0.16.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "precis-mcp"
version = "0.1.0"
source = {{ editable = "." }}
dependencies = [
    {{ name = "autocatpath" }},
    {{ name = "numpy" }},
    {{ name = "Not-Baked" }},
]

[package.optional-dependencies]
ml = [
    {{ name = "torch" }},
]

[package.dev-dependencies]
dev = [
    {{ name = "ruff" }},
]

[[package]]
name = "Not-Baked"
version = "9.9.9"
source = {{ registry = "https://pypi.org/simple" }}
"""


def _stale(installed: dict[str, tuple[str, str | None]]) -> list[str]:
    return mod.stale_packages(LOCK, installed.get)


def test_matching_image_is_clean():
    assert not _stale(
        {
            "autocatpath": ("0.31.0", COMMIT),
            "torch": ("2.5.0+cpu", None),
            "numpy": ("1.26.0", None),
        }
    )


def test_old_autocatpath_is_named():
    stale = _stale({"autocatpath": ("0.30.0", "deadbeef")})
    assert len(stale) == 1
    assert "autocatpath (image 0.30.0, uv.lock 0.31.0)" in stale[0]


def test_same_version_other_git_commit_is_stale():
    assert _stale({"autocatpath": ("0.31.0", "deadbeef")})


def test_marker_fork_passes_if_any_pin_matches():
    assert not _stale({"numpy": ("2.1.0", None)})
    assert _stale({"numpy": ("2.0.0", None)})


def test_uninstalled_and_editable_are_skipped():
    assert not _stale({})
    assert not _stale({"precis-mcp": ("0.0.1", None)})


def test_git_pin_without_recorded_commit_is_stale():
    assert _stale({"autocatpath": ("0.31.0", None)})


def test_lookup_uses_canonical_names():
    seen = []
    mod.stale_packages(LOCK, lambda n: seen.append(n))
    assert "not-baked" in seen


def test_dev_group_tooling_is_not_checked():
    assert not _stale({"ruff": ("0.15.0", None)})


def test_local_version_suffix_ignored():
    assert not _stale({"torch": ("2.5.0+cu121", None)})


@pytest.fixture
def stale_image(monkeypatch, tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK, encoding="utf-8")
    monkeypatch.setattr(mod, "LOCK_PATH", lock)
    monkeypatch.setattr(
        mod,
        "installed_state",
        lambda name: ("0.30.0", None) if name == "autocatpath" else None,
    )
    monkeypatch.delenv("PRECIS_STRICT_LOCK_CHECK", raising=False)


def test_main_warns_by_default_naming_package_and_rebuild(stale_image, capsys):
    assert mod.main() == 0
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "autocatpath" in err
    assert "scripts/build-image precis-dev" in err


def test_main_refuses_under_strict_opt_in(stale_image, monkeypatch, capsys):
    monkeypatch.setenv("PRECIS_STRICT_LOCK_CHECK", "1")
    assert mod.main() == 1
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "autocatpath" in err


def test_main_silent_when_clean(monkeypatch, tmp_path, capsys):
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK, encoding="utf-8")
    monkeypatch.setattr(mod, "LOCK_PATH", lock)
    monkeypatch.setattr(mod, "installed_state", lambda name: None)
    assert mod.main() == 0
    assert capsys.readouterr().err == ""


def test_scripts_test_runs_the_guard_before_pytest():
    # The preflight chain lives in pytest-inner.sh (in-container half of
    # scripts/test); PRECIS_STRICT_LOCK_CHECK crosses on the outer compose run.
    inner = (REPO / "scripts" / "lib" / "pytest-inner.sh").read_text(encoding="utf-8")
    assert "scripts/lib/check-lock-pins.py" in inner
    assert inner.index("check-core-deps.py") < inner.index("check-lock-pins.py")
    assert inner.index("check-lock-pins.py") < inner.index("exec python3 -P -m pytest")
    assert "PRECIS_STRICT_LOCK_CHECK" in (REPO / "scripts" / "test").read_text(
        encoding="utf-8"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX script")
def test_real_lock_parses():
    assert "mcp-dispatch-pg" in mod.locked_pins(
        (REPO / "uv.lock").read_text(encoding="utf-8")
    )


# --- conftest skew refusal (gr564507) ----------------------------------------
# pytest-inner.sh only WARNS on drift, so the suite refuses in
# tests/conftest.py's pytest_configure. These tests pin the refusal's
# behaviour against tests.conftest itself (already imported by the session,
# so `import tests.conftest` returns the live module), exercised through the
# checker's own functions — conftest loads the real check-lock-pins.py, only
# uv.lock and the per-name installed-state lookup are faked (a wheel
# install is a state with commit=None: its direct_url.json records none).


def _conftest() -> ModuleType:
    import tests.conftest as conftest

    return conftest


def _locked_tree(
    conftest: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Serve LOCK as conftest's uv.lock; the checker stays the real one."""
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK, encoding="utf-8")
    monkeypatch.setattr(conftest, "_UV_LOCK_PATH", lock)
    monkeypatch.delenv("PRECIS_LOCK_SKEW_ALLOW", raising=False)


def test_locked_git_install_is_clean(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A VCS install records the resolved commit in direct_url.json — the
    # state the image rebuild produces.
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)
    installed = {"autocatpath": ("0.31.0", COMMIT)}
    assert conftest._lock_pin_stale(installed.get) == []
    conftest._refuse_skewed_engine_image(installed.get)


def test_wheel_install_is_stale_refusal_names_repair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A wheel records no commit, so the git-pinned entry can never pass —
    # the gr564507 postmortem overlay. The refusal marks it a revision skew
    # at the locked version and names the documented repair.
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)
    installed = {"autocatpath": ("0.31.0", None)}
    stale = conftest._lock_pin_stale(installed.get)
    assert len(stale) == 1
    assert "autocatpath (image 0.31.0, uv.lock 0.31.0)" in stale[0]
    assert "revision skew" in stale[0]
    assert "none recorded" in stale[0]
    assert COMMIT in stale[0]
    with pytest.raises(Exit) as excinfo:
        conftest._refuse_skewed_engine_image(installed.get)
    assert excinfo.value.returncode == int(pytest.ExitCode.USAGE_ERROR)
    msg = excinfo.value.msg
    assert "revision skew" in msg
    assert "builder image stale: coordinator task" in msg
    assert "scripts/build-image precis-dev" in msg
    assert "gh auth login" in msg
    assert "git+https://" not in msg
    assert "PRECIS_LOCK_SKEW_ALLOW" in msg
    assert "PRECIS_TEST_ENV" in msg
    assert "not authoritative" in msg


def test_version_skew_is_named_as_such(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)
    installed = {"autocatpath": ("0.30.0", COMMIT)}
    stale = conftest._lock_pin_stale(installed.get)
    assert len(stale) == 1
    assert "version skew" in stale[0]
    assert "revision skew" not in stale[0]


def test_checker_error_refuses_naming_cause_and_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)
    bad = tmp_path / "check-lock-pins.py"
    bad.write_text("raise RuntimeError('broken')", encoding="utf-8")
    monkeypatch.setattr(conftest, "_CHECK_LOCK_PINS_PATH", bad)
    with pytest.raises(Exit) as excinfo:
        conftest._refuse_skewed_engine_image(lambda name: None)
    assert excinfo.value.returncode == int(pytest.ExitCode.USAGE_ERROR)
    msg = excinfo.value.msg
    assert "could not run" in msg
    assert "check-lock-pins.py" in msg
    assert "PRECIS_LOCK_SKEW_ALLOW" in msg


def test_missing_lock_refuses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    conftest = _conftest()
    monkeypatch.setattr(conftest, "_UV_LOCK_PATH", tmp_path / "uv.lock")
    monkeypatch.delenv("PRECIS_LOCK_SKEW_ALLOW", raising=False)
    with pytest.raises(Exit) as excinfo:
        conftest._refuse_skewed_engine_image(lambda name: None)
    assert excinfo.value.returncode == int(pytest.ExitCode.USAGE_ERROR)
    assert "lockfile missing" in excinfo.value.msg
    assert "PRECIS_LOCK_SKEW_ALLOW" in excinfo.value.msg


def test_malformed_installed_metadata_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)

    (tmp_path / "direct_url.json").write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(
        metadata, "distribution", lambda name: metadata.PathDistribution(tmp_path)
    )

    with pytest.raises(Exit) as excinfo:
        conftest._refuse_skewed_engine_image()
    assert "autocatpath" in excinfo.value.msg
    assert "direct_url.json" in excinfo.value.msg
    assert excinfo.value.returncode == int(pytest.ExitCode.USAGE_ERROR)
    assert "PRECIS_LOCK_SKEW_ALLOW" in excinfo.value.msg


def test_conftest_refusal_passes_clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    conftest = _conftest()
    monkeypatch.delenv("PRECIS_LOCK_SKEW_ALLOW", raising=False)
    monkeypatch.setattr(conftest, "_lock_pin_stale", lambda installed=None: [])
    conftest._refuse_skewed_engine_image()


def test_override_lets_a_diagnostic_run_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conftest = _conftest()
    monkeypatch.setenv("PRECIS_LOCK_SKEW_ALLOW", "1")
    monkeypatch.setattr(
        conftest,
        "_lock_pin_stale",
        lambda *a, **k: pytest.fail("must not check"),
    )
    conftest._refuse_skewed_engine_image()


def test_pytest_configure_wires_the_refusal() -> None:
    conftest = _conftest()
    import inspect

    src = inspect.getsource(conftest.pytest_configure)
    assert "_check_canonical_test_image()" in src


@pytest.mark.parametrize("autobridge", [None, "0", "1"])
def test_lock_refusal_is_scoped_to_scripts_test(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, autobridge: str | None
) -> None:
    conftest = _conftest()
    _locked_tree(conftest, monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "installed_state", lambda name: ("0.30.0", COMMIT))
    # The hook imports a fresh module, so inject the checker's test lookup
    # through the same module-loading seam.
    monkeypatch.setattr(conftest, "_load_lock_pin_checker", lambda: mod)
    if autobridge is None:
        monkeypatch.delenv("PRECIS_TEST_AUTOBRIDGE", raising=False)
        conftest._check_canonical_test_image()
    else:
        monkeypatch.setenv("PRECIS_TEST_AUTOBRIDGE", autobridge)
        with pytest.raises(Exit, match="autocatpath.*version skew"):
            conftest._check_canonical_test_image()


def test_guard_and_preflight_share_one_check() -> None:
    # conftest imports the SAME scripts/lib module the preflight runs — the
    # refusal cannot disagree with the warning it replaces.
    conftest = _conftest()
    assert conftest._CHECK_LOCK_PINS_PATH.name == "check-lock-pins.py"
