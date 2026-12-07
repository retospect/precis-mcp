"""Content SQL outside its boundary may only shrink, in source and test seeds.

Adapt the jobrows collector: adjacent literals, f-strings and outermost ``+``
concatenations are one expression; interpolated values stay opaque. There is
no variable resolution or execution of Python/SQL. Module/class/function
docstrings and Python comments are omitted. SQL comments and literal values
are ignored before matching static relation names and core functions.

The two per-file baselines must exactly match the tree. Regeneration refuses
new files or increased counts: ``uv run python -m tests.test_content_sql_ratchet
--write``. Like the timeout ratchet, these are ordinary, database-free tests.
"""

from __future__ import annotations

import ast
import functools
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).with_name("content_sql_baseline.json")
REGENERATE = "uv run python -m tests.test_content_sql_ratchet --write"

CONTENT_TABLES = (
    "_migrations",
    "actors",
    "anchor_resolutions",
    "anchors",
    "chunk_blobs",
    "chunk_claims",
    "chunk_corrections",
    "chunk_embeddings",
    "chunk_embeddings_kind_ready",
    "chunk_events",
    "chunk_kinds",
    "chunk_summaries",
    "chunk_supersede",
    "chunk_tags",
    "chunks",
    "claim_embeddings",
    "code_anchor_aliases",
    "embedders",
    "identifier_schemes",
    "kinds",
    "links",
    "providers",
    "ref_aliases",
    "ref_body_bytes",
    "ref_embeddings",
    "ref_events",
    "ref_identifiers",
    "ref_reads",
    "ref_tags",
    "refs",
    "relations",
    "revision_trigger_state",
    "revisions",
    "summarizers",
    "tag_axes",
    "tag_embeddings",
    "tags",
)
SOURCE_EXEMPT = (
    "src/precis/migrations/",
    "src/precis/port/",
    "src/precis/docstore/",
    "src/precis/jobrun/",
    "src/precis/testing/",
    # The factory's statements on today's content tables, by what they answer.
    "src/precis/todorows/",
    # The job reads served from today's job rows; removed when jobs move.
    "src/precis/jobrows/names.py",
)
TEST_EXEMPT = ("tests/test_port_", "tests/test_jobrun_")

_TABLES = frozenset(CONTENT_TABLES)
_MENTION = re.compile(r"\b(?:" + "|".join(CONTENT_TABLES) + r"|core)\b", re.I)
# Keep quoted identifiers; omit comments, quoted values and dollar-quoted bodies.
# Punctuation remains a token so omitted text cannot join unrelated identifiers.
_TOKEN = re.compile(
    r"(?P<omit>--[^\n]*|/\*[\s\S]*?\*/|'(?:''|\\.|[^'\\])*'"
    r"|(?P<dollar>\$(?:[a-zA-Z_]\w*)?\$)[\s\S]*?(?P=dollar))"
    r'|(?P<quoted>"(?:""|[^"])*")|[a-zA-Z_]\w*|[^\s]',
)
_STARTS = frozenset(
    [
        "select",
        "with",
        "insert",
        "update",
        "delete",
        "truncate",
        "copy",
        "create",
        "alter",
        "drop",
        "from",
        "join",
        "left",
        "right",
        "inner",
        "outer",
        "cross",
        "full",
        "into",
        "table",
        "using",
        "merge",
        "explain",
        "where",
        "and",
        "or",
        "union",
        "intersect",
        "except",
        "values",
        "exists",
        "not",
        "case",
        "lock",
    ]
)
_END_RELATIONS = frozenset(
    [
        "where",
        "set",
        "values",
        "returning",
        "group",
        "order",
        "having",
        "limit",
        "offset",
        "union",
        "intersect",
        "except",
        "on",
        "when",
    ]
)
_IDENTIFIER = re.compile(r'[a-zA-Z_]\w*|"(?:""|[^"])*"')


def _name(token: str) -> str:
    return token[1:-1].replace('""', '"') if token.startswith('"') else token.lower()


def _relation(tokens: list[str], start: int) -> str:
    """Read a static relation, optionally public-qualified, after SQL modifiers."""
    while start < len(tokens) and tokens[start].lower() in {
        "only",
        "table",
        "if",
        "not",
        "exists",
    }:
        start += 1
    if start >= len(tokens) or not _IDENTIFIER.fullmatch(tokens[start]):
        return ""
    name = _name(tokens[start])
    if start + 1 < len(tokens) and tokens[start + 1] == ".":
        if name != "public" or start + 2 >= len(tokens):
            return ""
        return _name(tokens[start + 2])
    return name


def _looks_sql(tokens: list[str]) -> bool:
    """Accept statements and composable SQL expressions, not embedded prose quotes."""
    start = 0
    while start < len(tokens):
        if tokens[start] in {"(", ","}:
            start += 1
        elif tokens[start] == "{":
            # The AST collector represents an interpolated value with braces.
            nesting = 1
            start += 1
            while start < len(tokens) and nesting:
                nesting += (tokens[start] == "{") - (tokens[start] == "}")
                start += 1
        else:
            break
    rest = [t.lower() for t in tokens[start:]]
    if not rest:
        return False
    if rest[0] == "update":
        return "set" in rest or len(rest) == 2 or "{" in rest
    if rest[0] in _STARTS:
        return True
    if rest[0] == "." and len(rest) > 1:
        return True  # A column qualified by an interpolated alias.
    if not _IDENTIFIER.fullmatch(tokens[start]):
        return False
    return (
        (len(rest) > 1 and rest[1] in {".", "("})
        or (len(rest) > 2 and rest[1] == "as")
        or (
            len(rest) > 2
            and rest[2] in {"join", "cross", "left", "right", "inner", "full"}
        )
    )


def _content_sql(sql: str, *, writes_only: bool = False) -> bool:
    """Recognize SQL fragments by their opening keyword and relation positions.

    Comma-separated FROM/USING/TRUNCATE lists are tracked at their parenthesis
    depth. Test writes match targets, never a content read inside another write.
    Dynamic table names cannot be resolved; ordinary static fragments still count.
    """
    if not _MENTION.search(sql):
        return False
    tokens = [m[0] for m in _TOKEN.finditer(sql) if m.lastgroup != "omit"]
    if not _looks_sql(tokens):
        return False
    depth = 0
    lists: dict[int, bool] = {}
    for i, token in enumerate(tokens):
        word = token.lower()
        previous = tokens[i - 1].lower() if i else ""
        if token == "(":
            depth += 1
        elif token == ")":
            lists.pop(depth, None)
            depth -= 1
        elif token == ";":
            lists.clear()
        elif word in _END_RELATIONS:
            lists.pop(depth, None)
        if not writes_only and i + 2 < len(tokens) and token != "." and previous != ".":
            schema, dot, name = tokens[i : i + 3]
            if dot == "." and _IDENTIFIER.fullmatch(name):
                if _name(schema) == "public" and _name(name) in _TABLES:
                    return True
                if (
                    _name(schema) == "core"
                    and i + 3 < len(tokens)
                    and tokens[i + 3] == "("
                ):
                    return True
        write = (
            word in {"update", "truncate", "copy"}
            or (word == "into" and previous == "insert")
            or (word == "from" and previous == "delete")
        )
        relation = write or word in {"from", "join", "into", "table", "using"}
        if relation:
            # TABLE in TRUNCATE TABLE continues the same write target list.
            write = write or (word == "table" and previous == "truncate")
            if word in {"from", "join", "using", "truncate"} or (
                word == "table" and previous == "truncate"
            ):
                lists[depth] = write
            if (write or not writes_only) and _relation(tokens, i + 1) in _TABLES:
                return True
        elif token == "," and depth in lists:
            if (lists[depth] or not writes_only) and _relation(
                tokens, i + 1
            ) in _TABLES:
                return True
    return False


@dataclass(frozen=True)
class Statement:
    line: int
    text: str


Findings = dict[str, list[Statement]]


class Section(TypedDict):
    files: dict[str, int]
    total: int


def _has_string(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add)
        and (_has_string(node.left) or _has_string(node.right))
    )


def _text_of(node: ast.AST) -> str:
    """The jobrows renderer's grouping, with interpolations kept opaque."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
            else "{_dynamic}"
            for value in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text_of(node.left) + _text_of(node.right)
    return "{_dynamic}"


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    """Jobrows expression grouping in one walk, pruning docs and string children.

    A parent map and repeated ast.walk passes cost too much across both trees.
    Visiting an outer string/concatenation before its children deduplicates it
    without that map; skipping its children also keeps interpolations opaque.
    """
    found = []
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.expr) and _has_string(node):
            found.append((node.lineno, _text_of(node)))
            continue
        if isinstance(node, ast.Name | ast.Constant):
            continue
        doc = None
        if (
            isinstance(
                node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            doc = node.body[0]
        pending.extend(
            child for child in ast.iter_child_nodes(node) if child is not doc
        )
    return sorted(found)


def scan_source(rel: str, source: str) -> list[Statement]:
    """Count eligible expressions once, regardless of how many targets they name."""
    if rel.startswith(SOURCE_EXEMPT + TEST_EXEMPT):
        return []
    tree = ast.parse(source, filename=rel)
    return [
        Statement(line, text)
        for line, text in _strings(tree)
        if _content_sql(text, writes_only=rel.startswith("tests/"))
    ]


@functools.cache
def scan() -> dict[str, Findings]:
    """Parse each eligible file once; retain empty files to distinguish removals."""
    result: dict[str, Findings] = {}
    for section, directory, exempt in (
        ("source", "src", SOURCE_EXEMPT),
        ("tests", "tests", TEST_EXEMPT),
    ):
        found: Findings = {}
        for path in sorted((ROOT / directory).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if not rel.startswith(exempt):
                found[rel] = scan_source(rel, path.read_text(encoding="utf-8"))
        result[section] = found
    return result


def _snapshot(found: Findings) -> Section:
    files = {path: len(hits) for path, hits in sorted(found.items()) if hits}
    return {"files": files, "total": sum(files.values())}


def _increases(found: Findings, base: Section) -> list[str]:
    problems = []
    for path, hits in sorted(found.items()):
        old = base["files"].get(path, 0)
        if len(hits) > old:
            change = "new file" if path not in base["files"] else "count rose"
            problems.append(f"{path}: {change} ({old} -> {len(hits)})")
            for hit in hits:
                snippet = " ".join(hit.text.split())[:80]
                problems.append(f"  {path}:{hit.line}: {snippet}")
    return problems


def _check(section: str, found: Findings, base: Section) -> None:
    problems = _increases(found, base)
    if problems:
        problems.append(
            "Call the content interface method; test seeds must use helpers. "
            "The baseline cannot be raised."
        )
    for path, old in sorted(base["files"].items()):
        now = len(found.get(path, []))
        if now < old:
            change = "count fell" if path in found else "vanished or became exempt"
            problems.append(f"{path}: {change} ({old} -> {now})")
    if base["total"] != sum(base["files"].values()):
        problems.append("baseline total does not equal its file counts")
    assert not problems, (
        f"{section} content SQL differs from the frozen baseline:\n"
        + "\n".join(problems)
        + f"\nIf counts fell, regenerate: {REGENERATE}"
    )


@pytest.mark.parametrize("section", ("source", "tests"))
def test_content_sql_matches_baseline(section: str) -> None:
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    _check(section, scan()[section], base[section])


def _write(path: Path = BASELINE, findings: dict[str, Findings] | None = None) -> None:
    now = scan() if findings is None else findings
    if path.exists():
        base = json.loads(path.read_text(encoding="utf-8"))
        increases = [
            f"{section}: {problem}"
            for section, found in now.items()
            for problem in _increases(found, base[section])
        ]
        if increases:
            raise SystemExit("refusing to raise the baseline:\n" + "\n".join(increases))
    snapshot = {section: _snapshot(found) for section, found in now.items()}
    path.write_text(
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    for section, counts in snapshot.items():
        print(
            f"{section}: {counts['total']} expressions in {len(counts['files'])} files"
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM refs",
        "SELECT * FROM other JOIN links ON true",
        "INSERT INTO tags (tag) VALUES (%s)",
        "UPDATE chunks SET text = %s",
        "DELETE FROM ref_tags WHERE ref_id = %s",
        "CREATE TABLE public.refs (id int)",
        "ALTER TABLE IF EXISTS refs ADD COLUMN example int",
        "DROP TABLE IF EXISTS refs",
        "TRUNCATE refs",
        "DELETE FROM other USING links WHERE true",
        "SELECT public.refs.ref_id",
        "SELECT core.put(%s)",
        "core.put(%s)",
        'SELECT "core"."put"(%s)',
        'SELECT * FROM "public"."refs"',
        "select * from ONLY refs",
        "SELECT * FROM other, refs",
        "SELECT * FROM other, LATERAL (SELECT * FROM links) AS x",
        "SELECT * FROM other /* ignored */ JOIN refs ON true",
        "SELECT * FROM -- ignored\nrefs",
        "WITH x AS (SELECT * FROM refs) SELECT * FROM x",
        "SELECT * FROM (SELECT * FROM links) AS x",
        "COPY refs FROM STDIN",
        "TABLE refs",
        "SELECT * FROM refs JOIN links ON true JOIN tags ON true",
        "part AS (SELECT * FROM refs)",
        "(SELECT * FROM refs)",
        "COALESCE((SELECT title FROM refs LIMIT 1), '')",
        "r.kind = %s AND EXISTS (SELECT 1 FROM refs)",
        "chunks c JOIN refs r ON true",
        "NOT EXISTS (SELECT 1 FROM refs)",
        "LOCK TABLE refs IN ROW EXCLUSIVE MODE",
        "{_dynamic} SELECT * FROM refs",
        "({_dynamic}.kind = %s OR EXISTS (SELECT 1 FROM refs))",
        "ref_id AS id, (SELECT id_value FROM ref_identifiers LIMIT 1) AS slug",
    ],
)
def test_sql_positions(sql: str) -> None:
    assert _content_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "The links and tags belong to refs.",
        "Read from refs and update tags in the UI.",
        "Update refs in the UI.",
        "refs",
        "SELECT links, tags, refs FROM other",
        "SELECT my_refs FROM other",
        "SELECT * FROM refs_archive",
        "SELECT * FROM other.refs",
        'SELECT * FROM "REFS"',
        "SELECT 'FROM refs', 'core.put(' FROM other",
        "SELECT 1 -- FROM refs\n",
        "SELECT 1 /* JOIN links */",
        "SELECT $$FROM refs; core.put($$",
        "SELECT $body$JOIN tags$body$",
        "SELECT 'it''s FROM refs'",
        "SELECT other.core.put(%s)",
        "Write the grounding in place (UPDATE links SET note = %s).",
        "verify: SELECT slug FROM chunk_kinds",
        "check kinds: SELECT slug FROM kinds",
        "precis dispatch boot: upserted %d kind row(s) into kinds table",
    ],
)
def test_non_sql_and_non_targets(sql: str) -> None:
    assert not _content_sql(sql)


@pytest.mark.parametrize("table", CONTENT_TABLES)
def test_every_table_in_sql_positions(table: str) -> None:
    positives = (
        "SELECT * FROM {table}",
        "SELECT * FROM other JOIN {table} ON true",
        "INSERT INTO {table} VALUES (%s)",
        "UPDATE {table} SET example = %s",
        "DELETE FROM {table}",
        "TABLE {table}",
        "TRUNCATE {table}",
        "DELETE FROM other USING {table}",
        "SELECT public.{table}.example",
        'SELECT * FROM "public"."{table}"',
        "SELECT * FROM ONLY {table}",
        "SELECT * FROM other, {table}",
        "SELECT * FROM other JOIN (SELECT * FROM {table}) AS q ON true",
        "COPY {table} FROM STDIN",
        "TRUNCATE other, {table}",
        "SELECT * FROM /* comment */ {table}",
    )
    negatives = (
        "The {table} records are shown here.",
        "Read from {table} in the UI.",
        "SELECT {table} FROM other",
        "SELECT * FROM {table}_archive",
        "SELECT * FROM other.{table}",
        "SELECT 'FROM {table}'",
        "SELECT 1 -- FROM {table}",
        "SELECT 1 /* JOIN {table} */",
        "SELECT $$FROM {table}$$",
        'SELECT * FROM "{table_upper}"',
        "UPDATE other SET value = 'FROM {table}'",
        "SELECT 'core.put(' AS {table}",
    )
    for sql in positives:
        assert _content_sql(sql.format(table=table)), sql
    for sql in negatives:
        assert not _content_sql(sql.format(table=table, table_upper=table.upper())), sql


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO refs (title) VALUES (%s)",
        "UPDATE public.refs SET title = %s",
        "DELETE FROM ONLY refs WHERE true",
        "TRUNCATE TABLE refs",
        "TRUNCATE other, public.tags",
        "COPY public.refs (title) FROM STDIN",
        "WITH x AS (DELETE FROM refs RETURNING *) SELECT * FROM x",
        "INSERT INTO other SELECT * FROM refs; UPDATE links SET note = %s",
    ],
)
def test_content_writes(sql: str) -> None:
    assert _content_sql(sql, writes_only=True)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM refs FOR UPDATE",
        "INSERT INTO other SELECT * FROM refs",
        "UPDATE other SET title = (SELECT title FROM refs LIMIT 1)",
        "DELETE FROM other USING refs WHERE true",
        "COPY (SELECT * FROM refs) TO STDOUT",
        "SELECT core.put(%s)",
        "SELECT 'UPDATE refs SET title = 1'",
    ],
)
def test_reads_are_not_test_writes(sql: str) -> None:
    assert not _content_sql(sql, writes_only=True)


def test_collector_omits_python_non_expressions() -> None:
    source = (
        '"""SELECT * FROM refs"""\n'
        "# SELECT * FROM refs\n"
        'refs = links = tags = "ordinary prose about links and tags"\n'
        'class Example:\n    """SELECT * FROM links"""\n'
        '    def f(self):\n        """DELETE FROM refs"""\n'
        '        return "a comment about refs"\n'
    )
    assert scan_source("src/example.py", source) == []


def test_grouping_matches_jobrows_collector() -> None:
    from tests.test_jobrows_boundary import _strings as jobrows_strings

    source = (
        '"""SELECT * FROM refs"""\n'
        'a = "SELECT * " "FROM refs"\n'
        'b = "SELECT * " + "FROM " + "refs"\n'
        'c = f"SELECT {columns} FROM refs" + suffix\n'
        'd = "SELECT * FROM refs WHERE title = {}".format(title)\n'
        'e = "SELECT * FROM refs WHERE title = %s" % title\n'
    )
    tree = ast.parse(source)
    assert [line for line, text in _strings(tree)] == sorted(
        line for line, text in jobrows_strings(tree)
    )


@pytest.mark.parametrize(
    "expression",
    [
        '"SELECT * " "FROM refs"',
        'f"SELECT {columns} FROM refs JOIN tags ON true"',
        '"SELECT * FROM " + "refs JOIN tags ON true"',
        'f"SELECT {columns} " + "FROM refs" + suffix',
        '"SELECT * FROM refs WHERE title = %s" % title',
        '"SELECT * FROM refs WHERE title = {}".format(title)',
    ],
)
def test_expression_is_counted_once(expression: str) -> None:
    hits = scan_source("src/example.py", f"sql = {expression}\n")
    assert len(hits) == 1
    assert hits[0].line == 1


def test_interpolation_is_opaque() -> None:
    assert (
        scan_source("src/example.py", '''sql = f"SELECT {lookup('FROM refs')}"''') == []
    )
    assert (
        len(
            scan_source(
                "src/example.py", '''sql = f"SELECT {lookup('FROM tags')} FROM refs"'''
            )
        )
        == 1
    )


@pytest.mark.parametrize("prefix", SOURCE_EXEMPT + TEST_EXEMPT)
def test_exempt_path(prefix: str) -> None:
    assert scan_source(prefix + "example.py", 'sql = "DELETE FROM refs"') == []


def test_neighbour_of_exempt_path_still_counts() -> None:
    for path in ("src/precis/ports/example.py", "tests/test_portal.py"):
        assert len(scan_source(path, 'sql = "DELETE FROM refs"')) == 1


def test_test_tree_only_counts_writes() -> None:
    source = 'read = "SELECT * FROM refs"\nwrite = "DELETE FROM refs"\n'
    hits = scan_source("tests/test_example.py", source)
    assert len(hits) == 1
    assert hits[0].line == 2
    assert len(scan_source("src/example.py", source)) == 2


@pytest.mark.parametrize(
    ("old", "now", "present", "message"),
    [
        (1, 2, True, "count rose"),
        (0, 1, True, "new file"),
        (2, 1, True, "count fell"),
        (1, 0, True, "count fell"),
        (1, 0, False, "vanished"),
    ],
)
def test_baseline_changes_fail(old: int, now: int, present: bool, message: str) -> None:
    path = "src/example.py"
    found = (
        {path: [Statement(17, "SELECT * FROM refs " + "x" * 100)] * now}
        if present
        else {}
    )
    base: Section = {"files": {path: old} if old else {}, "total": old}
    with pytest.raises(AssertionError, match=message) as error:
        _check("source", found, base)
    assert path in str(error.value)
    assert REGENERATE in str(error.value)
    if now > old:
        assert "Call the content interface method" in str(error.value)
        assert f"{path}:17: " + ("SELECT * FROM refs " + "x" * 100)[:80] in str(
            error.value
        )
        assert "x" * 81 not in str(error.value)


def test_unchanged_baseline_passes() -> None:
    found = {"src/example.py": [Statement(3, "SELECT * FROM refs")]}
    _check("source", found, _snapshot(found))


def test_inconsistent_total_fails() -> None:
    with pytest.raises(AssertionError, match="baseline total"):
        _check("source", {}, {"files": {}, "total": 1})


def test_regeneration_is_shrink_only_and_atomic(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    hit = Statement(1, "DELETE FROM refs")
    original = {
        "source": {"src/example.py": [hit, hit]},
        "tests": {"tests/test_x.py": [hit]},
    }
    _write(path, original)
    before = path.read_text(encoding="utf-8")
    # A source decrease must not be written if the test section grows.
    with pytest.raises(SystemExit, match="refusing to raise"):
        _write(
            path,
            {
                "source": {"src/example.py": [hit]},
                "tests": {"tests/test_x.py": [hit, hit]},
            },
        )
    assert path.read_text(encoding="utf-8") == before
    with pytest.raises(SystemExit, match="new file"):
        _write(path, {"source": {"src/new.py": [hit]}, "tests": {}})
    assert path.read_text(encoding="utf-8") == before
    _write(path, {"source": {"src/example.py": [hit]}, "tests": {}})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        "source": {"files": {"src/example.py": 1}, "total": 1},
        "tests": {"files": {}, "total": 0},
    }


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        _write()
    else:
        raise SystemExit(f"Regenerate with: {REGENERATE}")
