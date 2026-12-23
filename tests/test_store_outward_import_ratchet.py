"""The store importing domain packages may only shrink.

``precis.store`` is the bottom layer. The import-linter contract "store is
the bottom layer of precis" in ``pyproject.toml`` already forbids, with no
exceptions, its imports of the layers above it (workers, handlers, tools,
jobs, ingest, cli, server), and "core is surface-free" covers the web and
chat packages. What no contract covers is the store reaching sideways into
a domain package: ``store/_pcb_ops.py`` importing ``precis.pcb``,
``store/_measures_ops.py`` importing ``precis.taxonomy``. After the module
split each of those is the shared substrate depending on one module. This
pins the pairs that exist today; it does not replace the contract.

The scan is ``ast`` over ``src/precis/store/**/*.py``: every first-party
import (module-scope, function-local or under ``TYPE_CHECKING``; relative
forms resolved), reduced to its package directly under ``precis`` (another
root package under ``src/`` counts by its root name). ``BASE`` names what
the store may import freely: itself, ``precis.errors`` and the mixed
``precis.utils``; a papers-owned helper in ``precis.utils`` is therefore
not seen. ``precis.jobrows`` is in ``BASE`` too: it holds the statements on
job rows that the store's own functions run, the import-linter contract
"jobrows is below its worker, domain and store callers" forbids it to import
the store or any layer above. The slot store shares its ledger primitives
with the worker. Pin its public imports separately from application domains.
The baseline is ``tests/data/store_outward_import_baseline.txt``,
one ``file -> package`` pair per line:

* a new pair fails: pass the value or a callable in from the caller, or
  move the store function to the module that owns the logic;
* a listed pair that is gone fails until the baseline is lowered:
  ``uv run python -m tests.test_store_outward_import_ratchet --write``
  (it refuses to add an entry).
"""

from __future__ import annotations

import sys
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import walk_files

ROOT = Path(__file__).resolve().parent.parent
BASELINE = (
    Path(__file__).resolve().parent / "data" / "store_outward_import_baseline.txt"
)
STORE_DIR = "src/precis/store"
#: Packages the store may import without a baseline entry.
BASE = frozenset({"precis.store", "precis.errors", "precis.utils", "precis.jobrows"})

LEDGER_USER = STORE_DIR + "/_resource_slots_ops.py"
LEDGER = "precis_jobrun.slots"
LEDGER_NAMES = {
    "REFUND_DELETED",
    "HoldRequest",
    "insert_hold",
    "SlotLocks",
    "lock_order",
    "release_resource_slots",
    "reserve_resource_slots",
}
LEDGER_IMPORTS = {LEDGER, *(f"{LEDGER}.{name}" for name in LEDGER_NAMES)}

HEADER = """\
First-party packages each file under src/precis/store/ imports, other than
precis.store, precis.errors, precis.utils and precis.jobrows (the store
reaching into a domain package).
Shrink-only ratchet: tests/test_store_outward_import_ratchet.py. A new pair
fails; a pair that is gone fails until it is removed here.
Format: <path> -> <package>. Regenerate (lowers only):
  uv run python -m tests.test_store_outward_import_ratchet --write
paper-text-gate: allow — generated list of code paths, not paper text
"""


def _package(name: str, roots: frozenset[str]) -> str | None:
    """The first-party package ``name`` lives in, or ``None``."""
    parts = name.split(".")
    if parts[0] not in roots:
        return None
    if parts[0] != "precis":
        return parts[0]
    return ".".join(parts[:2]) if len(parts) > 1 else None


def scan(root: Path = ROOT) -> dict[str, int]:
    """``{"<store file> -> <package>": 1}`` for imports outside ``BASE``."""
    src = root / "src"
    roots = frozenset(
        p.stem
        for p in src.iterdir()
        if (p.is_dir() and p.name.isidentifier()) or p.suffix == ".py"
    )
    out: dict[str, int] = {}
    for path in walk_files(root / STORE_DIR, "*.py"):
        rel = path.relative_to(root).as_posix()
        for name in _shrink_only.imported_modules(path, src):
            if rel == LEDGER_USER and name in LEDGER_IMPORTS:
                continue
            package = _package(name, roots)
            if package is not None and package not in BASE:
                out[f"{rel} -> {package}"] = 1
    return out


def test_slot_store_uses_exactly_the_public_ledger_operations() -> None:
    """The slot store imports exactly the listed ledger names, and the ledger imports no source root."""
    from precis_jobrun import slots

    imports = _shrink_only.imported_modules(ROOT / LEDGER_USER, ROOT / "src")
    assert {
        name for name in imports if name.split(".")[0] == "precis_jobrun"
    } == LEDGER_IMPORTS
    assert set(slots.__all__) >= LEDGER_NAMES
    assert "precis_jobrun" not in BASE
    src = ROOT / "src"
    deps = _shrink_only.imported_modules(src / "precis_jobrun/slots.py", src)
    roots = {item.stem for item in src.iterdir()}
    assert not roots.intersection(name.split(".")[0] for name in deps)


def test_slot_store_edge_cannot_hide_a_domain_import(tmp_path: Path) -> None:
    """The scan permits only approved imports from the slot store into the library."""
    (tmp_path / "src/precis_jobrun").mkdir(parents=True)
    user = tmp_path / LEDGER_USER
    user.parent.mkdir(parents=True)
    valid = "from precis_jobrun.slots import insert_hold\n"
    user.write_text(valid, encoding="utf-8")
    assert scan(tmp_path) == {}
    for other in (
        "from precis_jobrun import put",
        "from precis_jobrun._queue import take",
        "from precis_jobrun.slots import _name",
        "from precis_jobrun.slots import held_claims",
    ):
        user.write_text(valid + other + "\n", encoding="utf-8")
        assert scan(tmp_path) == {f"{LEDGER_USER} -> precis_jobrun": 1}
    user.write_text(valid, encoding="utf-8")
    user.with_name("other.py").write_text(valid, encoding="utf-8")
    assert scan(tmp_path) == {f"{STORE_DIR}/other.py -> precis_jobrun": 1}


def test_scan_reduces_imports_to_packages(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "precis"
    (pkg / "store").mkdir(parents=True)
    (pkg / "pcb").mkdir()
    (tmp_path / "src" / "precis_web").mkdir()
    (pkg / "store" / "_pcb_ops.py").write_text(
        "import json\n"
        "from precis.errors import BadInput\n"
        "from precis.utils.units import mm\n"
        "from . import core\n"
        "from .types import Ref\n"
        "from precis.pcb import rows\n"
        "from precis.pcb.rows import Row\n"
        "from .. import hints\n"
        "def f():\n    import precis_web.app\n",
        encoding="utf-8",
    )
    (pkg / "pcb" / "rows.py").write_text(
        "from precis.taproot import hub\n", encoding="utf-8"
    )
    assert sorted(scan(tmp_path)) == [
        "src/precis/store/_pcb_ops.py -> precis.hints",
        "src/precis/store/_pcb_ops.py -> precis.pcb",
        "src/precis/store/_pcb_ops.py -> precis_web",
    ]


def test_store_imports_of_domain_packages_only_shrink() -> None:
    assert (ROOT / STORE_DIR).is_dir(), f"{STORE_DIR} moved: repoint this test"
    _shrink_only.assert_shrink_only(
        scan(),
        _shrink_only.load(BASELINE),
        what="Store imports of domain packages",
        fix="Pass the value in from the caller or move the function to its owner.",
        test_file=Path(__file__).name,
    )


if __name__ == "__main__":
    _shrink_only.main(
        sys.argv, scan=scan, baseline=BASELINE, header=HEADER, counts=False
    )
