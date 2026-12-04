"""``scripts/memory-lint`` check 2 — the landed-thread scan.

Found via docs/backlog/memory-lint-threads-scan-dead.md: check 2 sliced
``MEMORY.md`` with ``awk '/^## Threads/{f=1;next} /^## /{f=0} f'``, but the
live index (``~/.claude/projects/<repo>/memory/MEMORY.md``) is a flat bullet
list with zero ``##`` headings. The slice came back empty, the scan loop
never ran, and the session-start hygiene line still printed "no landed
threads lingering" — a false negative that silenced the one auto-catch that
was supposed to drive thread retirement.

Exercised against the REAL script, never reimplemented — same technique as
tests/test_deploy_lag_honesty.py: ``scripts/memory-lint`` is copied
byte-for-byte into a throwaway ``git init`` repo at its real relative path
(it resolves its own repo root off ``dirname "$0"/..`` and, from there,
derives ``$HOME/.claude/projects/<escaped-root>/memory`` via
``git rev-parse --git-common-dir``). A throwaway repo, not this worktree, is
required: a worktree-isolated container test can't see this worktree's real
shared ``.git`` (it lives outside the mounted subtree), so any git op against
the real repo fails with "not a git repository" in-container.
"""

from __future__ import annotations

import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only bash/awk/git script"
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_LINT_SRC = REPO_ROOT / "scripts" / "memory-lint"


def _today() -> str:
    return datetime.datetime.now(datetime.UTC).date().isoformat()


def _test_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    env.update(extra)
    return env


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


@pytest.fixture
def lint_repo(tmp_path: Path) -> Path:
    """A throwaway repo carrying the REAL scripts/memory-lint at its real
    relative path, plus the tracked runbook check 6 used to stamp — gr536400
    pins that nothing ever writes it again. (Check 6's clock is the fake
    $HOME's cache log; ``home_and_mem`` seeds it in-window.)"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("root\n", encoding="utf-8")

    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(MEMORY_LINT_SRC, scripts_dir / "memory-lint")
    (scripts_dir / "memory-lint").chmod(0o755)

    runbooks_dir = repo / "docs" / "runbooks"
    runbooks_dir.mkdir(parents=True)
    (runbooks_dir / "memory-sibling-repos.md").write_text(
        "# Runbook stub\n", encoding="utf-8"
    )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add memory-lint")
    # memory-lint only reads a hex token as a sha when it contains an a-f
    # letter, so a plain digit run (a byte count, a year) isn't mistaken for
    # a commit. That makes an all-digit short sha a ~1-in-150 fixture draw
    # that empties the scan's sha list: the landed-thread tests below would
    # miss their line, and the open-work-words test would pass for the wrong
    # reason. Re-roll the commit until the short form carries a letter.
    for attempt in range(50):
        if any(c in "abcdef" for c in _landed_sha(repo)):
            break
        _git(repo, "commit", "-q", "--amend", "-m", f"add memory-lint {attempt}")
    else:  # pragma: no cover - 50 consecutive all-digit shas
        pytest.fail("no fixture sha with a hex letter after 50 attempts")
    return repo


def _main_root(repo: Path) -> str:
    """Same derivation memory-lint uses: parent of the git-common-dir."""
    out = _git(
        repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).stdout.strip()
    return str(Path(out).parent)


def _landed_sha(repo: Path) -> str:
    """HEAD's 12-char sha, amended until it carries a hex letter:
    scripts/memory-lint drops all-digit hex runs as numbers, so a
    digits-only sha (~0.4% of commits) would not read as cited."""
    for n in range(50):
        sha = _git(repo, "rev-parse", "--short=12", "HEAD").stdout.strip()
        if any(c in "abcdef" for c in sha):
            return sha
        msg = _git(repo, "log", "-1", "--format=%B").stdout.strip()
        _git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", f"{msg} ({n})")
    raise AssertionError("no lettered sha after 50 amends")


@pytest.fixture
def home_and_mem(lint_repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    """A fake $HOME whose memory dir matches the path scripts/memory-lint
    derives from ``lint_repo``, so the script finds our fixture INDEX. Check
    6's cache log is seeded with a fresh stamp so tests unrelated to it don't
    trip its self-stamping append."""
    home = tmp_path / "home"
    escaped = _main_root(lint_repo).replace("/", "-")
    mem = home / ".claude" / "projects" / escaped / "memory"
    mem.mkdir(parents=True)
    state = _sib_state(home)
    state.parent.mkdir(parents=True)
    state.write_text(f"**{_today()}** — ✓ clean\n", encoding="utf-8")
    return home, mem


def _run(
    repo: Path,
    home: Path,
    *,
    cache: Path | None = None,
    nodes: Path | None = None,
    args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home)}
    if cache is not None:
        env["PRECIS_MEMORY_CACHE"] = str(cache)
    # Never let the real ~/.cache node export leak into a test.
    env["PRECIS_MEMORY_NODES"] = str(nodes or home / "no-nodes-here")
    return subprocess.run(
        [str(repo / "scripts" / "memory-lint"), *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_flat_index_flags_missing_threads_heading(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """A flat index (no `## ` headings at all) must surface a finding, not
    the false-clean "no landed threads lingering" line."""
    home, mem = home_and_mem
    (mem / "MEMORY.md").write_text(
        "- some durable fact about the system, no section headings here.\n"
        "- another note, still flat.\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home)

    assert res.returncode == 0
    assert "no `## Threads` heading" in res.stdout, res.stdout
    assert "no landed threads lingering" not in res.stdout, res.stdout


def test_flat_index_still_scans_every_bullet_for_landed_threads(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """Even with no `## Threads` heading, a linked topic file whose every
    cited sha is an ancestor of main and carries no open-work words must
    still be flagged as landed — the scan can't depend on section structure
    that the live index doesn't have."""
    home, mem = home_and_mem
    sha = _landed_sha(lint_repo)
    (mem / "MEMORY.md").write_text(
        "- some campaign — [detail](some-topic.md)\n",
        encoding="utf-8",
    )
    (mem / "some-topic.md").write_text(
        f"state: SHIPPED. commit {sha} landed in main.\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home)

    assert res.returncode == 0
    # gr503035: no Left:/NEXT: and no dated section → a currency suspect,
    # never a landed-thread retire line.
    assert "currency suspect → some-topic.md" in res.stdout, res.stdout


def test_open_work_words_still_suppress_the_landed_flag(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """Regression guard: the widened scan must keep honouring the
    open-work-words exclusion (a live thread with a landed sub-part isn't a
    landed thread)."""
    home, mem = home_and_mem
    sha = _landed_sha(lint_repo)
    (mem / "MEMORY.md").write_text(
        "- some campaign — [detail](some-topic.md)\n",
        encoding="utf-8",
    )
    (mem / "some-topic.md").write_text(
        f"state: SHIPPED sub-part at {sha}; NEXT step still pending.\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home)

    assert res.returncode == 0
    assert "landed thread → some-topic.md" not in res.stdout, res.stdout


def test_kebab_case_broken_link_is_reported(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """gr450546: check 1a's link-extraction regex had the same missing-hyphen
    character class as check 2's — a kebab-case link (every real topic file
    name) to a MISSING target must be flagged as broken."""
    home, mem = home_and_mem
    (mem / "MEMORY.md").write_text(
        "- some campaign — [detail](some-missing-topic.md)\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home)

    assert res.returncode == 0
    assert "broken link → some-missing-topic.md" in res.stdout, res.stdout


_POINTER = (
    "<!-- memory-index: graph -->\n"
    "# Memory index\n\nThe index is rendered from the graph at session start.\n"
)


def test_graph_mode_lints_the_cached_render_not_the_topic_files(
    lint_repo: Path, home_and_mem: tuple[Path, Path], tmp_path: Path
) -> None:
    """After the cutover MEMORY.md is a pointer and the topic files are the
    import snapshot: an unindexed or landed-looking file must not be flagged,
    and the size check reads the session-start hook's cached render."""
    home, mem = home_and_mem
    sha = _landed_sha(lint_repo)
    (mem / "MEMORY.md").write_text(_POINTER, encoding="utf-8")
    (mem / "some-topic.md").write_text(
        f"state: SHIPPED. commit {sha} landed in main.\n", encoding="utf-8"
    )
    cache = tmp_path / "cache" / "memory-index.md"
    cache.parent.mkdir()
    cache.write_text(
        "# Memory index\n\n## Threads\n\n- Alpha (me1) — x\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache)

    assert res.returncode == 0
    assert "memory-lint: graph mode — index from the session-start render" in res.stdout
    assert "unindexed" not in res.stdout, res.stdout
    assert "landed thread" not in res.stdout, res.stdout
    assert "no `## Threads` heading" not in res.stdout, res.stdout
    assert "memory-lint: ✓ clean (graph mode" in res.stdout, res.stdout
    assert "preamble" not in res.stdout, res.stdout


def test_graph_mode_without_a_cached_render_says_so(
    lint_repo: Path, home_and_mem: tuple[Path, Path], tmp_path: Path
) -> None:
    home, mem = home_and_mem
    (mem / "MEMORY.md").write_text(_POINTER, encoding="utf-8")

    res = _run(lint_repo, home, cache=tmp_path / "absent.md")

    assert res.returncode == 0
    assert "graph mode — no cached render yet" in res.stdout, res.stdout
    assert "hygiene issue" not in res.stdout, res.stdout


def test_graph_mode_render_stamp_follows_a_symlinked_cache(
    lint_repo: Path, home_and_mem: tuple[Path, Path], tmp_path: Path
) -> None:
    """gr804723 review: PRECIS_MEMORY_CACHE may itself be a symlink. Both
    stat flavours default to lstat, which would stamp the LINK's mtime; the
    render stamp must read the target's, as the old GNU `date -r FILE` did."""
    home, mem = home_and_mem
    (mem / "MEMORY.md").write_text(_POINTER, encoding="utf-8")
    target = tmp_path / "cache" / "memory-index.md"
    target.parent.mkdir()
    target.write_text("# Memory index\n\n- Alpha (me1) — x\n", encoding="utf-8")
    old = datetime.datetime(2020, 1, 2, 3, 4, tzinfo=datetime.UTC).timestamp()
    os.utime(target, (old, old))
    link = tmp_path / "cache-link.md"
    link.symlink_to(target)

    res = _run(lint_repo, home, cache=link)

    assert res.returncode == 0
    assert "cached 2020-01-02T03:04Z" in res.stdout, res.stdout


# ---------------------------------------------------------------------------
# graph mode over the node cache (`precis memory index --export-dir`)
# ---------------------------------------------------------------------------

_NO_NODES = "no node cache yet — scripts/hooks/session-start-memory.sh writes it"


@pytest.fixture
def graph_setup(
    lint_repo: Path, home_and_mem: tuple[Path, Path], tmp_path: Path
) -> tuple[Path, Path, Path, Path]:
    """(home, memory dir with a pointer MEMORY.md, cache, node dir)."""
    home, mem = home_and_mem
    (mem / "MEMORY.md").write_text(_POINTER, encoding="utf-8")
    cache = tmp_path / "cache" / "memory-index.md"
    cache.parent.mkdir()
    cache.write_text("# Memory index\n\n- Alpha (me1) — x\n", encoding="utf-8")
    nodes = tmp_path / "nodes"
    nodes.mkdir()
    return home, mem, cache, nodes


def test_graph_mode_flags_landed_and_payload_nodes_by_handle(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me464085.md").write_text(
        f"# Old campaign\n\nstate: SHIPPED. commit {sha} landed in main.\n",
        encoding="utf-8",
    )
    (nodes / "me464086.md").write_text(
        f"# Live work\n\nSHIPPED at {sha} but NEXT slice pending.\n", encoding="utf-8"
    )
    (nodes / "me464087.md").write_text(
        "# Recipe\n\n```\nrun this\n```\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0
    # gr503035: undated, marker-less landed node → currency suspect, not a
    # hygiene finding (suspects are listed, never problems).
    assert "currency suspect → me464085 (Old campaign)" in res.stdout, res.stdout
    assert "me464086" not in res.stdout, res.stdout  # open-work words keep it
    assert "payload-smell → me464087 (Recipe) (1 code fence(s)" in res.stdout
    assert 'create {"path": "memory/edit", "id": "me464087"}' in res.stdout, res.stdout
    assert "no `## Threads` heading" not in res.stdout, res.stdout
    assert "unindexed" not in res.stdout, res.stdout
    assert "memory-lint: 1 hygiene issue(s) above" in res.stdout, res.stdout
    assert "currency suspects: 1 " in res.stdout, res.stdout


def test_graph_mode_landed_scan_reads_only_threads_nodes_from_the_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    # A gotcha citing the sha of a landed fix is durable knowledge, not a
    # landed thread: with the export's _sections.tsv present, only `threads`
    # nodes are scanned.
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    body = f"state: SHIPPED. commit {sha} landed in main.\n"
    (nodes / "me464085.md").write_text(f"# Old campaign\n\n{body}", encoding="utf-8")
    (nodes / "me464160.md").write_text(f"# Fixed trap\n\n{body}", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        "me464085\tthreads\nme464160\tgotchas\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0
    assert "currency suspect → me464085 (Old campaign)" in res.stdout, res.stdout
    assert "me464160" not in res.stdout, res.stdout
    assert "memory-lint: ✓ clean (graph mode" in res.stdout, res.stdout


def test_graph_mode_currency_runs_over_the_nodes(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me464090.md").write_text(
        "# Stale anchor\n\nSee src/precis/not_a_real_file.py for the NEXT step.\n",
        encoding="utf-8",
    )
    (nodes / "me464091.md").write_text("# Fine\n\nNo anchors here.\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",))

    assert res.returncode == 0
    assert "not run in graph mode" not in res.stdout, res.stdout
    assert "— currency ledger (git+fs anchors; suspects only) —" in res.stdout
    assert "  me464090 (Stale anchor):" in res.stdout, res.stdout
    assert "path src/precis/not_a_real_file.py missing on main" in res.stdout
    assert "me464091" not in res.stdout, res.stdout
    assert (
        '1 memory node(s) with stale anchors — adjust via create {"path": "memory/edit"'
        in res.stdout
    ), res.stdout


def test_currency_skips_deleted_design_doc_recovery_anchor(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """gr548279: me474399 records a deletion, not a live path claim."""
    home, _mem, cache, nodes = graph_setup
    (nodes / "me474399.md").write_text(
        "# Design history\n\n"
        "The design doc `docs/backlog/open-namespace-teardown.md` was deleted "
        "in b02ad7e3c (recover via "
        "`git show b02ad7e3c^:docs/backlog/open-namespace-teardown.md`).\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",))

    assert res.returncode == 0, res.stderr
    assert "missing on main" not in res.stdout, res.stdout
    assert "historical (skipped): 1" in res.stdout, res.stdout
    assert "me474399: docs/backlog/open-namespace-teardown.md" in res.stdout
    assert "all git+fs anchors verify" in res.stdout, res.stdout


@pytest.mark.parametrize(
    "claim",
    [
        "`docs/missing.md` was deleted",
        "`docs/missing.md` was removed",
        "`docs/missing.md` was renamed",
        "`docs/missing.md` was moved",
        "`docs/missing.md` was retired",
        "Recover with `git show abcdef12:docs/missing.md`",
        "Inspect `git log -- docs/missing.md`",
        "Recover `abcdef12^:docs/missing.md`",
        "`docs/missing.md` (deleted)",
        "`docs/missing.md` (gone)",
    ],
)
def test_currency_path_history_is_sentence_scoped(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path], claim: str
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me90.md").write_text(
        f"# Anchors\n\n{claim}.\nSee `docs/live-missing.md` for the NEXT step.\n",
        encoding="utf-8",
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",)).stdout

    assert "path docs/missing.md missing on main" not in out, out
    assert "path docs/live-missing.md missing on main" in out, out
    assert "historical (skipped): 1" in out, out


def test_currency_checks_live_occurrence_of_a_historical_path(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me90.md").write_text(
        "# Anchors\n\n`docs/missing.md` was deleted.\nNEXT: read `docs/missing.md`.\n",
        encoding="utf-8",
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",)).stdout

    assert "path docs/missing.md missing on main" in out, out
    assert "historical (skipped): 1" in out, out


@pytest.mark.parametrize("noun", ["branch", "worktree"])
@pytest.mark.parametrize(
    "history", ["pruned", "landed as abcdef12", "squash", "squashed"]
)
def test_currency_branch_history_is_sentence_scoped(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    noun: str,
    history: str,
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me90.md").write_text(
        f"# Build\n\nThe {noun} `old-work` is recorded as {history}.\n"
        f"NEXT slice in {noun} `stranded-work`.\n",
        encoding="utf-8",
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",)).stdout

    assert "branch/worktree 'old-work' gone" not in out, out
    assert "branch/worktree 'stranded-work' gone" in out, out
    assert "historical (skipped): 1" in out, out
    assert "me90: old-work" in out, out


def test_currency_accepts_a_live_branch(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    _git(lint_repo, "branch", "live-work")
    (nodes / "me90.md").write_text(
        "# Build\n\nNEXT slice in branch `live-work`.\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",))

    assert res.returncode == 0, res.stderr
    assert "branch/worktree 'live-work' gone" not in res.stdout, res.stdout
    assert "historical (skipped): 0" in res.stdout, res.stdout
    assert "all git+fs anchors verify" in res.stdout, res.stdout


def test_currency_ignores_worktree_named_memory_links(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    # [[worktree-…]] is a memory slug, not a branch; a bare worktree name in
    # prose still counts.
    home, _mem, cache, nodes = graph_setup
    (nodes / "me464116.md").write_text(
        "# Build\n\nNEXT slice. See [[worktree-switch-breaks-subagent-bash]].\n",
        encoding="utf-8",
    )
    (nodes / "me464117.md").write_text(
        "# Other\n\nNEXT slice in worktree gone-away-tree.\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--currency",))

    assert res.returncode == 0
    assert "switch-breaks-subagent-bash" not in res.stdout, res.stdout
    assert "branch/worktree 'gone-away-tree' gone" in res.stdout, res.stdout


def test_graph_mode_sibling_check_scans_nodes_and_stamps(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    state = _sib_state(home)
    state.write_text("**2020-01-01** — old\n", encoding="utf-8")  # DUE
    (nodes / "me464092.md").write_text(
        "# Sibling\n\nSee ~/work/long-retired-sibling-repo for it.\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert "sibling-repo check: DUE" in res.stdout, res.stdout
    assert (
        "me464092: ~/work/long-retired-sibling-repo — no longer on disk" in res.stdout
    ), res.stdout
    # The stamp lands in the untracked cache log; no tracked file is dirtied
    # (the bug this pins: it blocked ship's primary ff).
    stamped = state.read_text(encoding="utf-8")
    assert stamped.startswith("**2020-01-01** — old\n"), stamped
    assert f"**{_today()}** — 1 stale path(s): me464092:" in stamped
    assert _git(lint_repo, "status", "--porcelain").stdout == ""


def _sib_state(home: Path) -> Path:
    """Where check 6 keeps its weekly-gate log (per-user cache, untracked)."""
    return home / ".cache" / "precis" / "memory-sibling-repos.log"


def test_sibling_check_in_window_cache_stamp_is_quiet(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    state = _sib_state(home)
    state.write_text(f"**{_today()}** — ✓ clean\n", encoding="utf-8")
    (nodes / "me464092.md").write_text("# x\n\nbody\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert "sibling-repo check: ok (last " + _today() in res.stdout, res.stdout
    assert "sibling-repo check: DUE" not in res.stdout, res.stdout
    assert state.read_text(encoding="utf-8") == f"**{_today()}** — ✓ clean\n"


def test_sibling_check_missing_cache_log_is_due(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    _sib_state(home).unlink()
    (nodes / "me464092.md").write_text("# x\n\nbody\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert "sibling-repo check: DUE (last never)" in res.stdout, res.stdout
    assert f"**{_today()}** — ✓ clean" in _sib_state(home).read_text(encoding="utf-8")


def test_sibling_check_stamps_the_cache_log_never_the_tracked_runbook(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """gr536400: findings print on stdout like every other lint line and the
    stamp appends to the untracked per-user cache log — the tracked runbook
    is never opened for writing, so the run leaves the worktree clean even
    when DUE. The read-only runbook makes an append attempt fail loudly."""
    home, mem = home_and_mem
    runbook = lint_repo / "docs" / "runbooks" / "memory-sibling-repos.md"
    runbook.chmod(0o444)
    state = _sib_state(home)
    state.write_text("**2020-01-01** — old\n", encoding="utf-8")  # DUE
    (mem / "MEMORY.md").write_text("- flat\n", encoding="utf-8")
    (mem / "env.md").write_text(
        "prod clone ~/work/long-retired-sibling-repo\n", encoding="utf-8"
    )

    res = _run(lint_repo, home)

    assert res.returncode == 0
    assert "sibling-repo check: DUE" in res.stdout, res.stdout
    assert (
        "env.md: ~/work/long-retired-sibling-repo — no longer on disk" in res.stdout
    ), res.stdout
    stamp = state.read_text(encoding="utf-8")
    assert "1 stale path(s): env.md:" in stamp
    runbook.chmod(0o644)
    assert not _git(lint_repo, "status", "--porcelain").stdout.strip()


def test_sibling_check_verifies_the_project_code_layout_verbatim(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """`~/work/project/code/<name>` — where the sibling checkouts live since
    the `~/work/projects/code/` move — must be existence-checked in full:
    left to the bare `~/work/<name>` alternative the match collapsed to
    `~/work/project`, which always exists, so a dead sibling under the
    current layout was never flagged. The finding quotes the path verbatim
    (the gr536400 plural-path report was real text, not a mis-parse)."""
    home, mem = home_and_mem
    state = _sib_state(home)
    state.write_text("**2020-01-01** — old\n", encoding="utf-8")  # DUE
    (mem / "MEMORY.md").write_text("- flat\n", encoding="utf-8")
    live = home / "work" / "project" / "code" / "real-sibling"
    live.mkdir(parents=True)
    # one line: check 11's home-path scan reports the first token per line,
    # keeping the live path out of that finding too
    (mem / "env.md").write_text(
        "prod clone ~/work/project/code/gone-sibling-repo and dev clone "
        "~/work/project/code/real-sibling\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home)

    assert "sibling-repo check: DUE" in res.stdout, res.stdout
    assert (
        "env.md: ~/work/project/code/gone-sibling-repo — no longer on disk"
        in res.stdout
    ), res.stdout
    assert "real-sibling" not in res.stdout, res.stdout


def test_graph_mode_with_a_missing_or_empty_node_cache_skips_with_one_line(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    state = _sib_state(home)
    state.write_text("**2020-01-01** — old\n", encoding="utf-8")  # DUE
    before = state.read_text(encoding="utf-8")

    for nodedir in (nodes, nodes / "absent"):  # empty, then missing
        res = _run(lint_repo, home, cache=cache, nodes=nodedir, args=("--currency",))
        assert res.returncode == 0
        assert res.stdout.count(_NO_NODES) == 1, res.stdout
        assert "landed thread" not in res.stdout, res.stdout
        assert "payload-smell" not in res.stdout, res.stdout
        assert "currency ledger" not in res.stdout, res.stdout
        assert "sibling-repo check" not in res.stdout, res.stdout
        assert "hygiene issue" not in res.stdout, res.stdout
        assert state.read_text(encoding="utf-8") == before  # nothing scanned, no stamp


def test_graph_mode_stray_write_check_compares_to_pre_cutover(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, mem, cache, nodes = graph_setup
    pre = mem / "MEMORY.md.pre-cutover"
    pre.write_text("- old index\n", encoding="utf-8")
    old = mem / "frozen-snapshot.md"
    old.write_text("snapshot\n", encoding="utf-8")
    stray = mem / "fleet-say-drops-first-line.md"
    stray.write_text("edited after the cutover\n", encoding="utf-8")
    log = mem / "memory_consolidation_log.md"
    log.write_text("2026-10-03 pass\n", encoding="utf-8")
    os.utime(pre, (1_700_000_000, 1_700_000_000))
    os.utime(old, (1_699_999_000, 1_699_999_000))  # older than the reference
    for f in (stray, log, mem / "MEMORY.md"):  # newer; the last two are exempt
        os.utime(f, (1_700_001_000, 1_700_001_000))

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0
    assert (
        "stray write → fleet-say-drops-first-line.md (edited after the cutover; "
        "the graph never reads it — port the body into its node by handle, then "
        "clear this with: touch -r " in res.stdout
    ), res.stdout
    assert "frozen-snapshot.md" not in res.stdout, res.stdout
    assert "stray write → memory_consolidation_log.md" not in res.stdout
    assert "stray write → MEMORY.md" not in res.stdout, res.stdout
    assert "memory-lint: 1 hygiene issue(s) above" in res.stdout, res.stdout

    pre.unlink()  # no reference point -> the check has nothing to compare
    res = _run(lint_repo, home, cache=cache, nodes=nodes)
    assert "stray write" not in res.stdout, res.stdout


def test_graph_mode_reconsolidation_due_names_the_graph_verbs(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, mem, cache, nodes = graph_setup
    (mem / "memory_consolidation_log.md").write_text(
        "2020-01-01 an old pass\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("reconsol"))
    assert "DUE (last 2020-01-01)" in line
    assert (
        'create {"path": "memory/edit"' in line
        and 'destroy {"path": "memory/delete"' in line
    )
    assert "topic files" not in line, line

    # file mode keeps the original wording
    (mem / "MEMORY.md").write_text("- flat\n", encoding="utf-8")
    res = _run(lint_repo, home)
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("reconsol"))
    assert 'create {"path": "memory/edit"' not in line, line
    assert "adjust / kill / promote-to-doc" in line


def test_file_mode_ignores_the_node_cache_and_the_stray_check(
    lint_repo: Path, home_and_mem: tuple[Path, Path], tmp_path: Path
) -> None:
    """Without the graph marker nothing reads the node dir, and a file newer
    than a leftover MEMORY.md.pre-cutover is not a finding."""
    home, mem = home_and_mem
    sha = _landed_sha(lint_repo)
    (mem / "MEMORY.md").write_text(
        "## Threads\n\n- some campaign — [detail](some-topic.md)\n", encoding="utf-8"
    )
    (mem / "some-topic.md").write_text(
        f"state: SHIPPED. commit {sha} landed in main.\n", encoding="utf-8"
    )
    pre = mem / "MEMORY.md.pre-cutover"
    pre.write_text("x\n", encoding="utf-8")
    os.utime(pre, (1_700_000_000, 1_700_000_000))
    nodes = tmp_path / "nodes"
    nodes.mkdir()
    (nodes / "me1.md").write_text("# N\n\n```\nx\n```\n", encoding="utf-8")

    res = _run(lint_repo, home, nodes=nodes)

    assert res.returncode == 0
    assert "currency suspect → some-topic.md" in res.stdout
    assert "stray write" not in res.stdout, res.stdout
    assert "me1" not in res.stdout, res.stdout
    assert "graph mode" not in res.stdout, res.stdout


# ---------------------------------------------------------------------------
# check 7 — retire candidates (listed only, both modes)
# ---------------------------------------------------------------------------


def _snapshot(d: Path) -> dict[str, tuple[bytes, int]]:
    return {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(d.glob("*.md"))
    }


def _age(p: Path, days: int) -> None:
    t = datetime.datetime.now(datetime.UTC).timestamp() - days * 86400
    os.utime(p, (t, t))


def test_retire_candidates_file_mode_lists_landed_and_stale_only(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    home, mem = home_and_mem
    sha = _landed_sha(lint_repo)
    # a REAL commit that is not an ancestor of main
    _git(lint_repo, "checkout", "-q", "-b", "side")
    (lint_repo / "x.txt").write_text("x\n", encoding="utf-8")
    _git(lint_repo, "add", "-A")
    _git(lint_repo, "commit", "-q", "-m", "side commit")
    side = _landed_sha(lint_repo)  # not landed: only its lettered-sha shape
    _git(lint_repo, "checkout", "-q", "main")
    (mem / "MEMORY.md").write_text(
        "## Threads\n- [a](done-thread.md)\n- [b](live-thread.md)\n", encoding="utf-8"
    )
    (mem / "done-thread.md").write_text(
        f"---\ntype: project\n---\nlanded in {sha}.\nNEXT: done\n", encoding="utf-8"
    )
    (mem / "live-thread.md").write_text(
        f"---\ntype: project\n---\nlanded {sha}; unlanded {side}.\nNEXT: done\n",
        encoding="utf-8",
    )
    (mem / "old-fact.md").write_text("durable fact\n", encoding="utf-8")
    _age(mem / "old-fact.md", 40)
    before = _snapshot(mem)

    res = _run(lint_repo, home)

    assert res.returncode == 0
    assert "retire candidate → done-thread.md: thread landed" in res.stdout, res.stdout
    assert "retire candidate → live-thread.md" not in res.stdout, res.stdout
    assert "retire candidate → old-fact.md: stale >30d (40d)" in res.stdout, res.stdout
    assert "retire candidates: 2 " in res.stdout, res.stdout
    assert _snapshot(mem) == before  # lists only; nothing modified


def test_retire_candidates_graph_mode_reads_the_node_cache(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me1.md").write_text(
        f"# Old campaign\n\nshipped at {sha}.\nNEXT = nothing\n", encoding="utf-8"
    )
    (nodes / "me2.md").write_text("# Gotcha\n\nold trap\n", encoding="utf-8")
    _age(nodes / "me2.md", 40)
    (nodes / "me3.md").write_text("# Fresh gotcha\n\nnew trap\n", encoding="utf-8")
    before = _snapshot(nodes)

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0
    assert "retire candidate → me1 (Old campaign): thread landed" in res.stdout
    assert "retire candidate → me2 (Gotcha): stale >30d (40d)" in res.stdout
    assert "me3" not in res.stdout, res.stdout
    assert "retire candidates: 2 " in res.stdout, res.stdout
    assert _snapshot(nodes) == before


def _days_ago(days: int) -> str:
    then = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    return then.strftime("%Y-%m-%d")


def test_graph_mode_stale_reads_the_manifest_date_not_the_export_mtime(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The export rewrites every file each session, so file mtimes are all
    # "now"; the manifest's updated column is the node's real age.
    home, _mem, cache, nodes = graph_setup
    now = datetime.datetime.now(datetime.UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    # Give BSD date a reference clock one second later than the age scan.
    # A date-only format would inherit that second and round 40d down to 39d.
    epoch = int(now.timestamp())
    # /usr/bin/date exists on GNU but not macOS (BSD lives at /bin/date);
    # resolve the real binary before PATH gains the stub's directory.
    real_date = shlex.quote(shutil.which("date") or "/bin/date")
    date = tmp_path / "date"
    date.write_text(
        "#!/bin/sh\n"
        f'if [ "$*" = +%s ]; then printf "%s\\n" {epoch}; exit; fi\n'
        f'if [ "$1 $2" = "-u -j" ]; then exec {real_date} -r {epoch + 1} "$@"; fi\n'
        f'exec {real_date} "$@"\n',
        encoding="utf-8",
    )
    date.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    (nodes / "me2.md").write_text("# Gotcha\n\nold trap\n", encoding="utf-8")
    (nodes / "me3.md").write_text("# Fresh gotcha\n\nnew trap\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        f"me2\tgotchas\t{now.date() - datetime.timedelta(days=40)}\t8\t8\t1\t0\t0\n"
        f"me3\tgotchas\t{now.date() - datetime.timedelta(days=1)}\t8\t8\t1\t0\t0\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "retire candidate → me2 (Gotcha): stale >30d (40d)" in res.stdout, res.stdout
    assert "me3" not in res.stdout, res.stdout


def test_graph_mode_retire_check_keys_on_the_threads_tag_not_the_title(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """gr489920: a node whose title contains "thread"/"campaign" but is not
    ``section:threads``-tagged must NOT be listed as a retire candidate —
    the landed heuristic keys on the manifest's section column (the tag),
    with a bare ``Left:``/``NEXT:`` line as the untagged fallback.
    ``section:reference``/``section:workflow`` nodes are skipped entirely,
    even when stale."""
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    today = _days_ago(0)
    # title-keyworded but tagged reference / workflow / untagged: no flag
    (nodes / "me60.md").write_text(
        f"# Thread triage notes\n\nlanded at {sha}.\n", encoding="utf-8"
    )
    (nodes / "me62.md").write_text(
        f"# The campaign protocol\n\nlanded at {sha}.\n", encoding="utf-8"
    )
    (nodes / "me63.md").write_text(
        f"# Old campaign\n\nshipped at {sha}.\n", encoding="utf-8"
    )
    # positive controls: tagged threads, and untagged but Left:-marked
    (nodes / "me61.md").write_text(
        f"# Done campaign\n\nLeft: none.\nlanded {sha}.\n", encoding="utf-8"
    )
    (nodes / "me64.md").write_text(
        f"# Review pass\n\nNEXT: done\nlanded {sha}.\n", encoding="utf-8"
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me60", "reference", today)
        + "\n"
        + _manifest_row("me61", "threads", today)
        + "\n"
        + _manifest_row("me62", "workflow", _days_ago(40))
        + "\n"
        + _manifest_row("me63", "", today)
        + "\n"
        + _manifest_row("me64", "", today)
        + "\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "retire candidate → me60" not in out, out  # reference, keyword title
    assert "retire candidate → me62" not in out, out  # workflow, 40d stale
    assert "retire candidate → me63" not in out, out  # untagged, keyword title
    assert "retire candidate → me61 (Done campaign): thread landed" in out, out
    assert "retire candidate → me64 (Review pass): thread landed" in out, out
    assert "retire candidates: 2 " in out, out


def test_graph_mode_flags_a_thread_node_untouched_14_days(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me2.md").write_text("# Old thread\n\nLeft: x\n", encoding="utf-8")
    (nodes / "me3.md").write_text("# Live thread\n\nLeft: y\n", encoding="utf-8")
    (nodes / "me4.md").write_text("# Old gotcha\n\ntrap\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        f"me2\tthreads\t{_days_ago(15)}\t8\t8\t1\t0\t0\n"
        f"me3\tthreads\t{_days_ago(13)}\t8\t8\t1\t0\t0\n"
        f"me4\tgotchas\t{_days_ago(15)}\t8\t8\t1\t0\t0\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert (
        "stale thread → me2 (Old thread) (15d untouched): retire, or move what "
        "matters to its docs/backlog/threads file / a gotcha / a todo" in res.stdout
    ), res.stdout
    assert "stale thread → me3" not in res.stdout, res.stdout
    assert "stale thread → me4" not in res.stdout, res.stdout  # not a thread


def test_graph_mode_unsectioned_manifest_is_a_finding_and_scans_every_node(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    # 2026-10-09: no node carried a section tag, so the threads-only scan
    # covered nothing and reported clean. A section node (`index`) alone does
    # not count as sectioning.
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me5.md").write_text(
        f"# Old campaign\n\nstate: SHIPPED. commit {sha} landed in main.\n",
        encoding="utf-8",
    )
    today = _days_ago(0)
    (nodes / "_sections.tsv").write_text(
        f"me4\tindex\t{today}\t8\t8\t1\t0\t0\nme5\t\t{today}\t8\t8\t1\t0\t0\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert "no memory node carries a section:<slug> tag" in res.stdout, res.stdout
    assert "currency suspect → me5 (Old campaign)" in res.stdout, res.stdout
    assert "memory-lint: 1 hygiene issue(s) above" in res.stdout, res.stdout


def test_graph_mode_flags_the_fisheye_shape_from_the_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    for h in ("me6", "me7", "me8", "me9"):
        (nodes / f"{h}.md").write_text(f"# Note {h}\n\nbody\n", encoding="utf-8")
    today = _days_ago(0)
    (nodes / "_sections.tsv").write_text(
        f"me1\tindex\t{today}\t17000\t4000\t150\t139\t1\n"  # section node, no file
        f"me6\tgotchas\t{today}\t9000\t4000\t2\t0\t0\n"
        f"me7\tgotchas\t{today}\t100\t100\t0\t0\t0\n"
        f"me8\tgotchas\t{today}\t100\t100\t3\t0\t2\n"
        f"me9\tgotchas\t{today}\t100\t100\t3\t0\t0\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    out = res.stdout
    assert "eye-truncated → me6 (Note me6): fisheye shows 4000 of 9000 chars" in out, (
        out
    )
    assert "eye-truncated → me1 (section node): fisheye shows 4000 of 17000" in out, out
    # a section:index hub lists its members uncapped: never "flat"
    assert "flat hub → me1" not in out, out
    assert "dead links → me1 (section node): 1 link(s)" in out, out
    assert "orphan → me7 (Note me7): no live links" in out, out
    assert "dead links → me8 (Note me8): 2 link(s)" in out, out
    assert "me9" not in out, out
    assert "memory-lint: 5 hygiene issue(s) above" in out, out


@pytest.mark.parametrize("child_count", [8, 9])
@pytest.mark.parametrize("parent_hub", ["me1", ""])
def test_graph_mode_distinguishes_subhub_from_other_link_overflow(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    child_count: int,
    parent_hub: str,
) -> None:
    """gr548270: count direct part-of children, not nearest-hub members."""
    home, _mem, cache, nodes = graph_setup
    today = _today()
    for handle in ("me2", "me3"):
        (nodes / f"{handle}.md").write_text("# Summary\n\nbody\n", encoding="utf-8")
    rows = [
        f"me1\tindex\t{today}\t4\t4\t1\t0\t0\t-\t0\t\t",
        f"me2\treference\t{today}\t4\t4\t{child_count + 1}\t{child_count - 8}\t0\t{parent_hub}\t0\t\t{parent_hub}",
        f"me3\treference\t{today}\t4\t4\t9\t1\t0\tme1\t0\t\tme1",
    ]
    # One direct child is already a sub-hub: its hub column is "-", but
    # its parent column still contributes to the summary's child count.
    rows += [
        f"me{100 + i}\t{'index' if i == 0 else 'reference'}\t{today}\t4\t4\t1\t0\t0\t{'-' if i == 0 else parent_hub}\t0\t\tme2"
        for i in range(child_count)
    ]
    (nodes / "_sections.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)
    out = res.stdout

    assert res.returncode == 0, res.stderr
    assert ("sub-hub without section:index → tag it: me2" in out) == (child_count > 8)
    if child_count > 8:
        assert (
            'create {"path": "memory/tag", "id": "me2", "add": ["section:index"]}'
            in out
        ), out
    assert "flat hub → me2" not in out, out
    assert "flat hub → me3" in out, out
    assert "prune weak links or route them through a hub node" in out, out


def test_graph_mode_hub_checks_from_the_hub_columns(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    for h in ("me11", "me12", "me13", "me14"):
        (nodes / f"{h}.md").write_text(f"# Note {h}\n\nbody\n", encoding="utf-8")
    today = _days_ago(0)
    rows = [f"me1\tindex\t{today}\t10\t10\t45\t0\t0\t-\t0"]  # 45 members
    # me11: hubless; me12: thread, hub has gotchas, none linked; me13: thread
    # with a qualified-by edge; me14: the hub's gotcha
    rows += [
        f"me11\tgotchas\t{today}\t10\t10\t1\t0\t0\t\t0",
        f"me12\tthreads\t{today}\t10\t10\t1\t0\t0\tme1\t0",
        f"me13\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t1",
        f"me14\tgotchas\t{today}\t10\t10\t2\t0\t0\tme1\t0",
    ]
    rows += [f"me{100 + i}\truns\t{today}\t10\t10\t1\t0\t0\tme1\t0" for i in range(42)]
    (nodes / "_sections.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "big hub → me1 (section node): 45 members — split into sub-hubs" in out, out
    assert "no hub → me11 (Note me11): not part-of any section:index hub" in out, out
    assert (
        'create {"path": "memory/link", "id": "me11", "target": "memory:<hub numeric id'
        in out
    ), out
    assert "unqualified thread → me12 (Note me12): hub me1 has gotchas" in out, out
    assert "unqualified thread → me13" not in out, out
    assert "no hub → me14" not in out and "no hub → me12" not in out, out


def test_graph_mode_skips_hub_checks_on_an_eight_column_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me6.md").write_text("# Note\n\nbody\n", encoding="utf-8")
    today = _days_ago(0)
    (nodes / "_sections.tsv").write_text(
        f"me6\tthreads\t{today}\t10\t10\t1\t0\t0\n", encoding="utf-8"
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout
    assert "no hub" not in out and "unqualified" not in out, out
    assert "memory-lint: ✓ clean" in out, out


def test_graph_mode_skips_the_shape_check_on_a_two_column_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    # an export from before the shape columns: sections only, no shape lint
    home, _mem, cache, nodes = graph_setup
    (nodes / "me6.md").write_text("# Note\n\nbody\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text("me6\tgotchas\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert "memory-lint: ✓ clean" in res.stdout, res.stdout


def test_graph_mode_flags_cold_nodes_from_the_access_column(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    for h in ("me21", "me22", "me23", "me24"):
        (nodes / f"{h}.md").write_text(f"# Note {h}\n\nbody\n", encoding="utf-8")
    old, today = _days_ago(90), _days_ago(0)
    (nodes / "_sections.tsv").write_text(
        f"me1\tindex\t{old}\t10\t10\t4\t0\t0\t-\t0\t\n"  # hubs are never cold
        f"me21\treference\t{old}\t10\t10\t1\t0\t0\tme1\t0\t\n"  # cold
        f"me22\treference\t{old}\t10\t10\t1\t0\t0\tme1\t0\t{today}\n"  # recalled
        f"me23\treference\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\n"  # updated
        f"me24\treference\t{old}\t10\t10\t1\t0\t0\tme1\t0\t{old}\n",  # cold
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert f"cold → me21 (Note me21): not recalled or updated since {old}" in out, out
    assert f"cold → me24 (Note me24): not recalled or updated since {old}" in out, out
    assert "cold → me22" not in out and "cold → me23" not in out, out
    assert "cold → me1 " not in out, out


def test_graph_mode_reports_open_review_todos_from_the_review_column(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    for h in ("me31", "me32", "me33"):
        (nodes / f"{h}.md").write_text(f"# Note {h}\n\nbody\n", encoding="utf-8")
    today, old = _days_ago(0), _days_ago(10)
    (nodes / "_sections.tsv").write_text(
        f"me1\tindex\t{today}\t10\t10\t4\t0\t0\t-\t0\t\t\t\n"
        f"me31\treference\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\t\ttd7:{today}\n"
        f"me32\treference\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\t\ttd8:{old}\n"
        f"me33\treference\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\t\t\n",
        encoding="utf-8",
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)
    out = res.stdout

    assert f"under review → me31 (Note me31): td7 (opened {today})" in out, out
    assert f"stalled review → me32 (Note me32): td8 open since {old}" in out, out
    assert "review → me33" not in out, out
    assert "memory-lint: 1 hygiene issue(s) above" in out, out  # only the stalled one


def test_unqualified_thread_inherits_parent_and_honours_gotchas_none(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    for h in ("me21", "me22", "me23", "me24", "me25"):
        (nodes / f"{h}.md").write_text(f"# Note {h}\n\nbody\n", encoding="utf-8")
    today = _days_ago(0)
    # cols: handle sec upd chars eye live hidden dead hub qual accessed parent review gnone
    rows = [
        f"me1\tindex\t{today}\t10\t10\t9\t0\t0\t-\t0",
        f"me20\tgotchas\t{today}\t10\t10\t2\t0\t0\tme1\t0",
        f"me21\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t1\t\tme1\t",
        f"me22\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t0\t\tme21\t",  # child of qualified
        f"me23\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t0\t\tme1\t\t1",  # gotchas:none
        f"me24\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t0\t\tme1\t",  # flagged
        f"me25\tthreads\t{today}\t10\t10\t2\t0\t0\tme1\t0\t\tme24\t",  # child of flagged
    ]
    (nodes / "_sections.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "unqualified thread → me24" in out, out
    for h in ("me21", "me22", "me23", "me25"):
        assert f"unqualified thread → {h}" not in out, out
    assert "tag gotchas:none" in out, out


def test_bare_next_heading_with_list_keeps_thread_open(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me31.md").write_text(
        f"# Old campaign\n\nshipped at {sha}.\n\nNEXT:\n\n1. do the thing\n2. more\n",
        encoding="utf-8",
    )
    (nodes / "me32.md").write_text(
        f"# Done campaign\n\nshipped at {sha}.\n\nNEXT:\n", encoding="utf-8"
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout
    assert "retire candidate → me31 (Old campaign): thread landed" not in out, out
    assert "retire candidate → me32 (Done campaign): thread landed" in out, out


# ---------------------------------------------------------------------------
# check 10: thread hygiene (gr485358) — prose-only supersedes + dup prefixes
# ---------------------------------------------------------------------------


def _manifest_row(
    handle: str, section: str, today: str, *, supersedes: str = ""
) -> str:
    """A 15-column _sections.tsv row quiet for every other check: recent
    update (check 9), one live neighbour + no dead/hidden (check 8), a hub
    (no-hub check), no review todo, not gotchas:none."""
    return (
        f"{handle}\t{section}\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\t\t\t0\t{supersedes}"
    )


@pytest.mark.parametrize("age_days", [91, 90, 89])
def test_graph_mode_reports_incidents_older_than_ninety_days(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    age_days: int,
) -> None:
    home, _mem, cache, nodes = graph_setup
    body = "# Worker outage\n\nCause remains uncertain; follow-up gr123.\n"
    node = nodes / "me80.md"
    node.write_text(body, encoding="utf-8")
    # Recent edits and a freshly exported file must not reset incident age.
    manifest = nodes / "_sections.tsv"
    snapshot = (
        _manifest_row("me80", "reference", _today())
        + f"\t{_days_ago(age_days)}\n"
        + _manifest_row("me81", "reference", _today())
        + "\t\n"  # Ordinary references have no incident creation date.
    )
    manifest.write_text(snapshot, encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    if age_days > 90:
        assert f"aged incident → me80 (Worker outage) ({age_days}d old)" in res.stdout
        assert "verify cause and fix" in res.stdout
        assert "never invent a fix" in res.stdout
    else:
        assert "aged incident → me80" not in res.stdout
    assert "aged incident → me81" not in res.stdout
    assert "incident age: skipped" not in res.stdout
    assert node.read_text(encoding="utf-8") == body
    assert manifest.read_text(encoding="utf-8") == snapshot


def test_graph_mode_skips_incident_age_for_legacy_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me80.md").write_text("# Incident narrative\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me80", "reference", _days_ago(91)) + "\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "incident age: skipped (legacy manifest" in res.stdout
    assert "aged incident →" not in res.stdout


def test_graph_mode_flags_a_prose_only_supersedes(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """ "Supersedes meN" in a body with no matching edge: the sweep keys off
    the edge, so the prose alone retires nothing — that's the finding."""
    home, _mem, cache, nodes = graph_setup
    today = _today()
    (nodes / "me51.md").write_text(
        "# Fleet wave\n\nLeft: land the parser. Supersedes me52 in spirit.\n",
        encoding="utf-8",
    )
    (nodes / "me52.md").write_text(
        "# Fleet wave old\n\nLeft: same work.\n", encoding="utf-8"
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me51", "threads", today)
        + "\n"
        + _manifest_row("me52", "threads", today)
        + "\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "prose-only supersedes → me51 (Fleet wave)" in out, out
    assert '"rel": "supersedes"' in out, out


def test_graph_mode_prose_supersedes_quiet_when_the_edge_exists(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    today = _today()
    (nodes / "me51.md").write_text(
        "# Fleet wave\n\nLeft: land the parser. Supersedes me52.\n",
        encoding="utf-8",
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me51", "threads", today, supersedes="me52") + "\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "prose-only supersedes" not in out, out


# ---------------------------------------------------------------------------
# gr503035 — the landed verdict must honour newer text (Left: / dated sections)
# ---------------------------------------------------------------------------


def _backdated_commit(repo: Path, days: int) -> str:
    """A main commit dated ``days`` ago — an old 'newest cited landing' the
    dated-section rule compares against."""
    when = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%S")
    env = _test_env(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    for attempt in range(50):
        (repo / f"old-{days}-{attempt}.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "-A"],
            cwd=str(repo),
            env=env,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-q", "-m", f"old {days} {attempt}"],
            cwd=str(repo),
            env=env,
            check=True,
            capture_output=True,
        )
        sha = _git(repo, "rev-parse", "--short=12", "HEAD").stdout.strip()
        if any(c in "abcdef" for c in sha):
            return sha
    pytest.fail("no backdated sha with a hex letter after 50 attempts")
    return ""


def test_gr503035_open_left_line_is_not_a_retire_candidate(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """A thread citing only landed shas but whose Left: names open work is
    neither a retire candidate nor a suspect — it declares itself live."""
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me90.md").write_text(
        f"# Live thread\n\nLeft: ship the next wave\n\nlanded {sha}.\n",
        encoding="utf-8",
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me90", "threads", _today()) + "\n", encoding="utf-8"
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "retire candidate → me90" not in out, out
    assert "landed thread → me90" not in out, out
    assert "currency suspect → me90" not in out, out


def test_gr503035_fresh_dated_section_is_a_currency_suspect(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """A dated section newer than the newest cited landing → currency
    suspect, never a retire line (the 2026-10-21 incident shape)."""
    home, _mem, cache, nodes = graph_setup
    old_sha = _backdated_commit(lint_repo, 40)
    (nodes / "me91.md").write_text(
        f"# Suspect thread\n\n## {_days_ago(5)} — latest wave state\n"
        f"landed {old_sha}.\n",
        encoding="utf-8",
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me91", "threads", _today()) + "\n", encoding="utf-8"
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "retire candidate → me91" not in out, out
    assert "landed thread → me91" not in out, out
    assert "currency suspect → me91 (Suspect thread)" in out, out
    assert "currency suspects: 1 " in out, out


def test_gr503035_dated_section_older_than_landing_retires(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """Newest dated section older than the newest cited landing AND older
    than 14 days → the retire verdict stands."""
    home, _mem, cache, nodes = graph_setup
    old_sha = _backdated_commit(lint_repo, 20)
    (nodes / "me92.md").write_text(
        f"# Done thread\n\n## {_days_ago(40)} — wrapped\nlanded {old_sha}.\n",
        encoding="utf-8",
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me92", "threads", _today()) + "\n", encoding="utf-8"
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "landed thread → me92 (Done thread)" in out, out
    assert "retire candidate → me92 (Done thread): thread landed" in out, out
    assert "currency suspect → me92" not in out, out


def test_gr503035_left_none_is_a_retire_candidate(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    sha = _landed_sha(lint_repo)
    (nodes / "me93.md").write_text(
        f"# Closed thread\n\nLeft: none\n\nlanded {sha}.\n", encoding="utf-8"
    )
    (nodes / "_sections.tsv").write_text(
        _manifest_row("me93", "threads", _today()) + "\n", encoding="utf-8"
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "retire candidate → me93 (Closed thread): thread landed" in out, out


def test_graph_mode_prose_supersedes_skips_a_pre_column_manifest(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """A cache exported before column 15 existed has nothing to check
    against — skip, don't flag."""
    home, _mem, cache, nodes = graph_setup
    today = _today()
    (nodes / "me51.md").write_text(
        "# Fleet wave\n\nLeft: work. Supersedes me52.\n", encoding="utf-8"
    )
    (nodes / "_sections.tsv").write_text(
        f"me51\tthreads\t{today}\t10\t10\t1\t0\t0\tme1\t0\t\t\t\t0\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "prose-only supersedes" not in out, out


def test_graph_mode_flags_two_threads_sharing_a_title_prefix(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    today = _today()
    (nodes / "me61.md").write_text(
        "# Fleet wave — 2026-10-13\n\nLeft: slice 1.\n", encoding="utf-8"
    )
    (nodes / "me62.md").write_text(
        "# fleet wave — 2026-10-14 15:04\n\nLeft: slice 2.\n", encoding="utf-8"
    )
    (nodes / "me63.md").write_text(
        "# Parser rewrite — 2026-10-14\n\nLeft: start.\n", encoding="utf-8"
    )
    (nodes / "_sections.tsv").write_text(
        "\n".join(_manifest_row(h, "threads", today) for h in ("me61", "me62", "me63"))
        + "\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "dup thread prefix → me61, me62 — 'fleet wave'" in out, out
    assert "me63" not in out.split("dup thread prefix")[1], out


def test_graph_mode_dup_prefix_ignores_non_threads_and_dateless_titles(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    today = _today()
    # same prefix but one is a runbook — not a thread duplicate
    (nodes / "me71.md").write_text(
        "# Fleet wave — 2026-10-13\n\nLeft: work.\n", encoding="utf-8"
    )
    (nodes / "me72.md").write_text(
        "# fleet wave — 2026-10-14\n\nThe recipe.\n", encoding="utf-8"
    )
    # a thread whose title is just a stamp has no prefix to share
    (nodes / "me73.md").write_text("# 2026-10-14\n\nLeft: work.\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        "\n".join(
            [
                _manifest_row("me71", "threads", today),
                _manifest_row("me72", "runbooks", today),
                _manifest_row("me73", "threads", today),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout

    assert "dup thread prefix" not in out, out


# ---------------------------------------------------------------------------
# --bands: one recency band per node (docs/backlog/context-memory-hierarchy.md
# S1). ACTIVE = updated or accessed < 7 d, or a thread with open-work words;
# SPENT = check 2's landed-thread oracle (threads only); else SETTLED.
# ---------------------------------------------------------------------------


def _band_row(
    handle: str, section: str, updated: str, hub: str, accessed: str = ""
) -> str:
    return (
        f"{handle}\t{section}\t{updated}\t10\t10\t1\t0\t0\t{hub}\t0\t{accessed}"
        f"\t{hub}\t\t0\t\n"
    )


def _band_setup(nodes: Path, sha: str) -> None:
    old = _days_ago(30)
    # A dated section older than the landing and 14d: the gr503035 retire rule.
    landed = f"## {old}\nstate: SHIPPED. commit {sha} landed in main.\n"
    bodies = {
        "me10": ("Fresh thread", "Left: land the parser.\n"),
        "me11": ("Landed campaign", landed),
        "me12": ("Fixed trap", landed),
        "me13": ("Recalled runbook", "Run the drill.\n"),
        "me14": ("Open thread", f"Shipped {sha}; NEXT slice pending.\n"),
        "me15": ("Quiet gotcha", "The pool resets at midnight.\n"),
    }
    for h, (title, body) in bodies.items():
        (nodes / f"{h}.md").write_text(f"# {title}\n\n{body}", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        _band_row("me10", "threads", _today(), "me1")
        + _band_row("me11", "threads", old, "me1")
        + _band_row("me12", "gotchas", old, "me2")
        + _band_row("me13", "runbooks", old, "me2", accessed=_days_ago(2))
        + _band_row("me14", "threads", old, "me1")
        + _band_row("me15", "gotchas", old, "me2", accessed=_days_ago(20)),
        encoding="utf-8",
    )


def _band_lines(out: str) -> list[str]:
    start = out.index("— bands")
    return [ln.strip() for ln in out[start:].splitlines()[1:] if ln.strip()]


def test_bands_report_one_band_per_node_grouped_by_hub(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    _band_setup(nodes, _landed_sha(lint_repo))

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--bands",))

    assert res.returncode == 0
    lines = _band_lines(res.stdout)
    hub1 = lines.index("hub me1")
    hub2 = lines.index("hub me2")
    # Within a hub: ACTIVE first, then SETTLED, SPENT last.
    assert lines[hub1 + 1 : hub1 + 4] == [
        "ACTIVE  me10 (Fresh thread)",
        "ACTIVE  me14 (Open thread)",
        "SPENT   me11 (Landed campaign)",
    ], res.stdout
    # A gotcha citing a landed sha is SETTLED, never SPENT; a recent recall
    # makes a node ACTIVE.
    assert lines[hub2 + 1 : hub2 + 4] == [
        "ACTIVE  me13 (Recalled runbook)",
        "SETTLED me12 (Fixed trap)",
        "SETTLED me15 (Quiet gotcha)",
    ], res.stdout
    assert "bands: 3 ACTIVE · 2 SETTLED · 1 SPENT" in res.stdout, res.stdout


def test_bands_report_is_opt_in_and_not_a_hygiene_issue(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    _band_setup(nodes, _landed_sha(lint_repo))

    plain = _run(lint_repo, home, cache=cache, nodes=nodes).stdout
    banded = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--bands",)).stdout

    assert "— bands" not in plain, plain
    # The band section adds lines, not findings: the hygiene count is unchanged.
    count = [ln for ln in plain.splitlines() if ln.startswith("memory-lint: ")][-1]
    assert count in banded, banded


def test_bands_short_manifest_and_no_hub_group_under_dash(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    # A pre-hub 3-column manifest: no hub, no access date; old → SETTLED.
    home, _mem, cache, nodes = graph_setup
    (nodes / "me10.md").write_text("# Alpha\n\nbody\n", encoding="utf-8")
    (nodes / "_sections.tsv").write_text(
        f"me10\tgotchas\t{_days_ago(30)}\n", encoding="utf-8"
    )

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--bands",))

    assert res.returncode == 0
    assert _band_lines(res.stdout)[:2] == ["hub -", "SETTLED me10 (Alpha)"], res.stdout
    assert "bands: 0 ACTIVE · 1 SETTLED · 0 SPENT" in res.stdout, res.stdout


def test_bands_without_a_manifest_says_so(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    (nodes / "me10.md").write_text("# Alpha\n\nbody\n", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes, args=("--bands",))

    assert res.returncode == 0
    assert "bands: no node manifest" in res.stdout, res.stdout


def _taxon_refs(nodes: Path, refs: list[dict[str, str]]) -> Path:
    snapshot = nodes / "_taxon_refs.json"
    snapshot.write_text(
        json.dumps({"root": "tn559460", "refs": refs}), encoding="utf-8"
    )
    return snapshot


def test_taxon_pointers_report_broken_path_in_one_run_without_edits(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    snapshot = _taxon_refs(
        nodes,
        [{"handle": "tn1", "title": "Broken", "pointer": "src/missing.py"}],
    )
    before = snapshot.read_bytes()
    status_before = _git(lint_repo, "status", "--porcelain").stdout

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "taxon pointers: tn559460 descendants (cached snapshot)" in res.stdout
    assert "missing path → tn1 (Broken): src/missing.py" in res.stdout
    assert "taxon pointers: 1 missing path(s), 0 unresolvable form(s)" in res.stdout
    assert snapshot.read_bytes() == before
    assert _git(lint_repo, "status", "--porcelain").stdout == status_before
    assert not (lint_repo / "src" / "missing.py").exists()


@pytest.mark.parametrize(
    "pointer",
    [
        "README.md",
        "README.md::Symbol",
        " README.md § Some section ",
        "README.md#heading",
        "scripts/memory-lint",
        "memory:me474312",
        "docs/roadmap.md",
    ],
)
def test_taxon_pointers_accept_paths_suffixes_and_nonfile_refs(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    pointer: str,
) -> None:
    home, _mem, cache, nodes = graph_setup
    _taxon_refs(nodes, [{"handle": "tn2", "title": "Valid", "pointer": pointer}])

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "taxon pointers: 0 missing path(s), 0 unresolvable form(s)" in res.stdout


@pytest.mark.parametrize(
    ("title", "pointer"),
    [
        ("origin", "precis.store.revision_context"),
        ("parking approximation", "catpath"),
        ("parking approximation", "../catpath/network.py::build_network"),
        ("parking approximation", "network.py::build_network"),
        ("Empty", ""),
    ],
)
def test_taxon_pointers_distinguish_unresolvable_forms_from_misses(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    title: str,
    pointer: str,
) -> None:
    home, _mem, cache, nodes = graph_setup
    _taxon_refs(nodes, [{"handle": "tn3", "title": title, "pointer": pointer}])

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert f"unresolvable form → tn3 ({title}):" in res.stdout
    assert "taxon pointers: 0 missing path(s), 1 unresolvable form(s)" in res.stdout
    assert "missing path → tn3" not in res.stdout


def test_taxon_pointers_missing_pointer_is_unresolvable(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    _taxon_refs(nodes, [{"handle": "tn4", "title": "No pointer"}])

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "unresolvable form → tn4 (No pointer):" in res.stdout
    assert "taxon pointers: 0 missing path(s), 1 unresolvable form(s)" in res.stdout


@pytest.mark.parametrize("pointer", ["pyproject.toml", "setup.py::main", "Makefile"])
def test_taxon_pointers_missing_checkout_root_files_are_misses(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    pointer: str,
) -> None:
    home, _mem, cache, nodes = graph_setup
    _taxon_refs(nodes, [{"handle": "tn7", "title": "Root file", "pointer": pointer}])

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert f"missing path → tn7 (Root file): {pointer.split('::')[0]}" in res.stdout
    assert "taxon pointers: 1 missing path(s), 0 unresolvable form(s)" in res.stdout


def test_taxon_pointers_run_without_a_harness_memory_directory(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path], tmp_path: Path
) -> None:
    _home, _mem, cache, nodes = graph_setup
    home = tmp_path / "no-harness-home"
    home.mkdir()
    _taxon_refs(nodes, [{"handle": "tn8", "title": "Broken", "pointer": "src/gone.py"}])

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "taxon pointers: 1 missing path(s), 0 unresolvable form(s)" in res.stdout
    assert "missing path → tn8 (Broken): src/gone.py" in res.stdout
    assert "no memory dir" in res.stdout


def test_taxon_pointers_missing_cache_skips_instead_of_claiming_clean(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "taxon pointers: skipped" in res.stdout
    assert "taxon pointers: 0 missing path(s)" not in res.stdout


def test_taxon_pointers_malformed_cache_is_advisory_and_unchanged(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, _mem, cache, nodes = graph_setup
    snapshot = nodes / "_taxon_refs.json"
    snapshot.write_text("{broken", encoding="utf-8")

    res = _run(lint_repo, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "taxon pointers: unavailable" in res.stdout
    assert "taxon pointers: 0 missing path(s)" not in res.stdout
    assert snapshot.read_text(encoding="utf-8") == "{broken"


def test_taxon_pointers_resolve_in_current_worktree_not_main(
    lint_repo: Path,
    graph_setup: tuple[Path, Path, Path, Path],
    tmp_path: Path,
) -> None:
    home, _mem, cache, nodes = graph_setup
    worktree = tmp_path / "pointer-checkout"
    _git(lint_repo, "worktree", "add", "-q", "-b", "pointer-checkout", str(worktree))
    (lint_repo / "docs" / "main-only.md").write_text("main", encoding="utf-8")
    (worktree / "docs" / "tree-only.md").write_text("tree", encoding="utf-8")
    _taxon_refs(
        nodes,
        [
            {"handle": "tn5", "title": "Tree", "pointer": "docs/tree-only.md"},
            {"handle": "tn6", "title": "Main", "pointer": "docs/main-only.md"},
        ],
    )

    res = _run(worktree, home, cache=cache, nodes=nodes)

    assert res.returncode == 0, res.stderr
    assert "missing path → tn6 (Main): docs/main-only.md" in res.stdout
    assert "missing path → tn5" not in res.stdout
    assert "taxon pointers: 1 missing path(s), 0 unresolvable form(s)" in res.stdout


def test_help_exits_before_any_scan(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    """gr634321: --help prints usage and does no lint work."""
    home, _mem = home_and_mem
    for flag in ("--help", "-h"):
        res = _run(lint_repo, home, args=(flag,))
        assert res.returncode == 0, res.stderr
        assert "usage: scripts/memory-lint" in res.stdout
        assert "WHOLE cached snapshot" in res.stdout
        assert "hygiene findings" not in res.stdout
        assert "reconsolidation:" not in res.stdout


def test_unknown_option_fails_before_work(
    lint_repo: Path, home_and_mem: tuple[Path, Path]
) -> None:
    home, _mem = home_and_mem
    res = _run(lint_repo, home, args=("--ref", "me1"))
    assert res.returncode == 2
    assert "unknown argument: --ref" in res.stderr
    assert res.stdout == ""


def test_graph_mode_reports_snapshot_provenance_and_flags_stale_exports(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    home, mem, cache, nodes = graph_setup
    body = nodes / "me1.md"
    body.write_text("# Alpha\n\nbody\n", encoding="utf-8")
    log = nodes / "me2.md"
    log.write_text("# memory_consolidation_log\n\n2020-01-01 old\n", encoding="utf-8")

    fresh = _run(lint_repo, home, cache=cache, nodes=nodes)
    assert "snapshot generated ~" in fresh.stdout, fresh.stdout
    assert "STALE/UNKNOWN" not in fresh.stdout, fresh.stdout
    assert "cached log may predate" not in fresh.stdout, fresh.stdout

    # An old file mtime is stale even though the directory mtime is fresh.
    old = time.time() - 3 * 86400
    for f in (body, log):
        os.utime(f, (old, old))
    stale = _run(lint_repo, home, cache=cache, nodes=nodes)
    assert "STALE/UNKNOWN snapshot" in stale.stdout, stale.stdout
    assert "candidate discovery" in stale.stdout, stale.stdout
    assert "NOT live verification" in stale.stdout, stale.stdout
    assert "cached log may predate" in stale.stdout, stale.stdout
    assert "✓ clean" not in stale.stdout, stale.stdout
    assert "DUE (last 2020-01-01)" in stale.stdout, stale.stdout


def test_graph_mode_notation_summary_flags_unquoted_canon_breaks_only(
    lint_repo: Path, graph_setup: tuple[Path, Path, Path, Path]
) -> None:
    """Check 16: one advisory summary line, quotes and `$$` exempt, not a problem."""
    home, mem, cache, nodes = graph_setup
    pkg = lint_repo / "src" / "precis" / "taproot"
    pkg.mkdir(parents=True)
    (lint_repo / "src" / "precis" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy(REPO_ROOT / "src/precis/taproot/notation.py", pkg / "notation.py")
    (nodes / "me1.md").write_text(
        "# Alpha\n\nArea is 3 cm^2 and the hybrid is $sp^2$.\n", encoding="utf-8"
    )
    (nodes / "me2.md").write_text(
        '# Beta\n\nThe paper says "3 cm^2" verbatim.\n\n$$\nE = a^2\n$$\n',
        encoding="utf-8",
    )
    out = _run(lint_repo, home, cache=cache, nodes=nodes).stdout
    assert "notation → 1 node(s) break precis-notation-canon" in out, out
    assert "me1 (" in out and "me2 (" not in out, out
    assert "AUDIT:notation" in out, out
