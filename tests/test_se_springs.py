"""Spring parts through SE assembly ops and stability/DRC reads."""

from typing import Any

import pytest

from precis_se.drc import drc
from precis_se.handler import _render_stability
from precis_se.joints import JointError, validate_joint
from precis_se.ops import SeTree, apply_ops
from precis_se.springs import solve_joint_springs
from precis_se.stability import load_path_report


def _joint(kind: str, klass: str, preload: float) -> dict[str, Any]:
    joint: dict[str, Any] = {
        "class": klass,
        "mechanism": "spring",
        "params": {
            "spring": {
                "kind": kind,
                "stiffness": 100,
                "preload": preload,
                "travel": [-0.05, 0.05],
            }
        },
    }
    if klass != "axial":
        joint["axis"] = [2, 0, 0]
    return joint


def _assembly(joint: dict[str, Any]) -> SeTree:
    return apply_ops(
        SeTree(),
        [
            {"op": "add_block", "name": "a", "pose": "[0 0 0] m"},
            {"op": "add_block", "name": "b", "pose": "[1 0 0] m"},
            {"op": "add_port", "block": "a", "name": "seat"},
            {"op": "add_port", "block": "b", "name": "seat"},
            {"op": "connect", "a": "a.seat", "b": "b.seat", "joint": joint},
            {"op": "set_load", "block": "a", "fixed": True},
            {"op": "set_load", "block": "b", "fixed": ["y", "z"]},
        ],
    )


@pytest.mark.parametrize(
    ("kind", "sign", "status"),
    [("compression", -1, "bearing"), ("extension", 1, "taut")],
)
def test_axial_spring_in_coupled_load_path(kind: str, sign: int, status: str) -> None:
    tree = _assembly(_joint(kind, "axial", 4 * sign))
    cases = [
        ("in travel", {"b": [8.0 * sign, 0.0, 0.0]}),
        ("over travel", {"b": [14.0 * sign, 0.0, 0.0]}),
        ("wrong direction", {"b": [-8.0 * sign, 0.0, 0.0]}),
    ]
    report = load_path_report(tree, load_cases=cases)
    assert report is not None
    inside, outside, wrong_sign = report.cases[1:]
    assert inside.members[0].force == pytest.approx(8.0 * sign)
    assert inside.members[0].status == status
    assert inside.members[0].travel_issue is None
    assert "outside travel" in (outside.members[0].travel_issue or "")
    assert not wrong_sign.solved
    assert any(
        "outside travel" in f.detail for f in drc(tree, load_cases=cases).findings
    )


@pytest.mark.parametrize(
    ("kind", "klass", "key", "unit"),
    [
        ("torsion", "revolute", "torque", "rad"),
        ("flexure", "prismatic", "force", "m"),
        ("flexure", "revolute", "torque", "rad"),
    ],
)
def test_joint_spring_resolves_axis_load(
    kind: str, klass: str, key: str, unit: str
) -> None:
    tree = _assembly(_joint(kind, klass, 2))
    tree = apply_ops(
        tree,
        [{"op": "set_load", "a": "a.seat", "b": "b.seat", key: [12, 4, 0]}],
    )
    (result,) = solve_joint_springs(tree)
    assert result.load == 12
    assert result.displacement == pytest.approx(0.1)
    assert result.travel_unit == unit
    assert "outside travel" in _render_stability(tree)
    assert any(f.rule == "spring_travel" for f in drc(tree).findings)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("kind", "unknown"),
        ("kind", "torsion"),
        ("stiffness", True),
        ("stiffness", 0),
        ("preload", float("inf")),
        ("preload", 1),
        ("travel", [0.1, 0]),
        ("travel", ["-1", 1]),
    ],
)
def test_spring_rejects_invalid_typed_parameters(key: str, value: Any) -> None:
    joint = _joint("compression", "axial", 0)
    joint["params"]["spring"][key] = value
    with pytest.raises(JointError, match="spring"):
        validate_joint(joint)
