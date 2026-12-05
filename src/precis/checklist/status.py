"""Per-item status derivation shared by the handler's status view and the
``checklist_clean`` evaluator. See the package docstring for the two
layers (tool vs judgment) and the staleness rules this encodes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

#: The verdict that records missing evidence (migration 0224, Reto's
#: ruling 2026-10-16: "so we can see") — a ledger value, never a pass.
NOT_CHECKABLE = "not checkable"

VERDICTS: tuple[str, ...] = ("pass", "fail", "n/a", "waived", NOT_CHECKABLE)


@dataclass(frozen=True)
class Fingerprint:
    """A bridge's digest over the target scope plus the anchors it could
    not resolve (a removed component is itself a target change)."""

    digest: str
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolResult:
    """One tool item's live checker outcome. ``verdict`` is ``'pass'`` /
    ``'fail'``, or ``None`` when the checker could not fire — ``reason``
    then says why, and the status renders ``not run (<reason>)``."""

    verdict: str | None
    evidence: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


class KindBridge(Protocol):
    """What a target kind supplies to make checklists bite on it."""

    def fingerprint(
        self, store: Any, ref_id: int, anchors: Sequence[str]
    ) -> Fingerprint: ...

    def tool_check(self, store: Any, ref_id: int, item_name: str) -> ToolResult | None:
        """Live result for a ``decidability='tool'`` item, or ``None`` when
        this kind has no checker registered under that item name."""
        ...

    def anchor_exists(self, store: Any, ref_id: int, anchor: str) -> bool: ...

    def input_revision(self, store: Any, ref_id: int, name: str) -> Any:
        """The CURRENT revision of a named verdict input
        (``checklist_verdicts.inputs`` key — a policy/rule revision, a
        part-fact id) so a verdict that recorded an older one reads
        ``stale (input changed: <name>)``. ``None`` when this kind cannot
        resolve the name — an unresolvable input is never a staleness
        trigger (you cannot fault on what you cannot re-derive)."""
        return None


@dataclass(frozen=True)
class ItemStatus:
    item: dict[str, Any]
    verdict: dict[str, Any] | None
    status: str
    source: str  # "ledger" | "tool"
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return str(self.item["name"])

    @property
    def blocking(self) -> bool:
        return self.item["severity"] == "blocking"

    @property
    def settled(self) -> bool:
        """A recorded, current verdict that answers the item (pass/fail/
        n/a/waived) — as opposed to not checked, stale, a checker that
        could not run, or ``not checkable``: that one is current (never
        re-asked until stale) but answers nothing, so a blocking item
        that holds it keeps the gate open."""
        return self.status in VERDICTS and self.status != NOT_CHECKABLE


def bridge_for(kind: str) -> KindBridge | None:
    """The bridge registered for a ref kind, or ``None``. ``memory`` is the
    core's own; any other kind supplies its bridge through its handler's
    ``checklist_bridge()`` hook (:class:`precis.protocol.KindHooks`), so a
    kind that is not installed has no bridge and its checklist targets fall
    back to the caller-supplied opaque fingerprint."""
    if kind == "memory":
        from precis.checklist.memory import MemoryBridge

        return MemoryBridge()
    from precis.dispatch import kind_hook

    hook = kind_hook(kind, "checklist_bridge")
    return hook() if hook is not None else None


def default_applies(
    store: Any, checklist: dict[str, Any], kind: str | None, ref_id: int
) -> bool:
    """Kind defaults, with the kind's own declaration gate.

    Explicit assignments remain authoritative. This predicate is shared by
    listing, status and review so a rigid board never acquires a hidden gate:
    a kind's handler may refine a default through its
    ``checklist_default_applies(store, checklist, ref_id)`` hook (pcb uses it
    for the conditional ``pcb-mech-env`` checklist).
    """
    if kind not in (checklist.get("default_for") or []):
        return False
    from precis.dispatch import kind_hook

    refine = kind_hook(kind, "checklist_default_applies") if kind else None
    if refine is not None:
        return bool(refine(store, checklist, ref_id))
    return True


def current_fingerprint(
    store: Any, *, kind: str, ref_id: int, anchors: Sequence[str] = ()
) -> Fingerprint | None:
    """The target's current fingerprint over ``anchors`` (empty = whole
    target), or ``None`` when its kind has no bridge."""
    bridge = bridge_for(kind)
    if bridge is None:
        return None
    return bridge.fingerprint(store, ref_id, anchors)


def _ledger_status(
    item: dict[str, Any],
    verdict: dict[str, Any] | None,
    *,
    store: Any,
    ref_id: int,
    bridge: KindBridge | None,
    caller_fingerprint: str | None,
) -> ItemStatus:
    if verdict is None:
        return ItemStatus(item, None, "not checked", "ledger")
    if verdict["item_rev"] < item["rev"]:
        return ItemStatus(item, verdict, "stale (item revised)", "ledger")
    stored = verdict.get("fingerprint")
    if stored is not None:
        current: str | None = None
        if bridge is not None:
            fp = bridge.fingerprint(store, ref_id, list(verdict.get("anchors") or []))
            current = fp.digest
            if fp.missing:
                gone = ", ".join(fp.missing)
                return ItemStatus(
                    item,
                    verdict,
                    f"stale (target changed: {gone} gone)",
                    "ledger",
                    dict(verdict.get("evidence") or {}),
                )
        elif caller_fingerprint is not None:
            current = caller_fingerprint
        if current is not None and current != stored:
            return ItemStatus(
                item,
                verdict,
                "stale (target changed)",
                "ledger",
                dict(verdict.get("evidence") or {}),
            )
    # Slice 4 (pcb-datasheet-review in-scope 6): a verdict's `inputs`
    # map names the revisions it consumed; when a name's CURRENT
    # revision disagrees the verdict is stale — human verdicts included
    # (they stay shown, never dropped; op='forget' is what only machines
    # lose). A name the kind's bridge cannot resolve never marks stale.
    inputs = verdict.get("inputs") or {}
    if inputs and bridge is not None:
        changed = sorted(
            str(name)
            for name, rev in inputs.items()
            if (cur := bridge.input_revision(store, ref_id, str(name))) is not None
            and cur != rev
        )
        if changed:
            return ItemStatus(
                item,
                verdict,
                f"stale (input changed: {', '.join(changed)})",
                "ledger",
                dict(verdict.get("evidence") or {}),
            )
    return ItemStatus(
        item,
        verdict,
        str(verdict["verdict"]),
        "ledger",
        dict(verdict.get("evidence") or {}),
    )


def compute_statuses(
    store: Any,
    *,
    items: list[dict[str, Any]],
    verdicts: dict[str, dict[str, Any]],
    kind: str,
    ref_id: int,
    caller_fingerprint: str | None = None,
) -> list[ItemStatus]:
    """Three-valued status per current item for one (target, checklist).

    ``items`` are the current revs (:meth:`Store.checklist_items_current`),
    ``verdicts`` the latest live verdict per item name
    (:meth:`Store.checklist_verdicts_latest_for_target`). Never "clean" by
    omission: no verdict is ``not checked``; a checker that cannot fire is
    ``not run (...)``.
    """
    bridge = bridge_for(kind)
    out: list[ItemStatus] = []
    for item in items:
        verdict = verdicts.get(item["name"])
        ledger = _ledger_status(
            item,
            verdict,
            store=store,
            ref_id=ref_id,
            bridge=bridge,
            caller_fingerprint=caller_fingerprint,
        )
        tool: ToolResult | None = None
        if item["decidability"] == "tool" and bridge is not None:
            tool = bridge.tool_check(store, ref_id, item["name"])
        if tool is None:
            out.append(ledger)
            continue
        # A current waiver (with its rationale in the thread) is the one
        # ledger verdict that overrides the live checker; everything else
        # about a tool item is read off the checker's record.
        if ledger.status == "waived":
            out.append(ItemStatus(item, verdict, "waived", "ledger", ledger.evidence))
            continue
        if tool.verdict is None:
            status = f"not run ({tool.reason or 'checker could not fire'})"
        else:
            status = tool.verdict
        out.append(ItemStatus(item, verdict, status, "tool", dict(tool.evidence)))
    return out


__all__ = [
    "NOT_CHECKABLE",
    "VERDICTS",
    "Fingerprint",
    "ItemStatus",
    "KindBridge",
    "ToolResult",
    "bridge_for",
    "compute_statuses",
    "current_fingerprint",
]
