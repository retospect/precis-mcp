"""Slice reads that select pending land gates from a plan's core tree."""

from __future__ import annotations

from mcp_dispatch_pg import Content

from precis.todocore import plan, read


def pending_sha_gates(
    content: Content, *, root: int, todo_id: int, pending_sha: str
) -> list[tuple[int, bool]]:
    """Live pending SHA gates in a plan, and their dependency on the build."""
    rows = plan.members(content, root)
    gates = []
    for row in rows:
        gate = read.value(row, "gate")
        if (
            isinstance(gate, dict)
            and gate.get("kind") == "sha-in-prod"
            and isinstance(gate.get("args"), dict)
            and gate["args"].get("sha") == pending_sha
        ):
            gates.append(row.id)
    edges = content.links(gates, types="blocked-by") if gates else []
    mine = {edge.src for edge in edges if edge.dst == todo_id}
    return [(id, id in mine) for id in sorted(gates)]


def generated_preland_reviewers(
    content: Content, *, source_handle: str, preland_review_key: str
) -> list[tuple[int]]:
    """Live pre-land reviewer todos generated from a source handle."""
    found: list[tuple[int]] = []
    offset = 0
    while True:
        rows = content.find(
            types="todo",
            limit=1000,
            offset=offset,
        )
        assert isinstance(rows, list)
        found.extend(
            (row.id,)
            for row in rows
            if isinstance(generate := read.value(row, "generate"), dict)
            and generate.get("role") == "reviewer"
            and generate.get("from") == source_handle
            and read.value(row, preland_review_key) is True
        )
        if len(rows) < 1000:
            return sorted(found)
        offset += len(rows)


def review_findings_for_build(
    content: Content, *, review_build: str, landed_sha: str
) -> list[tuple[str | None]]:
    """Gripe findings already recorded for a build and SHA, including retired."""
    found: list[tuple[str | None]] = []
    offset = 0
    while True:
        rows = content.find(types="gripe", retired=True, limit=1000, offset=offset)
        assert isinstance(rows, list)
        found.extend(
            (read.text(row, "review_finding"),)
            for row in rows
            if read.text(row, "review_build") == review_build
            and read.text(row, "landed_sha") == landed_sha
        )
        if len(rows) < 1000:
            return found
        offset += len(rows)
