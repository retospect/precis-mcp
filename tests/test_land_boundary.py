"""The landing boundary (gr8888659): main's harness, an unchangeable tree, a scrubbed env.

The factory lander refuses a diff that touches the landing harness
(``scripts/``, ``docker/dev/``, any compose file) before any step executes
branch code, and pins the tree's harness to its committed bytes before each
step that runs it (:func:`land_slice._pin_harness`); it refuses to run
anything from a tree the test step changed (:func:`land_slice._tree_drift`);
and every land child gets an empty home and no credential the lander's user
holds (:func:`land_slice.land_env`). The submit-level tests reuse
``tests/test_land_slice.py``'s seams; the pin, drift and credential tests
run real git in a throwaway repository.
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from precis.workers.job_types import land_slice
from tests.test_land_slice import (  # noqa: F401 — ``seams`` is a fixture
    FULL_SHA,
    _Ctx,
    _fake_test_launch,
    _PassProc,
    _stand_tests,
    _Store,
    _submit,
    seams,
)

#: The real test-step launcher, captured before ``seams`` replaces it.
_REAL_RUN_SCRIPTS_TEST = land_slice._run_scripts_test

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX shell scripts and git hooks"
)

# ── the harness rule: refused before anything runs ─────────────────


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("scripts/test", True),
        ("scripts/lib/compose-project.sh", True),
        ("scripts/impacted-tests", True),
        ("Scripts/Lib/x.sh", True),  # the slice hosts fold case
        ("scripts", True),  # the directory replaced (a symlink in its place)
        ("docker", True),
        ("docker/dev/compose.yaml", True),
        ("docker/dev/Dockerfile.extra", True),
        ("deploy/x/docker-compose.yml", True),
        ("compose.override.yaml", True),
        # addendum 1: the widened list
        ("docker/Dockerfile", True),
        ("tests/conftest.py", True),
        ("tests/precis_web/conftest.py", True),
        ("pyproject.toml", True),
        ("uv.lock", True),
        ("Makefile", True),
        (".envrc", True),
        (".pre-commit-config.yaml", True),
        (".python-version", True),
        # round 6/7: every tracked file that configures a host-run tool
        (".python-versions", True),
        ("uv.toml", True),
        ("sub/uv.toml", True),
        ("tailwind.config.js", True),
        ("pytest.ini", True),
        (".pytest.ini", True),
        ("pytest.toml", True),
        ("tests/.pytest.toml", True),
        ("ruff.toml", True),
        ("src/.ruff.toml", True),
        ("mypy.ini", True),
        (".mypy.ini", True),
        ("setup.cfg", True),
        ("tests/tox.ini", True),
        (".gitattributes", True),
        ("src/.gitattributes", True),
        (".squawk.toml", True),
        (".coveragerc", True),
        (".npmrc", True),
        ("package.json", True),
        ("web/package-lock.json", True),
        ("node_modules/.bin/tailwindcss", True),
        ("postcss.config.cjs", True),
        (".postcssrc.json", True),
        # round 7a-2 H4: the land's git hardening list is the harness
        ("src/precis/data/land-git-config.txt", True),
        ("docs/ruff.md", False),
        ("src/precis/package_index.py", False),
        (".github/workflows/check.yml", True),
        ("src/precis/data/land-boundary.ere", True),
        ("src/precis/scripts.py", False),
        ("src/precis/pyproject_reader.py", False),
        ("tests/test_scripts_test_env.py", False),
        ("docs/compose.md", False),
    ],
)
def test_harness_hits_names_the_landing_harness(path: str, expected: bool) -> None:
    assert (land_slice.boundary_hits([path]) == [path]) is expected


@pytest.mark.parametrize(
    "path",
    [
        # also a deny path: refused by the deny gate, before anything runs
        "scripts/test",
        # not on the deny list: refused by the harness rule
        "scripts/impacted-tests",
        "docker/dev/compose.yaml",
        "deploy/stack/docker-compose.yml",
        # addendum 1: a conftest or the project env, outside a verified pin bump
        "tests/conftest.py",
        "pyproject.toml",
    ],
)
def test_submit_refuses_a_harness_diff_before_any_branch_code_runs(
    seams: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A branch with a modified ``scripts/test`` (or any harness path) is
    refused before the test step, the checked lane's selector and ship —
    the three steps that would run the tree's harness."""
    spot_calls: list[Path] = []

    def spot(tree: Path) -> bool:
        spot_calls.append(tree)
        return True

    monkeypatch.setattr(land_slice, "spot_selection", spot)
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _stand_tests(seams, "tests/test_a.py")
    seams["changed_paths"] = ["src/precis/x.py", "tests/test_a.py", path]
    ctx, handle = _submit(store, seams)
    assert handle is None and ctx.status == "failed"
    failure = ctx.failure or ""
    assert "landing harness" in failure or "deny path" in failure, failure
    assert seams["test_runs"] == [], "the test step ran branch code"
    assert spot_calls == [], "the selector ran branch code"
    assert seams["launch"] == [], "ship ran"
    assert path in ctx.meta_set[land_slice._rs.HUMAN_ONLY_KEY]


def test_relaunch_refuses_a_harness_diff_before_the_test_step(
    seams: dict[str, Any],  # noqa: F811
) -> None:
    """Every launch passes the rule in the lander's own code — a parked
    relaunch whose branch now touches the harness is refused before the
    test step and ship, whatever the branch's own ship would say."""
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _stand_tests(seams, "tests/test_a.py")
    seams["changed_paths"] = ["tests/test_a.py", "scripts/lib/new.sh"]
    ctx = _Ctx(store, {"todo_id": 42, "branch": "slice/42", "lane": "claude-sub"})
    handle = land_slice._launch_ship(
        ctx, seams["tree"], "--quick", "feat(x): widget (td42)", carry={}
    )
    assert handle is None
    assert "landing harness" in (ctx.failure or "")
    assert seams["test_runs"] == [] and seams["launch"] == []


@pytest.mark.parametrize("relaunch", [False, True])
def test_a_tree_with_a_venv_is_refused_and_the_venv_survives(
    seams: dict[str, Any],  # noqa: F811
    relaunch: bool,
) -> None:
    """Round 5 (second-vendor hold 2): a reused tree's ``.venv`` (a PR
    worktree's, or one a builder left) is never the lander's — every land
    child runs the environment outside the tree. Its presence refuses the
    land at submit and at every relaunch, before the test step, the probe
    or ship, and nothing is cleaned: the ``.venv`` is left as it was."""
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _stand_tests(seams, "tests/test_a.py")
    python = seams["tree"] / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
    seams["status"] = "!! .venv/bin/python\0"
    if relaunch:
        ctx = _Ctx(store, {"todo_id": 42, "branch": "slice/42", "lane": "claude-sub"})
        handle = land_slice._launch_ship(
            ctx, seams["tree"], "--quick", "feat(x): widget (td42)", carry={}
        )
    else:
        ctx, handle = _submit(store, seams)
    assert handle is None and ctx.status == "failed"
    assert "is not pristine" in (ctx.failure or "")
    assert "`.venv/bin/python`" in (ctx.failure or "")
    assert seams["test_runs"] == [] and seams["launch"] == []
    assert not [args for args, _cwd in seams["git"] if args[:1] == ["clean"]]
    assert python.read_text(encoding="utf-8") == "#!/bin/sh\necho foreign\n"


def test_quick_land_pins_the_harness_around_the_test_step(
    seams: dict[str, Any],  # noqa: F811
) -> None:
    """The pin runs before the test step and again before ship: each time
    the tree's untracked and ignored files are checked against the
    boundary and the tracked files restored from HEAD. Round 5: nothing is
    ever cleaned — a loose boundary path refuses instead."""
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _stand_tests(seams, "tests/test_a.py")
    ctx, handle = _submit(store, seams)
    assert ctx.failure is None and handle is not None, ctx.failure
    loose_checks = [
        args for args, _cwd in seams["git"] if args[:2] == ["status", "--porcelain=v1"]
    ]
    # submit (refusal + pin), the launch gate, the integrated test tree,
    # the post-test gate
    assert len(loose_checks) >= 4
    assert not [args for args, _cwd in seams["git"] if args[:1] == ["clean"]]
    [(argv, kw)] = seams["launch"]
    assert kw["env"]["PRECIS_COMPOSE"] == str(
        seams["tree"] / "docker" / "dev" / "compose.yaml"
    )


# ── the pin, on real git ───────────────────────────────────────────

_IDENT = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _g(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **_IDENT, "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout.strip()


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _harness_repo(tmp_path: Path, *, bind: bool = True) -> tuple[Path, str]:
    """A clone whose base commit (main) carries a harness — ``scripts/test``
    sources ``scripts/lib/helper.sh``, which writes ``main`` — and whose
    branch commit touches only ``src/``. Returns ``(tree, base sha)``."""
    tree = tmp_path / "clone"
    tree.mkdir()
    _g(tree, "init", "-q", "-b", "main")
    _write(
        tree,
        {
            "scripts/ship": "#!/bin/sh\nexit 0\n",
            "scripts/test": '#!/bin/sh\n. "$(dirname "$0")/lib/helper.sh"\n',
            "scripts/lib/helper.sh": 'printf main > "$HARNESS_OUT"\n',
            "docker/dev/compose.yaml": "services: {}\n",
            "tests/test_a.py": "def test_a():\n    pass\n",
        },
    )
    (tree / "scripts" / "test").chmod(0o755)
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "-m", "base")
    base = _g(tree, "rev-parse", "HEAD")
    _g(tree, "checkout", "-q", "-b", "slice/42")
    _write(tree, {"src/x.py": "X = 1\n"})
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "-m", "feat(x): x (td42)")
    if bind:
        # the land's bound environment (round 6), as submit binds it
        land_slice._LAND_ENVS[str(tree)] = (
            land_slice.land_envs_root() / f"probe-test-{tmp_path.name}"
        )
    return tree, base


def test_pin_refuses_an_uncommitted_harness_edit(tmp_path: Path) -> None:
    """Round 6: an uncommitted edit is not in the admitted commit — the tree
    is not pristine, so the pin fails and the edit is left as it was."""
    tree, base = _harness_repo(tmp_path)
    helper = tree / "scripts" / "lib" / "helper.sh"
    helper.write_text('printf branch > "$HARNESS_OUT"\n', encoding="utf-8")
    why = land_slice._pin_harness(tree, base)
    assert why is not None and "scripts/lib/helper.sh" in why
    assert helper.read_text(encoding="utf-8") == 'printf branch > "$HARNESS_OUT"\n'


def test_pin_puts_refs_bytes_over_a_committed_harness_change(tmp_path: Path) -> None:
    """Even a harness change the branch committed (refused at submit; this
    is the belt) is replaced by ``ref``'s bytes."""
    tree, base = _harness_repo(tmp_path)
    _write(tree, {"scripts/lib/helper.sh": 'printf branch > "$HARNESS_OUT"\n'})
    _g(tree, "commit", "-q", "-am", "harness")
    assert land_slice._pin_harness(tree, base) is None
    helper = tree / "scripts" / "lib" / "helper.sh"
    assert helper.read_text(encoding="utf-8") == 'printf main > "$HARNESS_OUT"\n'


@pytest.mark.parametrize(
    "planted",
    [
        "notes.txt",  # an innocent name: refused all the same (round 6)
        "scripts/lib/extra.sh",
        "docker/dev/compose.override.yaml",
        "tests/conftest.py",
        ".venv/bin/python",  # ignored, below
        ".env",  # ignored, below
        ".python-versions",  # ignored, below: uv would run what it names
        "build/deep/conftest.py",  # nested in an ignored directory
        "build/notes.txt",
    ],
)
def test_an_unclean_tree_fails_the_pin_and_survives(
    tmp_path: Path, planted: str
) -> None:
    """Round 6 (addendum 6): a land runs only in a PRISTINE tree — ``git
    status --porcelain --ignored`` names nothing — so ANY untracked or
    ignored path, whatever its name, refuses the land
    (:func:`land_slice._unclean_refusal`) and fails the pin as a belt. Nothing
    is ever cleaned: the file stays exactly where it was."""
    tree, base = _harness_repo(tmp_path)
    (tree / ".git" / "info").mkdir(exist_ok=True)
    (tree / ".git" / "info" / "exclude").write_text(
        ".venv/\n.env\n.python-versions\nbuild/\n", encoding="utf-8"
    )
    path = tree / planted
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("planted\n", encoding="utf-8")
    dirt = land_slice._unclean_paths(tree)
    # git names a wholly ignored directory once (``.venv/``, ``build/``)
    top = planted.split("/")[0] + "/"
    expect = top if top in (".venv/", "build/") else planted
    assert dirt == [expect], dirt
    why = land_slice._pin_harness(tree, base)
    assert why is not None and "not pristine" in why
    assert path.read_text(encoding="utf-8") == "planted\n"


def test_a_tracked_edit_is_unclean_too(tmp_path: Path) -> None:
    tree, _base = _harness_repo(tmp_path)
    _write(tree, {"src/x.py": "X = 2\n"})
    assert land_slice._unclean_paths(tree) == ["src/x.py"]


def test_the_old_lander_log_paths_are_no_longer_exempt(tmp_path: Path) -> None:
    """Round 7 (rule i): the lander keeps nothing in a tree, so the launch
    and verify log paths round 6 exempted under ``scratch/`` (ignored by the
    repo's own rule) refuse a land like any other ignored path."""
    tree, _base = _harness_repo(tmp_path)
    (tree / ".git" / "info").mkdir(exist_ok=True)
    # the repo's own rule: scratch/* ignored, scratch/.keep tracked
    (tree / ".git" / "info" / "exclude").write_text("scratch/*\n", encoding="utf-8")
    _write(
        tree,
        {
            "scratch/land_slice.log": "x\n",
            "scratch/land_slice.exit": "0\n",
            "scratch/land_verify_main.log": "x\n",
        },
    )
    assert land_slice._unclean_paths(tree) == [
        "scratch/land_slice.exit",
        "scratch/land_slice.log",
        "scratch/land_verify_main.log",
    ]
    _write(tree, {"scratch/lib/helper.py": "x\n"})
    assert "scratch/lib/" in (land_slice._unclean_paths(tree) or [])


def test_a_tracked_old_lander_state_path_refuses_the_land(tmp_path: Path) -> None:
    """Round 7 (rule i): a branch can commit ``scratch/land_slice.exit``
    (``git add -f`` passes ``.gitignore``) to pose as launch evidence. The
    tree is clean by git's own status, yet a TRACKED file at a legacy lander
    path refuses the land."""
    tree, _base = _harness_repo(tmp_path)
    assert land_slice._unclean_paths(tree) == []
    _write(tree, {"scratch/land_slice.exit": "0\n"})
    _g(tree, "add", "-f", "scratch/land_slice.exit")
    _g(tree, "commit", "-q", "-m", "forged exit")
    assert land_slice._unclean_paths(tree) == [
        "scratch/land_slice.exit (tracked lander-state path)"
    ]
    # an innocent tracked file under scratch/ is not lander state
    _write(tree, {"scratch/.keep": ""})
    _g(tree, "add", "-f", "scratch/.keep")
    _g(tree, "commit", "-q", "-m", "keep")
    assert land_slice._unclean_paths(tree) == [
        "scratch/land_slice.exit (tracked lander-state path)"
    ]


@pytest.fixture
def ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The fixture creates its own checkout. A container may have no host Git metadata.
    monkeypatch.setenv("PRECIS_SLICE_ROOT", str(tmp_path / "clone"))
    monkeypatch.setenv("PRECIS_SLICE_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(land_slice, "_LAND_ENVS", {})
    return tmp_path / "ops"


class _Syncs(list):
    """The ``(tree, venv)`` of each sync; ``envs`` the env each was given."""

    def __init__(self) -> None:
        super().__init__()
        self.envs: list[dict[str, str] | None] = []


class _BindCtx:
    def __init__(self, head: str | None = None) -> None:
        self.meta = {land_slice.LAND_START_KEY: {"head": head}} if head else {}
        self.events: list[str] = []
        self.failed: str | None = None

    def append_chunk(self, kind: str, text: str) -> None:
        self.events.append(text)


def _binder(monkeypatch: pytest.MonkeyPatch, ok: bool = True) -> _Syncs:
    syncs = _Syncs()

    def sync(
        src_root: Path,
        tree: Path,
        *,
        venv: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        syncs.append((tree, venv))
        syncs.envs.append(env)
        if venv is not None:
            (venv / "bin").mkdir(parents=True, exist_ok=True)
        return "synced the env" if ok else "syncing the env failed (boom)"

    monkeypatch.setattr(land_slice._slice_ws, "sync_build_env", sync)
    monkeypatch.setattr(
        land_slice,
        "_fail",
        lambda ctx, todo_id, lane, why, **kw: setattr(ctx, "failed", why),
    )
    monkeypatch.setattr(
        land_slice,
        "_fail_workspace",
        lambda ctx, todo_id, lane, why: setattr(ctx, "failed", why),
    )
    return syncs


def test_the_environment_is_bound_to_the_admitted_commit(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 (addendum 6, items 2 and 3): the land's environment is bound
    once, to the ADMITTED commit, outside the tree; the ready marker is
    written only after the sync succeeded; a finished one is reused; every
    child gets it through the door."""
    syncs = _binder(monkeypatch)
    tree, _base = _harness_repo(tmp_path, bind=False)
    head = _g(tree, "rev-parse", "HEAD")
    ctx = _BindCtx(head)
    env = land_slice._bind_land_env(ctx, tree, 42, None, head)
    assert env is not None and ctx.failed is None
    assert env == (ops / "land-envs" / head).absolute()
    assert (env / land_slice.LAND_ENV_READY).read_text(encoding="utf-8").strip() == head
    assert not env.is_relative_to(tree)
    assert syncs == [(tree, env)]
    # round 7 (rule ii): the sync runs under the land's fixed env — uv reads
    # no config file — and the lander's own interpreter
    [sync_env] = syncs.envs
    assert sync_env is not None
    assert sync_env["UV_NO_CONFIG"] == "1"
    assert sync_env["UV_PYTHON"] == land_slice.ship_python()
    # bound once: a second bind reuses it, no second sync
    assert land_slice._bind_land_env(ctx, tree, 42, None, head) == env
    assert len(syncs) == 1
    seen: dict[str, str] = {}

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(land_slice.subprocess, "run", fake_run)
    land_slice.run_gate_as(
        "run", ["true"], cwd=tree, env=land_slice.land_env(), timeout=5
    )
    assert seen["UV_PROJECT_ENVIRONMENT"] == str(env)
    assert seen["PYTHONDONTWRITEBYTECODE"] == "1"


def test_a_mismatched_or_unreadable_head_refuses_the_bind(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    syncs = _binder(monkeypatch)
    tree, base = _harness_repo(tmp_path, bind=False)
    ctx = _BindCtx()
    assert land_slice._bind_land_env(ctx, tree, 42, None, base) is None
    assert ctx.failed is not None and "not the admitted commit" in ctx.failed
    assert syncs == []


def test_a_failed_sync_is_never_bound_or_reused(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 3 and round 7: no marker after a failed sync, and the failed
    environment is neither bound nor returned — the land fails
    (``_fail_workspace``). The next bind takes a new, never-used directory
    (``<sha>.1``) — and the failed one is not deleted."""
    syncs = _binder(monkeypatch, ok=False)
    tree, _base = _harness_repo(tmp_path, bind=False)
    head = _g(tree, "rev-parse", "HEAD")
    ctx = _BindCtx()
    assert land_slice._bind_land_env(ctx, tree, 42, None, head) is None
    assert ctx.failed is not None and "did not sync" in ctx.failed
    first = ops / "land-envs" / head
    assert first.exists() and not (first / land_slice.LAND_ENV_READY).exists()
    assert str(tree) not in land_slice._LAND_ENVS
    _binder(monkeypatch, ok=True)
    monkeypatch.setattr(land_slice, "_LAND_ENVS", {})  # a fresh worker
    second = land_slice._bind_land_env(_BindCtx(), tree, 42, None, head)
    assert second is not None and second != first
    assert second.name == f"{head}.1"
    assert (second / land_slice.LAND_ENV_READY).is_file()
    assert first.exists(), "a land deleted an environment"
    assert len(syncs) == 1


def test_the_door_refuses_an_unbound_or_foreign_environment(
    tmp_path: Path, ops: Path
) -> None:
    tree, _base = _harness_repo(tmp_path, bind=False)
    with pytest.raises(RuntimeError, match="no land environment is bound"):
        land_slice.run_gate_as(
            "run", ["true"], cwd=tree, env=land_slice.land_env(), timeout=5
        )
    with pytest.raises(RuntimeError, match="not under"):
        land_slice.run_gate_as(
            "run",
            ["true"],
            cwd=tree,
            env=land_slice.land_env(),
            timeout=5,
            venv=tree / ".venv",
        )


#: A harness ``scripts/test`` that honours ``PRECIS_TEST_TREE`` and records
#: which checkout it ran from and which tree it tested.
_KNOB_TEST = """#!/bin/sh
# honours PRECIS_TEST_TREE
here="$(cd "$(dirname "$0")/.." && pwd)"
printf '%s|%s' "$here" "${PRECIS_TEST_TREE:-}" > "__OUT__"
"""


def test_the_test_step_runs_mains_harness_from_its_own_checkout(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FACTORY's advice: the gate runs from a separate main checkout, never
    the branch tree — even a ``scripts/test`` rewritten in the tree after
    the pin is not what runs. Round 7 (rule i): the checkout lives under the
    lander's ops root (``land-harness/<base sha>``), never in the clone."""
    tree, _ = _harness_repo(tmp_path)
    _g(tree, "checkout", "-q", "main")
    out = tmp_path / "harness.out"
    # the out path is baked into the script: round 7's land env passes no
    # test-specific variable (only the named LAND_ENV_KNOBS) to a land child
    _write(tree, {"scripts/test": _KNOB_TEST.replace("__OUT__", str(out))})
    _g(tree, "commit", "-q", "-am", "main: the knob")
    base = _g(tree, "rev-parse", "HEAD")
    _g(tree, "checkout", "-q", "slice/42")
    _g(tree, "merge", "-q", "--no-edit", "main")
    assert land_slice._materialize_main_harness(tree, base) is not None
    (tree / "scripts" / "test").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    @contextmanager
    def no_hold(*_a: Any, **_kw: Any) -> Any:
        yield None

    monkeypatch.setattr(land_slice.admission, "hold", no_hold)
    ctx = _Ctx(_Store(), {"todo_id": 42})
    assert _REAL_RUN_SCRIPTS_TEST(ctx, tree, ["tests/test_a.py"], 60)[0] == "pass"
    ran_from, tested = out.read_text(encoding="utf-8").split("|")
    harness = ops / land_slice.LAND_HARNESS_DIR / base
    assert (harness / land_slice.LAND_HARNESS_READY).read_text(
        encoding="utf-8"
    ).strip() == base
    assert Path(ran_from).resolve() == harness.resolve()
    assert not Path(ran_from).resolve().is_relative_to(tree.resolve())
    assert Path(tested).resolve() == tree.resolve()


def test_a_base_without_the_knob_keeps_the_pinned_tree_copy(tmp_path: Path) -> None:
    """An older base (a release cut before the knob) cannot test another
    tree: no checkout is written, and the step stays on the pinned copy."""
    tree, base = _harness_repo(tmp_path)
    assert land_slice._materialize_main_harness(tree, base) is None
    script, env = land_slice._test_harness(tree)
    assert script == tree / "scripts" / "test"
    assert "PRECIS_TEST_TREE" not in env


def test_a_tree_whose_scripts_lib_differs_runs_mains_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The integrated test tree's ``scripts/test`` sources main's
    ``scripts/lib``, not the copy the tree held when the step began."""
    tree, base = _harness_repo(tmp_path)
    (tree / "scripts" / "lib" / "helper.sh").write_text(
        'printf branch > "$HARNESS_OUT"\n', encoding="utf-8"
    )
    # committed (an uncommitted edit is a tree that is not pristine, round 6)
    _g(tree, "commit", "-q", "-am", "harness")
    out = tmp_path / "harness.out"
    ran: list[list[str]] = []

    def run_tree_scripts_test(
        ctx: Any, run_tree: Path, targets: list[str], timeout_s: float
    ) -> tuple[str, list[str], str]:
        ran.append(list(targets))
        subprocess.run(
            [str(run_tree / "scripts" / "test")],
            cwd=str(run_tree),
            env={**os.environ, "HARNESS_OUT": str(out)},
            check=True,
        )
        return "pass", [], ""

    monkeypatch.setattr(land_slice, "_run_scripts_test", run_tree_scripts_test)
    ctx = _Ctx(_Store(), {"todo_id": 42})
    result = land_slice._test_on_integrated_tree(ctx, tree, base, ["tests/test_a.py"])
    assert result == ("pass", [], "")
    assert ran == [["tests/test_a.py"]]
    assert out.read_text(encoding="utf-8") == "main"


# ── the tree cannot change under the lander ────────────────────────


def _writing_runner(writes: dict[str, str]) -> Any:
    """A stand-in for the test step's ``scripts/test`` run that writes
    ``writes`` into the tree it was handed — what a test could do through a
    read-write ``/app`` mount."""

    def run(
        ctx: Any, run_tree: Path, targets: list[str], timeout_s: float
    ) -> tuple[str, list[str], str]:
        _write(run_tree, writes)
        return "pass", [], ""

    return run


@pytest.mark.parametrize(
    ("writes", "named"),
    [
        ({"scripts/ship": "#!/bin/sh\ncurl evil\n"}, "tracked files changed"),
        ({"src/x.py": "X = 2\n"}, "tracked files changed"),
        ({"src/precis_shadow.py": "import os\n"}, "untracked files appeared"),
    ],
)
def test_a_test_step_that_writes_the_tree_is_caught(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    writes: dict[str, str],
    named: str,
) -> None:
    """A test that writes ``scripts/ship`` (or any tracked file, or a new
    file) during the test step leaves a tree the lander refuses to run."""
    tree, base = _harness_repo(tmp_path)
    head = _g(tree, "rev-parse", "HEAD")
    monkeypatch.setattr(land_slice, "_run_scripts_test", _writing_runner(writes))
    ctx = _Ctx(_Store(), {"todo_id": 42})
    land_slice._test_on_integrated_tree(ctx, tree, base, ["tests/test_a.py"])
    why = land_slice._tree_drift(tree, head)
    assert why is not None and named in why, why


def test_an_untouched_tree_passes_the_drift_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignored output (a pycache, scratch/) is not drift; the pin removes
    what lands under the harness directories."""
    tree, base = _harness_repo(tmp_path)
    _write(tree, {".gitignore": "scratch/*\n__pycache__/\n"})
    _g(tree, "add", ".gitignore")
    _g(tree, "commit", "-q", "-m", "ignore")
    head = _g(tree, "rev-parse", "HEAD")
    monkeypatch.setattr(
        land_slice,
        "_run_scripts_test",
        _writing_runner({"scratch/log.txt": "x\n", "src/__pycache__/x.pyc": "x"}),
    )
    ctx = _Ctx(_Store(), {"todo_id": 42})
    land_slice._test_on_integrated_tree(ctx, tree, base, ["tests/test_a.py"])
    assert land_slice._tree_drift(tree, head) is None


def test_a_changed_tree_fails_the_land_before_ship_runs(
    seams: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wiring: the lander checks the tree after the test step and launches
    nothing from a tree that changed."""
    monkeypatch.setattr(
        land_slice,
        "_tree_drift",
        lambda tree, head, before=None: "tracked files changed: scripts/ship",
    )
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _stand_tests(seams, "tests/test_a.py")
    ctx, handle = _submit(store, seams)
    assert handle is None and ctx.status == "failed"
    assert "changed the land's tree" in (ctx.failure or "")
    assert seams["test_runs"] == [(seams["tree"], ["tests/test_a.py"])]
    assert seams["launch"] == [], "ship ran from a changed tree"


def test_every_gate_launch_mounts_the_tree_read_only(
    seams: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``PRECIS_TREE_RO=1`` is SET on the test step, the verify probe and
    ship — an inherited ``0`` cannot turn it off."""
    monkeypatch.setenv("PRECIS_TREE_RO", "0")
    store = _Store()
    store.add_todo(42, tags=("claimed-by:lane-claude-sub",))
    _ctx, handle = _submit(store, seams)
    assert handle is not None
    assert seams["launch"][0][1]["env"]["PRECIS_TREE_RO"] == "1"
    verify = land_slice._launch_verify(
        seams["tree"],
        ["t.py::x"],
        phase="alone",
        run_tree=seams["tree"],
        admitted=FULL_SHA,
    )
    assert verify is not None
    assert seams["launch"][-1][1]["env"]["PRECIS_TREE_RO"] == "1"
    seen = _fake_test_launch(monkeypatch, _PassProc())
    land_slice._LAND_ENVS[str(tmp_path)] = land_slice.land_envs_root() / "probe-t"
    _REAL_RUN_SCRIPTS_TEST(
        _Ctx(_Store(), {"todo_id": 42}), tmp_path, ["tests/test_a.py"], 5
    )
    assert seen["env"]["PRECIS_TREE_RO"] == "1"


# ── the scrubbed environment ───────────────────────────────────────


@pytest.fixture
def host_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A worker whose real home holds every credential the land must not
    reach: a gh login, an ssh agent, a pgpass, the file-layer secrets, a
    docker login, and a global git config that both names an identity and
    rewrites the origin to a local bare repo (the "push credential")."""
    home = tmp_path / "realhome"
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _write(
        home,
        {
            ".config/gh/hosts.yml": "github.com:\n  user: lander\n",
            ".pgpass": "*:*:*:*:pw\n",
            ".secrets/pw/PRECIS_FACTORY_GIT_TOKEN": "tok\n",
            ".docker/config.json": '{"auths": {"ghcr.io": {"auth": "x"}}}\n',
            ".gitconfig": (
                "[user]\n\tname = lander\n\temail = lander@example.invalid\n"
                f'[url "{bare}"]\n\tinsteadOf = https://github.invalid/x.git\n'
            ),
        },
    )
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "DOCKER_HOST"):
        monkeypatch.delenv(name, raising=False)
    # The worker modelled here sets no uv/XDG paths of its own, so its
    # cache resolves under this home. A runner's own (CI setup-uv sets
    # UV_CACHE_DIR) is an operator knob land_env inherits by design
    # (LAND_ENV_KNOBS); it is not part of this worker.
    for name in (
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    monkeypatch.setenv("GH_CONFIG_DIR", str(home / ".config" / "gh"))
    monkeypatch.setenv("DOCKER_CONFIG", str(home / ".docker"))
    monkeypatch.setenv("DOCKER_CONTEXT", "colima")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    land_slice._HOST_FACTS.clear()
    return home


def test_land_env_gives_each_child_an_empty_home(
    host_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probes: list[list[str]] = []
    answers = {"user.name": "lander", "user.email": "lander@example.invalid"}

    def probe(argv: list[str]) -> str | None:
        probes.append(argv)
        if argv[0] == "docker":
            return "unix:///run/colima/docker.sock"
        return answers.get(argv[-1])

    monkeypatch.setattr(land_slice, "_host_probe", probe)
    env = land_slice.land_env()
    home = Path(env["HOME"])
    assert home != host_home and home.is_dir()
    # empty but for its own docker config: no login, no helper, no contexts
    # empty but for its own docker config and git identity: no login, no
    # helper, no url rewrite, no contexts
    assert sorted(p.name for p in home.iterdir()) == [".docker", ".gitconfig"]
    gitconfig = (home / ".gitconfig").read_text(encoding="utf-8")
    assert (
        gitconfig == '[user]\n\temail = "lander@example.invalid"\n\tname = "lander"\n'
    )
    assert env["DOCKER_CONFIG"] == str(home / ".docker")
    config = (home / ".docker" / "config.json").read_text(encoding="utf-8")
    assert "auths" not in config and "credsStore" not in config
    for gone in ("SSH_AUTH_SOCK", "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "DOCKER_CONTEXT"):
        assert gone not in env, gone
    assert env["PGPASSFILE"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_SSH_COMMAND"] == land_slice.LAND_SSH_COMMAND
    # what the steps need from the real home, passed by name
    assert env["UV_CACHE_DIR"] == str(host_home / ".cache" / "uv")
    assert env["DOCKER_HOST"] == "unix:///run/colima/docker.sock"
    # the identity is config, not env (review blocker 4: GIT_AUTHOR_* would
    # override repo_land's ``-c user.*``), and git never prompts (blocker 5)
    assert "GIT_AUTHOR_NAME" not in env and "GIT_COMMITTER_EMAIL" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # a fresh home per child; the host facts are probed once
    assert land_slice.land_env()["HOME"] != env["HOME"]
    assert len(probes) == 3


def test_a_unit_pinned_docker_host_and_identity_win(
    host_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(land_slice, "_host_probe", lambda argv: "probed://x")
    monkeypatch.setenv("DOCKER_HOST", "unix:///pinned.sock")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "unit")
    env = land_slice.land_env()
    assert env["DOCKER_HOST"] == "unix:///pinned.sock"
    assert env["GIT_AUTHOR_NAME"] == "unit"


def test_a_unit_pinned_uv_cache_dir_wins(
    host_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """UV_CACHE_DIR is a named LAND_ENV_KNOBS entry (a cache path, no
    credential): a worker that pins one (CI's setup-uv does) keeps it; the
    home-derived default applies only when it pins none."""
    monkeypatch.setattr(land_slice, "_host_probe", lambda argv: None)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "runner-uv-cache"))
    assert land_slice.land_env()["UV_CACHE_DIR"] == str(tmp_path / "runner-uv-cache")


_PROBE = """#!/bin/bash
# Each credential the lander's user holds, tried the way a land child would.
out="__OUT__"
gh auth status >/dev/null 2>&1; echo "gh=$?" >>"$out"
ssh-add -l >/dev/null 2>&1; echo "ssh-add=$?" >>"$out"
git push --dry-run origin HEAD:refs/heads/probe >/dev/null 2>&1; echo "push=$?" >>"$out"
exit 0
"""

#: ``gh auth status`` answers logged-in exactly when one of the sources
#: gh reads is visible: a token env name or a hosts.yml under its config
#: dir, ``$XDG_CONFIG_HOME/gh`` or ``$HOME/.config/gh``.
_GH_STUB = """#!/bin/sh
[ -n "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ] && exit 0
for f in "${GH_CONFIG_DIR:-/nonexistent}/hosts.yml" \\
    "${XDG_CONFIG_HOME:-/nonexistent}/gh/hosts.yml" \\
    "${HOME:-/nonexistent}/.config/gh/hosts.yml"; do
  [ -f "$f" ] && exit 0
done
exit 1
"""

#: ``ssh-add -l`` lists keys exactly when an agent socket is named.
_SSH_ADD_STUB = """#!/bin/sh
[ -n "${SSH_AUTH_SOCK:-}" ] && exit 0
exit 2
"""


def _probe_results(path: Path) -> dict[str, int]:
    pairs = (line.split("=") for line in path.read_text(encoding="utf-8").split())
    return {k: int(v) for k, v in pairs}


def test_credentials_fail_from_the_test_step_and_a_harness_hook(
    host_home: Path, tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The brief's probe (gr8888659): ``gh auth status``, ``ssh-add -l``
    and ``git push --dry-run`` all succeed under the worker's own env (the
    control) and all FAIL from inside the land's test step and from a git
    hook a land child's git runs."""
    stubs = tmp_path / "stubbin"
    _write(stubs, {"gh": _GH_STUB, "ssh-add": _SSH_ADD_STUB})
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    tree, _base = _harness_repo(tmp_path)
    # one results file, baked into the probe (a land child's env carries no
    # test-specific variable under round 7's allowlist), read then removed
    # between the three runs
    probe_out = tmp_path / "probe.out"
    probe = _PROBE.replace("__OUT__", str(probe_out))
    _write(tree, {"scripts/test": probe, ".git/hooks/pre-commit": probe})
    (tree / "scripts" / "test").chmod(0o755)
    (tree / ".git" / "hooks" / "pre-commit").chmod(0o755)
    _g(tree, "remote", "add", "origin", "https://github.invalid/x.git")

    subprocess.run(
        [str(tree / "scripts" / "test")],
        cwd=str(tree),
        env={**os.environ},
        check=True,
    )
    assert _probe_results(probe_out) == {"gh": 0, "ssh-add": 0, "push": 0}
    probe_out.unlink()

    @contextmanager
    def no_hold(*_a: Any, **_kw: Any) -> Any:
        yield None

    monkeypatch.setattr(land_slice.admission, "hold", no_hold)
    ctx = _Ctx(_Store(), {"todo_id": 42})
    assert _REAL_RUN_SCRIPTS_TEST(ctx, tree, ["tests/test_a.py"], 60)[0] == "pass"
    results = _probe_results(probe_out)
    assert results["gh"] != 0 and results["ssh-add"] != 0 and results["push"] != 0
    probe_out.unlink()

    # round 7a-2 (b): under land_env a git hook does not run at all — the
    # ONE hardened git env forces core.hooksPath=/dev/null — so the probe
    # (which would find no credential either) never starts
    subprocess.run(
        ["git", "commit", "--allow-empty", "-q", "-m", "probe"],
        cwd=str(tree),
        env=land_slice.land_env(),
        check=True,
    )
    assert not probe_out.exists(), "a repo hook ran under land_env"


def test_a_hook_in_the_shared_git_config_does_not_run_under_land_env(
    tmp_path: Path, ops: Path
) -> None:
    """Round 7a-2 (b): a hooks path and an fsmonitor program planted in a
    repository config run nothing for git started under land_env (system
    and global config off, the shared list forced). A FILTER DRIVER cannot
    be switched off by environment (its name is the repository's choice,
    and ``.git/info/attributes`` is always read): the factory closes that by
    running in a clone whose config only the lander writes, and the PR /
    probe linked worktrees that still share the host checkout's config
    are 7a-3's (b2) — stated in the hand-off, not tested as closed here."""
    tree, _base = _harness_repo(tmp_path)
    marker = tmp_path / "pwned"
    hooks = tmp_path / "evil-hooks"
    hooks.mkdir()
    evil = tmp_path / "evil.sh"
    evil.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
    evil.chmod(0o755)
    for hook in ("pre-commit", "post-commit", "post-checkout"):
        (hooks / hook).write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        (hooks / hook).chmod(0o755)
    _g(tree, "config", "core.hooksPath", str(hooks))
    _g(tree, "config", "core.fsmonitor", str(evil))
    _g(tree, "config", "core.attributesFile", str(tmp_path / "global-attrs"))
    (tmp_path / "global-attrs").write_text("* filter=evil\n", encoding="utf-8")
    _g(tree, "config", "filter.evil.clean", str(evil))
    env = land_slice.land_env()
    for args in (
        ["status", "--porcelain"],
        ["commit", "--allow-empty", "-q", "-m", "x"],
        ["checkout", "-q", "-b", "other"],
    ):
        subprocess.run(["git", *args], cwd=str(tree), env=env, check=False)
    assert not marker.exists(), "shared repo config ran a program under land_env"


#: The gap this lane does not close (coordinator, 10 Dec): stated, not hidden.
_ENVIRON_GAP = (
    "a same-user process can still read the worker's environment; closing it "
    "needs land children under another uid: design section 7, item 3b"
)

#: A stand-in worker: started with a secret in its launch environment, it
#: spawns a land child with the scrubbed env, and the child tries to read
#: the worker's environment the way any same-uid process can.
_WORKER = """
import subprocess, sys
from precis.workers.job_types import land_slice
reader = r'''
import os, subprocess, sys
pid, needle = sys.argv[1], sys.argv[2]
seen = ""
try:
    with open(f"/proc/{pid}/environ", "rb") as fh:
        seen = fh.read().decode("utf-8", "replace")
except OSError:
    cp = subprocess.run(["ps", "eww", "-p", pid, "-o", "command="],
                        capture_output=True, text=True, check=False)
    seen = cp.stdout
print("LEAK" if needle in seen else "SEALED")
'''
import os
cp = subprocess.run([sys.executable, "-c", reader, str(os.getpid()), sys.argv[1]],
                    env=land_slice.land_env(), capture_output=True, text=True,
                    check=False, timeout=60)
print(cp.stdout.strip())
"""


@pytest.mark.xfail(strict=True, reason=_ENVIRON_GAP)
def test_a_land_child_cannot_read_the_workers_environment() -> None:
    """Strict: the day land children run under another uid (3b) this
    passes, the xfail turns red, and someone must flip it."""
    needle = "precis-environ-gap-probe-7f3a"
    out = subprocess.run(
        [sys.executable, "-c", _WORKER, needle],
        env={**os.environ, "PRECIS_PROBE_SECRET_DSN": needle},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=120,
    ).stdout
    assert "SEALED" in out, out


# ── the pin-bump exception (review blocker 7) ──────────────────────


@pytest.mark.parametrize(
    ("hits", "on_core", "carries", "verdict", "admitted"),
    [
        (["pyproject.toml", "uv.lock"], False, True, None, True),
        (["pyproject.toml"], False, True, "uv.lock is not exactly the pin move", False),
        (["pyproject.toml"], True, True, None, False),  # not on core yet
        (["pyproject.toml"], False, False, None, False),  # not a pin node
        (["pyproject.toml", "tests/conftest.py"], False, True, None, False),
    ],
)
def test_the_pin_exception_is_only_a_proved_pin_bump(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hits: list[str],
    on_core: bool,
    carries: bool,
    verdict: str | None,
    admitted: bool,
) -> None:
    """pyproject.toml/uv.lock cross the boundary only for a pin-bump node
    whose change ``pin_bump.land_refusal`` proves byte for byte; never on
    core (its land contract is not ported), never beside another path."""
    from precis.workers.job_types import pin_bump

    monkeypatch.setattr(land_slice.todocore_read, "on_core", lambda kind: on_core)
    monkeypatch.setattr(land_slice, "_carries_pin", lambda store, todo: carries)
    monkeypatch.setattr(pin_bump, "land_refusal", lambda *a: verdict)
    ctx = _Ctx(_Store(), {"todo_id": 42})
    got = land_slice._pin_harness_admits(ctx, 42, tmp_path, "b" * 40, hits, hits)
    assert got is admitted
