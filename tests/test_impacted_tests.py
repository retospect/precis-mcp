"""Tests for ``scripts/impacted-tests`` — the one changed-files -> tests
selector behind ``scripts/ship --checked`` and ``scripts/test --selected``
(the release lane it was designed for is deferred).

Each test builds a tiny throwaway git repo (one src package, one tests/
dir) and asserts on the *selection set*: which rules fired, that nothing
below the always-include floor was narrowed away, and that the FULL
triggers (harness files) decline to pick a subset at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from tests._script import load_script

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "impacted-tests"


def _load() -> ModuleType:
    # Loaded from a `.py`-suffixed copy, not the dotless executable: testmon
    # fingerprints by extension and IndexErrors on a dotless file (gr450298)
    # — same convention as tests/test_last_gated_main_sha.py.
    tmp_copy = Path(tempfile.mkdtemp(prefix="impacted_tests_")) / "impacted_tests.py"
    shutil.copyfile(SCRIPT, tmp_copy)
    return load_script("impacted_tests", tmp_copy, register=True)


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    return _load()


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    cp = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return cp.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def toy_repo(tmp_path_factory: pytest.TempPathFactory, mod: ModuleType) -> Path:
    """Two-commit repo: v1 then a v2 touching one src fn + one test."""
    repo = tmp_path_factory.mktemp("selrepo")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")

    _write(
        repo,
        "src/pkg/__init__.py",
        "",
    )
    _write(
        repo,
        "src/pkg/core.py",
        "def compute(x):\n    return x + 1\n\n\ndef other(y):\n    return y\n",
    )
    _write(
        repo,
        "src/pkg/data/notes.txt",
        "v1 notes\n",
    )
    _write(repo, "src/pkg/migrations/0001_init.sql", "create table t (i int);\n")
    _write(
        repo,
        "tests/__init__.py",
        "",
    )
    _write(
        repo,
        "tests/test_core.py",
        "from pkg.core import compute\n\n\ndef test_compute():\n    assert compute(1) == 2\n",
    )
    _write(repo, "tests/test_other.py", "def test_other():\n    assert True\n")
    _write(repo, "pyproject.toml", "[project]\nname='x'\n")
    _write(repo, "docs/README.md", "# docs\n")
    # The rule-based sets (smoke, doc hygiene, migration battery) are
    # filtered to files that exist — provide them so the union is visible.
    for rel in (
        *mod.SMOKE_TESTS,
        *mod._DOCS_HYGIENE,
    ):
        _write(repo, rel, "def test_x():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "v1")
    return repo


def _commit(repo: Path, edits: dict[str, str]) -> str:
    for rel, text in edits.items():
        _write(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "v2")
    return _git(repo, "rev-parse", "HEAD")


def _sel(mod: ModuleType, repo: Path, base: str, head: str) -> dict:
    return mod.select(repo, base, head, None)


def test_changed_test_file_is_selected(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(
        toy_repo,
        {
            "tests/test_other.py": "def test_other():\n    assert 1 == 1\n",
        },
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    assert "tests/test_other.py" in res["files"]
    assert "tests/test_core.py" not in res["files"]


def test_src_change_selects_importer_and_named_tests(
    mod: ModuleType, toy_repo: Path
) -> None:
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 2\n\n\ndef other(y):\n    return y\n",
        },
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    assert "tests/test_core.py" in res["files"]


def test_spec_pin_names_select_their_tests(mod: ModuleType, toy_repo: Path) -> None:
    """gr599427 (comments 4–5): a spec-pin test names the changed
    spec/tuple attribute — no import edge, no file-name match. The
    pin tier in ``discover_tests`` selects it anyway."""
    _write(
        toy_repo,
        "src/pkg/spec_thing.py",
        "class Spec:\n    pass\n\n\nclass Thing:\n"
        '    spec = Spec()\n    edit_modes = ("a", "b")\n',
    )
    _write(
        toy_repo,
        "tests/test_spec_pin.py",
        'def test_modes_pin():\n    assert "edit_modes"\n',
    )
    _git(toy_repo, "add", "-A")
    _git(toy_repo, "commit", "-qm", "spec thing + pin")
    head = _commit(
        toy_repo,
        {
            "src/pkg/spec_thing.py": "class Spec:\n    pass\n\n\nclass Thing:\n"
            '    spec = Spec()\n    edit_modes = ("a", "b", "c")\n'
        },
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    assert "tests/test_spec_pin.py" in res["files"]


def test_full_trigger_runs_everything(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(toy_repo, {"pyproject.toml": "[project]\nname='y'\n"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "full"
    assert any("pyproject.toml" in r for r in res["full_because"])


def test_conftest_is_a_full_trigger(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(toy_repo, {"tests/conftest.py": "# x\n"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "full"


def test_migration_selects_migration_set(mod: ModuleType, toy_repo: Path) -> None:
    _write(toy_repo, "tests/test_migrate.py", "def test_m():\n    pass\n")
    _git(toy_repo, "add", "-A")
    _git(toy_repo, "commit", "-qm", "add mig test")
    head = _commit(
        toy_repo, {"src/pkg/migrations/0002_more.sql": "alter table t add j int;\n"}
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    assert "tests/test_migrate.py" in res["files"]
    assert "tests/test_core.py" not in res["files"]


def test_docs_only_selects_hygiene(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(toy_repo, {"docs/guide.md": "# g\n"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    # Doc hygiene plus the contract invariants (filtered to files that
    # exist in the toy repo) — docs can be corpus-coupled too.
    allowed = set(mod._DOCS_HYGIENE) | {
        t for t in mod.CONTRACT if (toy_repo / t.split("::", 1)[0]).is_file()
    }
    assert set(res["files"]) <= allowed
    assert res["files"]


def test_doc_path_covers_slash_command_docs(mod: ModuleType) -> None:
    """gr515142: .claude/commands/*.md is doc-shaped — a slash-command doc
    must not spoil docs-only classification."""
    assert mod._DOC_PATH.match(".claude/commands/qland.md")
    assert not mod._DOC_PATH.match(".claude/agents/coder.md")
    assert not mod._DOC_PATH.match(".claude/commands/nested/deep.md")


def test_slash_command_only_diff_selects_hygiene(
    mod: ModuleType, toy_repo: Path
) -> None:
    head = _commit(toy_repo, {".claude/commands/run.md": "# run\n"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    allowed = set(mod._DOCS_HYGIENE) | {
        t for t in mod.CONTRACT if (toy_repo / t.split("::", 1)[0]).is_file()
    }
    assert set(res["files"]) <= allowed
    assert res["files"]


def test_unknown_data_file_gets_smoke_floor(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(toy_repo, {"src/pkg/data/blob.bin": "\x00\x01"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert res["mode"] == "selected"
    assert set(mod.SMOKE_TESTS) <= set(res["files"])


def test_text_scan_finds_fixture_consumers(mod: ModuleType, toy_repo: Path) -> None:
    _write(
        toy_repo,
        "tests/test_fixture_reader.py",
        "def test_fx():\n    assert open('src/pkg/data/notes.txt').read()\n",
    )
    _git(toy_repo, "add", "-A")
    _git(toy_repo, "commit", "-qm", "reader")
    head = _commit(toy_repo, {"src/pkg/data/notes.txt": "v2 notes\n"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert "tests/test_fixture_reader.py" in res["files"]


def test_output_is_deterministic(mod: ModuleType, toy_repo: Path) -> None:
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 3\n\n\ndef other(y):\n    return y\n"
        },
    )
    a = _sel(mod, toy_repo, f"{head}^", head)
    b = _sel(mod, toy_repo, f"{head}^", head)
    assert a["files"] == b["files"]


def test_stale_coverage_db_falls_back(mod: ModuleType, toy_repo: Path) -> None:
    """A manifest older than the base commit must not feed measured hits."""
    db = toy_repo / ".coverage"
    db.write_bytes(b"")
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    (toy_repo / ".coverage.precis.json").write_text(
        json.dumps({"created_at": old, "files": {"x": "y"}}), encoding="utf-8"
    )
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 4\n\n\ndef other(y):\n    return y\n"
        },
    )
    cdb = mod.load_coverage(toy_repo, db, f"{head}^")
    assert cdb.state == "stale"


# ---------------------------------------------------------------------------
# Worktree family (the --checked / --selected protocol)
# ---------------------------------------------------------------------------


def test_stdin_mode_emits_testmon_protocol(
    mod: ModuleType, toy_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """--stdin speaks the checked wire protocol: `testmon=N` then targets."""
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("tests/test_core.py\n"))
    assert mod.main(["--root", str(toy_repo), "--stdin"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "testmon=0"
    assert "tests/test_core.py" in lines[1:]


def test_stdin_mode_full_is_bare(
    mod: ModuleType, toy_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A harness change in --stdin mode prints FULL alone — the caller
    (ship --checked) decides what refusing looks like."""
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("pyproject.toml\n"))
    assert mod.main(["--root", str(toy_repo), "--stdin"]) == 0
    assert capsys.readouterr().out.strip() == "FULL"


def test_worktree_selector_picks_changed_test_and_map(
    mod: ModuleType, toy_repo: Path
) -> None:
    """Selector.select: changed test file + PATH_MAP coupling surface in the
    (targets, testmon) worktree answer."""
    sel = mod.Selector(toy_repo)
    targets, testmon = sel.select(["tests/test_core.py"])
    assert "tests/test_core.py" in targets
    assert testmon is False  # the toy repo carries no .testmondata map


def test_worktree_selector_smoke_floor(mod: ModuleType, toy_repo: Path) -> None:
    sel = mod.Selector(toy_repo)
    targets, _ = sel.select(["src/pkg/data/blob.bin"])
    assert set(mod.SMOKE_TESTS) <= set(targets)


def test_migration_path_map_via_worktree_mode(mod: ModuleType, toy_repo: Path) -> None:
    """**/migrations/** selects the PATH_MAP couplings plus the migration
    battery, whichever exist in the tree."""
    _write(toy_repo, "tests/test_migrate.py", "def test_m():\n    pass\n")
    sel = mod.Selector(toy_repo)
    targets, _ = sel.select(["src/pkg/migrations/0009_x.sql"])
    assert "tests/test_migrate.py" in targets


def test_measured_lookup_maps_lines_to_test_files(mod: ModuleType) -> None:
    """contexts_by_lineno -> test files; ``lines=None`` means the whole file."""

    class _FakeData:
        def contexts_by_lineno(self, path: str) -> dict[int, list[str]]:
            return {
                2: ["tests/test_a.py::test_x|"],
                9: ["tests/test_b.py::test_y|setup"],
            }

    cdb = mod.CoverageDB("ok", "fake", data=_FakeData())
    assert mod.measured_tests(cdb, "src/pkg/core.py", {2}) == {"tests/test_a.py"}
    assert mod.measured_tests(cdb, "src/pkg/core.py", None) == {
        "tests/test_a.py",
        "tests/test_b.py",
    }
    assert mod.measured_tests(cdb, "src/pkg/core.py", {99}) == set()


def test_verify_file_matches_base_blob_hash(mod: ModuleType, toy_repo: Path) -> None:
    """Manifest hash vs the BASE blob — a file that moved since the run is
    unverified and goes static."""
    head = _git(toy_repo, "rev-parse", "HEAD")
    raw = mod._blob(toy_repo, head, "src/pkg/core.py")
    assert raw is not None
    good = hashlib.sha256(raw).hexdigest()
    cdb = mod.CoverageDB(
        "ok",
        "fake",
        manifest={"src/pkg/core.py": good, "src/pkg/other.py": "deadbeef"},
    )
    assert mod.verify_file(cdb, toy_repo, head, "src/pkg/core.py") == "src/pkg/core.py"
    assert mod.verify_file(cdb, toy_repo, head, "src/pkg/other.py") is None
    assert mod.verify_file(cdb, toy_repo, head, "src/pkg/absent.py") is None


def test_helper_modules_are_not_offered_as_targets(
    mod: ModuleType, toy_repo: Path
) -> None:
    """gr515323: the affected-importers tier offered non-collectable helper
    modules (tests/_*.py) as pytest targets — dead weight in the arg list.
    They may still count as affected, they just cannot be targets."""
    _write(toy_repo, "tests/_helper.py", "import pkg.core\n")
    _git(toy_repo, "add", "-A")
    _git(toy_repo, "commit", "-qm", "helper")
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 5\n\n\ndef other(y):\n    return y\n"
        },
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert "tests/_helper.py" not in res["files"]
    assert "tests/test_core.py" in res["files"]


def test_absent_coverage_db_names_fetch_db(mod: ModuleType, toy_repo: Path) -> None:
    """gr515323: a static-only selection must say WHY it is wide and name
    the narrowing path — the notes are the only place a caller learns
    --fetch-db exists."""
    head = _commit(toy_repo, {"src/pkg/data/blob2.bin": "\x02"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert any("--fetch-db" in n for n in res["notes"]), res["notes"]


def test_branch_new_test_file_is_always_selected(
    mod: ModuleType, toy_repo: Path
) -> None:
    """gr524268: a test file added on the branch must be in the selection
    even when the changed-file map handed to the selector misses it — a
    ds-allow red escaped ``--selected`` exactly that way. Committed (diff
    vs main), renamed (an `R` entry is outside the AM filter), and
    untracked-inside-a-new-dir (porcelain collapses the dir to ``?? dir/``)
    all count; a committed-but-worktree-deleted file must not be offered."""
    _git(toy_repo, "switch", "-qc", "selwork")
    try:

        def files() -> set[str]:
            # A changes map naming none of them — the bug's input shape. A
            # fresh Selector each call: branch_tests() is memoized per map.
            return set(
                mod._select(
                    toy_repo,
                    {"docs/README.md": "M"},
                    base=None,
                    head=None,
                    db=None,
                    maps=mod.Selector(toy_repo),
                )["files"]
            )

        _write(toy_repo, "tests/test_branch_new.py", "def test_new():\n    pass\n")
        _git(toy_repo, "add", "-A")
        _git(toy_repo, "commit", "-qm", "new branch test")
        _write(
            toy_repo,
            "tests/newdir/test_untracked.py",
            "def test_untracked():\n    pass\n",
        )
        assert "tests/test_branch_new.py" in files()
        assert "tests/newdir/test_untracked.py" in files()
        # A renamed branch test is an `R` diff entry — outside the AM filter,
        # so --no-renames must expand it to D+A for the new path to surface.
        _git(toy_repo, "mv", "tests/test_other.py", "tests/test_moved_elsewhere.py")
        _git(toy_repo, "commit", "-qm", "rename test")
        assert "tests/test_moved_elsewhere.py" in files()
        # Committed on the branch but deleted in the working tree: the AM
        # diff still names it — the is_file filter keeps it unoffered.
        (toy_repo / "tests/test_branch_new.py").unlink()
        assert "tests/test_branch_new.py" not in mod.Selector(toy_repo).branch_tests()
        assert "tests/test_branch_new.py" not in files()
    finally:
        _git(toy_repo, "switch", "-q", "main")


def test_all_slow_mark_detection(mod: ModuleType, tmp_path: Path) -> None:
    """``_all_slow`` is the slow-lane note's truth: a module ``pytestmark``,
    an every-test-decorated file and a marked class all count; one
    unmarked test — or no tests — does not."""

    def w(name: str, text: str) -> Path:
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        return p

    assert mod._all_slow(
        w(
            "a.py",
            "import pytest\npytestmark = pytest.mark.slow\n\ndef test_x():\n    pass\n",
        )
    )
    assert mod._all_slow(
        w(
            "b.py",
            "import pytest\n\n@pytest.mark.slow\ndef test_x():\n    pass\n\n"
            "@pytest.mark.nightly(reason='r')\ndef test_y():\n    pass\n",
        )
    )
    assert mod._all_slow(
        w(
            "c.py",
            "import pytest\n\n@pytest.mark.slow\nclass TestA:\n"
            "    def test_x(self):\n        pass\n",
        )
    )
    assert mod._all_slow(
        w(
            "c2.py",
            "import pytest\npytestmark = [pytest.mark.slow, pytest.mark.db]\n\n"
            "def test_x():\n    pass\n",
        )
    )
    assert not mod._all_slow(
        w(
            "d.py",
            "import pytest\n\n@pytest.mark.slow\ndef test_x():\n    pass\n\n"
            "def test_y():\n    pass\n",
        )
    )
    assert not mod._all_slow(w("e.py", "def test_x():\n    pass\n"))
    assert not mod._all_slow(w("f.py", "x = 1\n"))


def test_slow_marked_target_is_flagged(mod: ModuleType, toy_repo: Path) -> None:
    """gr543576 / r159: a selected target whose every test is slow-marked
    collects 0 tests under the '-m not slow' lanes — the note is the only
    place the checked lane's caller learns the selection was voided."""
    _write(
        toy_repo,
        "tests/test_slow_core.py",
        "import pytest\n\npytestmark = pytest.mark.slow\n\n"
        "from pkg.core import compute\n\n\ndef test_slow():\n    assert compute(1)\n",
    )
    _write(
        toy_repo,
        "tests/test_partial.py",
        "import pytest\n\nfrom pkg.core import compute\n\n\n"
        "@pytest.mark.slow\ndef test_a():\n    assert compute(1)\n\n\n"
        "def test_b():\n    assert compute(2)\n",
    )
    _git(toy_repo, "add", "-A")
    _git(toy_repo, "commit", "-qm", "slow tests")
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 7\n\n\ndef other(y):\n    return y\n"
        },
    )
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert "tests/test_slow_core.py" in res["files"]
    assert "tests/test_partial.py" in res["files"]
    note = next((n for n in res["notes"] if n.startswith("slow-lane")), "")
    assert "tests/test_slow_core.py" in note
    assert "tests/test_partial.py" not in note


def test_near_suite_selection_is_flagged(
    mod: ModuleType, toy_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr515323: a selection that IS most of the suite is still emitted
    (unsure widens) but must say so — it is not a usable selector."""
    monkeypatch.setattr(mod, "NEAR_SUITE_MIN", 1)
    monkeypatch.setattr(mod, "NEAR_SUITE_FRAC", 0.5)
    head = _commit(toy_repo, {"src/pkg/data/blob3.bin": "\x03"})
    res = _sel(mod, toy_repo, f"{head}^", head)
    assert any("near the whole suite" in n for n in res["notes"]), res["notes"]


# ---------------------------------------------------------------------------
# Coverage completeness & --fetch-db (gr8889226; fake gh, no network)
# ---------------------------------------------------------------------------


def _make_real_cov_db(db: Path, rel: str, ctx: str, lines: list[int]) -> None:
    import coverage

    data = coverage.CoverageData(basename=str(db))
    data.set_context(ctx)
    data.add_lines({rel: lines})
    data.write()


def test_load_coverage_accepts_complete_and_refuses_partial(
    mod: ModuleType, toy_repo: Path, tmp_path: Path
) -> None:
    """gr8889226: only manifests with explicit complete=True and partial=False
    are usable. Partial or unmarked manifests return state='partial' so the
    selector falls back to static rules. Failed test node ids recorded on a
    COMPLETE manifest are carried on CoverageDB.failed_tests and treated as
    UNKNOWN by measured_tests."""
    head = _git(toy_repo, "rev-parse", "HEAD")
    raw = mod._blob(toy_repo, head, "src/pkg/core.py")
    assert raw is not None
    digest = hashlib.sha256(raw).hexdigest()
    fresh = (
        (datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    )

    # Complete manifest (with failed_tests node ids under tracer) -> ok
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    _make_real_cov_db(
        ok_dir / ".coverage",
        "src/pkg/core.py",
        "tests/test_core.py::test_compute|run",
        [1, 2],
    )
    (ok_dir / ".coverage.precis.json").write_text(
        json.dumps(
            {
                "version": 1,
                "created_at": fresh,
                "complete": True,
                "partial": False,
                "shards": {
                    "expected": 10,
                    "completed": list(range(1, 11)),
                    "incomplete": [],
                },
                "failed_tests": [
                    "tests/test_flaky.py::test_one",
                    "tests/test_flaky.py::test_two",
                ],
                "files": {"src/pkg/core.py": digest},
            }
        ),
        encoding="utf-8",
    )
    cdb_ok = mod.load_coverage(toy_repo, ok_dir / ".coverage", head)
    assert cdb_ok.state == "ok"
    assert "2 failed/errored test(s) treated as unknown" in cdb_ok.note
    assert cdb_ok.failed_tests == frozenset(
        {"tests/test_flaky.py::test_one", "tests/test_flaky.py::test_two"}
    )

    # Explicit partial manifest -> refused (state='partial')
    part_dir = tmp_path / "partial"
    part_dir.mkdir()
    _make_real_cov_db(
        part_dir / ".coverage",
        "src/pkg/core.py",
        "tests/test_core.py::test_compute|run",
        [1, 2],
    )
    (part_dir / ".coverage.precis.json").write_text(
        json.dumps(
            {
                "version": 1,
                "created_at": fresh,
                "complete": False,
                "partial": True,
                "partial_reason": "shard 4: shard artifact missing",
                "shards": {
                    "expected": 10,
                    "completed": [1, 2, 3, 5, 6, 7, 8, 9, 10],
                    "incomplete": [4],
                },
                "files": {"src/pkg/core.py": digest},
            }
        ),
        encoding="utf-8",
    )
    cdb_part = mod.load_coverage(toy_repo, part_dir / ".coverage", head)
    assert cdb_part.state == "partial"
    assert "shard 4" in cdb_part.note

    # Fresh manifest missing explicit complete/partial flags -> refused
    unmarked_dir = tmp_path / "unmarked"
    unmarked_dir.mkdir()
    _make_real_cov_db(
        unmarked_dir / ".coverage",
        "src/pkg/core.py",
        "tests/test_core.py::test_compute|run",
        [1, 2],
    )
    (unmarked_dir / ".coverage.precis.json").write_text(
        json.dumps(
            {"version": 1, "created_at": fresh, "files": {"src/pkg/core.py": digest}}
        ),
        encoding="utf-8",
    )
    cdb_unmarked = mod.load_coverage(toy_repo, unmarked_dir / ".coverage", head)
    assert cdb_unmarked.state == "partial"


def test_failed_tests_in_complete_manifest_are_treated_as_unknown(
    mod: ModuleType, toy_repo: Path, tmp_path: Path
) -> None:
    """gr8889226: tests recorded in manifest['failed_tests'] are excluded from
    measured_tests (a failed test's coverage is not evidence) while passing
    tests remain measured and static rules still decide for the failed tests."""
    import coverage

    class _FakeData:
        def contexts_by_lineno(self, path: str) -> dict[int, list[str]]:
            return {
                2: [
                    "tests/test_pass.py::test_ok|run",
                    "tests/test_fail.py::test_flaky|run",
                ],
                3: ["tests/test_fail.py::test_flaky|setup"],
            }

    cdb = mod.CoverageDB(
        "ok",
        "fake",
        data=_FakeData(),
        failed_tests=frozenset({"tests/test_fail.py::test_flaky"}),
    )
    assert mod.measured_tests(cdb, "src/pkg/core.py", {2}) == {"tests/test_pass.py"}
    assert mod.measured_tests(cdb, "src/pkg/core.py", {3}) == set()
    assert mod.measured_tests(cdb, "src/pkg/core.py", None) == {"tests/test_pass.py"}

    # End-to-end through select(): a failed test's measured context is ignored,
    # while static rules still select it if statically coupled, and passing
    # measured-only tests are still selected via measured coverage.
    head = _commit(
        toy_repo,
        {
            "src/pkg/core.py": "def compute(x):\n    return x + 11\n\n\ndef other(y):\n    return y\n"
        },
    )
    base = f"{head}^"
    raw = mod._blob(toy_repo, base, "src/pkg/core.py")
    assert raw is not None
    digest = hashlib.sha256(raw).hexdigest()
    fresh = (
        (datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    )

    cov_dir = tmp_path / "e2e"
    cov_dir.mkdir()
    data = coverage.CoverageData(basename=str(cov_dir / ".coverage"))
    data.set_context("tests/test_other.py::test_passing_dynamic|run")
    data.add_lines({"src/pkg/core.py": [1, 2]})
    data.set_context("tests/test_core.py::test_compute|run")
    data.add_lines({"src/pkg/core.py": [1, 2]})
    data.write()
    (cov_dir / ".coverage.precis.json").write_text(
        json.dumps(
            {
                "version": 1,
                "created_at": fresh,
                "complete": True,
                "partial": False,
                "failed_tests": ["tests/test_core.py::test_compute"],
                "files": {"src/pkg/core.py": digest},
            }
        ),
        encoding="utf-8",
    )
    res = mod.select(toy_repo, base, head, cov_dir / ".coverage")
    assert res["coverage"] == "ok"
    # Passing dynamic test came from measured coverage
    assert "tests/test_other.py" in res["files"]
    assert any("measured coverage" in r for r in res["files"]["tests/test_other.py"])
    # Failed test was NOT credited to measured coverage — static rules selected it
    assert "tests/test_core.py" in res["files"]
    assert not any("measured coverage" in r for r in res["files"]["tests/test_core.py"])


def test_measured_tests_handles_pipe_inside_parametrized_nodeid(
    mod: ModuleType, toy_repo: Path, tmp_path: Path
) -> None:
    """Fix #2: pytest node ids can contain ``|`` inside parametrized values
    (e.g. ``test_caption_dressings_bind[FIGURE 3 | Atomic structure...]``).
    Stripping only the trailing pytest-cov phase suffix preserves the full
    node id so ``failed_tests`` matches and suppresses false measured hits."""
    import coverage

    pipe_nodeid = (
        "tests/ingest/test_marker.py::TestMatchCaptions::"
        "test_caption_dressings_bind[FIGURE 3 | Atomic structure of the interface.]"
    )

    class _FakeData:
        def contexts_by_lineno(self, path: str) -> dict[int, list[str]]:
            return {
                1: [f"{pipe_nodeid}|run"],
                2: [f"{pipe_nodeid}|setup"],
                3: [f"{pipe_nodeid}|teardown"],
            }

    cdb_failed = mod.CoverageDB(
        "ok", "fake", data=_FakeData(), failed_tests=frozenset({pipe_nodeid})
    )
    assert mod.measured_tests(cdb_failed, "src/pkg/orphan.py", {1}) == set()
    assert mod.measured_tests(cdb_failed, "src/pkg/orphan.py", {2}) == set()
    assert mod.measured_tests(cdb_failed, "src/pkg/orphan.py", None) == set()

    cdb_passing = mod.CoverageDB("ok", "fake", data=_FakeData())
    assert mod.measured_tests(cdb_passing, "src/pkg/orphan.py", {1}) == {
        "tests/ingest/test_marker.py"
    }

    # End-to-end through select(): a file with zero static coupling whose ONLY
    # measured coverage hit came from the failed pipe-containing test must
    # NOT accept that hit and must fall back to the smoke floor.
    marker_test = toy_repo / "tests" / "ingest" / "test_marker.py"
    marker_test.parent.mkdir(parents=True, exist_ok=True)
    marker_test.write_text("def test_placeholder(): pass\n", encoding="utf-8")
    _commit(
        toy_repo,
        {
            "src/pkg/unreferenced.py": "def lonely(v):\n    return v + 1\n",
            "tests/ingest/test_marker.py": "def test_placeholder(): pass\n",
        },
    )
    head = _commit(
        toy_repo,
        {"src/pkg/unreferenced.py": "def lonely(v):\n    return v + 2\n"},
    )
    base = f"{head}^"
    raw = mod._blob(toy_repo, base, "src/pkg/unreferenced.py")
    assert raw is not None
    digest = hashlib.sha256(raw).hexdigest()
    fresh = (
        (datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    )

    cov_dir = tmp_path / "pipe_e2e"
    cov_dir.mkdir()
    data = coverage.CoverageData(basename=str(cov_dir / ".coverage"))
    data.set_context(f"{pipe_nodeid}|run")
    data.add_lines({"src/pkg/unreferenced.py": [1, 2]})
    data.write()
    (cov_dir / ".coverage.precis.json").write_text(
        json.dumps(
            {
                "version": 1,
                "created_at": fresh,
                "complete": True,
                "partial": False,
                "failed_tests": [pipe_nodeid],
                "files": {"src/pkg/unreferenced.py": digest},
            }
        ),
        encoding="utf-8",
    )
    res = mod.select(toy_repo, base, head, cov_dir / ".coverage")
    assert res["coverage"] == "ok"
    assert "tests/ingest/test_marker.py" not in res["files"]
    assert any("widened to smoke" in n for n in res["notes"])


def _artifact_entry(
    run_id: int,
    created_at: str,
    *,
    branch: str = "main",
    expired: bool = False,
    name: str = "precis-coverage-db",
    art_id: int | None = None,
) -> dict:
    return {
        "id": art_id if art_id is not None else run_id * 10,
        "name": name,
        "expired": expired,
        "created_at": created_at,
        "workflow_run": {
            "id": run_id,
            "head_branch": branch,
        },
    }


def _fake_gh_runner(
    *,
    artifact_pages: list[list[dict]],
    artifacts: dict[str, tuple[bytes, dict] | None],
    seen_calls: list[list[str]],
    download_errors: dict[str, tuple[int, str]] | None = None,
    total_count: int | None = None,
):
    """Build a subprocess.run replacement serving fake ``gh`` responses.

    Strictly validates ``gh run download`` flags against GitHub CLI 2.106's
    supported options (``-n/--name``, ``-D/--dir``, ``-p/--pattern``) so
    unsupported flags like ``--clobber`` fail exactly as real ``gh`` does.
    """
    computed_total = (
        total_count if total_count is not None else sum(len(p) for p in artifact_pages)
    )

    def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        seen_calls.append(list(cmd))
        assert cmd[0] == "gh", cmd
        if cmd[1:2] == ["api"]:
            endpoint = cmd[2]
            parsed = urllib.parse.urlsplit(endpoint)
            assert parsed.path == "repos/{owner}/{repo}/actions/artifacts", endpoint
            qs = urllib.parse.parse_qs(parsed.query)
            assert qs.get("name") == ["precis-coverage-db"], endpoint
            page = int(qs.get("page", ["1"])[0])
            items = artifact_pages[page - 1] if 1 <= page <= len(artifact_pages) else []
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"total_count": computed_total, "artifacts": items}),
                stderr="",
            )
        if cmd[1:3] == ["run", "download"]:
            run_id: str | None = None
            art_name: str | None = None
            dest: Path | None = None
            i = 3
            while i < len(cmd):
                tok = cmd[i]
                if tok in ("-n", "--name"):
                    art_name = cmd[i + 1]
                    i += 2
                elif tok in ("-D", "--dir"):
                    dest = Path(cmd[i + 1])
                    i += 2
                elif tok in ("-p", "--pattern"):
                    i += 2
                elif tok.startswith("-"):
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr=f"unknown flag: {tok}"
                    )
                elif run_id is None:
                    run_id = tok
                    i += 1
                else:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr=f"unexpected argument: {tok}"
                    )
            assert run_id is not None and dest is not None
            assert art_name == "precis-coverage-db"
            if download_errors and run_id in download_errors:
                rc, err_msg = download_errors[run_id]
                return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=err_msg)
            art = artifacts.get(run_id)
            if art is None:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="no valid artifacts found"
                )
            db_bytes, manifest = art
            dest.mkdir(parents=True, exist_ok=True)
            (dest / ".coverage").write_bytes(db_bytes)
            if manifest is not None:
                (dest / ".coverage.precis.json").write_text(
                    json.dumps(manifest), encoding="utf-8"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected gh invocation: {cmd}")

    return _run


def test_fetch_db_picks_newest_complete_and_skips_partial_and_failed_run_ok(
    mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """gr8889226: --fetch-db enumerates unexpired ``precis-coverage-db``
    artifacts on ``main``, skips newer partial/unmarked runs, downloads into a
    fresh staging dir without unsupported ``--clobber``, and atomically
    publishes the newest COMPLETE artifact."""
    calls: list[list[str]] = []
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[
                [
                    _artifact_entry(300, "2026-12-11T05:23:00Z"),
                    _artifact_entry(250, "2026-12-10T12:00:00Z"),
                    _artifact_entry(200, "2026-12-09T05:23:00Z"),
                ]
            ],
            artifacts={
                "300": (
                    b"db-300",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": False,
                        "partial": True,
                        "files": {"a": "1"},
                    },
                ),
                "250": (
                    b"db-250",
                    {
                        "version": 1,
                        "created_at": now,
                        "db_sha256": hashlib.sha256(b"db-250").hexdigest(),
                        "complete": True,
                        "partial": False,
                        "failed_tests": ["tests/test_flaky.py::test_one"],
                        "files": {"a": "250"},
                    },
                ),
                "200": (
                    b"db-200",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": True,
                        "partial": False,
                        "files": {"a": "200"},
                    },
                ),
            },
            seen_calls=calls,
        ),
    )

    cache = tmp_path / "cache"
    assert mod._fetch_db(cache) == 0
    assert (cache / "current").is_symlink()
    assert (cache / ".coverage").read_bytes() == b"db-250"
    installed = json.loads(
        (cache / ".coverage.precis.json").read_text(encoding="utf-8")
    )
    assert installed["complete"] is True
    assert installed["partial"] is False
    assert installed["files"] == {"a": "250"}
    out = capsys.readouterr().out
    assert "run 250" in out
    assert "(complete)" in out
    # Download tried 300 then 250, stopped before 200, and never passed --clobber
    dl_calls = [c for c in calls if c[1:3] == ["run", "download"]]
    assert [c[3] for c in dl_calls] == ["300", "250"]
    assert all("--clobber" not in c for c in dl_calls)


def test_fetch_db_rejects_clobber_and_surfaces_download_error(
    mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Fix #1: ``gh run download`` must not pass unsupported ``--clobber``, and
    non-zero download errors must be surfaced on stderr rather than discarded."""
    calls: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[[_artifact_entry(501, "2026-12-11T05:23:00Z")]],
            artifacts={},
            download_errors={
                "501": (1, "HTTP 403: resource not accessible by integration")
            },
            seen_calls=calls,
        ),
    )

    cache = tmp_path / "cache"
    assert mod._fetch_db(cache) == 1
    err = capsys.readouterr().err
    assert "HTTP 403: resource not accessible by integration" in err
    assert "501" in err
    dl_calls = [c for c in calls if c[1:3] == ["run", "download"]]
    assert len(dl_calls) == 1
    assert "--clobber" not in dl_calls[0]


def test_fetch_db_refuses_all_partial_and_preserves_existing_cache(
    mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """When every recent run is partial or missing precis-coverage-db,
    --fetch-db exits 1 and leaves any previously cached DB intact."""
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / ".coverage").write_bytes(b"existing-good-db")
    (cache / ".coverage.precis.json").write_text(
        '{"complete": true, "partial": false, "files": {"k": "v"}}', encoding="utf-8"
    )

    calls: list[list[str]] = []
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[
                [
                    _artifact_entry(401, "2026-12-11T05:23:00Z"),
                    _artifact_entry(400, "2026-12-10T05:23:00Z"),
                ]
            ],
            artifacts={
                "401": None,  # uploaded precis-coverage-db-partial instead
                "400": (
                    b"db-400-partial",
                    {
                        "version": 1,
                        "created_at": now,
                        "partial": True,
                        "files": {"a": "1"},
                    },
                ),
            },
            seen_calls=calls,
        ),
    )

    assert mod._fetch_db(cache) == 1
    # Existing cache was NOT clobbered by staging
    assert (cache / ".coverage").read_bytes() == b"existing-good-db"
    err = capsys.readouterr().err
    assert "no unexpired main run carried a complete" in err
    assert "400" in err


def test_fetch_db_finds_complete_dispatch_behind_many_non_full_dispatches_and_pages(
    mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #6: enumerating unexpired ``precis-coverage-db`` artifacts across
    pages ensures newer non-full dispatches never hide a complete dispatch,
    and paging continues past expired / non-main / partial pages."""
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    # 1. Even if 5+ newer non-full dispatches ran after run 260 (which ran
    #    after the older scheduled run 200), non-full dispatches produce no
    #    `precis-coverage-db` artifact so run 260 is picked ahead of 200.
    calls_1: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[
                [
                    _artifact_entry(260, "2026-12-11T10:00:00Z"),
                    _artifact_entry(200, "2026-12-11T05:23:00Z"),
                ]
            ],
            artifacts={
                "260": (
                    b"db-260-dispatch",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": True,
                        "partial": False,
                        "files": {"a": "260"},
                    },
                ),
                "200": (
                    b"db-200-schedule",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": True,
                        "partial": False,
                        "files": {"a": "200"},
                    },
                ),
            },
            seen_calls=calls_1,
        ),
    )
    cache1 = tmp_path / "cache1"
    assert mod._fetch_db(cache1) == 0
    assert (cache1 / ".coverage").read_bytes() == b"db-260-dispatch"

    # 2. Multi-page enumeration: page 1 holds only non-main, expired, and
    #    legacy partial artifacts; page 2 holds the newest complete main run.
    calls_2: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[
                [
                    _artifact_entry(
                        310, "2026-12-11T09:00:00Z", branch="feature/not-main"
                    ),
                    _artifact_entry(305, "2026-12-11T08:00:00Z", expired=True),
                    _artifact_entry(302, "2026-12-11T07:00:00Z"),
                ],
                [
                    _artifact_entry(180, "2026-12-10T05:23:00Z"),
                ],
            ],
            artifacts={
                "302": (
                    b"db-302-partial",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": False,
                        "partial": True,
                        "files": {"a": "302"},
                    },
                ),
                "180": (
                    b"db-180-page2",
                    {
                        "version": 1,
                        "created_at": now,
                        "complete": True,
                        "partial": False,
                        "files": {"a": "180"},
                    },
                ),
            },
            seen_calls=calls_2,
        ),
    )
    cache2 = tmp_path / "cache2"
    assert mod._fetch_db(cache2) == 0
    assert (cache2 / ".coverage").read_bytes() == b"db-180-page2"
    api_calls = [c[2] for c in calls_2 if c[1:2] == ["api"]]
    assert any("page=1" in u for u in api_calls)
    assert any("page=2" in u for u in api_calls)


def test_fetch_db_publishes_atomically_and_verifies_db_sha256(
    mod: ModuleType, toy_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #5: immutable run directories swapped via ONE ``os.replace`` on
    ``cache/current`` prevent interleaved fetchers from mixing run A's DB with
    run B's manifest, keep concurrent readers pinned to one snapshot, and
    ``db_sha256`` rejects mismatched flat pairs."""
    real_run = subprocess.run
    head = _git(toy_repo, "rev-parse", "HEAD")
    raw = mod._blob(toy_repo, head, "src/pkg/core.py")
    assert raw is not None
    file_digest = hashlib.sha256(raw).hexdigest()
    fresh = (
        (datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    )

    # Build two distinct real SQLite coverage DBs (run 100 and run 200)
    db100_path = tmp_path / "src100.coverage"
    _make_real_cov_db(
        db100_path, "src/pkg/core.py", "tests/test_a.py::test_100|run", [1]
    )
    db100_bytes = db100_path.read_bytes()
    man100 = {
        "version": 1,
        "created_at": fresh,
        "db_sha256": hashlib.sha256(db100_bytes).hexdigest(),
        "complete": True,
        "partial": False,
        "failed_tests": ["tests/test_only_100.py::test_fail"],
        "files": {"src/pkg/core.py": file_digest},
    }

    db200_path = tmp_path / "src200.coverage"
    _make_real_cov_db(
        db200_path, "src/pkg/core.py", "tests/test_b.py::test_200|run", [2]
    )
    db200_bytes = db200_path.read_bytes()
    man200 = {
        "version": 1,
        "created_at": fresh,
        "db_sha256": hashlib.sha256(db200_bytes).hexdigest(),
        "complete": True,
        "partial": False,
        "failed_tests": ["tests/test_only_200.py::test_fail"],
        "files": {"src/pkg/core.py": file_digest},
    }

    cache = tmp_path / "cache"

    # Seed cache once (steady-state symlinks now exist)
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[[_artifact_entry(100, "2026-12-10T05:23:00Z")]],
            artifacts={"100": (db100_bytes, man100)},
            seen_calls=[],
        ),
    )
    assert mod._fetch_db(cache) == 0

    # 1. Steady-state interleaved fetchers: run fetcher B right after fetcher A's
    #    first os.replace. Steady-state publication uses ONE os.replace (on
    #    `cache/current`), so the cache is NEVER left with mixed DB + manifest.
    real_replace = os.replace
    replaces_a: list[str] = []
    interleaved = False

    def _run_fetcher_b() -> None:
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            _fake_gh_runner(
                artifact_pages=[[_artifact_entry(200, "2026-12-11T05:23:00Z")]],
                artifacts={"200": (db200_bytes, man200)},
                seen_calls=[],
            ),
        )
        assert mod._fetch_db(cache) == 0

    def _hooked_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        nonlocal interleaved
        real_replace(src, dst)
        if not interleaved and Path(dst).parent == cache:
            replaces_a.append(Path(dst).name)
            interleaved = True
            _run_fetcher_b()

    monkeypatch.setattr(
        mod.subprocess,
        "run",
        _fake_gh_runner(
            artifact_pages=[[_artifact_entry(100, "2026-12-10T05:23:00Z")]],
            artifacts={"100": (db100_bytes, man100)},
            seen_calls=[],
        ),
    )
    monkeypatch.setattr(mod.os, "replace", _hooked_replace)
    assert mod._fetch_db(cache) == 0
    monkeypatch.setattr(mod.os, "replace", real_replace)

    assert replaces_a == ["current"]
    # Final published DB and manifest MUST come from the same run (both 200)
    final_db = (cache / ".coverage").read_bytes()
    final_man = json.loads(
        (cache / ".coverage.precis.json").read_text(encoding="utf-8")
    )
    assert hashlib.sha256(final_db).hexdigest() == final_man["db_sha256"]
    assert final_db == db200_bytes
    assert final_man["failed_tests"] == ["tests/test_only_200.py::test_fail"]

    # 2. Concurrent reader pinned to snapshot: flip `cache/current` from run 200
    #    back to run 100 AFTER `_load_manifest` runs inside `load_coverage`.
    #    Because `load_coverage` resolved `current` once up front, it still
    #    reads run 200's DB paired with run 200's manifest.
    monkeypatch.setattr(mod.subprocess, "run", real_run)
    real_load_manifest = mod._load_manifest
    flipped = False

    def _flip_during_read(db_path: Path, **kw: object) -> object:
        nonlocal flipped
        res = real_load_manifest(db_path, **kw)
        if not flipped:
            flipped = True
            monkeypatch.setattr(
                mod.subprocess,
                "run",
                _fake_gh_runner(
                    artifact_pages=[[_artifact_entry(100, "2026-12-10T05:23:00Z")]],
                    artifacts={"100": (db100_bytes, man100)},
                    seen_calls=[],
                ),
            )
            try:
                assert mod._fetch_db(cache) == 0
            finally:
                monkeypatch.setattr(mod.subprocess, "run", real_run)
        return res

    monkeypatch.setattr(mod, "_load_manifest", _flip_during_read)
    cdb = mod.load_coverage(toy_repo, cache / ".coverage", head)
    monkeypatch.setattr(mod, "_load_manifest", real_load_manifest)
    assert flipped is True
    assert cdb.state == "ok"
    assert cdb.failed_tests == frozenset({"tests/test_only_200.py::test_fail"})
    assert mod.measured_tests(cdb, "src/pkg/core.py", None) == {"tests/test_b.py"}

    # 3. Defense-in-depth: a mismatched flat DB + manifest pair is refused via db_sha256
    mixed_dir = tmp_path / "mixed"
    mixed_dir.mkdir()
    (mixed_dir / ".coverage").write_bytes(db200_bytes)
    (mixed_dir / ".coverage.precis.json").write_text(
        json.dumps(man100), encoding="utf-8"
    )
    cdb_mixed = mod.load_coverage(toy_repo, mixed_dir / ".coverage", head)
    assert cdb_mixed.state == "unverified"
    assert "sha256" in cdb_mixed.note
