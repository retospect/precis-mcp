"""An optional wrapper must have one owner and cannot stand in for a core kind."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from mcp.types import CallToolResult, TextContent
from mcp_dispatch import GET, DispatchError, Plugin, action

from precis.mcpd.host import Host, build_dispatch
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


# ------------------------------------------- the operator's disabled kinds


class Addressed(Plugin):
    """Provide one read whose answer depends on its id."""

    @action(GET)
    def get(self, call: object, *, id: str | None = None) -> str:
        """Show one fixture entry.

        Args:
            id: The entry to show; only "known" exists.

        Returns:
            The entry's label.

        Example:
            get {"path":"example/get","id":"known"}
        """
        if id != "known":
            raise DispatchError(
                "NotFound",
                f"no fixture entry {id!r}",
                hint='get {"path":"example/get","id":"known"}',
            )
        return "entry known"


ADDRESSED = __name__ + ":Addressed"


@pytest.fixture
def two_readers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install ``example`` (answers by id) and ``other`` (one fixed answer)."""
    _metadata(tmp_path, "fixtureexample", "example", ADDRESSED)
    _metadata(tmp_path, "fixtureother", "other", TARGET)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)


def _refused(reply: str | CallToolResult) -> str:
    assert isinstance(reply, CallToolResult) and reply.isError, reply
    return "".join(c.text for c in reply.content if isinstance(c, TextContent))


@pytest.mark.usefixtures("two_readers")
@pytest.mark.parametrize("switch", ["example", "skill:kept, example:off in this test"])
def test_operator_disabled_reader_is_refused_whatever_the_id(
    switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", switch)
    # Discovery finds the package; the host does not mount it.
    assert plugin_kinds()["example"] is Addressed
    kinds = all_kinds()
    assert "example" not in kinds and kinds["other"] is OptionalReader
    host = Host(build_dispatch())
    assert "example" not in host.registry.names()
    refusals = {
        _refused(host.execute("get", {"path": "example/get", **arguments}))
        for arguments in ({"id": "known"}, {"id": "invented"}, {"id": "../x~0"}, {})
    }
    assert len(refusals) == 1, refusals
    (refusal,) = refusals
    assert refusal.startswith("[error:NotFound] no package 'example'")
    assert "known" not in refusal and "entry" not in refusal
    assert host.execute("get", {"path": "other/get"}) == "fixture"


@pytest.mark.usefixtures("two_readers")
def test_operator_disabled_reader_fails_only_its_own_batch_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "example")
    reply = Host(build_dispatch()).execute(
        "get",
        {
            "calls": [
                {"path": "example/get", "id": "known"},
                {"path": "other/get"},
                {"path": "example/get", "id": "invented"},
            ]
        },
    )
    assert isinstance(reply, str), reply  # not every item failed
    first, second, third = reply.split("\n\n[")[1:]
    assert first.startswith("1] example/get\n[error:NotFound] no package 'example'")
    assert second == "2] other/get\nfixture"
    assert third.removeprefix("3]") == first.removeprefix("1]")


@pytest.mark.usefixtures("two_readers")
def test_enabled_reader_is_unaffected_by_another_kinds_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "other")
    kinds = all_kinds()
    assert kinds["example"] is Addressed and "other" not in kinds
    host = Host(build_dispatch())
    assert host.execute("get", {"path": "example/get", "id": "known"}) == "entry known"
    refusal = _refused(host.execute("get", {"path": "example/get", "id": "invented"}))
    assert refusal.startswith("[error:NotFound] no fixture entry 'invented'")
    assert _refused(host.execute("get", {"path": "other/get"})).startswith(
        "[error:NotFound] no package 'other'"
    )


@pytest.mark.parametrize("profile", ["dispatch", "command", "typed"])
def test_skill_visibility_follows_mounted_wrappers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Only a live dispatch wrapper can satisfy a guide's declared kind."""
    from mcp.server.fastmcp import FastMCP

    from precis import server
    from precis.config import PrecisConfig
    from precis.dispatch import Hub
    from precis.handlers.skill import _availability_gap
    from precis.kind_gate import Loadability
    from precis.mcp_modalities import _enumerate_prompt_skills
    from precis.mcpd.host import Host
    from precis.runtime import PrecisRuntime
    from tests._skill_corpus import _install_corpus, _md

    for kind in ("example", "disabled", "refused"):
        _metadata(tmp_path, "fixture" + kind, kind, TARGET)
    _metadata(tmp_path, "fixturebad", "broken", __name__ + ":CannotStart")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    host = Host(build_dispatch())
    monkeypatch.setattr("precis.mcpd.host.get_host", lambda: host)
    monkeypatch.setattr(server, "mcp", FastMCP("fixture"))
    kinds = ("example", "disabled", "refused", "broken", "memory", "absent")
    _install_corpus(
        monkeypatch, {f"precis-{k}-help": _md(front=f"kinds: [{k}]") for k in kinds}
    )
    hub = Hub(
        loadabilities={"refused": Loadability("refused", False, "store required")}
    )
    runtime = PrecisRuntime(PrecisConfig(kinds_disabled="disabled:offline"), hub)
    server._wire_modalities(runtime)

    assert hub.kinds == set()
    prompts = _enumerate_prompt_skills(runtime)
    for kind in kinds:
        slug = f"precis-{kind}-help"
        visible = profile == "dispatch" and kind == "example"
        assert (_availability_gap(slug, hub=hub) is None) == visible, kind
        assert (slug in prompts) == visible, kind
