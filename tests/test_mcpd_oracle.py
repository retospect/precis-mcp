"""The host serves the oracle plugin, which ships with it as a wheel of its own.

``precis-oracle`` is a dependency of the host. Its one class reaches the host
through the ``precis.mcpd_kinds`` entry-point group and reads its traditions
out of its own wheel. These tests run the installed plugin on the real host:
what is mounted, what a call answers over an MCP session, what the request
gates judge the call as, and what the listing and the connection banner say.
The plugin's own behaviour (every entry, every refusal) is tested in its
package.
"""

from __future__ import annotations

import asyncio
import re
from importlib.metadata import entry_points
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from precis_oracle import Oracle

from precis import mcp_identity, server
from precis.kind_gate import Loadability
from precis.mcp_identity import CapabilityIdentity
from precis.mcpd import gates
from precis.mcpd import host as host_module
from precis.mcpd.host import Host, build_dispatch, runtime_unavailable
from precis.mcpd.kinds import MCPD_KINDS_GROUP, all_kinds, plugin_kinds
from precis.mcpd.tools import register_dispatch_tools
from precis.runtime import PrecisRuntime
from precis.tools import core
from tests.mcpd_stub import ask, text_of

STOIC_3 = {"path": "oracle/get", "id": "stoic~3"}


@pytest.fixture(autouse=True)
def served(monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime) -> Host:
    """The dispatch profile with the host as a process builds it: every
    installed kind, no stub."""
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    monkeypatch.setattr(server, "_mcp_profile", lambda: "dispatch")
    host = Host(build_dispatch(), unavailable=runtime_unavailable)
    monkeypatch.setattr(host_module, "get_host", lambda: host)
    return host


def one(host: Host, **arguments: Any) -> types.CallToolResult:
    return ask(host, ("get", arguments))[0]


# ------------------------------------------------------------- what is mounted


def test_oracle_is_mounted_once_from_its_own_wheel(served: Host) -> None:
    found = [ep for ep in entry_points(group=MCPD_KINDS_GROUP) if ep.name == "oracle"]
    assert [ep.value for ep in found] == ["precis_oracle:Oracle"]
    assert plugin_kinds()["oracle"] is Oracle
    assert all_kinds()["oracle"] is Oracle
    assert served.registry.names().count("oracle") == 1
    package = served.registry.package("oracle")
    assert isinstance(package.plugin, Oracle)
    assert {(name, a.tool) for name, a in package.actions.items()} == {("get", "get")}
    assert package.search is None


def test_package_file_get_is_not_mounted(served: Host) -> None:
    assert "package-file" not in served.registry.names()
    refused = one(served, path="package-file/get", id="oracle/stoic.yaml")
    assert refused.isError
    assert text_of(refused).startswith("[error:NotFound] no package 'package-file'")
    assert "stoic.yaml" not in text_of(refused)


# ------------------------------------------------------------ what it answers


def test_catalogue_has_twelve_traditions_and_345_entries(served: Host) -> None:
    result = one(served, path="oracle/get")
    assert not result.isError, text_of(result)
    text = text_of(result)
    assert text.startswith("traditions: 12, entries: 345")
    rows = re.findall(r"^([a-z-]+): .+ \((\d+)\)$", text, re.MULTILINE)
    assert len(rows) == 12 and len({slug for slug, _ in rows}) == 12
    assert sum(int(count) for _, count in rows) == 345
    assert ("stoic", "22") in rows and ("proverbs-buddhist", "60") in rows


def test_an_address_reads_its_entry_every_time(served: Host) -> None:
    first, second = ask(served, ("get", STOIC_3), ("get", STOIC_3))
    assert not first.isError, text_of(first)
    lines = text_of(first).split("\n")
    assert lines[0] == "address: stoic~3"
    assert "title: The dichotomy of control" in lines
    assert text_of(second) == text_of(first)


def test_batch_with_one_invalid_id_fails_only_that_item(served: Host) -> None:
    result = one(served, calls=[{"path": "oracle/get", "id": "buddhist~1"}, STOIC_3])
    assert not result.isError, text_of(result)
    head, first, second = text_of(result).split("\n\n[", 2)
    assert "1 ok, 1 failed" in head
    assert first.startswith("1] oracle/get\n[error:NotFound] ")
    assert "'buddhist'" in first and "proverbs-buddhist" in first
    assert second.startswith("2] oracle/get\naddress: stoic~3\n")
    assert "title: The dichotomy of control" in second


# ------------------------------------------------------- what the gates judge


def test_gates_judge_an_oracle_call_as_a_read_of_kind_oracle(served: Host) -> None:
    def judged(arguments: dict[str, Any]) -> Any:
        return gates.request_calls(served.registry, "get", arguments)

    assert judged({"path": "oracle/get"}) == [("get", {"kind": "oracle"})]
    assert judged(STOIC_3) == [("get", {"kind": "oracle", "id": "stoic~3"})]
    assert judged({"path": "oracle/get", "id": "stoic", "view": "index"}) == [
        ("get", {"kind": "oracle", "id": "stoic", "view": "index"})
    ]
    assert judged({"calls": [{"path": "oracle/get", "id": "invented~9"}, STOIC_3]}) == [
        ("get", {"kind": "oracle", "id": "invented~9"}),
        ("get", {"kind": "oracle", "id": "stoic~3"}),
    ]
    # No action is mounted behind it, and the gate still asks for all of Oracle.
    assert judged({"path": "package-file/get", "id": "oracle/stoic.yaml"}) == [
        ("get", {"kind": "oracle"})
    ]
    assert served.describe("get", STOIC_3) == ("get", "oracle", None)


def _session(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    scopes: tuple[str, ...],
    *calls: dict[str, Any],
) -> list[types.CallToolResult]:
    """``calls`` over an MCP session with the production request guard, as a
    capability token holding ``scopes``."""
    app = FastMCP("oracle-gates")
    register_dispatch_tools(app, host, offload=server._offload_sync)
    server._install_personal_scope_gate(app)
    stamps = {mcp_identity.SCOPE_CAPABILITY: CapabilityIdentity(1, 1, "t", scopes)}
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(request=SimpleNamespace(scope=stamps)),
        session=SimpleNamespace(),
    )
    monkeypatch.setattr(app, "get_context", lambda: ctx)

    async def go() -> list[types.CallToolResult]:
        async with create_connected_server_and_client_session(app) as session:
            return [await session.call_tool("get", arguments) for arguments in calls]

    return asyncio.run(go())


@pytest.mark.parametrize("scopes", [("read:oracle",), ("read",)])
def test_a_token_that_may_read_oracle_is_served(
    served: Host, monkeypatch: pytest.MonkeyPatch, scopes: tuple[str, ...]
) -> None:
    (result,) = _session(served, monkeypatch, scopes, STOIC_3)
    assert not result.isError, text_of(result)
    assert "title: The dichotomy of control" in text_of(result)


def test_a_token_without_oracle_gets_one_refusal_whatever_the_id(
    served: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _session(
        served,
        monkeypatch,
        ("read:memory",),
        STOIC_3,
        {"path": "oracle/get", "id": "invented~9"},
        {"path": "oracle/get"},
        {"calls": [STOIC_3, {"path": "oracle/get", "id": "invented~9"}]},
    )
    assert all(result.isError for result in results)
    # The answer itself is the first block; a session's first reply also
    # carries the voice note as a second one.
    refusals = {text_of(types.CallToolResult(content=r.content[:1])) for r in results}
    assert len(refusals) == 1, refusals
    (refusal,) = refusals
    assert "does not permit this call" in refusal
    assert "stoic" not in refusal and "invented" not in refusal


# ------------------------------------------------ the operator's disable switch


def test_operator_disabled_oracle_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "oracle")
    assert "oracle" not in all_kinds()
    host = Host(build_dispatch(), unavailable=runtime_unavailable)
    assert "oracle" not in host.registry.names()
    known, invented, batch, listing = ask(
        host,
        ("get", STOIC_3),
        ("get", {"path": "oracle/get", "id": "invented~9"}),
        ("get", {"calls": [STOIC_3, {"path": "handle/?"}]}),
        ("get", {"path": "?"}),
    )
    assert known.isError and invented.isError
    assert text_of(known) == text_of(invented)
    assert text_of(known).startswith("[error:NotFound] no package 'oracle'")
    assert not batch.isError, text_of(batch)
    assert "1 ok, 1 failed" in text_of(batch)
    assert "[1] oracle/get\n[error:NotFound] no package 'oracle'" in text_of(batch)
    assert "- oracle:" not in text_of(listing) and "- handle:" in text_of(listing)


# ------------------------------------------- the listing and the banner


def _oracle_line(host: Host) -> str:
    listing = text_of(one(host, path="?"))
    (line,) = [l for l in listing.split("\n") if l.startswith("- oracle:")]
    return line


def test_listing_and_banner_do_not_call_the_served_oracle_unavailable(
    served: Host, runtime_stateless: PrecisRuntime
) -> None:
    """A database on the new layout gives an older ``oracle`` handler of
    another distribution the verdict "not on the new layout yet". That
    handler is not what answers ``oracle/get`` here."""
    assert _oracle_line(served).endswith("read by number.")
    assert "oracle" not in server._build_instructions(runtime_stateless)

    verdicts = runtime_stateless.hub.loadabilities
    verdicts["oracle"] = Loadability("oracle", False, "not on the new layout yet")
    verdicts["chem"] = Loadability("chem", False, "not on the new layout yet")
    assert "oracle" not in runtime_unavailable()
    assert runtime_unavailable()["chem"] == "not on the new layout yet"
    assert "unavailable" not in _oracle_line(served)
    banner = server._build_instructions(runtime_stateless)
    assert "chem (not on the new layout yet)" in banner
    assert "oracle" not in banner
    assert not one(served, **STOIC_3).isError


def test_banner_keeps_the_verdict_when_oracle_is_not_mounted(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "oracle")
    verdicts = runtime_stateless.hub.loadabilities
    verdicts["oracle"] = Loadability("oracle", False, "prohibited")
    assert runtime_unavailable()["oracle"] == "prohibited"
    assert "oracle (prohibited)" in server._build_instructions(runtime_stateless)
