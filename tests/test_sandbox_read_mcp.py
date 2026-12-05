"""sandbox_run's ``precis_access:read`` dial (design §"Precis access") —
the per-run, token'd, read-only MCP on a unix socket. Pure helpers (DSN
derivation, argv/env/mcp.json shape) are asserted directly (the socket
itself is exercised in tests/test_sandbox_read_mcp_socket.py); the
impure spawn/reap paths use a REAL stand-in child process (``sleep``,
or a SIGTERM-ignoring one) rather than a fake pid an ``os.kill`` on
would be meaningless — "test with fake PIDs" (spec) means a stand-in
process, not a bogus number.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, cast

import pytest

from precis.workers.executors import _sandbox_read_mcp as read_mcp

# ── pure: DSN derivation ────────────────────────────────────────────


class TestReadOnlyDatabaseUrl:
    def test_none_in_none_out(self) -> None:
        assert read_mcp.read_only_database_url(None) is None

    def test_empty_in_none_out(self) -> None:
        assert read_mcp.read_only_database_url("") is None

    def test_swaps_user_and_strips_password(self) -> None:
        url = read_mcp.read_only_database_url(
            "postgresql://deploy" + ":s3cr3t@birch:6432/precis_prod"
        )
        assert url == "postgresql://agent_ro@birch:6432/precis_prod"

    def test_preserves_host_port_db_with_no_password_in_source(self) -> None:
        url = read_mcp.read_only_database_url(
            "postgresql://deploy@localhost:5432/precis_test"
        )
        assert url == "postgresql://agent_ro@localhost:5432/precis_test"

    def test_no_port_in_source_omits_port(self) -> None:
        url = read_mcp.read_only_database_url("postgresql://deploy@dbhost/precis")
        assert url == "postgresql://agent_ro@dbhost/precis"


# ── pure: argv / env / mcp.json shape ───────────────────────────────


class TestBuildServeArgv:
    def test_shape(self) -> None:
        argv = read_mcp.build_serve_argv(uds="/tmp/x-mcp/precis.sock")
        assert argv[0] == sys.executable
        assert argv[1:4] == ["-m", "precis", "serve"]
        assert "--transport" in argv
        assert argv[argv.index("--transport") + 1] == "streamable-http"
        assert argv[argv.index("--uds") + 1] == "/tmp/x-mcp/precis.sock"
        # The host-side verb filter is always on.
        assert "--read-only" in argv
        # No TCP bind, and the token never rides argv (ps shows argv).
        assert "--host" not in argv and "--port" not in argv
        assert "--token" not in argv


class TestBuildServeEnv:
    def test_overrides_dsn_and_role_preserves_rest(self) -> None:
        base = {
            "PATH": "/usr/bin",
            "HOME": "/home/precis",
            "PRECIS_ROOT": "/data/precis",
            "PRECIS_DATABASE_URL": "postgresql://deploy@x/y",
        }
        env = read_mcp.build_serve_env(
            base, ro_dsn="postgresql://agent_ro@x/y", token="tok-run"
        )
        assert env["PATH"] == "/usr/bin"
        assert env["HOME"] == "/home/precis"
        assert env["PRECIS_ROOT"] == "/data/precis"
        assert env["PRECIS_DATABASE_URL"] == "postgresql://agent_ro@x/y"
        assert env["PRECIS_MCP_DB_ROLE"] == "agent_ro"
        assert env["PRECIS_MCP_TOKEN"] == "tok-run"
        assert env["PRECIS_MCP_PROFILE"] == "dispatch"
        # base_env is not mutated in place.
        assert base["PRECIS_DATABASE_URL"] == "postgresql://deploy@x/y"

    def test_strips_credential_shaped_vars_from_polluted_parent_env(self) -> None:
        # Finding 2: the daemon's own env can carry a live Claude Max
        # OAuth token (claude_docker._launch_build's
        # os.environ.setdefault("CLAUDE_CODE_OAUTH_TOKEN", ...)) and other
        # secrets — none of it may reach this network-reachable sidecar's
        # child env.
        base = {
            "PATH": "/usr/bin",
            "CLAUDE_CODE_OAUTH_TOKEN": ("sk-a" + "nt-oat01-secret"),
            "ANTHROPIC_API_KEY": ("sk-a" + "nt-api-secret"),
            "SOME_SERVICE_TOKEN": "tok-secret",
            "GITHUB_API_KEY": "key-secret",
            "DB_SECRET": "shh",
            "ADMIN_PASSWORD": "hunter2",
            "PRECIS_HARMLESS_VAR": "keep-me",
            "PRECIS_MCP_TOKEN": "the-daemon-own-token",
            "PRECIS_MCP_PROFILE": "command",
            "PRECIS_MCP_CREDENTIAL_CLASSES": "oauth",
        }
        env = read_mcp.build_serve_env(
            base, ro_dsn="postgresql://agent_ro@x/y", token="tok-run"
        )
        for credential_name in (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "SOME_SERVICE_TOKEN",
            "GITHUB_API_KEY",
            "DB_SECRET",
            "ADMIN_PASSWORD",
        ):
            assert credential_name not in env
        assert env["PATH"] == "/usr/bin"
        assert env["PRECIS_HARMLESS_VAR"] == "keep-me"
        assert env["PRECIS_DATABASE_URL"] == "postgresql://agent_ro@x/y"
        assert env["PRECIS_MCP_DB_ROLE"] == "agent_ro"
        # The daemon's own MCP token is stripped; only the per-run one rides.
        assert env["PRECIS_MCP_TOKEN"] == "tok-run"
        assert env["PRECIS_MCP_PROFILE"] == "dispatch"
        # A parent restricted to OAuth must not leave the child unable to
        # take its own per-run token.
        assert env["PRECIS_MCP_CREDENTIAL_CLASSES"] == "install"


class TestMcpJsonPayload:
    def test_shape_names_the_in_container_socket_and_token(self) -> None:
        payload = read_mcp.mcp_json_payload(token="tok-xyz")
        assert payload["socket"] == "/work/mcp/precis.sock"
        assert payload["path"] == "/mcp"
        assert payload["token"] == "tok-xyz"
        # No TCP address anywhere: the container has no network.
        assert "url" not in payload and "10.0.2.2" not in str(payload)

    def test_write_mcp_json_lands_on_disk(self, tmp_path: Path) -> None:
        path = read_mcp.write_mcp_json(tmp_path, token="tok-1")
        assert path == tmp_path / "mcp.json"
        assert path.is_file()
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["socket"] == f"{read_mcp.CONTAINER_SOCKET_DIR}/precis.sock"
        assert data["token"] == "tok-1"

    def test_socket_dir_is_a_sibling_outside_the_work_mount(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "sandbox-7"
        assert read_mcp.socket_dir(work) == tmp_path / "sandbox-7-mcp"


# ── impure: spawn (fake DSN/port, no real subprocess) ───────────────


class _FakeStore:
    def __init__(self, dsn: str | None) -> None:
        self.dsn = dsn


class TestSpawnReadMcp:
    def test_raises_when_no_base_dsn(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="no base DSN"):
            read_mcp.spawn_read_mcp(cast(Any, _FakeStore(None)), work_dir=tmp_path)

    @pytest.fixture
    def short_dir(self) -> Any:
        # macOS pytest tmp_path is long enough to exceed the AF_UNIX bind limit.
        d = Path(tempfile.mkdtemp(dir="/tmp"))
        yield d
        shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(str(d) + "-9-mcp", ignore_errors=True)

    def test_spawns_writes_mcp_json_and_returns_handle(
        self, short_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tmp_path = short_dir
        # Stub the actual process launch — this test is about the
        # orchestration (DSN check, socket dir, mcp.json + client write,
        # handle shape), not actually spawning `python -m precis serve`.
        captured: dict[str, object] = {}

        class _FakeProc:
            pid = 424242

        def fake_popen(argv: list[str], *, env: dict[str, str], **kw: object) -> object:
            captured["argv"] = argv
            captured["env"] = env
            return _FakeProc()

        monkeypatch.setattr(read_mcp.subprocess, "Popen", fake_popen)

        work = tmp_path / "sandbox-9"
        work.mkdir()
        handle = read_mcp.spawn_read_mcp(
            cast(Any, _FakeStore("postgresql://deploy@dbhost:5432/precis")),
            work_dir=work,
            ready_s=0,
        )
        assert handle.pid == 424242
        assert handle.socket_dir == tmp_path / "sandbox-9-mcp"
        assert handle.socket_dir.is_dir()
        assert handle.token  # a real random token, non-empty
        assert (work / "mcp.json").is_file()
        assert (work / "precis_client.py").read_text(
            encoding="utf-8"
        ) == read_mcp.CLIENT_SOURCE
        argv = captured["argv"]
        assert isinstance(argv, list)
        assert "--read-only" in argv
        assert argv[argv.index("--uds") + 1] == str(handle.socket_dir / "precis.sock")
        assert handle.token not in argv
        env = captured["env"]
        assert isinstance(env, dict)
        assert env["PRECIS_DATABASE_URL"] == "postgresql://agent_ro@dbhost:5432/precis"
        assert env["PRECIS_MCP_TOKEN"] == handle.token

    def test_refuses_a_socket_path_too_long_to_bind(self, tmp_path: Path) -> None:
        deep = tmp_path / ("d" * 120) / "sandbox-1"
        with pytest.raises(ValueError, match="next: set PRECIS_SANDBOX_WORK_DIR"):
            read_mcp.spawn_read_mcp(
                cast(Any, _FakeStore("postgresql://deploy@dbhost/precis")),
                work_dir=deep,
            )

    def test_child_dying_before_bind_fails_the_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _DeadProc:
            pid = 424243
            returncode = 1

            def poll(self) -> int:
                return 1

        monkeypatch.setattr(read_mcp.subprocess, "Popen", lambda *a, **k: _DeadProc())
        # Short path: the length check must not fire first.
        work = Path(tempfile.mkdtemp(prefix="rm-", dir="/tmp")) / "sandbox-2"
        try:
            work.mkdir()
            with pytest.raises(ValueError, match="exited"):
                read_mcp.spawn_read_mcp(
                    cast(Any, _FakeStore("postgresql://deploy@dbhost/precis")),
                    work_dir=work,
                    ready_s=5,
                )
            # The files were written before the spawn, never after it.
            assert (work / "mcp.json").is_file()
        finally:
            shutil.rmtree(work.parent, ignore_errors=True)


# ── pid-recycle guard: identity check before signaling ──────────────


class TestReadMcpIdentityOk:
    def test_true_when_command_line_names_precis_and_serve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(argv: list[str], **kw: object) -> Any:
            assert argv[:2] == ["ps", "-p"]
            return subprocess.CompletedProcess(
                argv, 0, stdout="/usr/bin/python3 -m precis serve --transport ...\n"
            )

        monkeypatch.setattr(read_mcp.subprocess, "run", fake_run)
        assert read_mcp._read_mcp_identity_ok(4242) is True

    def test_false_when_command_line_is_unrelated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_run(argv: list[str], **kw: object) -> Any:
            return subprocess.CompletedProcess(argv, 0, stdout="sleep 300\n")

        monkeypatch.setattr(read_mcp.subprocess, "run", fake_run)
        assert read_mcp._read_mcp_identity_ok(4242) is False

    def test_false_when_ps_exits_nonzero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(argv: list[str], **kw: object) -> Any:
            return subprocess.CompletedProcess(argv, 1, stdout="")

        monkeypatch.setattr(read_mcp.subprocess, "run", fake_run)
        assert read_mcp._read_mcp_identity_ok(4242) is False

    def test_false_when_ps_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(argv: list[str], **kw: object) -> Any:
            raise OSError("ps not found")

        monkeypatch.setattr(read_mcp.subprocess, "run", fake_run)
        assert read_mcp._read_mcp_identity_ok(4242) is False


class TestReapReadMcpSkipsPidRecycle:
    def test_skips_signaling_when_pid_is_not_ours(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Finding 3: a bare pid persisted hours earlier could have been
        # recycled by the OS onto an unrelated, innocent process — reap
        # must NOT signal it. Fake identity check False + a kill() spy
        # that fails the test if it's ever called.
        monkeypatch.setattr(read_mcp, "_read_mcp_identity_ok", lambda pid: False)

        def fail_kill(pid: int, sig: int) -> None:
            raise AssertionError("os.kill must not be called for a non-owned pid")

        monkeypatch.setattr(read_mcp.os, "kill", fail_kill)
        read_mcp.reap_read_mcp(999999, grace_s=0.1)  # must not raise

    def test_signals_when_identity_check_passes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(read_mcp, "_read_mcp_identity_ok", lambda pid: True)
        calls: list[tuple[int, int]] = []

        def fake_kill(pid: int, sig: int) -> None:
            calls.append((pid, sig))
            if sig == signal.SIGTERM:
                return
            raise ProcessLookupError

        monkeypatch.setattr(read_mcp.os, "kill", fake_kill)
        read_mcp.reap_read_mcp(4242, grace_s=0.1)
        assert calls[0] == (4242, signal.SIGTERM)


# ── impure: reap (real stand-in child processes) ────────────────────


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen(["sleep", "300"])


def _spawn_sigterm_ignorer() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "time.sleep(300)",
        ]
    )


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only SIGTERM→grace→SIGKILL escalation (no signal.SIGKILL on Windows)",
)
class TestReapReadMcp:
    def test_sigterm_reaps_a_cooperative_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The stand-in child is a bare `sleep`, not a real `precis serve`
        # — bypass the Finding-3 identity check (asserted separately in
        # TestReadMcpIdentityOk / TestReapReadMcpSkipsPidRecycle above) so
        # this test can focus on the SIGTERM/SIGKILL escalation shape.
        monkeypatch.setattr(read_mcp, "_read_mcp_identity_ok", lambda pid: True)
        proc = _spawn_sleeper()
        try:
            assert _is_alive(proc.pid)
            read_mcp.reap_read_mcp(proc.pid, grace_s=2.0)
            proc.wait(timeout=2)
            assert not _is_alive(proc.pid)
        finally:
            if _is_alive(proc.pid):  # pragma: no cover - safety net
                proc.kill()
                proc.wait(timeout=2)

    def test_escalates_to_sigkill_for_a_sigterm_ignoring_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(read_mcp, "_read_mcp_identity_ok", lambda pid: True)
        proc = _spawn_sigterm_ignorer()
        try:
            time.sleep(0.2)  # let the signal handler install
            assert _is_alive(proc.pid)
            read_mcp.reap_read_mcp(proc.pid, grace_s=0.5)
            proc.wait(timeout=2)
            assert not _is_alive(proc.pid)
        finally:
            if _is_alive(proc.pid):  # pragma: no cover - safety net
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2)

    def test_already_dead_pid_is_a_silent_no_op(self) -> None:
        proc = _spawn_sleeper()
        proc.kill()
        proc.wait(timeout=2)
        assert not _is_alive(proc.pid)
        # A dead pid fails the real identity check too (ps -p exits
        # nonzero) — reap_read_mcp must still not raise.
        read_mcp.reap_read_mcp(proc.pid, grace_s=0.2)  # must not raise


# ── the dispatch call form: the kind of a path or ``t`` is what is judged ──


def _client_module() -> Any:
    """The in-container client, as a script would import it."""
    import types

    mod = types.ModuleType("precis_client_wire_test")
    exec(compile(read_mcp.CLIENT_SOURCE, "precis_client.py", "exec"), mod.__dict__)
    return mod


def _dispatch_refusal(tool: str, arguments: dict[str, Any]) -> str | None:
    """``kind_refusal`` for a call in the dispatch form, judged on the legacy
    twin the way ``server._kind_gated_dispatch`` does: the verb and kind come
    from ``route_call`` (the path kind for ``get``, ``t`` for ``search``)."""
    from precis.mcpd import wire

    routed = wire.route_call(tool, arguments)
    assert not isinstance(routed, wire.Refusal), routed
    verb, kind, _flat = routed
    return read_mcp.kind_refusal(verb, kind)


def _package_names() -> frozenset[str]:
    from precis.mcpd.host import build_dispatch

    return frozenset(build_dispatch().registry.names())


class TestKindRefusalOfADispatchCall:
    def test_every_allowlisted_kind_is_served_in_both_forms(self) -> None:
        for kind in read_mcp.READ_KIND_ALLOWLIST:
            assert read_mcp.kind_refusal("get", kind) is None
            assert _dispatch_refusal("get", {"path": f"{kind}/get", "id": "x"}) is None
            assert _dispatch_refusal("search", {"t": kind, "q": "x"}) is None
            assert _dispatch_refusal("get", {"path": f"{kind}/?"}) is None

    def test_every_other_package_is_refused_in_both_forms(self) -> None:
        refused = _package_names() - read_mcp.READ_KIND_ALLOWLIST
        assert {"paper", "web", "perplexity-research", "email", "chem"} <= refused
        for kind in sorted(refused):
            old = read_mcp.kind_refusal("get", kind)
            assert old is not None and "not served by the sandbox" in old
            new = _dispatch_refusal("get", {"path": f"{kind}/get", "id": "x"})
            assert new is not None, kind
            assert _dispatch_refusal("search", {"t": kind, "q": "x"}) is not None

    def test_the_allowlist_names_only_packages_the_host_serves(self) -> None:
        """A kind the allowlist lets through that no package carries would be
        dead text; a package is judged by its own name."""
        # pcb and se are served by their own packages: the allowlist may name them

    assert _package_names() | {"pcb", "se"} >= read_mcp.READ_KIND_ALLOWLIST

    @pytest.mark.parametrize(
        "t", [None, "*", "all", "any", "ALL", ",", "memory,paper", "memory, *"]
    )
    def test_a_search_that_names_no_single_allowed_kind_is_refused(
        self, t: str | None
    ) -> None:
        arguments: dict[str, Any] = {"q": "x"} if t is None else {"t": t, "q": "x"}
        assert _dispatch_refusal("search", arguments) is not None

    def test_an_empty_t_is_not_a_call_at_all(self) -> None:
        from precis.mcpd import wire

        for t in ("", "  "):
            assert isinstance(
                wire.route_call("search", {"t": t, "q": "x"}), wire.Refusal
            )

    def test_a_comma_list_splits_as_the_old_form_does(self) -> None:
        for t in ("memory,skill", "memory, skill", " memory ,skill ", "memory,"):
            old = read_mcp.kind_refusal("search", t)
            new = _dispatch_refusal("search", {"t": t, "q": "x"})
            assert old is None and new is None, t
        for t in ("memory,paper", "paper,memory", "memory,skill,web"):
            assert read_mcp.kind_refusal("search", t) is not None
            assert _dispatch_refusal("search", {"t": t, "q": "x"}) is not None

    def test_the_bridge_list_is_judged_on_the_path_kind_and_on_t(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.acting_user import BRIDGE_READ_KINDS_ENV

        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, "paper,skill")
        # the bridge list replaces the sandbox allowlist, both ways
        assert _dispatch_refusal("get", {"path": "paper/get", "id": "x"}) is None
        assert _dispatch_refusal("search", {"t": "paper,skill", "q": "x"}) is None
        assert _dispatch_refusal("get", {"path": "paper/?"}) is None
        for refused in (
            ("get", {"path": "memory/get", "id": "x"}),
            ("get", {"path": "python/get", "id": "x"}),
            ("search", {"t": "paper,job", "q": "x"}),
            ("search", {"t": "*", "q": "x"}),
            ("search", {"q": "x"}),
            ("get", {"path": "?"}),
        ):
            assert _dispatch_refusal(*refused) is not None, refused
        # an empty list serves nothing
        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, "")
        assert _dispatch_refusal("get", {"path": "skill/get", "id": "x"}) is not None

    def test_the_kind_gate_does_not_judge_a_write_verb(self) -> None:
        """``kind_refusal`` is the kind gate only: it lets a verb that is not a
        read through. The serve removes the write tools and
        ``_kind_gated_dispatch`` refuses a non-read verb before this is asked
        (tests/test_mcpd_scope_matrix.py)."""
        for verb in ("put", "edit", "delete", "tag", "link"):
            assert read_mcp.kind_refusal(verb, "paper") is None


READ_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("get", {"kind": "memory", "id": "me1"}),
    ("get", {"kind": "memory", "id": ["me1", "me2"], "view": "toc"}),
    ("get", {"kind": "datasheet", "id": "da1~7", "args": {"x": 1}}),
    ("get", {"kind": "paper", "id": None}),
    ("search", {"kind": "structure", "q": "perovskite"}),
    ("search", {"kind": " memory ", "q": "x", "args": {"offset": 3}}),
    ("search", {"q": "x"}),
    ("search", {"kind": None, "q": "x"}),
]

BAD_READ_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("get", {"id": "me1"}),
    ("get", {"kind": "", "id": "me1"}),
    ("get", {"kind": "memory/destroy", "id": "me1"}),
    ("get", {"kind": "a b", "id": "me1"}),
    ("get", {"kind": 7, "id": "me1"}),
    ("get", {"kind": "memory", "args": "x"}),
    ("get", {"kind": "memory", "path": "paper/get"}),
    ("get", {"kind": "memory", "calls": []}),
    ("get", {"kind": "memory", "id": "a", "args": {"id": "b"}}),
    ("search", {"kind": "memory", "q": "x", "t": "paper"}),
    ("search", {"kind": "memory", "args": {"t": "paper"}}),
    ("search", {"kind": "memory", "args": {"kind": "paper"}}),
    ("search", {"kind": 7, "q": "x"}),
    ("search", {"kind": "memory", "q": "x", "args": {"q": "y"}}),
]


class TestTheInContainerClientSpeaksTheWireForm:
    """``precis_client`` runs inside the untrusted container, so the server
    judges what it sends; but what it sends should be the reads
    ``wire.to_wire`` writes, or a script's read would be refused for being
    malformed."""

    @pytest.mark.parametrize(("verb", "arguments"), READ_CALLS)
    def test_a_read_is_what_to_wire_writes(
        self, verb: str, arguments: dict[str, Any]
    ) -> None:
        from precis.mcpd import wire

        client = _client_module()
        sent = client._wire_read(verb, dict(arguments))
        expected = wire.to_wire(verb, arguments)
        assert not isinstance(expected, wire.Refusal), expected
        assert expected[0] == verb
        assert sent == expected[1]

    @pytest.mark.parametrize(("verb", "arguments"), BAD_READ_CALLS)
    def test_what_to_wire_refuses_the_client_refuses(
        self, verb: str, arguments: dict[str, Any]
    ) -> None:
        from precis.mcpd import wire

        assert isinstance(wire.to_wire(verb, arguments), wire.Refusal)
        client = _client_module()
        with pytest.raises(RuntimeError):
            client._wire_read(verb, dict(arguments))

    @pytest.mark.parametrize("verb", ["put", "edit", "delete", "tag", "link", "create"])
    def test_the_client_has_no_write_tool(self, verb: str) -> None:
        client = _client_module()
        with pytest.raises(RuntimeError, match=f"Unknown tool: {verb}"):
            client._wire_read(verb, {"kind": "memory", "id": "me1"})

    def test_a_search_without_a_kind_carries_no_t_and_so_is_refused_by_the_gate(
        self,
    ) -> None:
        client = _client_module()
        sent = client._wire_read("search", {"q": "x"})
        assert "t" not in sent and "path" not in sent
        assert _dispatch_refusal("search", sent) is not None
