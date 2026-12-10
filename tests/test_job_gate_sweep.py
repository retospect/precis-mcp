"""No public write verb of the job handler reaches core storage ungated.

A static sweep of ``src/precis/handlers/job.py`` (gr8888537). A core write
is a call that stores through Content (``content.put/tag/link/edit/...``,
on ``bind(...)`` directly or on any name a method binds from ``bind(...)``),
through the run module (``jobrun.*``) or through a named run transition
(``run_state.*``, ``state_runs.*``). The gate call is ``self._gate(...)``,
which runs ``precis.content.gate`` (read-only refusal, the surface, the
shared tag rules, check_read on the records written, check_write).

The rule is judged per path, not per line: each method's statements are
walked in order carrying whether every path that reaches this point has
passed a gate call. A gate inside one branch of an ``if`` or ``try``
carries past it only when every other branch gated too or leaves (return,
raise, continue, break); a gate inside a loop body does not carry past the
loop (it may run no times). A write reached on a path that has not gated
is ungated. A private method that writes ungated passes only when each
call to it in the class is on a gated path; an ungated call counts as a
write of its caller. A public method may not write ungated at all.

Out of scope, by design: ``self.store.*`` (the old tables, frozen on a
copied database) and ``bubble_job_failure`` (the lifecycle's own failure
bubble, the same write the worker makes; on core it runs only after
``_tag_run``'s gate). ``_write_tag_add`` is also called by
``NumericRefHandler.tag``, which the job kind reaches only off the run
module (the old tables), so the in-class callers are the ones judged.

On the pre-fix tree (main at b3bfde5d76d) the sweep reports ``put``,
``tag`` and each ungated call under them: put -> _extend_job, _retarget_job,
_retry_job, _wake_job; tag -> _tag_run; _tag_run -> _write_tag_add.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src/precis/handlers/job.py"

CONTENT_WRITES = frozenset(
    {"put", "tag", "link", "unlink", "edit", "retire", "restore", "delete", "purge"}
)
#: Module names whose every call stores.
WRITE_MODULES = frozenset({"jobrun", "run_state", "state_runs"})


@dataclass
class _Method:
    name: str
    #: Lines of core writes reached on a path that has not gated.
    writes: list[int] = field(default_factory=list)
    #: Calls to other methods of the class: (name, line, on a gated path).
    calls: list[tuple[str, int, bool]] = field(default_factory=list)


def _bound_names(method: ast.FunctionDef) -> set[str]:
    """``content`` and every name the method assigns from ``bind(...)``."""
    names = {"content"}
    for node in ast.walk(method):
        if isinstance(node, ast.Assign) and _is_bind(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif (
            isinstance(node, ast.AnnAssign | ast.NamedExpr)
            and node.value is not None
            and _is_bind(node.value)
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _is_bind(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "bind"
    )


class _Walk:
    """One method's statements, walked in order with a per-path gate flag."""

    def __init__(self, method: _Method, bound: set[str]) -> None:
        self.method = method
        self.bound = bound

    def _calls(self, nodes: Iterable[ast.AST], gated: bool) -> bool:
        """Judge the calls in some expressions, in source order."""
        calls = [
            node
            for root in nodes
            for node in ast.walk(root)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        calls.sort(key=lambda c: (c.lineno, c.col_offset))
        gate_at: list[ast.Call] = []
        for call in calls:
            func = call.func
            assert isinstance(func, ast.Attribute)
            target = func.value
            if isinstance(target, ast.Name) and target.id == "self":
                if func.attr == "_gate":
                    gate_at.append(call)
                else:
                    self.method.calls.append((func.attr, call.lineno, gated))
            elif (isinstance(target, ast.Name) and target.id in WRITE_MODULES) or (
                (
                    (isinstance(target, ast.Name) and target.id in self.bound)
                    or _is_bind(target)
                )
                and func.attr in CONTENT_WRITES
            ):
                if not gated:
                    self.method.writes.append(call.lineno)
        # A gate call is complete once its statement's expression is: what
        # the statement evaluates alongside it is judged on the path before.
        return gated or bool(gate_at)

    def block(self, body: list[ast.stmt], gated: bool) -> tuple[bool, bool]:
        """Walk a statement list: (gated at its end, every path leaves it)."""
        for stmt in body:
            gated, leaves = self.stmt(stmt, gated)
            if leaves:
                return True, True
        return gated, False

    def _branches(self, gated: bool, *bodies: list[ast.stmt]) -> tuple[bool, bool]:
        """Join branches: gated when every branch that falls through gated."""
        ends = [self.block(body, gated) for body in bodies]
        through = [g for g, leaves in ends if not leaves]
        if not through:
            return True, True
        return all(through), False

    def stmt(self, stmt: ast.stmt, gated: bool) -> tuple[bool, bool]:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            # A nested function runs when it is called: judged as if it ran
            # here, on the path that defines it.
            self.block(stmt.body, gated)
            return gated, False
        if isinstance(stmt, ast.ClassDef):
            return gated, False
        if isinstance(stmt, ast.Return | ast.Raise):
            self._calls([stmt], gated)
            return True, True
        if isinstance(stmt, ast.Continue | ast.Break):
            return True, True
        if isinstance(stmt, ast.If):
            gated = self._calls([stmt.test], gated)
            return self._branches(gated, stmt.body, stmt.orelse)
        if isinstance(stmt, ast.For | ast.AsyncFor | ast.While):
            head = [stmt.test] if isinstance(stmt, ast.While) else [stmt.iter]
            gated = self._calls(head, gated)
            # The body may run no times, and a break skips the else: a
            # gate inside either does not carry past the loop.
            self.block(stmt.body, gated)
            self.block(stmt.orelse, gated)
            return gated, False
        if isinstance(stmt, ast.With | ast.AsyncWith):
            gated = self._calls([item.context_expr for item in stmt.items], gated)
            return self.block(stmt.body, gated)
        if isinstance(stmt, ast.Try | ast.TryStar):
            # A handler may start anywhere in the body: before its gate.
            end, leaves = self.block(stmt.body, gated)
            if not leaves:
                end, leaves = self.block(stmt.orelse, end)
            outcomes = [] if leaves else [end]
            for handler in stmt.handlers:
                h_end, h_leaves = self.block(handler.body, gated)
                if not h_leaves:
                    outcomes.append(h_end)
            joined = all(outcomes) if outcomes else True
            f_end, f_leaves = self.block(stmt.finalbody, joined)
            return f_end, f_leaves or not outcomes
        if isinstance(stmt, ast.Match):
            gated = self._calls([stmt.subject], gated)
            bodies = [case.body for case in stmt.cases]
            if not any(
                isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
                for case in stmt.cases
            ):
                bodies.append([])  # no case matched
            return self._branches(gated, *bodies)
        return self._calls([stmt], gated), False


def _methods(source: str, cls: str) -> dict[str, _Method]:
    tree = ast.parse(source)
    (owner,) = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == cls
    ]
    methods: dict[str, _Method] = {}
    for item in owner.body:
        if not isinstance(item, ast.FunctionDef):
            continue
        method = _Method(item.name)
        _Walk(method, _bound_names(item)).block(item.body, False)
        methods[item.name] = method
    return methods


def ungated(source: str, cls: str = "JobHandler") -> list[str]:
    """Every method of ``cls`` that reaches a core write without a gate."""
    methods = _methods(source, cls)
    # A call to a method that writes ungated is a write of the caller.
    writers = {name for name, method in methods.items() if method.writes}
    while True:
        more = {
            name
            for name, method in methods.items()
            if name not in writers
            and any(
                callee in writers and not gated for callee, _, gated in method.calls
            )
        }
        if not more:
            break
        writers |= more
    found: list[str] = []
    for name in sorted(writers):
        callers = [
            caller
            for caller in methods.values()
            if any(callee == name for callee, _, _ in caller.calls)
        ]
        if not name.startswith("_") or not callers:
            found.append(name)
            continue
        for caller in callers:
            for callee, _, gated in caller.calls:
                if callee == name and not gated:
                    found.append(f"{caller.name} -> {name}")
    return sorted(set(found))


def test_every_core_write_of_the_job_handler_passes_the_gate() -> None:
    source = SOURCE.read_text(encoding="utf-8")
    assert "def _gate(" in source
    assert ungated(source) == []


def test_the_sweep_sees_each_shape_of_an_ungated_write() -> None:
    """The sweep is not vacuous: each write shape, ungated, is reported."""
    source = """
class JobHandler:
    def put(self, conn):
        content.tag(1, add=["x"])

    def tag(self, conn):
        self._helper(conn)

    def _helper(self, conn):
        jobrun.event(conn, 1, "e", "a", {})

    def link(self, conn):
        bind(conn, actor="a").link(1, "rel", 2)

    def edit(self, conn):
        run_state.cancel(None, 1)
        self._gate(conn, "edit")

    def delete(self, conn):
        self._gate(conn, "delete")
        self._helper(conn)
        content.retire(1)

    def get(self, conn):
        return content.get(1)

    def unlink(self, conn, mode):
        if mode == "settings":
            self._gate(conn, "put")
            return None
        state_runs.cancel(conn, 1)

    def retire(self, conn, mode):
        if mode:
            self._gate(conn, "put")
        store = bind(conn, actor="a")
        store.unlink(1, "rel", 2)

    def restore(self, conn, ids):
        for one in ids:
            self._gate(conn, "put")
        content.restore(1)

    def purge(self, conn):
        try:
            self._gate(conn, "put")
        except ValueError:
            pass
        content.purge(1)

    def wake(self, conn, mode):
        if mode:
            self._gate(conn, "put")
        else:
            raise ValueError(mode)
        with conn.tx():
            content.tag(1, add=["y"])
        for one in range(2):
            self._gate(conn, "put")
            jobrun.event(conn, one, "e", "a", {})
"""
    # delete gates before both its writes; edit gates only after its write;
    # unlink gates on the branch that returns, not the one that writes;
    # retire gates on one branch only, then writes through a bound name;
    # restore gates in a loop that may not run; purge gates in a try whose
    # handler falls through; wake gates on every path that goes on.
    assert ungated(source) == [
        "edit",
        "link",
        "purge",
        "put",
        "restore",
        "retire",
        "tag",
        "tag -> _helper",
        "unlink",
    ]
