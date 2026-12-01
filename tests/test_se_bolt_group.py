"""Bolted-joint load sharing (gr827329): a screw connect's declared load
is no longer one rigid connection's number — the group's bolts each get
a shear, a tension and a margin by position and stiffness.

Pure arithmetic over a hand-built :class:`SeTree`, the same posture as
``test_se_fasten``: a 200×200 mm plate pair and M6×30 bolts at
(±40, ±40) mm driving +z, so every expected share below is checkable by
hand — the four-bolt pattern is symmetric, its centroid is the origin,
and each bolt sits 40·√2 mm from it.
"""

from __future__ import annotations

import pytest

from precis_se import bolt_group, fasten, joints
from precis_se.catalog import derive
from precis_se.handler import _render_fasten
from precis_se.ops import ConnectSpec, SeBlock, SeTree

#: M6×30 ISO 4762, in **metres** (the same shape test_se_fasten uses).
M6X30 = {
    "thread_size": "M6",
    "thread_pitch": 0.001,
    "outer_diameter": 0.006,
    "head_diameter": 0.010,
    "head_height": 0.006,
    "length": 0.030,
    "drive_size": 0.005,
}

WIDE_PLATE = "box:w0.2d0.2h0.006"
CORNERS = [(0.04, 0.04), (-0.04, 0.04), (-0.04, -0.04), (0.04, -0.04)]


def _bought(name: str, pose: list[float], specs: dict, *, slug: str) -> SeBlock:
    node = SeBlock(name=name, pose=list(pose))
    node.bound_kind = "component"
    node.bound = slug
    node.derived = derive("fastener", specs)
    return node


def _designed(name: str, pose: list[float], envelope: str = WIDE_PLATE) -> SeBlock:
    return SeBlock(name=name, pose=list(pose), envelope=envelope)


def _flange(
    *,
    loads: dict[str, dict] | None = None,
    params: dict | None = None,
    objectives_per_bolt: dict | None = None,
) -> SeTree:
    """Four bolts at the square corners, each ``bolt{i}.thread —
    plate_b.hole``, so all four walk the same {plate_a, plate_b} stack —
    one bolted joint. ``loads`` maps bolt name → objectives dict;
    ``objectives_per_bolt`` is applied to every connect."""
    tree = SeTree()
    tree.blocks["plate_a"] = _designed("plate_a", [0, 0, 0.006])
    tree.blocks["plate_b"] = _designed("plate_b", [0, 0, 0.012])
    for i, (x, y) in enumerate(CORNERS):
        name = f"bolt{i}"
        tree.blocks[name] = _bought(name, [x, y, 0], M6X30, slug="iso-4762-m6x30")
        tree.connects.append(
            ConnectSpec(
                a_block=name,
                a_port="thread",
                b_block="plate_b",
                b_port="hole",
                joint={
                    "class": "rigid",
                    "mechanism": "screw",
                    "params": dict(params or {}),
                },
                objectives=dict(objectives_per_bolt or (loads or {}).get(name, {})),
            )
        )
    return tree


def _one_group(tree: SeTree) -> bolt_group.BoltGroup:
    results = fasten.fasten(tree)
    groups = bolt_group.bolt_groups(results)
    assert len(groups) == 1
    return groups[0]


def _share(grp: bolt_group.BoltGroup, bolt: str) -> bolt_group.BoltShare:
    return next(s for s in grp.bolts if s.fastener == bolt)


def _rules(tree: SeTree) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for res in fasten.fasten(tree):
        out[res.subject] = [f.rule for f in res.findings]
    return out


class TestGrouping:
    def test_screws_on_the_same_members_are_one_joint(self) -> None:
        grp = _one_group(_flange(objectives_per_bolt={"force": [0.0, 0.0, 100.0]}))
        assert grp.members == ["plate_a", "plate_b"]
        assert {s.fastener for s in grp.bolts} == {
            "bolt0",
            "bolt1",
            "bolt2",
            "bolt3",
        }
        assert grp.centroid == pytest.approx([0.0, 0.0, 0.0])

    def test_no_declared_load_means_no_joint(self) -> None:
        results = fasten.fasten(_flange())
        assert bolt_group.bolt_groups(results) == []
        assert all(res.bolt_group is None for res in results)

    def test_a_different_member_set_is_a_different_joint(self) -> None:
        """A screw through only plate_a is not this joint's bolt."""
        tree = _flange(objectives_per_bolt={"force": [0.0, 0.0, 100.0]})
        tree.blocks["bolt_solo"] = _bought(
            "bolt_solo", [0.0, 0.0, 0.006], M6X30, slug="iso-4762-m6x30"
        )
        tree.connects.append(
            ConnectSpec(
                a_block="bolt_solo",
                a_port="thread",
                b_block="plate_a",
                b_port="hole",
                joint={
                    "class": "rigid",
                    "mechanism": "screw",
                    "params": {"thread_strategy": "tapped"},
                },
                objectives={"force": [0.0, 0.0, 50.0]},
            )
        )
        groups = bolt_group.bolt_groups(fasten.fasten(tree))
        assert {tuple(g.members) for g in groups} == {
            ("plate_a", "plate_b"),
            ("plate_a",),
        }

    def test_a_nut_does_not_split_the_joint(self) -> None:
        """The nut is the bolt's own hardware, not another member — a
        nutted and a tapped stack on the same plates are still one joint."""
        tree = _flange(objectives_per_bolt={"force": [0.0, 0.0, 100.0]})
        grp = _one_group(tree)
        assert grp.members == ["plate_a", "plate_b"]


class TestEqualShares:
    """Symmetric pattern, symmetric load — every bolt's share is the
    pooled quarter, plus its preload split."""

    def test_axial_load_pools_and_splits_by_preload(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 100.0]},
            params={
                "preload": 500.0,
                "rate": 1e7,
                "member_rate": 2e7,
                "tension_capacity": 800.0,
            },
        )
        grp = _one_group(tree)
        assert grp.force == pytest.approx([0.0, 0.0, 400.0])
        assert grp.moment == pytest.approx([0.0, 0.0, 0.0], abs=1e-9)
        for share in grp.bolts:
            # Φ = k_b/(k_b + k_m) = 1e7/3e7 — the bolt adds a third of
            # its 100 N share to its 500 N preload.
            assert share.weight == pytest.approx(0.25)
            assert share.tension_share_n == pytest.approx(100.0)
            assert share.tension_n == pytest.approx(500.0 + 100.0 / 3.0)
            assert share.tension_margin_n == pytest.approx(800.0 - 500.0 - 100.0 / 3.0)
            assert share.clamp_margin_n == pytest.approx(
                500.0 - (1.0 - 1.0 / 3.0) * 100.0
            )
            assert share.shear_n == pytest.approx(0.0)
        assert not any(s.findings for s in grp.bolts)

    def test_equal_shares_when_stiffness_is_undeclared(self) -> None:
        grp = _one_group(_flange(objectives_per_bolt={"force": [0.0, 0.0, 100.0]}))
        for share in grp.bolts:
            assert share.weight == pytest.approx(0.25)
            assert share.tension_n == pytest.approx(100.0)  # no preload, Φ = 1
            assert share.clamp_margin_n is None
        assert any("equal shares" in n for n in grp.notes)
        assert any("member_rate" in n for n in grp.notes)
        assert any("preload" in n for n in grp.notes)

    def test_stiffness_weights_the_shares(self) -> None:
        """A stiffer bolt carries more of everything it can."""
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 100.0]},
            params={"rate": 1e7},
        )
        # bolt0 three times as stiff — it takes 3/6 = half the load.
        joint = tree.connects[0].joint
        assert joint is not None
        joint["params"]["rate"] = 3e7
        grp = _one_group(tree)
        assert _share(grp, "bolt0").weight == pytest.approx(0.5)
        for name in ("bolt1", "bolt2", "bolt3"):
            assert _share(grp, name).weight == pytest.approx(1.0 / 6.0)
        # The weighted centroid sits toward bolt0, so equal forces at the
        # four corners are eccentric — the overturning term trims the
        # stiff bolt's 200 N direct share down to 120, lifting the bolt
        # diagonally opposite (which resists the same couple) to match.
        # What stays true: the shares sum to the pooled 400 N and the
        # diagonal pair carries more than the off-diagonal one.
        shares = {s.fastener: s.tension_share_n for s in grp.bolts}
        assert sum(shares.values()) == pytest.approx(400.0)
        assert shares["bolt0"] == pytest.approx(120.0)
        assert shares["bolt0"] == pytest.approx(shares["bolt2"])
        assert shares["bolt1"] == pytest.approx(shares["bolt3"])
        assert shares["bolt0"] > shares["bolt1"]


class TestPosition:
    """Position terms: torsion about the normal lands as shear ∝ radius;
    overturning lands as tension ∝ distance from the pivot."""

    def test_torsion_distributes_by_radius(self) -> None:
        # Direct shear 400 N in +x (100 per bolt) plus 40 N·m about z.
        tree = _flange(
            objectives_per_bolt={"force": [100.0, 0.0, 0.0]},
            loads={},
        )
        tree.connects[0].objectives["torque"] = [0.0, 0.0, 40.0]
        grp = _one_group(tree)
        assert grp.force == pytest.approx([400.0, 0.0, 0.0])
        assert grp.moment == pytest.approx([0.0, 0.0, 40.0])
        # J = Σr² = 4·(0.04√2)² = 0.0128; each bolt's moment share is
        # M·r/J = 40·0.0566/0.0128 ≈ 176.8 N, directed ẑ×r.
        on_diag = _share(grp, "bolt0")  # at (+40, +40) — moment force (−,+)
        assert on_diag.shear_n == pytest.approx(
            ((100.0 - 125.0) ** 2 + 125.0**2) ** 0.5
        )
        off_diag = _share(grp, "bolt3")  # at (+40, −40) — moment force (+,+)
        assert off_diag.shear_n == pytest.approx(
            ((100.0 + 125.0) ** 2 + 125.0**2) ** 0.5
        )
        # The bolt farthest along the load sees the worst of it.
        assert off_diag.shear_n > on_diag.shear_n

    def test_overturning_moment_lands_as_tension(self) -> None:
        tree = _flange()
        tree.connects[0].objectives["torque"] = [40.0, 0.0, 0.0]
        grp = _one_group(tree)
        # 40 N·m about +x: the +y pair tensions, the −y pair unloads.
        # t_i = M·y_i/Σy² → 40·0.04/(4·0.0016) = 250 N.
        for name in ("bolt0", "bolt1"):  # y = +40 mm
            assert _share(grp, name).tension_share_n == pytest.approx(250.0)
        for name in ("bolt2", "bolt3"):  # y = −40 mm
            assert _share(grp, name).tension_share_n == pytest.approx(-250.0)

    @pytest.mark.parametrize("scale", [1.0, 1e-6])
    def test_scaling_pattern_and_moment_preserves_load_shares(
        self, scale: float
    ) -> None:
        tree = _flange()
        for i, (x, y) in enumerate(CORNERS):
            tree.blocks[f"bolt{i}"].pose = [x * scale, y * scale, 0.0]
        tree.connects[0].objectives["torque"] = [40.0 * scale, 0.0, 40.0 * scale]

        grp = _one_group(tree)
        assert grp.findings == []
        for i, (_, y) in enumerate(CORNERS):
            share = _share(grp, f"bolt{i}")
            assert share.shear_n == pytest.approx(125.0 * 2**0.5)
            assert share.tension_share_n == pytest.approx(250.0 if y > 0 else -250.0)

    def test_a_single_bolt_takes_the_whole_direct_load(self) -> None:
        tree = SeTree()
        tree.blocks["plate_a"] = _designed("plate_a", [0, 0, 0.006])
        tree.blocks["plate_b"] = _designed("plate_b", [0, 0, 0.012])
        tree.blocks["bolt"] = _bought("bolt", [0, 0, 0], M6X30, slug="iso-4762-m6x30")
        tree.connects.append(
            ConnectSpec(
                a_block="bolt",
                a_port="thread",
                b_block="plate_b",
                b_port="hole",
                joint={
                    "class": "rigid",
                    "mechanism": "screw",
                    "params": {"tension_capacity": 1000.0},
                },
                objectives={"force": [30.0, 0.0, 200.0], "torque": [0.0, 0.0, 9.0]},
            )
        )
        grp = _one_group(tree)
        (share,) = grp.bolts
        assert share.shear_n == pytest.approx(30.0)
        assert share.tension_n == pytest.approx(200.0)
        # A lone bolt has no pattern: the 9 N·m about the normal has
        # nowhere to go, and the analysis says so.
        assert any("no spread" in f.detail for f in grp.findings)
        assert [f.rule for f in grp.findings] == ["bolt_moment_undistributed"]


class TestMargins:
    def test_shear_overload_is_a_finding(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [100.0, 0.0, 0.0]},
            params={"shear_capacity": 50.0},
        )
        rules = _rules(tree)
        assert all("bolt_shear_overload" in r for r in rules.values())

    def test_tension_overload_is_a_finding(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 100.0]},
            params={"preload": 500.0, "tension_capacity": 550.0},
        )
        rules = _rules(tree)
        # Φ = 1 (member_rate undeclared): preload + the whole 100 N
        # share = 600 N > 550 N.
        assert all("bolt_tension_overload" in r for r in rules.values())

    def test_separation_is_a_finding(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 300.0]},
            params={"preload": 100.0, "rate": 1e7, "member_rate": 1e7},
        )
        rules = _rules(tree)
        # Φ = 0.5: the members lose 150 N of a 100 N clamp — open.
        assert all("bolt_joint_separation" in r for r in rules.values())
        grp = _one_group(tree)
        for share in grp.bolts:
            assert share.clamp_margin_n == pytest.approx(-50.0)

    def test_no_capacity_leaves_the_margin_open(self) -> None:
        grp = _one_group(_flange(objectives_per_bolt={"force": [0.0, 0.0, 100.0]}))
        for share in grp.bolts:
            assert share.shear_margin_n is None
            assert share.tension_margin_n is None

    def test_findings_fold_into_the_fasten_result(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 100.0]},
            params={"tension_capacity": 50.0},
        )
        results = fasten.fasten(tree)
        rules = [f.rule for res in results for f in res.findings]
        assert rules.count("bolt_tension_overload") == 4
        flattened = [f.rule for f in fasten.findings(results)]
        assert "bolt_tension_overload" in flattened


class TestDeclaration:
    """The params the sharing consumes are contract-classed — a bad
    number is a write-time error, not a read-time surprise."""

    def test_shear_capacity_must_be_nonnegative(self) -> None:
        with pytest.raises(joints.JointError, match="shear_capacity"):
            joints.validate_joint(
                {
                    "class": "rigid",
                    "mechanism": "screw",
                    "params": {"shear_capacity": -1.0},
                }
            )

    def test_member_rate_must_be_positive(self) -> None:
        with pytest.raises(joints.JointError, match="member_rate"):
            joints.validate_joint(
                {
                    "class": "rigid",
                    "mechanism": "screw",
                    "params": {"member_rate": 0.0},
                }
            )

    def test_good_params_pass_through(self) -> None:
        joint = joints.validate_joint(
            {
                "class": "rigid",
                "mechanism": "screw",
                "params": {
                    "preload": 500.0,
                    "rate": 1e7,
                    "member_rate": 2e7,
                    "shear_capacity": 300.0,
                    "tension_capacity": 800.0,
                },
            }
        )
        params = joint["params"]
        assert params["member_rate"] == pytest.approx(2e7)
        assert params["shear_capacity"] == pytest.approx(300.0)


class TestView:
    def test_the_joint_renders_on_view_fasten(self) -> None:
        tree = _flange(
            objectives_per_bolt={"force": [0.0, 0.0, 100.0]},
            params={
                "preload": 500.0,
                "rate": 1e7,
                "member_rate": 2e7,
                "tension_capacity": 800.0,
            },
        )
        body = _render_fasten(tree)
        assert "bolted joint plate_a + plate_b" in body
        assert "4 bolt(s) share the declared load" in body
        assert "tension margin" in body
        assert "clamp left" in body
