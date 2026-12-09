"""The production CLI wrapper forwards configuration using synthetic files only."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only bash wrapper and executable shell fixture",
)


@pytest.mark.parametrize(
    "provided,file_url,expected",
    [
        (None, "https://fixture.invalid/v1", "https://fixture.invalid/v1"),
        ("", "https://fixture.invalid/v1", ""),
        (
            "https://override.invalid/v1",
            "https://fixture.invalid/v1",
            "https://override.invalid/v1",
        ),
        (None, None, "unset"),
    ],
)
def test_cloud_url_child_environment(
    tmp_path: Path, provided: str | None, file_url: str | None, expected: str
) -> None:
    secret_dir = tmp_path / "synthetic-home" / ".secrets" / "pw"
    secret_dir.mkdir(parents=True)
    (secret_dir / "PRECIS_DATABASE_URL").write_text(
        "postgresql://fixture@host.docker.internal:1/fixture\n", encoding="utf-8"
    )
    if file_url is not None:
        (secret_dir / "PRECIS_LLM_BASE_URL").write_text(
            file_url + "\n", encoding="utf-8"
        )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        '#!/bin/sh\nprintf "%s\\n" "url=${PRECIS_LLM_BASE_URL-unset}" "dsn=${PRECIS_DATABASE_URL-unset}" "args=$*"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(secret_dir.parents[1]),
        "PATH": str(fake_bin) + ":" + os.environ["PATH"],
        # This test is about env forwarding, not the stale-tree check (own
        # tests below): skip the git fetch against the real origin.
        "PRECIS_ALLOW_STALE_PROD_TREE": "1",
    }
    env.pop("PRECIS_LLM_BASE_URL", None)
    if provided is not None:
        env["PRECIS_LLM_BASE_URL"] = provided
    wrapper = Path(__file__).resolve().parents[1] / "scripts" / "prod-precis"
    result = subprocess.run(
        ["bash", str(wrapper), "tools", "get", "--kind", "gripe", "--id", "fixture"],
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert f"url={expected}\n" in result.stdout
    assert "dsn=postgresql://fixture@127.0.0.1:1/fixture\n" in result.stdout
    assert (
        "args=run --extra paper precis tools get --kind gripe --id fixture"
        in result.stdout
    )
    assert result.stderr == ""
    assert expected not in result.args


def test_wrapper_syncs_the_paper_extra() -> None:
    """gr503047: a plain-synced worktree lacks rapidfuzz/marker/fitz, so
    ingest-side subcommands died on ModuleNotFoundError. The wrapper must
    sync the [paper] extra the paper CLI commands need."""
    script = _WRAPPER.read_text(encoding="utf-8")
    assert "--extra paper" in script


_WRAPPER = Path(__file__).resolve().parents[1] / "scripts" / "prod-precis"

#: The kinds every prod-precis writer needs on the copied database: memory
#: (the session hook), gripe and todo (land_notify, gripe-note,
#: gripe-validate, fleet-wave, factory_review; open_build_roots needs core
#: todos beside core gripes). gr8888574: memory alone refused every land note.
WRAPPER_DEFAULT_KINDS = "memory,gripe,todo"


def wrapper_core_kinds(tmp_path: Path, provided: str | None) -> str:
    """The PRECIS_CORE_KINDS the wrapper hands its child CLI."""
    secret_dir = tmp_path / "home" / ".secrets" / "pw"
    secret_dir.mkdir(parents=True)
    (secret_dir / "PRECIS_DATABASE_URL").write_text(
        "postgresql://fixture@host.docker.internal:1/fixture\n", encoding="utf-8"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        '#!/bin/sh\nprintf "kinds=%s\\n" "${PRECIS_CORE_KINDS-unset}"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": str(fake_bin) + ":" + os.environ["PATH"],
        "PRECIS_ALLOW_STALE_PROD_TREE": "1",
    }
    env.pop("PRECIS_CORE_KINDS", None)
    if provided is not None:
        env["PRECIS_CORE_KINDS"] = provided
    result = subprocess.run(
        ["bash", str(_WRAPPER), "tools", "put", "--kind", "gripe", "--id", "1"],
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=True,
    )
    (line,) = [s for s in result.stdout.splitlines() if s.startswith("kinds=")]
    return line.removeprefix("kinds=")


@pytest.mark.parametrize(
    ("provided", "expected"),
    [(None, WRAPPER_DEFAULT_KINDS), ("memory", "memory"), ("", "")],
)
def test_wrapper_names_the_core_kinds_its_writers_need(
    tmp_path: Path, provided: str | None, expected: str
) -> None:
    """Unset, the switch names memory, gripe and todo; a caller's own value,
    empty included, is kept."""
    assert wrapper_core_kinds(tmp_path, provided) == expected


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )


def _stale_tree_fixture(tmp_path: Path, *, stale: bool) -> tuple[Path, dict[str, str]]:
    """A clone whose origin/prod is, or is not, an ancestor of its HEAD.

    When ``stale``, origin's ``prod`` gains a commit the clone lacks. The
    wrapper is copied into the clone so its ``dirname "$0"/..`` lands there.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "prod")
    (origin / "f").write_text("1", encoding="utf-8")
    _git(origin, "add", "f")
    _git(origin, "commit", "-q", "-m", "base")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "checkout", "-q", "-b", "work")
    if stale:
        _git(origin, "commit", "-q", "--allow-empty", "-m", "prod moves on")
    (clone / "scripts").mkdir()
    shutil.copy(_WRAPPER, clone / "scripts" / "prod-precis")
    (clone / "scripts/lib").mkdir()
    for name in ("git-network.sh", "git_network.py"):
        shutil.copy(_WRAPPER.parent / "lib" / name, clone / "scripts/lib")
    secret_dir = tmp_path / "home" / ".secrets" / "pw"
    secret_dir.mkdir(parents=True)
    (secret_dir / "PRECIS_DATABASE_URL").write_text(
        "postgresql://fixture@host.docker.internal:1/fixture\n", encoding="utf-8"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text('#!/bin/sh\necho "ran $*"\n', encoding="utf-8")
    fake_uv.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": str(fake_bin) + ":" + os.environ["PATH"],
    }
    env.pop("PRECIS_ALLOW_STALE_PROD_TREE", None)
    return clone, env


def _run(
    clone: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(clone / "scripts" / "prod-precis"), *args],
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )


def test_fresh_tree_runs_writes_silently(tmp_path: Path) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=False)
    r = _run(clone, env, "quest", "redispatch", "1")
    assert r.returncode == 0, r.stderr
    assert "ran run --extra paper precis quest redispatch 1" in r.stdout
    assert r.stderr == ""


def test_stale_tree_refuses_write_with_next_step(tmp_path: Path) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    r = _run(clone, env, "quest", "redispatch", "1")
    assert r.returncode == 3
    assert "ran" not in r.stdout
    assert "REFUSED" in r.stderr and "not a descendant of origin/prod" in r.stderr
    assert "git rebase origin/prod" in r.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("tools", "get", "--kind", "gripe", "--id", "1"),
        ("tools", "search", "--kind", "gripe", "--q", "x"),
        ("quest", "status", "1"),
        ("quest", "redispatch", "1", "--dry-run"),
    ],
)
def test_stale_tree_warns_but_runs_reads(tmp_path: Path, args: tuple[str, ...]) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    r = _run(clone, env, *args)
    assert r.returncode == 0, r.stderr
    assert "ran run --extra paper precis" in r.stdout
    assert "WARNING" in r.stderr and "not a descendant of origin/prod" in r.stderr


def test_stale_tree_override_runs_write(tmp_path: Path) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    r = _run(
        clone, {**env, "PRECIS_ALLOW_STALE_PROD_TREE": "1"}, "quest", "redispatch", "1"
    )
    assert r.returncode == 0, r.stderr
    assert "ran run --extra paper precis quest redispatch 1" in r.stdout


def test_read_only_table_is_the_single_source(tmp_path: Path) -> None:
    """gr514998: every entry in the script's READ_ONLY table must behave
    read-only on a stale tree (warn, not refuse) — the table is the single
    source, so this loop pins behavior to whatever it lists."""
    text = _WRAPPER.read_text(encoding="utf-8")
    m = re.search(r"^READ_ONLY=\(\n([^)]*)\)", text, re.MULTILINE)
    assert m, "READ_ONLY table not found in scripts/prod-precis"
    patterns = m.group(1).split()
    assert patterns, "READ_ONLY table is empty"
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    for pat in patterns:
        sub, _, second = pat.partition(":")
        args = (sub, second, "x") if second else (sub, "x")
        r = _run(clone, env, *args)
        assert r.returncode == 0, f"{pat} refused on a stale tree: {r.stderr}"
        assert "WARNING" in r.stderr, f"{pat} did not warn on a stale tree"


def test_stale_refusal_is_also_on_stdout(tmp_path: Path) -> None:
    """gr735228: operators drop stderr (the CLI's log lines land there), so a
    refusal that lived only on stderr read as "no results". One stdout line
    names it and the fix; the full explanation stays on stderr; exit stays 3."""
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    r = _run(clone, env, "quest", "redispatch", "1")
    assert r.returncode == 3
    lines = r.stdout.splitlines()
    assert len(lines) == 1, r.stdout
    assert lines[0].startswith("prod-precis: REFUSED")
    assert "rebase origin/prod" in lines[0]
    assert "REFUSED" in r.stderr and "not a descendant of origin/prod" in r.stderr


@pytest.mark.parametrize(
    "expr",
    [
        'get {"path": "todo/get", "id": "td1"}',
        'search {"t": "gripe", "q": "x"}',
        '  \n get {"path": "todo/get", "id": "td1"}',
    ],
)
@pytest.mark.parametrize("json_flag", [False, True])
def test_stale_tree_eval_of_a_read_call_warns_and_runs(
    tmp_path: Path, expr: str, json_flag: bool
) -> None:
    """The one rule beside the READ_ONLY table: `eval` of a single get(/search(
    call is a read, with or without --json."""
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    args = ("eval", "--json", expr) if json_flag else ("eval", expr)
    r = _run(clone, env, *args)
    assert r.returncode == 0, r.stderr
    assert "ran run --extra paper precis eval" in r.stdout
    assert "REFUSED" not in r.stdout + r.stderr
    assert "WARNING" in r.stderr and "not a descendant of origin/prod" in r.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("eval", 'create {"path": "todo/put", "text": "x"}'),
        ("eval", "--json", 'create {"path": "todo/put", "text": "x"}'),
        ("eval", 'create {"path": "todo/edit", "id": "td1", "text": "x"}'),
        ("eval", 'create {"path": "todo/tag", "id": "td1", "add": ["x"]}'),
        ("eval", "getter(kind='todo')"),
        ("eval",),
    ],
)
def test_stale_tree_eval_of_anything_else_is_refused(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=True)
    r = _run(clone, env, *args)
    assert r.returncode == 3
    assert r.stdout.startswith("prod-precis: REFUSED")
    assert "ran" not in r.stdout


def test_fresh_tree_eval_runs_silently(tmp_path: Path) -> None:
    clone, env = _stale_tree_fixture(tmp_path, stale=False)
    r = _run(clone, env, "eval", 'create {"path": "todo/put", "text": "x"}')
    assert r.returncode == 0, r.stderr
    assert "ran run --extra paper precis eval" in r.stdout
    assert r.stderr == ""
