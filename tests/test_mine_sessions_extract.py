"""Tests for ``scripts/mine-sessions/extract.py`` — the normalization stage
of the session-mining toolkit (``scripts/mine-sessions/README.md``). All
pure: synthetic transcript fixtures under ``tmp_path``, no network, no real
DB. ``scripts/`` is not a package under ``src/``, so ``extract``/``redact``
are imported via a ``sys.path`` insert — same pattern as
``tests/test_guide_scripts.py``'s ``guide_lib`` import.

Covers: the local-corpus block-walker (tool_use/tool_result join, the
command- vs typed-profile ``kind=`` parsing, both ``tool_result.content``
shapes, error outcomes, user-text vs tool-result-only user turns, redaction
on the write side, and unparseable-line bookkeeping) plus the row->Event
mapping for the ``tool_calls`` ledger corpus. The sidechain glob test is the
regression pin for the missed-sidechain bug the spec calls out (91% of the
real corpus is ``<session>/subagents/*.jsonl`` files an earlier audit's glob
never matched).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts" / "mine-sessions"))

import extract


def _write_jsonl(path: Path, lines: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(d) for d in lines) + "\n", encoding="utf-8")


def _tool_use_event(
    session: str,
    tool_use_id: str,
    tool_name: str,
    tool_input: dict[str, object],
    *,
    ts: str = "2026-09-20T10:00:00.000Z",
    usage: dict[str, object] | None = None,
    sidechain: bool = False,
) -> dict[str, object]:
    return {
        "type": "assistant",
        "sessionId": session,
        "uuid": f"a-{tool_use_id}",
        "isSidechain": sidechain,
        "cwd": "/work",
        "gitBranch": "main",
        "timestamp": ts,
        "message": {
            "model": "claude-sonnet-5-5",
            "usage": usage if usage is not None else {"input_tokens": 5},
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": tool_name,
                    "input": tool_input,
                }
            ],
        },
    }


def _tool_result_event(
    session: str,
    tool_use_id: str,
    content: object,
    *,
    ts: str = "2026-09-20T10:00:01.000Z",
    is_error: bool = False,
    sidechain: bool = False,
) -> dict[str, object]:
    block: dict[str, object] = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": content,
    }
    if is_error:
        block["is_error"] = True
    return {
        "type": "user",
        "sessionId": session,
        "uuid": f"u-{tool_use_id}",
        "isSidechain": sidechain,
        "timestamp": ts,
        "message": {"content": [block]},
    }


# ---------------------------------------------------------------------------
# 1. main-session tool_use + later tool_result, joined with usage
# ---------------------------------------------------------------------------


def test_local_tool_use_joins_result_with_usage() -> None:
    session = "11111111-1111-1111-1111-111111111111"
    lines = [
        json.dumps(
            _tool_use_event(
                session,
                "toolu_1",
                "mcp__precis__search",
                {"kind": "skill", "q": "hello"},
                usage={"input_tokens": 5, "output_tokens": 9},
            )
        ),
        json.dumps(_tool_result_event(session, "toolu_1", "3 hits")),
    ]

    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )

    tool_events = [e for e in events if e.tool == "mcp__precis__search"]
    assert len(tool_events) == 1
    ev = tool_events[0]
    assert ev.verb == "search"
    assert ev.kind == "skill"
    assert ev.arg_keys == ("kind", "q")
    assert ev.result_head == "3 hits"
    assert ev.result_bytes == len("3 hits")
    assert ev.usage == {"input_tokens": 5, "output_tokens": 9}
    assert ev.model == "claude-sonnet-5-5"
    assert ev.is_error is False
    assert stats.parse_failures == 0

    # Also a thin per-turn event for the enclosing assistant turn.
    assert any(e.tool is None and e.usage for e in events)


# ---------------------------------------------------------------------------
# 2. sidechain glob + flag — regression pin for the missed-sidechain bug
# ---------------------------------------------------------------------------


def test_local_sidechain_glob_and_flag(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    session = "22222222-2222-2222-2222-222222222222"
    sub_dir = root / "-Users-reto-someproj" / session / "subagents"
    sub_dir.mkdir(parents=True)
    _write_jsonl(
        sub_dir / "agent-abc123.jsonl",
        [
            {
                "type": "user",
                "sessionId": session,
                "isSidechain": True,
                "timestamp": "2026-09-20T10:00:00.000Z",
                "message": {"content": "go do the thing"},
            }
        ],
    )
    # A main-session file at the OTHER shape, in the same fixture, so the
    # test proves both globs fire, not just one.
    _write_jsonl(
        root / "-Users-reto-someproj" / f"{session}.jsonl",
        [
            {
                "type": "user",
                "sessionId": session,
                "isSidechain": False,
                "timestamp": "2026-09-20T09:00:00.000Z",
                "message": {"content": "main session turn"},
            }
        ],
    )

    files = extract.iter_local_files(str(root))
    names = {p.name for p in files}
    assert "agent-abc123.jsonl" in names
    assert f"{session}.jsonl" in names

    sidechain_path = next(p for p in files if p.name == "agent-abc123.jsonl")
    assert sidechain_path.parent.name == "subagents"

    stats = extract.Stats()
    with sidechain_path.open(encoding="utf-8") as fh:
        events = extract._extract_from_lines(
            fh,
            corpus="local",
            session_fallback=sidechain_path.stem,
            is_sidechain_default=(sidechain_path.parent.name == "subagents"),
            stats=stats,
        )
    assert events
    assert all(e.sidechain for e in events)


# ---------------------------------------------------------------------------
# 3. command-profile kind= parsing
# ---------------------------------------------------------------------------


def _legacy_command(verb: str, **kwargs: object) -> str:
    """A historical transcript's command string: ``verb(key=literal, ...)``.

    Built from keywords, not written as a literal, so the call-form codemod
    leaves this input alone: old session logs hold only this form.
    """
    return f"{verb}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(_legacy_command("search", kind="skill", q="foo"), id="legacy"),
        pytest.param('search {"t": "skill", "q": "foo"}', id="call-form"),
    ],
)
def test_command_profile_kind_parsing(command: str) -> None:
    session = "s3"
    lines = [
        json.dumps(
            _tool_use_event(
                session,
                "toolu_cmd",
                "mcp__precis__precis",
                {"command": command},
            )
        ),
        json.dumps(_tool_result_event(session, "toolu_cmd", "ok")),
    ]

    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    ev = next(e for e in events if e.tool == "mcp__precis__precis")
    assert ev.verb == "search"
    assert ev.kind == "skill"


# ---------------------------------------------------------------------------
# 4. tool_result.content as a list of blocks == a plain string
# ---------------------------------------------------------------------------


def test_tool_result_content_list_of_blocks_matches_plain_string() -> None:
    def _run(content: object) -> str:
        session = "s4"
        lines = [
            json.dumps(
                _tool_use_event(
                    session, "toolu_x", "mcp__precis__get", {"kind": "skill"}
                )
            ),
            json.dumps(_tool_result_event(session, "toolu_x", content)),
        ]
        stats = extract.Stats()
        events = extract._extract_from_lines(
            lines,
            corpus="local",
            session_fallback=session,
            is_sidechain_default=False,
            stats=stats,
        )
        ev = next(e for e in events if e.tool == "mcp__precis__get")
        return ev.result_head

    as_string = _run("toc body")
    as_blocks = _run([{"type": "text", "text": "toc body"}])
    assert as_string == as_blocks == "toc body"


# ---------------------------------------------------------------------------
# 5. is_error sets is_error/err_head
# ---------------------------------------------------------------------------


def test_is_error_sets_err_head() -> None:
    session = "s5"
    lines = [
        json.dumps(_tool_use_event(session, "toolu_err", "Bash", {"command": "false"})),
        json.dumps(
            _tool_result_event(
                session, "toolu_err", "boom: command failed", is_error=True
            )
        ),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    ev = next(e for e in events if e.tool == "Bash")
    assert ev.is_error is True
    assert "boom: command failed" in ev.err_head


# ---------------------------------------------------------------------------
# 6. user text turn -> __user__ event; tool_result-only user event does not
# ---------------------------------------------------------------------------


def test_user_text_emits_dunder_user_event_tool_result_only_does_not() -> None:
    session = "s6"
    lines = [
        json.dumps(
            {
                "type": "user",
                "sessionId": session,
                "isSidechain": False,
                "timestamp": "2026-09-20T10:00:00.000Z",
                "message": {"content": "no, that's wrong — I meant the other kind"},
            }
        ),
        json.dumps(
            _tool_result_event(session, "toolu_unmatched", "irrelevant tool result")
        ),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    user_events = [e for e in events if e.tool == "__user__"]
    assert len(user_events) == 1
    assert "no, that's wrong" in user_events[0].result_head
    # The tool_result-only event names no pending call and produces nothing.
    assert not any(e.tool not in ("__user__", None) for e in events)


# ---------------------------------------------------------------------------
# 7. redaction — write-side scrub of a tailnet address + a credentialed DSN
# ---------------------------------------------------------------------------


def test_redaction_scrubs_result_head() -> None:
    session = "s7"
    # Assembled from parts rather than written out: a literal CGNAT address
    # anywhere in the tree trips tests/test_deploy_tree_no_secrets.py, and the
    # scanner's exemption marker is budget-capped on purpose (it is meant to
    # stay vanishingly rare, and that budget is nearly spent). Parameterising
    # is what that test tells you to do instead — the scrub sees an identical
    # string at runtime either way.
    synthetic_tailnet_ip = "100." + "101." + "102.103"
    secret_text = (
        "connecting via postgresql://agent_rw"
        + f":hunter2@{synthetic_tailnet_ip}"
        + ":6432/precis_prod"
    )
    lines = [
        json.dumps(
            _tool_use_event(session, "toolu_sec", "Bash", {"command": "psql ..."})
        ),
        json.dumps(_tool_result_event(session, "toolu_sec", secret_text)),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    ev = next(e for e in events if e.tool == "Bash")
    assert extract.redact.scan(ev.result_head) == []
    assert synthetic_tailnet_ip not in ev.result_head
    assert "hunter2" not in ev.result_head


# ---------------------------------------------------------------------------
# 8. unparseable lines are skipped and counted, not raised
# ---------------------------------------------------------------------------


def test_unparseable_lines_skipped_and_counted() -> None:
    lines = [
        "not json at all {{{",
        json.dumps({"type": "mode", "sessionId": "s8", "mode": "normal"}),
        "",
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback="s8",
        is_sidechain_default=False,
        stats=stats,
    )
    assert events == []
    assert stats.parse_failures == 1


# ---------------------------------------------------------------------------
# 9. ledger row -> Event mapping, no DB
# ---------------------------------------------------------------------------


def test_ledger_row_to_event_mapping() -> None:
    row = {
        "ts": "2026-09-20T10:00:00+00:00",
        "source": "sonnet",
        "profile": "typed",
        "verb": "search",
        "kind": "todo",
        "input_keys": ["kind", "view"],
        "outcome": "error",
        "error_type": "BadInput",
        "latency_ms": 42,
        # 0209 columns — NULL on pre-migration rows.
        "session_id": None,
        "seq": None,
        "result_bytes": None,
        "error_head": None,
        "arg_sample": None,
        "agentlog_id": None,
    }
    ev = extract.ledger_row_to_event(row, session="ledger:2026-09-20", seq=1)
    assert ev.corpus == "ledger"
    assert ev.client is None
    assert ev.seq == 1
    assert ev.verb == "search"
    assert ev.kind == "todo"
    assert ev.arg_keys == ("kind", "view")
    assert ev.is_error is True
    assert ev.err_type == "BadInput"
    assert ev.latency_ms == 42
    assert ev.source == "sonnet"
    assert ev.profile == "typed"
    assert ev.tool is None
    assert ev.arg_digest == ""
    assert ev.result_head == ""
    assert ev.err_head == ""


# ---------------------------------------------------------------------------
# 10. prod hops: --ro enforced, jobs export is plain SQL not \copy
# ---------------------------------------------------------------------------


def test_run_prod_psql_passes_ro_flag(monkeypatch) -> None:
    """The fleet rule: prod reads go through ``prod-psql --ro`` (agent_ro
    inside BEGIN READ ONLY). A regression here silently re-opens write
    access for a script that only ever needs SELECT."""
    captured: dict[str, list[str]] = {}

    class _Proc:
        returncode = 0
        stdout = "row1"
        stderr = ""

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return _Proc()

    monkeypatch.setattr(extract.subprocess, "run", fake_run)
    out = extract._run_prod_psql("SELECT 1")
    assert out == "row1"
    argv = captured["argv"]
    assert argv[1] == "--ro"


def test_jobs_sql_is_plain_sql_no_meta_command() -> None:
    """``prod-psql --ro`` wraps input in BEGIN READ ONLY … COMMIT — a psql
    ``\\copy`` cannot appear inside that and is forbidden by the fleet
    rule regardless. The export must be plain SQL whose rows re-parse:
    one ``to_jsonb`` object per line keeps the transcript's newlines
    inside a JSON string."""
    from datetime import UTC, datetime

    sql = extract._jobs_sql(datetime.now(UTC), 25)
    assert not sql.lstrip().startswith("\\")
    assert "\\copy" not in sql
    assert "to_jsonb" in sql
    assert "LIMIT 25" in sql


def test_fetch_jobs_rows_parses_json_lines(monkeypatch) -> None:
    """to_jsonb rows interleaved with the --ro wrapper's command tags:
    BEGIN/COMMIT lines are skipped, transcript newlines survive inside
    the JSON string."""
    stdout = "\n".join(
        [
            "BEGIN",
            json.dumps(
                {
                    "ref_id": "j123",
                    "transcript": '{"type":"assistant"}\n{"type":"user"}',
                }
            ),
            json.dumps({"ref_id": "j124", "transcript": ""}),
            "COMMIT",
        ]
    )
    monkeypatch.setattr(extract, "_run_prod_psql", lambda sql: stdout)
    rows = extract.fetch_jobs_rows(None, None)
    assert rows == [
        ("j123", '{"type":"assistant"}\n{"type":"user"}'),
        ("j124", ""),
    ]


def test_fetch_jobs_rows_none_on_hop_failure(monkeypatch) -> None:
    monkeypatch.setattr(extract, "_run_prod_psql", lambda sql: None)
    assert extract.fetch_jobs_rows(None, None) == []


# ---------------------------------------------------------------------------
# --devin: sessions.db chat-forest extraction
# ---------------------------------------------------------------------------


def _devin_db(tmp_path: Path) -> Path:
    """A minimal sessions.db: one session whose assistant turn carries a
    precis ``mcp_call_tool`` and an ``exec`` call, one failed tool result,
    and a user prompt — the three shapes the adapter must map."""
    import sqlite3

    db = tmp_path / "sessions.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, working_directory TEXT NOT NULL,
            backend_type TEXT, model TEXT, agent_mode TEXT,
            created_at INTEGER, last_activity_at INTEGER,
            title TEXT, main_chain_id INTEGER,
            shell_last_seen_index INTEGER DEFAULT 0,
            cogs_json TEXT, workspace_dirs TEXT,
            hidden INTEGER NOT NULL DEFAULT 0, metadata TEXT);
        CREATE TABLE message_nodes (
            row_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL, node_id INTEGER NOT NULL,
            parent_node_id INTEGER, chat_message TEXT NOT NULL,
            created_at INTEGER NOT NULL, metadata TEXT);
        CREATE TABLE tool_call_state (
            session_id TEXT NOT NULL, tool_call_id TEXT NOT NULL,
            tool_call_json TEXT, tool_call_update_json TEXT,
            PRIMARY KEY (session_id, tool_call_id));
        """
    )
    conn.execute(
        "INSERT INTO sessions (id, working_directory, backend_type, model,"
        " agent_mode, created_at, last_activity_at, hidden) VALUES"
        " ('s1', '/work', 'devin', 'm', 'normal', 1791967400, 1791967600, 0)"
    )
    msgs = [
        {
            "role": "user",
            "content": "check gripe 484070",
            "created": 1791967410,
        },
        {
            "role": "assistant",
            "content": "looking",
            "tool_calls": [
                {
                    "id": "mcp_call_tool:0#aa",
                    "name": "mcp_call_tool",
                    "arguments": {
                        "server_name": "precis",
                        "tool_name": "get",
                        "arguments": {"kind": "gripe", "id": 484070},
                    },
                    "index": 0,
                },
                {
                    "id": "exec:0#bb",
                    "name": "exec",
                    "arguments": {"command": "ls"},
                    "index": 1,
                },
            ],
            "created": 1791967420,
        },
        {
            "role": "tool",
            "tool_call_id": "mcp_call_tool:0#aa",
            "content": 'MCP tool \'get\' returned an error: [\n  {"type": "text",'
            ' "text": "[error:BadInput] unknown view \'meta\'"}]',
            "created": 1791967430,
        },
        {
            "role": "tool",
            "tool_call_id": "exec:0#bb",
            "content": "file1\nfile2",
            "created": 1791967440,
        },
    ]
    for i, m in enumerate(msgs):
        conn.execute(
            "INSERT INTO message_nodes (session_id, node_id, chat_message,"
            " created_at) VALUES ('s1', ?, ?, ?)",
            (
                i,
                json.dumps({k: v for k, v in m.items() if k != "created"}),
                m["created"],
            ),
        )
    conn.execute(
        "INSERT INTO tool_call_state (session_id, tool_call_id,"
        " tool_call_update_json) VALUES ('s1', 'mcp_call_tool:0#aa', ?)",
        (json.dumps({"status": "failed"}),),
    )
    conn.execute(
        "INSERT INTO tool_call_state (session_id, tool_call_id,"
        " tool_call_update_json) VALUES ('s1', 'exec:0#bb', ?)",
        (json.dumps({"status": "completed"}),),
    )
    conn.commit()
    conn.close()
    return db


def test_devin_source_maps_precis_and_shell_calls(tmp_path) -> None:
    import devin_source

    events, coverage = devin_source.extract(_devin_db(tmp_path))
    assert not coverage["malformed_rows"]
    precis = [e for e in events if e.verb == "get"]
    assert len(precis) == 1
    call = precis[0]
    assert call.corpus == "devin"
    assert call.session == "devin:s1"
    assert call.tool == "mcp_call_tool"
    assert call.kind == "gripe"
    assert call.arg_keys == ("id", "kind")
    assert '"id"' in (call.arg_digest or "")
    # The tool result joined by tool_call_id; 'failed' status + the
    # [error:Type] marker supply the outcome the message itself lacks.
    assert call.is_error
    assert call.err_type == "BadInput"
    assert "BadInput" in (call.err_head or "")
    shell = [e for e in events if e.tool == "exec"]
    assert len(shell) == 1 and not shell[0].is_error
    assert shell[0].verb is None
    users = [e for e in events if e.tool == "__user__"]
    assert len(users) == 1 and "484070" in (users[0].result_head or "")
    # seq is the per-session ordinal in chat order.
    assert [e.seq for e in events] == list(range(1, len(events) + 1))


def test_devin_source_missing_db_reports_and_returns_empty(tmp_path) -> None:
    import devin_source

    events, coverage = devin_source.extract(tmp_path / "absent.db")
    assert events == []
    assert coverage["db_missing"] == 1


def test_ledger_row_to_event_0209_fields() -> None:
    """Post-0209 rows carry a real session + bounded arg/error signal —
    session_digest/call_chain can now order by actual session+seq."""
    row = {
        "ts": "2026-10-14T09:00:00+00:00",
        "source": "sonnet",
        "profile": "typed",
        "verb": "search",
        "kind": "job",
        "input_keys": ["kind", "under", "view"],
        "outcome": "ok",
        "error_type": None,
        "latency_ms": 12,
        "session_id": "host-1-abc123",
        "seq": 7,
        "result_bytes": 512,
        "error_head": None,
        "arg_sample": '{"kind":"job","under":"qu459585","view":"tree"}',
        "agentlog_id": 99,
        "client": "codex",
    }
    ev = extract.ledger_row_to_event(row, session="host-1-abc123", seq=7)
    assert ev.session == "host-1-abc123"
    assert ev.seq == 7
    assert ev.client == "codex"
    assert ev.outcome == "ok"
    assert ev.result_bytes == 512
    assert ev.arg_digest == '{"kind":"job","under":"qu459585","view":"tree"}'


def test_ledger_session_fallbacks() -> None:
    assert extract._ledger_session({"session_id": "s-1"}) == "s-1"
    assert (
        extract._ledger_session(
            {"session_id": None, "agentlog_id": 42, "ts": "2026-10-14T01:00:00Z"}
        )
        == "agentlog:42"
    )
    assert (
        extract._ledger_session(
            {"session_id": None, "agentlog_id": None, "ts": "2026-10-14T01:00:00Z"}
        )
        == "ledger:2026-10-14"
    )


# ---------------------------------------------------------------------------
# 11. usage is stamped once per message.id — the scoreboard over-count bug
# ---------------------------------------------------------------------------


def test_local_usage_stamped_once_per_message_id() -> None:
    """One API message splits into one JSONL line per content block, every
    line restating the same ``message.usage``. Stamping it on each
    turn-level event counted one turn once per block — 23.06B cache-read
    against a true 10.66B on the 2026-11-05 pass (gr570090(a)). Only the
    first block's turn event may carry the counter."""
    session = "s-usage"
    shared_usage = {
        "input_tokens": 10,
        "output_tokens": 4,
        "cache_read_input_tokens": 90,
    }
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "sessionId": session,
                "timestamp": "2026-11-05T10:00:00.000Z",
                "message": {
                    "id": "msg_one",
                    "model": "m",
                    "usage": shared_usage,
                    "content": [{"type": "text", "text": "thinking"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "sessionId": session,
                "timestamp": "2026-11-05T10:00:01.000Z",
                "message": {
                    "id": "msg_one",
                    "model": "m",
                    "usage": shared_usage,
                    "content": [{"type": "text", "text": "more"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "sessionId": session,
                "timestamp": "2026-11-05T10:00:02.000Z",
                "message": {
                    "id": "msg_two",
                    "model": "m",
                    "usage": {"input_tokens": 7, "output_tokens": 3},
                    "content": [{"type": "text", "text": "next turn"}],
                },
            }
        ),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    turns = [e for e in events if e.tool is None]
    assert len(turns) == 3
    assert turns[0].usage == shared_usage
    assert turns[1].usage == {}
    assert turns[2].usage == {"input_tokens": 7, "output_tokens": 3}
    # What the scoreboard sees: each message counted exactly once.
    assert sum(e.usage.get("output_tokens", 0) for e in turns) == 7


def test_local_usage_without_message_id_keeps_stamping() -> None:
    """A transcript line with no ``message.id`` cannot be deduplicated —
    it keeps the usage it carries rather than being collapsed."""
    session = "s-noid"
    lines = [
        json.dumps(
            _tool_use_event(
                session,
                f"toolu_{i}",
                "mcp__precis__get",
                {"kind": "skill"},
                usage={"input_tokens": i},
            )
        )
        for i in (1, 2)
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    turns = [e for e in events if e.tool is None]
    assert [e.usage.get("input_tokens") for e in turns] == [1, 2]


# ---------------------------------------------------------------------------
# 12. __user__ is a human turn — reminders, peer/system text dropped
# ---------------------------------------------------------------------------


def _user_text_event(
    session: str,
    text: str,
    *,
    ts: str = "2026-11-05T10:00:00.000Z",
    **extra: object,
) -> dict[str, object]:
    return {
        "type": "user",
        "sessionId": session,
        "timestamp": ts,
        "message": {"content": text},
        **extra,
    }


def test_user_system_reminder_and_task_notification_dropped() -> None:
    session = "s-human"
    lines = [
        json.dumps(
            _user_text_event(
                session, "<system-reminder>\nenv stuff\n</system-reminder>"
            )
        ),
        json.dumps(
            _user_text_event(
                session,
                "<task-notification> <task-id>abc</task-id> "
                "<summary>peer done</summary> </task-notification>",
                turnOrigin="task_notification",
            )
        ),
        json.dumps(
            _user_text_event(
                session,
                "<system-reminder>rem</system-reminder> actually the real turn",
            )
        ),
        json.dumps(
            _user_text_event(session, "a scheduled wake", promptSource="system")
        ),
        json.dumps(_user_text_event(session, "meta line", isMeta=True)),
        json.dumps(_user_text_event(session, "no, the other file")),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    users = [e for e in events if e.tool == "__user__"]
    assert len(users) == 2
    heads = [e.result_head for e in users]
    assert any("actually the real turn" in h for h in heads)
    assert any("no, the other file" in h for h in heads)
    assert not any("reminder" in h or "task-id" in h for h in heads)


def test_user_harness_chrome_lines_stripped() -> None:
    session = "s-chrome"
    lines = [
        json.dumps(_user_text_event(session, "[Request interrupted by user]")),
        json.dumps(
            _user_text_event(session, "[Request interrupted by user] no, wrong table")
        ),
    ]
    stats = extract.Stats()
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=stats,
    )
    users = [e for e in events if e.tool == "__user__"]
    assert len(users) == 1
    assert users[0].result_head == "no, wrong table"


# ---------------------------------------------------------------------------
# 13. same transcript under two file paths is one event stream
# ---------------------------------------------------------------------------


def test_duplicate_transcript_files_deduped(tmp_path: Path) -> None:
    """A second file whose lines carry the same ``sessionId`` lands them
    under a suffixed session key — identical calls at identical seqs in
    "two sessions" (gr570090(c)). Extraction keeps each observed event
    once."""
    sid = "33333333-3333-3333-3333-333333333333"
    root = tmp_path / "projects"
    proj = root / "-Users-x-proj"
    line = json.dumps(_tool_use_event(sid, "toolu_dup", "Bash", {"command": "ls"}))
    _write_jsonl(proj / f"{sid}.jsonl", [json.loads(line)])
    _write_jsonl(proj / "dup.jsonl", [json.loads(line)])

    out = tmp_path / "events.jsonl"
    assert (
        extract.main(["--local", "--projects-glob", str(root), "--out", str(out)]) == 0
    )
    rows = [
        json.loads(item)
        for item in out.read_text(encoding="utf-8").splitlines()
        if item.strip()
    ]
    tool_rows = [r for r in rows if r["tool"] == "Bash"]
    assert len(tool_rows) == 1
    # Which file wins is mtime order — the survivor's session root is the
    # same underlying sessionId either way.
    assert tool_rows[0]["session"].split("/", 1)[0] == sid


# ---------------------------------------------------------------------------
# 14. a local MCP call and its ledger row are one call (gr677015)
# ---------------------------------------------------------------------------


def _ledger_row(
    verb: str,
    kind: str,
    ts: str,
    arg_sample: str,
    *,
    latency_ms: int = 200,
) -> dict[str, object]:
    """One row in the shape ``extract.fetch_ledger_rows`` returns. ``ts`` is
    the psql rendering (``2026-09-20 10:00:01.2+00``) — the row is written
    when the call returns, so it trails the call by ``latency_ms``."""
    return {
        "ts": ts,
        "source": "sonnet",
        "profile": "typed",
        "verb": verb,
        "kind": kind,
        "input_keys": sorted(json.loads(arg_sample)),
        "outcome": "ok",
        "error_type": None,
        "latency_ms": latency_ms,
        "session_id": "mcp-session-1",
        "seq": None,
        "result_bytes": 512,
        "error_head": None,
        "arg_sample": arg_sample,
        "agentlog_id": None,
    }


def _mine_local_and_ledger(
    tmp_path: Path,
    monkeypatch,
    local_calls: list[tuple[str, dict[str, object], str]],
    ledger_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Run ``extract.main --local --ledger`` over one synthetic local
    transcript (``(tool, args, ts)`` per call) and a stubbed ledger fetch;
    return the emitted precis-call rows (turn-level events dropped)."""
    sid = "44444444-4444-4444-4444-444444444444"
    root = tmp_path / "projects"
    lines: list[dict[str, object]] = []
    for i, (tool, args, ts) in enumerate(local_calls):
        lines.append(_tool_use_event(sid, f"toolu_{i}", tool, args, ts=ts))
        lines.append(_tool_result_event(sid, f"toolu_{i}", "a result", ts=ts))
    _write_jsonl(root / "-Users-x-proj" / f"{sid}.jsonl", lines)
    monkeypatch.setattr(extract, "fetch_ledger_rows", lambda since: ledger_rows)

    out = tmp_path / "events.jsonl"
    argv = ["--local", "--ledger", "--projects-glob", str(root), "--out", str(out)]
    assert extract.main(argv) == 0
    rows = [
        json.loads(item)
        for item in out.read_text(encoding="utf-8").split("\n")
        if item.strip()
    ]
    return [r for r in rows if r["verb"]]


def test_dispatch_calls_match_legacy_ledger_twins(tmp_path: Path, monkeypatch) -> None:
    ts = "2026-09-20T10:00:00Z"
    calls = _mine_local_and_ledger(
        tmp_path,
        monkeypatch,
        [
            ("mcp__precis__create", {"path": "memory/edit", "id": "me7"}, ts),
            ("mcp__precis__destroy", {"path": "todo/delete", "id": "td7"}, ts),
            ("mcp__precis__search", {"t": "skill", "q": "abc"}, ts),
        ],
        [
            _ledger_row("edit", "memory", ts, '{"id":"me7"}'),
            _ledger_row("delete", "todo", ts, '{"id":"td7"}'),
            _ledger_row("search", "skill", ts, '{"q":"abc"}'),
        ],
    )
    assert [(r["corpus"], r["verb"], r["kind"]) for r in calls] == [
        ("local", "edit", "memory"),
        ("local", "delete", "todo"),
        ("local", "search", "skill"),
    ]


def test_ledger_row_matching_local_call_is_dropped(tmp_path: Path, monkeypatch) -> None:
    """Every local MCP call also lands in the prod ``tool_calls`` ledger, so
    a ``--local --ledger`` pass counted it twice — 99.6 % of local MCP rows
    had a ledger twin on the 2026-11-10..14 pass (gr677015). The ledger row
    goes; the local event stays, because it carries the payload. A ledger
    row with the same verb and kind inside the window but another ``id`` or
    ``q`` is somebody else's call and must survive."""
    calls = _mine_local_and_ledger(
        tmp_path,
        monkeypatch,
        local_calls=[
            (
                "mcp__precis__get",
                {"kind": "gripe", "id": 484070},
                "2026-09-20T10:00:00.000Z",
            ),
            (
                "mcp__precis__search",
                {"kind": "skill", "q": "session miner dedupe"},
                "2026-09-20T10:00:10.000Z",
            ),
        ],
        # In ``ts`` order, as the fetch's ORDER BY returns them.
        ledger_rows=[
            # The get's twin.
            _ledger_row(
                "get",
                "gripe",
                "2026-09-20 10:00:00.4+00",
                '{"id":484070,"kind":"gripe"}',
            ),
            # Near-miss: same verb and kind inside 5 s, another id.
            _ledger_row(
                "get",
                "gripe",
                "2026-09-20 10:00:02+00",
                '{"id":484071,"kind":"gripe"}',
            ),
            # Nothing local resembles this one at all.
            _ledger_row(
                "search",
                "todo",
                "2026-09-20 10:00:03+00",
                '{"kind":"todo","view":"toc"}',
            ),
            # The search's twin.
            _ledger_row(
                "search",
                "skill",
                "2026-09-20 10:00:10.9+00",
                '{"kind":"skill","q":"session miner dedupe"}',
            ),
            # Near-miss: same verb and kind inside 5 s, another q.
            _ledger_row(
                "search",
                "skill",
                "2026-09-20 10:00:11.5+00",
                '{"kind":"skill","q":"render diet"}',
            ),
            # The same id a minute later: a second call, not the twin.
            _ledger_row(
                "get",
                "gripe",
                "2026-09-20 10:01:00+00",
                '{"id":484070,"kind":"gripe"}',
            ),
        ],
    )

    local = [r for r in calls if r["corpus"] == "local"]
    assert [(r["verb"], r["kind"]) for r in local] == [
        ("get", "gripe"),
        ("search", "skill"),
    ]
    # The survivor of each pair is the payload-bearing local event.
    assert [r["result_head"] for r in local] == ["a result", "a result"]
    ledger = [r for r in calls if r["corpus"] == "ledger"]
    assert [(r["ts"], r["arg_digest"]) for r in ledger] == [
        ("2026-09-20 10:00:02+00", '{"id":484071,"kind":"gripe"}'),
        ("2026-09-20 10:00:03+00", '{"kind":"todo","view":"toc"}'),
        ("2026-09-20 10:00:11.5+00", '{"kind":"skill","q":"render diet"}'),
        ("2026-09-20 10:01:00+00", '{"id":484070,"kind":"gripe"}'),
    ]


def test_ledger_twin_match_is_one_to_one(tmp_path: Path, monkeypatch) -> None:
    """One local call drops at most one ledger row. Two rows with the same
    verb, kind and id inside the window are two calls (the local session's
    and, say, a worker's), so one of them must still be counted."""
    sample = '{"id":"precis-overview","kind":"skill"}'
    calls = _mine_local_and_ledger(
        tmp_path,
        monkeypatch,
        local_calls=[
            (
                "mcp__precis__get",
                {"kind": "skill", "id": "precis-overview"},
                "2026-09-20T10:00:00.000Z",
            ),
        ],
        ledger_rows=[
            _ledger_row("get", "skill", "2026-09-20 10:00:00.3+00", sample),
            _ledger_row("get", "skill", "2026-09-20 10:00:01.3+00", sample),
        ],
    )
    assert sorted(str(r["corpus"]) for r in calls) == ["ledger", "local"]


def test_ledger_twin_window_is_measured_from_the_call_start(
    tmp_path: Path, monkeypatch
) -> None:
    """The ledger row is written when the call RETURNS, the local timestamp
    is the tool_use — so a slow call's row trails it by the call's own
    latency. The window is measured from ``ts - latency_ms``: an 8 s call is
    still its twin, a quick call logged 8 s later is not."""
    calls = _mine_local_and_ledger(
        tmp_path,
        monkeypatch,
        local_calls=[
            (
                "mcp__precis__search",
                {"kind": "paper", "q": "slow hybrid search"},
                "2026-09-20T10:00:00.000Z",
            ),
            (
                "mcp__precis__get",
                {"kind": "paper", "id": "pa5"},
                "2026-09-20T11:00:00.000Z",
            ),
        ],
        ledger_rows=[
            _ledger_row(
                "search",
                "paper",
                "2026-09-20 10:00:08.2+00",
                '{"kind":"paper","q":"slow hybrid search"}',
                latency_ms=8000,
            ),
            _ledger_row(
                "get",
                "paper",
                "2026-09-20 11:00:08.2+00",
                '{"id":"pa5","kind":"paper"}',
                latency_ms=100,
            ),
        ],
    )
    assert [(r["corpus"], r["verb"]) for r in calls] == [
        ("local", "search"),
        ("local", "get"),
        ("ledger", "get"),
    ]


def test_ledger_only_pass_keeps_every_row(tmp_path: Path, monkeypatch) -> None:
    """No local corpus loaded, nothing to dedupe against: a ``--ledger``
    pass emits the rows it fetched."""
    rows = [
        _ledger_row(
            "get", "gripe", "2026-09-20 10:00:00.4+00", '{"id":484070,"kind":"gripe"}'
        )
    ]
    monkeypatch.setattr(extract, "fetch_ledger_rows", lambda since: rows)
    out = tmp_path / "events.jsonl"
    assert extract.main(["--ledger", "--out", str(out)]) == 0
    assert len([x for x in out.read_text(encoding="utf-8").split("\n") if x]) == 1


# ---------------------------------------------------------------------------
# 15. Bash exit 1 from a search/compare tool is an answer, not an error
# ---------------------------------------------------------------------------


def _bash_outcome(command: str, result: str) -> extract.Event:
    session = "s-bash-exit"
    lines = [
        json.dumps(_tool_use_event(session, "toolu_b", "Bash", {"command": command})),
        json.dumps(_tool_result_event(session, "toolu_b", result, is_error=True)),
    ]
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=extract.Stats(),
    )
    return next(e for e in events if e.tool == "Bash")


def test_pgrep_exit_1_is_not_an_error() -> None:
    """``pgrep`` exits 1 when no process matched — the answer to the
    question, which the harness still flags ``is_error``. 270 of 823 Bash
    "errors" on the 2026-11-10..14 pass were exactly this (gr677015). Only
    the bare ``Exit code 1`` with no output is benign: stderr text or exit
    2 is pgrep itself failing."""
    quiet = _bash_outcome("pgrep -f 'precis worker'", "Exit code 1")
    assert quiet.is_error is False
    assert quiet.err_head == ""
    # What happened stays readable on the event.
    assert quiet.result_head == "Exit code 1"

    noisy = _bash_outcome(
        "pgrep --bogus", "Exit code 1\npgrep: unrecognized option `--bogus'"
    )
    assert noisy.is_error is True
    assert "unrecognized option" in noisy.err_head

    usage = _bash_outcome("pgrep", "Exit code 2")
    assert usage.is_error is True


def test_benign_exit_1_covers_the_search_and_compare_tools() -> None:
    for command in (
        "grep -rn needle src",
        "rg -n needle src",
        "diff -q a.txt b.txt > /dev/null",
        "test -f missing.txt",
        # Env assignments and the rtk output wrapper sit before the word.
        "LC_ALL=C grep -c needle haystack.txt",
        "rtk grep -n needle src",
        "rtk proxy grep -rn needle src",
        # A pipeline reports its LAST stage's status.
        "ps aux | grep -v grep | grep 'precis worker'",
        # ...and a quoted separator is not a separator.
        "pgrep -f 'worker|scheduler; exit'",
        "# is it up?\npgrep -f precis-web",
    ):
        assert _bash_outcome(command, "Exit code 1").is_error is False, command


def test_exit_1_from_any_other_status_bearing_command_stays_an_error() -> None:
    """The near-misses. A silent exit 1 is only benign when every command
    whose status the line can report is one of the five tools — a mention,
    a path that merely ends in the word, or a chain that could equally have
    failed somewhere else all stay errors."""
    for command in (
        "false",
        # scripts/test is the repo's test runner, not test(1).
        "scripts/test tests/test_x.py > scratch/t.log 2>&1",
        "scripts/test tests/test_x.py > scratch/t.log 2>&1 && grep -c passed scratch/t.log",
        "pgrep -f precis-web && echo running",
        "kill $(pgrep -f precis-web)",
        "grep -c needle haystack.txt | sort",
        "ssh maple pgrep -f precis-web",
        "echo 'pgrep -f precis-web'",
        "pgrep -f 'unterminated",
    ):
        assert _bash_outcome(command, "Exit code 1").is_error is True, command
    # Not a Bash call at all: the flag is the tool's own.
    session = "s-not-bash"
    lines = [
        json.dumps(
            _tool_use_event(session, "toolu_r", "Read", {"command": "pgrep -f x"})
        ),
        json.dumps(
            _tool_result_event(session, "toolu_r", "Exit code 1", is_error=True)
        ),
    ]
    events = extract._extract_from_lines(
        lines,
        corpus="local",
        session_fallback=session,
        is_sidechain_default=False,
        stats=extract.Stats(),
    )
    assert next(e for e in events if e.tool == "Read").is_error is True
