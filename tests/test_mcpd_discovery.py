"""An optional wrapper must have one owner and cannot stand in for a core kind."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from mcp_dispatch import GET, Plugin, action

from precis.mcpd.host import build_dispatch
from precis.mcpd.kinds import KINDS, all_kinds, plugin_kinds


class OptionalReader(Plugin):
    """Provide one read-only test action."""

    @action(GET)
    def get(self, call: object) -> str:
        """Show the fixture.

        Returns:
            A fixed label.

        Example:
            get {"path":"example/get"}
        """
        return "fixture"


def _metadata(root: Path, package: str, kind: str, target: str) -> None:
    dist = root / f"{package}-0.0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {package}\nVersion: 0.0.1\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text(
        f"[precis.mcpd_kinds]\n{kind} = {target}\n", encoding="utf-8"
    )


TARGET = __name__ + ":OptionalReader"


def test_healthy_reader_is_independent_of_missing_or_invalid_plugins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _metadata(tmp_path, "fixturehealthy", "example", TARGET)
    _metadata(tmp_path, "fixturemissing", "unavailable", "no_such_host_package:Missing")
    _metadata(tmp_path, "fixtureinvalid", "wrong", "builtins:dict")
    monkeypatch.syspath_prepend(str(tmp_path))
    installed = plugin_kinds()
    assert installed["example"] is OptionalReader
    assert "unavailable" not in installed
    assert "wrong" not in installed
    assert "example" in build_dispatch().registry.names()


def test_duplicate_readers_are_both_refused_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("fixturefirst", "fixturesecond"):
        _metadata(tmp_path, name, "example", TARGET)
    monkeypatch.syspath_prepend(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        assert "example" not in plugin_kinds()
    assert "example" in caplog.text
    assert "example" not in build_dispatch().registry.names()


@pytest.mark.parametrize("name", ["memory", "todo", "seal", "alert", "job"])
def test_optional_readers_cannot_enable_or_replace_builtin_routes(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _metadata(tmp_path, "fixtureother", name, TARGET)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    assert name not in plugin_kinds()
    assert all_kinds().get(name) is KINDS.get(name)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
    assert all_kinds()[name] is not OptionalReader


class CannotStart(Plugin):
    """Simulate an optional package with a missing runtime asset."""

    def __init__(self) -> None:
        raise FileNotFoundError("missing optional index")


@pytest.mark.parametrize("failure", ["invalid_source", "init_error"])
def test_failed_optional_package_does_not_disable_other_reads(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _metadata(tmp_path, "fixturehealthy", "example", TARGET)
    if failure == "invalid_source":
        (tmp_path / "fixture_invalid_plugin.py").write_text(
            "class Reader(:\n", encoding="utf-8"
        )
        target = "fixture_invalid_plugin:Reader"
    else:
        target = __name__ + ":CannotStart"
    _metadata(tmp_path, "fixturebad", "broken", target)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    with caplog.at_level(logging.WARNING):
        names = set(build_dispatch().registry.names())
    assert {"memory", "example"} <= names
    assert "broken" not in names and "broken" in caplog.text


def test_explicit_plugins_still_report_registration_failures() -> None:
    with pytest.raises(FileNotFoundError, match="optional index"):
        build_dispatch({"required": CannotStart})
