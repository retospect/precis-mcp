"""Release-time step templates: immutable, checked when they are built."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType
from typing import Any

from precis.load.overlay import OFFERING_GROUPS

END_DONE = "END_DONE"
END_BLOCKED = "END_BLOCKED"
ENDS = frozenset({END_DONE, END_BLOCKED})
BLOCK = "BLOCK"


@dataclass(frozen=True, slots=True)
class Step:
    """One entry of a template."""

    label: str
    #: The runner class itself. Its ``OUTCOMES`` and ``job_type`` are read
    #: from the class, so no name registry stands between template and code.
    runner: type[Any]
    #: File stem of the packaged brief under ``precis/flow/skills``.
    skill: str
    #: Offering groups in rising order. An attempt never runs below its floor.
    classes: tuple[str, ...]
    #: Outcome to the next label, ``END_DONE`` or ``END_BLOCKED``.
    next: Mapping[str, str]
    timeout_s: int = 1800
    #: Accepted outcomes this step may give per start; ``None`` is unbounded.
    max_visits: int | None = None


Template = Mapping[str, Step]


def _rising(classes: tuple[str, ...]) -> bool:
    ranks = [OFFERING_GROUPS.index(c) for c in classes]
    return all(a > b for a, b in pairwise(ranks))


def _has_unbounded_cycle(steps: Mapping[str, Step]) -> bool:
    """True when a cycle survives after the bounded steps are removed."""
    free = {label for label, s in steps.items() if s.max_visits is None}
    edges = {
        label: {t for t in steps[label].next.values() if t in free} for label in free
    }
    done: set[str] = set()
    open_: set[str] = set()

    def walk(label: str) -> bool:
        if label in done:
            return False
        if label in open_:
            return True
        open_.add(label)
        found = any(walk(t) for t in edges[label])
        open_.discard(label)
        done.add(label)
        return found

    return any(walk(label) for label in free)


def template(*steps: Step) -> Template:
    """The steps by label; raises ``ValueError`` when the graph is not sound."""
    by_label = {s.label: s for s in steps}
    if len(by_label) != len(steps):
        raise ValueError("a template names a label twice")
    for s in steps:
        if set(s.next) != set(s.runner.OUTCOMES):
            raise ValueError(f"step {s.label}: next must name exactly the outcomes")
        if s.next.get(BLOCK, END_BLOCKED) != END_BLOCKED:
            raise ValueError(f"step {s.label}: BLOCK ends blocked")
        unknown = [t for t in s.next.values() if t not in by_label and t not in ENDS]
        if unknown:
            raise ValueError(f"step {s.label}: unknown target {unknown[0]}")
        if not s.classes or any(c not in OFFERING_GROUPS for c in s.classes):
            raise ValueError(f"step {s.label}: classes must be offering groups")
        if not _rising(s.classes):
            raise ValueError(f"step {s.label}: classes must rise")
        if s.max_visits is not None and s.max_visits < 1:
            raise ValueError(f"step {s.label}: max_visits must be positive")
    if _has_unbounded_cycle(by_label):
        raise ValueError("a cycle needs a step with max_visits")
    return MappingProxyType(by_label)
