"""Check that the host imports neither retired nor separately registered packages.

Keep the historical package names here so an empty entry point list still
catches an accidental import. New plugin names also come from the manifest.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
_CORE = _SRC / "precis"

#: Entry-point groups whose values name a plugin module. A package appearing
#: in any of these is a plugin for boundary purposes.
_PLUGIN_GROUPS = (
    "precis.handlers",
    "precis.job_types",
    "precis.migrations",
    "precis.handle_codes",
    "precis.skills",
)

_EXTERNAL_PACKAGES = {
    "asa_bot",
    "asa_slack",
    "precis_bio",
    "precis_chain",
    "precis_chem",
    "precis_dft",
    "precis_diag",
    "precis_estimate",
    "precis_flow",
    "precis_geom",
    "precis_pathway",
    "precis_surface",
    "precis_web",
    "precis_ws",
    "precis_codenav",
}

#: Known core→plugin imports, each with the gripe that owns the fix. An entry
#: here keeps this test green while leaving the violation *counted and
#: attributed* rather than invisible — the grandfathering the (deleted) 09-16
#: package-split item asked for. Delete the entry when the gripe lands; do
#: not add one without a gripe id, and never to make a new import pass.
#: Empty since gr459054 landed (roadmap_tick reaches ``se`` through
#: ``Hub.sibling``); the test that reads it still runs so the next entry
#: is held to the same rule.
_GRANDFATHERED: dict[str, str] = {}

#: ``precis_se`` named as an import target — a statement or a string handed
#: to ``importlib`` — in core. Prose mentions (docstrings explaining a seam,
#: ``:mod:`` cross-references) are not matched: those are the convention
#: being documented, not a breach of it.
_SE_IMPORT_RE = re.compile(
    r"""^\s*(?:from\s+precis_se\b|import\s+precis_se\b)"""
    r"""|import_module\(\s*["']precis_se""",
    re.MULTILINE,
)

#: Sanctioned ``precis_se`` import sites in core, keyed by path relative to
#: ``src``. None today; an entry needs the reason and the gripe or spec
#: that approved it.
_SE_IMPORT_ALLOWLIST: dict[str, str] = {}


def _plugin_packages() -> set[str]:
    """Top-level packages registered as plugins in ``pyproject.toml``."""
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    groups = data.get("project", {}).get("entry-points", {})
    packages: set[str] = set()
    for group in _PLUGIN_GROUPS:
        for target in groups.get(group, {}).values():
            # "precis_se.handler:SeHandler" and "precis_se.migrations" both
            # start with the package.
            packages.add(target.split(":")[0].split(".")[0])
    # The host registers its own job types through the same group; its own
    # package is not a plugin.
    packages.discard("precis")
    return packages


def _imported_modules(path: Path) -> set[str]:
    """Every module name imported anywhere in a file, including inside a
    function body — the function-local case is the one that bites."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # `from . import x` has module=None; relative imports never
            # cross a package boundary, so they are not our concern.
            if node.level == 0 and node.module:
                found.add(node.module)
    return found


def test_core_does_not_import_a_plugin() -> None:
    plugins = _plugin_packages() | _EXTERNAL_PACKAGES

    offenders: list[str] = []
    for path in sorted(_CORE.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        for module in sorted(_imported_modules(path)):
            root = module.split(".")[0]
            if root not in plugins:
                continue
            if rel in _GRANDFATHERED:
                continue
            offenders.append(f"{rel}: imports {module}")

    assert not offenders, (
        "Use the registered kind or job type for an external package. "
        f"Offenders: {offenders}"
    )


def test_core_never_imports_precis_se() -> None:
    """gr459054, the string form: no ``from precis_se`` / ``import precis_se``
    / ``import_module('precis_se…')`` anywhere under ``src/precis``. The AST
    test above catches the first two; this one also catches the string
    handed to ``importlib`` that an AST walk never sees, and it is the
    acceptance fixture the gripe asked for — it was red on
    ``quest/roadmap_tick.py`` the day it was filed."""
    offenders: list[str] = []
    for path in sorted(_CORE.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        if rel in _SE_IMPORT_ALLOWLIST:
            continue
        text = path.read_text(encoding="utf-8")
        for m in _SE_IMPORT_RE.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            offenders.append(f"{rel}:{line}: {m.group(0).strip()}")
    assert not offenders, (
        "core names precis_se as an import target — reach the se kind by "
        "name through Hub.sibling('se') instead. "
        f"Offenders: {offenders}"
    )
    for rel in _SE_IMPORT_ALLOWLIST:
        assert (_SRC / rel).exists(), f"allowlist names a missing file: {rel}"


def test_grandfathered_entries_still_violate() -> None:
    """A stale allowlist is worse than none: it reads as a known-bad list
    while quietly exempting a file that is now clean, so the next real
    violation in that file lands green. Every entry must still be a live
    violation."""
    plugins = _plugin_packages()
    stale: list[str] = []
    for rel, why in _GRANDFATHERED.items():
        path = _SRC / rel
        if not path.exists():
            stale.append(f"{rel}: file is gone — drop the entry ({why})")
            continue
        if not any(
            module.split(".")[0] in plugins for module in _imported_modules(path)
        ):
            stale.append(f"{rel}: no longer imports a plugin — drop the entry")
    assert not stale, f"_GRANDFATHERED is out of date: {stale}"


#: Tables of plugins that no longer live in this tree. ``precis_se`` left for
#: its own package (its 28 migrations moved with it); core migrations must
#: still never reference these. Names are what its ``CREATE TABLE``s made.
_OUT_OF_TREE_PLUGIN_TABLES: dict[str, set[str]] = {
    "precis_se": {
        "se_blocks",
        "se_bom",
        "se_connects",
        "se_hexfold_catalogue",
        "se_measures",
        "se_notes",
        "se_optics",
        "se_pockets",
        "se_ports",
        "se_rays",
        "se_topology",
    }
}


def _tables_by_package() -> dict[str, set[str]]:
    """``{package: {table, ...}}`` from every ``CREATE TABLE`` in each
    package's migrations. Core is keyed as ``precis``."""
    create = re.compile(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?([a-z_][a-z0-9_]*)",
        re.IGNORECASE,
    )
    tables: dict[str, set[str]] = {}
    for migrations in sorted(_SRC.glob("*/migrations")):
        package = migrations.parent.name
        owned: set[str] = set()
        for sql in sorted(migrations.glob("*.sql")):
            owned.update(
                m.group(1).lower()
                for m in create.finditer(sql.read_text(encoding="utf-8"))
            )
        if owned:
            tables[package] = owned
    for package, owned in _OUT_OF_TREE_PLUGIN_TABLES.items():
        tables.setdefault(package, set()).update(owned)
    return tables


def _sql_boundary_offenders(owner: str, foreign: dict[str, set[str]]) -> list[str]:
    """Every reference in ``owner``'s migrations to a table some other
    package creates."""
    migrations = _SRC / owner / "migrations"
    offenders: list[str] = []
    for sql in sorted(migrations.glob("*.sql")):
        body = sql.read_text(encoding="utf-8")
        # Strip comments AND single-quoted literals before matching. Several
        # core migrations *discuss* a plugin table by name precisely to
        # explain why they must not reference it — 0162_design_core.sql on
        # `se_blocks` in a comment, 0158_checklist_kind.sql on `se_notes`
        # inside a `COMMENT ON ... IS '...'` string. That prose is the
        # convention this test encodes, not a breach of it; a real reference
        # is executable SQL, which is neither.
        code = re.sub(r"--[^\n]*", "", body)
        code = re.sub(r"'(?:[^']|'')*'", "''", code)
        for other, names in foreign.items():
            if other == owner:
                continue
            for table in sorted(names):
                if re.search(rf"\b{re.escape(table)}\b", code, re.IGNORECASE):
                    offenders.append(f"{sql.name}: references {other}'s {table}")
    return offenders


def test_core_sql_does_not_reference_a_plugin_table() -> None:
    tables = _tables_by_package()
    plugins = {
        p: t
        for p, t in tables.items()
        if p in _plugin_packages() or p in _OUT_OF_TREE_PLUGIN_TABLES
    }
    assert plugins, "no plugin migrations found — the scan is wrong"

    offenders = _sql_boundary_offenders("precis", plugins)
    assert not offenders, (
        "a core migration references a plugin's table. Core runs first and "
        "the plugin may not be installed at all; the stable identity is a "
        "plain column, never an FK (see 0162_design_core.sql on "
        f"`block_uid`). Offenders: {offenders}"
    )


def test_a_plugin_sql_does_not_reference_another_plugins_table() -> None:
    tables = _tables_by_package()
    plugins = {p: t for p, t in tables.items() if p in _plugin_packages()}

    offenders: list[str] = []
    for package in sorted(plugins):
        offenders += [
            f"{package}/{o}" for o in _sql_boundary_offenders(package, plugins)
        ]

    assert not offenders, (
        "a plugin migration references another plugin's table. Install "
        "order is not guaranteed and `_migrations` is keyed (plugin, "
        f"version), so the referenced table may never exist. Offenders: {offenders}"
    )
