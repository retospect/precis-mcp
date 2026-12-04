"""scripts/hooks/guard-prod-psql.py — the permission hook keyed off the SQL.

`--ro` is the form the agent remits prescribe for prod reads (2026-10-02,
after a session-level SET poisoned pgbouncer); the hook must auto-approve a
lone `--ro` call, or every agent read prompts. Shell chaining still gets no
opinion, so `--ro` cannot smuggle a second command past the prompt.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

_HOOK = Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "guard-prod-psql.py"


def _hook() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_prod_psql", _HOOK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_lone_ro_call_is_allowed_whatever_the_sql() -> None:
    evaluate = _hook().evaluate
    assert evaluate('scripts/prod-psql --ro "SELECT 1"')["decision"] == "allow"
    # agent_ro + BEGIN READ ONLY refuses writes server-side, so even a write
    # keyword is safe to let through to that refusal.
    assert evaluate("scripts/prod-psql --ro 'DELETE FROM refs'")["decision"] == "allow"


def test_ro_with_shell_chaining_gets_no_allow() -> None:
    result = _hook().evaluate('scripts/prod-psql --ro "SELECT 1" && rm -rf x')
    assert result is None or result["decision"] != "allow"


def test_plain_select_still_allowed_and_plain_write_still_asks() -> None:
    evaluate = _hook().evaluate
    assert evaluate('scripts/prod-psql "SELECT 1"')["decision"] == "allow"
    assert evaluate('scripts/prod-psql "DELETE FROM refs"')["decision"] == "ask"


def test_heredoc_body_mentioning_prod_psql_and_delete_is_not_judged() -> None:
    """A design note appended via heredoc that quotes the script and a write
    keyword is data, not a prod write (the false positive that held the
    ewod-pcb window for 1.5 h on 2026-10-02)."""
    cmd = (
        "cat >> notes.md <<'EOF'\n"
        'Run scripts/prod-psql "DELETE FROM refs" never.\n'
        "EOF"
    )
    assert _hook().evaluate(cmd) is None


def test_name_as_an_argument_is_not_an_invocation() -> None:
    evaluate = _hook().evaluate
    assert evaluate('grep -n "prod-psql" .claude/agents/coder.md') is None
    assert evaluate('git commit -m "prod-psql refuses DELETE via SET"') is None


def test_write_keyword_outside_the_sql_argument_does_not_ask() -> None:
    """Keywords count only in what prod-psql receives."""
    cmd = 'scripts/prod-psql "SELECT 1" > out.txt; echo DELETE done'
    result = _hook().evaluate(cmd)
    assert result is None or result["decision"] != "ask"


def test_piped_write_into_prod_psql_asks() -> None:
    result = _hook().evaluate("echo 'DELETE FROM refs;' | scripts/prod-psql")
    assert result is not None and result["decision"] == "ask"


def test_write_in_a_compound_invocation_asks() -> None:
    cmd = 'cd x && scripts/prod-psql "UPDATE refs SET title = 1"'
    result = _hook().evaluate(cmd)
    assert result is not None and result["decision"] == "ask"


def test_env_prefixed_call_is_never_allowed() -> None:
    cmd = 'FOO="-At" scripts/prod-psql "SELECT 1"'
    result = _hook().evaluate(cmd)
    assert result is None or result["decision"] != "allow"


# --- gr462727: only destructive writes ask ---------------------------------


def _decision(sql: str) -> str | None:
    result = _hook().evaluate(f'scripts/prod-psql "{sql}"')
    return None if result is None else result["decision"]


def test_non_destructive_writes_are_allowed() -> None:
    for sql in (
        "INSERT INTO refs (slug) VALUES ('x')",
        "UPDATE refs SET title = 'x' WHERE id = 1",
        "INSERT INTO t SELECT * FROM u ON CONFLICT (id) DO UPDATE SET a = 1",
        "WITH u AS (UPDATE refs SET a = 1 WHERE id = 2 RETURNING id) SELECT * FROM u",
        "UPDATE t SET a = (SELECT max(b) FROM u WHERE u.id = 1) WHERE id = 3",
        "CREATE INDEX CONCURRENTLY i ON t (a)",
        "SELECT nextval('s')",
        # authority.md 2026-10-15: a targeted DELETE passes; prod-psql caps rows
        "DELETE FROM refs WHERE id = 1",
        "DELETE FROM refs r USING tags g WHERE g.ref_id = r.id AND g.tag = 'x'",
        "WITH d AS (DELETE FROM refs WHERE id = 1 RETURNING *) SELECT * FROM d",
        "UPDATE refs SET title = 'x' WHERE id = 1;",
        "SELECT 1; SELECT 2",  # several reads stay fine
    ):
        assert _decision(sql) == "allow", sql
    result = _hook().evaluate('scripts/prod-psql "INSERT INTO t VALUES (1)"')
    assert result is not None and "targeted prod write" in result["reason"]


def test_destructive_statements_ask() -> None:
    for sql in (
        "DELETE FROM refs",
        "DELETE FROM t USING (SELECT id FROM u WHERE a = 1) x",
        "DROP TABLE refs",
        "TRUNCATE refs",
        "ALTER TABLE refs DROP COLUMN x",
        "ALTER TABLE refs ALTER COLUMN x TYPE text",
        "ALTER TABLE refs RENAME TO r2",
        "ALTER TABLE refs ADD COLUMN x int",
        "UPDATE refs SET title = 'x'",
        "UPDATE t SET a = (SELECT max(b) FROM u WHERE u.id = 1)",
        "INSERT INTO a VALUES (1); UPDATE b SET x = 1",  # most dangerous wins
        "SELECT 1; DELETE FROM refs WHERE id = 1",
        "INSERT INTO a VALUES (1); UPDATE b SET x = 1 WHERE y = 2",
        "UPDATE a SET x = 1 WHERE id = 1; UPDATE b SET x = 1 WHERE id = 2",
        "WITH d AS (DELETE FROM refs RETURNING *) SELECT * FROM d",
        "WITH u AS (UPDATE t SET a = 1) SELECT * FROM z WHERE z.id = 1",
        "DO 'BEGIN END'",
        "SELECT 'unterminated",
    ):
        assert _decision(sql) == "ask", sql


def test_keyword_tricks_do_not_misfire() -> None:
    for sql in (
        "SELECT 'DELETE FROM refs' AS note",
        "SELECT 1 -- DELETE FROM refs",
        "SELECT /* DROP TABLE x */ 1",
        "SELECT 'it''s DELETE'",
    ):
        assert _decision(sql) == "allow", sql
    # A comment or literal must not hide a WHERE-less UPDATE either.
    assert _decision("UPDATE t SET a = 1 -- WHERE id = 1") == "ask"
    assert _decision("UPDATE t SET a = 'WHERE x'") == "ask"


def test_dollar_quoted_body_asks_when_single_quoted() -> None:
    # Inside double quotes `$$` is a shell expansion (no lone-call opinion);
    # single-quoted it reaches psql, and its body could hide a DELETE.
    result = _hook().evaluate("scripts/prod-psql 'DO $$ BEGIN DELETE FROM t; END $$'")
    assert result is not None and result["decision"] == "ask"


def test_quoted_identifier_named_drop_is_not_destructive() -> None:
    cmd = 'scripts/prod-psql \'SELECT 1 AS "drop", "delete" FROM t\''
    result = _hook().evaluate(cmd)
    assert result is not None and result["decision"] == "allow"


def test_compound_write_is_never_auto_allowed() -> None:
    evaluate = _hook().evaluate
    for cmd in (
        'cd x && scripts/prod-psql "INSERT INTO t VALUES (1)"',
        'scripts/prod-psql "INSERT INTO t VALUES (1)" && rm -rf x',
        "echo 'INSERT INTO t VALUES (1)' | scripts/prod-psql",
        'scripts/prod-psql "INSERT INTO t VALUES ($X)"',
        'FOO=1 scripts/prod-psql "INSERT INTO t VALUES (1)"',
    ):
        result = evaluate(cmd)
        assert result is None or result["decision"] != "allow", cmd
    # ...but a destructive one in a compound command still asks.
    assert evaluate('cd x && scripts/prod-psql "DELETE FROM t"')["decision"] == "ask"


def test_allow_prod_write_env_silences_ask(monkeypatch, capsys) -> None:
    import io
    import json

    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": 'scripts/prod-psql "DELETE FROM t"'},
    }
    monkeypatch.setenv("ALLOW_PROD_WRITE", "1")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert _hook().main() == 0
    assert capsys.readouterr().out == ""


def _wrap_ro(sql: str) -> str:
    """Run scripts/prod-psql's remote_cmd() in bash — the script's only seam.

    The --ro wrapper is three separate ``-c`` items (BEGIN READ ONLY; the
    caller's text as ``$(cat)``; COMMIT;), so the caller's text needs no
    terminator of its own — psql runs each ``-c`` as its own statement
    batch and a trailing ``--`` comment cannot reach the next one.
    """
    import re
    import subprocess

    script = Path(__file__).resolve().parents[1] / "scripts" / "prod-psql"
    fn = re.search(
        r"^remote_cmd\(\) \{\n.*?^\}\n", script.read_text(encoding="utf-8"), re.S | re.M
    )
    assert fn is not None
    out = subprocess.run(
        [
            "bash",
            "-c",
            f"REMOTE_SCRIPTED=psql\n{fn.group(0)}\n"
            "remote_cmd 'BEGIN READ ONLY;' \"$1\" 'COMMIT;'",
            "bash",
            sql,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return out.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: runs bash")
def test_ro_wrapper_isolates_the_user_statement() -> None:
    # Each fragment is its own -c: the user text sits between the fixed
    # BEGIN/COMMIT items, never concatenated with them.
    assert _wrap_ro("$(cat)") == 'psql -c "BEGIN READ ONLY;" -c "$(cat)" -c "COMMIT;"'


# --- gr462727 security review: bypass regressions ---------------------------


def _verdict(cmd: str) -> str | None:
    result = _hook().evaluate(cmd)
    return None if result is None else result["decision"]


def test_ro_must_be_its_own_word() -> None:
    cmd = 'scripts/prod-psql --ro"\nDELETE FROM refs"'
    assert _verdict(cmd) == "ask"


def test_backslash_meta_commands_ask_even_with_ro() -> None:
    for sql in (
        "SELECT 1\n\\! rm -rf ~",
        "SELECT 1 \\gexec",
        "\\gexec",
        "\\i /tmp/x.sql",
        "\\o /tmp/x",
    ):
        assert _verdict(f"scripts/prod-psql '{sql}'") == "ask", sql
        assert _verdict(f"scripts/prod-psql --ro '{sql}'") == "ask", sql
    # Without --ro every non-listing meta-command still asks.
    for sql in ("\\set x 1", "SELECT 1 \\g"):
        assert _verdict(f"scripts/prod-psql '{sql}'") == "ask", sql
    for sql in ("\\d refs", "\\dt+", "\\l", "\\x"):
        assert _verdict(f"scripts/prod-psql '{sql}'") == "allow", sql
        assert _verdict(f"scripts/prod-psql --ro '{sql}'") == "allow", sql


def _ro_dq(sql: str) -> str:
    """A lone --ro call passing ``sql`` in bash double quotes, escaped."""
    return 'scripts/prod-psql --ro "' + re.sub(r'([$`"\\])', r"\\\1", sql) + '"'


def test_ro_passes_the_2026_10_15_false_positives() -> None:
    """Two --ro reads that stalled builders on 2026-10-15: a schema-qualified
    \\d, and a SELECT whose regex literal holds shell-escaped backticks."""
    assert _verdict('scripts/prod-psql --ro "\\d vault.events"') == "allow"
    cmd = (
        'scripts/prod-psql --ro "SELECT count(*) FROM blocks b '
        "WHERE b.text ~ '\\`\\`\\`'\""
    )
    assert _verdict(cmd) == "allow"


def test_ro_passes_harmless_meta_commands_and_backslashes_in_literals() -> None:
    for sql in (
        "\\set x 1",
        "SELECT 1 \\g",
        "\\x\nSELECT 1",
        "\\d+ public.refs",
        "\\timing on\nSELECT 1",
        "SELECT 'a\\!b', $$\\! id$$, \"c\\o\" FROM t -- \\! id",
        "SELECT E'it\\'s \\! here'",
        "\\copy (SELECT x FROM t WHERE y = ')') TO STDOUT WITH CSV",
        "\\copy refs (id) to pstdout",
        "SELECT '`id`'",
    ):
        assert _verdict(_ro_dq(sql)) == "allow", sql


def test_ro_still_asks_for_meta_commands_that_act_on_the_node() -> None:
    for sql in (
        "\\! id",
        "\\x \\! id",
        "\\copy refs to '/tmp/x'",
        "\\copy refs from program 'id'",
        "\\copy (SELECT 1) to program 'sh'",
        "\\copy (SELECT ')to stdout') to '/tmp/x'",
        "\\copy refs to stdout program 'id'",
        "\\o | sh",
        "\\o /tmp/out",
        "SELECT 1 \\g | sh",
        "SELECT 1 \\gx /tmp/x",
        "SELECT 'x' \\gexec",
        "\\i /tmp/x.sql",
        "\\ir x.sql",
        "\\include x.sql",
        "\\w /tmp/x",
        "\\s /tmp/hist",
        "\\c precis_prod agent_rw",
        "\\connect precis_prod agent_rw",
        "\\setenv PAGER sh",
        "\\e",
        "\\ef f",
        "\\cd /tmp",
        "\\lo_export 1 /tmp/x",
        "\\password",
        "\\echo `id`",
        "\\set x `id`",
        "SELECT 'unterminated",
    ):
        assert _verdict(_ro_dq(sql)) == "ask", sql
    # The same through double quotes (escaped backticks reach psql verbatim).
    assert _verdict('scripts/prod-psql --ro "\\echo \\`id\\`"') == "ask"
    assert _verdict('scripts/prod-psql --ro "\\! id"') == "ask"


def test_ro_with_shell_interpolation_is_not_allowed() -> None:
    for cmd in (
        'scripts/prod-psql --ro "SELECT $(id)"',
        'scripts/prod-psql --ro "SELECT `id`"',
        'scripts/prod-psql --ro "SELECT $HOME"',
        'scripts/prod-psql --ro "SELECT ${x}"',
    ):
        assert _verdict(cmd) != "allow", cmd
    # A literal $ the shell leaves alone is fine.
    assert _verdict("scripts/prod-psql --ro \"SELECT 'a' ~ '^a$'\"") == "allow"


def test_compound_ro_asks_only_for_node_acting_meta_commands() -> None:
    assert _verdict('scripts/prod-psql --ro "\\d vault.events" | head') is None
    # The third 2026-10-15 stall: escaped backticks in E'' plus 2>&1 | sed.
    cmd = (
        "scripts/prod-psql --ro \"SELECT position(E'\\`\\`\\`' in b.text) "
        "FROM chunks b WHERE b.text LIKE E'%\\`\\`\\`%' LIMIT 5\" 2>&1 | sed -n 2,9p"
    )
    assert _verdict(cmd) is None
    assert _verdict("scripts/prod-psql --ro '\\! id' 2>&1 | head") == "ask"
    assert _verdict("scripts/prod-psql --ro '\\! id' | head") == "ask"
    assert _verdict("echo '\\! id' | scripts/prod-psql --ro") == "ask"


def test_env_prefix_blocks_every_allow() -> None:
    for cmd in (
        'PRECIS_PROD_PSQL_OPTS=-cDELETE/**/FROM/**/t scripts/prod-psql "SELECT 1"',
        'FOO=-At scripts/prod-psql "SELECT 1"',
        'PRECIS_PROD_SSH_HOST=evil scripts/prod-psql "SELECT 1"',
        'PRECIS_PROD_SSH_HOST=evil scripts/prod-psql --ro "SELECT 1"',
        'FOO=1 scripts/prod-psql "INSERT INTO t VALUES (1)"',
    ):
        assert _verdict(cmd) != "allow", cmd


def test_side_effect_functions_and_row_locks_ask() -> None:
    for sql in (
        "SELECT dblink_exec('x', 'y')",
        "SELECT lo_unlink(1)",
        "SELECT set_config('a', 'b', false)",
        "SELECT pg_reload_conf()",
        "SELECT pg_rotate_logfile()",
        "SELECT pg_switch_wal()",
        "SELECT pg_advisory_lock(1)",
        "SELECT pg_create_restore_point('x')",
        "SELECT pg_drop_replication_slot('x')",
        "SELECT pg_replication_origin_create('x')",
        "SELECT pg_promote()",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_read_binary_file('/etc/passwd')",
        "SELECT pg_ls_dir('/')",
        "SELECT 1 FROM t FOR UPDATE",
        "SELECT 1 FROM t FOR SHARE",
        "SELECT 1 FROM t FOR NO KEY UPDATE",
        "SELECT 1 FROM t FOR KEY SHARE",
    ):
        assert _decision(sql) == "ask", sql
    for sql in (
        "SELECT pg_stat_get_backend_pid(1)",
        "SELECT pg_size_pretty(pg_total_relation_size('refs'))",
        "SELECT pg_get_viewdef('v')",
    ):
        assert _decision(sql) == "allow", sql


def test_non_additive_ddl_asks() -> None:
    for sql in (
        "ALTER SYSTEM SET work_mem = 1",
        "ALTER TABLE t DETACH PARTITION p",
        "ALTER TABLE t SET SCHEMA s",
        "ALTER TABLE t DISABLE TRIGGER ALL",
        "ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0)",
        "CREATE OR REPLACE VIEW v AS SELECT 1",
        "VACUUM FULL t",
        "VACUUM (FULL) t",
        "REINDEX TABLE t",
        "CLUSTER t USING i",
        "SET session_replication_role = replica",
        "SET LOCAL session_replication_role = replica",
        "SET ROLE other",
        "SET SESSION AUTHORIZATION other",
    ):
        assert _decision(sql) == "ask", sql
    assert _decision("VACUUM t") == "allow"


def test_cr_vt_ff_in_the_command_asks() -> None:
    for cmd in (
        'scripts/prod-psql --ro\r"DELETE FROM refs"',
        'scripts/prod-psql --ro\x0b"\nDELETE FROM refs"',
        'scripts/prod-psql --ro\x0c"\rDROP TABLE refs"',
    ):
        assert _verdict(cmd) == "ask", repr(cmd)


# --- authority.md 2026-10-15: targeted writes pass, everything else asks -----


def test_targeted_write_shapes_are_allowed() -> None:
    for sql in (
        "INSERT INTO gripes (title) VALUES ('x')",
        "INSERT INTO t (a) SELECT a FROM u WHERE b = 1",
        "UPDATE jobs SET status = 'failed' WHERE id = 42",
        "UPDATE ONLY jobs SET status = 'x' WHERE id IN (1, 2)",
        "DELETE FROM tags WHERE ref_id = 7 AND tag = 'stale'",
        "DELETE FROM ONLY tags WHERE ref_id = 7",
        "UPDATE t SET note = 'a; DROP TABLE t' WHERE id = 1",
        "UPDATE t SET note = 'x' WHERE id = 1 -- ; DELETE FROM t",
        "UPDATE t SET note = 'x' /* ; DROP TABLE t */ WHERE id = 1",
    ):
        assert _decision(sql) == "allow", sql


def test_untargeted_and_privileged_shapes_ask() -> None:
    for sql in (
        "DROP TABLE refs",
        "TRUNCATE refs",
        "ALTER TABLE refs ADD COLUMN x int",
        "ALTER TABLE refs DISABLE TRIGGER ALL",
        "ALTER TABLE refs DISABLE ROW LEVEL SECURITY",
        "CREATE ROLE r",
        "CREATE USER r",
        "CREATE GROUP g",
        "DROP ROLE r",
        "ALTER ROLE r SUPERUSER",
        "GRANT ALL ON refs TO r",
        "REVOKE SELECT ON refs FROM r",
        "UPDATE refs SET a = 1",
        "DELETE FROM refs",
        "DELETE FROM refs WHERE id = 1; DELETE FROM tags WHERE id = 2",
        "INSERT INTO t VALUES (1); INSERT INTO t VALUES (2)",
        "COPY refs FROM STDIN",
        "COPY refs FROM '/tmp/x'",
        "UPDATE pg_catalog.pg_class SET relname = 'x' WHERE oid = 1",
        "UPDATE pg_class SET relname = 'x' WHERE oid = 1",
        "DELETE FROM pg_catalog.pg_proc WHERE oid = 1",
        "INSERT INTO information_schema.sql_features VALUES ('x')",
        "UPDATE \"pg_class\" SET relname = 'x' WHERE oid = 1",
        "SET ROLE postgres",
        "SET SESSION AUTHORIZATION postgres",
        "RESET ROLE",
        "SET LOCAL row_security = off",
        "SET LOCAL session_replication_role = replica",
        "SELECT set_config('row_security', 'off', true)",
        "BEGIN; UPDATE t SET a = 1 WHERE id = 1; COMMIT",
    ):
        assert _decision(sql) == "ask", sql


def test_second_statement_cannot_hide_in_literals_or_comments() -> None:
    """A `;` inside a literal or comment is not a statement break, and a
    statement after a real `;` counts even when a quote or comment wraps
    around the boundary (lexed like the --ro path, 12c566791)."""
    for sql in (
        "UPDATE t SET a = 'x' WHERE id = 1; DROP TABLE t",
        "UPDATE t SET a = 'it''s' WHERE id = 1; DELETE FROM t WHERE id = 2",
        "UPDATE t SET a = 1 WHERE id = 1 /* c */; UPDATE u SET b = 1 WHERE id = 2",
    ):
        assert _decision(sql) == "ask", sql
    # Dollar quotes and E'' strings are ambiguous: ask (single-quoted shell
    # word, so `$$` reaches psql).
    for cmd in (
        "scripts/prod-psql 'UPDATE t SET a = $$x; DROP TABLE t$$ WHERE id = 1'",
        "scripts/prod-psql 'UPDATE t SET a = E'''\\''' WHERE id = 1'",
    ):
        assert _verdict(cmd) == "ask", cmd


def test_write_meta_commands_ask_without_ro() -> None:
    for sql in (
        "UPDATE t SET a = 1 WHERE id = 1 \\gexec",
        "\\copy refs from '/tmp/x'",
        "\\! psql -c 'DROP TABLE t'",
        "\\i /tmp/x.sql",
        "\\o /tmp/x",
        "\\c precis_prod postgres",
        "\\set ON_ERROR_STOP 0",
    ):
        assert _verdict(f"scripts/prod-psql '{sql}'") == "ask", sql


def test_read_over_refs_meta_carries_an_mcp_hint() -> None:
    """gr489447: a SELECT reading refs meta/status/tags still runs, but
    the allow carries a hint naming the MCP equivalent."""
    evaluate = _hook().evaluate
    out = evaluate(
        'scripts/prod-psql --ro "SELECT ref_id, meta FROM refs WHERE ref_id = 5"'
    )
    assert out is not None and out["decision"] == "allow"
    assert '"view": "<meta|tags>"' in (out.get("context") or "")
    # Non-ro lone read path gets the same hint.
    out = evaluate("scripts/prod-psql 'SELECT ref_id FROM ref_tags WHERE ref_id = 5'")
    assert out is not None and out["decision"] == "allow"
    assert out.get("context")
    # An unrelated read carries no hint.
    out = evaluate('scripts/prod-psql --ro "SELECT count(*) FROM jobs"')
    assert out is not None and out["decision"] == "allow"
    assert "context" not in out


def test_explain_flag_counts_as_ro() -> None:
    """gr513882: --explain runs "EXPLAIN <sql>" as agent_ro — same allow as
    --ro, and the FOR UPDATE tail the script strips stays out of the ask path."""
    evaluate = _hook().evaluate
    out = evaluate('scripts/prod-psql --explain "SELECT 1"')
    assert out is not None and out["decision"] == "allow"
    out = evaluate(
        'scripts/prod-psql --explain "SELECT 1 FROM t FOR UPDATE SKIP LOCKED"'
    )
    assert out is not None and out["decision"] == "allow"
    out = evaluate('scripts/prod-psql --ro --explain "SELECT 1"')
    assert out is not None and out["decision"] == "allow"


def test_explain_still_asks_for_node_acting_meta_commands() -> None:
    evaluate = _hook().evaluate
    out = evaluate('scripts/prod-psql --explain "\\! id"')
    assert out is not None and out["decision"] == "ask"


def test_help_is_allowed() -> None:
    evaluate = _hook().evaluate
    for flag in ("--help", "-h"):
        out = evaluate(f"scripts/prod-psql {flag}")
        assert out is not None and out["decision"] == "allow", flag


# --- gr676939: the PRECIS_PROD_PSQL_OPTS display-flag prefix ----------------

_RO = 'scripts/prod-psql --ro "SELECT 1"'


def _allowed(cmd: str) -> bool:
    return _verdict(cmd) == "allow"


@pytest.mark.parametrize(
    "prefix",
    [
        'PRECIS_PROD_PSQL_OPTS="-At"',
        "PRECIS_PROD_PSQL_OPTS='-At'",
        "PRECIS_PROD_PSQL_OPTS=-At",
        'PRECIS_PROD_PSQL_OPTS="-A -t"',
        "PRECIS_PROD_PSQL_OPTS='-Atq'",
        'PRECIS_PROD_PSQL_OPTS="-A --csv"',
        'PRECIS_PROD_PSQL_OPTS="--no-align --tuples-only"',
        "  PRECIS_PROD_PSQL_OPTS=-q",
    ],
)
def test_safe_opts_prefix_is_allowed(prefix: str) -> None:
    assert _allowed(f"{prefix} {_RO}")
    # the explain spelling is the same lone read-only call
    assert _allowed(f'{prefix} scripts/prod-psql --explain "SELECT 1"')


def test_opts_prefix_result_equals_unprefixed_result() -> None:
    evaluate = _hook().evaluate
    body = "scripts/prod-psql --ro 'SELECT * FROM refs WHERE ref_id = 1'"
    plain = evaluate(body)
    assert plain is not None and plain["decision"] == "allow"
    assert evaluate(f"PRECIS_PROD_PSQL_OPTS='-At' {body}") == plain


_REFUSED_PREFIXES = {
    "other variable": 'FOO="-At"',
    "ssh host": "PRECIS_PROD_SSH_HOST=evil",
    "lookalike name": "PRECIS_PROD_PSQL_OPTSX=-At",
    "lowercase name": "precis_prod_psql_opts=-At",
    "other variable first": 'FOO=1 PRECIS_PROD_PSQL_OPTS="-At"',
    "second assignment": 'PRECIS_PROD_PSQL_OPTS="-At" FOO=1',
    "ssh host after": 'PRECIS_PROD_PSQL_OPTS="-At" PRECIS_PROD_SSH_HOST=evil',
    "two opts": 'PRECIS_PROD_PSQL_OPTS="-A" PRECIS_PROD_PSQL_OPTS="-t"',
    "empty": 'PRECIS_PROD_PSQL_OPTS=""',
    "empty unquoted": "PRECIS_PROD_PSQL_OPTS=",
    "empty single": "PRECIS_PROD_PSQL_OPTS=''",
    "space only": 'PRECIS_PROD_PSQL_OPTS=" "',
    "-c": 'PRECIS_PROD_PSQL_OPTS="-c"',
    "-c fused": "PRECIS_PROD_PSQL_OPTS=-cDELETE/**/FROM/**/t",
    "-c with sql": 'PRECIS_PROD_PSQL_OPTS="-c DROP TABLE refs"',
    "-f": 'PRECIS_PROD_PSQL_OPTS="-f /x"',
    "-o": 'PRECIS_PROD_PSQL_OPTS="-o /tmp/x"',
    "-o bundled": 'PRECIS_PROD_PSQL_OPTS="-Ato"',
    "-v": 'PRECIS_PROD_PSQL_OPTS="-v X=1"',
    "--set": 'PRECIS_PROD_PSQL_OPTS="--set X=1"',
    "-L": 'PRECIS_PROD_PSQL_OPTS="-L /tmp/log"',
    "-P": 'PRECIS_PROD_PSQL_OPTS="-P pager=on"',
    "-x": 'PRECIS_PROD_PSQL_OPTS="-x"',
    "-Atx": 'PRECIS_PROD_PSQL_OPTS="-Atx"',
    "--expanded": 'PRECIS_PROD_PSQL_OPTS="--expanded"',
    "--file": 'PRECIS_PROD_PSQL_OPTS="--file=/x"',
    "--output": 'PRECIS_PROD_PSQL_OPTS="--output=/x"',
    "--command": 'PRECIS_PROD_PSQL_OPTS="--command=x"',
    "--csv=": 'PRECIS_PROD_PSQL_OPTS="--csv=x"',
    "-H": 'PRECIS_PROD_PSQL_OPTS="-H"',
    "flag then -c": 'PRECIS_PROD_PSQL_OPTS="-At -c x"',
    "flag then -f": 'PRECIS_PROD_PSQL_OPTS="-A -f /x"',
    "backslash": 'PRECIS_PROD_PSQL_OPTS="-A\\t"',
    "dollar": 'PRECIS_PROD_PSQL_OPTS="$(id)"',
    "dollar var": 'PRECIS_PROD_PSQL_OPTS="-A$X"',
    "backtick": 'PRECIS_PROD_PSQL_OPTS="`id`"',
    "backtick unquoted": "PRECIS_PROD_PSQL_OPTS=`id`",
    "semicolon": 'PRECIS_PROD_PSQL_OPTS="-A;id"',
    "semicolon unquoted": "PRECIS_PROD_PSQL_OPTS=-A;id",
    "pipe": 'PRECIS_PROD_PSQL_OPTS="-A|id"',
    "ampersand": 'PRECIS_PROD_PSQL_OPTS="-A&id"',
    "redirect": 'PRECIS_PROD_PSQL_OPTS="-A>/tmp/x"',
    "redirect unquoted": "PRECIS_PROD_PSQL_OPTS=-A>/tmp/x",
    "newline in value": 'PRECIS_PROD_PSQL_OPTS="-A\n-c x"',
    "tab separator": 'PRECIS_PROD_PSQL_OPTS="-A\t-t"',
    "double space": 'PRECIS_PROD_PSQL_OPTS="-A  -t"',
    "leading space in value": 'PRECIS_PROD_PSQL_OPTS=" -A"',
    "trailing space in value": 'PRECIS_PROD_PSQL_OPTS="-A "',
    "CR": 'PRECIS_PROD_PSQL_OPTS="-A\r"',
    "VT": 'PRECIS_PROD_PSQL_OPTS="-A\x0b-t"',
    "en dash": 'PRECIS_PROD_PSQL_OPTS="–At"',
    "minus sign": 'PRECIS_PROD_PSQL_OPTS="−At"',
    "non-breaking hyphen": 'PRECIS_PROD_PSQL_OPTS="‑At"',
    "fullwidth hyphen": 'PRECIS_PROD_PSQL_OPTS="－At"',
    "fullwidth letter": 'PRECIS_PROD_PSQL_OPTS="-Ａ"',
    "no dash": 'PRECIS_PROD_PSQL_OPTS="At"',
    "bare dash": 'PRECIS_PROD_PSQL_OPTS="-"',
    "double dash": 'PRECIS_PROD_PSQL_OPTS="--"',
    "long dash bundle": 'PRECIS_PROD_PSQL_OPTS="--At"',
    "unbalanced double": 'PRECIS_PROD_PSQL_OPTS="-At',
    "unbalanced single": "PRECIS_PROD_PSQL_OPTS='-At",
    "unbalanced trailing": 'PRECIS_PROD_PSQL_OPTS=-At"',
    "mismatched quotes": "PRECIS_PROD_PSQL_OPTS=\"-At'",
    "nested single in double": "PRECIS_PROD_PSQL_OPTS=\"'-At'\"",
    "nested double in single": "PRECIS_PROD_PSQL_OPTS='\"-At\"'",
    "doubled quotes": 'PRECIS_PROD_PSQL_OPTS=""-At""',
    "quote then concat": 'PRECIS_PROD_PSQL_OPTS="-A"-t',
    "quote concat flag": 'PRECIS_PROD_PSQL_OPTS="-A"" -t"',
    "quote concat -c": 'PRECIS_PROD_PSQL_OPTS="-A"" -c x"',
    "ansi-c quote": "PRECIS_PROD_PSQL_OPTS=$'-At'",
    "export": 'export PRECIS_PROD_PSQL_OPTS="-At" &&',
    "env builtin": 'env PRECIS_PROD_PSQL_OPTS="-At"',
    "env -i": 'env -i PRECIS_PROD_PSQL_OPTS="-At"',
    "assignment then semicolon": 'PRECIS_PROD_PSQL_OPTS="-At";',
    "assignment then and": 'PRECIS_PROD_PSQL_OPTS="-At" &&',
}


@pytest.mark.parametrize(
    "prefix", list(_REFUSED_PREFIXES.values()), ids=list(_REFUSED_PREFIXES)
)
def test_unsafe_opts_prefix_is_never_allowed(prefix: str) -> None:
    # Behind the prefix: the lone --ro call, and a non-ro read (which the
    # plain rules allow, so the prefix must not be what lets it through).
    assert not _allowed(f"{prefix} {_RO}"), prefix
    assert not _allowed(f'{prefix} scripts/prod-psql "SELECT 1"'), prefix


def test_glued_prefix_is_not_a_prefix() -> None:
    assert not _allowed('PRECIS_PROD_PSQL_OPTS="-At"scripts/prod-psql --ro "SELECT 1"')
    assert not _allowed("PRECIS_PROD_PSQL_OPTS=-At\nscripts/prod-psql --ro 'SELECT 1'")
    assert not _allowed("PRECIS_PROD_PSQL_OPTS=-At\rscripts/prod-psql --ro 'SELECT 1'")


@pytest.mark.parametrize(
    "cmd",
    [
        f"cd x && PRECIS_PROD_PSQL_OPTS=-At {_RO}",
        f"echo hi; PRECIS_PROD_PSQL_OPTS=-At {_RO}",
        f"PRECIS_PROD_PSQL_OPTS=-At {_RO} && rm -rf x",
        f"PRECIS_PROD_PSQL_OPTS=-At {_RO} ; id",
        f"PRECIS_PROD_PSQL_OPTS=-At {_RO} | cat",
        f"PRECIS_PROD_PSQL_OPTS=-At {_RO}\nid",
        f"echo x | PRECIS_PROD_PSQL_OPTS=-At {_RO}",
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro "SELECT $X"',
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro "SELECT `id`"',
        "PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro '\\! id'",
        "PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro '\\copy t to /tmp/x'",
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro"x"',
        "PRECIS_PROD_PSQL_OPTS=-At bash -c 'scripts/prod-psql --ro x'",
        'PRECIS_PROD_PSQL_OPTS=-At echo "scripts/prod-psql --ro x"',
        'PRECIS_PROD_PSQL_OPTS=-At FOO=1 scripts/prod-psql --ro "SELECT 1"',
        "PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --ro",
        # not a lone --ro call: the prefix must not turn these into allows
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql "INSERT INTO t VALUES (1)"',
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql "UPDATE t SET a = 1 WHERE id = 2"',
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql "SELECT 1"',
        "PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql --help",
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql "DROP TABLE refs"',
        'PRECIS_PROD_PSQL_OPTS=-At scripts/prod-psql "DELETE FROM refs"',
    ],
)
def test_opts_prefix_does_not_allow_what_is_not_a_lone_ro_call(cmd: str) -> None:
    assert not _allowed(cmd), repr(cmd)


def test_opts_prefix_keeps_ask_for_destructive_sql() -> None:
    evaluate = _hook().evaluate
    for body in (
        'scripts/prod-psql "DROP TABLE refs"',
        'scripts/prod-psql "DELETE FROM refs"',
        "scripts/prod-psql --ro '\\! id'",
        "scripts/prod-psql --ro '\\copy t to /tmp/x'",
    ):
        assert evaluate(body)["decision"] == "ask", body
        assert evaluate(f"PRECIS_PROD_PSQL_OPTS=-At {body}")["decision"] == "ask", body


def test_opts_prefix_only_ever_adds_the_unprefixed_ro_allow() -> None:
    """Property: for any prefixed command, the verdict is the old one
    (``_judge``, which treats the prefix as an opaque env word) unless it is
    the allow the same body gets without the prefix, on a ``--ro`` call."""
    hook = _hook()
    bodies = [
        _RO,
        'scripts/prod-psql --explain "SELECT 1"',
        "scripts/prod-psql --ro 'SELECT * FROM refs WHERE ref_id = 1'",
        'scripts/prod-psql "SELECT 1"',
        'scripts/prod-psql "INSERT INTO t VALUES (1)"',
        'scripts/prod-psql "DELETE FROM refs"',
        'scripts/prod-psql "DROP TABLE refs"',
        "scripts/prod-psql --help",
        "scripts/prod-psql --ro '\\! id'",
        'scripts/prod-psql --ro "SELECT $X"',
        'scripts/prod-psql --ro "SELECT 1" && id',
        'scripts/prod-psql --ro "SELECT 1" | cat',
        "echo x | scripts/prod-psql --ro",
        "scripts/prod-psql --ro --file /tmp/x.sql",
        "FOO=1 scripts/prod-psql --ro 'SELECT 1'",
        "PRECIS_PROD_PSQL_OPTS=-t scripts/prod-psql --ro 'SELECT 1'",
        "grep 'scripts/prod-psql --ro' notes.md",
    ]
    for body in bodies:
        prefixed = f"PRECIS_PROD_PSQL_OPTS=-At {body}"
        new, old = hook.evaluate(prefixed), hook._judge(prefixed)
        if new != old:
            assert new == hook.evaluate(body), body
            assert new is not None and new["decision"] == "allow", body
            assert hook._invocation(body)[0] is True, body


def _vet_opts_exit(opts: str) -> int:
    """Run scripts/prod-psql's own ``vet_opts`` (a bash function that the
    script calls after argument parsing and before any ssh) on ``opts``."""
    import subprocess

    script = Path(__file__).resolve().parents[1] / "scripts" / "prod-psql"
    fn = re.search(
        r"^vet_opts\(\) \{\n.*?^\}\n", script.read_text(encoding="utf-8"), re.S | re.M
    )
    assert fn is not None
    return subprocess.run(
        ["bash", "-c", f'OPTS="$1"\n{fn.group(0)}\nvet_opts', "bash", opts],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    ).returncode


def _hook_accepted_opts_values() -> list[str]:
    import itertools

    hook = _hook()
    flags = [
        "-A",
        "-t",
        "-q",
        "-x",
        "--csv",
        "--no-align",
        "--tuples-only",
        "--expanded",
    ]
    candidates = list(flags)
    for n in (1, 2, 3):
        candidates += ["-" + "".join(p) for p in itertools.product("Atqx", repeat=n)]
    candidates += [f"{a} {b}" for a in flags for b in flags]
    candidates += ["-At --csv --no-align", "-Atq -tA", "--csv --no-align --tuples-only"]
    return [
        v
        for v in candidates
        if hook._peel_opts_prefix(f'PRECIS_PROD_PSQL_OPTS="{v}" x') == "x"
    ]


def test_every_hook_accepted_opts_value_passes_the_scripts_vet_opts() -> None:
    """The hook's closed set must stay a subset of prod-psql's vet_opts."""
    values = _hook_accepted_opts_values()
    # candidates include -x/--expanded (vet_opts refuses them): a widened hook
    # set would put them in `values` and fail below; >50 = not vacuous
    assert len(values) > 50
    for v in values:
        assert _vet_opts_exit(v) == 0, v


@pytest.mark.parametrize("value", ["-x", "--expanded", "-Atx", "-c x", "-o /x"])
def test_vet_opts_probe_refuses_what_the_hook_refuses(value: str) -> None:
    # Control for the parity test: vet_opts really exits non-zero on a bad
    # value, so "== 0" above is not an artifact of the harness.
    assert _vet_opts_exit(value) == 2
    assert _hook()._peel_opts_prefix(f'PRECIS_PROD_PSQL_OPTS="{value}" x') is None
