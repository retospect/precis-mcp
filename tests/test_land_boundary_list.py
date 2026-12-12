"""The land boundary list (gr8888659): what the host executes at a land.

``src/precis/data/land-boundary.ere`` is a security boundary — the paths
the host executes, or that configure what the host executes, when a land
runs. land_slice refuses a factory land touching one and resets them around
the gate; FACTORY's pretest reads the same file. It is NOT ship's
``HARNESS_DIFF``, which is a routing rule (which diffs take the pre-merge
``--remote`` path; Reto's ruling). These tests keep the two apart and in
order: the routing list is a subset of the boundary; the boundary holds
FACTORY's interim pattern (widen, never narrow); and it covers every file
``scripts/test`` sources or runs.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from precis.plans import pr_class
from precis.workers.job_types import land_slice

REPO = Path(__file__).resolve().parent.parent
LIST = REPO / "src" / "precis" / "data" / "land-boundary.ere"

#: FACTORY's interim pretest pattern (scratch/factory-pretest.sh, 10 Dec),
#: split at its top-level alternation.
_FACTORY = (
    "^scripts/",
    "^docker/",
    "Dockerfile",
    r"compose[^/]*\.ya?ml$",
    r"(^|/)conftest\.py$",
    r"^pyproject\.toml$",
    r"^uv\.lock$",
    r"^\.github/",
    "^Makefile$",
    r"\.envrc$",
)


def _patterns() -> list[str]:
    return [
        ln.strip()
        for ln in LIST.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


#: Paths each routing glob covers, for the subset check: the glob itself
#: made concrete, and a nested name under a ``*``.
def _routing_samples(glob: str) -> list[str]:
    return [glob.replace("*", "x"), glob.replace("*", "a/b.yml")]


def test_ships_routing_list_is_a_subset_of_the_boundary() -> None:
    """Everything that must go --remote is certainly host-executed at a
    land, so the boundary can only be the wider list."""
    assert pr_class.HARNESS_PATTERNS  # ship's HARNESS_DIFF case, pinned by
    # tests/test_pr_intake.py::test_harness_patterns_match_ship_harness_diff
    for glob in pr_class.HARNESS_PATTERNS:
        for path in _routing_samples(glob):
            assert fnmatch.fnmatchcase(path, glob), (glob, path)
            assert land_slice.boundary_hits([path]) == [path], (glob, path)


def test_the_lander_reads_this_list() -> None:
    assert land_slice.LAND_BOUNDARY_LIST.resolve() == LIST.resolve()
    assert [p.pattern for p in land_slice.boundary_patterns()] == _patterns()


def test_every_pattern_compiles_as_python_and_posix_ere() -> None:
    """``grep -E`` and Python both read the file: no lookaround, no ``\\d``."""
    for pat in _patterns():
        re.compile(pat)
        assert not re.search(r"\(\?|\\[dDsSwWbB]", pat), pat


def test_the_list_covers_factorys_pattern() -> None:
    """Widen, never narrow: every path FACTORY's pretest refuses, the list
    refuses too."""
    samples = {
        "^scripts/": "scripts/x",
        "^docker/": "docker/x",
        "Dockerfile": "deploy/Dockerfile.gpu",
        r"compose[^/]*\.ya?ml$": "deploy/docker-compose.override.yml",
        r"(^|/)conftest\.py$": "tests/a/conftest.py",
        r"^pyproject\.toml$": "pyproject.toml",
        r"^uv\.lock$": "uv.lock",
        r"^\.github/": ".github/workflows/x.yml",
        "^Makefile$": "Makefile",
        r"\.envrc$": "sub/.envrc",
    }
    assert set(samples) == set(_FACTORY)
    for pat, path in samples.items():
        assert re.search(pat, path), (pat, path)
        assert land_slice.boundary_hits([path]) == [path], path


def test_the_host_loaded_gate_rule_is_a_boundary_change() -> None:
    """scripts/ship-wait executes ci_gate.py on the host as part of the land
    decision, so a change to it is boundary code (and only that exact path)."""
    path = "src/precis/plans/ci_gate.py"
    assert land_slice.boundary_hits([path]) == [path]
    assert land_slice.boundary_hits(["src/precis/plans/ci_gate.pyx"]) == []
    assert land_slice.boundary_hits(["x/src/precis/plans/ci_gate.py"]) == []


def test_tracked_bytecode_is_a_boundary_change() -> None:
    """A planted .pyc can run instead of pinned source, and a tracked file
    under an ignored __pycache__ passes the pristine check: any bytecode path
    is boundary, a plain .py beside it is not."""
    bytecode = [
        "src/precis/plans/__pycache__/ci_gate.cpython-313.pyc",
        "scripts/x.pyo",
        "a/__pycache__/b",
        "__pycache__/c.txt",
    ]
    for path in bytecode:
        assert land_slice.boundary_hits([path]) == [path], path
    for path in ("src/precis/plans/other.py", "docs/pycache.md", "a/my__pycache__x"):
        assert land_slice.boundary_hits([path]) == [], path


def _host_side_files(script: Path) -> set[str]:
    """Repo files ``script`` sources or runs on the host, from its text:
    ``source``/``.`` of a ``${…}/path``, and ``python3``/``bash`` of a
    ``${…}/path`` or a bare ``scripts/…`` path."""
    text = script.read_text(encoding="utf-8")
    found: set[str] = set()
    for m in re.finditer(
        r'(?:^|[\s;(])(?:source|\.|python3|bash)\s+"?\$\{?\w+\}?/([\w./-]+)"?',
        text,
        re.MULTILINE,
    ):
        found.add(m.group(1))
    for m in re.finditer(r"\$\{?HARNESS\}?/([\w./-]+)", text):
        found.add(m.group(1))
    for m in re.finditer(r"(?:bash|python3)\s+(scripts/[\w./-]+)", text):
        found.add(m.group(1))
    return found


def test_everything_scripts_test_sources_is_on_the_list() -> None:
    files = _host_side_files(REPO / "scripts" / "test")
    # the extractor still sees the sources it must (a rewrite of the
    # source lines must not turn this test vacuous)
    assert {
        "scripts/lib/compose-project.sh",
        "scripts/lib/gate-slot.sh",
        "scripts/lib/docker-disk.sh",
        "docker/dev/compose.yaml",
    } <= files, files
    outside = sorted(f for f in files if not land_slice.boundary_hits([f]))
    assert outside == [], f"scripts/test runs files outside the harness list: {outside}"
    for f in files:
        assert (REPO / f).exists(), f


def test_fleet_waves_routing_list_is_ships() -> None:
    """fleet-wave restates ship's routing rule for its trusted pre-check;
    the two must never drift (review architecture note)."""
    text = (REPO / "scripts" / "fleet-wave").read_text(encoding="utf-8")
    m = re.search(
        r"^LAND_HARNESS_GLOBS[^=]*= \((.*?)^\)", text, re.MULTILINE | re.DOTALL
    )
    assert m is not None, "fleet-wave's LAND_HARNESS_GLOBS moved"
    globs = tuple(re.findall(r'"([^"]+)"', m.group(1)))
    assert globs == pr_class.HARNESS_PATTERNS
    assert re.search(
        r"^LAND_BOUNDARY = \(.*?\"land-boundary\.ere\"", text, re.MULTILINE | re.DOTALL
    )
