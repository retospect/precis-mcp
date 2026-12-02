"""The checked-gate selection (``scripts/impacted-tests``) stays honest.

``--checked`` / ``--selected`` are only useful if the selection actually
contains the tests a diff can red. This file is the ratchet (gr485791):

- every CONTRACT / PATH_MAP target exists (node ids resolved by ast);
- every PATH_MAP pattern still matches a live repo path — a dead pattern is
  a silently dropped coupling;
- every test file whose corpus refs cover a changed path is in the
  selection for that path — a new snapshot/table test that reads a corpus
  dir goes red here until the coupling is real;
- the five r35 escapees are each selected from their offender's diff.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests._script import load_script

_POSIX_MODULE_KEYS = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: impacted-tests mod2file keys do not resolve dotted module names from backslash paths on Windows",
)

REPO = Path(__file__).resolve().parent.parent
SEL_PATH = REPO / "scripts" / "impacted-tests"

# extension-less executable — hand SourceFileLoader an explicit loader, from
# a `.py`-suffixed COPY: pytest-testmon fingerprints executed files by
# extension and IndexErrors on one that has none (same trick as
# tests/test_coderef_structural.py).
_sel_copy = Path(tempfile.mkdtemp(prefix="select_tests_py_")) / "impacted_tests.py"
shutil.copyfile(SEL_PATH, _sel_copy)
# slots=True dataclasses look up __module__ in sys.modules.
sel: Any = load_script("impacted_tests", _sel_copy, register=True)


def _test_functions(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _resolve(target: str) -> tuple[Path, str | None]:
    file, _, node = target.partition("::")
    return REPO / file, node or None


@pytest.fixture(scope="module")
def selector() -> sel.Selector:
    return sel.Selector(REPO)


def test_contract_targets_exist() -> None:
    for t in sel.CONTRACT:
        path, node = _resolve(t)
        assert path.exists(), f"CONTRACT target missing: {t}"
        if node:
            assert node in _test_functions(path), f"CONTRACT node missing: {t}"


def test_path_map_targets_exist() -> None:
    for pat, targets in sel.PATH_MAP:
        assert targets, f"PATH_MAP pattern {pat!r} has no targets"
        for t in targets:
            path, node = _resolve(t)
            assert path.exists(), f"{pat!r} target missing: {t}"
            if node:
                assert node in _test_functions(path), f"{pat!r} node missing: {t}"


def test_path_map_patterns_match_something() -> None:
    # no git in the gate container — walk the tree instead of ls-files
    skip = {".git", ".venv", "node_modules", "__pycache__"}
    tracked: list[str] = []
    for dirpath, dirnames, filenames in os.walk(REPO):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            tracked.append(str(Path(dirpath, f).relative_to(REPO)))
    for pat, _ in sel.PATH_MAP:
        assert any(sel._pattern_covers(pat, f) for f in tracked), (
            f"PATH_MAP pattern {pat!r} matches nothing — dead coupling, drop it"
        )


@pytest.mark.timeout(
    900
)  # 233s local, CI slower: 480 killed the xdist worker (gr701511; was 181s x2.5, gr503084)
@pytest.mark.nightly(
    reason="177 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_every_corpus_ref_is_selectable(selector: sel.Selector) -> None:
    """Every repo path a test file reads must select that test when it
    changes — the snapshot/table/registry tests can never sit outside the
    selection. Excludes refs under tests/ (the changed-test-file rule
    covers those directly) and the repo root (a whole-tree scan is CONTRACT
    by definition)."""
    selector.build_corpus()
    misses: list[str] = []
    contract_files = {_resolve(t)[0] for t in sel.CONTRACT}
    # One select per distinct ref (~1500 reads, ~560 distinct): selection
    # depends only on the ref, not on which test reads it.
    selected: dict[str, set[str]] = {}
    for tpath, refs in selector.test_refs.items():
        trel = str(tpath.relative_to(REPO))
        for ref in refs:
            if ref == "tests" or ref.startswith("tests/"):
                continue
            if sel._is_full_trigger(ref):
                # harness/schema paths select everything (FULL) — coverage
                # is total by construction, no subset to prove here
                continue
            if ref not in selected:
                targets, _ = selector.select([ref])
                selected[ref] = {str(_resolve(t)[0].relative_to(REPO)) for t in targets}
            if trel not in selected[ref]:
                misses.append(f"{trel} reads {ref}")
    assert not misses, "corpus-coupled tests not reachable:\n" + "\n".join(
        sorted(misses)
    )


@pytest.mark.nightly(
    reason="77 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_second_select_does_not_reparse(
    selector: sel.Selector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr544126: the slow-lane scan re-read and re-parsed every selected
    file on every ``select()`` — the corpus ratchet's ~560 selects times
    its selection pushed the test past its timeout. A repeat select over
    the same files must not parse them again."""
    changed = ["src/precis/data/skills/precis-gardener-help.md"]
    targets, _ = selector.select(changed)
    assert targets, "expected a non-empty selection for the slow-lane scan"
    calls = 0
    real_parse = ast.parse

    def counting(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting)
    selector.select(changed)
    assert calls == 0, f"second select() re-parsed {calls} file(s)"


# The five r35 reds, by offender diff (gr485791). Python-only cases may be
# delegated to testmon when a map exists — `testmon or want in targets`.
R35_CASES = [
    # call-errors: advertised sort hint changed -> numeric browse sort test
    (["src/precis/tools/core.py"], "tests/test_numeric_browse_sort.py"),
    # ...and the same hint edited where it lives, with no core.py change
    (
        ["src/precis/handlers/_numeric_ref.py"],
        "tests/test_numeric_browse_sort.py",
    ),
    # call-errors: memory edit mode='append' -> audited mode table
    (["src/precis/handlers/memory.py"], "tests/test_mode_spec_parity.py"),
    # gardener: skill family 'maintenance' -> closed-set check
    (
        ["src/precis/data/skills/precis-gardener-help.md"],
        "tests/test_skill_refs.py",
    ),
    # h1-tunnel: new .hx example -> seam snapshot table
    (["hexfold/examples/tunnel_reservoirs.hx"], "tests/test_hexfold/test_seam.py"),
    # gardener: reviewed-blob pin edited -> mirror acceptance
    (["src/precis/utils/text.py"], "tests/test_memory_mirror_acceptance.py"),
]


@pytest.mark.parametrize(("changed", "want"), R35_CASES)
@pytest.mark.nightly(
    reason="287 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_r35_regressions_are_selected(selector: sel.Selector, changed, want) -> None:
    targets, testmon = selector.select(changed)
    if all(f.endswith(".py") for f in changed):
        assert (
            testmon
            or want in targets
            or any(t.startswith(want + "::") for t in targets)
        ), f"{want} not selected for {changed}"
    else:
        assert want in targets or any(t.startswith(want + "::") for t in targets), (
            f"{want} not selected for {changed}"
        )


@pytest.mark.nightly(
    reason="58 s untraced in the dev container (td804796) — under the "
    "coverage-db job's --cov-context=test tracing it outlived the 300 s "
    "default timeout and pytest-timeout killed worker gw2 (run 45648659197, "
    "gr804725): tests >=30 s run on the nightly FULL shape (the gate's soak "
    "also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_changed_test_file_selects_itself(selector: sel.Selector) -> None:
    targets, _ = selector.select(["tests/test_skill_prose.py"])
    assert "tests/test_skill_prose.py" in targets


@pytest.mark.nightly(
    reason="94 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_new_migration_selects_seed_classifier(selector: sel.Selector) -> None:
    """gr514386: a ``*/migrations/*.sql`` diff always selects the
    seeded-table classifier — the unclassified ``vault._key`` seed
    (migration 0239) rode a --quick land to a red release gate (r97)."""
    targets, _ = selector.select(["src/precis/migrations/9999_zz_fake.sql"])
    assert "tests/test_baseline_seed_tables.py" in targets


def test_seed_classifier_rides_contract_and_qland_lint() -> None:
    """gr514386: the classifier is DB-free and seconds — it must run on
    every lane a migration can take. The contract set covers --checked
    and ``test --selected`` on ANY diff (a SEED_TABLES/NOT_VOCAB edit
    unclassifies without touching a .sql), and ship's CODE_HYGIENE covers
    --quick, which runs no selected pytest at all."""
    node = "tests/test_baseline_seed_tables.py::test_every_seeded_table_is_classified"
    assert node in sel.CONTRACT
    ship = (REPO / "scripts" / "ship").read_text(encoding="utf-8")
    m = re.search(r"(?m)^\s*CODE_HYGIENE='([^']*)'", ship)
    assert m, "CODE_HYGIENE lint set not found in scripts/ship"
    assert node in m.group(1), (
        "ship --quick's lint must run the seed classifier — the r97 red "
        "came from exactly that lane"
    )


@_POSIX_MODULE_KEYS
@pytest.mark.nightly(
    reason="87 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_deleted_module_still_selects_importers(selector: sel.Selector) -> None:
    """A module deleted by the diff isn't in the file map anymore — its
    importers must still be selected (they break at import time)."""
    del selector.mod2file["precis.utils.link_target"]
    targets, testmon = selector.select(["src/precis/utils/link_target.py"])
    assert testmon or "tests/test_link_crud.py" in targets


@pytest.mark.nightly(
    reason="56 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_pcb_change_selects_workspace_pcb_local(selector: sel.Selector) -> None:
    """gr543576 / the r159 red: the pcb offline kernel's behavioural
    contract is tests/workspaces/test_pcb_local.py — a src/precis/pcb
    change must select it (path-map: the examples reach the engines
    through importlib, not an import edge). The file is wholly
    slow-marked, so the '-m not slow' gate lanes still collect 0 tests
    from it — the slow-lane note is what tells the caller that."""
    targets, testmon = selector.select(["src/precis/pcb/__init__.py"])
    assert (
        testmon
        or "tests/workspaces/test_pcb_local.py" in targets
        or any(t.startswith("tests/workspaces/test_pcb_local.py::") for t in targets)
    )
    assert sel._all_slow(REPO / "tests/workspaces/test_pcb_local.py")


@pytest.mark.nightly(
    reason="67.8 s for the untraced whole-repo selection locally. The coverage-db "
    "worker crashed in run 46774897447 (gr830684); run this assertion in the "
    "full matrix without coverage tracing."
)
def test_never_selects_everything(selector: sel.Selector) -> None:
    """A leaf-module diff must stay a fraction of the suite — the whole
    point of the mode is that it is cheaper than the full gate."""
    targets, _ = selector.select(["src/precis/utils/link_target.py"])
    all_tests = sorted((REPO / "tests").rglob("test_*.py"))
    assert targets != ["FULL"]
    assert len(targets) < len(all_tests) // 2
