"""Content SQL outside its boundary may only shrink, in source and test seeds.

Adapt the jobrows collector: adjacent literals, f-strings and outermost ``+``
concatenations are one expression; interpolated values stay opaque. There is
no variable resolution or execution of Python/SQL. Module/class/function
docstrings and Python comments are omitted. SQL comments and literal values
are ignored before matching static relation names and core functions.

The two per-file baselines must exactly match the tree. A branch that removes
statements does not edit the baseline file, which every such branch would
collide on: it records the fall in a file of its own,
``content_sql_baseline.d/<kind>.json`` (``--delta <kind>`` writes it; negative
counts per path, by section). The test compares the tree with the baseline
lowered by every delta file, still as an exact match, so a delta that the tree
does not bear out fails like a raised count. At landing ``--fold`` moves the
deltas into the baseline file by arithmetic alone. ``--write``, which refuses
while any delta file exists so that it can never erase a lane's record, regenerates
from the tree; like ``--delta`` it refuses new files or increased counts.
Like the timeout ratchet, these are ordinary, database-free tests.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).with_name("content_sql_baseline.json")
REGENERATE = "uv run python -m tests.test_content_sql_ratchet --write"
RECORD = "uv run python -m tests.test_content_sql_ratchet --delta <kind>"
FOLD = "uv run python -m tests.test_content_sql_ratchet --fold"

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


#: ``section -> {path: change}``; every change is negative.
Deltas = dict[str, dict[str, int]]
SECTIONS = ("source", "tests")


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
        + f"\nIf counts fell, record the fall in a file of your own: {RECORD}"
        + "\nNever edit the baseline itself; it is folded at landing."
    )


def _deltas_dir(path: Path) -> Path:
    """The directory of delta files that belongs to a baseline file."""
    return path.with_suffix(".d")


def _read_deltas(directory: Path) -> Deltas:
    """Add up every delta file; a delta only ever lowers a count."""
    total: Deltas = {section: {} for section in SECTIONS}
    if not directory.is_dir():
        return total
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.keys() <= set(SECTIONS):
            raise ValueError(f"{path.name}: its sections are {' and '.join(SECTIONS)}")
        for section, files in data.items():
            for file, change in files.items():
                if type(change) is not int or change >= 0:
                    raise ValueError(
                        f"{path.name}: {file}: a delta is a negative whole number, "
                        f"got {change!r}; the baseline cannot be raised"
                    )
                total[section][file] = total[section].get(file, 0) + change
    return total


def _apply(base: Section, delta: dict[str, int]) -> Section:
    """Lower a baseline section by its deltas; no count may pass below zero."""
    files = dict(base["files"])
    for file, change in sorted(delta.items()):
        left = files.get(file, 0) + change
        if left < 0:
            raise ValueError(
                f"{file}: the deltas remove {-change} expressions and the "
                f"baseline holds {files.get(file, 0)}"
            )
        files[file] = left
    kept = {file: count for file, count in sorted(files.items()) if count}
    return {"files": kept, "total": base["total"] + sum(delta.values())}


def _baseline(path: Path = BASELINE) -> dict[str, Section]:
    """The frozen baseline lowered by every delta file beside it."""
    if _journal(path).exists():
        raise ValueError(
            f"{_journal(path).name}: a fold or rewrite was interrupted; "
            f"finish it before reading the baseline: {FOLD}"
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    deltas = _read_deltas(_deltas_dir(path))
    return {section: _apply(raw[section], deltas[section]) for section in SECTIONS}


@pytest.mark.parametrize("section", SECTIONS)
def test_content_sql_matches_baseline(section: str) -> None:
    _check(section, scan()[section], _baseline()[section])


def _refuse_increases(now: dict[str, Findings], base: dict[str, Section]) -> None:
    increases = [
        f"{section}: {problem}"
        for section, found in now.items()
        for problem in _increases(found, base[section])
    ]
    if increases:
        raise SystemExit("refusing to raise the baseline:\n" + "\n".join(increases))


def _journal(path: Path) -> Path:
    """Where a fold or a rewrite records its outcome before it changes a file."""
    return path.with_suffix(".folding")


def _finish(path: Path) -> bool:
    """Carry a journalled fold or rewrite through; True when there was one.

    Every step can be repeated: a delta already removed stays removed, and
    the baseline is replaced by the journal's text, not recomputed.
    """
    journal = _journal(path)
    if not journal.exists():
        return False
    record = json.loads(journal.read_text(encoding="utf-8"))
    for name in record["spent"]:
        (_deltas_dir(path) / name).unlink(missing_ok=True)
    staged = path.with_suffix(".staged")
    staged.write_text(
        json.dumps(record["baseline"], indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(staged, path)
    journal.unlink()
    return True


def _save(path: Path, sections: dict[str, Section]) -> None:
    """Replace the baseline and spend the delta files, as one recoverable step.

    Writing the lowered baseline and then deleting the deltas can stop in
    between, and a retry would then lower the baseline by the same deltas
    again. So the outcome is journalled first: the new baseline and the names
    of the delta files it spends. Until the journal is gone the baseline
    refuses to be read, and the next fold or rewrite finishes the job.
    """
    spent = sorted(delta.name for delta in _deltas_dir(path).glob("*.json"))
    staged = _journal(path).with_suffix(".journal-staged")
    staged.write_text(
        json.dumps({"baseline": sections, "spent": spent}, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(staged, _journal(path))
    _finish(path)
    for section, counts in sections.items():
        print(
            f"{section}: {counts['total']} expressions in {len(counts['files'])} files"
        )


def _write(path: Path = BASELINE, findings: dict[str, Findings] | None = None) -> None:
    """Rewrite the baseline from the tree, when no branch has a delta pending.

    A rewrite puts the whole tree's counts into the baseline, so the delta
    files beside it would then count their falls a second time; deleting them
    instead would erase other lanes' records of what they removed. It
    therefore refuses while any delta file exists: fold first. It is not in
    the usage message, because a lane never needs it.
    """
    now = scan() if findings is None else findings
    _finish(path)
    pending = sorted(delta.name for delta in _deltas_dir(path).glob("*.json"))
    if pending:
        raise SystemExit(
            "refusing to rewrite the baseline while delta files exist "
            f"({', '.join(pending)}); fold them first: {FOLD}"
        )
    if path.exists():
        _refuse_increases(now, _baseline(path))
    _save(path, {section: _snapshot(found) for section, found in now.items()})


def _fold(path: Path = BASELINE) -> None:
    """Move every delta into the baseline file: arithmetic only, no tree scan.

    The baseline after the fold equals the baseline with its deltas before
    it, so a fold can neither raise a count nor hide a change in the tree.
    A fold that was interrupted is finished first, from its journal, so the
    deltas it had already counted are not counted again.
    """
    _finish(path)
    _save(path, _baseline(path))


def _delta(
    name: str, path: Path = BASELINE, findings: dict[str, Findings] | None = None
) -> None:
    """Record what fell in the tree as ``<name>.json`` beside the baseline.

    The baseline file is not touched. A count that rose, or a new file, is
    refused. Run again after removing more: the file adds the new falls.
    """
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        raise SystemExit(f"a delta name is a kind or lane name, got {name!r}")
    now = scan() if findings is None else findings
    base = _baseline(path)
    _refuse_increases(now, base)
    fell = {
        section: {
            file: len(now[section].get(file, [])) - old
            for file, old in base[section]["files"].items()
            if len(now[section].get(file, [])) < old
        }
        for section in SECTIONS
    }
    if not any(fell.values()):
        print("nothing fell: no delta to record")
        return
    target = _deltas_dir(path) / f"{name}.json"
    recorded = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    for section, files in fell.items():
        for file, change in files.items():
            section_files = recorded.setdefault(section, {})
            section_files[file] = section_files.get(file, 0) + change
    target.parent.mkdir(exist_ok=True)
    target.write_text(
        json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    for section, files in fell.items():
        print(f"{section}: {-sum(files.values())} fewer in {len(files)} files")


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
    assert RECORD in str(error.value)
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


def _counts(path: Path) -> dict[str, Section]:
    saved: dict[str, Section] = json.loads(path.read_text(encoding="utf-8"))
    return saved


def _seeded(tmp_path: Path, deltas: dict[str, object]) -> Path:
    """A baseline of three expressions in two files, with the given delta files."""
    hit = Statement(1, "a counted expression")
    path = tmp_path / "baseline.json"
    _write(path, {"source": {"src/a.py": [hit, hit], "src/b.py": [hit]}, "tests": {}})
    _deltas_dir(path).mkdir()
    for name, content in deltas.items():
        (_deltas_dir(path) / f"{name}.json").write_text(
            json.dumps(content), encoding="utf-8"
        )
    return path


def test_a_delta_file_lowers_the_baseline_and_the_match_stays_exact(
    tmp_path: Path,
) -> None:
    hit = Statement(1, "a counted expression")
    path = _seeded(tmp_path, {"alert": {"source": {"src/a.py": -1}}})
    base = _baseline(path)["source"]
    assert base == {"files": {"src/a.py": 1, "src/b.py": 1}, "total": 2}
    _check("source", {"src/a.py": [hit], "src/b.py": [hit]}, base)
    # The delta is a claim about the tree: an unchanged tree fails it.
    with pytest.raises(AssertionError, match="count rose"):
        _check("source", {"src/a.py": [hit, hit], "src/b.py": [hit]}, base)
    # And a fall that no delta records still fails.
    with pytest.raises(AssertionError, match="count fell"):
        _check("source", {"src/a.py": [], "src/b.py": [hit]}, base)


def test_delta_files_of_two_branches_add_up(tmp_path: Path) -> None:
    path = _seeded(
        tmp_path,
        {
            "alert": {"source": {"src/a.py": -1}},
            "skill": {"source": {"src/a.py": -1, "src/b.py": -1}},
        },
    )
    assert _baseline(path)["source"] == {"files": {}, "total": 0}


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ({"source": {"src/a.py": 1}}, "cannot be raised"),
        ({"source": {"src/a.py": 0}}, "negative whole number"),
        ({"source": {"src/a.py": -1.5}}, "negative whole number"),
        ({"source": {"src/a.py": True}}, "negative whole number"),
        ({"source": {"src/a.py": -3}}, "baseline holds 2"),
        ({"source": {"src/new.py": -1}}, "baseline holds 0"),
        ({"other": {"src/a.py": -1}}, "sections are source and tests"),
    ],
)
def test_a_delta_can_only_lower_a_count_it_has(
    tmp_path: Path, content: dict[str, object], message: str
) -> None:
    path = _seeded(tmp_path, {"alert": content})
    with pytest.raises(ValueError, match=message):
        _baseline(path)


def test_recording_a_delta_leaves_the_baseline_file_alone(tmp_path: Path) -> None:
    hit = Statement(1, "a counted expression")
    path = _seeded(tmp_path, {})
    before = path.read_bytes()
    unchanged = {"source": {"src/a.py": [hit, hit], "src/b.py": [hit]}, "tests": {}}
    _delta("alert", path, unchanged)
    assert not list(_deltas_dir(path).iterdir())
    fallen: dict[str, Findings] = {
        "source": {"src/a.py": [hit], "src/b.py": [hit]},
        "tests": {},
    }
    _delta("alert", path, fallen)
    target = _deltas_dir(path) / "alert.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "source": {"src/a.py": -1}
    }
    _check("source", fallen["source"], _baseline(path)["source"])
    # A second run after more removals adds to the same file.
    _delta("alert", path, {"source": {"src/a.py": [hit]}, "tests": {}})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "source": {"src/a.py": -1, "src/b.py": -1}
    }
    with pytest.raises(SystemExit, match="refusing to raise"):
        _delta("alert", path, unchanged)
    with pytest.raises(SystemExit, match="new file"):
        _delta("alert", path, {"source": {"src/new.py": [hit]}, "tests": {}})
    with pytest.raises(SystemExit, match="delta name"):
        _delta("../baseline", path, fallen)
    assert path.read_bytes() == before


def test_folding_moves_the_deltas_into_the_baseline_and_changes_no_sum(
    tmp_path: Path,
) -> None:
    path = _seeded(
        tmp_path,
        {
            "alert": {"source": {"src/a.py": -1}},
            "skill": {"source": {"src/a.py": -1}},
        },
    )
    raw_total = _counts(path)["source"]["total"]
    effective = _baseline(path)
    _fold(path)
    assert not list(_deltas_dir(path).iterdir())
    assert _counts(path) == effective == _baseline(path)
    assert _counts(path)["source"] == {"files": {"src/b.py": 1}, "total": 1}
    assert _counts(path)["source"]["total"] == raw_total - 2
    # With nothing left to fold, a fold changes no byte.
    folded = path.read_bytes()
    _fold(path)
    assert path.read_bytes() == folded


@pytest.mark.parametrize("stop_at", [1, 2, 3, 4])
def test_an_interrupted_fold_is_finished_by_a_retry_not_applied_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: int
) -> None:
    """Review repro: 5 with a delta of -1, stopped between writing the
    baseline and deleting the delta, became 3 on retry. It must be 4 wherever
    the fold stops: journalling (1), removing the delta (2), replacing the
    baseline (3), dropping the journal (4)."""
    hit = Statement(1, "a counted expression")
    path = tmp_path / "baseline.json"
    _write(path, {"source": {"src/a.py": [hit] * 5}, "tests": {}})
    _deltas_dir(path).mkdir()
    (_deltas_dir(path) / "alert.json").write_text(
        json.dumps({"source": {"src/a.py": -1}}), encoding="utf-8"
    )
    steps = 0

    def interruptible(real: Any) -> Any:
        def step(*args: Any, **kwargs: Any) -> Any:
            nonlocal steps
            steps += 1
            if steps == stop_at:
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        return step

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interruptible(os.replace))
        patch.setattr(Path, "unlink", interruptible(Path.unlink))
        with pytest.raises(KeyboardInterrupt):
            _fold(path)
    if _journal(path).exists():
        # A half-done fold is not a readable baseline.
        with pytest.raises(ValueError, match="interrupted"):
            _baseline(path)
    _fold(path)
    assert not _journal(path).exists()
    assert not list(_deltas_dir(path).iterdir())
    assert _counts(path)["source"] == {"files": {"src/a.py": 4}, "total": 4}
    assert _baseline(path)["source"]["total"] == 4
    _fold(path)
    assert _counts(path)["source"]["total"] == 4


def test_an_interrupted_rewrite_is_finished_before_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hit = Statement(1, "a counted expression")
    path = _seeded(tmp_path, {})
    tree: dict[str, Findings] = {
        "source": {"src/a.py": [hit], "src/b.py": [hit]},
        "tests": {},
    }

    def stop(self: Path, missing_ok: bool = False) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", stop)
        with pytest.raises(KeyboardInterrupt):
            _write(path, tree)
    assert _journal(path).exists()
    with pytest.raises(ValueError, match="interrupted"):
        _baseline(path)
    _write(path, tree)
    assert not _journal(path).exists()
    _check("source", tree["source"], _baseline(path)["source"])


def test_a_fold_refuses_deltas_the_baseline_cannot_bear(tmp_path: Path) -> None:
    path = _seeded(tmp_path, {"alert": {"source": {"src/a.py": -3}}})
    before = path.read_bytes()
    with pytest.raises(ValueError, match="baseline holds 2"):
        _fold(path)
    assert path.read_bytes() == before
    assert list(_deltas_dir(path).iterdir())


def test_a_rewrite_never_deletes_another_lanes_delta(tmp_path: Path) -> None:
    """Consumer finding: --write deleted every lane's delta file. It now
    refuses while one exists, and touches neither the deltas nor the baseline."""
    hit = Statement(1, "a counted expression")
    path = _seeded(
        tmp_path,
        {
            "alert": {"source": {"src/a.py": -1}},
            "skill": {"source": {"src/b.py": -1}},
        },
    )
    before = path.read_bytes()
    deltas = sorted(p.read_bytes() for p in _deltas_dir(path).iterdir())
    tree: dict[str, Findings] = {"source": {"src/a.py": [hit]}, "tests": {}}
    with pytest.raises(
        SystemExit, match=r"delta files exist \(alert.json, skill.json\)"
    ):
        _write(path, tree)
    assert path.read_bytes() == before
    assert sorted(p.read_bytes() for p in _deltas_dir(path).iterdir()) == deltas
    # Folded first, the same rewrite goes through.
    _fold(path)
    _write(path, tree)
    assert _baseline(path)["source"] == {"files": {"src/a.py": 1}, "total": 1}


def test_the_usage_names_only_what_a_lane_and_the_landing_run() -> None:
    assert RECORD in USAGE and FOLD in USAGE
    assert "--write" not in USAGE


#: What the module prints when run with anything else. ``--write`` works with
#: no delta pending and is left out on purpose: no lane needs it.
USAGE = f"Record a fall: {RECORD}\nFold at landing: {FOLD}"

if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        _write()
    elif sys.argv[1:] == ["--fold"]:
        _fold()
    elif len(sys.argv) == 3 and sys.argv[1] == "--delta":
        _delta(sys.argv[2])
    else:
        raise SystemExit(USAGE)
