"""precis_se `se` kind — slices 1-3 (plugin scaffold + L0/L1 block tree +
the L2 invariant tier: joints/measures/loads/stack-up/DRC,
docs/backlog/se-kind.md "Ship order").

The shared test DB template carries only core migrations, so this module
seeds the plugin's own migration directly — same fixture shape as
``test_nm_plugin.py``'s ``handler``.
"""

from __future__ import annotations

import json
from itertools import pairwise

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.store import Store
from precis_se import drc as se_drc
from precis_se import fret, persist
from precis_se import joints as se_joints
from precis_se.handler import SeHandler, _render_tree
from precis_se.measures import MeasureSpec, stackup
from precis_se.ops import OpError, SeTree, apply_ops, effective_envelope

#: A caster: fork holds a hub; the wheel comes later (suggestive by
#: contract — half-specified is a legal, honest state).
_CASTER = json.dumps(
    {
        "description": "a swivel caster for a cart",
        "ops": [
            {
                "op": "add_block",
                "name": "fork",
                "envelope": "box:w0.04d0.02h0.08",
                "desc": "the load-bearing fork",
            },
            {
                "op": "add_block",
                "name": "hub",
                "parent": "fork",
                "envelope": "cyl:r0.008h0.03",
                "use": "axle seat",
            },
            {"op": "add_block", "name": "cap", "parent": "hub", "pose": "[0 0 0.02] m"},
        ],
    }
)


@pytest.fixture
def handler(hub: Hub, store: Store) -> SeHandler:
    return SeHandler(hub=hub)


def _indent_of(body: str, name: str) -> int:
    """The leading-space depth of the tree line naming block ``name``."""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and stripped[2:].split("  ")[0] == name:
            return len(line) - len(line.lstrip())
    raise AssertionError(f"block {name!r} not found in:\n{body}")


# ── the kind is live: no per-plugin dark flag ───────────────────────────


def test_kind_is_available_without_any_flag(hub: Hub) -> None:
    """`se` carries no private enable flag — it is on wherever the plugin
    is installed. Pinned so the dark-ship gate cannot creep back: an
    operator who wants the kind off uses `PRECIS_KINDS_DISABLED`, the one
    general control, not a per-kind switch."""
    assert SeHandler.spec.requires_setting == ()
    assert SeHandler.spec.is_available() is True
    SeHandler(hub=hub)


# ── create + tree view ───────────────────────────────────────────────────


def test_create_design_with_three_level_tree(handler: SeHandler) -> None:
    resp = handler.put(id="caster1", text=_CASTER)
    assert "created" in resp.body
    assert "fork" in resp.body and "hub" in resp.body and "cap" in resp.body


def test_tree_view_renders_nesting_and_metre_units(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    toc = handler.get(id="caster1")
    # Per-value units now ride ON each pose/rot (the tree header stopped
    # saying "units: metres") — the cap's [0 0 0.02] m is the proof.
    assert "pose=[0 0 20] mm" in toc.body
    fork_depth = _indent_of(toc.body, "fork")
    hub_depth = _indent_of(toc.body, "hub")
    cap_depth = _indent_of(toc.body, "cap")
    assert hub_depth > fork_depth
    assert cap_depth > hub_depth
    assert "the load-bearing fork" in toc.body  # desc shows on the tree line
    assert "a swivel caster for a cart" in toc.body


def test_get_lists_designs(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    listing = handler.get()
    assert "caster1" in listing.body


def test_empty_design_reads_as_unfilled(handler: SeHandler) -> None:
    handler.put(id="blank1", text="{}")
    toc = handler.get(id="blank1")
    assert "unfilled" in toc.body


# ── put: title-derived slug (gr503029) ────────────────────────────────


def test_put_derives_slug_from_title(handler: SeHandler) -> None:
    resp = handler.put(title="Caster One", text=_CASTER)
    assert "# se design 'caster-one' created" in resp.body
    assert "fork" in handler.get(id="caster-one").body
    # The derived address takes an explicit id= replace like any other.
    handler.put(id="caster-one", text=_CASTER)


def test_put_derived_slug_never_clobbers(handler: SeHandler) -> None:
    handler.put(title="Caster One", text=_CASTER)
    with pytest.raises(BadInput, match="already names a design") as exc:
        handler.put(title="Caster One", text=_CASTER)
    assert '"id": "caster-one"' in (exc.value.next or "")


def test_put_without_id_or_title_names_both(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="requires id=.*title=") as exc:
        handler.put(text=_CASTER)
    assert exc.value.next and '"id": "caster1"' in exc.value.next


def test_put_unslugifiable_title_refuses(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="cannot derive a slug") as exc:
        handler.put(title="!§$%&", text=_CASTER)
    assert exc.value.next


def test_get_block_view(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    block = handler.get(id="caster1", view="block", args={"name": "hub"})
    assert "parent: fork" in block.body
    assert "envelope: cyl:r0.008h0.03" in block.body
    assert "use: axle seat" in block.body
    assert "] m" in block.body  # pose is labelled metres


def test_get_block_view_unknown_name_raises(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    with pytest.raises(NotFound, match="no such block"):
        handler.get(id="caster1", view="block", args={"name": "wheel"})


def test_unknown_view_names_the_valid_ones(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    # 'mechanics' used to be the stand-in unknown view here; the nm→se
    # merge made it real (atomic mode), so this needs a name no view has.
    with pytest.raises(BadInput, match="unknown se view"):
        handler.get(id="caster1", view="wiring")


# ── put: unrecognised payload rejected, never silently discarded ─────────
# (gripe 334778 — a bogus top-level shape must not read as "replaced" with
# an empty tree, which would wipe a real design on a full-replace put)


def test_put_bogus_top_level_shape_rejected(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="unrecognised key"):
        handler.put(
            id="wrongshape1",
            text=json.dumps(
                {
                    "blocks": [{"name": "a"}],
                    "connects": [{"class": "bogus", "a": "a", "b": "a"}],
                }
            ),
        )


def test_put_bogus_top_level_shape_leaves_existing_design_unchanged(
    handler: SeHandler,
) -> None:
    handler.put(id="caster1", text=_CASTER)
    before = handler.get(id="caster1").body
    with pytest.raises(BadInput, match="unrecognised key"):
        handler.put(
            id="caster1",
            text=json.dumps({"blocks": [{"name": "a"}]}),
        )
    after = handler.get(id="caster1").body
    assert after == before
    assert "fork" in after and "hub" in after and "cap" in after


def test_put_bogus_kinematic_class_rejected(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="must be one of"):
        handler.put(
            id="badclass1",
            text=json.dumps(
                {
                    "ops": [
                        {"op": "add_block", "name": "a"},
                        {"op": "add_port", "block": "a", "name": "p1"},
                        {"op": "add_port", "block": "a", "name": "p2"},
                        {
                            "op": "connect",
                            "a": "a.p1",
                            "b": "a.p2",
                            "joint": {"class": "bogus"},
                        },
                    ]
                }
            ),
        )


def test_put_valid_payload_still_works(handler: SeHandler) -> None:
    resp = handler.put(id="ok1", text=_CASTER)
    assert "created" in resp.body
    assert "fork" in resp.body


# ── op validation ────────────────────────────────────────────────────────


def test_duplicate_name_per_design_rejected(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="duplicate block name"):
        handler.put(
            id="dup1",
            text=json.dumps(
                {
                    "ops": [
                        {"op": "add_block", "name": "fork"},
                        {"op": "add_block", "name": "fork"},
                    ]
                }
            ),
        )


def test_unknown_parent_rejected(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="no such block"):
        handler.put(
            id="orphan1",
            text=json.dumps(
                {"ops": [{"op": "add_block", "name": "hub", "parent": "fork"}]}
            ),
        )


def test_instance_block_unknown_template_rejected(handler: SeHandler) -> None:
    """A template that resolves to nothing is an OpError with the roster,
    never a bare KeyError out of the tree mapping."""
    with pytest.raises(BadInput, match="no such block"):
        handler.put(
            id="ghosttpl1",
            text=json.dumps(
                {"ops": [{"op": "instance_block", "name": "w1", "template": "ghost"}]}
            ),
        )


def test_envelope_bad_config_rejected_via_real_dsl(handler: SeHandler) -> None:
    with pytest.raises(BadInput, match="bad envelope"):
        handler.put(
            id="bad1",
            text=json.dumps(
                {"ops": [{"op": "add_block", "name": "x", "envelope": "blob:r5"}]}
            ),
        )


def test_set_envelope_revises_and_clears(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.edit(
        id="caster1",
        ops=[{"op": "set_envelope", "block": "cap", "envelope": "cyl:r0.01h0.004"}],
    )
    assert "cyl:r0.01h0.004" in resp.body
    cleared = handler.edit(
        id="caster1", ops=[{"op": "set_envelope", "block": "cap", "envelope": None}]
    )
    assert "cyl:r0.01h0.004" not in cleared.body


def test_set_envelope_on_instance_rejected(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    handler.edit(
        id="caster1",
        ops=[{"op": "instance_block", "name": "hub2", "template": "hub"}],
    )
    with pytest.raises(BadInput, match="lives on the template"):
        handler.edit(
            id="caster1",
            ops=[{"op": "set_envelope", "block": "hub2", "envelope": "sphere:r0.01"}],
        )


def test_set_desc_amends_without_a_full_re_put(handler: SeHandler) -> None:
    # gr334771: the sole prose channel needs an incremental path — a
    # full re-put was the only way to revise a block's description.
    handler.put(id="caster1", text=_CASTER)
    resp = handler.edit(
        id="caster1",
        ops=[{"op": "set_desc", "block": "fork", "desc": "the reinforced fork"}],
    )
    assert "the reinforced fork" in resp.body
    assert "the load-bearing fork" not in resp.body


def test_set_desc_revises_desc_and_use_independently() -> None:
    tree = _l2_tree()
    apply_ops(tree, [{"op": "set_desc", "block": "hub", "desc": "axle hub"}])
    assert tree.blocks["hub"].descr == "axle hub"
    assert tree.blocks["hub"].use is None
    # a use-only call leaves the already-set desc alone (amend, not replace).
    apply_ops(tree, [{"op": "set_desc", "block": "hub", "use": "bearing seat"}])
    assert tree.blocks["hub"].descr == "axle hub"
    assert tree.blocks["hub"].use == "bearing seat"
    apply_ops(tree, [{"op": "set_desc", "block": "hub", "desc": None}])
    assert tree.blocks["hub"].descr is None
    assert tree.blocks["hub"].use == "bearing seat"


def test_set_desc_needs_desc_or_use() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="needs 'desc' and/or 'use'"):
        apply_ops(tree, [{"op": "set_desc", "block": "hub"}])


def test_set_desc_on_instance_rejected() -> None:
    tree = _l2_tree()
    apply_ops(tree, [{"op": "instance_block", "name": "hub2", "template": "hub"}])
    with pytest.raises(OpError, match="live on the template"):
        apply_ops(tree, [{"op": "set_desc", "block": "hub2", "desc": "nope"}])


def test_set_pose_moves_a_block(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.edit(
        id="caster1", ops=[{"op": "set_pose", "block": "cap", "pose": "[0 0 0.05] m"}]
    )
    assert "0.05" in resp.body


# ── instancing (the nm guards, transferred) ──────────────────────────────


def test_instance_resolves_envelope_from_template(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.edit(
        id="caster1",
        ops=[
            {
                "op": "instance_block",
                "name": "hub2",
                "template": "hub",
                "pose": "[0.02 0 0] m",
            }
        ],
    )
    assert "(instance of hub)" in resp.body
    assert "env=cyl:r0.008h0.03 (from hub)" in resp.body


def test_instance_of_instance_rejected(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    handler.edit(
        id="caster1",
        ops=[{"op": "instance_block", "name": "hub2", "template": "hub"}],
    )
    with pytest.raises(BadInput, match="itself an instance"):
        handler.edit(
            id="caster1",
            ops=[{"op": "instance_block", "name": "hub3", "template": "hub2"}],
        )


def test_instance_block_rejects_template_metadata(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    with pytest.raises(BadInput, match="does not take 'envelope'"):
        handler.edit(
            id="caster1",
            ops=[
                {
                    "op": "instance_block",
                    "name": "hub2",
                    "template": "hub",
                    "envelope": "sphere:r0.01",
                }
            ],
        )


def test_instance_cannot_nest_under_its_own_template(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    with pytest.raises(BadInput, match="nest the template"):
        handler.edit(
            id="caster1",
            ops=[
                {
                    "op": "instance_block",
                    "name": "hub2",
                    "template": "hub",
                    "parent": "cap",  # cap is inside hub's subtree
                }
            ],
        )


def test_indirect_two_way_instance_cycle_rejected(handler: SeHandler) -> None:
    # A hosts an instance of B, then B hosting an instance of A must fail —
    # the expansion-graph search, not the local guards, catches this.
    handler.put(
        id="cyc1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "A"},
                    {"op": "add_block", "name": "B"},
                    {
                        "op": "instance_block",
                        "name": "b_in_a",
                        "template": "B",
                        "parent": "A",
                    },
                ]
            }
        ),
    )
    with pytest.raises(BadInput, match="instance cycle"):
        handler.edit(
            id="cyc1",
            ops=[
                {
                    "op": "instance_block",
                    "name": "a_in_b",
                    "template": "A",
                    "parent": "B",
                }
            ],
        )


def test_cross_design_instance_cycle_rejected(handler: SeHandler) -> None:
    # The shared-core counterpart of test_nm_plugin.py's own cross-design
    # cycle test — same core (precis.blocktree.ops), reached through se's
    # own thin delegation. Design A instances a block from design B, design
    # B instances one from design A: must be refused with a message naming
    # both designs, not hang.
    handler.put(
        id="se_lib_a", text=json.dumps({"ops": [{"op": "add_block", "name": "A"}]})
    )
    handler.put(
        id="se_lib_b",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "B"},
                    {
                        "op": "instance_block",
                        "name": "A_in_B",
                        "template": "se_lib_a#A",
                        "parent": "B",
                    },
                ]
            }
        ),
    )
    with pytest.raises(BadInput, match="instance cycle") as excinfo:
        handler.edit(
            id="se_lib_a",
            ops=[
                {
                    "op": "instance_block",
                    "name": "B_in_A",
                    "template": "se_lib_b#B",
                    "parent": "A",
                }
            ],
        )
    msg = str(excinfo.value)
    assert "se_lib_a" in msg and "se_lib_b" in msg


@pytest.mark.parametrize("ref", ["#A", "se_lib_a#", "#"])
def test_half_empty_cross_design_template_ref_rejected(
    handler: SeHandler, ref: str
) -> None:
    # parse_template_ref splits on the FIRST '#'; each half must be
    # non-empty INDEPENDENTLY. Both halves are checked separately here
    # because a single both-empty case cannot distinguish the two guards.
    handler.put(
        id="se_lib_a", text=json.dumps({"ops": [{"op": "add_block", "name": "A"}]})
    )
    with pytest.raises(BadInput, match="design-slug"):
        handler.edit(
            id="se_lib_a",
            ops=[{"op": "instance_block", "name": "inst", "template": ref}],
        )


@pytest.mark.parametrize("name", [None, "   "])
def test_absent_or_blank_block_name_rejected(
    handler: SeHandler, name: str | None
) -> None:
    # _require_name rejects missing AND whitespace-only separately: a
    # blank string is not None, and None does not strip to empty.
    op: dict[str, object] = {"op": "add_block"}
    if name is not None:
        op["name"] = name
    with pytest.raises(BadInput, match="add_block needs 'name'"):
        handler.put(id="se_blank1", text=json.dumps({"ops": [op]}))


def test_binding_line_renders_a_bound_realization(handler: SeHandler) -> None:
    handler.put(
        id="se_bound1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "hub"},
                    {
                        "op": "set_binding",
                        "block": "hub",
                        "kind": "cad",
                        "design": "hub-v3",
                    },
                ]
            }
        ),
    )
    body = handler.get(id="se_bound1", view="block", args={"name": "hub"}).body
    assert "realization: cad:hub-v3" in body
    assert "envelope only" not in body


def test_cross_design_instance_resolves_envelope_and_ports_by_reference(
    handler: SeHandler,
) -> None:
    handler.put(
        id="se_library1",
        text=json.dumps(
            {
                "ops": [
                    {
                        "op": "add_block",
                        "name": "part",
                        "envelope": "box:w0.01d0.01h0.01",
                    },
                    {
                        "op": "add_port",
                        "block": "part",
                        "name": "mount",
                        "roles": ["bolt"],
                    },
                ]
            }
        ),
    )
    handler.put(
        id="se_consumer1",
        text=json.dumps(
            {
                "ops": [
                    {
                        "op": "instance_block",
                        "name": "borrowed",
                        "template": "se_library1#part",
                    }
                ]
            }
        ),
    )
    block = handler.get(id="se_consumer1", view="block", args={"name": "borrowed"})
    assert "instance of: se_library1#part" in block.body
    assert "envelope: box:w0.01d0.01h0.01" in block.body
    assert "mount" in block.body


def test_editing_the_library_design_updates_every_consumer(
    handler: SeHandler,
) -> None:
    # The whole point of placement BY REFERENCE (docs/backlog/blocktree-
    # library-build-plan.md slice 1, "fixing a library part fixes every
    # design using it"): the consumer is never re-saved between the two
    # reads below, so anything it shows that changed came from resolving
    # the template at READ time, not from a copy taken at instance time.
    handler.put(
        id="se_library2",
        text=json.dumps(
            {
                "ops": [
                    {
                        "op": "add_block",
                        "name": "part",
                        "envelope": "box:w0.01d0.01h0.01",
                    },
                    {
                        "op": "add_port",
                        "block": "part",
                        "name": "mount",
                        "roles": ["bolt"],
                    },
                ]
            }
        ),
    )
    handler.put(
        id="se_consumer2",
        text=json.dumps(
            {
                "ops": [
                    {
                        "op": "instance_block",
                        "name": "borrowed",
                        "template": "se_library2#part",
                    }
                ]
            }
        ),
    )
    handler.edit(
        id="se_library2",
        ops=[
            {"op": "set_envelope", "block": "part", "envelope": "cyl:r0.05h0.2"},
            {"op": "add_port", "block": "part", "name": "tip", "roles": ["probe"]},
        ],
    )
    body = handler.get(id="se_consumer2", view="block", args={"name": "borrowed"}).body
    assert "envelope: cyl:r0.05h0.2" in body
    assert "box:w0.01d0.01h0.01" not in body
    assert "tip" in body


def test_foreign_resolver_fetches_each_slug_once(
    handler: SeHandler, store: Store
) -> None:
    # The plan's resolver read-path decision: "cache per request; do not
    # re-query per port". Both halves are pinned — a slug that RESOLVES and
    # one that never will (the dangling reference a retired library leaves
    # behind) are each fetched exactly once.
    handler.put(
        id="se_library3",
        text=json.dumps({"ops": [{"op": "add_block", "name": "part"}]}),
    )

    class _CountingStore:
        def __init__(self, inner: Store) -> None:
            self._inner = inner
            self.calls = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

        def get_ref(self, **kw: object) -> object:
            self.calls += 1
            return self._inner.get_ref(**kw)  # type: ignore[arg-type]

    counting = _CountingStore(store)
    resolve = persist.foreign_resolver(counting)
    assert resolve("se_library3") is not None
    assert resolve("se_library3") is not None
    assert resolve("se_gone") is None
    assert resolve("se_gone") is None
    assert counting.calls == 2


def test_remove_block_refuses_when_template_in_use(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    handler.edit(
        id="caster1",
        ops=[{"op": "instance_block", "name": "hub2", "template": "hub"}],
    )
    with pytest.raises(BadInput, match="used as a template"):
        handler.edit(id="caster1", ops=[{"op": "remove_block", "block": "hub"}])


def test_remove_block_drops_subtree(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.edit(id="caster1", ops=[{"op": "remove_block", "block": "hub"}])
    assert "hub" not in resp.body.split("edited", 1)[1]
    assert "cap" not in resp.body


# ── arrays (first-class block-level structure, se-kind.md "Hierarchy") ──


def test_array_block_linear_renders_multiplicity(handler: SeHandler) -> None:
    handler.put(id="rack1", text="{}")
    resp = handler.edit(
        id="rack1",
        ops=[
            {"op": "add_block", "name": "tooth", "envelope": "box:w0.002d0.004h0.006"},
            {
                "op": "array_block",
                "name": "teeth",
                "template": "tooth",
                "linear": {"count": 12, "pitch": 0.005, "axis": [1, 0, 0]},
            },
        ],
    )
    assert "(array of tooth ×12 linear pitch=0.005 axis=[1, 0, 0])" in resp.body
    assert "env=box:w0.002d0.004h0.006 (from tooth)" in resp.body


def test_array_block_polar_axis_defaults_to_z(handler: SeHandler) -> None:
    handler.put(id="wheel1", text="{}")
    resp = handler.edit(
        id="wheel1",
        ops=[
            {"op": "add_block", "name": "spoke", "envelope": "box:w0.03d0.004h0.01"},
            {
                "op": "array_block",
                "name": "spokes",
                "template": "spoke",
                "polar": {"count": 6, "radius": 0.02},
            },
        ],
    )
    assert "(array of spoke ×6 polar r=0.02 axis=[0, 0, 1])" in resp.body


def test_array_block_count_one_names_instance_block(handler: SeHandler) -> None:
    handler.put(id="wheel1", text="{}")
    handler.edit(id="wheel1", ops=[{"op": "add_block", "name": "spoke"}])
    with pytest.raises(BadInput, match="just an instance"):
        handler.edit(
            id="wheel1",
            ops=[
                {
                    "op": "array_block",
                    "name": "spokes",
                    "template": "spoke",
                    "polar": {"count": 1, "radius": 0.02},
                }
            ],
        )


def test_array_block_fractional_count_rejected_not_truncated(
    handler: SeHandler,
) -> None:
    # int() would silently truncate 2.9 → 2 — a fat-fingered count must
    # reject, never mint a differently-sized array (reviewer finding).
    handler.put(id="wheel1", text="{}")
    handler.edit(id="wheel1", ops=[{"op": "add_block", "name": "spoke"}])
    with pytest.raises(BadInput, match="whole number"):
        handler.edit(
            id="wheel1",
            ops=[
                {
                    "op": "array_block",
                    "name": "spokes",
                    "template": "spoke",
                    "polar": {"count": 2.9, "radius": 0.02},
                }
            ],
        )


def test_array_block_requires_exactly_one_pattern(handler: SeHandler) -> None:
    handler.put(id="wheel1", text="{}")
    handler.edit(id="wheel1", ops=[{"op": "add_block", "name": "spoke"}])
    with pytest.raises(BadInput, match="exactly one of"):
        handler.edit(
            id="wheel1",
            ops=[{"op": "array_block", "name": "spokes", "template": "spoke"}],
        )
    with pytest.raises(BadInput, match="exactly one of"):
        handler.edit(
            id="wheel1",
            ops=[
                {
                    "op": "array_block",
                    "name": "spokes",
                    "template": "spoke",
                    "linear": {"count": 3, "pitch": 0.01, "axis": [1, 0, 0]},
                    "polar": {"count": 3, "radius": 0.01},
                }
            ],
        )


def test_array_block_overrides_rejected_loudly_not_swallowed(
    handler: SeHandler,
) -> None:
    # The **_kw lesson: an unhonoured field must error, never silently drop.
    handler.put(id="wheel1", text="{}")
    handler.edit(id="wheel1", ops=[{"op": "add_block", "name": "spoke"}])
    with pytest.raises(BadInput, match="does not take 'overrides' yet"):
        handler.edit(
            id="wheel1",
            ops=[
                {
                    "op": "array_block",
                    "name": "spokes",
                    "template": "spoke",
                    "polar": {"count": 6, "radius": 0.02},
                    "overrides": {"3": {"pose": [0, 0, 0.01]}},
                }
            ],
        )


def test_array_block_zero_axis_rejected(handler: SeHandler) -> None:
    handler.put(id="rack1", text="{}")
    handler.edit(id="rack1", ops=[{"op": "add_block", "name": "tooth"}])
    with pytest.raises(BadInput, match="nonzero vector"):
        handler.edit(
            id="rack1",
            ops=[
                {
                    "op": "array_block",
                    "name": "teeth",
                    "template": "tooth",
                    "linear": {"count": 4, "pitch": 0.005, "axis": [0, 0, 0]},
                }
            ],
        )


def test_array_template_in_use_blocks_removal(handler: SeHandler) -> None:
    handler.put(id="wheel1", text="{}")
    handler.edit(
        id="wheel1",
        ops=[
            {"op": "add_block", "name": "spoke"},
            {
                "op": "array_block",
                "name": "spokes",
                "template": "spoke",
                "polar": {"count": 6, "radius": 0.02},
            },
        ],
    )
    with pytest.raises(BadInput, match="used as a template"):
        handler.edit(id="wheel1", ops=[{"op": "remove_block", "block": "spoke"}])


def test_array_spec_survives_persistence_roundtrip(
    handler: SeHandler, store: Store
) -> None:
    handler.put(id="wheel1", text="{}")
    handler.edit(
        id="wheel1",
        ops=[
            {"op": "add_block", "name": "spoke"},
            {
                "op": "array_block",
                "name": "spokes",
                "template": "spoke",
                "linear": {"count": 5, "pitch": 0.012, "axis": [0, 1, 0]},
            },
        ],
    )
    ref = store.get_ref(kind="se", id="wheel1")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    node = tree.blocks["spokes"]
    assert node.template == "spoke"
    assert node.array == {
        "kind": "linear",
        "count": 5,
        "pitch": 0.012,
        "axis": [0.0, 1.0, 0.0],
    }


# ── persistence: FRET (chromophore / optical link / optics), 0010 ───────

_DONOR_CARD = {
    "label": "Cy3",
    "dipole": [1.0, 0.0, 0.0],
    "quantum_yield": 0.5,
    "lifetime_s": 1e-9,
    "emission": [[500.0, 0.0], [550.0, 1.0], [600.0, 0.2]],
    "absorption": [[450.0, 0.0], [500.0, 1.0], [550.0, 0.1]],
}
_ACCEPTOR_CARD = {
    "label": "Cy5",
    "dipole": [0.0, 1.0, 0.0],
    "quantum_yield": 0.3,
    "lifetime_s": 2e-9,
    "emission": [[650.0, 0.0], [670.0, 1.0], [700.0, 0.1]],
    "absorption": [[600.0, 0.0], [650.0, 1.0], [700.0, 0.2]],
}


def _fret_pair(handler: SeHandler, slug: str, *, set_optics: bool = True) -> None:
    """A donor/acceptor pair with ports, chromophore cards on both, a
    connect carrying an ``optical`` invariant, and (optionally) the
    design's ``optics`` context — one of every FRET payload 0010 opens
    storage for."""
    ops: list[dict] = [
        {"op": "add_block", "name": "donor"},
        {"op": "add_block", "name": "acceptor"},
        {"op": "add_port", "block": "donor", "name": "out", "roles": ["mates"]},
        {"op": "add_port", "block": "acceptor", "name": "in", "roles": ["mates"]},
        {"op": "connect", "a": "donor.out", "b": "acceptor.in"},
        {"op": "set_chromophore", "block": "donor", **_DONOR_CARD},
        {"op": "set_chromophore", "block": "acceptor", **_ACCEPTOR_CARD},
        {
            "op": "set_optical_link",
            "a": "donor.out",
            "b": "acceptor.in",
            "min_efficiency": 0.75,
            "channel": "ch0",
            "reason": "test link",
        },
    ]
    if set_optics:
        ops.append({"op": "set_optics", "medium_index": 1.4, "excitation_nm": 550.0})
    handler.put(id=slug, text=json.dumps({"ops": ops}))


def test_chromophore_connect_optical_and_optics_round_trip(
    handler: SeHandler, store: Store
) -> None:
    _fret_pair(handler, "fret1")
    ref = store.get_ref(kind="se", id="fret1")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    assert tree.blocks["donor"].chromophore == fret.validate_chromophore(_DONOR_CARD)
    assert tree.blocks["acceptor"].chromophore == fret.validate_chromophore(
        _ACCEPTOR_CARD
    )
    assert len(tree.connects) == 1
    assert tree.connects[0].optical == {
        "min_efficiency": 0.75,
        "channel": "ch0",
        "reason": "test link",
    }
    assert tree.optics == {"medium_index": 1.4, "excitation_nm": 550.0}


def test_optics_none_round_trips_as_none_not_a_stray_row(
    handler: SeHandler, store: Store
) -> None:
    _fret_pair(handler, "fret2", set_optics=False)
    ref = store.get_ref(kind="se", id="fret2")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    assert tree.optics is None
    with store.pool.connection() as c:
        row = c.execute(
            "SELECT count(*) FROM se_optics WHERE ref_id = %s", (ref.id,)
        ).fetchone()
    assert row is not None
    assert row[0] == 0


def test_second_save_keeps_exactly_one_live_se_optics_row(
    handler: SeHandler, store: Store
) -> None:
    _fret_pair(handler, "fret3")
    ref = store.get_ref(kind="se", id="fret3")
    assert ref is not None
    # A second save (any edit re-runs save_tree's retire-all/reinsert-all
    # pass, including the se_optics half) must retire the first row rather
    # than accumulate a second live one.
    handler.edit(
        id="fret3",
        ops=[{"op": "set_optics", "medium_index": 1.5, "excitation_nm": 555.0}],
    )
    with store.pool.connection() as c:
        row = c.execute(
            "SELECT count(*) FROM se_optics WHERE ref_id = %s AND retired_at IS NULL",
            (ref.id,),
        ).fetchone()
    assert row is not None
    assert row[0] == 1
    tree = persist.load_tree(store, ref.id)
    assert tree.optics == {"medium_index": 1.5, "excitation_nm": 555.0}


# ── persistence: re-put replaces, edit accumulates, delete retires ──────


def test_reput_replaces_tree(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.put(
        id="caster1",
        text=json.dumps({"ops": [{"op": "add_block", "name": "solo"}]}),
    )
    assert "replaced" in resp.body
    toc = handler.get(id="caster1")
    assert "solo" in toc.body and "fork" not in toc.body


def test_edit_accumulates_on_live_tree(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    handler.edit(
        id="caster1",
        ops=[{"op": "add_block", "name": "wheel", "envelope": "cyl:r0.04h0.03"}],
    )
    toc = handler.get(id="caster1")
    assert "wheel" in toc.body and "fork" in toc.body


def test_edit_requires_ops(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    with pytest.raises(BadInput, match="requires ops="):
        handler.edit(id="caster1")


def test_delete_retires_design_and_blocks(handler: SeHandler, store: Store) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.delete(id="caster1")
    assert "3 block(s)" in resp.body
    assert store.get_ref(kind="se", id="caster1") is None
    with pytest.raises(NotFound):
        handler.get(id="caster1")


def test_missing_design_lists_nothing_helpful(handler: SeHandler) -> None:
    with pytest.raises(NotFound, match="not found"):
        handler.get(id="nope")
    listing = handler.get()
    assert "no se designs yet" in listing.body


def test_missing_design_suggests_close_ids(handler: SeHandler) -> None:
    """gr528152: a guessed id (``boxmake-molding`` for the real
    ``box3-fdm``) gets the close live slugs back as ``options=`` and the
    design listing as ``next=`` — a refusal that names a way forward, not
    an invitation to retry the same miss."""
    handler.put(id="box3-fdm", text="{}")
    handler.put(id="caster-nf", text=_CASTER)
    with pytest.raises(NotFound) as exc:
        handler.get(id="box3-fdn")
    assert "box3-fdm" in (exc.value.options or [])
    assert exc.value.next == 'get {"path": "se/get"} — lists every live se design'
    # the hint is a call this handler accepts: a bare get lists designs.
    assert "box3-fdm" in handler.get().body


def test_delete_and_edit_suggest_close_ids_too(handler: SeHandler) -> None:
    handler.put(id="box3-fdm", text="{}")
    with pytest.raises(NotFound) as exc:
        handler.delete(id="box3-fdn")
    assert "box3-fdm" in (exc.value.options or [])
    with pytest.raises(NotFound) as exc:
        handler.edit(id="box3-fdn", ops=[])
    assert "box3-fdm" in (exc.value.options or [])


# ── ports + connects ─────────────────────────────────────────────────────


def _wheel_on_hub(handler: SeHandler) -> None:
    handler.put(
        id="cart1",
        text=json.dumps(
            {
                "ops": [
                    {
                        "op": "add_block",
                        "name": "hub",
                        "envelope": "cyl:r0.008h0.03",
                    },
                    {
                        "op": "add_block",
                        "name": "wheel",
                        "envelope": "cyl:r0.04h0.02",
                        "pose": "[0.2 0 0] m",
                    },
                    {
                        "op": "add_port",
                        "block": "hub",
                        "name": "shaft",
                        "roles": ["mates"],
                        "direction": [0, 0, 1],
                    },
                    {
                        "op": "add_port",
                        "block": "wheel",
                        "name": "bore",
                        "roles": ["mates"],
                        "annotations": {"finish": "as-printed"},
                    },
                ]
            }
        ),
    )


def _linear_chain(handler: SeHandler) -> None:
    """anchor_a — rod_a — azo — rod_b — anchor_b along +x, declared in an
    order the alphabet scrambles (gr334772's azo-stick-5nm shape)."""
    blocks = [
        ("anchor_a", 0.0),
        ("rod_a", 0.01),
        ("azo", 0.02),
        ("rod_b", 0.03),
        ("anchor_b", 0.04),
    ]
    ops: list[dict] = []
    for name, x in blocks:
        ops.append(
            {
                "op": "add_block",
                "name": name,
                "envelope": "box:w0.005d0.005h0.005",
                "pose": [x, 0, 0],
                "pose_unit": "m",
            }
        )
        ops.append({"op": "add_port", "block": name, "name": "l", "roles": ["mates"]})
        ops.append({"op": "add_port", "block": name, "name": "r", "roles": ["mates"]})
    ops.append(
        {
            "op": "add_block",
            "name": "loose",
            "envelope": "box:w0.005d0.005h0.005",
            "pose": "[0.1 0 0] m",
        }
    )
    ops.append({"op": "add_port", "block": "loose", "name": "l", "roles": ["mates"]})
    for (a, _), (b, _) in pairwise(blocks):
        ops.append({"op": "connect", "a": f"{a}.r", "b": f"{b}.l"})
    handler.put(id="chain1", text=json.dumps({"ops": ops}))


def test_tree_lists_siblings_in_connect_order(handler: SeHandler) -> None:
    """A connected sibling group prints along its connects from the
    lowest-pose end, unconnected siblings after, alphabetically — the
    reader no longer re-derives the chain from poses (gr334772)."""
    _linear_chain(handler)
    body = handler.get(id="chain1").body
    names = [ln.split()[1] for ln in body.splitlines() if ln.startswith("- ")]
    assert names == ["anchor_a", "rod_a", "azo", "rod_b", "anchor_b", "loose"]
    assert "connect order" in body


def test_tree_without_connects_stays_alphabetical(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    body = handler.get(id="cart1").body
    names = [ln.split()[1] for ln in body.splitlines() if ln.startswith("- ")]
    assert names == ["hub", "wheel"]
    assert "connect order" not in body


def test_ports_view_names_the_connect_peer(handler: SeHandler) -> None:
    """Every port row carries the other end of its connect, so a chain
    reads off one ports table instead of N view='block' calls."""
    _linear_chain(handler)
    body = handler.get(id="chain1", view="ports").body
    header = next(ln for ln in body.splitlines() if ln.startswith("{"))
    assert header.startswith("{block\tport\tpeer\t")
    rows = {
        ln.split("\t")[:3][0] + "." + ln.split("\t")[1]: ln.split("\t")[2]
        for ln in body.splitlines()
        if "\t" in ln and not ln.startswith("{")
    }
    assert rows["azo.l"] == "rod_a.r"
    assert rows["azo.r"] == "rod_b.l"
    assert rows["anchor_a.l"] == "—"
    assert rows["loose.l"] == "—"


def test_ports_view_lists_roles_and_annotations(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    resp = handler.get(id="cart1", view="ports")
    assert "hub" in resp.body and "shaft" in resp.body
    assert "mates" in resp.body
    assert "as-printed" in resp.body  # annotations render (descriptive tier)


def test_ports_survive_persistence_roundtrip(handler: SeHandler, store: Store) -> None:
    _wheel_on_hub(handler)
    ref = store.get_ref(kind="se", id="cart1")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    port = tree.blocks["wheel"].ports["bore"]
    assert port.roles == ["mates"]
    assert port.annotations == {"finish": "as-printed"}
    assert tree.blocks["hub"].ports["shaft"].direction == [0.0, 0.0, 1.0]


def test_add_port_on_instance_rejected(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "instance_block", "name": "hub2", "template": "hub"}]
    )
    with pytest.raises(BadInput, match="resolves its ports from its template"):
        handler.edit(
            id="cart1", ops=[{"op": "add_port", "block": "hub2", "name": "extra"}]
        )


def test_dotted_port_name_rejected(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    with pytest.raises(BadInput, match="must not contain"):
        handler.edit(
            id="cart1", ops=[{"op": "add_port", "block": "hub", "name": "a.b"}]
        )


def test_connect_wires_ports_and_roundtrips(handler: SeHandler, store: Store) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1",
        ops=[
            {
                "op": "connect",
                "a": "wheel.bore",
                "b": "hub.shaft",
                # slice 3: joint/objectives go through the real schemas —
                # the slice-2 free-form dicts would now reject.
                "joint": {"class": "revolute", "axis": [0, 0, 2]},
                "objectives": {"force": [0, 0, -40]},
            }
        ],
    )
    ref = store.get_ref(kind="se", id="cart1")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    assert len(tree.connects) == 1
    c = tree.connects[0]
    # axis unit-normalized at write time
    assert c.joint == {"class": "revolute", "axis": [0.0, 0.0, 1.0]}
    assert c.objectives == {"force": [0.0, 0.0, -40.0]}
    block = handler.get(id="cart1", view="block", args={"name": "hub"})
    assert "revolute" in block.body


def test_connect_resolves_port_via_instance_template(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1",
        ops=[
            {"op": "instance_block", "name": "hub2", "template": "hub"},
            {"op": "connect", "a": "wheel.bore", "b": "hub2.shaft"},
        ],
    )
    ports = handler.get(id="cart1", view="ports")
    assert "hub2 (via hub)" in ports.body


def test_duplicate_connect_rejected(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "connect", "a": "wheel.bore", "b": "hub.shaft"}]
    )
    with pytest.raises(BadInput, match="already exists"):
        handler.edit(
            id="cart1",
            ops=[{"op": "connect", "a": "hub.shaft", "b": "wheel.bore"}],
        )


def test_connect_unknown_port_names_roster(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    with pytest.raises(BadInput, match="Available ports: shaft"):
        handler.edit(
            id="cart1",
            ops=[{"op": "connect", "a": "wheel.bore", "b": "hub.axle"}],
        )


def test_remove_port_blocked_by_live_connect(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "connect", "a": "wheel.bore", "b": "hub.shaft"}]
    )
    with pytest.raises(BadInput, match="disconnect first"):
        handler.edit(
            id="cart1", ops=[{"op": "remove_port", "block": "hub", "name": "shaft"}]
        )


def test_remove_port_blocked_by_connect_via_instance(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1",
        ops=[
            {"op": "instance_block", "name": "hub2", "template": "hub"},
            {"op": "connect", "a": "wheel.bore", "b": "hub2.shaft"},
        ],
    )
    with pytest.raises(BadInput, match="disconnect first"):
        handler.edit(
            id="cart1", ops=[{"op": "remove_port", "block": "hub", "name": "shaft"}]
        )


def test_disconnect_then_remove_port(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "connect", "a": "wheel.bore", "b": "hub.shaft"}]
    )
    handler.edit(
        id="cart1",
        ops=[
            {"op": "disconnect", "a": "hub.shaft", "b": "wheel.bore"},
            {"op": "remove_port", "block": "hub", "name": "shaft"},
        ],
    )
    ports = handler.get(id="cart1", view="ports")
    assert "shaft" not in ports.body


def test_remove_block_drops_touching_connects(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "connect", "a": "wheel.bore", "b": "hub.shaft"}]
    )
    handler.edit(id="cart1", ops=[{"op": "remove_block", "block": "wheel"}])
    validate_view = handler.get(id="cart1", view="validate")
    assert "dangling_connect" not in validate_view.body


# ── validate: filled-fraction honesty + findings ─────────────────────────


def test_validate_empty_design_reads_unfilled_not_done(handler: SeHandler) -> None:
    handler.put(id="blankv", text="{}")
    resp = handler.get(id="blankv", view="validate")
    assert "0/0 block(s)" in resp.body
    assert "unfilled" in resp.body


def test_validate_unenveloped_scaffold_is_loud(handler: SeHandler) -> None:
    handler.put(
        id="bare1",
        text=json.dumps({"ops": [{"op": "add_block", "name": "fork"}]}),
    )
    resp = handler.get(id="bare1", view="validate")
    assert "0/1 block(s)" in resp.body
    assert "UNFILLED scaffold" in resp.body


def test_validate_counts_envelopes_on_ordinary_blocks_only(
    handler: SeHandler,
) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1", ops=[{"op": "instance_block", "name": "hub2", "template": "hub"}]
    )
    resp = handler.get(id="cart1", view="validate")
    # hub is now instance-named — a library part, out of the part count
    # (gr514241); hub2 is an instance and was never counted.
    assert "1/1 block(s) have envelopes" in resp.body


def test_validate_flags_unconnected_port_as_warn(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    resp = handler.get(id="cart1", view="validate")
    assert "unconnected_port" in resp.body
    assert "warn" in resp.body


def test_validate_flags_ports_without_envelope(handler: SeHandler) -> None:
    handler.put(
        id="stub1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "arm"},
                    {"op": "add_port", "block": "arm", "name": "tip"},
                ]
            }
        ),
    )
    resp = handler.get(id="stub1", view="validate")
    assert "block_without_envelope" in resp.body


def test_validate_flags_undeclared_interpenetration(handler: SeHandler) -> None:
    # two root blocks fully overlapping at the origin, no connect — warn.
    handler.put(
        id="clash1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "a", "envelope": "cyl:r0.01h0.02"},
                    {"op": "add_block", "name": "b", "envelope": "cyl:r0.009h0.02"},
                ]
            }
        ),
    )
    resp = handler.get(id="clash1", view="validate")
    assert "undeclared_interpenetration" in resp.body
    assert "a—b" in resp.body


def test_validate_connect_sanctions_the_overlap(handler: SeHandler) -> None:
    # same clash, but a connect between the two blocks declares it a fit.
    handler.put(
        id="fit1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "a", "envelope": "cyl:r0.01h0.02"},
                    {"op": "add_block", "name": "b", "envelope": "cyl:r0.009h0.02"},
                    {"op": "add_port", "block": "a", "name": "od"},
                    {"op": "add_port", "block": "b", "name": "bore"},
                    {"op": "connect", "a": "a.od", "b": "b.bore"},
                ]
            }
        ),
    )
    resp = handler.get(id="fit1", view="validate")
    assert "undeclared_interpenetration" not in resp.body


def test_validate_parent_child_overlap_is_containment_not_finding(
    handler: SeHandler,
) -> None:
    handler.put(
        id="nest1",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "case", "envelope": "box:w0.1d0.1h0.1"},
                    {
                        "op": "add_block",
                        "name": "board",
                        "parent": "case",
                        "envelope": "box:w0.08d0.08h0.002",
                    },
                ]
            }
        ),
    )
    resp = handler.get(id="nest1", view="validate")
    assert "undeclared_interpenetration" not in resp.body


def test_validate_dangling_connect_over_corrupted_tree() -> None:
    # Fabricate what ops.py forbids: a connect whose endpoint vanished.
    from precis_se.ops import ConnectSpec
    from precis_se.validate import validate

    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "a"},
            {"op": "add_port", "block": "a", "name": "p"},
        ],
    )
    tree.connects.append(
        ConnectSpec(a_block="a", a_port="p", b_block="gone", b_port="x")
    )
    findings = validate(tree)
    assert any(f.rule == "dangling_connect" and f.severity == "error" for f in findings)


# ── clearance view ───────────────────────────────────────────────────────


def test_clearance_reports_gap_in_metres(handler: SeHandler) -> None:
    _wheel_on_hub(handler)  # wheel at x=0.2, hub at origin — clear
    resp = handler.get(id="cart1", view="clearance", args={"a": "hub", "b": "wheel"})
    # gap ~ 0.2 - 0.008 - 0.04 = 0.152 m, through the shared neat formatter.
    assert "gap: 152 mm" in resp.body
    assert "clear" in resp.body


def test_clearance_requires_envelopes(handler: SeHandler) -> None:
    handler.put(
        id="bare2",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "a"},
                    {"op": "add_block", "name": "b", "envelope": "sphere:r0.01"},
                ]
            }
        ),
    )
    with pytest.raises(BadInput, match="no effective envelope"):
        handler.get(id="bare2", view="clearance", args={"a": "a", "b": "b"})


def test_clearance_requires_both_args(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    with pytest.raises(BadInput, match="requires"):
        handler.get(id="cart1", view="clearance", args={"a": "hub"})


def test_clearance_digest_lists_pairs_worst_first(handler: SeHandler) -> None:
    # hub vs axle overlap at the origin (interference); hub vs wheel are
    # 0.2 m apart (clear) — the digest must list the interference first.
    handler.put(
        id="cart2",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "hub", "envelope": "cyl:r0.008h0.03"},
                    {
                        "op": "add_block",
                        "name": "wheel",
                        "envelope": "cyl:r0.04h0.02",
                        "pose": "[0.2 0 0] m",
                    },
                    {
                        "op": "add_block",
                        "name": "axle",
                        "envelope": "cyl:r0.005h0.05",
                        "pose": "[0.01 0 0] m",
                    },
                    {"op": "add_port", "block": "hub", "name": "shaft"},
                    {"op": "add_port", "block": "wheel", "name": "bore"},
                    {"op": "add_port", "block": "axle", "name": "end"},
                    # The joint-declaring connect is deliberately the
                    # SECOND edge, and only the hub—axle pair has one:
                    # _joint_class_for must attribute the class to the
                    # right pair even when the matching edge isn't first.
                    {"op": "connect", "a": "hub.shaft", "b": "wheel.bore"},
                    {"op": "connect", "a": "hub.shaft", "b": "axle.end"},
                    {
                        "op": "set_joint",
                        "a": "hub.shaft",
                        "b": "axle.end",
                        "joint": {"class": "revolute"},
                    },
                ]
            }
        ),
    )
    resp = handler.get(id="cart2", view="clearance")
    assert "clearance digest" in resp.body
    axle_pos = resp.body.index("axle")
    wheel_pos = resp.body.index("wheel")
    assert axle_pos < wheel_pos  # interference (axle) sorts before clear (wheel)
    # Per-row attribution: revolute belongs to the axle row, not wheel's.
    for line in resp.body.splitlines():
        if "axle" in line and "hub" in line:
            assert "revolute" in line
        if "wheel" in line:
            assert "revolute" not in line


def test_clearance_digest_skips_envelope_less_pair_with_note(
    handler: SeHandler,
) -> None:
    handler.put(
        id="bare3",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "a", "envelope": "sphere:r0.01"},
                    {"op": "add_block", "name": "b"},
                    {"op": "add_port", "block": "a", "name": "p"},
                    {"op": "add_port", "block": "b", "name": "q"},
                    {"op": "connect", "a": "a.p", "b": "b.q"},
                ]
            }
        ),
    )
    resp = handler.get(id="bare3", view="clearance")
    assert "clearance digest" in resp.body
    assert "skipped" in resp.body
    assert "no effective envelope" in resp.body


def test_clearance_digest_empty_when_no_connects(handler: SeHandler) -> None:
    handler.put(
        id="lonely1",
        text=json.dumps(
            {"ops": [{"op": "add_block", "name": "a", "envelope": "sphere:r0.01"}]}
        ),
    )
    resp = handler.get(id="lonely1", view="clearance")
    assert "no CONNECTS" in resp.body


# ── search ───────────────────────────────────────────────────────────────


def test_search_finds_design_by_description_word(handler: SeHandler) -> None:
    handler.put(id="caster1", text=_CASTER)
    resp = handler.search(q="caster")
    assert "caster1" in resp.body


def test_search_requires_q(handler: SeHandler) -> None:
    with pytest.raises(BadInput):
        handler.search()


# ── pure-ops corner: render cycle guard is total over corrupt data ──────


def test_render_survives_hand_corrupted_instance_cycle() -> None:
    # Bypass apply_ops to fabricate the cycle ops.py would reject — the
    # walk must terminate with a visible marker, never recurse forever.
    # gr514241: A and B are instance-named library parts, so the cycle is
    # only reachable through a *placed* instance — ``a_root`` below.
    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "A"},
            {"op": "add_block", "name": "B"},
            {
                "op": "instance_block",
                "name": "b_in_a",
                "template": "B",
                "parent": "A",
            },
            {"op": "instance_block", "name": "a_root", "template": "A"},
        ],
    )
    corrupt = SeTree()
    corrupt.blocks = dict(tree.blocks)
    apply_ops(corrupt, [{"op": "add_block", "name": "a_in_b_shim", "parent": "B"}])
    corrupt.blocks["a_in_b_shim"].template = "A"  # the write ops.py forbids
    body = _render_tree(corrupt, "corrupt", "")
    assert "instance cycle" in body


def test_effective_envelope_tolerates_dangling_template() -> None:
    tree = SeTree()
    apply_ops(tree, [{"op": "add_block", "name": "solo"}])
    node = tree.blocks["solo"]
    node.template = "vanished"  # hand-corrupted
    assert effective_envelope(tree, node) is None


# ── slice 3: joints (kinematic class × mechanism) ────────────────────────


def _l2_tree() -> SeTree:
    """hub + wheel (apart in x), one port each, one connect — the pure-ops
    seed for the L2 tests."""
    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "hub", "envelope": "cyl:r0.008h0.03"},
            {
                "op": "add_block",
                "name": "wheel",
                "envelope": "cyl:r0.04h0.02",
                "pose": "[0.2 0 0] m",
            },
            {"op": "add_port", "block": "hub", "name": "shaft"},
            {"op": "add_port", "block": "wheel", "name": "bore"},
            {"op": "connect", "a": "wheel.bore", "b": "hub.shaft"},
        ],
    )
    return tree


def test_joint_unknown_class_rejected() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="must be one of.*revolute"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "spinny"},
                }
            ],
        )


def test_joint_unknown_key_rejected_loudly() -> None:
    # the swallowed-facet lesson: a stray key must reject, never be
    # silently dropped (mechanism-specific numbers belong under params).
    tree = _l2_tree()
    with pytest.raises(OpError, match="unknown joint key.*preload"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "revolute", "preload": 3},
                }
            ],
        )


def test_joint_axis_on_axisless_class_rejected() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="takes no 'axis'"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "rigid", "axis": [0, 0, 1]},
                }
            ],
        )


def test_joint_zero_axis_rejected() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="nonzero"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "revolute", "axis": [0, 0, 0]},
                }
            ],
        )


def test_joint_clamp_mechanism_validates_and_is_not_a_press_fit() -> None:
    """gr450524 #3: an adjustable friction clamp is its own mechanism —
    stored as declared, and exempt from the press/snap interference rule
    (no capacity model: advisory only)."""
    tree = _l2_tree()
    clamp = {"class": "rigid", "mechanism": "clamp"}
    apply_ops(
        tree,
        [{"op": "set_joint", "a": "wheel.bore", "b": "hub.shaft", "joint": clamp}],
    )
    assert tree.connects[0].joint == clamp
    report = se_drc.drc(tree)
    assert not [f for f in report.findings if f.rule == "mechanism_demand"]
    assert not [f for f in report.findings if f.rule == "mechanism_no_interference"]


def test_joint_unknown_mechanism_rejected() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="mechanism.*must be one of.*press"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "revolute", "mechanism": "glue"},
                }
            ],
        )


# ── permanent-join mechanisms (gr516957-adjacent vocabulary gap: the
# design-tree leaves weld/braze-solder/solvent-weld → 'fuse', adhesive →
# 'adhesive', rivet → 'rivet', pin-and-clip/pin-hinge/cross-pin → 'pin') ──


@pytest.mark.parametrize("mechanism", ["fuse", "adhesive", "rivet", "pin"])
def test_joint_permanent_mechanisms_accepted(mechanism: str) -> None:
    """Each new token validates and stores through the one schema — both
    the bare ``validate_joint`` path and the ``set_joint`` op."""
    joint = se_joints.validate_joint({"class": "rigid", "mechanism": mechanism})
    assert joint["mechanism"] == mechanism
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "rigid", "mechanism": mechanism},
            }
        ],
    )
    assert tree.connects[0].joint == {"class": "rigid", "mechanism": mechanism}


def test_joint_pin_mechanism_can_be_a_hinge() -> None:
    """'pin' is the one new token whose class compatibility is wider than
    'rigid': a hinge pin realizes 'revolute'."""
    joint = se_joints.validate_joint(
        {"class": "revolute", "axis": [0, 0, 2], "mechanism": "pin"}
    )
    assert joint["mechanism"] == "pin"
    assert joint["axis"] == [0.0, 0.0, 1.0]


@pytest.mark.parametrize(
    ("mechanism", "demands_bom"),
    [
        # weld filler is a process consumable — the joint names no bought
        # part, so no mechanism_bom finding.
        ("fuse", False),
        ("adhesive", True),
        ("rivet", True),
        ("pin", True),
    ],
)
def test_permanent_mechanism_bom_demand(mechanism: str, demands_bom: bool) -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "rigid", "mechanism": mechanism},
            }
        ],
    )
    findings = [f for f in se_drc.drc(tree).findings if f.rule == "mechanism_bom"]
    assert bool(findings) == demands_bom


def test_joint_unknown_mechanism_refusal_lists_vocabulary() -> None:
    """The refusal carries its own next step — the legal mechanism list —
    so it must keep naming the vocabulary, new tokens included."""
    tree = _l2_tree()
    with pytest.raises(OpError, match="must be one of") as exc_info:
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "rigid", "mechanism": "weld"},
                }
            ],
        )
    for token in ("fuse", "adhesive", "rivet", "pin"):
        assert token in str(exc_info.value)


def test_set_joint_replaces_and_clears() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {
                    "class": "revolute",
                    "axis": [0, 0, 2],
                    "mechanism": "bearing",
                },
            }
        ],
    )
    c = tree.connects[0]
    assert c.joint == {
        "class": "revolute",
        "axis": [0.0, 0.0, 1.0],  # unit-normalized
        "mechanism": "bearing",
    }
    apply_ops(
        tree,
        [{"op": "set_joint", "a": "wheel.bore", "b": "hub.shaft", "joint": None}],
    )
    assert tree.connects[0].joint is None


def test_bare_connect_normalizes_joint_and_objectives() -> None:
    # mutation survivor (ops.py `objectives or {}`): a connect without
    # objectives must store {}, never None — ConnectSpec's default-dict
    # invariant that set_load/renderers rely on.
    tree = _l2_tree()
    assert tree.connects[0].objectives == {}
    assert tree.connects[0].joint is None


def test_set_joint_missing_connect_lists_live() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="Live connects: .*wheel.bore"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.rim",
                    "b": "hub.shaft",
                    "joint": {"class": "rigid"},
                }
            ],
        )


# ── slice 3: loads (objective vectors) ───────────────────────────────────


def test_set_load_on_block_vets_and_stores() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_load",
                "block": "wheel",
                "force": [0, 0, -200],
                "duty": "pushed around a workshop daily",
                "cycles": 1e6,
            }
        ],
    )
    assert tree.blocks["wheel"].objectives == {
        "force": [0.0, 0.0, -200.0],
        "duty": "pushed around a workshop daily",
        "cycles": 1e6,
    }


def test_set_load_on_connect_and_clear() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_load",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "torque": [0, 0, 1.5],
            }
        ],
    )
    assert tree.connects[0].objectives == {"torque": [0.0, 0.0, 1.5]}
    apply_ops(
        tree,
        [{"op": "set_load", "a": "wheel.bore", "b": "hub.shaft", "clear": True}],
    )
    assert tree.connects[0].objectives == {}


def test_set_load_on_block_merges_across_calls() -> None:
    # gr335190: support (fixed=) and load (force=) declared in two
    # separate calls — the natural authoring order — must not have the
    # second call silently drop the first.
    tree = _l2_tree()
    apply_ops(tree, [{"op": "set_load", "block": "wheel", "fixed": True}])
    assert tree.blocks["wheel"].objectives == {"fixed": ["x", "y", "z"]}
    apply_ops(tree, [{"op": "set_load", "block": "wheel", "force": [0, 0, -200]}])
    assert tree.blocks["wheel"].objectives == {
        "fixed": ["x", "y", "z"],
        "force": [0.0, 0.0, -200.0],
    }
    # re-declaring an already-set key overwrites just that key.
    apply_ops(tree, [{"op": "set_load", "block": "wheel", "force": [0, 0, -50]}])
    assert tree.blocks["wheel"].objectives == {
        "fixed": ["x", "y", "z"],
        "force": [0.0, 0.0, -50.0],
    }
    # clear= is still the explicit full reset, not per-key.
    apply_ops(tree, [{"op": "set_load", "block": "wheel", "clear": True}])
    assert tree.blocks["wheel"].objectives == {}


def test_set_load_on_connect_merges_across_calls() -> None:
    # gr335190's "same audit worth doing on the connect-target variant".
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_load",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "torque": [0, 0, 1.5],
            }
        ],
    )
    apply_ops(
        tree,
        [
            {
                "op": "set_load",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "duty": "spins continuously",
            }
        ],
    )
    assert tree.connects[0].objectives == {
        "torque": [0.0, 0.0, 1.5],
        "duty": "spins continuously",
    }
    apply_ops(
        tree,
        [{"op": "set_load", "a": "wheel.bore", "b": "hub.shaft", "clear": True}],
    )
    assert tree.connects[0].objectives == {}


def test_set_load_stray_key_rejected_never_swallowed() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="unknown key.*radial_N"):
        apply_ops(tree, [{"op": "set_load", "block": "wheel", "radial_N": 40}])
    with pytest.raises(OpError, match="unknown key.*radial_N"):
        # even next to a valid key — never silently dropped
        apply_ops(
            tree,
            [
                {
                    "op": "set_load",
                    "block": "wheel",
                    "force": [0, 0, -1],
                    "radial_N": 40,
                }
            ],
        )
    with pytest.raises(OpError, match="needs at least one of"):
        apply_ops(tree, [{"op": "set_load", "block": "wheel"}])


def test_connect_objectives_vetted_through_registry() -> None:
    tree = _l2_tree()
    apply_ops(tree, [{"op": "add_port", "block": "hub", "name": "base"}])
    with pytest.raises(OpError, match="unknown objective key.*radial_N"):
        apply_ops(
            tree,
            [
                {
                    "op": "connect",
                    "a": "wheel.bore",
                    "b": "hub.base",
                    "objectives": {"radial_N": 40},
                }
            ],
        )


def test_set_load_needs_exactly_one_target() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="exactly one of"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_load",
                    "block": "wheel",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "force": [0, 0, -1],
                }
            ],
        )
    with pytest.raises(OpError, match="mutually exclusive"):
        apply_ops(
            tree,
            [{"op": "set_load", "block": "wheel", "clear": True, "cycles": 5}],
        )


# ── slice 3: measures + tolerance relations ─────────────────────────────


def test_add_measure_with_relation_and_duplicate() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016},
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore_d",
                "relation": {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5},
                "strength": "hard",
                "reason": "running clearance for the axle seat",
            },
        ],
    )
    assert len(tree.measures) == 2
    m = tree.measures[1]
    assert m.relation == {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5}
    assert m.strength == "hard"
    with pytest.raises(OpError, match="duplicate measure"):
        apply_ops(tree, [{"op": "add_measure", "block": "hub", "name": "od_d"}])


def test_add_measure_guards() -> None:
    tree = _l2_tree()
    with pytest.raises(OpError, match="must not contain '.'"):
        apply_ops(tree, [{"op": "add_measure", "block": "hub", "name": "od.d"}])
    with pytest.raises(OpError, match="no such block"):
        apply_ops(tree, [{"op": "add_measure", "block": "ghost", "name": "od_d"}])
    apply_ops(tree, [{"op": "instance_block", "name": "hub2", "template": "hub"}])
    with pytest.raises(OpError, match="measures live on the template"):
        apply_ops(tree, [{"op": "add_measure", "block": "hub2", "name": "od_d"}])
    with pytest.raises(OpError, match="unknown relation key"):
        apply_ops(
            tree,
            [
                {
                    "op": "add_measure",
                    "block": "hub",
                    "name": "od_d",
                    "relation": {"source": "hub.x", "slack": 1},
                }
            ],
        )
    with pytest.raises(OpError, match="'tol' must be ≥ 0"):
        apply_ops(
            tree,
            [
                {
                    "op": "add_measure",
                    "block": "hub",
                    "name": "od_d",
                    "relation": {"source": "hub.x", "tol": -1e-5},
                }
            ],
        )
    with pytest.raises(OpError, match="'strength' must be one of"):
        apply_ops(
            tree,
            [
                {
                    "op": "add_measure",
                    "block": "hub",
                    "name": "od_d",
                    "strength": "firm",
                }
            ],
        )


def test_no_such_block_roster_counts_the_omitted() -> None:
    """gr514500: a truncated 'Available blocks' roster says how many were
    omitted ('… (N more)'), not the design's block total."""
    tree = SeTree()
    apply_ops(tree, [{"op": "add_block", "name": f"b{i}"} for i in range(10)])
    with pytest.raises(OpError) as exc:
        apply_ops(tree, [{"op": "add_measure", "block": "ghost", "name": "m"}])
    msg = str(exc.value)
    assert "Available blocks: b0, b1, b2, b3, b4, b5, b6, b7" in msg
    assert "… (2 more)" in msg
    assert "10 blocks total" not in msg


def test_add_measure_forward_reference_accepted() -> None:
    # a relation source that doesn't exist YET is legal at write time
    # (spec: "unresolvable relations" is graph-DRC's read-time finding).
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore_d",
                "relation": {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5},
            }
        ],
    )
    assert tree.measures[0].relation is not None


def test_set_and_remove_measure() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [{"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016}],
    )
    apply_ops(
        tree,
        [
            {
                "op": "set_measure",
                "block": "hub",
                "name": "od_d",
                "value": 0.017,
                "strength": "soft",
            }
        ],
    )
    m = tree.measures[0]
    assert m.value == 0.017
    assert m.strength == "soft"
    with pytest.raises(OpError, match="at least one of"):
        apply_ops(tree, [{"op": "set_measure", "block": "hub", "name": "od_d"}])
    with pytest.raises(OpError, match="Measures on 'hub': od_d"):
        apply_ops(tree, [{"op": "set_measure", "block": "hub", "name": "id_d"}])
    apply_ops(tree, [{"op": "remove_measure", "block": "hub", "name": "od_d"}])
    assert tree.measures == []
    with pytest.raises(OpError, match="no such measure"):
        apply_ops(tree, [{"op": "remove_measure", "block": "hub", "name": "od_d"}])


def test_remove_block_drops_owned_measures_keeps_danglers() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016},
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore_d",
                "relation": {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5},
            },
            {"op": "disconnect", "a": "wheel.bore", "b": "hub.shaft"},
            {"op": "remove_block", "block": "hub"},
        ],
    )
    # hub's measure went with the block; wheel's survives with a dangling
    # relation — DRC's unresolvable_relation reports it.
    assert [f"{m.block}.{m.name}" for m in tree.measures] == ["wheel.bore_d"]
    report = se_drc.drc(tree)
    assert any(f.rule == "unresolvable_relation" for f in report.findings)


# ── slice 3: stack-up evaluation ─────────────────────────────────────────


def test_stackup_chain_sums_offsets_and_tols() -> None:
    ms = [
        MeasureSpec(block="hub", name="od", value=0.016),
        MeasureSpec(
            block="wheel",
            name="bore",
            relation={"source": "hub.od", "offset": 2e-4, "tol": 5e-5},
        ),
        MeasureSpec(
            block="cap",
            name="fit",
            relation={"source": "wheel.bore", "offset": 1e-4, "tol": 5e-5},
        ),
    ]
    results = {r.measure: r for r in stackup(ms)}
    assert results["wheel.bore"].derived == pytest.approx(0.0162)
    assert results["wheel.bore"].tol_accum == pytest.approx(5e-5)
    assert results["cap.fit"].derived == pytest.approx(0.0163)
    assert results["cap.fit"].tol_accum == pytest.approx(1e-4)
    assert results["cap.fit"].problem is None


def test_stackup_detects_cycle_and_dangling() -> None:
    ms = [
        MeasureSpec(
            block="a", name="x", relation={"source": "b.y", "offset": 0, "tol": 0}
        ),
        MeasureSpec(
            block="b", name="y", relation={"source": "a.x", "offset": 0, "tol": 0}
        ),
        MeasureSpec(
            block="c",
            name="z",
            relation={"source": "ghost.w", "offset": 0, "tol": 0},
        ),
    ]
    results = {r.measure: r for r in stackup(ms)}
    assert results["a.x"].problem_kind == "cycle"
    assert results["c.z"].problem_kind == "dangling"


def test_stackup_declared_vs_derived_mismatch() -> None:
    ms = [
        MeasureSpec(block="hub", name="od", value=0.016),
        MeasureSpec(
            block="wheel",
            name="bore",
            value=0.020,  # disagrees with 0.0162 beyond ±5e-5
            relation={"source": "hub.od", "offset": 2e-4, "tol": 5e-5},
        ),
    ]
    (res,) = stackup(ms)
    assert res.problem_kind == "mismatch"
    ms[1].value = 0.01623  # within ±5e-5 of 0.0162 — agreement
    (res,) = stackup(ms)
    assert res.problem is None


def test_stackup_valued_midchain_anchors_nearest() -> None:
    ms = [
        MeasureSpec(block="a", name="x", value=1.0),
        MeasureSpec(
            block="b",
            name="y",
            value=2.0,  # declared AND related — nearest anchor for c.z
            relation={"source": "a.x", "offset": 0.5, "tol": 0.1},
        ),
        MeasureSpec(
            block="c", name="z", relation={"source": "b.y", "offset": 0.1, "tol": 0.01}
        ),
    ]
    results = {r.measure: r for r in stackup(ms)}
    assert results["c.z"].derived == pytest.approx(2.1)  # from b.y=2.0, not a.x
    assert results["c.z"].tol_accum == pytest.approx(0.01)


# ── slice 3: graph-tier DRC ──────────────────────────────────────────────


def test_drc_flags_malformed_stored_joint() -> None:
    # a pre-slice-3 free-form joint (or hand-corrupted row) must surface
    # as a finding, never a crash.
    tree = _l2_tree()
    tree.connects[0].joint = {"kind": "revolute"}
    report = se_drc.drc(tree)
    assert any(
        f.rule == "malformed_joint" and f.severity == "error" for f in report.findings
    )


def test_drc_flags_rigid_vs_moving_contradiction() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_port", "block": "hub", "name": "flange"},
            {"op": "add_port", "block": "wheel", "name": "face"},
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "revolute"},
            },
            {
                "op": "connect",
                "a": "wheel.face",
                "b": "hub.flange",
                "joint": {"class": "rigid"},
            },
        ],
    )
    report = se_drc.drc(tree)
    contra = [f for f in report.findings if f.rule == "joint_contradiction"]
    assert len(contra) == 1
    assert contra[0].severity == "error"
    assert "revolute" in contra[0].detail


def test_drc_mechanism_demand_unmet_then_met() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "rigid", "mechanism": "press"},
            }
        ],
    )
    report = se_drc.drc(tree)
    demand = [f for f in report.findings if f.rule == "mechanism_demand"]
    assert len(demand) == 1
    assert "interference tolerance relation" in demand[0].detail
    # declaring the relation between the two blocks' measures satisfies it
    apply_ops(
        tree,
        [
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016},
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore_d",
                "relation": {"source": "hub.od_d", "offset": -2e-5, "tol": 1e-5},
                "strength": "hard",
            },
        ],
    )
    report = se_drc.drc(tree)
    assert not [f for f in report.findings if f.rule == "mechanism_demand"]


def _mate_findings(mech: str, bore: float, od: float) -> list:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "rigid", "mechanism": mech},
            },
            {"op": "add_measure", "block": "wheel", "name": "bore_d", "value": bore},
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": od},
        ],
    )
    return [f for f in se_drc.drc(tree).findings if f.rule == "mate_mismatch"]


def test_drc_mate_mismatch_bearing_bore_vs_shaft() -> None:
    assert _mate_findings("bearing", 0.017, 0.017) == []
    # 17 mm bore on a 16 mm shaft: 1 mm apart, well past the 0.05 mm tol
    found = _mate_findings("bearing", 0.017, 0.016)
    assert len(found) == 1
    assert "wheel.bore_d=0.017" in found[0].detail
    assert "nominal check" in found[0].detail


def test_drc_mate_mismatch_press_needs_shaft_not_smaller() -> None:
    assert _mate_findings("press", 0.017, 0.01702) == []
    assert len(_mate_findings("press", 0.017, 0.016)) == 1


def test_drc_flags_stray_stored_objective_key() -> None:
    tree = _l2_tree()
    tree.blocks["wheel"].objectives = {"radial_N": 40}  # pre-schema stray
    report = se_drc.drc(tree)
    assert any(f.rule == "unchecked_objective" for f in report.findings)


def test_drc_flags_measure_on_missing_block() -> None:
    tree = _l2_tree()
    tree.measures.append(MeasureSpec(block="ghost", name="w", value=1.0))
    report = se_drc.drc(tree)
    assert any(
        f.rule == "measure_on_missing_block" and f.severity == "error"
        for f in report.findings
    )


def test_drc_stackup_mismatch_is_warn_dangling_is_error() -> None:
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_measure", "block": "hub", "name": "od", "value": 0.016},
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore",
                "value": 0.02,
                "relation": {"source": "hub.od", "offset": 2e-4, "tol": 5e-5},
            },
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "rim",
                "relation": {"source": "fender.gap", "offset": 0, "tol": 0},
            },
        ],
    )
    report = se_drc.drc(tree)
    by_rule = {f.rule: f for f in report.findings}
    assert by_rule["tolerance_mismatch"].severity == "warn"
    assert by_rule["unresolvable_relation"].severity == "error"


# ── slice 3: declared-vs-derived DOF probe ───────────────────────────────


def test_dof_probe_revolute_unbounded_axis_travel_warns() -> None:
    # hub and wheel are 0.2 m apart in x — nothing bounds axial (z)
    # travel, so a declared revolute is geometrically unconstrained.
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "revolute", "axis": [0, 0, 1]},
            }
        ],
    )
    report = se_drc.drc(tree)
    assert any(f.rule == "dof_disagreement" for f in report.findings)
    assert any("FINDING" in p.outcome for p in report.dof_probes)


def test_dof_probe_revolute_bounded_is_ok_prismatic_blocked_warns() -> None:
    # co-located (interpenetrating) envelopes: zero axis travel — bounded,
    # fine for revolute; a blocked slide for prismatic.
    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "hub", "envelope": "cyl:r0.008h0.03"},
            {"op": "add_block", "name": "wheel", "envelope": "cyl:r0.04h0.02"},
            {"op": "add_port", "block": "hub", "name": "shaft"},
            {"op": "add_port", "block": "wheel", "name": "bore"},
            {
                "op": "connect",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "revolute", "axis": [0, 0, 1]},
            },
        ],
    )
    report = se_drc.drc(tree)
    assert not [f for f in report.findings if f.rule == "dof_disagreement"]
    assert any(p.outcome.startswith("ok") for p in report.dof_probes)
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "prismatic", "axis": [0, 0, 1]},
            }
        ],
    )
    report = se_drc.drc(tree)
    assert any(f.rule == "dof_disagreement" for f in report.findings)
    assert "cannot move" in next(
        f.detail for f in report.findings if f.rule == "dof_disagreement"
    )


def test_dof_probe_honest_skips() -> None:
    tree = _l2_tree()
    # no axis declared
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "prismatic"},
            }
        ],
    )
    report = se_drc.drc(tree)
    assert any("no axis declared" in p.outcome for p in report.dof_probes)
    # off-principal axis
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "prismatic", "axis": [1, 1, 0]},
            }
        ],
    )
    report = se_drc.drc(tree)
    assert any("not principal-aligned" in p.outcome for p in report.dof_probes)
    assert not [f for f in report.findings if f.rule == "dof_disagreement"]


# ── slice 3: persistence + views over the L2 tier ────────────────────────


def _l2_design(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    handler.edit(
        id="cart1",
        ops=[
            {
                "op": "connect",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {
                    "class": "revolute",
                    "axis": [0, 0, 1],
                    "mechanism": "bearing",
                },
            },
            {"op": "set_load", "block": "wheel", "force": [0, 0, -200]},
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016},
            {
                "op": "add_measure",
                "block": "wheel",
                "name": "bore_d",
                "relation": {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5},
                "strength": "hard",
                "reason": "bearing seat clearance",
            },
        ],
    )


def test_l2_tier_roundtrips_through_store(handler: SeHandler, store: Store) -> None:
    _l2_design(handler)
    ref = store.get_ref(kind="se", id="cart1")
    assert ref is not None
    tree = persist.load_tree(store, ref.id)
    assert tree.connects[0].joint == {
        "class": "revolute",
        "axis": [0.0, 0.0, 1.0],
        "mechanism": "bearing",
    }
    assert tree.blocks["wheel"].objectives == {"force": [0.0, 0.0, -200.0]}
    assert len(tree.measures) == 2
    hard = next(m for m in tree.measures if m.name == "bore_d")
    assert hard.strength == "hard"
    assert hard.relation == {"source": "hub.od_d", "offset": 2e-4, "tol": 5e-5}
    assert hard.reason == "bearing seat clearance"


def test_measures_view_renders_table_and_stackup(handler: SeHandler) -> None:
    _l2_design(handler)
    resp = handler.get(id="cart1", view="measures")
    assert "hub.od_d" in resp.body
    # offset/tol humanized like the neighbouring cells (gr454488 #6), not
    # raw metres next to "16.2 mm"
    assert "= hub.od_d + 200 µm ± 50 µm" in resp.body
    assert "stack-up" in resp.body
    assert "16.2 mm" in resp.body  # derived value, via the neat formatter
    assert "hard" in resp.body


def test_measures_view_empty_is_honest(handler: SeHandler) -> None:
    _wheel_on_hub(handler)
    resp = handler.get(id="cart1", view="measures")
    assert "no measures declared yet" in resp.body


def test_drc_view_renders_probes_and_findings(handler: SeHandler) -> None:
    _l2_design(handler)
    resp = handler.get(id="cart1", view="drc")
    # bearing's demand is met (the bore_d relation), so no mechanism
    # finding; the far-apart revolute IS a dof finding + probe row.
    assert "mechanism_demand" not in resp.body
    assert "dof_disagreement" in resp.body
    assert "declared-vs-derived DOF" in resp.body
    assert "block(s) have envelopes" in resp.body  # honesty header


def test_drc_view_clean_design_reads_unfilled_not_done(handler: SeHandler) -> None:
    handler.put(id="bare1", text=json.dumps({"ops": []}))
    resp = handler.get(id="bare1", view="drc")
    assert "✓ no DRC findings" in resp.body
    assert "no blocks declared yet (unfilled)" in resp.body


def test_drc_view_qualifies_clean_headline_when_validate_warns(
    handler: SeHandler,
) -> None:
    handler.put(
        id="clash2",
        text=json.dumps(
            {
                "ops": [
                    {"op": "add_block", "name": "a", "envelope": "cyl:r0.01h0.02"},
                    {"op": "add_block", "name": "b", "envelope": "cyl:r0.009h0.02"},
                ]
            }
        ),
    )
    body = handler.get(id="clash2", view="drc").body
    assert "✓ no DRC findings" not in body
    assert "no DRC findings; validate has" in body
    assert "warning(s)" in body
    assert "validate: 0 error(s)" in body
    assert "first: undeclared_interpenetration" in body
    assert "see view='validate'" in body


def test_drc_view_clean_design_says_validate_clean(handler: SeHandler) -> None:
    handler.put(id="bare2", text=json.dumps({"ops": []}))
    body = handler.get(id="bare2", view="drc").body
    assert "✓ no DRC findings" in body
    assert body.rstrip().endswith("validate: clean")


def test_drc_view_rows_unchanged_with_validate_digest(handler: SeHandler) -> None:
    _l2_design(handler)
    body = handler.get(id="cart1", view="drc").body
    assert "dof_disagreement" in body
    assert "validate: " in body.splitlines()[-1]


def test_block_view_shows_loads_and_measures(handler: SeHandler) -> None:
    _l2_design(handler)
    resp = handler.get(id="cart1", view="block", args={"name": "wheel"})
    assert '"force"' in resp.body
    assert "wheel.bore_d" in resp.body
    assert "bearing seat clearance" in resp.body


# ── reviewer findings: corrupt stored data + contradiction coverage ──────


def test_malformed_stored_relation_is_a_finding_never_a_crash() -> None:
    # a hand-corrected jsonb row (offset: null) must surface as a problem/
    # finding on every read path — the malformed_joint posture for
    # measures (reviewer finding 1).
    tree = _l2_tree()
    tree.measures.append(
        MeasureSpec(
            block="wheel",
            name="bore_d",
            value=0.016,
            relation={"source": "hub.od_d", "offset": None, "tol": 5e-5},
        )
    )
    tree.measures.append(MeasureSpec(block="hub", name="od_d", value=0.016))
    (res,) = stackup(tree.measures)
    assert res.problem_kind == "malformed"
    report = se_drc.drc(tree)
    assert any(
        f.rule == "malformed_relation" and f.severity == "error"
        for f in report.findings
    )


def test_malformed_relation_midchain_acts_as_anchor() -> None:
    # the broken measure's brokenness is ITS finding; a dependent chain
    # stops there (using its declared value) rather than crashing.
    ms = [
        MeasureSpec(
            block="a",
            name="x",
            value=1.0,
            relation={"source": "z.q", "offset": "bogus", "tol": 0},
        ),
        MeasureSpec(
            block="b", name="y", relation={"source": "a.x", "offset": 0.5, "tol": 0.1}
        ),
    ]
    results = {r.measure: r for r in stackup(ms)}
    assert results["a.x"].problem_kind == "malformed"
    assert results["b.y"].problem is None
    assert results["b.y"].derived == pytest.approx(1.5)


def test_measure_views_render_corrupt_relation_legibly(
    handler: SeHandler, store: Store
) -> None:
    _l2_design(handler)
    ref = store.get_ref(kind="se", id="cart1")
    assert ref is not None
    with store.pool.connection() as c:
        c.execute(
            "UPDATE se_measures SET relation = %s "
            "WHERE ref_id = %s AND name = 'bore_d' AND retired_at IS NULL",
            ('{"source": "hub.od_d", "offset": null, "tol": 5e-5}', ref.id),
        )
    # neither view crashes; drc names the malformed relation
    body = handler.get(id="cart1", view="measures").body
    assert "hub.od_d" in body
    drc_body = handler.get(id="cart1", view="drc").body
    assert "malformed_relation" in drc_body
    block_body = handler.get(id="cart1", view="block", args={"name": "wheel"}).body
    assert "wheel.bore_d" in block_body


def test_drc_flags_rigid_vs_compliant_contradiction() -> None:
    # compliant permits motion (with stiffness) — rigid+compliant between
    # the same pair contradicts (reviewer finding 2).
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_port", "block": "hub", "name": "flange"},
            {"op": "add_port", "block": "wheel", "name": "face"},
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {"class": "compliant"},
            },
            {
                "op": "connect",
                "a": "wheel.face",
                "b": "hub.flange",
                "joint": {"class": "rigid"},
            },
        ],
    )
    report = se_drc.drc(tree)
    assert any(f.rule == "joint_contradiction" for f in report.findings)


def test_set_measure_explicit_null_pushes_back() -> None:
    # value=null must error, never silently no-op (reviewer finding 3).
    tree = _l2_tree()
    apply_ops(
        tree,
        [{"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016}],
    )
    with pytest.raises(OpError, match="cannot clear value"):
        apply_ops(
            tree,
            [{"op": "set_measure", "block": "hub", "name": "od_d", "value": None}],
        )
    assert tree.measures[0].value == 0.016  # untouched


def test_relation_source_must_be_a_single_string() -> None:
    # str() of a list contains a dot and used to pass the shape check,
    # landing as an unresolvable relation (gameplay finding) — every
    # non-string source must be rejected at write with the single-source
    # contract named.
    tree = _l2_tree()
    for bad in (["hub.od_d", "wheel.rim_d"], {"a": "hub.od_d"}, 7):
        with pytest.raises(OpError, match="exactly one source"):
            apply_ops(
                tree,
                [
                    {
                        "op": "add_measure",
                        "block": "wheel",
                        "name": "center_dist",
                        "relation": {"source": bad, "offset": 0, "tol": 1e-4},
                    }
                ],
            )
    assert not tree.measures  # nothing landed


def test_screw_class_is_a_helical_pair() -> None:
    # 'screw' the kinematic class (leadscrew nut) is distinct from
    # 'screw' the fastening mechanism; it takes an axis, counts as a
    # moving class, and normalizes like the others.
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "set_joint",
                "a": "wheel.bore",
                "b": "hub.shaft",
                "joint": {
                    "class": "screw",
                    "axis": [2, 0, 0],
                    "params": {"lead": 0.008},
                },
            },
            {"op": "add_port", "block": "hub", "name": "flange"},
            {"op": "add_port", "block": "wheel", "name": "face"},
            {
                "op": "connect",
                "a": "wheel.face",
                "b": "hub.flange",
                "joint": {"class": "rigid"},
            },
        ],
    )
    assert tree.connects[0].joint == {
        "class": "screw",
        "axis": [1.0, 0.0, 0.0],
        "params": {"lead": 0.008},
    }
    report = se_drc.drc(tree)
    assert any(f.rule == "joint_contradiction" for f in report.findings)
    # the helical pair is probed like the other along-axis sliders.
    assert any(p.klass == "screw" for p in report.dof_probes)


def test_unknown_joint_key_names_the_coupling_gap() -> None:
    # the old message steered gear ratios into 'params', where nothing
    # consumes them — the push-back must name the limitation instead.
    tree = _l2_tree()
    with pytest.raises(OpError, match="not yet representable"):
        apply_ops(
            tree,
            [
                {
                    "op": "set_joint",
                    "a": "wheel.bore",
                    "b": "hub.shaft",
                    "joint": {"class": "revolute", "ratio": 10},
                }
            ],
        )


def test_prismatic_unbounded_both_ways_warns() -> None:
    # a slide with no end stop in either direction can leave its rail —
    # the same slides-off physics the revolute boundedness check catches
    # (rack-and-pinion gameplay finding).
    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "track", "envelope": "box:w0.1d0.02h0.01"},
            {
                "op": "add_block",
                "name": "carriage",
                "envelope": "box:w0.02d0.02h0.01",
                "pose": "[0 0 0.02] m",
            },
            {"op": "add_port", "block": "track", "name": "rail"},
            {"op": "add_port", "block": "carriage", "name": "slider"},
            {
                "op": "connect",
                "a": "carriage.slider",
                "b": "track.rail",
                "joint": {"class": "prismatic", "axis": [1, 0, 0]},
            },
        ],
    )
    report = se_drc.drc(tree)
    hits = [f for f in report.findings if f.rule == "dof_disagreement"]
    assert len(hits) == 1
    assert "limits the stroke" in hits[0].detail
    assert hits[0].severity == "warn"


def test_unit_slip_advisory_flags_metres_that_meant_millimetres() -> None:
    # value 15 on a ~0.2 m design is the mm-as-m slip; a plausible value
    # stays quiet, and a design with no envelopes skips (no extent to
    # scale by — honest absence, not a pass).
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 15},
            {"op": "add_measure", "block": "wheel", "name": "rim_d", "value": 0.08},
        ],
    )
    rules = [
        (f.rule, f.subject)
        for f in se_drc.drc(tree).findings
        if f.rule == "implausible_magnitude"
    ]
    assert rules == [("implausible_magnitude", "hub.od_d")]
    bare = SeTree()
    apply_ops(
        bare,
        [
            {"op": "add_block", "name": "a"},
            {"op": "add_measure", "block": "a", "name": "big", "value": 1000},
        ],
    )
    assert not any(f.rule == "implausible_magnitude" for f in se_drc.drc(bare).findings)


def test_unit_slip_advisory_survives_unbounded_envelope() -> None:
    # a bare half-space chamfer envelope has no finite AABB — the extent
    # helper must skip it, never crash the whole drc() read (reviewer
    # finding).
    tree = SeTree()
    apply_ops(
        tree,
        [
            {"op": "add_block", "name": "a", "envelope": "chamfer:1x45"},
            {"op": "add_measure", "block": "a", "name": "x", "value": 0.01},
        ],
    )
    report = se_drc.drc(tree)  # must not raise
    assert not any(f.rule == "implausible_magnitude" for f in report.findings)


def test_unit_slip_advisory_skips_array_designs() -> None:
    # an array poses at its single own pose today, so the extent would
    # understate an array-dominated footprint — the advisory skips
    # rather than firing false unit-slip warnings (reviewer finding).
    tree = _l2_tree()
    apply_ops(
        tree,
        [
            {
                "op": "array_block",
                "name": "spokes",
                "template": "hub",
                "polar": {"count": 4, "radius": 0.1, "axis": [0, 0, 1]},
            },
            {"op": "add_measure", "block": "hub", "name": "od_d", "value": 15},
        ],
    )
    assert not any(f.rule == "implausible_magnitude" for f in se_drc.drc(tree).findings)


def test_measures_view_glosses_millimetres() -> None:
    # sub-metre values render through the shared neat formatter, so a
    # unit slip is visible on the very next read.
    tree = _l2_tree()
    apply_ops(
        tree,
        [{"op": "add_measure", "block": "hub", "name": "od_d", "value": 0.016}],
    )
    from precis_se.handler import _render_measures

    assert "16 mm" in _render_measures(tree)


# ── link verb + view='links' (gr332020 item 1) ──────────────────────────


def test_link_design_serves_todo_both_directions(handler: SeHandler) -> None:
    handler.put(id="caster_l1", text=_CASTER)
    todo = handler.store.insert_ref(kind="todo", slug=None, title="build the cart")
    ack = handler.link(id="caster_l1", target=f"todo:{todo.id}", rel="serves")
    # exact ack: a pure link add must not claim tag changes
    assert ack.body == "updated se caster_l1: +1 link"
    ref = handler.store.get_ref(kind="se", id="caster_l1")
    assert ref is not None
    out = handler.store.links_for(ref.id, direction="out", relation="serves")
    assert [lnk.dst_ref_id for lnk in out] == [todo.id]
    # the design's own side renders the edge — the gripe's headline gap
    view = handler.get(id="caster_l1", view="links")
    assert "serves" in view.body and "build the cart" in view.body


def test_link_remove_deletes_the_edge(handler: SeHandler) -> None:
    handler.put(id="caster_l2", text=_CASTER)
    todo = handler.store.insert_ref(kind="todo", slug=None, title="a target")
    handler.link(id="caster_l2", target=f"todo:{todo.id}", rel="serves")
    ack = handler.link(
        id="caster_l2", target=f"todo:{todo.id}", rel="serves", mode="remove"
    )
    assert ack.body == "updated se caster_l2: -1 link"
    ref = handler.store.get_ref(kind="se", id="caster_l2")
    assert ref is not None
    assert handler.store.links_for(ref.id, direction="out", relation="serves") == []


def test_link_requires_target(handler: SeHandler) -> None:
    handler.put(id="caster_l3", text=_CASTER)
    with pytest.raises(BadInput):
        handler.link(id="caster_l3", rel="serves")


def test_link_unknown_design_not_found(handler: SeHandler) -> None:
    with pytest.raises(NotFound):
        handler.link(id="no_such_design", target="todo:1", rel="serves")


def test_link_parent_places_into_folder_and_unfiles(handler: SeHandler) -> None:
    handler.put(id="caster_l4", text=_CASTER)
    folder = handler.store.insert_ref(kind="folder", slug=None, title="cart designs")
    handler.link(id="caster_l4", target=f"folder:{folder.id}", rel="parent")
    ref = handler.store.get_ref(kind="se", id="caster_l4")
    assert ref is not None and ref.parent_id == folder.id
    handler.link(id="caster_l4", rel="parent", mode="remove")
    ref = handler.store.get_ref(kind="se", id="caster_l4")
    assert ref is not None and ref.parent_id is None


def test_links_view_empty_shows_add_hint(handler: SeHandler) -> None:
    handler.put(id="caster_l5", text=_CASTER)
    view = handler.get(id="caster_l5", view="links")
    assert "no links" in view.body and "related-to" in view.body


def test_listing_envelope_trims_float_noise() -> None:
    """gr345300: storage keeps repr precision (Å→m noise included); the
    listing shows 6 significant digits per field, both fields alike."""
    from precis_se.handler import _fmt_envelope

    assert (
        _fmt_envelope("cyl:r1.41053e-09h3.3329300000000004e-09")
        == "cyl:r1.41053e-09h3.33293e-09"
    )
    assert _fmt_envelope("cyl:r0.008h0.03") == "cyl:r0.008h0.03"
    assert _fmt_envelope("not-a-dsl-envelope") == "not-a-dsl-envelope"
