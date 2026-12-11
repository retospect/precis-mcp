"""Every deployed launcher of a stdio ``precis serve`` declares a source
(gr8888386).

Owner authority is a positive match on a declared source
(``precis.principal.holds_owner_authority``): a spawned server that declares
nothing must not be read as the person at the host. Each launcher below is
judged on the env its ``precis serve`` actually receives; a new launch file
under ``deploy/`` or ``docker/`` that no test here covers fails the census.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import jinja2
import pytest

from precis.principal import LOCAL_OWNER_SOURCES
from precis.workers.envelope import Envelope
from precis.workers.executors import agent_container as ac

ROOT = Path(__file__).resolve().parents[1]

#: The launch files that start a stdio ``precis serve``, by repo path.
CHAT = "deploy/roles/precis_web/templates/chat_mcp.json.j2"
CLAUDE_TURN = "deploy/roles/asa_bot/templates/claude_mcp.json.j2"
CONTAINER = "docker/agent-mcp.json"
COVERED = {CHAT, CLAUDE_TURN, CONTAINER}

_SERVE_ARGS = re.compile(r'"args"\s*:\s*\[\s*"serve"')


def _declared(env: dict[str, Any]) -> list[str]:
    """The sources an env declares, as the server would read them."""
    return [
        str(env[key]).strip()
        for key in ("PRECIS_CURRENT_SOURCE", "PRECIS_SOURCE")
        if str(env.get(key, "")).strip() and "${" not in str(env[key])
    ]


def _assert_declares_a_non_owner_source(env: dict[str, Any], where: str) -> None:
    sources = _declared(env)
    assert sources, f"{where}: precis serve starts with no explicit source"
    assert not any(s.lower() in LOCAL_OWNER_SOURCES for s in sources), (
        where,
        sources,
    )


def _render(path: str) -> dict[str, Any]:
    jenv = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    jenv.filters["mandatory"] = lambda value: value
    text = (ROOT / path).read_text(encoding="utf-8")
    rendered = jenv.from_string(text).render(
        precis_web_chat_pgpass_file="/x/.pgpass",
        precis_web_venv="/v",
        precis_web_dsn="postgresql://x@h/db",
        pgbouncer_port=6432,
    )
    return dict(json.loads(rendered)["mcpServers"]["precis"])


def test_every_launch_file_that_runs_precis_serve_is_covered() -> None:
    found = {
        str(path.relative_to(ROOT))
        for top in ("deploy", "docker")
        for path in (ROOT / top).rglob("*")
        if path.is_file()
        and path.suffix in {".json", ".j2"}
        and _SERVE_ARGS.search(path.read_text(encoding="utf-8", errors="replace"))
    }
    assert found == COVERED, sorted(found ^ COVERED)


@pytest.mark.parametrize("path", [CHAT, CLAUDE_TURN])
def test_a_launch_template_pins_a_non_owner_source(path: str) -> None:
    server = _render(path)
    assert server["args"][0] == "serve"
    _assert_declares_a_non_owner_source(server["env"], path)


def test_the_container_server_takes_a_pinned_non_owner_source() -> None:
    """docker/agent-mcp.json has no env block: the container env is what its
    ``precis serve`` gets, and an overlay cannot swap the source."""
    config = json.loads((ROOT / CONTAINER).read_text(encoding="utf-8"))
    assert "env" not in config["mcpServers"]["precis"]
    for overlay in (None, {"PRECIS_SOURCE": "cli", "PRECIS_CURRENT_SOURCE": ""}):
        values = ac.container_env(
            Envelope(write="none"), model="m", mode="oauth", run_context=overlay
        ).values
        _assert_declares_a_non_owner_source(dict(values), CONTAINER)


def test_the_asa_client_declares_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from asa_bot import precis_client
    from asa_bot.config import PrecisConfig

    monkeypatch.delenv("PRECIS_SOURCE", raising=False)
    monkeypatch.delenv("PRECIS_CURRENT_SOURCE", raising=False)
    seen: dict[str, Any] = {}

    async def spawn(*argv: str, env: dict[str, str], **kw: Any) -> Any:
        seen.update(argv=argv, env=env)
        raise RuntimeError("stop before the process starts")

    monkeypatch.setattr(precis_client.asyncio, "create_subprocess_exec", spawn)
    client = precis_client.PrecisClient(PrecisConfig())
    with pytest.raises(RuntimeError, match="stop before"):
        asyncio.run(client._spawn())
    assert seen["argv"][-1] == "serve"
    _assert_declares_a_non_owner_source(seen["env"], "asa_bot precis_client")


def test_the_read_only_bridge_keeps_a_source(tmp_path: Path) -> None:
    from asa_bot.bridge_policy import write_read_config

    source = tmp_path / "mcp.json"
    source.write_text(
        json.dumps({"mcpServers": {"precis": _render(CLAUDE_TURN)}}),
        encoding="utf-8",
    )
    target = tmp_path / "read.json"
    write_read_config(
        source,
        target,
        acting_user="",
        allowed_kinds=frozenset({"memory"}),
        disabled_kinds="",
        conv_slug="c",
        call_source="asa_bot",
    )
    env = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["precis"]["env"]
    _assert_declares_a_non_owner_source(env, "asa_bot bridge")
