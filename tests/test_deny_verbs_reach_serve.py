"""``PRECIS_MCP_DENY_VERBS`` must reach the stdio ``precis serve`` (T4/S1 probe).

After the call-form cutover ``create`` carries put/edit/tag/link, so the review
and dream workers' mutation box is the server-side verb deny, not a tool-name
deny. This pins, per execution path, that the variable reaches the spawned
server. A live probe is in the S1 report; these are the parts a test can hold.
"""

from __future__ import annotations

import json
from pathlib import Path

import jinja2
import pytest

from precis.utils import claude_agent
from precis.workers import envelope as env_mod
from precis.workers.envelope import DENY_VERBS_ENV, Envelope
from precis.workers.executors import agent_container as ac
from precis.workers.review import (
    _REVIEWER_DENIED_VERBS,
    _REVIEWER_DISALLOWED_TOOLS,
    reviewer_env_overlay,
)

ROOT = Path(__file__).resolve().parent.parent
EXEMPT_ENV = "PRECIS_MCP_DENY_EXEMPT"


def _render_asa_mcp() -> dict:
    src = ROOT / "deploy" / "roles" / "asa_bot" / "templates" / "claude_mcp.json.j2"
    rendered = (
        jinja2.Environment(undefined=jinja2.ChainableUndefined)
        .from_string(src.read_text(encoding="utf-8"))
        .render(
            postgres_host="pg",
            hostvars={"pg": {"ansible_host": "203.0.113.10"}},
            pgbouncer_port=6432,
            claude_mcp_pgpass_file="/home/deploy/.pgpass",
        )
    )
    return json.loads(rendered)


# ── path 1: host `claude -p` with ~/.claude/mcp.json (claude_inproc) ────────


def test_in_process_mcp_json_passes_the_verb_deny_and_exemption_through() -> None:
    """The rendered ``~/.claude/mcp.json`` (the file ``PRECIS_MCP_CONFIG``
    names for the in-process review, dream and doctor passes) carries an
    explicit pass-through, as it does for the other per-run variables."""
    env = _render_asa_mcp()["mcpServers"]["precis"]["env"]
    assert env[DENY_VERBS_ENV] == "${PRECIS_MCP_DENY_VERBS:-}"
    assert env[EXEMPT_ENV] == "${PRECIS_MCP_DENY_EXEMPT:-}"


def test_overlay_reaches_the_claude_process_env_without_an_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review passes set no envelope: the overlay value must survive into the
    env of the ``claude`` process (``_prepare_agent_env`` only overrides the
    variable when an envelope is active)."""
    monkeypatch.delenv(DENY_VERBS_ENV, raising=False)
    out = claude_agent._prepare_agent_env(
        active_env=None,
        bare=True,
        env_overlay=reviewer_env_overlay(7),
        env_base={},
    )
    assert out[DENY_VERBS_ENV] == "edit,delete,tag,link"


def test_dream_overlay_carries_deny_and_exemption_to_the_process_env() -> None:
    from precis.workers import dream_agent as da

    out = claude_agent._prepare_agent_env(
        active_env=None,
        bare=True,
        env_overlay={
            DENY_VERBS_ENV: da._DREAM_DENIED_VERBS,
            EXEMPT_ENV: "memory:DREAM",
        },
        env_base={},
    )
    assert out[DENY_VERBS_ENV] == "edit,delete,link"
    assert out[EXEMPT_ENV] == "memory:DREAM"


# ── path 2: the web chat's own mcp.json (no overlay, a literal) ─────────────


def test_web_chat_mcp_json_pins_the_delete_deny() -> None:
    src = ROOT / "deploy" / "roles" / "precis_web" / "templates" / "chat_mcp.json.j2"
    jenv = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    jenv.filters["mandatory"] = lambda v: v  # an Ansible filter
    rendered = jenv.from_string(src.read_text(encoding="utf-8")).render(
        precis_web_chat_pgpass_file="/x/.pgpass",
        precis_web_venv="/v",
        precis_web_dsn="postgresql://x@h/db",
    )
    env = json.loads(rendered)["mcpServers"]["precis"]["env"]
    assert env[DENY_VERBS_ENV] == "delete"


# ── path 3: the agent container ─────────────────────────────────────────────


def test_container_mcp_json_has_no_env_block_so_the_container_env_is_inherited() -> (
    None
):
    """``docker/agent-mcp.json`` pins nothing: the stdio ``serve`` takes the
    container env, which :func:`container_env` fills."""
    cfg = json.loads((ROOT / "docker" / "agent-mcp.json").read_text(encoding="utf-8"))
    assert "env" not in cfg["mcpServers"]["precis"]


def test_container_carries_an_envelope_deny() -> None:
    vals = ac.container_env(Envelope(write="none"), model="m", mode="oauth").values
    assert vals[DENY_VERBS_ENV] == "put,edit,delete,tag,link"


def test_container_forwards_an_overlay_verb_deny() -> None:
    vals = ac.container_env(
        Envelope(),
        model="m",
        mode="oauth",
        run_context={
            DENY_VERBS_ENV: _REVIEWER_DENIED_VERBS,
            EXEMPT_ENV: "memory:DREAM",
        },
    ).values
    assert vals[DENY_VERBS_ENV] == "edit,delete,tag,link"
    assert vals[EXEMPT_ENV] == "memory:DREAM"


def test_container_envelope_deny_wins_over_an_overlay_deny_and_exemption() -> None:
    """The overlay may fill a gap, never loosen the envelope: the envelope's
    verb set is pinned and an overlay exemption is dropped."""
    vals = ac.container_env(
        Envelope(write="none"),
        model="m",
        mode="oauth",
        run_context={DENY_VERBS_ENV: "delete", EXEMPT_ENV: "memory:DREAM"},
    ).values
    assert vals[DENY_VERBS_ENV] == "put,edit,delete,tag,link"
    assert EXEMPT_ENV not in vals


def test_container_without_any_deny_sets_none() -> None:
    vals = ac.container_env(Envelope(), model="m", mode="oauth").values
    assert DENY_VERBS_ENV not in vals and EXEMPT_ENV not in vals


# ── path 4: the mac sudo wrapper ────────────────────────────────────────────


def test_sudoers_env_keep_carries_the_verb_deny_and_exemption() -> None:
    src = ROOT / "deploy" / "roles" / "hardening" / "templates" / "sudoers_deploy.j2"
    text = src.read_text(encoding="utf-8")
    (line,) = [ln for ln in text.splitlines() if "env_keep +=" in ln]
    kept = set(line.split('"')[1].split())
    assert {DENY_VERBS_ENV, EXEMPT_ENV} <= kept


# ── the reviewer's two legs agree ───────────────────────────────────────────


def test_reviewer_box_is_the_same_set_of_verbs_on_both_legs() -> None:
    """Tool-name leg (typed) and verb leg (dispatch) deny the same mutations;
    ``put`` stays open on both for the gripe carve-out."""
    verbs = set(_REVIEWER_DENIED_VERBS.split(","))
    by_tool = {
        t.removeprefix("mcp__precis__")
        for t in _REVIEWER_DISALLOWED_TOOLS
        if t.startswith("mcp__precis__")
    }
    assert verbs == {"edit", "delete", "tag", "link"}
    assert verbs <= by_tool
    assert "put" not in verbs and "put" not in by_tool
    assert set(env_mod.PRECIS_WRITE_VERB_NAMES) - verbs == {"put"}
