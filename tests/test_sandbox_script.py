"""sandbox_run ``mode:script`` — submit gate, argv, lock + wheel stage,
launch / poll / harvest on any exit.

Stub ``podman``, ``uv`` and ``pip`` binaries stand in for the host (no
real container, no network). The podman stub simulates the script
container: it reads ``/work/main.py`` and the read-only wheel mount,
"installs" numpy from a recorded wheel and prints its version, so the
end-to-end test runs ``print(numpy.__version__)`` without a container.
"""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import Any

import pytest

from precis.store import Store
from precis.store.types import Tag
from precis.workers.executors import _sandbox_script, claude_docker
from precis.workers.job_types import sandbox_run


@pytest.fixture(autouse=True)
def _gateway_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sandbox submit check fails closed without a configured gateway
    host (``cluster.gateway_host``); pin a made-up one."""
    monkeypatch.setenv("PRECIS_GATEWAY_HOST", "maple")


# ── stubs ──────────────────────────────────────────────────────────

_PODMAN_STUB = """#!/usr/bin/env python3
import glob, json, os, sys
d = os.environ["SANDBOX_STUB_DIR"]
args = sys.argv[1:]
cmd = args[0] if args else ""
def sf(name, ext="state"): return os.path.join(d, name + "." + ext)
if cmd == "run":
    name = args[args.index("--name") + 1]
    json.dump(args, open(sf(name, "argv.json"), "w"))
    if "--rm" in args:
        sys.exit(1)  # preserve the cold-install coverage in this stub
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    work = next(m.split(":")[0] for m in mounts if m.endswith(":/work"))
    wheels = next(m.split(":")[0] for m in mounts if ":/work/wheels" in m)
    code = open(os.path.join(work, "main.py")).read()
    found = glob.glob(os.path.join(wheels, "numpy-*.whl"))
    out, err = "", ""
    rc = int(os.environ.get("SCRIPT_STUB_EXIT", "0"))
    if "numpy.__version__" in code and found:
        version = os.path.basename(found[0]).split("-")[1]
        out = version + "\\n"
        with open(os.path.join(work, "out", "version.txt"), "w") as f:
            f.write(version)
    if rc:
        with open(os.path.join(work, "out", "partial.txt"), "w") as f:
            f.write("half done")
        err = "Traceback (most recent call last):\\nValueError: boom\\n"
    open(sf(name, "stdout"), "w").write(out)
    open(sf(name, "stderr"), "w").write(err)
    with open(sf(name), "w") as f:
        f.write("exited %d" % rc)
    print("ctr-" + name)
    sys.exit(0)
if cmd == "inspect":
    p = sf(args[-1])
    if not os.path.exists(p):
        sys.exit(1)
    sys.stdout.write(open(p).read().strip() + "\\n")
    sys.exit(0)
if cmd == "logs":
    name = args[-1]
    if os.path.exists(sf(name, "stdout")):
        sys.stdout.write(open(sf(name, "stdout")).read())
        sys.stderr.write(open(sf(name, "stderr")).read())
    sys.exit(0)
if cmd == "rm":
    p = sf(args[-1])
    if os.path.exists(p):
        os.remove(p)
    sys.exit(0)
sys.exit(0)
"""

_LOCK_TEXT = "numpy==2.1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n"

_UV_STUB = f"""#!/usr/bin/env python3
import json, os, sys
d = os.environ["SANDBOX_STUB_DIR"]
with open(os.path.join(d, "uv.calls"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
rc = int(os.environ.get("UV_STUB_EXIT", "0"))
if rc:
    sys.stderr.write("No solution found when resolving dependencies\\n")
    sys.exit(rc)
out = sys.argv[sys.argv.index("-o") + 1]
open(out, "w").write({_LOCK_TEXT!r})
"""

_PIP_STUB = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["SANDBOX_STUB_DIR"]
with open(os.path.join(d, "pip.calls"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
dest = sys.argv[sys.argv.index("-d") + 1]
open(os.path.join(dest, "numpy-2.1.0-cp312-cp312-manylinux_2_17_x86_64.whl"), "w").write("wheel")
"""

_LOCK_SHA = hashlib.sha256(_LOCK_TEXT.encode("utf-8")).hexdigest()


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def stubs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stub podman/uv/pip + the sandbox env; returns the stub state dir."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("SANDBOX_STUB_DIR", str(state))
    monkeypatch.setenv(
        "PRECIS_PODMAN_BIN", str(_write_exe(tmp_path / "podman", _PODMAN_STUB))
    )
    monkeypatch.setenv("PRECIS_SANDBOX_UV", str(_write_exe(tmp_path / "uv", _UV_STUB)))
    monkeypatch.setenv(
        "PRECIS_SANDBOX_PIP", str(_write_exe(tmp_path / "pip", _PIP_STUB))
    )
    monkeypatch.setenv("PRECIS_SANDBOX_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("PRECIS_SANDBOX_WHEEL_CACHE", str(tmp_path / "wheels"))
    monkeypatch.setenv("PRECIS_SANDBOX_HOSTS", "alder spruce")
    monkeypatch.setenv("PRECIS_NODE", "alder")
    # mode:script never needs the OAuth token.
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(claude_docker, "_reconciled", True)
    # The poll/reap path resolves its binary via the runtime detector;
    # point it at the stub too.
    monkeypatch.setattr(claude_docker, "_reap_bin", lambda: str(tmp_path / "podman"))
    return state


def _calls(state: Path, tool: str) -> list[list[str]]:
    p = state / f"{tool}.calls"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()]


def _script_params(**over: Any) -> dict[str, Any]:
    p: dict[str, Any] = {
        "mode": "script",
        "code": "import numpy\nprint(numpy.__version__)\n",
        "deps": ["numpy>=2"],
        "target_node": "alder",
        "resources": {"wall_seconds": 600},
    }
    p.update(over)
    return p


# ── submit gate (no DB) ────────────────────────────────────────────


class TestScriptSubmit:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRECIS_SANDBOX_HOSTS", "alder spruce")
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    def test_valid_passes_without_oauth_token(self) -> None:
        assert sandbox_run.validate_submit(None, params=_script_params()) is None

    def test_no_deps_passes(self) -> None:
        params = _script_params()
        del params["deps"]
        assert sandbox_run.validate_submit(None, params=params) is None

    def test_rejects_missing_code(self) -> None:
        params = _script_params()
        del params["code"]
        err = sandbox_run.validate_submit(None, params=params)
        assert err is not None and "next:" in err and "code" in err

    def test_rejects_code_and_code_ref(self) -> None:
        err = sandbox_run.validate_submit(
            None, params=_script_params(code_ref="md:script")
        )
        assert err is not None and "exactly one" in err

    def test_code_ref_alone_passes_the_shape_gate(self) -> None:
        # Resolution needs the store (script_refs_rejection); with None
        # only the shape is checked.
        params = _script_params(code_ref="markdown:notes--fit")
        del params["code"]
        assert sandbox_run.validate_submit(None, params=params) is None

    def test_rejects_block_or_entry_without_code_ref(self) -> None:
        for extra in ({"block": 1}, {"entry": "run.py"}):
            err = sandbox_run.validate_submit(None, params=_script_params(**extra))
            assert err is not None and "code_ref" in err and "next:" in err

    @pytest.mark.parametrize("block", [0, -1, True, "1"])
    def test_rejects_bad_block(self, block: Any) -> None:
        params = _script_params(code_ref="markdown:notes--fit", block=block)
        del params["code"]
        err = sandbox_run.validate_submit(None, params=params)
        assert err is not None and "args={'block'" in err

    @pytest.mark.parametrize(
        "entry",
        ["../x.py", "/abs.py", "run.sh", "a b.py", "-x.py", "a;rm.py", "a/../b.py"],
    )
    def test_rejects_bad_entry(self, entry: str) -> None:
        params = _script_params(code_ref="fo12", entry=entry)
        del params["code"]
        err = sandbox_run.validate_submit(None, params=params)
        assert err is not None and "args={'entry'" in err, entry

    def test_rejects_empty_code(self) -> None:
        err = sandbox_run.validate_submit(None, params=_script_params(code="  \n"))
        assert err is not None and "params.code" in err

    def test_rejects_oversize_code(self) -> None:
        big = "x = 1\n" * (sandbox_run.MAX_SCRIPT_BYTES // 6 + 1)
        err = sandbox_run.validate_submit(None, params=_script_params(code=big))
        assert err is not None and "cap" in err and "next:" in err

    def test_inputs_pass_the_shape_gate(self) -> None:
        assert (
            sandbox_run.validate_submit(
                None, params=_script_params(inputs=["structure:7", "md12"])
            )
            is None
        )

    @pytest.mark.parametrize(
        "inputs",
        [
            "structure:7",
            [7],
            ["structure:7", "structure:7"],
            ["markdown:notes~intro"],
            [""],
            [f"structure:{i}" for i in range(33)],
        ],
    )
    def test_rejects_bad_inputs(self, inputs: Any) -> None:
        err = sandbox_run.validate_submit(None, params=_script_params(inputs=inputs))
        assert err is not None and "inputs" in err and "next:" in err, inputs

    def test_precis_access_read_passes_with_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_SANDBOX_READ_MCP", "1")
        assert (
            sandbox_run.validate_submit(
                None, params=_script_params(precis_access="read")
            )
            is None
        )

    def test_precis_access_read_still_needs_the_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("PRECIS_SANDBOX_READ_MCP", raising=False)
        err = sandbox_run.validate_submit(
            None, params=_script_params(precis_access="read")
        )
        assert err is not None and "PRECIS_SANDBOX_READ_MCP" in err

    def test_rejects_secrets(self) -> None:
        err = sandbox_run.validate_submit(
            None, params=_script_params(secrets=["OPENAI_KEY"])
        )
        assert err is not None and "secrets" in err

    @pytest.mark.parametrize(
        "dep",
        [
            "git+https://github.com/numpy/numpy",
            "numpy @ https://example.org/numpy.whl",
            "numpy@git+https://example.org/numpy",
            "file:./local",
            "./local",
            "/abs/path/pkg",
            "-e .",
            "--index-url https://evil.example/simple",
            "-r other.txt",
            "numpy\nrequests",
            "",
        ],
    )
    def test_rejects_non_pypi_requirement(self, dep: str) -> None:
        err = sandbox_run.validate_submit(None, params=_script_params(deps=[dep]))
        assert err is not None and "PyPI" in err and "next:" in err, dep

    @pytest.mark.parametrize(
        "dep",
        [
            "numpy",
            "numpy>=2",
            "scipy~=1.14",
            "requests[socks]==2.32.3",
            "matplotlib>=3.8,<4",
            'tomli; python_version < "3.11"',
            "pre-release==1.0rc1",
        ],
    )
    def test_accepts_pypi_requirement(self, dep: str) -> None:
        assert (
            sandbox_run.validate_submit(None, params=_script_params(deps=[dep])) is None
        )

    def test_rejects_deps_not_a_list_of_strings(self) -> None:
        err = sandbox_run.validate_submit(None, params=_script_params(deps=[1]))
        assert err is not None and "deps" in err

    def test_rejects_too_many_deps(self) -> None:
        deps = [f"pkg{i}" for i in range(sandbox_run.MAX_SCRIPT_DEPS + 1)]
        err = sandbox_run.validate_submit(None, params=_script_params(deps=deps))
        assert err is not None and "cap" in err


# ── argv (pure) ────────────────────────────────────────────────────


def test_build_script_argv_invariants() -> None:
    argv = claude_docker.build_script_argv(
        podman_bin="podman",
        job_id=42,
        image="code-task:abc",
        work_dir="/tmp/precis-sandbox/sandbox-42",
        wheels_dir="/tmp/precis-sandbox/wheels/abc",
        memory="8g",
        cpus="2",
        pids_limit=512,
    )
    joined = " ".join(argv)
    assert argv[argv.index("--name") + 1] == "sandbox-42"
    assert "-d" in argv
    assert argv[argv.index("--network") + 1] == "none"
    assert argv.count("--network") == 1
    assert "--env" not in argv
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in joined
    assert "ANTHROPIC_API_KEY" not in joined
    assert "--device" not in argv
    assert "--memory" in argv and "--cpus" in argv and "--pids-limit" in argv
    assert "/tmp/precis-sandbox/wheels/abc:/work/wheels:ro" in argv
    assert argv[argv.index("--") + 1] == "code-task:abc"
    # The explicit in-container command, never the image CMD.
    assert argv[-3:] == ["sh", "-c", claude_docker.SCRIPT_SHELL_CMD]
    assert "--offline --no-index --find-links /work/wheels" in argv[-1]
    assert argv[-1].endswith("/tmp/v/bin/python /work/main.py")
    # No inputs / read MCP: no extra mounts.
    assert not any(":/work/in" in a or ":/work/mcp" in a for a in argv)


def test_build_script_argv_mounts_inputs_and_socket_read_only() -> None:
    argv = claude_docker.build_script_argv(
        podman_bin="podman",
        job_id=42,
        image="code-task:abc",
        work_dir="/tmp/precis-sandbox/sandbox-42",
        wheels_dir="/tmp/precis-sandbox/wheels/abc",
        memory="8g",
        cpus="2",
        pids_limit=512,
        entry="code/pkg/run.py",
        inputs_dir="/tmp/precis-sandbox/sandbox-42-in",
        mcp_dir="/tmp/precis-sandbox/sandbox-42-mcp",
    )
    assert "/tmp/precis-sandbox/sandbox-42-in:/work/in:ro" in argv
    assert "/tmp/precis-sandbox/sandbox-42-mcp:/work/mcp:ro" in argv
    # The socket is a bind mount, never a network route.
    assert argv[argv.index("--network") + 1] == "none"
    assert argv.count("--network") == 1
    assert "--env" not in argv
    assert argv[argv.index("--") + 1] == "code-task:abc"
    assert argv[-1].endswith("PYTHONPATH=/work /tmp/v/bin/python /work/code/pkg/run.py")


# ── lock + wheel stage (no DB) ─────────────────────────────────────


def test_stage_deps_locks_with_hashes_and_downloads_binary_only(
    stubs: Path, tmp_path: Path
) -> None:
    staged = _sandbox_script.stage_deps(["numpy>=2"], cache_root=tmp_path / "cache")
    assert staged.lock_text == _LOCK_TEXT
    assert staged.lock_sha == _LOCK_SHA
    assert staged.wheels_dir == tmp_path / "cache" / _LOCK_SHA
    assert not staged.reused
    assert list(staged.wheels_dir.glob("numpy-2.1.0-*.whl"))
    assert not (staged.wheels_dir / "lock.txt").exists()

    (uv_argv,) = _calls(stubs, "uv")
    assert uv_argv[:2] == ["pip", "compile"]
    assert "--generate-hashes" in uv_argv and "--no-config" in uv_argv
    # No sdist build for metadata: that would run a package's build
    # backend on the executor host, outside the container.
    assert "--no-build" in uv_argv
    assert uv_argv[uv_argv.index("--python-version") + 1] == "3.12"
    assert uv_argv[uv_argv.index("--default-index") + 1] == "https://pypi.org/simple"

    (pip_argv,) = _calls(stubs, "pip")
    assert pip_argv[0] == "download"
    assert "--only-binary=:all:" in pip_argv and "--no-deps" in pip_argv
    assert pip_argv[pip_argv.index("--index-url") + 1] == "https://pypi.org/simple"


def test_stage_deps_reuses_a_complete_wheel_dir(stubs: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _sandbox_script.stage_deps(["numpy>=2"], cache_root=cache)
    again = _sandbox_script.stage_deps(["numpy>=2"], cache_root=cache)
    assert again.reused
    assert len(_calls(stubs, "pip")) == 1  # no second download


def test_stage_deps_without_deps_runs_nothing(stubs: Path, tmp_path: Path) -> None:
    staged = _sandbox_script.stage_deps([], cache_root=tmp_path / "cache")
    assert staged.lock_text == ""
    assert staged.wheels_dir.is_dir()
    assert _calls(stubs, "uv") == [] and _calls(stubs, "pip") == []


def test_stage_deps_lock_failure_raises(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_STUB_EXIT", "1")
    with pytest.raises(_sandbox_script.ScriptStageError, match="No solution found"):
        _sandbox_script.stage_deps(["numpy>=2"], cache_root=tmp_path / "cache")


def test_stage_deps_missing_pip_names_the_override(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SANDBOX_PIP", str(tmp_path / "no-such-pip"))
    cache = tmp_path / "cache"
    with pytest.raises(_sandbox_script.ScriptStageError, match="PRECIS_SANDBOX_PIP"):
        _sandbox_script.stage_deps(["numpy>=2"], cache_root=cache)
    # A failed download never leaves a trusted wheel dir behind.
    assert not (cache / _LOCK_SHA).exists()


def test_lock_packages_counts_pins_not_hash_lines() -> None:
    lock = "# comment\n" + _LOCK_TEXT + "scipy==1.14.1 \\\n    --hash=sha256:bb\n"
    assert _sandbox_script.lock_packages(lock) == ["numpy==2.1.0", "scipy==1.14.1"]


def test_caps_default_to_50_packages_and_500_mb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_SANDBOX_MAX_PACKAGES", raising=False)
    monkeypatch.delenv("PRECIS_SANDBOX_MAX_WHEEL_MB", raising=False)
    assert _sandbox_script.max_packages() == 50
    assert _sandbox_script.max_wheel_bytes() == 500_000_000


def test_stage_deps_refuses_a_lock_over_the_package_cap(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_sandbox_script, "max_packages", lambda: 0)
    with pytest.raises(_sandbox_script.ScriptStageError, match=r"1 packages \(cap 0"):
        _sandbox_script.stage_deps(["numpy>=2"], cache_root=tmp_path / "cache")
    assert _calls(stubs, "pip") == []  # refused before any download


def test_stage_deps_refuses_wheels_over_the_size_cap(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_sandbox_script, "max_wheel_bytes", lambda: 1)
    cache = tmp_path / "cache"
    with pytest.raises(
        _sandbox_script.ScriptStageError, match="PRECIS_SANDBOX_MAX_WHEEL_MB"
    ):
        _sandbox_script.stage_deps(["numpy>=2"], cache_root=cache)
    # The oversize download is discarded, never left as a trusted wheel dir.
    assert not (cache / _LOCK_SHA).exists()
    assert list(cache.iterdir()) == []


# ── launch / poll / harvest (DB) ───────────────────────────────────


@pytest.fixture
def script_env(stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    precis_root = tmp_path / "PRECIS_ROOT"
    precis_root.mkdir()
    monkeypatch.setenv("PRECIS_ROOT", str(precis_root))
    monkeypatch.setenv("PRECIS_SANDBOX_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    return stubs


def _record_wheel_dir(tmp_path: Path) -> Path:
    """A wheel cache entry as a previous job would have left it."""
    wheels = tmp_path / "wheels" / _LOCK_SHA
    wheels.mkdir(parents=True)
    (wheels / "numpy-2.1.0-cp312-cp312-manylinux_2_17_x86_64.whl").write_text(
        "wheel", encoding="utf-8"
    )
    (wheels / ".complete").write_text(_LOCK_SHA + "\n", encoding="utf-8")
    return wheels


def _mk_queued_job(store: Store, params: dict[str, Any]) -> int:
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="sandbox_run script job",
        meta={"executor": "claude_docker", "job_type": "sandbox_run", "params": params},
    )
    store.add_tag(ref.id, Tag.parse_strict("STATUS:queued"), set_by="agent")
    return int(ref.id)


def _status(store: Store, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
            (ref_id,),
        ).fetchone()
    return row[0] if row else None


def _meta(store: Store, ref_id: int) -> dict[str, Any]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None
    return dict(row[0] or {})


def _events(store: Store, ref_id: int) -> list[str]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'job_event' "
            "ORDER BY ord",
            (ref_id,),
        ).fetchall()
    return [r[0] for r in rows]


def _harvested_files(store: Store, folder_id: int) -> set[str]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT meta->>'harvest_orig_path' FROM refs WHERE parent_id = %s",
            (folder_id,),
        ).fetchall()
    return {r[0] for r in rows}


def _launch_via_stage(store: Store, jid: int) -> None:
    """Drive a deps job to its launch: the run job mints a stage job and
    requeues; the next pass claims the stage (a thread); once it finished
    the run job's re-check lease is expired and the third pass launches."""
    claude_docker.run_claude_docker_pass(store, limit=4)  # mint + requeue
    claude_docker.run_claude_docker_pass(store, limit=4)  # stage job claimed
    claude_docker.join_stage_threads()
    _expire_lease(store, jid)
    claude_docker.run_claude_docker_pass(store, limit=4)  # launch or fail


def _expire_lease(store: Store, ref_id: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || jsonb_build_object("
            "'lease_until', (now() - interval '1 second')::text) WHERE ref_id = %s",
            (ref_id,),
        )
        conn.commit()


def _stage_ids(store: Store) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'job' "
            "AND meta->>'idem_key' LIKE 'sandbox_stage:%' ORDER BY ref_id"
        ).fetchall()
    return [int(r[0]) for r in rows]


@pytest.mark.db
def test_script_end_to_end_prints_numpy_version_from_recorded_wheels(
    store: Store, script_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The operator-pinned network must not leak into mode:script.
    monkeypatch.setenv("PRECIS_SANDBOX_NETWORK", "bridge")
    _record_wheel_dir(tmp_path)
    jid = _mk_queued_job(store, _script_params())

    _launch_via_stage(store, jid)
    assert _status(store, jid) == "running"
    meta = _meta(store, jid)
    assert meta["deps_lock_sha"] == _LOCK_SHA
    assert _calls(script_env, "pip") == []  # recorded wheel dir reused

    argv = json.loads(
        (script_env / f"sandbox-{jid}.argv.json").read_text(encoding="utf-8")
    )
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[-3:] == ["sh", "-c", claude_docker.SCRIPT_SHELL_CMD]
    # The run job mounts the wheel dir its stage job recorded.
    (stage_id,) = _stage_ids(store)
    staged = _meta(store, stage_id)["stage"]
    assert staged["wheels_dir"] == str(tmp_path / "wheels" / _LOCK_SHA)
    assert f"{staged['wheels_dir']}:/work/wheels" in " ".join(argv)
    work = tmp_path / "work" / f"sandbox-{jid}"
    assert (work / "main.py").read_text(encoding="utf-8") == _script_params()["code"]
    assert (work / "lock.txt").read_text(encoding="utf-8") == _LOCK_TEXT
    assert not (work / "PROMPT.md").exists()

    claude_docker.run_claude_docker_pass(store, limit=4)  # poll → harvest → reap
    assert _status(store, jid) == "succeeded"
    meta = _meta(store, jid)
    assert meta["exit_code"] == 0
    assert "version.txt" in _harvested_files(store, meta["harvest_folder_id"])
    stdout_events = [e for e in _events(store, jid) if e.startswith("script stdout")]
    assert stdout_events and "2.1.0" in stdout_events[0]
    assert not work.exists()


@pytest.mark.db
def test_script_nonzero_exit_still_harvests_out(
    store: Store, script_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCRIPT_STUB_EXIT", "1")
    _record_wheel_dir(tmp_path)
    jid = _mk_queued_job(store, _script_params())
    _launch_via_stage(store, jid)
    claude_docker.run_claude_docker_pass(store, limit=4)

    assert _status(store, jid) == "failed"
    meta = _meta(store, jid)
    assert meta["exit_code"] == 1
    assert "partial.txt" in _harvested_files(store, meta["harvest_folder_id"])
    stderr_events = [e for e in _events(store, jid) if e.startswith("script stderr")]
    assert stderr_events and "ValueError: boom" in stderr_events[0]


@pytest.mark.db
def test_script_lock_failure_fails_job_without_container(
    store: Store, script_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_STUB_EXIT", "1")
    jid = _mk_queued_job(store, _script_params())
    _launch_via_stage(store, jid)

    assert _status(store, jid) == "failed"
    assert "container" not in _meta(store, jid)
    assert any("uv pip compile" in e for e in _events(store, jid))
    (stage_id,) = _stage_ids(store)
    assert _status(store, stage_id) == "failed"


@pytest.mark.db
def test_script_launch_refuses_code_ref_at_launch_time(
    store: Store, script_env: Path
) -> None:
    """A dispatch-minted job skips the put-time gate; launch re-checks."""
    params = _script_params(code_ref="md:script")
    del params["code"]
    jid = _mk_queued_job(store, params)
    claude_docker.run_claude_docker_pass(store, limit=4)
    assert _status(store, jid) == "failed"
    assert "container" not in _meta(store, jid)
    assert _calls(script_env, "uv") == []


@pytest.mark.db
def test_put_time_gate_for_script(hub: Any, store: Store, script_env: Path) -> None:
    from precis.errors import BadInput
    from precis.handlers.job import JobHandler

    parent = store.insert_ref(kind="todo", slug=None, title="owner", meta={})
    handler = JobHandler(hub=hub)
    assert handler.put(
        job_type="sandbox_run", parent_id=parent.id, params=_script_params()
    )
    with pytest.raises(BadInput, match="PyPI"):
        handler.put(
            job_type="sandbox_run",
            parent_id=parent.id,
            params=_script_params(deps=["git+https://github.com/numpy/numpy"]),
        )


# ── async dependency staging (gr496426) ────────────────────────────


@pytest.mark.db
def test_stage_mode_is_not_submittable() -> None:
    reason = sandbox_run.semantic_rejection(_script_params(mode="stage"))
    assert reason is not None and "stage" in reason


@pytest.mark.db
def test_one_stage_job_serves_concurrent_requests_for_one_dep_set(
    store: Store, script_env: Path, tmp_path: Path
) -> None:
    first = _mk_queued_job(store, _script_params())
    second = _mk_queued_job(store, _script_params(deps=["numpy>=2", "numpy>=2"]))
    claude_docker.run_claude_docker_pass(store, limit=4)  # both mint-or-reuse
    assert len(_stage_ids(store)) == 1
    claude_docker.run_claude_docker_pass(store, limit=4)  # stage runs
    claude_docker.join_stage_threads()
    for jid in (first, second):
        _expire_lease(store, jid)
    claude_docker.run_claude_docker_pass(store, limit=4)

    assert len(_stage_ids(store)) == 1
    assert len(_calls(script_env, "uv")) == 1  # one lock for both
    assert len(_calls(script_env, "pip")) == 1  # one download for both
    assert _status(store, first) == "running"
    assert _status(store, second) == "running"
    (stage_id,) = _stage_ids(store)
    assert _meta(store, first)["stage_job"] == stage_id
    assert _meta(store, second)["deps_lock_sha"] == _LOCK_SHA


@pytest.mark.db
def test_run_job_requeues_not_blocks_while_staging(
    store: Store, script_env: Path
) -> None:
    jid = _mk_queued_job(store, _script_params())
    claude_docker.run_claude_docker_pass(store, limit=4)

    assert _status(store, jid) == "queued"
    assert "container" not in _meta(store, jid)
    assert any("dependency stage job" in e for e in _events(store, jid))
    # Not claimable again before its re-check lease lapses.
    claude_docker.run_claude_docker_pass(store, limit=4)
    assert _status(store, jid) == "queued"


@pytest.mark.db
def test_stage_lease_expiry_reclaims_and_retries(
    store: Store, script_env: Path
) -> None:
    from precis.workers.executors import _sandbox_stage

    state = _sandbox_stage.find_or_mint(store, "alder", ["numpy>=2"])
    # A worker claimed it, then died: running, lease in the past.
    store.add_tag(state.ref_id, Tag.parse_strict("STATUS:running"), set_by="agent")
    _expire_lease(store, state.ref_id)

    claude_docker.run_claude_docker_pass(store, limit=4)
    claude_docker.join_stage_threads()

    assert _status(store, state.ref_id) == "succeeded"
    meta = _meta(store, state.ref_id)
    assert meta["attempts"] == 1  # the expiry reclaim counted as an attempt
    assert meta["stage"]["lock_sha"] == _LOCK_SHA


@pytest.mark.db
def test_running_stage_holds_slot_and_heartbeats_its_lease(
    store: Store, script_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from precis.workers.executors import _sandbox_stage

    release = threading.Event()
    entered_build = threading.Event()
    real_run = claude_docker.subprocess.run

    def hold_venv_build(argv: list[str], **kwargs: Any) -> Any:
        if argv[1:3] == ["run", "--rm"]:
            entered_build.set()
            assert release.wait(30)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(claude_docker.subprocess, "run", hold_venv_build)
    monkeypatch.setenv("PRECIS_SANDBOX_CONCURRENCY", "1")
    monkeypatch.setenv("PRECIS_SANDBOX_MEMORY_RESERVE", "8g")
    monkeypatch.setenv("PRECIS_SANDBOX_MEMORY", "12g")
    state = _sandbox_stage.find_or_mint(store, "alder", ["numpy>=2"])
    claude_docker.run_claude_docker_pass(store, limit=4)
    try:
        assert entered_build.wait(5)
        first = _meta(store, state.ref_id)["lease_until"]
        assert _status(store, state.ref_id) == "running"
        jid = _mk_queued_job(store, _script_params(deps=[]))

        assert claude_docker.run_claude_docker_pass(store, limit=4)["claimed"] == 0
        assert _status(store, jid) == "queued"
        assert _meta(store, state.ref_id)["lease_until"] > first
    finally:
        release.set()
        claude_docker.join_stage_threads()

    assert _status(store, state.ref_id) == "succeeded"
    (stage_argv,) = script_env.glob("sandbox-stage-*.argv.json")
    argv = json.loads(stage_argv.read_text(encoding="utf-8"))
    assert argv[argv.index("--memory") + 1] == "8192m"
    assert argv[argv.index("--memory-swap") + 1] == "8192m"
    assert claude_docker.run_claude_docker_pass(store, limit=4)["claimed"] == 1
    assert _status(store, jid) == "running"


@pytest.mark.db
def test_wall_seconds_starts_at_launch_not_at_first_claim(
    store: Store, script_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    clock = [1_000_000.0]
    monkeypatch.setattr(
        claude_docker, "time", types.SimpleNamespace(time=lambda: clock[0])
    )
    _record_wheel_dir(tmp_path)
    jid = _mk_queued_job(store, _script_params())  # wall_seconds 600
    claude_docker.run_claude_docker_pass(store, limit=4)  # first claim: staging starts
    claude_docker.run_claude_docker_pass(store, limit=4)
    claude_docker.join_stage_threads()
    clock[0] += 5_000  # staging took far longer than the script's wall
    _expire_lease(store, jid)
    claude_docker.run_claude_docker_pass(store, limit=4)

    assert _status(store, jid) == "running"
    assert _meta(store, jid)["deadline"] == 1_005_600.0


@pytest.mark.db
def test_failed_stage_fails_waiting_job_and_next_request_restages(
    store: Store, script_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_STUB_EXIT", "1")
    jid = _mk_queued_job(store, _script_params())
    _launch_via_stage(store, jid)
    assert _status(store, jid) == "failed"
    (failed_stage,) = _stage_ids(store)

    monkeypatch.delenv("UV_STUB_EXIT")
    again = _mk_queued_job(store, _script_params())
    _launch_via_stage(store, again)
    assert _status(store, again) == "running"
    assert len(_stage_ids(store)) == 2
    assert _status(store, failed_stage) == "failed"


def test_concurrent_stages_of_one_lock_fill_the_wheel_dir_once(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two dep sets resolving to one lock stage at once: both download into
    private temp dirs, one renames into place, the other reuses it."""
    import threading

    barrier = threading.Barrier(2, timeout=30)
    real = _sandbox_script.download_wheels

    def meet_then_download(lock_text: str, dest: Path) -> None:
        real(lock_text, dest)
        barrier.wait()  # both finished downloading before either renames

    monkeypatch.setattr(_sandbox_script, "download_wheels", meet_then_download)
    results: list[Any] = []

    def stage(deps: list[str]) -> None:
        results.append(_sandbox_script.stage_deps(deps, cache_root=tmp_path / "wheels"))

    threads = [
        threading.Thread(target=stage, args=(d,)) for d in (["numpy>=2"], ["numpy"])
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert sorted(r.reused for r in results) == [False, True]
    assert {r.lock_sha for r in results} == {_LOCK_SHA}
    final = tmp_path / "wheels" / _LOCK_SHA
    assert (final / ".complete").exists()
    assert len(list(final.glob("*.whl"))) == 1
    assert [p.name for p in (tmp_path / "wheels").iterdir()] == [_LOCK_SHA]


def test_stage_that_loses_the_rename_race_reports_reused(
    stubs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stage whose exists() check saw no wheel dir, then lost the rename to a
    concurrent winner, reuses the winner's dir (deterministic interleaving)."""
    cache = tmp_path / "wheels"
    real_rename = Path.rename
    state = {"winner_done": False}

    def rename_after_winner(self: Path, target: Any) -> Any:
        if not state["winner_done"]:
            state["winner_done"] = True
            winner = _sandbox_script.stage_deps(["numpy"], cache_root=cache)
            assert winner.reused is False
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename_after_winner)
    loser = _sandbox_script.stage_deps(["numpy>=2"], cache_root=cache)

    assert loser.reused is True
    assert (cache / _LOCK_SHA / ".complete").exists()
    assert [p.name for p in cache.iterdir()] == [_LOCK_SHA]
