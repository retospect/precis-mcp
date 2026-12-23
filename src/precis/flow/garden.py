"""Memory garden. The scheduler owns selection, runner provenance and retries.

The two read-only steps work from a small revision list. Compute applies
only approved changes to those revisions in one transaction. A seal or
edit during review invalidates that note alone.
"""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any

from mcp_dispatch_pg import Content
from psycopg import Connection

from precis.content.gate import masked
from precis.content.handler import replace_passage
from precis.docstore.core import candidates as candidates
from precis.docstore.core import locked_working, stamp_reviewed

STEPS = (
    (100, "LlmReadOnlyStep", "garden-propose", ("exec", "code")),
    (200, "LlmVerifyStep", "garden-review", ("plan", "exec")),
    (300, "ComputeStep", None, ()),
)
Notes = list[dict[str, Any]]


def skill(name: str) -> str:
    return files("precis.flow.roles").joinpath(f"{name}.md").read_text(encoding="utf-8")


def propose(notes: Notes) -> str:
    return skill("garden-propose") + "\n" + json.dumps({"notes": notes})


def review(notes: Notes, proposal: dict[str, Any]) -> str:
    return (
        skill("garden-review")
        + "\n"
        + json.dumps({"notes": notes, "proposal": proposal})
    )


def _actions(notes: Notes, proposal: dict[str, Any]) -> dict[int, dict[str, Any]]:
    allowed = {n["id"]: n["expect"] for n in notes}
    changes: dict[int, dict[str, Any]] = {}
    actions = proposal.get("actions")
    if not isinstance(actions, list):
        raise ValueError("A garden proposal must provide an actions list")
    for item in actions:
        if not isinstance(item, dict):
            raise ValueError("Each garden action must be an object")
        key = item.get("id")
        if (
            type(key) is not int
            or key not in allowed
            or key in changes
            or item.get("expect") != allowed[key]
        ):
            raise ValueError("Each garden note must match one selected revision")
        op = item.get("op")
        if op == "link":
            fields = {"target"}
            target = item.get("target")
            if type(target) is not int or target not in allowed or target == key:
                raise ValueError("Choose a different selected target")
        elif op == "edit":
            fields = {"old", "new"}
            if (
                not isinstance(item.get("old"), str)
                or not item["old"]
                or not isinstance(item.get("new"), str)
            ):
                raise ValueError("Edit one exact passage")
        elif op == "review":
            fields = {"text"}
            if not isinstance(item.get("text"), str) or not item["text"].strip():
                raise ValueError("Supply the review question")
        else:
            raise ValueError("Unsupported garden action")
        if set(item) != {"op", "id", "expect"} | fields:
            raise ValueError("Unexpected garden action fields")
        changes[key] = masked(item)
    return changes


def apply(
    conn: Connection[Any],
    notes: Notes,
    proposal: dict[str, Any],
    verdict: dict[str, Any],
) -> int:
    """Compute only on OK or BLOCK. A retry or vendor outage leaves no stamp."""
    outcome = verdict.get("outcome")
    if outcome not in ("OK", "BLOCK"):
        return 0
    decision = "discard" if outcome == "BLOCK" else verdict.get("decision")
    if decision not in ("apply", "discard"):
        raise ValueError("Expected apply or discard")
    changes = _actions(notes, proposal) if decision == "apply" else {}
    hashes = {n["id"]: n["expect"] for n in notes}
    if len(notes) > 10 or len(hashes) != len(notes):
        raise ValueError("Review at most ten distinct memories")
    count = 0
    with conn.transaction():
        ids = locked_working(conn, hashes)
        content = Content(conn, actor="derive")
        current = (
            {
                r.id: r
                for r in content.get(ids, follow=False, mark=None)
                if hashes[r.id] == r.hash.hex()
            }
            if ids
            else {}
        )
        for key, row in sorted(current.items()):
            item = changes.get(key)
            if item and item["op"] == "edit":
                value = replace_passage(row.text or "", item["old"], item["new"])
                if not value.strip():
                    raise ValueError("A garden edit cannot erase the note")
                content.edit(key, text=value, expect=row.hash)
                count += 1
            elif item and item["op"] == "link" and item["target"] in current:
                content.ensure_link(key, item["target"], "related-to")
                count += 1
            elif item and item["op"] == "review":
                name = f"{key}/{row.hash.hex()}"
                if not content.get(f"garden-review:{name}", follow=False, mark=None):
                    todo = content.put(
                        "todo",
                        title=f"Review {row.handle}",
                        text=item["text"],
                        tags=["STATUS:open"],
                        names=[("garden-review", name)],
                    )
                    content.ensure_link(todo.id, key, "related-to")
                    count += 1
            stamp_reviewed(conn, key)
    return count
