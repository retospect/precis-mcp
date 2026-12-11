"""Every host-side process that runs branch-tree code goes through ONE door (gr8888659).

``land_slice.run_gate_as`` is the seam a later land-run user or
socket-activated runner takes over (coordinator addendum 2). This file
fails when ``land_slice`` spawns a process anywhere else — every other spawn
site is listed below with the audit that it executes no branch-tree code —
and when the gate steps stop using the door. It also pins the door's own
refusals and main's harness honouring ``PRECIS_GATE_DOCKER_HOST``.

Scope: the AST scan covers ``land_slice`` and the one launcher it reaches
(``run_slice._launch``, only through ``land_slice._launch``, only through
the door). The modules it calls for git (``factory_git_mirror``,
``_slice_ws``) run git with hooks off or ``uv sync --no-install-project``
from the host checkout; they execute no branch code and are not scanned.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from precis.workers.job_types import land_slice

REPO = Path(__file__).resolve().parent.parent
SRC = Path(land_slice.__file__)

#: Spawn primitives: ``module.attr`` calls and the module's own launcher.
_SPAWN_ATTRS = {
    ("subprocess", "run"),
    ("subprocess", "Popen"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("subprocess", "getoutput"),
    ("subprocess", "getstatusoutput"),
    ("os", "system"),
    ("os", "popen"),
    ("_rs", "_launch"),
    ("_factory_git_mirror", "_run"),
}

#: The audited spawn sites outside the door: (function, primitive) -> count.
#: Each runs git with the lander's trusted flags, a process-table read, or
#: the drift helper ``git show``n from the verified mirror — never a file
#: from the branch's tree. A new entry needs the same audit.
_TRUSTED = {
    ("_git", "subprocess.run"): 1,  # git, hooks off, no system/global config
    ("_host_probe", "subprocess.Popen"): 2,  # git config; docker context, cwd /
    ("_land_host_lack", "subprocess.run"): 1,  # git var, cwd /
    ("_materialize_main_harness", "subprocess.run"): 1,  # git archive of the base
    ("_delete_remote_branch", "_factory_git_mirror._run"): 1,  # ops-gitdir git
    ("_push_branch", "_factory_git_mirror._run"): 1,  # ops-gitdir git
    ("_mirror_preflight_helper", "_factory_git_mirror._run"): 1,  # git show
    # the drift helper, ``git show``n from the verified mirror or origin/main
    # under scratch/ — never the tree's own copy (review blocker 8)
    ("_drift_preflight", "subprocess.run"): 1,
    ("_tree_doubt", "subprocess.run"): 1,  # ps
    ("_lock_holders", "subprocess.run"): 1,  # lsof
    ("_proc_cwd", "subprocess.run"): 1,  # lsof
    ("_is_zombie", "subprocess.run"): 1,  # ps
    ("_git_in_tree", "subprocess.run"): 1,  # ps
    ("_launch", "_rs._launch"): 1,  # the detached launcher; only the door calls it
}

#: The door itself: the only place the three primitives meet branch code.
_DOOR = {
    ("run_gate_as", "subprocess.run"): 1,
    ("run_gate_as", "subprocess.Popen"): 1,
    ("run_gate_as", "_launch"): 1,
}

#: The gate steps that must go through the door.
_GATE_STEPS = (
    "_collected_count",
    "_selector_stdout",
    "_land_tree_lack",
    "_run_scripts_test",
    "_launch_ship",
    "_launch_verify",
)


def _module() -> ast.Module:
    return ast.parse(SRC.read_text(encoding="utf-8"))


def _is_spawn(node: ast.AST) -> str | None:
    """The spawn primitive ``node`` names — a call OR any other reference
    (``f = subprocess.run``; a ``Name`` bound to the launcher) — else
    ``None``."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        pair = (node.value.id, node.attr)
        if pair in _SPAWN_ATTRS or (
            node.value.id == "os"
            and node.attr.startswith(("exec", "spawn", "posix_spawn", "fork"))
        ):
            return f"{node.value.id}.{node.attr}"
    if isinstance(node, ast.Name) and node.id == "_launch":
        return "_launch"
    return None


def _owner_map(mod: ast.Module) -> dict[int, str]:
    """``id(node)`` -> the qualified name of the def it sits in (methods as
    ``Class.method``), ``<module>`` for module-level code."""
    owner: dict[int, str] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = child.name if name == "<module>" else f"{name}.{child.name}"
            else:
                inner = name
            owner[id(child)] = inner
            visit(child, inner)

    visit(mod, "<module>")
    return owner


def _spawns(mod: ast.Module) -> Counter[tuple[str, str]]:
    owner = _owner_map(mod)
    found: Counter[tuple[str, str]] = Counter()
    for node in ast.walk(mod):
        prim = _is_spawn(node)
        if prim is None:
            continue
        where = owner.get(id(node), "<module>")
        if prim == "_launch" and where == "_launch":
            continue  # the def's own name, not a use
        found[(where, prim)] += 1
    return found


def test_land_slice_spawns_branch_code_only_through_run_gate_as() -> None:
    """Every reference to a spawn primitive anywhere in the module — module
    level, class bodies and methods included, a bare reference as much as a
    call — is the door or an audited trusted site."""
    assert dict(_spawns(_module())) == {**_TRUSTED, **_DOOR}


def test_no_spawn_primitive_is_imported_by_another_name() -> None:
    """An alias (``from subprocess import run``, ``import os as o``, the
    launcher's module under another name, a dynamic import) would hide a
    spawn from the scan above."""
    for node in ast.walk(_module()):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in (
                "subprocess",
                "os",
                "asyncio",
                "pty",
                "multiprocessing",
                "importlib",
            ), f"from {node.module} import … in land_slice"
            for alias in node.names:
                if alias.name == "run_slice":
                    assert alias.asname == "_rs", alias.asname
                if alias.name == "factory_git_mirror":
                    assert alias.asname == "_factory_git_mirror", alias.asname
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("subprocess", "os"):
                    assert alias.asname is None, f"import {alias.name} as …"
                assert alias.name not in (
                    "pty",
                    "multiprocessing",
                    "asyncio",
                    "importlib",
                )
        if isinstance(node, ast.Name) and node.id in ("__import__", "exec", "eval"):
            pytest.fail(f"{node.id} in land_slice")


def test_every_gate_step_uses_the_door() -> None:
    callers = _door_callers(_module())
    assert set(_GATE_STEPS) <= callers, set(_GATE_STEPS) - callers


def _calls(fn: ast.AST) -> list[tuple[int, str]]:
    return [
        (n.lineno, n.func.id)
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    ]


def _door_callers(mod: ast.Module) -> set[str]:
    """Every top-level function that reaches :func:`run_gate_as`, directly
    or through another such function (a fixpoint over the module)."""
    defs = {
        n.name: n
        for n in mod.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    reach = {"run_gate_as"}
    while True:
        more = {
            name
            for name, fn in defs.items()
            if name not in reach and any(c in reach for _, c in _calls(fn))
        }
        if not more:
            return reach - {"run_gate_as"}
        reach |= more


@pytest.mark.parametrize(
    ("func", "gate"),
    [("submit", "boundary_hits"), ("_launch_ship", "_harness_gate")],
)
def test_nothing_touches_the_branch_tree_before_the_refusal(
    func: str, gate: str
) -> None:
    """Review blockers 1 and 8: in ``submit`` and ``_launch_ship`` every call
    that reaches the door (runs anything from the tree) comes after the
    boundary refusal. A new call site above it fails here."""
    mod = _module()
    door = _door_callers(mod)
    [fn] = [n for n in mod.body if isinstance(n, ast.FunctionDef) and n.name == func]
    calls = _calls(fn)
    first_gate = min(line for line, name in calls if name == gate)
    early = sorted(
        (line, name) for line, name in calls if name in door and line < first_gate
    )
    assert early == [], f"{func} reaches the door before {gate}: {early}"


@pytest.fixture(autouse=True)
def _bound_tmp_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Round 6: the door launches only under a bound land environment;
    these tests drive it on ``tmp_path`` (never provisioned)."""
    monkeypatch.setitem(
        land_slice._LAND_ENVS,
        str(tmp_path),
        land_slice.land_envs_root() / f"probe-test-{tmp_path.name}",
    )


@pytest.mark.parametrize(
    "name",
    [
        "GH_TOKEN",
        "PRECIS_DATABASE_URL",
        "SSH_AUTH_SOCK",
        "ANTHROPIC_API_KEY",
        "XDG_CONFIG_HOME",
        "DOCKER_CONTEXT",
        "PRECIS_SHIP_TEST_GATE_CMD",
    ],
)
def test_the_door_refuses_a_credential_name(name: str, tmp_path: Path) -> None:
    env = {**land_slice.land_env(), name: "x"}
    with pytest.raises(RuntimeError, match=name):
        land_slice.run_gate_as("run", ["true"], cwd=tmp_path, env=env, timeout=5)


def test_the_door_passes_the_mirrors_url_rewrite(tmp_path: Path) -> None:
    """Command-scope git config (ship's url rewrite to the mirror) is not
    a credential though ``_KEY`` matches it."""
    env = {
        **land_slice.land_env(),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "url.x.insteadOf",
        "GIT_CONFIG_VALUE_0": "y",
    }
    land_slice.run_gate_as("run", ["true"], cwd=tmp_path, env=env, timeout=5)


@pytest.mark.parametrize("home", ["", "real", "real/", "passwd"])
def test_the_door_refuses_the_workers_own_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    """An empty HOME falls back to the passwd home; a trailing slash is the
    same directory; the passwd home is the worker's whatever HOME says."""
    import pwd

    monkeypatch.setenv("HOME", str(tmp_path))
    value = {
        "": "",
        "real": str(tmp_path),
        "real/": f"{tmp_path}/",
        "passwd": pwd.getpwuid(os.getuid()).pw_dir,
    }[home]
    env = {**land_slice.land_env(), "HOME": value}
    with pytest.raises(RuntimeError, match="HOME"):
        land_slice.run_gate_as("run", ["true"], cwd=tmp_path, env=env, timeout=5)


def test_a_door_run_needs_a_timeout(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="timeout"):
        land_slice.run_gate_as("run", ["true"], cwd=tmp_path, env=land_slice.land_env())


def test_the_door_runs_a_scrubbed_child(tmp_path: Path) -> None:
    cp = land_slice.run_gate_as(
        "run",
        ["/bin/sh", "-c", 'printf %s "$HOME"'],
        cwd=tmp_path,
        env=land_slice.land_env(),
        timeout=30,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert cp.stdout and cp.stdout != os.environ.get("HOME")


def test_land_env_names_the_gate_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///unit.sock")
    monkeypatch.delenv("PRECIS_GATE_DOCKER_HOST", raising=False)
    env = land_slice.land_env()
    assert env["PRECIS_GATE_DOCKER_HOST"] == env["DOCKER_HOST"] == "unix:///unit.sock"
    # set, the gate's daemon is every land child's (review should-fix 9)
    monkeypatch.setenv("PRECIS_GATE_DOCKER_HOST", "unix:///gate.sock")
    env = land_slice.land_env()
    assert env["PRECIS_GATE_DOCKER_HOST"] == env["DOCKER_HOST"] == "unix:///gate.sock"


# ── main's harness honours PRECIS_GATE_DOCKER_HOST ─────────────────

_LIBS = ("compose-project.sh", "docker-disk.sh", "gate-slot.sh", "lock-holder.sh")

#: A docker that records the daemon each call would reach.
_FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\t%s\n' "${DOCKER_HOST:-<unset>}" "${DOCKER_CONTEXT:-<unset>}" >> "$FAKE_DOCKER_HOSTS"
case "${1:-}" in
  run)
    printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
    printf 'overlay 209715200 1048576 104857600 1%% /\n'
    ;;
esac
exit 0
"""


def _stage(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    (tree / "scripts" / "lib").mkdir(parents=True)
    (tree / "docker" / "dev").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "test", tree / "scripts" / "test")
    for lib in _LIBS:
        shutil.copy2(REPO / "scripts" / "lib" / lib, tree / "scripts" / "lib" / lib)
    (tree / "docker" / "dev" / "compose.yaml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    (tree / "tests").mkdir()
    (tree / "tests" / "x.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "docker").write_text(_FAKE_DOCKER, encoding="utf-8")
    (fakebin / "docker").chmod(0o755)
    return tree


@pytest.mark.skipif(sys.platform == "win32", reason="bash script + fake docker")
@pytest.mark.parametrize(
    ("gate", "expected"),
    [("unix:///gate.sock", "unix:///gate.sock"), (None, "unix:///inherited.sock")],
)
def test_scripts_test_starts_the_gate_on_the_named_daemon(
    tmp_path: Path, gate: str | None, expected: str
) -> None:
    """Set, the gate's daemon replaces an inherited DOCKER_HOST and drops
    the context; unset, the inherited default stands (stated in the
    script)."""
    tree = _stage(tmp_path)
    hosts = tmp_path / "hosts.log"
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DOCKER_HOSTS": str(hosts),
        "TMPDIR": str(tmp_path),
        "DOCKER_HOST": "unix:///inherited.sock",
        "DOCKER_CONTEXT": "other",
    }
    for name in ("PRECIS_GATE_DOCKER_HOST", "PRECIS_COMPOSE", "PRECIS_TEST_PASSENV"):
        env.pop(name, None)
    if gate is not None:
        env["PRECIS_GATE_DOCKER_HOST"] = gate
    subprocess.run(
        ["bash", str(tree / "scripts" / "test"), "--fast", "-n0", "tests/x.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    calls = hosts.read_text(encoding="utf-8").splitlines()
    assert calls, "scripts/test made no docker call"
    for line in calls:
        host, context = line.split("\t")
        assert host == expected
        if gate is not None:
            assert context == "<unset>"


def test_ship_names_the_gate_daemon_before_any_docker_call() -> None:
    """ship's override sits in its prelude, ahead of every docker call."""
    text = (REPO / "scripts" / "ship").read_text(encoding="utf-8")
    knob = text.index('export DOCKER_HOST="$PRECIS_GATE_DOCKER_HOST"')
    first_docker = min(
        i for i in (text.find("docker compose"), text.find("docker run")) if i >= 0
    )
    assert knob < first_docker
