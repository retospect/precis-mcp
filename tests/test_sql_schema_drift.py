"""Schema-drift guard — static SQL in the code must resolve against the schema.

Catches the class of bug where a migration renames or drops a table /
column but a hand-written query elsewhere still references the old name.
Real regressions this guard reproduces (all fixed 2026-06-19):

* ``cli/stats.py`` — ``ORDER BY created_at`` on ``ref_events`` (column is ``ts``).
* ``cli/dedupe.py`` — ``SELECT id, slug FROM refs`` (now ``ref_id`` + ``ref_identifiers``).
* ``utils/bib_gen.py`` — ``src.slug`` on ``refs`` (slug moved to ``ref_identifiers``).
* ``cli/maintenance.py`` — ``_VACUUM_TABLES`` listing pre-v2 phantom tables.
* ``precis_web/routes/asks.py`` — ``r.slug`` on ``refs`` again, 500-ing
  ``/needs-you`` in prod (fixed a4775105). This one shipped *because* the
  guard's scan root stopped at ``src/precis``: ``tests/precis_web`` runs
  against a ``FakeStore`` that never parses SQL, so nothing else was
  checking web-route queries against a real schema.

Mechanism
---------
AST-walk ``src/precis`` + ``src/precis_web`` for ``.execute()`` /
``.executemany()`` calls whose
SQL argument is *statically reconstructable* — a string literal, ``+``- or
implicitly-concatenated literals, a module-level string constant, or an
f-string whose interpolations all resolve to module-level string constants
(e.g. the shared ``_REFS_COLS`` column lists, gathered across the package in
a pure-AST pre-pass — no modules are imported). Every reconstructable
SELECT / INSERT / UPDATE / DELETE / WITH is ``EXPLAIN``-ed against the
migrated test DB, with placeholders bound to NULL, inside a rolled-back
transaction (``EXPLAIN`` plans but never executes).

Only "undefined table / column / function / object" errors count as drift.
Type-inference and other planner errors are treated as *inconclusive* and
ignored — the guard asserts that schema references resolve, not that the
query would run with real arguments.

A second check validates module-level ``*_TABLES`` string collections (which
feed ``psycopg.sql.Identifier`` and never reach ``EXPLAIN``) against the live
table set, covering the ``_VACUUM_TABLES`` class.

Queries built from ``psycopg.sql`` composables or runtime-dynamic fragments
are skipped and counted; the test prints coverage so silent under-extraction
is visible.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest

from precis.store import Store
from precis.testing import jobrun as _job_fixtures

job_database = _job_fixtures.job_database

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
#: Packages scanned for static SQL. ``precis_web`` is here for a reason: its
#: own test suite runs against a ``FakeStore`` that never parses SQL, so a
#: route naming a dead column is green there and 500s in prod — which is
#: exactly how ``routes/asks.py`` shipped a ``refs.slug`` reference
#: (fixed a4775105). This guard is that suite's only schema check.
SCAN_ROOTS = (SRC_ROOT / "precis", SRC_ROOT / "precis_web")

# SQLSTATE codes that mean "the schema object this SQL names does not exist".
_DRIFT_CODES = {
    "42703",  # undefined_column
    "42P01",  # undefined_table
    "42883",  # undefined_function
    "42704",  # undefined_object
}

_EXPLAINABLE = ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "VALUES", "TABLE")

#: The copy's staging schema exists only inside a running copy, so a statement
#: that names it cannot be planned here; ``tests/test_port_*.py`` run those
#: statements for real. Counted and printed, never silently dropped.
_STAGING_SCHEMA = re.compile(r"\bport\.")
#: A statement on the job module's schema is planned in the job tests'
#: database (core and the job module, no old schema): the shared clone holds
#: core and the content module only, and tests there assert exactly that.
_JOB_SCHEMA = re.compile(r"\bjob\.")

# Static SQL that legitimately targets a *non-Postgres* backend and so must
# not be EXPLAINed against the PG schema. Keyed by (file suffix, exact SQL).
# Keep this tiny and specific — it is an escape hatch for the rare sqlite
# reader, not a way to silence real PG drift.
# Packages whose SQL names schemas that their own migrations create (``core``,
# ``port``, ``job``), not the public schema this guard EXPLAINs against. Their
# own database tests exercise every statement.
_OTHER_SCHEMA_PACKAGES = ("precis/docstore/", "precis/port/", "precis/jobrun/")

_NON_PG_QUERIES: frozenset[tuple[str, str]] = frozenset(
    {
        # jlcparts catalog import reads a downloaded sqlite `cache.sqlite3`.
        ("pcb/catalog.py", "SELECT * FROM components"),
        # External DFT library import batch mirror reads a local cathub `.db` (sqlite: reaction +
        # reaction_system + ASE systems + publication) — not the PG schema.
        ("structure/importers/cathub_db.py", "select pub_id, doi from publication"),
        (
            "structure/importers/cathub_db.py",
            "select id, surface_composition, facet, reactants, products, "
            "reaction_energy, activation_energy, dft_code, dft_functional, "
            "pub_id from reaction",
        ),
        (
            "structure/importers/cathub_db.py",
            "select name, ase_id, id from reaction_system",
        ),
    }
)

# %%  -> literal percent (no placeholder);  %s/%b -> positional;  %(name)s -> named.
_NAMED_RE = re.compile(r"%\((\w+)\)[sb]")


@dataclass
class Query:
    sql: str
    file: str
    line: int


@dataclass
class Extraction:
    queries: list[Query] = field(default_factory=list)
    table_lists: list[tuple[str, list[str], str, int]] = field(default_factory=list)
    skipped_dynamic: int = 0


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _reconstruct(node: ast.AST, consts: dict[str, str]) -> str | None:
    """Return the static SQL string for ``node`` or None if not fully static.

    ``consts`` is a name -> string-constant table (module-level constants
    gathered across the whole package, e.g. the shared ``_REFS_COLS`` column
    lists) used to resolve bare-name references and f-string interpolations.
    Resolution is purely static — no modules are imported, so the guard has
    zero import-time side effects on the rest of the test session.
    """
    direct = _const_str(node)
    if direct is not None:
        return direct
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _reconstruct(node.left, consts)
        right = _reconstruct(node.right, consts)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.JoinedStr):  # f-string
        out: list[str] = []
        for part in node.values:
            text = _const_str(part)
            if text is not None:
                out.append(text)
                continue
            if isinstance(part, ast.FormattedValue):
                inner = part.value
                if isinstance(inner, ast.Name) and inner.id in consts:
                    out.append(consts[inner.id])
                    continue
                return None  # dynamic interpolation — not static
            return None
        return "".join(out)
    return None


def _module_consts(tree: ast.Module, consts: dict[str, str]) -> None:
    """Record module-level ``NAME = <str>`` assignments into ``consts``."""
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if isinstance(tgt, ast.Name):
                val = _reconstruct(stmt.value, consts)
                if val is not None:
                    consts[tgt.id] = val


def _collect_file(path: Path, ext: Extraction, consts: dict[str, str]) -> None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return

    file_consts = dict(consts)
    _module_consts(tree, file_consts)
    rel = str(path.relative_to(SRC_ROOT))

    # *_TABLES collections of string literals -> validate as table names.
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if isinstance(tgt, ast.Name) and tgt.id.endswith("_TABLES"):
                if isinstance(stmt.value, ast.Tuple | ast.List | ast.Set):
                    names = [_const_str(e) for e in stmt.value.elts]
                    if names and all(n is not None for n in names):
                        ext.table_lists.append(
                            (tgt.id, [n for n in names if n], rel, stmt.lineno)
                        )

    # .execute()/.executemany() SQL arguments.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute) and func.attr in ("execute", "executemany")
        ):
            continue
        if not node.args:
            continue
        sql = _reconstruct(node.args[0], file_consts)
        if sql is None:
            # Only count the ones that plausibly *are* SQL (string-ish) as
            # skipped-dynamic; ignore unrelated .execute() calls.
            first = node.args[0]
            if isinstance(first, ast.JoinedStr | ast.BinOp | ast.Call):
                ext.skipped_dynamic += 1
            continue
        ext.queries.append(Query(sql=sql, file=rel, line=node.lineno))


def _extract_all() -> Extraction:
    paths = [
        p
        for root in SCAN_ROOTS
        for p in sorted(root.rglob("*.py"))
        if "/migrations/" not in str(p)
        # precis.testing is the pytest harness (it was tests/conftest.py,
        # never scanned): its SQL touches its own bookkeeping tables
        and "/precis/testing/" not in str(p)
    ]
    # First pass: gather every module-level string constant across the package
    # so cross-module references (e.g. finding.py interpolating _mappers'
    # _REFS_COLS) resolve as a fallback. Each file's own constants override
    # this table during extraction so unrelated same-name constants cannot win.
    consts: dict[str, str] = {}
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        _module_consts(tree, consts)
    # Second pass: extract queries + table-name constants using that table.
    ext = Extraction()
    for path in paths:
        _collect_file(path, ext, consts)
    return ext


@pytest.mark.parametrize(
    ("learning_file", "events_file"),
    [("a.py", "z.py"), ("z.py", "a.py")],
    ids=["learning-first", "learning-last"],
)
def test_extract_all_preserves_module_constants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    learning_file: str,
    events_file: str,
) -> None:
    """Same-name column lists must not fabricate schema drift in another file."""
    (tmp_path / learning_file).write_text(
        "_EVENT_COLS = 'event_id,study_date'\n"
        'conn.execute(f"SELECT {_EVENT_COLS} FROM learning_events")\n',
        encoding="utf-8",
    )
    (tmp_path / events_file).write_text(
        "_EVENT_COLS = 'event_id,ref_id'\n"
        'conn.execute(f"SELECT {_EVENT_COLS} FROM events")\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(f"{__name__}.SRC_ROOT", tmp_path)
    monkeypatch.setattr(f"{__name__}.SCAN_ROOTS", (tmp_path,))

    ext = _extract_all()

    assert {q.file: q.sql for q in ext.queries} == {
        learning_file: "SELECT event_id,study_date FROM learning_events",
        events_file: "SELECT event_id,ref_id FROM events",
    }
    assert ext.skipped_dynamic == 0


def _leading_keyword(sql: str) -> str:
    s = sql.lstrip()
    # strip leading line comments
    while s.startswith("--"):
        s = s.split("\n", 1)[1].lstrip() if "\n" in s else ""
    m = re.match(r"[A-Za-z]+", s)
    return m.group(0).upper() if m else ""


def _bind_params(sql: str) -> tuple | dict | None:
    """Return a NULL-bound parameter set matching ``sql``'s placeholders."""
    named = set(_NAMED_RE.findall(sql))
    if named:
        return {n: None for n in named}
    # positional: drop %% then count %s / %b
    stripped = sql.replace("%%", "")
    n = len(re.findall(r"%[sb]", stripped))
    return tuple(None for _ in range(n)) if n else None


@pytest.fixture(scope="module")
def _extraction() -> Extraction:
    return _extract_all()


def test_static_sql_resolves_against_schema(
    store: Store,
    content_db: psycopg.Connection[Any],
    job_database: Any,
    _extraction: Extraction,
) -> None:
    """Every reconstructable SQL string must name only live tables/columns."""
    ext = _extraction
    explainable = [
        q
        for q in ext.queries
        if _leading_keyword(q.sql) in _EXPLAINABLE
        and not any(
            q.file.endswith(f) and q.sql.strip() == s for f, s in _NON_PG_QUERIES
        )
        and not q.file.startswith(_OTHER_SCHEMA_PACKAGES)
    ]
    staging = [q for q in explainable if _STAGING_SCHEMA.search(q.sql)]
    explainable = [q for q in explainable if not _STAGING_SCHEMA.search(q.sql)]

    # Sanity: the extractor must actually find a meaningful corpus, otherwise
    # a refactor could make the guard silently pass by extracting nothing.
    assert len(explainable) >= 80, (
        f"extracted only {len(explainable)} explainable queries — "
        "extractor likely broke"
    )
    # Per-root floor: the aggregate above is dominated by ``precis``, so a
    # scan root that silently stops contributing (a moved package, a bad
    # rglob) would still clear it. Each root is asserted separately so the
    # guard cannot quietly narrow back to where it was when the
    # ``precis_web`` ``r.slug`` bug slipped through.
    for root in SCAN_ROOTS:
        pkg = root.name
        n = sum(1 for q in explainable if q.file.split("/", 1)[0] == pkg)
        assert n >= 20, f"only {n} explainable queries from {pkg}/ — root not scanned?"

    dsn = store.dsn
    assert dsn is not None

    failures: list[str] = []
    inconclusive = 0
    checked = 0
    # Dedicated autocommit connection (opened + closed here, NOT borrowed from
    # the shared pool): a failed EXPLAIN auto-aborts its own implicit
    # transaction, so we never leave an aborted tx or mutate a pooled
    # connection's autocommit flag — both of which deadlock later DB tests.
    # ``content_db`` has put core and the content module beside the old schema
    # in the clone, so code for the new layout plans there as well.
    with (
        psycopg.connect(dsn, autocommit=True) as conn,
        job_database.connect() as job_conn,
    ):
        job_conn.autocommit = True
        for q in explainable:
            params = _bind_params(q.sql)
            target = job_conn if _JOB_SCHEMA.search(q.sql) else conn
            try:
                target.execute("EXPLAIN " + q.sql, params)
                checked += 1
            except psycopg.Error as exc:
                code = getattr(getattr(exc, "diag", None), "sqlstate", None)
                if code in _DRIFT_CODES:
                    failures.append(
                        f"{q.file}:{q.line}  [{code}] {str(exc).strip().splitlines()[0]}"
                    )
                else:
                    inconclusive += 1

    print(
        f"\nschema-drift: {checked} queries validated, {inconclusive} inconclusive "
        f"(type/other), {ext.skipped_dynamic} dynamic-skipped, "
        f"{len(staging)} copy-staging statements left to the port tests"
    )
    assert not failures, (
        "stale SQL references non-existent schema objects:\n" + "\n".join(failures)
    )


def test_table_name_constants_exist(store: Store, _extraction: Extraction) -> None:
    """Module-level ``*_TABLES`` string lists must name real tables/views."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        ).fetchall()
    live = {r[0] for r in rows}

    failures: list[str] = []
    for name, tables, file, line in _extraction.table_lists:
        for t in tables:
            if t not in live:
                failures.append(f"{file}:{line}  {name} references missing table '{t}'")

    assert not failures, "stale table-name constants:\n" + "\n".join(failures)


def test_guard_detects_injected_drift(store: Store) -> None:
    """Meta-test: the EXPLAIN mechanism actually flags a known-bad reference."""
    bad = "SELECT slug FROM refs WHERE id = %s"  # both columns gone in v2
    dsn = store.dsn
    assert dsn is not None
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.Error) as ei:
            conn.execute("EXPLAIN " + bad, _bind_params(bad))
    assert getattr(ei.value.diag, "sqlstate", None) in _DRIFT_CODES
