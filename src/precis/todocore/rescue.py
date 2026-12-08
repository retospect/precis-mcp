"""Enter rescue and share a live signature gripe in the caller's transaction."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass

from mcp_dispatch_pg import Content

from precis.todocore import read, status, tags, write


@dataclass(frozen=True)
class Entry:
    """The rescue tag and signature gripe written, or the reason for no write."""

    skipped: str = ""
    tagged: bool = False
    gripe_id: int | None = None
    gripe_created: bool = False


def live_signature(
    content: Content, signature: str, terminal: Collection[str]
) -> int | None:
    """The lowest live nonterminal gripe id carrying this signature."""
    found: list[int] = []
    offset = 0
    while True:
        rows = content.find(
            types="gripe", tags=[signature], limit=1000, offset=offset, mark=None
        )
        assert isinstance(rows, list)
        found.extend(row.id for row in rows if status.status(row) not in terminal)
        if len(rows) < 1000:
            return min(found, default=None)
        offset += 1000


def enter(
    content: Content,
    *,
    node: int,
    cls: str,
    signature: str,
    terminal: Collection[str],
    title: str,
    text: str,
    engine: bool,
    evidence: str,
    shared_note: str,
    recheck: Callable[[], str | None] | None = None,
) -> Entry:
    """Lock the node, recheck its hold, then tag, link and append evidence.

    The caller holds the signature advisory lock through the transaction.
    A gripe is its own signature target; plan roots never link to that target.
    """
    content.lock([node], wait=True)
    row = read.live(content, [node]).get(node)
    if row is None:
        return Entry(skipped="ref retired since the read")
    held = next((t for t in tags.open_names(row) if t.startswith("rescue:")), None)
    if held is not None:
        return Entry(skipped=f"already in rescue ({held})")
    if recheck is not None and (skip := recheck()) is not None:
        return Entry(skipped=skip)
    is_gripe = row.type == "gripe"
    found = node if is_gripe else live_signature(content, signature, terminal)
    created = found is None
    if found is None:
        gripe_tags = ["STATUS:open", signature, "origin:factory-rescue"]
        if engine:
            gripe_tags.append("cluster:dark-factory")
        found = content.put("gripe", title=title, text=text, tags=gripe_tags).id
    content.tag(node, add=[f"rescue:{cls}"])
    if not is_gripe and "plan-root" not in row.tags:
        content.link(node, "related-to", found)
    write.append_comment(content, node, evidence, kind=row.type)
    if not is_gripe and not created:
        write.append_comment(content, found, shared_note, kind="gripe")
    return Entry(tagged=True, gripe_id=found, gripe_created=created)
