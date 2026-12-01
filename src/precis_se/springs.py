"""One-coordinate spring parts carried by assembly connects.

Compression and extension use the coupled axial load-path solver. A
torsion spring or flexure has a local equilibrium under a declared joint
load. Travel bounds are operating limits: crossing one invalidates the
reported operating point without inventing a hard-stop reaction.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from precis_se.ops import SeTree

SPRING_CLASSES = {
    "compression": ("axial",),
    "extension": ("axial",),
    "torsion": ("revolute",),
    "flexure": ("prismatic", "revolute"),
}
AXIAL_ROLES = {"compression": "strut", "extension": "tie"}


@dataclass(frozen=True)
class Spring:
    kind: str
    stiffness: float
    preload: float
    travel_min: float
    travel_max: float

    @classmethod
    def parse(cls, raw: Any, joint_class: str) -> Spring:
        if not isinstance(raw, dict):
            raise ValueError("spring mechanism requires a 'spring' parameter object")
        extra = set(raw) - {"kind", "stiffness", "preload", "travel"}
        if extra:
            raise ValueError(f"unknown spring parameters: {', '.join(sorted(extra))}")
        kind = raw.get("kind")
        if not isinstance(kind, str) or kind not in SPRING_CLASSES:
            raise ValueError(
                "spring kind must be compression, extension, torsion, or flexure"
            )
        if joint_class not in SPRING_CLASSES[kind]:
            classes = " or ".join(SPRING_CLASSES[kind])
            raise ValueError(f"{kind} spring requires joint class {classes}")
        stiffness = _finite_number(raw.get("stiffness"), "stiffness")
        if stiffness <= 0:
            raise ValueError("spring stiffness must be positive")
        preload = _finite_number(raw.get("preload", 0), "preload")
        if (kind == "compression" and preload > 0) or (
            kind == "extension" and preload < 0
        ):
            raise ValueError(f"spring preload has the wrong sign for {kind}")
        travel = raw.get("travel")
        if not isinstance(travel, list) or len(travel) != 2:
            raise ValueError("spring travel must be [min, max]")
        lower, upper = (_finite_number(value, "travel bound") for value in travel)
        if lower >= upper:
            raise ValueError("spring travel requires min < max")
        return cls(kind, stiffness, preload, lower, upper)

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "stiffness": self.stiffness,
            "preload": self.preload,
            "travel": [self.travel_min, self.travel_max],
        }

    def travel_issue(self, coordinate: float, unit: str) -> str | None:
        """A solved coordinate outside its operating interval, if any."""
        if not math.isfinite(coordinate):
            return "spring displacement is not finite"
        bound = self.travel_min if coordinate < self.travel_min else self.travel_max
        if math.isclose(coordinate, bound, rel_tol=1e-12):
            return None
        if self.travel_min <= coordinate <= self.travel_max:
            return None
        return (
            f"spring displacement {coordinate:g} {unit} outside travel "
            f"[{self.travel_min:g}, {self.travel_max:g}] {unit}"
        )


def _finite_number(raw: Any, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"spring {name} must be a finite number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise ValueError(f"spring {name} must be a finite number") from exc
    if not math.isfinite(value):
        raise ValueError(f"spring {name} must be a finite number")
    return value


@dataclass(frozen=True)
class JointSpringResult:
    subject: str
    kind: str
    load: float
    load_unit: str
    displacement: float
    travel_unit: str
    issue: str | None


def solve_joint_springs(tree: SeTree) -> list[JointSpringResult]:
    """Solve local rotation/translation under an explicitly applied joint load."""
    from precis_se.joints import JointError, validate_joint

    results: list[JointSpringResult] = []
    for conn in tree.connects:
        raw = conn.joint or {}
        if raw.get("mechanism") != "spring" or raw.get("class") == "axial":
            continue
        if (
            conn.a_block == conn.b_block
            or conn.a_block not in tree.blocks
            or conn.b_block not in tree.blocks
        ):
            continue
        try:
            joint = validate_joint(raw)
        except JointError:
            continue  # Reported by DRC.
        spring = Spring.parse(joint["params"]["spring"], joint["class"])
        angular = joint["class"] == "revolute"
        objective = (conn.objectives or {}).get("torque" if angular else "force")
        axis = cast(list[float], joint["axis"])
        # Positive load drives positive travel along/about the authored axis.
        load = (
            0.0
            if objective is None
            else sum(a * b for a, b in zip(axis, objective, strict=True))
        )
        displacement = (load - spring.preload) / spring.stiffness
        travel_unit = "rad" if angular else "m"
        results.append(
            JointSpringResult(
                f"{conn.a_block}.{conn.a_port}—{conn.b_block}.{conn.b_port}",
                spring.kind,
                load,
                "N·m" if angular else "N",
                displacement,
                travel_unit,
                spring.travel_issue(displacement, travel_unit),
            )
        )
    return results
