"""Guard job SQL without importing the app or using a database.

Every Python module is checked for direct job queries. Also guard operations
using a bound ref_id across the native worker and the job handler, including
new methods. The generic todo modules have narrower, named checks.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
JOBROWS = SRC / "precis" / "jobrows"
# Test helpers may hold SQL, as the content SQL rule also allows
# (tests/test_content_sql_ratchet.py, SOURCE_EXEMPT): the job-run fixture
# installs a guard against old job-row writes on a disposable database.
TESTING = SRC / "precis" / "testing"
JOB_KIND = re.compile(r"\bkind\s*=\s*(['\"])job\1", re.IGNORECASE)
MIXED_JOB_KIND = re.compile(r"\bkind\s+IN\s*\([^)]*(['\"])job\1", re.IGNORECASE)
WRITE_OR_LOCK = re.compile(
    r"\b(?:UPDATE|DELETE|INSERT)\b|\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b"
    r"|\bSKIP\s+LOCKED\b",
    re.IGNORECASE,
)
UPDATE_REFS = re.compile(r"\bUPDATE\s+refs\b", re.IGNORECASE)

# Statements that match the write/lock rule and are not job writes of this
# run: file -> how many. The number may only fall; an entry leaves when the
# reads of its file move into jobrows.
LOCKS_ANOTHER_ROW: dict[str, int] = {}

READ_ALLOWANCES: dict[str, int] = {}


def _native_job_modules() -> list[Path]:
    base = SRC / "precis"
    workers = base / "workers"
    return sorted(
        {
            base / "handlers/job.py",
            *workers.glob("claim_*.py"),
            *(workers / "executors").rglob("*.py"),
            *(
                workers / f"{name}.py"
                for name in (
                    "admission",
                    "footprint_admission",
                    "heartbeat",
                    "run_state",
                    "sweeper",
                    "sweep_runs",
                    "wake_runner",
                )
            ),
        }
    )


BY_NUMBER_EMPTIED = (
    ("precis/todorows/activity.py", "todo_children_created_since"),
    ("precis/todorows/data.py", "metadata"),
    ("precis/todorows/data.py", "sandbox_harvest_folder_id"),
    ("precis/utils/job_bubble.py", "_is_infra_failure"),
    ("precis/utils/job_bubble.py", "_lookup_parent"),
)


# (file, function) -> remaining expressions, counted separately from job SQL.
BY_NUMBER_ALLOWANCES = {
    # The lineage pointer is on the owning todo, whose number is todo_id.
    ("precis/todorows/data.py", "sandbox_harvest_folder_id"): 1,
    # The owning todo's metadata and newly created child count are content reads.
    ("precis/todorows/data.py", "metadata"): 1,
    ("precis/todorows/activity.py", "todo_children_created_since"): 1,
}

ROW_TABLE = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:refs|ref_tags|chunks)\b", re.I
)
_PARAMETER = r"%(?:s|\([^)]+\)s)"
_ROW_NUMBER = r"(?:[a-z_][a-z_0-9]*\.)?(?:ref_id|parent_id)"
BOUND_ROW_NUMBER = re.compile(
    rf"\b{_ROW_NUMBER}\s*(?:=|<>|!=|<=|>=|<|>|IN\b|IS\s+(?:NOT\s+)?DISTINCT\s+FROM)"
    rf"\s*(?:(?:ANY|ALL)\s*\()?\s*\(?\s*{_PARAMETER}"
    rf"|{_PARAMETER}\s*(?:::[a-z_][a-z_0-9]*)?\s*(?:=|<>|!=|<=|>=|<|>)\s*{_ROW_NUMBER}\b",
    re.I,
)
ROW_INSERT = re.compile(
    r"\bINSERT\s+INTO\s+(?:refs|ref_tags|chunks)\s*\(([^)]+)\)\s*VALUES\s*"
    rf"\(((?:{_PARAMETER}|[^)])+)\)",
    re.I,
)


def _by_number_sql(sql: str) -> bool:
    """Recognize SQL binding a row number in a predicate or INSERT values."""
    if not ROW_TABLE.search(sql):
        return False
    if BOUND_ROW_NUMBER.search(sql):
        return True
    for insert in ROW_INSERT.finditer(sql):
        columns = insert[1].split(",")
        values = insert[2].split(",")
        for column, value in zip(columns, values):
            if column.strip().lower() in {"ref_id", "parent_id"} and re.search(
                _PARAMETER, value
            ):
                return True
    return False


def _text_of(node: ast.AST) -> str:
    """Render constant SQL and interpolated/concatenated SQL as one expression."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
            else "{" + ast.unparse(value) + "}"
            for value in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text_of(node.left) + _text_of(node.right)
    return "{" + ast.unparse(node) + "}"


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    """Collect complete string expressions once, omitting module/class/function docs."""
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    docs = {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    found = {}
    for node in ast.walk(tree):
        if node in docs:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if isinstance(parents.get(node), ast.JoinedStr):
                continue
        elif not isinstance(node, ast.JoinedStr):
            continue
        top: ast.expr = node
        while True:
            parent = parents.get(top)
            if not (isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Add)):
                break
            top = parent
        found[top.lineno, top.col_offset] = (top.lineno, _text_of(top))
    return list(found.values())


def _functions(tree: ast.AST, prefix: str = "") -> dict[str, ast.AST]:
    result: dict[str, ast.AST] = {}
    for child in ast.iter_child_nodes(tree):
        nested_prefix = prefix
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            qualified = prefix + child.name
            if not isinstance(child, ast.ClassDef):
                result[qualified] = child
            nested_prefix = qualified + "."
        result.update(_functions(child, nested_prefix))
    return result


class TestJobrowsBoundary(unittest.TestCase):
    def test_all_job_reads_live_in_jobrows(self) -> None:
        found: dict[str, list[int]] = {}
        for path in sorted(SRC.rglob("*.py")):
            if path.is_relative_to(JOBROWS) or path.is_relative_to(TESTING):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            lines = [
                line
                for line, sql in _strings(tree)
                if JOB_KIND.search(sql) or MIXED_JOB_KIND.search(sql)
            ]
            if lines:
                found[str(path.relative_to(SRC))] = lines
        for name in sorted(found.keys() | READ_ALLOWANCES.keys()):
            self.assertEqual(
                len(found.get(name, [])),
                READ_ALLOWANCES.get(name, 0),
                f"Job SQL remains in {name}: {found.get(name, [])}",
            )

    def test_public_functions_have_named_typed_arguments_and_docs(self) -> None:
        for path in sorted(JOBROWS.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if node.name.startswith("_"):
                    continue
                with self.subTest(module=path.name, function=node.name):
                    self.assertTrue(ast.get_docstring(node))
                    args = node.args
                    self.assertFalse(args.posonlyargs)
                    # names implements jobrun's positional connection/run API.
                    if path.name != "names.py":
                        self.assertLessEqual(len(args.args), 1)
                        if args.args:
                            self.assertEqual(args.args[0].arg, "conn")
                    self.assertIsNone(args.vararg)
                    self.assertIsNone(args.kwarg)
                    for arg in [*args.args, *args.kwonlyargs]:
                        self.assertIsNotNone(arg.annotation, arg.arg)

    def test_job_writes_and_locks_live_in_jobrows(self) -> None:
        found: dict[str, list[int]] = {}
        for path in sorted(SRC.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for line, sql in _strings(tree):
                if JOB_KIND.search(sql) and WRITE_OR_LOCK.search(sql):
                    if not (
                        path.is_relative_to(JOBROWS) or path.is_relative_to(TESTING)
                    ):
                        found.setdefault(str(path.relative_to(SRC)), []).append(line)
        violations = [
            f"{name}: lines {lines}, {LOCKS_ANOTHER_ROW.get(name, 0)} allowed"
            for name, lines in sorted(found.items())
            if len(lines) > LOCKS_ANOTHER_ROW.get(name, 0)
        ]
        self.assertEqual(
            violations,
            [],
            "Job write/lock SQL outside jobrows:\n" + "\n".join(violations),
        )
        stale = sorted(
            name
            for name, allowed in LOCKS_ANOTHER_ROW.items()
            if len(found.get(name, [])) < allowed
        )
        self.assertEqual(stale, [], "LOCKS_ANOTHER_ROW allows more than is there")

    def test_by_number_writes_were_removed(self) -> None:
        for path in [*_native_job_modules(), SRC / "precis/store/_tags_ops.py"]:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            lines = [line for line, sql in _strings(tree) if UPDATE_REFS.search(sql)]
            with self.subTest(path=path):
                self.assertEqual(lines, [], f"Legacy ref writes in {path} at {lines}")

    def test_native_job_modules_do_not_access_legacy_rows_by_number(self) -> None:
        paths = _native_job_modules()
        self.assertIn(SRC / "precis/workers/executors/_common.py", paths)
        self.assertIn(SRC / "precis/workers/claim_gates.py", paths)
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            lines = [line for line, sql in _strings(tree) if _by_number_sql(sql)]
            with self.subTest(path=path):
                self.assertEqual(lines, [], f"Bound ref id in {path} at {lines}")

    def test_by_number_sql_was_removed(self) -> None:
        trees = {}
        self.assertTrue(set(BY_NUMBER_ALLOWANCES).issubset(BY_NUMBER_EMPTIED))
        self.assertEqual(len(BY_NUMBER_EMPTIED), len(set(BY_NUMBER_EMPTIED)))
        for file, name in BY_NUMBER_EMPTIED:
            path = SRC / file
            if file not in trees:
                trees[file] = _functions(
                    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                )
            self.assertIn(name, trees[file], f"Missing guarded function {file}:{name}")
            lines = [
                line for line, sql in _strings(trees[file][name]) if _by_number_sql(sql)
            ]
            with self.subTest(file=file, function=name):
                self.assertEqual(
                    len(lines),
                    BY_NUMBER_ALLOWANCES.get((file, name), 0),
                    f"By-number SQL remains in {file}:{name}: {lines}",
                )

    def test_by_number_parser(self) -> None:
        examples = (
            "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
            "SELECT text FROM chunks WHERE chunks.ref_id = ANY(%(ids)s)",
            "SELECT value FROM ref_tags WHERE ref_id IN (%s)",
            "UPDATE refs SET parent_id = %s WHERE title = %s",
            "SELECT 1 FROM refs r WHERE %(id)s = r.ref_id",
            "DELETE FROM chunks WHERE ref_id = %s",
            "INSERT INTO ref_tags (ref_id, tag_id) VALUES (%s, %s)",
            "INSERT INTO ref_tags (ref_id, tag_id) VALUES (%(id)s, %(tag)s)",
            "INSERT INTO refs (title, parent_id) VALUES (%s, %s)",
        )
        for sql in examples:
            with self.subTest(sql=sql):
                self.assertTrue(_by_number_sql(sql))
        for sql in (
            "SELECT * FROM other_table WHERE ref_id = %s",
            "SELECT * FROM chunks WHERE chunk_id = %s",
            "SELECT * FROM refs WHERE ref_id = other.ref_id",
            "SELECT ref_id FROM refs WHERE title = %s",
            "INSERT INTO ref_tags (ref_id, tag_id) VALUES (42, %s)",
        ):
            with self.subTest(sql=sql):
                self.assertFalse(_by_number_sql(sql))

    def test_parser_handles_strings_fstrings_and_concatenation(self) -> None:
        tree = ast.parse(
            """
plain = "UPDATE refs SET meta = '{}' WHERE kind= 'job'"
dynamic = f"SELECT * FROM refs WHERE kind = 'job' {condition} FOR NO KEY UPDATE"
concatenated = "SELECT * FROM refs WHERE kind = \\"job\\" " + suffix + " SKIP LOCKED"
deleted = "DELETE FROM refs WHERE kind = 'job'"
inserted = "INSERT INTO refs SELECT * FROM refs WHERE kind = 'job'"
read = "SELECT * FROM refs WHERE kind = 'job'"
"""
        )
        strings = _strings(tree)
        self.assertEqual(len(strings), 6)
        self.assertEqual(
            sum(
                bool(JOB_KIND.search(sql) and WRITE_OR_LOCK.search(sql))
                for _, sql in strings
            ),
            5,
        )

    def test_parser_omits_docstrings(self) -> None:
        tree = ast.parse(
            '''
"""UPDATE refs WHERE kind = 'job'"""
class Example:
    """SELECT * FROM refs WHERE kind = 'job' FOR UPDATE"""
    def run(self):
        """DELETE FROM refs WHERE kind = 'job'"""
        return "SELECT * FROM refs WHERE kind = 'job'"
'''
        )
        self.assertEqual(_strings(tree), [(7, "SELECT * FROM refs WHERE kind = 'job'")])


if __name__ == "__main__":
    unittest.main()
