"""Guard all job-row SQL without importing the app or using a DB.

Every Python file under src is checked for job kind equality and mixed
kind lists. Four string expressions remain outside jobrows: user-facing
prose covered by READ_ALLOWANCES, with no remaining SQL expressions.
By-number job writes and reads are also checked in the emptied functions:
SQL touching refs, ref_tags or chunks with a bound ref_id or parent_id must
live in jobrows, except counted reads of other rows. The 279 generic or
mixed-kind by-number sites and 10 unknown sites are outside this guard.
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

# file -> count. These are prose shown to users, not SQL.
READ_ALLOWANCES: dict[str, int] = {
    "precis/cli/jobs_admin.py": 1,  # force-kill command help
    "precis/cli/registry.py": 1,  # force-kill command registry description
    "precis/cli/schema_doc.py": 1,  # generated schema documentation explanation
    "precis/workers/registry.py": 1,  # planner service description
}

# UPDATE refs statements that stay in a function of EMPTIED_FUNCTIONS because
# they write a row that is not a job: (module, function) -> how many.
WRITES_ANOTHER_ROW = {
    # marks the reviewed todo
    ("workers/run_quality.py", "mint_review"): 1,
}

# Functions whose by-number job writes moved in this run, including further
# writes found in the edited files. Qualified names include nested functions.
EMPTIED_FUNCTIONS = (
    ("workers/executors/_common.py", "claim_executor_jobs._stamp_lease_identity"),
    ("workers/executors/_common.py", "claim_executor_jobs._finish_claim"),
    ("workers/executors/_common.py", "renew_lease_if_mine"),
    ("workers/executors/_common.py", "yield_claim"),
    ("workers/executors/_common.py", "release_job_reservation"),
    ("workers/executors/_common.py", "park_job_until"),
    ("workers/executors/_common.py", "handle_memory_kill"),
    ("workers/executors/_common.py", "set_meta"),
    ("workers/executors/claude_docker.py", "_claim"),
    ("workers/executors/claude_docker.py", "_poll_job"),
    ("workers/executors/claude_docker.py", "_requeue_for_stage"),
    ("workers/executors/claude_inproc.py", "run_claude_inproc_pass._claim_slots"),
    ("workers/executors/coordinator.py", "run_coordinator_pass"),
    ("workers/executors/coordinator.py", "_persist_dispatch_result"),
    ("workers/executors/devin_api.py", "run_devin_api_pass"),
    ("workers/executors/devin_api.py", "_requeue"),
    ("workers/executors/job_inproc.py", "run_job_inproc_pass"),
    ("workers/executors/ssh_node.py", "run_ssh_node_pass"),
    ("workers/executors/ssh_node.py", "_poll_step"),
    ("workers/executors/ssh_node.py", "_reap_detached_job"),
    ("workers/executors/ssh_node.py", "_pin_to_submitting_node"),
    ("workers/executors/ssh_node.py", "_run_one"),
    ("workers/wake_runner.py", "_clear_lease"),
    ("workers/repo_lease.py", "release"),
    ("workers/repo_lease.py", "acquire"),
    ("handlers/job.py", "JobHandler._retry_job"),
    ("store/_tags_ops.py", "_stamp_job_completion"),
    ("workers/run_quality.py", "mint_review"),
    ("workers/sweeper.py", "_gc_transcripts"),
    ("plans/outcome.py", "record_verdict"),
)


# Functions whose job-only by-number SQL lives in jobrows.
BY_NUMBER_EMPTIED = (
    ("precis/handlers/_numeric_ref.py", "NumericRefHandler.tag"),
    ("precis/handlers/job.py", "JobHandler._delete"),
    ("precis/handlers/job.py", "JobHandler._extend_job"),
    ("precis/handlers/job.py", "JobHandler._live_job_snapshot"),
    ("precis/handlers/job.py", "JobHandler._refuse_job_delete"),
    ("precis/handlers/job.py", "JobHandler._retarget_job"),
    ("precis/handlers/job.py", "JobHandler.put"),
    ("precis/quest/pourbaix_map.py", "scan_jobs_many"),
    ("precis/store/_draft_ops.py", "DraftStore.job_fail_reason"),
    ("precis/store/job_artifacts.py", "write_artifact"),
    ("precis/todorows/activity.py", "todo_children_created_since"),
    ("precis/todorows/data.py", "metadata"),
    ("precis/todorows/data.py", "sandbox_harvest_folder_id"),
    ("precis/todo/views.py", "_latest_job_event_reasons"),
    ("precis/todo/work_view.py", "_job_sentences"),
    ("precis/utils/job_bubble.py", "_is_infra_failure"),
    ("precis/utils/job_bubble.py", "_lookup_parent"),
    ("precis/workers/child_compute.py", "job_stop_reason"),
    ("precis/workers/executors/_common.py", "claim_executor_jobs._finish_claim"),
    ("precis/workers/executors/_common.py", "handle_memory_kill._act"),
    ("precis/workers/executors/_common.py", "is_cancel_requested"),
    ("precis/workers/executors/_common.py", "park_job_until"),
    ("precis/workers/executors/_common.py", "release_job_reservation"),
    ("precis/workers/executors/_common.py", "yield_claim"),
    ("precis/workers/executors/_sandbox_harvest.py", "_link_supersedes_lineage"),
    ("precis/workers/executors/_sandbox_stage.py", "get_stage"),
    ("precis/workers/executors/claude_docker.py", "_duration_seconds"),
    ("precis/workers/executors/claude_docker.py", "_reap_orphan_read_mcp"),
    ("precis/workers/executors/claude_inproc.py", "_build_job_result_text"),
    ("precis/workers/executors/claude_inproc.py", "_job_params"),
    ("precis/workers/executors/claude_inproc.py", "_parent_todo_id"),
    ("precis/workers/executors/coordinator.py", "_children_wake_deadline_s"),
    ("precis/workers/executors/ssh_node.py", "_dispatch_bounded"),
    ("precis/workers/executors/ssh_node.py", "_kill_and_terminalize"),
    ("precis/workers/executors/ssh_node.py", "_persist_detached_handle"),
    ("precis/workers/executors/ssh_node.py", "_reconcile_mid_submit"),
    ("precis/workers/factory_rescue.py", "_breaker_wait_started"),
    ("precis/workers/job_types/briefing.py", "_request_retry"),
    ("precis/workers/job_types/graph_garden.py", "_on_failed"),
    ("precis/workers/job_types/memory_triage.py", "_evidence"),
    ("precis/workers/job_types/survey_extract.py", "_phase_await"),
    ("precis/workers/job_types/survey_extract.py", "_phase_extract"),
    ("precis/workers/job_types/survey_extract.py", "_survey_dispatch"),
    ("precis/workers/survey_requeue.py", "_job_status"),
    ("precis/workers/survey_requeue.py", "_sweep_revision_requests"),
    ("precis/workers/survey_requeue.py", "requeue_after_body_replace"),
    ("precis/workers/sweeper.py", "_reap_overqueued"),
    ("precis/workers/wake_runner.py", "_cancel_parked"),
    ("precis/workers/wake_runner.py", "_requeue"),
    ("precis/workers/wake_runner.py", "_requeue_degraded"),
    ("precis/workers/wake_runner.py", "_still_in"),
    ("precis/workers/wake_runner.py", "_tag_present"),
    ("precis_pathway/seed_job.py", "_harvest_scratch"),
    ("precis_pathway/seed_job.py", "_job_stamped"),
    ("precis_web/routes/status.py", "_now_jobs"),
    ("precis_web/routes/todo.py", "_job_notes"),
    ("precis_web/routes/todo.py", "_parent_todo_id"),
)


# (file, function) -> remaining expressions, counted separately from job SQL.
BY_NUMBER_ALLOWANCES = {
    # The lineage pointer is on the owning todo, whose number is todo_id.
    ("precis/todorows/data.py", "sandbox_harvest_folder_id"): 1,
    # The owning todo's metadata and newly created child count are content reads.
    ("precis/todorows/data.py", "metadata"): 1,
    ("precis/todorows/activity.py", "todo_children_created_since"): 1,
    # The title cohort contains quest numbers resolved from the job metadata.
    ("precis_web/routes/status.py", "_now_jobs"): 1,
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
        trees = {}
        violations = []
        for module, name in EMPTIED_FUNCTIONS:
            path = SRC / "precis" / module
            if module not in trees:
                trees[module] = _functions(
                    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                )
            self.assertIn(
                name, trees[module], f"Missing guarded function {module}:{name}"
            )
            lines = [
                line
                for line, sql in _strings(trees[module][name])
                if UPDATE_REFS.search(sql)
            ]
            if len(lines) != WRITES_ANOTHER_ROW.get((module, name), 0):
                violations.append(f"precis/{module}:{lines} ({name})")
        self.assertEqual(
            violations, [], "By-number UPDATE refs remains:\n" + "\n".join(violations)
        )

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
