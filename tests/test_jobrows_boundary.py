"""Guard job writes and locking SQL without importing the app or using a DB.

Queue, agent-side, ops, planning and factory reads are checked as well as
writes and locks. The kind-equality parser finds 66 remaining string
expressions outside jobrows: 62 SQL expressions and four prose strings.
Selected files also guard mixed todo/job kind lists.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
JOBROWS = SRC / "precis" / "jobrows"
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

# Files in the extracted layers that held job reads. Guard
# whole files, including SQL fragments, so new reads cannot bypass jobrows.
READ_FILES = (
    "precis/handlers/job.py",
    "precis/handlers/quest.py",
    "precis/plans/lane_breaker.py",
    "precis/plans/lanes.py",
    "precis/plans/outcome.py",
    "precis/plans/red_waiver.py",
    "precis/plans/release.py",
    "precis/plans/templates.py",
    "precis/quest/loop.py",
    "precis/quest/status.py",
    "precis/quest/tick.py",
    "precis/store/_jobs_ops.py",
    "precis/store/_resource_slots_ops.py",
    "precis/todo/guards.py",
    "precis/todo/release_view.py",
    "precis/todo/views.py",
    "precis/todo/work_gripes.py",
    "precis/todo/work_quest.py",
    "precis/todo/work_view.py",
    "precis/workers/_mint.py",
    "precis/workers/auto_check_evaluators/child_job_succeeded.py",
    "precis/workers/auto_check_evaluators/derived_job_succeeded.py",
    "precis/workers/backlog_groom.py",
    "precis/workers/conditions.py",
    "precis/workers/deep_review.py",
    "precis/workers/diagnose_scan.py",
    "precis/workers/dispatch.py",
    "precis/workers/executors/_common.py",
    "precis/workers/executors/_sandbox_stage.py",
    "precis/workers/executors/claude_docker.py",
    "precis/workers/executors/devin_api.py",
    "precis/workers/executors/ssh_node.py",
    "precis/workers/footprint_admission.py",
    "precis/workers/factory_rescue.py",
    "precis/workers/gripe_dispatch.py",
    "precis/workers/halt_recovery.py",
    "precis/workers/health_digest.py",
    "precis/workers/heartbeat.py",
    "precis/workers/job_types/memory_triage.py",
    "precis/workers/job_types/lane_health.py",
    "precis/workers/job_types/pin_bump.py",
    "precis/workers/job_types/plan_dispatch.py",
    "precis/workers/job_types/quest_tick.py",
    "precis/workers/job_types/release_poll.py",
    "precis/workers/job_types/run_slice.py",
    "precis/workers/nursery.py",
    "precis/workers/repo_lease.py",
    "precis/workers/run_quality.py",
    "precis/workers/schedule/worker.py",
    "precis/workers/scheduler.py",
    "precis/workers/secret_check.py",
    "precis/workers/sweeper.py",
    "precis/workers/transcript_audit.py",
    "precis/workers/wake_runner.py",
)

# file -> count; any future exception must explain why it stays here.
READ_ALLOWANCES: dict[str, int] = {}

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
    def test_selected_layer_reads_live_in_jobrows(self) -> None:
        for name in READ_FILES:
            path = SRC / name
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            lines = [
                line
                for line, sql in _strings(tree)
                if JOB_KIND.search(sql) or MIXED_JOB_KIND.search(sql)
            ]
            self.assertEqual(
                len(lines),
                READ_ALLOWANCES.get(name, 0),
                f"Job SQL remains in {name}: {lines}",
            )
        self.assertLessEqual(READ_ALLOWANCES.keys(), set(READ_FILES))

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
                    if not path.is_relative_to(JOBROWS):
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
