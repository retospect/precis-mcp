"""gr558530: testmon fingerprints an extensionless file instead of crashing."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import _testmon_shim

core = pytest.importorskip("testmon.testmon_core")


def test_extensionless_file_gets_whole_file_fingerprint(tmp_path: Path) -> None:
    _testmon_shim.install()
    (tmp_path / "tool").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    tree = core.SourceTree(rootdir=str(tmp_path))

    tool = tree.get_file("tool")
    assert tool is not None
    assert tool.ext == ""
    assert len(tool.blocks) == 1
    assert tree.get_file("mod.py").ext == "py"


def test_install_is_idempotent() -> None:
    _testmon_shim.install()
    assert _testmon_shim.install() is False
    assert core.SourceTree.get_file._precis_ext_safe


pytest_plugins = ("pytester",)


def test_checked_marker_keeps_testmon_selection_and_records_it(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TESTMON_DATAFILE", str(pytester.path / ".testmondata"))
    repo = Path(__file__).resolve().parents[1]
    pytester.makeconftest(
        f"""
import sys
import pytest

sys.path.insert(0, {str(repo)!r})
from tests import _testmon_shim

@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    _testmon_shim.force_impact_selection(config)

def pytest_collection_finish(session):
    _testmon_shim.report_checked_targets(session.config, items=session.items)
"""
    )
    left = pytester.makepyfile(left="def value(): return 1")
    pytester.makepyfile(
        right="def value(): return 2",
        test_left="import left\ndef test_left(): assert left.value() > 0",
        test_right="import right\ndef test_right(): assert right.value() > 0",
    )
    args = ("-q", "-n0", "--testmon", "-m", "not slow")
    pytester.runpytest_subprocess(*args).assert_outcomes(passed=2)
    left.write_text("def value(): return 100\n", encoding="utf-8")

    changed = pytester.runpytest_subprocess(*args)
    assert changed.parseoutcomes()["passed"] == 1
    assert (
        'precis checked pytest targets: testmon ["test_left.py::test_left"]'
        in changed.stdout.lines
    )
    # Updating the map changes the next testmon selection. The original
    # transcript still gives the lander the exact node ID for a replay.
    after_update = pytester.runpytest_subprocess(*args)
    assert "precis checked pytest targets: testmon []" in after_update.stdout.lines
