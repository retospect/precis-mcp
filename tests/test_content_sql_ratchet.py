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

Two fences share this machinery, each with its own baseline and delta
directory. ``public`` (``content_sql_baseline.json``) covers today's content
tables and every ``core.<function>(`` call. ``core``
(``content_core_sql_baseline.json``, gr8888542) covers ``core.<table>`` in any
position: only the storage owners in ``CORE_SOURCE_EXEMPT`` may name a core
table; everyone else goes through ``Content``. ``--delta``, ``--fold`` and
``--write`` act on both fences.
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

#: The tables mcp-dispatch-pg creates in schema ``core`` by name. The core
#: fence does not use this list: it matches every ``core.<identifier>``, so
#: the per-type ``core.embedding_<type>`` partitions and any table added
#: upstream count too (gr8888542 review). The list drives the tests only.
CORE_TABLES = (
    "actor",
    "alias",
    "anchor",
    "attention",
    "blob",
    "embedder",
    "embedding",
    "embedding_shared",
    "event",
    "holder_seen",
    "keyword",
    "link",
    "link_type",
    "migration",
    "provider",
    "record",
    "state",
    "summary",
    "tagging",
    "type",
    "work",
    "working",
)
#: Only the storage owners may name ``core`` tables; everyone else calls
#: ``Content``. Narrower than ``SOURCE_EXEMPT``: todorows and the jobrows
#: names exemption cover today's public tables, not core.
CORE_SOURCE_EXEMPT = (
    "src/precis/migrations/",
    "src/precis/port/",
    "src/precis/docstore/",
    "src/precis/jobrun/",
    "src/precis/testing/",
)

_TABLES = frozenset(CONTENT_TABLES)
_MENTION = re.compile(r"\b(?:" + "|".join(CONTENT_TABLES) + r"|core)\b", re.I)


@dataclass(frozen=True)
class Fence:
    """One ratchet: which relations it matches, where, and its baseline file.

    ``public`` matches today's content tables, bare or ``public.``-qualified,
    plus every ``core.<function>(`` call. ``core`` matches any
    ``core.<identifier>`` that is not a function call, in any position and in
    DDL (``tables=None``: no closed list); a call such as ``core.state(``
    stays with ``public``. With ``ddl``, CREATE/ALTER/DROP TABLE is a write.
    """

    name: str
    schema: str
    tables: frozenset[str] | None
    bare: bool
    calls: bool
    mention: re.Pattern[str]
    baseline: Path
    source_exempt: tuple[str, ...]
    ddl: bool = False

    def holds(self, name: str) -> bool:
        """Whether a relation name read in this fence's schema is fenced."""
        return bool(name) and (self.tables is None or name in self.tables)


PUBLIC = Fence(
    "public",
    "public",
    _TABLES,
    bare=True,
    calls=True,
    mention=_MENTION,
    baseline=BASELINE,
    source_exempt=SOURCE_EXEMPT,
)
CORE = Fence(
    "core",
    "core",
    None,
    bare=False,
    calls=False,
    mention=re.compile(r"\bcore\b", re.I),
    baseline=Path(__file__).with_name("content_core_sql_baseline.json"),
    source_exempt=CORE_SOURCE_EXEMPT,
    ddl=True,
)
#: A ``core.<name> (`` after one of these opens a column list, not a call:
#: ``CREATE TABLE core.x (``, ``INSERT INTO core.x (``, ``CREATE INDEX ON
#: core.x (``, ``REFERENCES core.x (``, ``COPY core.x (``.
_TABLE_SLOTS = frozenset(
    {"table", "into", "update", "copy", "references", "exists", "only", "on"}
)
#: Words that make a fragment SQL for a fence without a closed table list.
_SQL_WORDS = frozenset(
    {
        "select",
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
        "into",
        "table",
        "using",
        "merge",
        "where",
        "set",
        "values",
        "returning",
        "lock",
        "references",
        "index",
    }
)
#: ``<word> TABLE`` that changes the schema: a write for a fence with ``ddl``.
_DDL = frozenset({"create", "alter", "drop", "unlogged", "temporary", "temp"})


def _is_call(tokens: list[str], schema_at: int) -> bool:
    """``schema . name (`` is a function call unless a table slot precedes it."""
    before = tokens[schema_at - 1].lower() if schema_at else ""
    return tokens[schema_at + 3 : schema_at + 4] == ["("] and before not in _TABLE_SLOTS


FENCES = (PUBLIC, CORE)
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


def _relation(tokens: list[str], start: int, fence: Fence = PUBLIC) -> str:
    """Read a static relation, qualified by the fence's schema, after modifiers.

    A bare name counts only where the fence matches bare names (``public``).
    A function call (``FROM core.state(...)``) is left to a fence with
    ``calls``; a column list after a table slot is not a call (``_is_call``).
    """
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
        if name != fence.schema or start + 2 >= len(tokens):
            return ""
        if not fence.calls and _is_call(tokens, start):
            return ""  # FROM core.state(...) is a function, not the table.
        return _name(tokens[start + 2])
    return name if fence.bare else ""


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


def _content_sql(sql: str, *, writes_only: bool = False, fence: Fence = PUBLIC) -> bool:
    """Recognize SQL fragments by their opening keyword and relation positions.

    Comma-separated FROM/USING/TRUNCATE lists are tracked at their parenthesis
    depth. Test writes match targets, never a content read inside another write.
    Dynamic table names cannot be resolved; ordinary static fragments still count.
    """
    if not fence.mention.search(sql):
        return False
    tokens = [m[0] for m in _TOKEN.finditer(sql) if m.lastgroup != "omit"]
    if not _looks_sql(tokens):
        return False
    if fence.tables is None and not _SQL_WORDS & {t.lower() for t in tokens}:
        # With no closed list, a bare dotted name is a key, not SQL: git
        # config (``core.fsmonitor=false``), state keys (``core.updated_at``).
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
            # With no closed list, an interpolated name (``core.{partition}``)
            # is a core relation too.
            dynamic = name == "{" and fence.tables is None
            if dot == "." and (_IDENTIFIER.fullmatch(name) or dynamic):
                called = i + 3 < len(tokens) and tokens[i + 3] == "("
                if (
                    _name(schema) == fence.schema
                    and fence.holds(_name(name))
                    and (fence.calls or not _is_call(tokens, i))
                ):
                    return True
                if fence.calls and _name(schema) == "core" and called:
                    return True
        write = (
            word in {"update", "truncate", "copy"}
            or (word == "into" and previous == "insert")
            or (word == "from" and previous == "delete")
            or (fence.ddl and word == "table" and previous in _DDL)
        )
        relation = write or word in {"from", "join", "into", "table", "using"}
        if relation:
            # TABLE in TRUNCATE TABLE continues the same write target list.
            write = write or (word == "table" and previous == "truncate")
            if word in {"from", "join", "using", "truncate"} or (
                word == "table" and previous == "truncate"
            ):
                lists[depth] = write
            if (write or not writes_only) and fence.holds(
                _relation(tokens, i + 1, fence)
            ):
                return True
        elif token == "," and depth in lists:
            if (lists[depth] or not writes_only) and fence.holds(
                _relation(tokens, i + 1, fence)
            ):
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


def scan_source(rel: str, source: str, fence: Fence = PUBLIC) -> list[Statement]:
    """Count eligible expressions once, regardless of how many targets they name."""
    if rel.startswith(fence.source_exempt + TEST_EXEMPT):
        return []
    tree = ast.parse(source, filename=rel)
    return [
        Statement(line, text)
        for line, text in _strings(tree)
        if _content_sql(text, writes_only=rel.startswith("tests/"), fence=fence)
    ]


@functools.cache
def _sources() -> dict[str, dict[str, str]]:
    """Every Python file under src and tests, read once for both fences."""
    return {
        section: {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted((ROOT / directory).rglob("*.py"))
        }
        for section, directory in (("source", "src"), ("tests", "tests"))
    }


@functools.cache
def scan(fence: Fence = PUBLIC) -> dict[str, Findings]:
    """Parse each eligible file once; retain empty files to distinguish removals."""
    result: dict[str, Findings] = {}
    for section, exempt in (
        ("source", fence.source_exempt),
        ("tests", TEST_EXEMPT),
    ):
        result[section] = {
            rel: scan_source(rel, text, fence)
            for rel, text in _sources()[section].items()
            if not rel.startswith(exempt)
        }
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


def _read_deltas(directory: Path, spent: frozenset[str] = frozenset()) -> Deltas:
    """Add up every delta file not yet spent; a delta only ever lowers a count."""
    total: Deltas = {section: {} for section in SECTIONS}
    if not directory.is_dir():
        return total
    for path in sorted(directory.glob("*.json")):
        if path.name in spent:
            continue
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


@pytest.mark.parametrize("fence", FENCES, ids=lambda fence: fence.name)
@pytest.mark.parametrize("section", SECTIONS)
def test_content_sql_matches_baseline(section: str, fence: Fence) -> None:
    _check(section, scan(fence)[section], _baseline(fence.baseline)[section])


def _fence_of(path: Path) -> Fence:
    """The fence a baseline file belongs to; a scratch file reads as public."""
    return next((fence for fence in FENCES if fence.baseline == path), PUBLIC)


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
    now = scan(_fence_of(path)) if findings is None else findings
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
    now = scan(_fence_of(path)) if findings is None else findings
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


def _pending_baseline(path: Path) -> dict[str, Section] | None:
    """What ``_baseline`` will read once an interrupted fold is finished.

    Pure: the journal's baseline (or the file) lowered by every delta the
    journal has not spent. None when there is no baseline at all.
    """
    if _journal(path).exists():
        record = json.loads(_journal(path).read_text(encoding="utf-8"))
        raw, spent = record["baseline"], frozenset(record["spent"])
    elif path.exists():
        raw, spent = json.loads(path.read_text(encoding="utf-8")), frozenset()
    else:
        return None
    deltas = _read_deltas(_deltas_dir(path), spent)
    return {section: _apply(raw[section], deltas[section]) for section in SECTIONS}


def _preflight(
    action: str,
    path: Path,
    name: str = "",
    findings: dict[str, Findings] | None = None,
) -> None:
    """Raise every refusal ``action`` would raise on ``path``, changing nothing.

    The command line runs this for every fence before it touches any file,
    so a refusal on the second fence cannot leave the first one written.
    """
    base = _pending_baseline(path)
    if action == "--fold":
        if base is None:
            raise SystemExit(f"{path.name}: no baseline to fold")
        return
    now = scan(_fence_of(path)) if findings is None else findings
    if action == "--write":
        spent = (
            frozenset(json.loads(_journal(path).read_text(encoding="utf-8"))["spent"])
            if _journal(path).exists()
            else frozenset()
        )
        pending = sorted(
            delta.name
            for delta in _deltas_dir(path).glob("*.json")
            if delta.name not in spent
        )
        if pending:
            raise SystemExit(
                f"{path.name}: refusing to rewrite the baseline while delta "
                f"files exist ({', '.join(pending)}); fold them first: {FOLD}"
            )
    else:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            raise SystemExit(f"a delta name is a kind or lane name, got {name!r}")
        if _journal(path).exists():
            raise SystemExit(f"{path.name}: a fold was interrupted; finish it: {FOLD}")
        if base is None:
            raise SystemExit(f"{path.name}: no baseline to record a delta against")
    if base is not None:
        _refuse_increases(now, base)


def _main(
    argv: list[str],
    paths: tuple[Path, ...] = (PUBLIC.baseline, CORE.baseline),
    findings: dict[Path, dict[str, Findings]] | None = None,
) -> None:
    """Parse first, check every fence, then act on every fence.

    Nothing is printed or written before the arguments are known to be good
    and every fence has passed its checks.
    """
    if argv in (["--write"], ["--fold"]):
        action, name = argv[0], ""
    elif len(argv) == 2 and argv[0] == "--delta":
        action, name = argv
    else:
        raise SystemExit(USAGE)
    found = findings or {}
    for path in paths:
        _preflight(action, path, name, found.get(path))
    for path in paths:
        print(f"[{_fence_of(path).name}: {path.name}]")
        if action == "--write":
            _write(path, found.get(path))
        elif action == "--fold":
            _fold(path)
        else:
            _delta(name, path, found.get(path))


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


@pytest.mark.parametrize("table", CORE_TABLES)
def test_every_core_table_in_sql_positions(table: str) -> None:
    positives = (
        "SELECT * FROM core.{table}",
        "SELECT * FROM other JOIN core.{table} ON true",
        "INSERT INTO core.{table} VALUES (%s)",
        "INSERT INTO core.{table} (example) VALUES (%s)",
        "COPY core.{table} (example) FROM STDIN",
        "UPDATE core.{table} SET example = %s",
        "DELETE FROM core.{table}",
        "TABLE core.{table}",
        "TRUNCATE core.{table}",
        "TRUNCATE TABLE other, core.{table}",
        "DELETE FROM other USING core.{table}",
        "SELECT core.{table}.example FROM other",
        'SELECT * FROM "core"."{table}"',
        "SELECT * FROM ONLY core.{table}",
        "SELECT * FROM other, core.{table}",
        "SELECT * FROM other JOIN (SELECT * FROM core.{table}) AS q ON true",
        "COPY core.{table} FROM STDIN",
        "SELECT * FROM /* comment */ core.{table}",
        "WITH x AS (SELECT * FROM core.{table}) SELECT * FROM x",
        "EXISTS (SELECT 1 FROM core.{table} t WHERE t.id = %s)",
        "{{_dynamic}} JOIN core.{table} t ON true",
    )
    negatives = (
        # A bare dotted name with no SQL word is a key, not a statement.
        "core.{table}",
        "core.{table}=false",
        "The core.{table} rows are shown here.",
        "Read from core.{table} in the UI.",
        "SELECT * FROM {table}",
        "SELECT * FROM public.{table}",
        "SELECT * FROM other.core.{table}",
        "SELECT * FROM my_core.{table}",
        "SELECT 'FROM core.{table}'",
        "SELECT 1 -- FROM core.{table}",
        "SELECT 1 /* JOIN core.{table} */",
        "SELECT $$FROM core.{table}$$",
        'SELECT * FROM "CORE"."{table}"',
        "SELECT core.{table}(%s)",
        "SELECT * FROM core.{table}(%s)",
    )
    for sql in positives:
        assert _content_sql(sql.format(table=table), fence=CORE), sql
    # With no closed list, a quoted name of any spelling is a core relation.
    assert _content_sql(f'SELECT * FROM "core"."{table.upper()}"', fence=CORE)
    for sql in negatives:
        assert not _content_sql(sql.format(table=table), fence=CORE), sql


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO core.record (type) VALUES (%s)",
        "UPDATE core.tagging SET expires_at = now()",
        "DELETE FROM ONLY core.link WHERE true",
        "TRUNCATE TABLE core.work, core.event",
        "TRUNCATE other, core.state",
        "COPY core.blob (hash) FROM STDIN",
        "WITH x AS (DELETE FROM core.record RETURNING *) SELECT * FROM x",
    ],
)
def test_core_writes(sql: str) -> None:
    assert _content_sql(sql, writes_only=True, fence=CORE)


@pytest.mark.parametrize(
    "sql",
    [
        # The per-type embedding partitions (core/0002_embedding_partition.sql).
        "SELECT * FROM core.embedding_memory",
        "SELECT * FROM core.embedding_gripe e JOIN core.record r ON true",
        "DELETE FROM core.embedding_todo WHERE record = %s",
        "{_dynamic} FROM core.embedding_{_dynamic} WHERE true",
        # Any table, also one upstream adds after this list was written.
        "SELECT * FROM core.not_yet_invented",
        "SELECT core.not_yet_invented.id FROM other",
        "SELECT * FROM core.{_dynamic}",
        "DELETE FROM core.{_dynamic} WHERE record = %s",
        # DDL on core.
        "CREATE TABLE core.embedding_memory PARTITION OF core.embedding "
        "FOR VALUES IN ('memory')",
        "CREATE TABLE IF NOT EXISTS core.scratch (id int)",
        "CREATE UNLOGGED TABLE core.scratch (id int)",
        "ALTER TABLE core.record ADD COLUMN example int",
        "DROP TABLE IF EXISTS core.embedding_memory",
        "CREATE INDEX ON core.embedding_memory (record)",
        "CREATE INDEX x ON ONLY core.embedding (record)",
        "ALTER TABLE other ADD FOREIGN KEY (id) REFERENCES core.record (id)",
        "LOCK TABLE core.record IN SHARE MODE",
    ],
)
def test_any_core_identifier_and_ddl(sql: str) -> None:
    """gr8888542 review: no closed table list; partitions and DDL count."""
    assert _content_sql(sql, fence=CORE), sql


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE core.embedding_memory PARTITION OF core.embedding",
        "CREATE TABLE IF NOT EXISTS core.scratch (id int)",
        "ALTER TABLE core.record ADD COLUMN example int",
        "DROP TABLE core.embedding_{_dynamic}",
        "INSERT INTO core.embedding_memory (record) VALUES (%s)",
    ],
)
def test_core_ddl_and_partitions_are_test_writes(sql: str) -> None:
    assert _content_sql(sql, writes_only=True, fence=CORE), sql


@pytest.mark.parametrize(
    "text",
    [
        "core.fsmonitor=false",
        "core.logAllRefUpdates",
        "core.updated_at",
        "core.{_dynamic}",
        "-c core.quotePath=false",
    ],
)
def test_config_and_state_keys_are_not_core_sql(text: str) -> None:
    assert not _content_sql(text, fence=CORE)


def test_public_fence_does_not_take_ddl_as_a_write() -> None:
    """The ddl switch is the core fence's; the public baseline is unchanged."""
    assert not _content_sql("CREATE TABLE refs (id int)", writes_only=True)
    assert _content_sql("CREATE TABLE core.x (id int)", writes_only=True, fence=CORE)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM core.record FOR UPDATE",
        "INSERT INTO other SELECT * FROM core.record",
        "DELETE FROM other USING core.link WHERE true",
        "SELECT core.put(%s)",
    ],
)
def test_core_reads_are_not_test_writes(sql: str) -> None:
    assert not _content_sql(sql, writes_only=True, fence=CORE)


def test_the_fences_split_tables_from_calls() -> None:
    """A core function call stays with the public fence; a core table is only
    the core fence's, so no expression is counted for the wrong reason."""
    assert _content_sql("SELECT core.state(%s)")
    assert not _content_sql("SELECT core.state(%s)", fence=CORE)
    assert _content_sql("SELECT * FROM core.state", fence=CORE)
    assert not _content_sql("SELECT * FROM core.state")
    assert not _content_sql("SELECT * FROM refs", fence=CORE)


#: A raw core statement in an ordinary module, as a new door might write it.
_PLANTED = (
    "def leak(connection, ref):\n"
    "    return connection.execute(\n"
    '        "SELECT text FROM core.record WHERE id = %s", (ref,)\n'
    "    ).fetchone()\n"
)


def test_a_planted_core_statement_fails_the_ratchet() -> None:
    """gr8888542: a new raw ``core.*`` statement outside the storage owners
    fails against today's frozen baseline, and the public fence misses it."""
    planted = "src/precis/handlers/planted_example.py"
    hits = scan_source(planted, _PLANTED, CORE)
    assert [hit.line for hit in hits] == [3]
    assert scan_source(planted, _PLANTED) == []
    found = {**scan(CORE)["source"], planted: hits}
    with pytest.raises(AssertionError, match="new file") as error:
        _check("source", found, _baseline(CORE.baseline)["source"])
    assert f"{planted}:3: SELECT text FROM core.record" in str(error.value)
    # The same statement in a baselined file raises its count.
    known = "src/precis/todocore/schedule.py"
    found = {**scan(CORE)["source"]}
    found[known] = found[known] + hits
    with pytest.raises(AssertionError, match="count rose"):
        _check("source", found, _baseline(CORE.baseline)["source"])


def test_a_planted_core_write_in_a_test_fails_the_ratchet() -> None:
    planted = "tests/test_planted_example.py"
    seed = 'SEED = "INSERT INTO core.tagging (record, tag) VALUES (%s, %s)"\n'
    hits = scan_source(planted, seed, CORE)
    assert len(hits) == 1
    with pytest.raises(AssertionError, match="new file"):
        _check(
            "tests",
            {**scan(CORE)["tests"], planted: hits},
            _baseline(CORE.baseline)["tests"],
        )


@pytest.mark.parametrize("prefix", CORE_SOURCE_EXEMPT + TEST_EXEMPT)
def test_core_storage_owners_are_exempt(prefix: str) -> None:
    assert scan_source(prefix + "example.py", _PLANTED, CORE) == []


@pytest.mark.parametrize(
    "path", ["src/precis/todorows/example.py", "src/precis/jobrows/names.py"]
)
def test_public_exemptions_do_not_cover_core(path: str) -> None:
    assert len(scan_source(path, _PLANTED, CORE)) == 1


HANDLER_BASE = "src/precis/content/handler.py"
_HANDLER_PRIVATE = frozenset({"_pool", "_connection"})


def _handler_private_uses(sources: dict[str, str]) -> list[str]:
    """``self._pool`` / ``self._connection`` in a ContentHandler subclass.

    Subclasses are found by base-class name across every given module, to a
    fixed point, so a subclass of a subclass counts too. Only ``handler.py``,
    which owns the request's connection, may touch either attribute.
    """
    classes = {
        (rel, node): {
            base.id if isinstance(base, ast.Name) else base.attr
            for base in node.bases
            if isinstance(base, ast.Name | ast.Attribute)
        }
        for rel, text in sources.items()
        for node in ast.walk(ast.parse(text, filename=rel))
        if isinstance(node, ast.ClassDef)
    }
    handlers = {"ContentHandler"}
    grown = True
    while grown:
        more = {node.name for (_, node), bases in classes.items() if bases & handlers}
        grown = not more <= handlers
        handlers |= more
    return [
        f"{rel}:{use.lineno}: {node.name} reads self.{use.attr}"
        for (rel, node), bases in sorted(
            classes.items(), key=lambda item: (item[0][0], item[0][1].lineno)
        )
        if rel != HANDLER_BASE and bases & handlers
        for use in ast.walk(node)
        if isinstance(use, ast.Attribute)
        and use.attr in _HANDLER_PRIVATE
        and isinstance(use.value, ast.Name)
        and use.value.id == "self"
    ]


def test_content_handler_subclasses_do_not_reach_the_connection() -> None:
    """G2/G10 (gr8888542): a kind's door holds no pool or connection of its own.

    Storage goes through ``self._content`` and the gate; ``self._pool`` and
    ``self._connection`` belong to ``handler.py``. None is used today, so there
    is no baseline: the first use fails.
    """
    found = _handler_private_uses(_sources()["source"])
    assert not found, "\n".join(
        [*found, "Use the content interface; the pool belongs to handler.py."]
    )


def test_a_planted_handler_connection_use_fails() -> None:
    planted = {
        "src/precis/content/kinds/planted.py": (
            "from precis.content.handler import ContentHandler\n"
            "class Planted(ContentHandler):\n"
            "    def leak(self):\n"
            "        return self._connection.get()\n"
            "class Deeper(Planted):\n"
            "    def leak(self):\n"
            "        with self._pool.connection() as c:\n"
            "            return c\n"
            "class Other:\n"
            "    def fine(self):\n"
            "        return self._pool\n"
        ),
        HANDLER_BASE: (
            "class ContentHandler:\n    def own(self):\n        return self._pool\n"
        ),
    }
    assert _handler_private_uses(planted) == [
        "src/precis/content/kinds/planted.py:4: Planted reads self._connection",
        "src/precis/content/kinds/planted.py:7: Deeper reads self._pool",
    ]


# The content layer's own boundary, the inverse of the two fences above
# (gr8888994): the fences count SQL on content tables outside the content
# layer; these tests refuse SQL on any other table inside it. At 7b38adfdc a
# todo tag rule read ``web_users`` through ``door._connection`` and every
# test here stayed green.
CONTENT_LAYER = "src/precis/content/"
KINDS = "src/precis/content/kinds/"
#: Schemas the content layer owns whole. In ``public`` it owns only
#: ``CONTENT_TABLES``, which the ``public`` fence counts.
OWNED_SCHEMAS = frozenset({"core"})
_SLOTS = frozenset(
    {"from", "join", "into", "update", "table", "using", "truncate", "references"}
)
#: ``<previous> <slot>`` that names no relation: ``DO UPDATE``, ``FOR
#: UPDATE``, ``ON UPDATE``, ``IS DISTINCT FROM``, ``RETURNS TABLE``.
_NOT_SLOTS = {
    "update": frozenset({"do", "for", "on", "key", "no", "before", "after", "or"}),
    "from": frozenset({"distinct"}),
    "table": frozenset({"returns"}),
}
#: Words before ``(`` that open a subquery or a list, not a function's
#: arguments; inside a call's arguments FROM is ``EXTRACT(x FROM y)``.
_NOT_CALLS = _STARTS | _SQL_WORDS | {"in", "as", "on", "lateral", "any", "all"}
_CREATES = frozenset(
    {"table", "unlogged", "temporary", "temp", "index", "unique", "view", "or"}
)


def _statement(words: list[str], ctes: set[str]) -> bool:
    """Whether a fragment reads as a whole SQL statement, not prose.

    Only a statement's bare or interpolated relation counts: prose such as
    "delete it from the tree" is not SQL, and composable fragments stay with
    the fences.
    """
    rest = [word for word in words if word != "("]
    first, second = (rest + ["", ""])[:2]
    return (
        first == "select"
        or (first == "with" and bool(ctes))
        or (first == "insert" and second == "into")
        or (first == "delete" and second == "from")
        or (first == "update" and "set" in rest)
        or first == "truncate"
        or (first in {"create", "alter", "drop"} and second in _CREATES)
    )


def _ctes(tokens: list[str], words: list[str]) -> set[str]:
    """``name AS (``, ``name (columns) AS [NOT] [MATERIALIZED] (``."""
    names = set()
    for i, word in enumerate(words):
        if word != "as" or not i:
            continue
        after = i + 1
        while after < len(words) and words[after] in {"not", "materialized"}:
            after += 1
        if after >= len(tokens) or tokens[after] != "(":
            continue
        at = i - 1
        if tokens[at] == ")":
            nesting = 0
            while at >= 0:
                nesting += (tokens[at] == ")") - (tokens[at] == "(")
                if not nesting:
                    break
                at -= 1
            at -= 1
        if at >= 0 and _IDENTIFIER.fullmatch(tokens[at]):
            names.add(_name(tokens[at]))
    return names


def _foreign_at(
    tokens: list[str], start: int, slot: str, ctes: set[str], statement: bool
) -> str:
    """The relation after a slot when the content layer does not own it."""
    while start < len(tokens) and tokens[start].lower() in {
        "only",
        "table",
        "if",
        "not",
        "exists",
        "lateral",
    }:
        start += 1
    if start >= len(tokens):
        return ""
    if tokens[start] == "{":
        return "{_dynamic}" if statement else ""
    if not _IDENTIFIER.fullmatch(tokens[start]):
        return ""  # A subquery, VALUES list or punctuation.
    name = _name(tokens[start])
    qualified = start + 2 < len(tokens) and tokens[start + 1] == "."
    end = start + 3 if qualified else start + 1
    if end < len(tokens) and tokens[end] == "(" and slot not in _TABLE_SLOTS:
        return ""  # FROM unnest(...), JOIN core.state(...): a function.
    if not qualified:
        owned = name in _TABLES or name in ctes
        return "" if owned or not statement else name
    target = tokens[start + 2]
    table = _name(target) if _IDENTIFIER.fullmatch(target) else "{_dynamic}"
    if name in OWNED_SCHEMAS or (name == "public" and table in _TABLES):
        return ""
    return f"{name}.{table}"


def _foreign_relations(sql: str) -> list[str]:
    """Relations a fragment reads or writes outside the content layer's own.

    Owned: any ``core.<name>`` and ``CONTENT_TABLES``, bare or
    ``public.``-qualified, plus the fragment's own CTE names. A qualified
    relation in any other schema counts in every SQL-looking fragment; a
    bare or interpolated one only in a whole statement (``_statement``).
    Function calls, subqueries and ``EXTRACT(x FROM y)`` are no relations.
    """
    tokens = [m[0] for m in _TOKEN.finditer(sql) if m.lastgroup != "omit"]
    words = [token.lower() for token in tokens]
    if not tokens or not _looks_sql(tokens) or not _SQL_WORDS & set(words):
        return []
    ctes = _ctes(tokens, words)
    statement = _statement(words, ctes)
    found: list[str] = []
    depth = 0
    calls: set[int] = set()
    lists: set[int] = set()
    for i, token in enumerate(tokens):
        word = words[i]
        previous = words[i - 1] if i else ""
        slot = ""
        if token == "(":
            depth += 1
            following = words[i + 1] if i + 1 < len(words) else ""
            if (
                i
                and _IDENTIFIER.fullmatch(tokens[i - 1])
                and previous not in _NOT_CALLS
                and following not in {"select", "with", "values"}
            ):
                calls.add(depth)
        elif token == ")":
            calls.discard(depth)
            lists.discard(depth)
            depth -= 1
        elif token == ";":
            lists.clear()
        elif word in _END_RELATIONS:
            lists.discard(depth)
        elif token == "," and depth in lists:
            slot = ","
        elif (
            word in _SLOTS
            and previous != "."
            and previous not in _NOT_SLOTS.get(word, ())
            and not (word == "from" and depth in calls)
        ):
            slot = word
            if word in {"from", "join", "using", "truncate"}:
                lists.add(depth)
        if slot:
            relation = _foreign_at(tokens, i + 1, slot, ctes, statement)
            if relation:
                found.append(relation)
    return found


def _foreign_sql(sources: dict[str, str]) -> list[str]:
    """SQL on a relation the content layer does not own, in any content module."""
    return [
        f"{rel}:{line}: {', '.join(found)}"
        for rel, text in sorted(sources.items())
        if rel.startswith(CONTENT_LAYER)
        for line, sql in _strings(ast.parse(text, filename=rel))
        if (found := _foreign_relations(sql))
    ]


def test_the_content_layer_runs_sql_only_on_its_own_tables() -> None:
    """gr8888994: no module under ``src/precis/content/`` names another table.

    Accounts, vault, job and port rows belong to their owners' interfaces, not
    to a kind's SQL. None is named today, so there is no baseline: the first
    one fails.
    """
    found = _foreign_sql(_sources()["source"])
    assert not found, "\n".join(
        [
            *found,
            "The content layer runs SQL on core and its own tables only; "
            "ask the owning module's interface instead.",
        ]
    )


@pytest.mark.parametrize(
    ("sql", "foreign"),
    [
        ("SELECT abbrev, disabled_at FROM web_users WHERE login = %s", ["web_users"]),
        ("SELECT a FROM public.web_users", ["public.web_users"]),
        ("SELECT a FROM vault.secret", ["vault.secret"]),
        ("FROM job.runs r", ["job.runs"]),
        ("SELECT 1 FROM refs r JOIN web_users u ON u.id = r.owner", ["web_users"]),
        ("SELECT 1 FROM refs, web_users", ["web_users"]),
        ("SELECT 1 FROM core.record r, pg_catalog.pg_class c", ["pg_catalog.pg_class"]),
        ("INSERT INTO web_users (login) VALUES (%s)", ["web_users"]),
        ("UPDATE web_users SET abbrev = %s", ["web_users"]),
        ("DELETE FROM web_users WHERE login = %s", ["web_users"]),
        # Writes name no content table: the public fence counts test writes.
        (
            "DELETE FROM grants USING web_users w WHERE w.id = 1",
            ["grants", "web_users"],
        ),
        ("TRUNCATE grants, web_users", ["grants", "web_users"]),
        (
            "INSERT INTO grants (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET id = 1",
            ["grants"],
        ),
        ("CREATE TABLE IF NOT EXISTS audit (id int)", ["audit"]),
        ("SELECT x FROM refs WHERE id IN (SELECT ref FROM grants)", ["grants"]),
        ("SELECT (SELECT n FROM quota) FROM refs", ["quota"]),
        ("SELECT array(SELECT n FROM quota)", ["quota"]),
        ("SELECT a FROM {_dynamic} WHERE b", ["{_dynamic}"]),
        ("SELECT a FROM public.{_dynamic}", ["public.{_dynamic}"]),
        (
            "WITH t AS (SELECT 1) SELECT * FROM t JOIN web_users w ON true",
            ["web_users"],
        ),
    ],
)
def test_foreign_relations_are_found(sql: str, foreign: list[str]) -> None:
    assert _foreign_relations(sql) == foreign


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name, dim FROM core.embedder",
        "SELECT * FROM core.{_dynamic}",
        "SELECT * FROM refs r JOIN public.chunks c ON c.ref = r.id",
        "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
        "SELECT * FROM unnest(%s) AS u(x)",
        "SELECT * FROM core.state(%s)",
        "SELECT extract(epoch FROM r.created_at) FROM refs r",
        "SELECT a IS DISTINCT FROM b FROM refs",
        "SELECT id FROM refs FOR UPDATE",
        "WITH recent (id) AS MATERIALIZED (SELECT id FROM refs) SELECT * FROM recent",
        "SELECT * FROM (VALUES (1)) v(x)",
        "SELECT * FROM refs r JOIN LATERAL (SELECT 1) s ON true",
        # Prose and composable pieces without a qualified foreign name.
        "{_dynamic} (from {_dynamic}: {_dynamic})",
        "delete it from the tree",
        "from the owner's list",
        "with the tag from the user",
        "Where the message is delivered, e.g. discord/<g>/<c>/<t>.",
        " FROM web_users",
    ],
)
def test_owned_relations_and_prose_are_not_foreign(sql: str) -> None:
    assert _foreign_relations(sql) == []


def test_a_planted_foreign_statement_fails() -> None:
    """The 7b38adfdc shape: a kind's tag rule reading ``web_users``."""
    planted = {
        "src/precis/content/kinds/planted.py": (
            "def owner(connection, login):\n"
            "    return connection.execute(\n"
            '        "SELECT abbrev, disabled_at FROM web_users WHERE login = %s",\n'
            "        (login,),\n"
            "    ).fetchone()\n"
        ),
        "src/precis/elsewhere.py": 'SQL = "SELECT 1 FROM web_users"\n',
    }
    assert _foreign_sql(planted) == ["src/precis/content/kinds/planted.py:3: web_users"]


_RAW = frozenset({"_connection", "_pool"})


def _kind_raw_connection_uses(sources: dict[str, str]) -> list[str]:
    """Any ``<x>._connection`` / ``<x>._pool``, or ``getattr`` of either, in a kind.

    Wider than the ``self.`` check above: a tag rule gets the door as an
    argument, and ``door._connection`` is the same raw connection.
    """
    found = []
    for rel, text in sorted(sources.items()):
        if not rel.startswith(KINDS):
            continue
        for node in ast.walk(ast.parse(text, filename=rel)):
            if isinstance(node, ast.Attribute) and node.attr in _RAW:
                found.append(f"{rel}:{node.lineno}: .{node.attr}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "setattr", "hasattr"}
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in _RAW
            ):
                found.append(
                    f"{rel}:{node.lineno}: {node.func.id} {node.args[1].value}"
                )
    return sorted(found, key=lambda line: (line.split(":")[0], int(line.split(":")[1])))


def test_kind_modules_do_not_reach_a_raw_connection() -> None:
    """gr8888994: a kind module touches no door's (or anyone's) connection.

    At 7b38adfdc ``OwnerKeepsTag`` read ``door._connection`` in a tag rule,
    which the subclass check above cannot see. None is used today, so there
    is no baseline: the first use fails.
    """
    found = _kind_raw_connection_uses(_sources()["source"])
    assert not found, "\n".join(
        [*found, "Use the content interface; the connection belongs to handler.py."]
    )


def test_a_planted_kind_raw_connection_use_fails() -> None:
    planted = {
        "src/precis/content/kinds/planted.py": (
            "class Rule:\n"
            "    def __call__(self, who, content, write, door):\n"
            "        connection = door._connection.get()\n"
            "        pool = getattr(door, '_pool')\n"
            "        return connection, pool\n"
        ),
        "src/precis/content/handler.py": "x = self._connection\n",
        "src/precis/content/side.py": "x = content._connection\n",
    }
    assert _kind_raw_connection_uses(planted) == [
        "src/precis/content/kinds/planted.py:3: ._connection",
        "src/precis/content/kinds/planted.py:4: getattr _pool",
    ]


def test_every_core_table_upstream_creates_is_fenced() -> None:
    """Every ``CREATE TABLE core.…`` mcp-dispatch-pg ships, the partition
    template ``core.%I`` included, is matched as DDL and as a read."""
    import mcp_dispatch_pg

    package = Path(mcp_dispatch_pg.__file__).parent
    created = sorted(
        {
            match.lower()
            for path in package.rglob("*.sql")
            for match in re.findall(
                r"create\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?"
                r"core\.(\w+|%I)",
                path.read_text(encoding="utf-8"),
                re.I,
            )
        }
    )
    assert set(CORE_TABLES) <= set(created), f"no core tables under {package}"
    assert "%i" in created  # The per-type embedding partition template.
    for name in created:
        table = "{_dynamic}" if name == "%i" else name
        assert _content_sql(f"CREATE TABLE core.{table} (id int)", fence=CORE)
        assert _content_sql(
            f"CREATE TABLE core.{table} (id int)", writes_only=True, fence=CORE
        )
        assert _content_sql(f"SELECT * FROM core.{table}", fence=CORE)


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


def _two_fences(tmp_path: Path) -> tuple[Path, Path]:
    """Two baselines of three expressions each, as the two fences have."""
    first = _seeded(tmp_path / "first", {})
    second = _seeded(tmp_path / "second", {})
    return first, second


def _files(*paths: Path) -> dict[str, bytes]:
    return {
        str(path): path.read_bytes()
        for base in paths
        for path in sorted(base.parent.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize(
    "argv", [[], ["--delta"], ["--delta", "a", "b"], ["--wrong"], ["--fold", "x"]]
)
def test_a_usage_error_prints_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """Review fix 3: the old loop printed a fence header before the usage."""
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    paths = _two_fences(tmp_path)
    capsys.readouterr()  # The seeding's own output.
    before = _files(*paths)
    with pytest.raises(SystemExit, match="Record a fall"):
        _main(argv, paths)
    assert capsys.readouterr().out == ""
    assert _files(*paths) == before


def test_a_refusal_on_the_second_fence_leaves_the_first_unwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review fix 3: both fences are checked before either file changes."""
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    first, second = _two_fences(tmp_path)
    capsys.readouterr()  # The seeding's own output.
    hit = Statement(1, "a counted expression")
    fell: dict[str, Findings] = {"source": {"src/a.py": [hit], "src/b.py": [hit]}}
    fell["tests"] = {}
    rose: dict[str, Findings] = {"source": {"src/a.py": [hit] * 3, "src/b.py": [hit]}}
    rose["tests"] = {}
    before = _files(first, second)
    with pytest.raises(SystemExit, match="refusing to raise"):
        _main(["--delta", "alert"], (first, second), {first: fell, second: rose})
    assert _files(first, second) == before
    assert capsys.readouterr().out == ""
    # A delta pending on the second fence stops a rewrite of the first too.
    (_deltas_dir(second) / "skill.json").write_text(
        json.dumps({"source": {"src/a.py": -1}}), encoding="utf-8"
    )
    before = _files(first, second)
    with pytest.raises(SystemExit, match=r"delta files exist \(skill.json\)"):
        _main(["--write"], (first, second), {first: fell, second: fell})
    assert _files(first, second) == before
    # And a delta the second baseline cannot bear stops a fold of both.
    (_deltas_dir(second) / "skill.json").write_text(
        json.dumps({"source": {"src/a.py": -5}}), encoding="utf-8"
    )
    (_deltas_dir(first) / "alert.json").write_text(
        json.dumps({"source": {"src/a.py": -1}}), encoding="utf-8"
    )
    before = _files(first, second)
    with pytest.raises(ValueError, match="baseline holds 2"):
        _main(["--fold"], (first, second))
    assert _files(first, second) == before


def test_the_command_line_covers_every_fence() -> None:
    import inspect

    default = inspect.signature(_main).parameters["paths"].default
    assert default == tuple(fence.baseline for fence in FENCES)


def test_both_fences_act_when_both_pass(tmp_path: Path) -> None:
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    first, second = _two_fences(tmp_path)
    hit = Statement(1, "a counted expression")
    fell: dict[str, Findings] = {
        "source": {"src/a.py": [hit], "src/b.py": [hit]},
        "tests": {},
    }
    _main(["--delta", "alert"], (first, second), {first: fell, second: fell})
    for path in (first, second):
        assert json.loads(
            (_deltas_dir(path) / "alert.json").read_text(encoding="utf-8")
        ) == {"source": {"src/a.py": -1}}


#: What the module prints when run with anything else. ``--write`` works with
#: no delta pending and is left out on purpose: no lane needs it.
USAGE = f"Record a fall: {RECORD}\nFold at landing: {FOLD}"

if __name__ == "__main__":
    # Every action runs on both fences, each with its own baseline and deltas,
    # and only after both have passed their checks.
    _main(sys.argv[1:])
