"""SeHandler — the ``se`` (structural envelope) kind.

An ``se`` design is a slug-addressed ref whose content is a **block tree**
(:mod:`precis_se.ops`/:mod:`precis_se.persist`) — nested building blocks
with cad-DSL spatial envelopes in **metres**, rough poses, read-time
template instancing, first-class linear/polar **arrays**, and the L2
invariant tier: joints (kinematic class × mechanism —
:mod:`precis_se.joints`), named measures with tolerance relations
(:mod:`precis_se.measures`), and loads; slice 4's interrogation ledger
(:mod:`precis_se.notes`) and design-freedom vocabulary (interval
measures, ``origin: user|proposed|generated``, relation ``scale``, the closed unit
registry — :mod:`precis_se.freedom`). Maps onto the verbs as of this
round (se slices 1-3 + 4's store half, me694842 "Ship
order"):

- ``put``    — create/replace a design from a JSON payload
  ``{description?, ops: [...]}`` (``id=`` the design slug). A re-put
  soft-retires the prior blocks and reinserts the new tree (the
  ``structure`` re-put shape). The store-aware ops (the atomic mode's
  ``bind_structure``/``unbind_structure``/``generate``, plus ``realize``)
  are intercepted before the pure ops table sees them —
  :func:`precis_se.atomic.apply.apply_ops_with_atomic`, the
  ``import_fragment`` precedent.
- ``edit``   — apply more ops (``ops=`` or ``text=`` JSON) to an existing
  design's live tree.
- ``get``    — list designs (no ``id``), a design's nested tree TOC
  (``id=slug``, the default view — siblings in connect order when
  any connect joins them, else alphabetical), one block's full record
  (``view='block'``, ``args={'block': ...}``), every block's ports with
  each port's connect peer (``view='ports'``), measures + stack-up (``view='measures'`` —
  :mod:`precis_se.measures`), the deterministic datum ranking and which
  measures hang off each datum (``view='datums'`` —
  :mod:`precis_se.datums`), every pocket's regions with their measure
  specs (``view='pockets'`` — :mod:`precis_se.pockets`), feasibility findings with the
  filled-fraction honesty header (``view='validate'`` —
  :mod:`precis_se.validate`), the signed envelope gap between two blocks
  (``view='clearance'``, ``args={'a': ..., 'b': ...}``, the cad kernel
  at metres — the nm clearance view's design, transferred; omit ``args``
  for an all-pairs digest over the design's CONNECTS, worst gap first),
  "does anything collide in ANY declared state" swept across the cross
  product of every state-carrying block's own states (``view='sweep'`` —
  blocktree slice 2's discrete-domain mirror of cad's continuous-joint
  sweep; :func:`precis_se.validate.envelope_overlaps` re-run per
  combination, combo count budget-bounded and never silently truncated),
  or the
  graph-tier DRC report (``view='drc'`` — :mod:`precis_se.drc`: joint
  contradictions, mechanism-implied demands, unresolvable relations,
  the declared-vs-derived axis-travel probe), the bought-item rollup
  (``view='bom'`` — :mod:`precis_se.bom`: quantities multiplied through
  the tree's array multiplicities, priced and massed from the
  ``component`` kind's own spec values), the "what do I order" report
  (``view='order'`` — :mod:`precis_se.order`: the instanced tree walked to
  purchasable leaves and bought-whole assemblies, merged with explicit BOM
  lines, plus a to-make table for the rest), the interrogation ledger with
  open questions first (``view='interview'`` — :mod:`precis_se.notes`),
  or the what-is-still-undecided report (``view='freedom'`` —
  :mod:`precis_se.freedom`, DRC's honest counterpart). The atomic mode
  adds two (:mod:`precis_se.atomic.render`): advisory L4 mechanics
  ceilings (``view='mechanics'``) and a deterministic paper query over the
  design's own vocabulary (``view='literature'``, optional
  ``args={'block': ...}``).
- ``delete`` — soft-retire a whole design.
- ``search`` — find designs by intent over each design's one
  ``card_combined`` chunk; ``search_hits`` opts into the cross-kind
  fan-out (``kind='*'``).

Ships live: the kind carries no per-plugin dark switch. An operator who
needs it off uses ``PRECIS_KINDS_DISABLED``, the one general control,
rather than a private per-kind switch. Direct construction (as in tests) is
unaffected by the flag; it only gates the registry.

See `me694842` for the full design. The agent-facing
skill lands last, after behavior exists (ship order step 7 — a skill
describing target state misdirects agents).

**Discrete block states** rent the shared design core
(:mod:`precis.design.states`, not an se-local table — the same mechanism
serves macro bistables and photoswitches/conformers, per that module's A9
hysteresis warning: a state-carrying block's state is not a function of its
parameter vector, so nothing here memoizes by configuration alone).
The op grammar and the transient ``args={'state': ...}`` read are skill
``precis-se-help``'s; the code seams are :func:`_materialize_states` (state
and transition rows are written once ``persist.save_tree`` has minted every
block's uid) and :func:`_apply_state_arg`. A port override applies only to a
port carrying a pose of its own. ``view='sweep'`` budget-bounds the cross
product of states, and :func:`precis.design.states.state_carrying_uids`
decides which blocks enter it. ``SeHandler.edit(turn=)`` stamps the
originating web chat turn onto the revision row; the apply policy by op class
is :mod:`precis_web.design_turn`'s.
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import re
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final, NamedTuple

import numpy as np
from numpy.typing import NDArray
from psycopg.types.json import Jsonb

from precis.blocktree.types import no_block_msg, parse_template_ref
from precis.cad import dsl as cad_dsl
from precis.cad import relate as cad_relate
from precis.cad.export import ExportError, needs_field_backend
from precis.cad.graph import Design as CadDesign
from precis.cad.vec import as_vec3 as cad_as_vec3
from precis.cad.vec import euler_rad_from_matrix as cad_euler_rad
from precis.cad.vec import pose as cad_pose
from precis.cad.vec import rotation as cad_rotation
from precis.design import history as design_history
from precis.design import scenarios as design_scenarios
from precis.design import states as design_states
from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound, Unsupported
from precis.format import render_agent_table
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response
from precis.store._mappers import SEMANTIC_DISTANCE_FLOOR
from precis.structure import inspectview
from precis.utils.embed_query import embed_query
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import (
    SearchHit,
    distance_as_similarity,
    scores_are_distances,
)
from precis.utils.text import slugify
from precis.utils.units import (
    Dimension,
    capture_used_units,
    format_quantity,
    format_quantity_column,
    format_vector,
    parse_prefunits,
    prefunits_scope,
    sticky_prefunits_scope,
)
from precis_se import bolt_group as se_bolt_group
from precis_se import bom as se_bom
from precis_se import contracts as se_contracts
from precis_se import datums as se_datums
from precis_se import drc as se_drc
from precis_se import dtree_hints as se_dtree_hints
from precis_se import fasten as se_fasten
from precis_se import finding_id as se_finding_id
from precis_se import freedom as se_freedom
from precis_se import fret, persist, simp_bridge, workspace_import
from precis_se import joints as se_joints
from precis_se import kinematics as se_kinematics
from precis_se import kinematics_drc as se_kinematics_drc
from precis_se import library as se_library
from precis_se import manufacture as se_manufacture
from precis_se import modes as se_modes
from precis_se import mold as se_mold
from precis_se import notes as se_notes
from precis_se import order as se_order
from precis_se import pick as se_pick
from precis_se import precedent as se_precedent
from precis_se import printgroup as se_printgroup
from precis_se import printing as se_printing
from precis_se import printscale as se_printscale
from precis_se import stability as se_stability
from precis_se import validate as se_validate
from precis_se.atomic import clearance as se_atomic_clearance
from precis_se.atomic import render as se_atomic_render
from precis_se.atomic import sites as se_atomic_sites
from precis_se.atomic import validate as se_atomic_validate
from precis_se.atomic.apply import PendingJob, apply_ops_with_atomic
from precis_se.chain import drc as se_chain_drc
from precis_se.chain import findings as se_chain_findings
from precis_se.chain import layout as se_chain_layout
from precis_se.chain import nucleic as se_nucleic
from precis_se.chain import occupancy as se_chain_occupancy
from precis_se.chain.pairing import (
    CROWDED,
    PAIRED,
    PARALLEL,
    SINGLE,
    UNPAIRED,
    derive_pairing,
    helix_indels,
    strand_length_nt,
    watson_crick,
)
from precis_se.chain.vocab import (
    HELIX_ROLE,
    SEGMENT_ROLE,
    STRAND_ROLE,
    ChainError,
    chain_role,
    group_domains,
)
from precis_se.flatpack import checks as se_flatpack_checks
from precis_se.identity import AmbiguousLabel, block_by_uid, resolve_block
from precis_se.measures import LEGACY_MEASURANDS, measurand_name
from precis_se.measures import stackup as se_stackup
from precis_se.ops import (
    PortSpec,
    SeBlock,
    SeTree,
    compose_world_pose,
    effective_chromophore,
    effective_dof,
    effective_envelope,
    effective_ports,
    resolve_template,
    template_names,
)
from precis_se.pocket_realize import PocketRealizeRequest
from precis_se.pockets import region_measures as se_region_measures
from precis_se.properties import COMPUTERS, is_checked
from precis_se.springs import solve_joint_springs
from precis_se.state_arg import merged_occupancy, resolve_state_arg

if TYPE_CHECKING:  # pragma: no cover - typing only
    from precis.store import Store

log = logging.getLogger(__name__)


def validate_findings(
    store: Store,
    tree: SeTree,
    ref_id: int,
    load_cases: list[se_stability.LoadCase] | None = None,
    deadline: float | None = None,
) -> list[Any]:
    """Every ``view='validate'`` finding (pure + store-aware + atomic),
    shared with ``view='drc'``'s validate digest, the put/edit reply digest
    and the ``/se/<slug>`` page so none disagree about what validate found.
    ``load_cases`` layers named cases onto the sign-aware completeness
    rule (the complementarity bridge; the stored ``objectives.force``
    field is always the implicit ``'declared'`` case). ``deadline`` (a
    ``time.monotonic()`` timestamp — :data:`precis_se.validate.
    VALIDATE_VIEW_BUDGET_S` bounds the whole view, gr529278) pre-empts
    each later stage once it has passed: the stage is reported as
    ``check_not_run`` ("not run: budget exceeded") rather than started."""

    def expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    findings = list(
        se_validate.validate(tree, load_cases=load_cases, deadline=deadline)
    )
    if expired():
        findings.append(se_validate.not_run_finding("port_override_unapplied"))
    else:
        findings.extend(
            se_validate.port_override_unapplied_findings(store, tree, ref_id)
        )
    if expired():
        findings.append(se_validate.not_run_finding("atomic checks (bound structures)"))
    else:
        bound_scenes, bound_full_scenes = se_atomic_render.hydrate_bound_scenes(
            store, tree
        )
        generated_records = se_atomic_render.bound_generated_records(store, tree)
        chain_records = se_atomic_render.bound_chain_records(store, tree)
        findings.extend(
            se_atomic_validate.validate_atomic(
                tree,
                bound_scenes=bound_scenes,
                bound_full_scenes=bound_full_scenes,
                generated_bound=frozenset(generated_records),
                generated_records=generated_records,
                chain_records=chain_records,
            )
        )
    return findings


def validate_digest(findings: list[Any]) -> tuple[str, str]:
    """(one-line digest, headline qualifier) — ``view='drc'``, the put/edit
    reply and the ``/se/<slug>`` page."""
    bad = [f for f in findings if f.severity in ("error", "warn")]
    if not bad:
        return "validate: clean", ""
    n_error = sum(1 for f in bad if f.severity == "error")
    n_warn = len(bad) - n_error
    # an error leads the digest even when a warning came first in findings
    # order (gr470909: the atom clash must not hide behind an envelope warn)
    first = next((f for f in bad if f.severity == "error"), bad[0])
    digest = (
        f"validate: {n_error} error(s), {n_warn} warning(s) — "
        f"first: {first.rule} {first.detail}; see view='validate'"
    )
    parts = []
    if n_error:
        parts.append(f"{n_error} error(s)")
    if n_warn:
        parts.append(f"{n_warn} warning(s)")
    return digest, "; validate has " + " and ".join(parts)


#: Sentinel for "the get wrapper did not prefetch the ref" — distinct
#: from ``None`` (prefetch ran and the design is absent, which must
#: raise the same ``NotFound`` a fresh lookup would).
_MISSING: Final = object()


class SeHandler(Handler):
    #: args= keys each verb reads out of ``args`` (gr475332); dispatch
    #: rejects any other key. ``get`` is the union of ``_VIEW_ARGS`` (a test
    #: pins that); ``put`` mirrors ``_PUT_PAYLOAD_KEYS``; ``edit`` reads only
    #: ``ops`` from its payload.
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "get": ArgsSpec(
            {
                "state",
                "name",
                "block",
                "target",
                "z_offset_A",
                "format",
                "a",
                "b",
                "walker",
                "shown_design_token",
                "cursor",
                "atom",
                "token",
                "fmt",
                "max_steps",
                "path",
                "previous",
                "scale",
                "load_cases",
                "bistable",
                "sweep",
                "pocket_gap_A",
                "face",
                "exposure_A",
                "lining",
                "cargo_A3",
                "against",
                "from",
                "kind",
                "bundle",
                "origin",
                "direction",
                "length",
                "fields",
                "step",
                "reach",
                "margin",
                "limit",
                "offset",
                "page",
                "page_size",
                "atoms",
                "frame",
                "touched",
                "charge",
                "multiplicity",
                "density",
                "inlet",
                "outlet",
                "dv",
                "n",
                "nx",
                "frames",
                "arg",
                "profile",
                "zplane",
                "seed",
                "seed_z",
                "alpha",
                "mu",
                "rho",
                "dp",
                "u0",
                "particle_d",
                "rho_p",
                "molecular_d",
                "mean_free_path",
                "prefunits",
                "recompute",
                # view='inspect' (precis.structure.inspectview.INSPECT_ARGS)
                "probe",
                "with",
                "axis",
                "normal",
                "pitch",
                "radius",
                "profile_samples",
                "events",
                "nominal",
                "ratio",
                "method",
                "grid",
                "radii",
            }
        ),
        "put": ArgsSpec({"description", "ops", "scenario", "prefunits"}),
        "edit": ArgsSpec({"ops", "prefunits"}),
    }

    #: ``edit(id=[...])`` repeats the same ops per id in one transaction
    #: (gr514482) — every write goes through the store, so atomic() covers it.
    edit_id_list: ClassVar[str] = "repeat"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="se",
        plugin_api=1,  # precis.protocol.PLUGIN_API this model is built for
        title="Structural envelope",
        description=(
            "A scale-agnostic structural/space-planner design (precis-se "
            "plugin — the one design kind from nano to macro): nested blocks with "
            "cad-DSL envelopes in METRES, poses, read-time template "
            "instancing, and first-class arrays. put/edit take typed ops "
            "(add_block/instance_block/array_block/set_pose/set_envelope/"
            "remove_block/add_port/remove_port/update_port/set_port_pose/connect/disconnect/"
            "set_joint/set_load/add_measure/set_measure/remove_measure/"
            "add_pocket/set_pocket/remove_pocket/"
            "add_ray/set_ray/remove_ray/observe_ray/"
            "set_mode/set_material/set_binding/add_bom/remove_bom/add_note/"
            "remove_note/formfind/declare_threading/remove_threading/"
            "declare_dof/clear_dof/bind_structure/unbind_structure/"
            "generate/realize/set_build_frame/clear_build_frame/"
            "set_chromophore/set_optical_link/set_optics/"
            "declare_states/declare_transitions/set_current_state/"
            "declare_helix/declare_strand/add_domain/unpair/remove_domain/"
            "fill_complement/clear_chain/layout_chain/import_trace); "
            "import_workspace(workspace=, run={relpath:text} OR "
            "staged=<sha256>, files?=, dry_run?=, "
            "target?='design'|'fork') — edit-only, the sole op "
            "of its call — imports a workspace run's out/ tree into the "
            "design (precis-workspace-help); workspace_upload_link(ttl_s?=) "
            "mints the single-use POST URL whose answer feeds 'staged'; "
            "declare_helix block= n_units= (bp) + lattice='honeycomb'|"
            "'square' row= col= OR path={'waypoints':[[x,y,z],…]} declares "
            "the block to BE a helix (nucleic='DNA'|'RNA', phase0=, "
            "min_bend_radius=, min_gap= — lengths need units); "
            "import_trace name= source=<PDB/mmCIF text or structure:<slug>> chain?= "
            "start?=/end?= step?='per-residue'|'per-ss-segment' tube_radius?= "
            "imports a protein C-alpha trace as helix block(s) + their tube; "
            "declare_strand block= sequence?= declares a strand, and "
            "add_domain strand= helix= start= end= forward= "
            "loop_before_nt?= geometry?= routes it (pairing is DERIVED from "
            "co-occupancy, never declared); fill_complement strand?= writes "
            "a strand's sequence as its partners' complement; layout_chain block?= "
            "max_seg_len?= materialises a helix's tube as <helix>.s<k> "
            "children; "
            "declare_states block= states=[{'name','envelope'?,"
            "'port_pose_overrides'?,'descr'?}] declares a block's discrete "
            "states (a bistable's {loaded,bonded} or a photoswitch's "
            "{trans,cis}) — port_pose_overrides={port: {'direction'?:"
            "[x,y,z], 'pose'?:[dx,dy,dz], 'rot'?:[rx,ry,rz]}} overrides "
            "that port in the state: direction outright, pose/rot as a "
            "rigid DELTA in the block frame (applied only to a port that "
            "carries a pose of its own); add_port/set_port_pose "
            'pose="[x y z] mm" rot="[rx ry rz] deg" place the port itself '
            "in the block's local frame (rot needs pose); "
            "declare_transitions block= transitions=[{'from_state',"
            "'to_state','driver_kind','driver_ref'?,'params'?}] adds "
            "DIRECTED stimulus-labelled edges (driver_kind: light|"
            "reaction|redox|ph|thermal|mechanical); set_current_state "
            "block= state= PERSISTENTLY poses a block into one of its "
            "declared states. "
            "get lists designs or renders one (view='tree'|'block'|'report'|'catalogue'|'surface_deviation'|"
            "'ports'|'connects'|'topology'|'chain'|'measures'|'revisions'|'datums'|'pockets'|'validate'|"
            "'clearance'|'sweep'|'stations'|'pick'|'surface'|"
            "'drc'|'bom'|'interview'|'freedom'|'stability'|'mechanics'|"
            "'literature'|'fret'|'print'|'fab'; block takes "
            '"block": "<block>"; surface_deviation takes block and uses a matching exact '
            "generated target receipt when target is omitted (legacy data unavailable). "
            "Explicit target.features overrides it, with optional rigid z_offset_A; "
            'stored local Å atoms, no fitting/generation; clearance takes "a": "<a>", "b": "<b>" '
            "and runs the cad kernel's signed-distance gap between two "
            "blocks' posed envelopes, or omit args for an all-pairs "
            "clearance digest over the design's CONNECTS, worst gap "
            "first; view='tree'|'block'|'clearance' additionally take "
            '"state": {"<block>": "<state name>"} — a TRANSIENT '
            "pose override for this read only, never written back (use "
            "set_current_state to persist a pose); view='sweep' takes no "
            "args and checks EVERY combination of every state-carrying "
            "block's declared states at once — does anything collide in "
            "any declared state, reusing the same overlap check as "
            "view='validate', reported per combination, with a hard combo "
            "count budget it names rather than silently truncates); "
            "delete soft-retires; "
            "search finds "
            "by intent, or, with wants=, ranks every library block against "
            "a per-attribute wishlist (never a strict filter — "
            "wants={'stimulus':'light','bistable':True,'joining':'CuAAC'}, "
            "each value a target|[lo,hi]|{'target'?,'min'?,'max'?,'tol'?,"
            "'weight'?}; q= then narrows the candidate designs instead of "
            "filtering). connect wires two 'block.port' endpoints; a "
            "joint= is {'class': rigid|revolute|prismatic|cylindrical|"
            "screw|planar|ball|compliant|captive|axial, 'axis'?, 'mechanism'?: "
            "snap|screw|press|clamp|key|magnet|bearing|bond|integral|fuse|"
            "adhesive|rivet|pin|cable|tensioner|spring, "
            "'params'?}. 'axial' is a pin-ended member whose params "
            "capacity pair decides tie/strut/rod (tension_capacity/"
            "compression_capacity N, free_length m, rate N/m, preload N "
            "tension-positive). Spring connects take params.spring with kind "
            "(compression/extension on axial, torsion on revolute, flexure "
            "on prismatic or revolute), stiffness, preload (default zero) "
            "and travel [min,max] relative to the authored pose. "
            "See view='joints' for units. view='stability' runs Maxwell/Calladine "
            "over the axial members (rigid / mechanism / "
            "prestress-stabilized, self-stress state reported), a "
            "taut/slack load-path section from the active-set "
            "complementarity solve, and, when "
            "any member declares a preload, checks the declared preloads "
            "against the self-stress space (implied forces on the rest "
            "completed and vetted). Load cases are a view-layer "
            'argument: "load_cases": [{"name": "<name>", "loads": {"<block>": ["<x>", "<y>", "<z>"]}}]'
            " adds named cases on top of the "
            "implicit 'declared' case the stored objectives.force field "
            "makes — accepted on view='stability'|'drc'|'validate' (the "
            "sign-aware completeness findings name member and case), and "
            '"bistable": {"member": "a.port—b.port", "trans": "<m>", "cis": "<m>"}'
            " on view='stability' probes whether a "
            "photoswitch member's two free lengths are two stable "
            "equilibria of one structure. The "
            "formfind op solves force-density form-finding over those "
            "members (anchors = objectives.fixed; q_tie/q_strut/q_rod "
            "role defaults +1/-1/+1, per-member q=[{'a','b','q'}] "
            "overrides) and writes the equilibrium poses back stamped "
            "origin='proposed' — by default only already-proposed poses "
            "move; move=[...]|'all' authorizes more. "
            "Loads (set_load): force/torque 3-vectors (N, N·m), duty, "
            "cycles, on blocks or connects; fixed=true|['x','y','z'...] "
            "on a block grounds its translations (stability supports). "
            "Measures (add_measure; "
            "unit m default | count | ratio | deg, or measurand=<taxon "
            "measurand> for any property — charge, contact angle, field; "
            "add_pocket names a set of region selectors (patch:/ring:/"
            "sites:/atoms:) — see precis-se-regions-help) carry tolerance "
            "RELATIONS between named measures ({'source':"
            "'block.measure','scale':<×, default 1>,'offset','tol'} + "
            "hard/soft/gauge); prefer declaring an acceptable SET over "
            "forcing a point: min=/max= declare an interval ('bore ≥ "
            "4mm'), and origin= (user|proposed, also on set_envelope/"
            "set_pose) records whose choice a number is — a proposer "
            "revises its own, treats the user's as contract. "
            "view='measures' shows the stack-up evaluation; "
            "view='freedom' lists what is still undecided and by whom. "
            "add_note keeps the design interview durable (kind=question|"
            "answer|decision|principles, re= links a response to its question, "
            "about= anchors blocks/measures); view='interview' renders "
            "it, open questions first. "
            "view='validate' leads with filled-fraction honesty and "
            "warns on undeclared envelope interpenetration; view='drc' "
            "runs the graph tier (joint contradictions, "
            "mechanism-implied demands, unresolvable relations, "
            "declared-vs-derived axis-travel probe). Envelopes reuse the "
            "cad mini-DSL (e.g. 'cyl:r0.02h0.01' = a 2 cm-radius disc) — "
            "every field beyond a block's name is optional (suggestive "
            "by contract; an empty design reads as unfilled, not done). "
            "A thing BOUGHT is never a block: add_bom hangs a "
            "component/part on a block (block=) or a connect (a=/b=) with "
            "a per-occurrence qty, and view='bom' rolls it up through the "
            "array multiplicities with cost/mass from the component kind. "
            "set_mode assigns how a block gets made ('purchase' and "
            "'atomic' today; fdm/laser/stock-cut/cnc-2.5ax/sla are "
            "recordable intent until their implementers ship); "
            "set_binding points a "
            "block's realization at a cad|structure|component|part "
            "row — a mode and a binding that contradict each other are a "
            "view='drc' finding, never a rejected write. "
            "realize block= mode= mints a block's first implementation: a "
            "stored cad design seeded from its effective envelope (its own "
            "local frame, identity pose), bound (kind='cad') and moded — "
            "deterministic, no LLM guessing; refused on an already-bound "
            "block (unbind first) or an envelope-less one (set_envelope "
            "first); an array/template member realizes through its "
            "template. It never mints fasteners — which hardware to buy "
            "is a design decision. realize strategy='simp' volfrac= "
            "load_at= fixed_at= [pitch= build_dir= round=|open=|close= "
            "max_iter= min_member=] instead enqueues an se_simp job: a SIMP topology "
            "solve over the block's envelope (its objectives.force/fixed "
            "as loads/supports, placed at a face token x+..z- or a posed "
            "port), bound back as a cad design rooted at a field leaf, "
            "build_dir pinned; re-realize mints a sibling cad design, "
            "never overwrites (advisory tier — see precis-se-print-help). "
            "view='print' is the fdm implementer: omit args for one "
            "section per fdm block (mode, realized/unrealized, proposed/"
            'pinned build frame + score, findings); "block": "<block>" '
            "for one block's full orientation-candidate table; "
            "args={'block':...,'fmt':'stl'|'3mf'[,'path':...]} writes the "
            "file in the build frame (manifold3d required). "
            "set_build_frame block= down=[x,y,z] pins a block's print "
            "orientation (view='print' still searches every read and "
            "reports how much worse the pin scores); clear_build_frame "
            "block= removes the pin. set_mode block= mode='fdm/<m>' "
            "intent='model' makes an ancestor block a PRINT GROUP "
            "(members = the blocks below it; no schema): one build frame "
            "scored on the union of the members, one 3MF with an object "
            "per member in world pose, every purchase member printed as "
            "a catalog stand-in (no_stand_in finding when nothing gives "
            "one); a SIMP member pins the group frame (search skipped, "
            "said so); view='fab' collapses the group to one row; "
            "intent='manufacture' is refused, not built yet. "
            "view='fab' is the design's whole "
            "fabrication plan — one row per implementation-bearing block "
            "(any source: purchase/fdm/atomic/unimplemented), qty "
            "through the array multiplicities, status and the handle "
            "that fetches the thing. "
            "ATOMIC MODE (the merged nm kind): a block whose realization "
            "is chemistry binds a structure design and states its L2 "
            "explicitly — declare_threading a through b (a macrocycle on "
            "an axle), declare_dof block= kind=rotational|translational "
            "axis_ports=[p,q] (two of the block's own ports), add_port "
            "expected_element=/expected_hybridization= for the atom a "
            "stub will attach to, and connect kind='bond'|'interaction' "
            "(a bond needs both ports to afford the role — 'covalent' by "
            "default, or objectives={'role':...}); view='topology' shows "
            "the threading pairs and declared dof together. "
            "bind_structure block= design= ports={port: atom} maps a "
            "block's ports onto atoms of a real structure design, gated "
            "by each port's expected_element (unbind_structure clears "
            "it); generate runs a parametric block factory "
            "(generator='cnt'|'fullerene'|'cone'|'cyclodextrin', "
            "params={...}, name=<new block>) — deterministic geometry, no "
            "LLM guessing: it mints and binds the structure design "
            "itself. view='mechanics' renders advisory (never-gating) L4 "
            "ceilings: min-cut tensile between bond-connected blocks, "
            "Euler buckling for tube-shaped generated blocks, harmonic "
            "strain energy vs VSEPR ideal angles — defect-free continuum "
            "estimates, never validate findings. view='literature' builds "
            "a deterministic (no-LLM) paper-search query from a block's "
            "desc/use/name + connect objective vocabulary (or the whole "
            "design's, with no block named) and runs it against the paper "
            "corpus. view='surface' args={'block':...,'charge'?,"
            "'multiplicity'?,'format'?:'json'} paints a bound molecule's "
            "vdW surface with GFN2 point-charge ESP, H-bond and polarity "
            "classes (computed on read; precis-se-regions-help). "
            "The LLM traverses a block tree, never atoms "
            "directly. "
            "OPTICAL DOMAIN (FRET, precis_se.fret): set_chromophore "
            "block= label= dipole=[x,y,z] (block frame) quantum_yield= "
            "lifetime_s= emission=/absorption=[[wavelength_nm,value],...] "
            "attaches a donor/acceptor card to a block (clear=true "
            "removes it); set_optical_link a= b= min_efficiency= "
            "(0,1) [channel=] [reason=] declares an existing connect's "
            "required transfer efficiency (null clears it) — both "
            "endpoints need a chromophore first; set_optics "
            "medium_index= [excitation_nm=] declares the design's "
            "optical context (clear=true removes it; undeclared falls "
            "back to a stated default). view='fret' solves every "
            "chromophore block as a donor against every other at once "
            "(the competing-acceptor branching ratios share one "
            "denominator — never a per-pair number), checks each "
            "declared link's realised efficiency against its "
            "min_efficiency, and flags orientation-nulled/too-close/"
            "negligible declared links plus undeclared crosstalk. "
            "array_block patterns a template block N times "
            "(linear={'count','pitch','axis'} in metres, or "
            "polar={'count','radius','axis'}, axis default +z) — the "
            "block tree stays canonical, members are derived. The "
            "se_propose job, realization and manufacturing modes land in "
            "later slices. The LLM traverses a block tree, never raw "
            "geometry. link records typed relations from the design "
            "(target='kind:identifier', rel= default related-to; "
            "rel='parent' places it into a folder) and view='links' "
            "shows the graph both directions — e.g. link a design to "
            "the quest it serves (rel='serves') or to its sibling "
            "variant."
        ),
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        placement="artifact",
        corpus_role="none",
        # The compute lane: realize(strategy='simp') parents its se_simp job
        # on the se design (the artifact owns its derived build step, the
        # same posture as pcb's place/route jobs).
        can_own_jobs=True,
        views=(
            "completion",
            "completion_digest",
            "tree",
            "block",
            "surface_deviation",
            "report",
            "catalogue",
            "ports",
            "connects",
            "topology",
            "chain",
            "export",
            "cut",
            "measures",
            "revisions",
            "branches",
            "diff",
            "provenance",
            "contracts",
            "datums",
            "pockets",
            "ray",
            "rays",
            "inspect",
            "validate",
            "clearance",
            "sites",
            "sweep",
            "stations",
            "pick",
            "surface",
            "flow",
            "drc",
            "kinematics",
            "bom",
            "order",
            "fasten",
            "interview",
            "freedom",
            "stability",
            "mechanics",
            "literature",
            "fret",
            "print",
            "fab",
            "assembly_check",
            "trace",
            "parameterize",
            "joints",
            "fit",
            "ops",
            "links",
            "suggest_checks",
        ),
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("se: store required")
        self.hub = hub
        self.store = hub.store
        self.embedder = hub.embedder

    def _apply(
        self,
        tree: SeTree,
        ops: list[dict[str, Any]],
        *,
        slug: str,
        pending_jobs: list[PendingJob],
        flatpack_params: list[dict[str, Any]],
    ) -> str | None:
        """Walk one ``put``/``edit``'s ops list. Delegates to
        :func:`~precis_se.atomic.apply.apply_ops_with_atomic` rather than
        calling :func:`~precis_se.ops.apply_ops` directly: the store-aware
        ops (the atomic mode's ``bind_structure``/``unbind_structure``/
        ``generate``, plus ``realize``) are intercepted before the pure
        table ever sees them, and ``add_block``'s deferred ``dof``
        axis-port check runs once the whole list has been walked (that
        function's docstring for both). ``realize(strategy='simp')``
        requests land in ``pending_jobs`` for :meth:`_enqueue_simp` once
        the tree is saved. Returns the store-aware ops' echo, or
        ``None``."""
        return apply_ops_with_atomic(
            self.store,
            tree,
            ops,
            design_slug=slug,
            pending_jobs=pending_jobs,
            flatpack_params=flatpack_params,
        )

    def _run_pending(self, ref: Any, tree: SeTree, requests: list[PendingJob]) -> str:
        """After the tree is saved: enqueue one ``se_simp`` job per
        validated ``realize(strategy='simp')`` (never inline — a solve is
        minutes; :mod:`precis_se.simp_bridge`'s docstring), and for each
        ``realize(strategy='manufacture')`` either fuse inline
        (``request.sync`` — small group, no SIMP member;
        :func:`precis_se.manufacture.run_manufacture` takes the per-ref
        lock itself) or enqueue an ``se_manufacture`` job. Idempotent per
        (design, block, inputs): the idem key is the bridge's own
        ``inputs_sha`` (request + envelope + objectives + pose + effective
        ports — or, for a group, every member), so a re-submit of the same
        problem collapses onto the in-flight job, while a changed load, a
        moved port or a finished job mints a fresh one (a finished run's
        re-realize is the sibling the spec asks for)."""
        bodies: list[str] = []
        for req in requests:
            if isinstance(req, se_manufacture.ManufactureRequest):
                bodies.append(self._run_manufacture(ref, tree, req))
                continue
            if isinstance(req, PocketRealizeRequest):
                bodies.append(self._enqueue_pocket_realize(ref, req))
                continue
            # The SAME hash the job re-checks before binding
            # (simp_bridge.inputs_sha: envelope, objectives, pose, effective
            # ports incl. a load_at/fixed_at port's pose) — one function, so
            # the dedupe key and the staleness check can never drift.
            digest = (simp_bridge.inputs_sha(tree, req) or "gone")[:16]
            params: dict[str, Any] = {
                "se_ref_id": int(ref.id),
                "slug": str(ref.slug),
                **req.to_params(),
            }
            try:
                job_resp = self.hub.sibling("job").put(
                    job_type=simp_bridge.JOB_TYPE,
                    executor="job_inproc",
                    parent_id=int(ref.id),
                    params=params,
                    idem_key=f"{simp_bridge.JOB_TYPE}:{ref.id}:{req.block}:{digest}",
                )
            except Exception as exc:
                # The tree tx has already committed: a failed enqueue must
                # not turn a saved edit into a raised call. Say so, loudly,
                # and let the caller re-run the realize op alone.
                log.warning(
                    "se_simp: enqueue failed for %s.%s: %s", ref.slug, req.block, exc
                )
                bodies.append(
                    f"## se_simp — {req.block} NOT queued\n"
                    f"simp solve NOT queued for {req.block!r}: {exc} — the tree "
                    "edits in this call were saved; re-run "
                    f"realize(block={req.block!r}, strategy='simp', ...) on its own"
                )
                continue
            bodies.append(
                f"## se_simp — {req.block} enqueued\n{job_resp.body}\n\n"
                f"Next: {render_verb('get', 'se', id=str(ref.slug), view='print', block=req.block)}"
                f" once the job lands "
                "(the block reads unrealized until then)."
            )
        return "\n\n".join(bodies)

    def _enqueue_pocket_realize(self, ref: Any, req: PocketRealizeRequest) -> str:
        """Mint the ``se_pocket_realize`` job a ``PocketRealizeRequest``
        prepared — the ``pocket_realize`` op's no-tblite path (Q13,
        gr519389). Post-commit like ``se_simp``: the job reloads the
        tree this call saved, so minting here — not inside the op —
        means ``load_tree`` sees the pocket this call may have added.
        A failed enqueue does NOT raise: the tree edits already
        committed, and the caller can re-run the op alone."""
        params: dict[str, Any] = {
            "se_ref_id": int(ref.id),
            "slug": str(ref.slug),
            "wall": req.wall,
            "pocket": req.pocket,
            "candidates": list(req.candidates),
            "target_node": req.target_node,
        }
        if req.cap is not None:
            params["cap"] = req.cap
        if req.dft is not None:
            params["dft"] = req.dft
        try:
            job_resp = self.hub.sibling("job").put(
                job_type="se_pocket_realize",
                executor="ssh_node",
                parent_id=int(ref.id),
                params=params,
                idem_key=f"se_pocket_realize:{ref.id}:{req.digest}",
            )
        except Exception as exc:
            log.warning(
                "se_pocket_realize: enqueue failed for %s.%s: %s",
                ref.slug,
                req.wall,
                exc,
            )
            return (
                f"## pocket_realize — {req.wall} NOT queued\n"
                f"relax job NOT queued for pocket {req.pocket!r} on "
                f"{req.wall!r}: {exc} — the tree edits in this call were "
                "saved; re-run pocket_realize on its own"
            )
        return (
            f"## pocket_realize — {req.wall} enqueued\n{job_resp.body}\n\n"
            f"Next: {render_verb('get', 'job', id=job_resp.ref_id)} once the job "
            "lands — its job_summary chunk carries the ranking "
            "pocket_realize echoes inline, its job_result chunk the "
            "full JSON (the card caps it; view='result' returns all)."
        )

    def _run_manufacture(
        self, ref: Any, tree: SeTree, req: se_manufacture.ManufactureRequest
    ) -> str:
        """One ``realize(strategy='manufacture')``: inline when the op
        said so, else an ``se_manufacture`` job (:meth:`_run_pending`)."""
        slug = str(ref.slug)
        nxt = (
            f"Next: {render_verb('get', 'se', id=slug, view='print', block=req.block)}"
            f" — frame, objects, gaps, cavity "
            "pause heights; add 'fmt': '3mf' to export."
        )
        if req.sync:
            try:
                outcome = se_manufacture.run_manufacture(self.store, int(ref.id), req)
            except se_manufacture.ManufactureError as exc:
                # The tree edits are saved; only the fuse failed — say so.
                return (
                    f"## se_manufacture — {req.block} NOT fused\n{exc}\n\n"
                    "The tree edits in this call were saved; fix the cause and "
                    f"re-run realize(block={req.block!r}, strategy='manufacture', ...)"
                )
            return f"## se_manufacture — {req.block} fused\n{outcome.echo}\n\n{nxt}"
        digest = (se_manufacture.inputs_sha(tree, req) or "gone")[:16]
        params: dict[str, Any] = {
            "se_ref_id": int(ref.id),
            "slug": slug,
            **req.to_params(),
        }
        try:
            job_resp = self.hub.sibling("job").put(
                job_type=se_manufacture.JOB_TYPE,
                executor="job_inproc",
                parent_id=int(ref.id),
                params=params,
                idem_key=f"{se_manufacture.JOB_TYPE}:{ref.id}:{req.block}:{digest}",
            )
        except Exception as exc:
            log.warning(
                "se_manufacture: enqueue failed for %s.%s: %s", slug, req.block, exc
            )
            return (
                f"## se_manufacture — {req.block} NOT queued\n"
                f"fuse NOT queued for {req.block!r}: {exc} — the tree edits in this "
                "call were saved; re-run "
                f"realize(block={req.block!r}, strategy='manufacture', ...) on its own"
            )
        return (
            f"## se_manufacture — {req.block} enqueued\n{job_resp.body}\n\n{nxt} "
            "(once the job lands; the root keeps its previous binding until then)"
        )

    def _foreign_resolver(self) -> Callable[[str], SeTree | None]:
        """One cross-design ``template`` resolver
        (:attr:`~precis.blocktree.types.Tree.foreign`, docs/backlog/
        blocktree-library-build-plan.md slice 1) for ONE put/edit/get call,
        so the same foreign design read from many ports, blocks or
        cycle-check hops within that call costs one fetch, not one per hop.

        The tree ``load_tree`` hands back already carries a resolver of its
        own; this one replaces it for the handler's own trees purely to
        widen the cache's scope from "this tree" to "this call" — a ``put``
        builds its tree from nothing (no load to inherit a resolver from),
        and ``edit`` runs the cycle check over a tree plus whatever
        foreign designs it reaches."""
        return persist.foreign_resolver(self.store)

    def bound_structures(self, design: str) -> dict[str, str]:
        """``{block name: structure slug}`` for every ordinary block of
        ``design`` bound to a ``structure`` — how a draft view figure
        resolves ``source='se:<design>'`` + ``block`` (core reaches se only
        through ``Hub.sibling``). Instances are skipped: they never own a
        binding (bind via the template). Raises ``NotFound`` for an unknown
        design."""
        ref = self.store.get_ref(kind="se", id=str(design).strip())
        if ref is None:
            raise persist.design_not_found(self.store, design)
        tree = persist.load_tree(self.store, ref.id)
        return {
            name: str(n.bound)
            for name, n in tree.blocks.items()
            if n.template is None and n.bound_kind == "structure" and n.bound
        }

    # ── put ──────────────────────────────────────────────────────────
    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        args: dict[str, Any] | None = None,
        ops: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        used: dict[Dimension, str | None] = {}
        with capture_used_units(used):
            return self._put_impl(
                id=id,
                text=text,
                title=title,
                args=args,
                ops=ops,
                tags=tags,
                untags=untags,
                **_kw,
            )

    def _put_impl(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        args: dict[str, Any] | None = None,
        ops: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        if id is None or not str(id).strip():
            # gr503029: like the other kinds, a title-driven put derives
            # its slug — but never silently OVERWRITES the design that
            # slug names (put is a full replace; pass id= deliberately
            # when the address is known).
            if title is not None and str(title).strip():
                slug = slugify(str(title).strip(), max_len=64)
                if not slug:
                    raise BadInput(
                        'create {"path": "se/put"} cannot derive a slug: title= has no '
                        "alphanumeric characters",
                        next='create {"path": "se/put", "id": "<slug>", "title": "<title>"} with '
                        "an explicit design slug",
                    )
                if self.store.get_ref(kind="se", id=slug) is not None:
                    raise BadInput(
                        f'create {{"path": "se/put"}}: the slug {slug!r} derived from '
                        f"title={title!r} already names a design — put is a "
                        "full replace, so deriving it here is a clobber",
                        next=f"{render_verb('put', 'se', id=slug)} deliberately, "
                        "or change title=",
                    )
                id = slug
            else:
                raise BadInput(
                    'create {"path": "se/put"} requires id= (the design slug) or '
                    "title= (the slug is derived from it)",
                    next='create {"path": "se/put", "id": "caster1", "text": "{\\"ops\\":[{\\"op\\":\\"add_block\\",\\"name\\":\\"fork\\",\\"envelope\\":\\"box:w0.04d0.02h0.08\\"}]}"}'
                    " — or "
                    'create {"path": "se/put", "title": "Caster 1", "text": "..."}',
                )
        slug = str(id).strip()
        payload = _payload(text, args)
        _vet_put_payload(payload)
        if ops is None:
            ops = payload.get("ops") or []
        if not isinstance(ops, list):
            raise BadInput(
                'create {"path": "se/put"} \'ops\' must be a list of typed ops'
            )
        door_hit = next(
            (
                str(o.get("op"))
                for o in ops
                if isinstance(o, dict)
                and o.get("op") in workspace_import.WORKSPACE_DOOR_OPS
            ),
            None,
        )
        if door_hit is not None:
            raise BadInput(
                f'{door_hit} is an op of create {{"path": "se/edit"}} — put builds a '
                "fresh tree and the workspace door ops need an existing "
                "design ref",
                next='create {"path": "se/put", "id": "<id>"} the design first, then '
                'create {"path": "se/edit", "id": "<id>", "ops": [{"op": "import_workspace", "workspace": "<slug>", "run": {}}]}',
            )
        description = str(payload.get("description") or "").strip()
        scenario_id = _vet_scenario(self.store, payload.get("scenario"))
        # ``prefunits`` is the sticky display preference: stored verbatim
        # (canonical {dimension: symbol}) into refs.meta, and bound for
        # THIS call's own render — put is a full replace, so an absent key
        # drops a prior sticky pref just like ``description`` does.
        call_pref = parse_prefunits(payload.get("prefunits"), arg_name="prefunits")
        existing = self.store.get_ref(kind="se", id=slug)
        if not ops and existing is not None:
            _refuse_empty_replace(self.store, existing, slug)
        tree = SeTree()
        # own_slug is known from id= before the ref row even exists — needed
        # for a foreign design's template to recognise a hop back into THIS
        # design (cross-design cycle detection, ops._find_instance_cycle).
        tree.own_slug = slug
        tree.foreign = self._foreign_resolver()
        pending_jobs: list[PendingJob] = []
        flatpack_params: list[dict[str, Any]] = []
        echo = self._apply(
            tree,
            ops,
            slug=slug,
            pending_jobs=pending_jobs,
            flatpack_params=flatpack_params,
        )
        ttl = (title or slug).strip() or slug
        meta: dict[str, Any] = {"description": description}
        # The flatpack params home (build 3): a put that ran the op writes
        # the new params; a put that didn't keeps the existing record —
        # a replace doesn't mint panels, but the sheet job regenerates
        # from these params either way.
        if flatpack_params:
            meta["flatpack"] = flatpack_params[-1]
        elif existing is not None and (existing.meta or {}).get("flatpack"):
            meta["flatpack"] = existing.meta["flatpack"]
        if call_pref:
            meta["prefunits"] = dict(call_pref)
        # A replace is a whole-tree write: serialize it against every other
        # load->mutate->save of this design (persist.tree_mutation — an edit,
        # or the se_simp job binding its result). A brand-new slug has no
        # ref to lock on yet and nothing stored to race with.
        lock = (
            self.store.tx()
            if existing is None
            else persist.tree_mutation(self.store, existing.id)
        )
        envelopes_before: dict[int, tuple[str, str | None]] = {}
        with lock as conn:
            if existing is None:
                ref = self.store.insert_ref(
                    kind="se", slug=slug, title=ttl, meta=meta, conn=conn
                )
                created = True
            else:
                ref = existing
                # A replace keeps a block's uid by label (persist._assign_uids),
                # so the stored tree is the before-picture its tightenings
                # are measured against.
                envelopes_before = _envelope_marks(
                    persist.load_tree(self.store, ref.id, conn=conn)
                )
                conn.execute(
                    "UPDATE refs SET title = %s, meta = %s WHERE ref_id = %s",
                    (ttl, Jsonb(meta), ref.id),
                )
                created = False
            persist.save_tree(
                self.store,
                ref_id=ref.id,
                tree=tree,
                card_text=_card_text(ttl, description, tree),
                conn=conn,
            )
            # Every block now carries the uid it was saved under — the
            # shared design-core tables' write only becomes possible here.
            _materialize_states(self.store, ref.id, tree, conn=conn, set_by="se.put")
            tightened = _mint_tightenings(
                self.store, ref.id, envelopes_before, tree, conn=conn, set_by="se.put"
            )
            _record_revision(self.store, ref.id, ops=ops, conn=conn)
            if scenario_id is not None:
                # Same transaction as the tree: a design and the production
                # context that decides which physics runs on it are one
                # fact. An ABSENT key leaves the existing choice standing —
                # put replaces the block tree, and the scenario is not part
                # of it (design-state-core.md item 3: a design references
                # one scenario).
                design_scenarios.set_design_scenario(
                    self.store, ref.id, scenario_id, set_by="se.put", conn=conn
                )
            tag_counts: tuple[int, int] | None = None
            if tags or untags:
                # D3 shortcut, the same door the tag verb uses — inside
                # the design's own write transaction so a bad tag rolls
                # the whole put back (gr495400: tag support for se).
                from precis.utils.link_tag_ops import apply_tag_ops

                tag_counts = apply_tag_ops(
                    self.store, "se", ref.id, tags=tags, untags=untags, conn=conn
                )
        # After the tx, not inside it: the projection is derived, and a
        # link-sync hiccup must not roll back a saved design (cad's sync
        # sits outside its write for the same reason).
        persist.sync_realized_by(self.store, ref.id, tree)
        verb = "created" if created else "replaced"
        with prefunits_scope(call_pref), sticky_prefunits_scope(call_pref):
            body = f"# se design '{slug}' {verb}\n\n" + _render_tree(
                tree, ttl, description
            )
            if echo:
                body += f"\n\n{echo}"
            tightening = _tightening_echo(tightened)
            if tightening:
                body += f"\n\n{tightening}"
            if pending_jobs:
                body += "\n\n" + self._run_pending(ref, tree, pending_jobs)
            body += "\n\n" + self._reply_digest(tree, ref.id)
        if tag_counts is not None:
            body += f"\n\ntags: +{tag_counts[0]}, -{tag_counts[1]}"
        return Response(body=body)

    # ── edit ─────────────────────────────────────────────────────────
    def edit(
        self,
        *,
        id: str | int | None = None,
        ops: list[dict[str, Any]] | None = None,
        text: str | None = None,
        args: dict[str, Any] | None = None,
        turn: str | None = None,
        **_kw: Any,
    ) -> Response:
        used: dict[Dimension, str | None] = {}
        with capture_used_units(used):
            return self._edit_impl(
                id=id, ops=ops, text=text, args=args, turn=turn, **_kw
            )

    def _edit_impl(
        self,
        *,
        id: str | int | None = None,
        ops: list[dict[str, Any]] | None = None,
        text: str | None = None,
        args: dict[str, Any] | None = None,
        turn: str | None = None,
        **_kw: Any,
    ) -> Response:
        """``turn`` is the workbench chat turn this edit came from
        (``<conv-slug>~<block ordinal>``, :mod:`precis_web.design_turn`),
        stamped onto the revision row; ``None`` for every other caller."""
        if id is None or not str(id).strip():
            raise BadInput('create {"path": "se/edit"} requires id= (the design slug)')
        # ``ops=`` given directly still honours a payload's ``prefunits``
        # key; an absent text/args parses as the empty payload.
        payload = _payload(text, args) if ops is None or text or args else {}
        call_pref = parse_prefunits(payload.get("prefunits"), arg_name="prefunits")
        op_list = ops
        if op_list is None:
            op_list = payload.get("ops", payload if isinstance(payload, list) else [])
        ref = self.store.get_ref(kind="se", id=str(id).strip())
        if ref is None:
            nxt = (
                f"{render_verb('put', 'se', id=str(id).strip())} first — "
                "the workspace door ops need an existing design"
                if any(
                    isinstance(o, dict)
                    and o.get("op") in workspace_import.WORKSPACE_DOOR_OPS
                    for o in op_list or []
                )
                else None
            )
            raise persist.design_not_found(self.store, str(id).strip(), next=nxt)
        if not op_list and "prefunits" not in payload:
            raise BadInput(
                'create {"path": "se/edit"} requires ops=',
                next=f"{render_verb('edit', 'se', id=str(ref.slug), ops=[{'op': 'add_block', 'name': 'hub', 'parent': 'fork'}])}",
            )
        # The workspace door ops are whole-run doors, not tree ops —
        # intercepted here like the design-history ops, BEFORE
        # ``tree_mutation`` (and before the dry_run-join check: the op's
        # own ``dry_run`` key means "show me, write nothing").
        door_op = next(
            (
                o
                for o in op_list
                if isinstance(o, dict)
                and o.get("op") in workspace_import.WORKSPACE_DOOR_OPS
            ),
            None,
        )
        if door_op is not None:
            door_name = str(door_op.get("op"))
            if len(op_list) != 1:
                raise BadInput(
                    f"{door_name} must be the only op in its edit call",
                    next=f"{
                        render_verb(
                            'edit',
                            'se',
                            id=str(ref.slug),
                            ops=[
                                {
                                    'op': 'import_workspace',
                                    'workspace': '<slug>',
                                    'run': {'manifest.json': '<manifest.json>'},
                                }
                            ],
                        )
                    }",
                )
            if "prefunits" in payload:
                raise BadInput(
                    f"prefunits cannot ride a {door_name} op — it "
                    "returns before the meta write; send the prefunits "
                    "change as a separate edit"
                )
            if door_name == "workspace_upload_link":
                return Response(
                    body=workspace_import.workspace_upload_link_op(
                        self.store, design=str(ref.slug), op=door_op
                    )
                )
            return Response(
                body=workspace_import.import_workspace_op(
                    self.store, design=str(ref.slug), op=door_op
                )
            )
        # Sticky ``meta.prefunits``: an edit carrying ``prefunits`` rewrites
        # the map wholesale (replace, not merge — predictable like put's
        # description), inside the same transaction as the ops.
        sticky_pref = call_pref if "prefunits" in payload else _meta_prefunits(ref.meta)
        description = str((ref.meta or {}).get("description") or "").strip()
        ttl = ref.title or str(ref.slug)
        if "prefunits" in payload and any(
            isinstance(o, dict) and (o.get("op") in _HISTORY_OPS or o.get("dry_run"))
            for o in op_list
        ):
            raise BadInput(
                "prefunits cannot ride an op list containing a design-history op "
                f"({', '.join(_HISTORY_OPS)}) or a dry_run — those return before "
                "the meta write; send the prefunits change as a separate edit"
            )
        history_op = next(
            (
                str(o["op"])
                for o in op_list
                if isinstance(o, dict) and o.get("op") in _HISTORY_OPS
            ),
            None,
        )
        if history_op is not None:
            if len(op_list) != 1:
                raise BadInput(
                    f"{history_op} must be the only op in its edit call",
                    next=f"{render_verb('edit', 'se', id=str(ref.slug), ops=[{'op': history_op}])}",
                )
            if history_op == "restore_revision":
                return self._restore_revision(ref, op_list, turn=turn)
            if history_op == "restore":
                return self._restore_label(ref, op_list, turn=turn)
            if history_op == "checkpoint":
                return self._checkpoint(ref, op_list[0])
            return self._pin(ref, op_list[0])
        if any(isinstance(o, dict) and o.get("dry_run") for o in op_list):
            return self._join_dry_run(ref, op_list)
        pending_jobs: list[PendingJob] = []
        flatpack_params: list[dict[str, Any]] = []
        # load -> apply -> save under the design's per-ref lock
        # (persist.tree_mutation's invariant): the retire-all/reinsert-all
        # save would otherwise silently drop a concurrent edit or the
        # se_simp job's bind, whichever committed first. A failing op
        # raises before anything is written and the tx rolls back.
        with persist.tree_mutation(self.store, ref.id) as conn:
            tree = persist.load_tree(self.store, ref.id)
            tree.own_slug = str(ref.slug)
            tree.foreign = self._foreign_resolver()
            if "prefunits" in payload:
                # jsonb || merges top-level keys, so a concurrent write to a
                # *different* meta key (version, description) survives —
                # re-reading ref.meta here and rewriting the whole dict
                # would clobber it.
                conn.execute(
                    "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
                    (Jsonb({"prefunits": dict(call_pref)}), ref.id),
                )
            tightened: list[int] = []
            if op_list:
                envelopes_before = _envelope_marks(tree)
                echo = self._apply(
                    tree,
                    op_list,
                    slug=str(ref.slug),
                    pending_jobs=pending_jobs,
                    flatpack_params=flatpack_params,
                )
                if flatpack_params:
                    # meta['flatpack'] is a top-level merge, not a replace —
                    # the rest of the meta (description, …) is untouched.
                    conn.execute(
                        "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
                        (Jsonb({"flatpack": flatpack_params[-1]}), ref.id),
                    )
                persist.save_tree(
                    self.store,
                    ref_id=ref.id,
                    tree=tree,
                    card_text=_card_text(ttl, description, tree),
                    conn=conn,
                )
                # Same reasoning as put: block_uid only exists once save_tree
                # has run, so the shared design-core write lands in the same
                # transaction right after it, never before.
                _materialize_states(
                    self.store, ref.id, tree, conn=conn, set_by="se.edit"
                )
                tightened = _mint_tightenings(
                    self.store,
                    ref.id,
                    envelopes_before,
                    tree,
                    conn=conn,
                    set_by="se.edit",
                )
                _record_revision(self.store, ref.id, ops=op_list, turn=turn, conn=conn)
            else:
                # A prefunits-only edit: nothing about the tree changed, so
                # no save and no empty revision row.
                echo = None
        persist.sync_realized_by(self.store, ref.id, tree)
        with sticky_prefunits_scope(sticky_pref), prefunits_scope(call_pref):
            body = f"# se design '{ref.slug}' edited\n\n" + _render_tree(
                tree, ttl, description
            )
            if echo:
                body += f"\n\n{echo}"
            tightening = _tightening_echo(tightened)
            if tightening:
                body += f"\n\n{tightening}"
            if pending_jobs:
                body += "\n\n" + self._run_pending(ref, tree, pending_jobs)
            body += "\n\n" + self._reply_digest(tree, ref.id)
        try:
            leaf_rows = se_dtree_hints.leaf_hint_rows(self.store, op_list)
        except Exception as exc:
            # the edit already landed — a hint-path fault must not turn
            # the ack into a raised call (:meth:`_reply_digest` posture).
            log.warning("se: leaf hints failed for %s: %s", ref.id, exc)
            leaf_rows = []
        if leaf_rows:
            body += render_next_section(leaf_rows)
        return Response(body=body)

    def _join_dry_run(self, ref: Any, op_list: list[dict[str, Any]]) -> Response:
        """``{"op": "join", ..., "dry_run": true}`` — resolve, compose and
        report a join, write nothing: no lock, no ``save_tree``, no
        revision row, no structure mint, no catalogue seeding. The sections
        are the very renderers ``view='report'`` and ``view='catalogue'``
        use, fed the record a real join would have stored."""
        op = op_list[0]
        if len(op_list) != 1 or op.get("op") != "join":
            raise BadInput(
                "dry_run is a flag on a single join op, alone in its edit call "
                "(it writes nothing, so it cannot ride with ops that do)",
                next=f"{render_verb('edit', 'se', id=str(ref.slug), ops=[{'op': 'join', 'name': 'x', 'a': 'p.out', 'b': 'q.in', 'dry_run': True}])}",
            )
        from precis_se.atomic.catalogue import DbCatalogueStore
        from precis_se.atomic.join import prepare_join

        tree = persist.load_tree(self.store, ref.id)
        tree.own_slug = str(ref.slug)
        tree.foreign = self._foreign_resolver()
        echo, pending = prepare_join(self.store, tree, op, str(ref.slug))
        assert pending is not None  # a join always yields a record
        rec = pending.generated
        withheld = _withheld_edge_store(DbCatalogueStore(self.store).measured("edge"))
        lines = [
            f"# se design '{ref.slug}' join dry run — nothing written",
            echo,
            "",
            "# Build report (as view='report' would show it once minted)",
            f"## block '{pending.block_name}'",
            f"structure: {pending.struct_slug}",
            f"generator: {rec.get('generator', '?')}",
            *_stored_report_lines(rec),
            "",
            "# Catalogue resolution (as view='catalogue' would show it)",
            *_catalogue_join_lines(
                pending.block_name, pending.struct_slug, rec, withheld
            ),
        ]
        return Response(body="\n".join(lines))

    def _restore_revision(
        self, ref: Any, op_list: list[dict[str, Any]], *, turn: str | None
    ) -> Response:
        """``restore_revision`` — put the design back to checkpoint ``rev-N``
        through the normal edit save path, so the restore is itself a new
        revision (history stays append-only; nothing is rewound)."""
        rev_raw = op_list[0].get("rev")
        if isinstance(rev_raw, bool) or not isinstance(rev_raw, int):
            raise BadInput(
                "restore_revision requires an integer 'rev'",
                next=f"{render_verb('get', 'se', id=str(ref.slug), view='revisions')}",
            )

        def missing(conn: Any) -> NotFound:
            revs = design_history.list_revisions(self.store, ref.id, conn=conn)
            have = (
                f"available revisions: {revs[0].rev}..{revs[-1].rev}"
                if revs
                else "this design has no recorded revisions"
            )
            return NotFound(
                f"se design {str(ref.slug)!r} has no revision {rev_raw}; {have}"
            )

        return self._restore_checkpoint(
            ref, f"rev-{rev_raw}", f"rev {rev_raw}", op_list, turn=turn, missing=missing
        )

    def _restore_label(
        self, ref: Any, op_list: list[dict[str, Any]], *, turn: str | None
    ) -> Response:
        """``restore`` — the named-checkpoint twin of ``restore_revision``
        (design-state-core.md item 5's ``checkpoint``/``restore`` pair)."""
        label = _checkpoint_label(op_list[0], ref.slug)

        def missing(conn: Any) -> NotFound:
            named = [
                c.label
                for c in design_history.list_checkpoints(self.store, ref.id, conn=conn)
                if not c.label.startswith(_REV_LABEL_PREFIX)
            ]
            have = (
                "checkpoints: " + ", ".join(sorted(named))
                if named
                else "this design has no named checkpoints"
            )
            return NotFound(
                f"se design {str(ref.slug)!r} has no checkpoint {label!r}; {have}"
            )

        return self._restore_checkpoint(
            ref, label, f"checkpoint {label!r}", op_list, turn=turn, missing=missing
        )

    def _restore_checkpoint(
        self,
        ref: Any,
        label: str,
        shown: str,
        op_list: list[dict[str, Any]],
        *,
        turn: str | None,
        missing: Callable[[Any], NotFound],
    ) -> Response:
        """Put the design back to the snapshot under ``label`` through the
        normal save path; the restore records itself as a new revision."""
        description = str((ref.meta or {}).get("description") or "").strip()
        ttl = ref.title or str(ref.slug)
        with persist.tree_mutation(self.store, ref.id) as conn:
            ckpt = design_history.load_checkpoint(self.store, ref.id, label, conn=conn)
            if ckpt is None:
                raise missing(conn)
            envelopes_before = _envelope_marks(
                persist.load_tree(self.store, ref.id, conn=conn)
            )
            tree = persist.tree_from_json(ckpt.payload, store=self.store)
            tree.own_slug = str(ref.slug)
            tree.foreign = self._foreign_resolver()
            persist.save_tree(
                self.store,
                ref_id=ref.id,
                tree=tree,
                card_text=_card_text(ttl, description, tree),
                conn=conn,
            )
            _materialize_states(self.store, ref.id, tree, conn=conn, set_by="se.edit")
            # A restore can put back an envelope tighter than the live one,
            # so it is scored by the same rule as any other save.
            tightened = _mint_tightenings(
                self.store, ref.id, envelopes_before, tree, conn=conn, set_by="se.edit"
            )
            new_rev = _record_revision(
                self.store, ref.id, ops=op_list, turn=turn, conn=conn
            )
        persist.sync_realized_by(self.store, ref.id, tree)
        tightening = _tightening_echo(tightened)
        return Response(
            body=(
                f"# se design '{ref.slug}' restored to {shown} "
                f"(recorded as rev {new_rev})\n\n"
            )
            + _render_tree(tree, ttl, description)
            + (f"\n\n{tightening}" if tightening else "")
        )

    def _checkpoint(self, ref: Any, op: dict[str, Any]) -> Response:
        """``checkpoint`` — snapshot the live tree under a caller-chosen
        label (spec §5.3 ``checkpoint(design, label)``). Writes no revision:
        the tree did not change. A second checkpoint under the same label
        replaces the first."""
        label = _checkpoint_label(op, ref.slug)
        reason = _opt_text(op.get("reason"))
        snapshot = persist.load_tree(self.store, ref.id)
        headline = self._headline(snapshot, ref.id)
        ckpt = design_history.save_checkpoint(
            self.store,
            ref.id,
            label=label,
            payload=persist.tree_to_json(snapshot),
            headline=headline,
            reason=reason,
            set_by="se.edit",
        )
        slug = str(ref.slug)
        return Response(
            body=(
                f"# se design '{slug}' checkpoint {label!r} saved\n\n"
                f"envelope revision {ckpt.envelope_revision} · "
                f"{_headline_text(headline)}\n\n"
                f"restore: {render_verb('edit', 'se', id=slug, ops=[{'op': 'restore', 'label': label}])}"
            )
        )

    def _headline(self, tree: SeTree, ref_id: int) -> dict[str, Any]:
        """A design's headline numbers (spec §5.6: mass, worst utilisation,
        cost) as se can state them today: block count, validate error and
        warning counts, and BOM ``mass``/``unit_cost`` totals ONLY when every
        bought item is priced/massed. A partial total is left out rather
        than shown — absent is unknown, never zero. Worst utilisation is
        absent for the same reason: se computes no per-block utilisation
        yet."""
        findings = self._validate_findings(tree, ref_id)
        out: dict[str, Any] = {
            "blocks": len(tree.blocks),
            "validate_errors": sum(1 for f in findings if f.severity == "error"),
            "validate_warnings": sum(1 for f in findings if f.severity == "warn"),
        }
        totals = self._bom_totals(tree)
        if totals is not None:
            cost, cost_covered, mass, mass_covered, n = totals
            if cost_covered == n:
                out["unit_cost"] = cost
            if mass_covered == n:
                out["mass"] = mass
        return out

    def _pin(self, ref: Any, op: dict[str, Any]) -> Response:
        """``pin`` — a branch, never an overwrite (spec §5.6): copy the live
        design into a new slug (block uids preserved, so the two diff
        block-by-block), apply the op's own ``ops`` to the COPY only, and
        answer with a :class:`~precis.design.history.BranchResult` — the
        branch's headline against its parent's. The parent is untouched,
        so a pin is always reversible: both designs stay live."""
        parent_slug = str(ref.slug)
        new_slug = str(op.get("as") or "").strip()
        if not new_slug:
            raise BadInput(
                "pin needs 'as' (the branch design's slug)",
                next=f"{render_verb('edit', 'se', id=parent_slug, ops=[{'op': 'pin', 'as': f'{parent_slug}-b1', 'reason': 'why', 'ops': []}])}",
            )
        reason = _opt_text(op.get("reason"))
        if reason is None:
            raise BadInput(
                "pin needs a one-line 'reason' — it is the branch's whole "
                "browsing surface (view='branches')"
            )
        branch_ops = op.get("ops") or []
        if not isinstance(branch_ops, list) or not all(
            isinstance(o, dict) for o in branch_ops
        ):
            raise BadInput("pin's 'ops' must be a list of typed ops for the branch")
        if any(o.get("op") in _HISTORY_OPS for o in branch_ops):
            raise BadInput("pin's 'ops' cannot carry another design-history op")
        door_hit = next(
            (
                str(o.get("op"))
                for o in branch_ops
                if o.get("op") in workspace_import.WORKSPACE_DOOR_OPS
            ),
            None,
        )
        if door_hit is not None:
            raise BadInput(
                f"pin's 'ops' cannot carry a {door_hit} op — run it "
                "on the branch design after the pin lands"
            )
        if self.store.get_ref(kind="se", id=new_slug) is not None:
            raise BadInput(
                f"se design {new_slug!r} already exists — a pin never overwrites; "
                "choose a new 'as' slug"
            )
        parent_tree = persist.load_tree(self.store, ref.id)
        parent_headline = self._headline(parent_tree, ref.id)
        tree = persist.tree_from_json(
            persist.tree_to_json(parent_tree), store=self.store
        )
        tree.own_slug = new_slug
        tree.foreign = self._foreign_resolver()
        envelopes_before = _envelope_marks(tree)
        pending_jobs: list[PendingJob] = []
        flatpack_params: list[dict[str, Any]] = []
        echo = None
        if branch_ops:
            echo = self._apply(
                tree,
                branch_ops,
                slug=new_slug,
                pending_jobs=pending_jobs,
                flatpack_params=flatpack_params,
            )
        meta = {
            k: v
            for k, v in (ref.meta or {}).items()
            if k in ("description", "prefunits", "flatpack")
        }
        if flatpack_params:
            meta["flatpack"] = flatpack_params[-1]
        description = str(meta.get("description") or "").strip()
        title = str(op.get("title") or "").strip() or new_slug
        parent_branch = design_history.get_branch(self.store, ref.id)
        parent_branch_id = parent_branch.id if parent_branch else None
        with self.store.tx() as conn:
            new_ref = self.store.insert_ref(
                kind="se", slug=new_slug, title=title, meta=meta, conn=conn
            )
            persist.save_tree(
                self.store,
                ref_id=new_ref.id,
                tree=tree,
                card_text=_card_text(title, description, tree),
                conn=conn,
            )
            # Core rows (scenario, exemptions, revision log, states) follow
            # the uids the save just carried over.
            design_history.copy_core_rows(self.store, ref.id, new_ref.id, conn=conn)
            _materialize_states(
                self.store, new_ref.id, tree, conn=conn, set_by="se.pin"
            )
            tightened = _mint_tightenings(
                self.store,
                new_ref.id,
                envelopes_before,
                tree,
                conn=conn,
                set_by="se.pin",
            )
            _record_revision(self.store, new_ref.id, ops=[op], conn=conn)
            design_history.record_branch(
                self.store,
                new_ref.id,
                reason=reason,
                parent_ref_id=ref.id,
                parent_branch_id=parent_branch_id,
                set_by="se.pin",
                conn=conn,
            )
        persist.sync_realized_by(self.store, new_ref.id, tree)
        # The headline needs the committed branch (validate reads over the
        # store's own connections), so the ledger row is completed after.
        branch = design_history.record_branch(
            self.store,
            new_ref.id,
            reason=reason,
            parent_ref_id=ref.id,
            parent_branch_id=parent_branch_id,
            headline=self._headline(tree, new_ref.id),
            set_by="se.pin",
        )
        result = design_history.branch_result(
            branch,
            parent_headline=parent_headline,
            infeasible=self._what_broke(parent_tree, ref.id, tree, new_ref.id),
        )
        body = _render_branch_result(result, parent_slug, new_slug, parent_headline)
        if echo:
            body += f"\n\n{echo}"
        tightening = _tightening_echo(tightened)
        if tightening:
            body += f"\n\n{tightening}"
        if pending_jobs:
            body += "\n\n" + self._run_pending(new_ref, tree, pending_jobs)
        return Response(body=body)

    def _what_broke(
        self, parent: SeTree, parent_id: int, branch: SeTree, branch_id: int
    ) -> dict[str, Any] | None:
        """BranchResult's ``infeasible``: the first validate ERROR the
        branch has that its parent did not (by rule + subject), as
        ``{what_broke, which_constraint}``; ``None`` when the pin introduced
        no new error. An error the parent already carried is not something
        the pin broke."""
        before = {
            (f.rule, f.subject)
            for f in self._validate_findings(parent, parent_id)
            if f.severity == "error"
        }
        for f in self._validate_findings(branch, branch_id):
            if f.severity == "error" and (f.rule, f.subject) not in before:
                return {
                    "what_broke": f"{f.subject}: {f.detail}",
                    "which_constraint": f.rule,
                }
        return None

    def _render_branches(self, ref: Any) -> str:
        """``view='branches'`` — one line per branch (spec §5.6: no tree
        browser). Shows where this design came from, when it is a branch,
        and every branch pinned off it."""
        slug = str(ref.slug)
        lines = [f"# se design '{slug}' branches", ""]
        mine = design_history.get_branch(self.store, ref.id)
        if mine is not None:
            parent_slug = (
                self._slug_of(mine.parent_ref_id)
                if mine.parent_ref_id is not None
                else "?"
            )
            lines += [
                f"branch of {parent_slug!r} (branch #{mine.id}, envelope revision "
                f"{mine.envelope_revision}): {mine.reason}",
                "",
            ]
        children = design_history.list_branches(self.store, parent_ref_id=ref.id)
        if not children:
            lines.append(
                "no branches pinned off this design — "
                f"{render_verb('edit', 'se', id=slug, ops=[{'op': 'pin', 'as': '<slug>', 'reason': '...', 'ops': []}])}"
            )
            return "\n".join(lines)
        lines.append(f"{len(children)} branch(es):")
        for b in children:
            lines.append(
                f"- {self._slug_of(b.ref_id)!r} (#{b.id}): {b.reason} · "
                f"{_headline_text(b.headline)}"
            )
        return "\n".join(lines)

    def _render_diff(self, ref: Any, args: dict[str, Any] | None) -> str:
        """``view='diff'``, ``args={'against': '<slug>'}`` — spec §5.6's
        ``diff_branches``: per-block deltas between two se designs, joined
        on block uid. A pin preserves uids, so a branch lines up with its
        parent block-by-block and a relabel reads as a relabel, not as one
        removal plus one addition."""
        other_slug = str((args or {}).get("against") or "").strip()
        slug = str(ref.slug)
        if not other_slug:
            raise BadInput(
                'view=\'diff\' needs "against": "<other se design>"',
                next=f"{render_verb('get', 'se', id=slug, view='diff', against='<parent or branch slug>')}",
            )
        other = self.store.get_ref(kind="se", id=other_slug)
        if other is None:
            raise persist.design_not_found(self.store, other_slug)
        mine = _blocks_by_uid(persist.load_tree(self.store, ref.id))
        theirs = _blocks_by_uid(persist.load_tree(self.store, other.id))
        lines = [f"# se diff '{other_slug}' → '{slug}' (joined on block uid)", ""]
        changed = 0
        for uid in sorted(set(mine) | set(theirs)):
            a, b = theirs.get(uid), mine.get(uid)
            if a is None and b is not None:
                lines.append(f"+ #{uid} {b['name']!r} added")
            elif b is None and a is not None:
                lines.append(f"- #{uid} {a['name']!r} removed")
            elif a is not None and b is not None and a != b:
                deltas = [
                    f"{k}: {_short(a.get(k))} -> {_short(b.get(k))}"
                    for k in sorted(set(a) | set(b))
                    if a.get(k) != b.get(k)
                ]
                lines.append(f"~ #{uid} {b['name']!r}: " + "; ".join(deltas))
            else:
                continue
            changed += 1
        if not changed:
            lines.append("no block differs")
        shared = len(set(mine) & set(theirs))
        lines += ["", f"{changed} block(s) differ; {shared} uid(s) shared"]
        return "\n".join(lines)

    def _render_provenance(self, ref: Any, args: dict[str, Any] | None) -> str:
        """``view='provenance'`` — every stored number's provenance claim
        (design-state-core.md item 4): block facets and measures, one row
        each. ``args={'margin': true}`` narrows to the **margin audit**
        (entries carrying ``margin_origin``). A number with no row made no
        claim — absent is unknown, never a default."""
        margin_only = bool((args or {}).get("margin"))
        rows = persist.provenance_rows(
            self.store, ref_id=ref.id, margin_only=margin_only
        )
        slug = str(ref.slug)
        title = "margin audit" if margin_only else "provenance"
        if not rows:
            what = (
                "no number carries a margin_origin"
                if margin_only
                else "no number carries a provenance claim yet (solvers stamp "
                "theirs; ops take provenance=)"
            )
            return f"# se design '{slug}' {title}\n\n{what}"
        lines = [
            f"# se design '{slug}' {title} ({len(rows)})",
            "",
            "| block | param | source | fidelity | solver | margin_origin | "
            "assumptions |",
            "|---|---|---|---|---|---|---|",
        ]
        for r in rows:
            e = r["entry"]
            lines.append(
                f"| {r['block']} | {r['param']} | {e.get('source', '?')} | "
                f"{e.get('fidelity') or '—'} | {e.get('solver_id') or '—'} | "
                f"{e.get('margin_origin') or '—'} | "
                f"{'; '.join(e.get('assumptions') or []) or '—'} |"
            )
        return "\n".join(lines)

    def _render_contracts(self, tree: SeTree, ref: Any) -> str:
        """``view='contracts'`` — every connect's six-component contract
        (``?`` = unknown, never zero) with each component's provenance
        source, then the insertion cones and whether one assembly
        direction satisfies them all (:mod:`precis_se.contracts`)."""
        slug = str(ref.slug)
        lines = [f"# se design '{slug}' contracts", ""]
        declared = [c for c in tree.connects if c.contract is not None]
        bare = len(tree.connects) - len(declared)
        if declared:
            head = " | ".join(se_contracts.COMPONENTS)
            lines += [
                f"| connect | {head} | provenance |",
                "|---|" + "---|" * len(se_contracts.COMPONENTS) + "---|",
            ]
            for c in declared:
                loads = (c.contract or {}).get("loads") or {}
                claims = (c.contract or {}).get("provenance") or {}
                cells = " | ".join(
                    f"{loads[k]:g}" if k in loads else "?"
                    for k in se_contracts.COMPONENTS
                )
                sources = ", ".join(
                    f"{k} {claims[k].get('source', '?')}"
                    for k in se_contracts.COMPONENTS
                    if k in claims
                )
                lines.append(
                    f"| {c.a_block}.{c.a_port}—{c.b_block}.{c.b_port} | {cells} | "
                    f"{sources or '—'} |"
                )
            lines.append("")
        lines.append(
            f"{len(declared)} connect(s) with a contract, {bare} without "
            "(forces N, moments N·m, design frame; ? = unknown)"
        )
        cones = [
            (name, node) for name, node in sorted(tree.blocks.items()) if node.insertion
        ]
        lines += ["", "## insertion cones", ""]
        if not cones:
            lines.append(
                "none declared — set_insertion(block=, direction=, half_angle=)"
            )
            return "\n".join(lines)
        world: list[tuple[list[float], float]] = []
        for name, node in cones:
            ins = node.insertion or {}
            d = cad_pose(cad_as_vec3(node.pose), cad_as_vec3(node.rot)).apply_dir(
                cad_as_vec3(ins["direction"])
            )
            axis = [float(v) for v in d]
            world.append((axis, float(ins["half_angle_rad"])))
            lines.append(
                f"- {name}: axis [{', '.join(f'{v:.3g}' for v in axis)}] ± "
                f"{math.degrees(float(ins['half_angle_rad'])):.3g}°"
            )
        common = se_contracts.common_direction(world)
        lines.append("")
        lines.append(
            "one assembly direction fits all: ["
            + ", ".join(f"{v:.3g}" for v in common)
            + "]"
            if common is not None
            else "NO single assembly direction fits every cone "
            "(validate: insertion_cones_disjoint)"
        )
        return "\n".join(lines)

    def _slug_of(self, ref_id: int) -> str:
        """An se design's slug by ref id (``ref <id>`` when it is gone)."""
        with self.store.pool.connection() as c:
            row = c.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'cite_key' "
                "ORDER BY created_at, id_value LIMIT 1",
                (ref_id,),
            ).fetchone()
        return str(row[0]) if row is not None else f"ref {ref_id}"

    def _render_revisions(self, ref: Any) -> str:
        revs = design_history.list_revisions(self.store, ref.id)
        if not revs:
            return (
                f"# se design '{ref.slug}' revisions\n\n"
                "no recorded revisions (saved before the ledger existed)"
            )
        ckpts = {c.id: c for c in design_history.list_checkpoints(self.store, ref.id)}
        lines = [
            f"# se design '{ref.slug}' revisions ({len(revs)})",
            "",
            "| rev | time (UTC) | ops | blocks |",
            "|---|---|---|---|",
        ]
        for r in revs:
            when = (
                r.created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
                if r.created_at
                else "?"
            )
            names = ", ".join(
                str(o.get("op", "?")) for o in r.ops if isinstance(o, dict)
            )
            ck = ckpts.get(r.checkpoint_id) if r.checkpoint_id is not None else None
            blocks = (ck.headline or {}).get("blocks", "?") if ck else "?"
            lines.append(f"| {r.rev} | {when} | {names or '—'} | {blocks} |")
        lines += [
            "",
            f"restore: {render_verb('edit', 'se', id=str(ref.slug), ops=[{'op': 'restore_revision', 'rev': '<N>'}])}",
        ]
        named = [c for c in ckpts.values() if not c.label.startswith(_REV_LABEL_PREFIX)]
        if named:
            lines += ["", f"## named checkpoints ({len(named)})", ""]
            for c in named:  # newest first, as list_checkpoints orders them
                why = f" — {c.reason}" if c.reason else ""
                lines.append(
                    f"- {c.label!r}: envelope revision {c.envelope_revision} · "
                    f"{_headline_text(c.headline)}{why}"
                )
            lines += [
                "",
                f"restore one: {render_verb('edit', 'se', id=str(ref.slug), ops=[{'op': 'restore', 'label': '<label>'}])}",
            ]
        return "\n".join(lines)

    # ── get ──────────────────────────────────────────────────────────
    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Thin display-preference shell: binds the respond-in-kind
        recorder, the sticky ``meta.prefunits`` and per-call
        ``args.prefunits`` scopes for the whole get
        (:mod:`precis.utils.units`). The ref fetch doubles as the sticky
        read and is handed to ``_get_impl`` so the get does one
        ``get_ref``, not two."""
        used: dict[Dimension, str | None] = {}
        call_pref = parse_prefunits(
            (args or {}).get("prefunits"), arg_name="args.prefunits"
        )
        meta_pref: dict[Dimension, str] = {}
        ref: Any = _MISSING
        if (
            isinstance(id, (str, int))
            and str(id).strip() not in ("", "/")
            and (view or "").strip().lower() not in ("completion", "completion_digest")
        ):
            ref = self.store.get_ref(kind="se", id=str(id).strip())
            if ref is not None:
                meta_pref = _meta_prefunits(ref.meta)
        with (
            capture_used_units(used),
            sticky_prefunits_scope(meta_pref),
            prefunits_scope(call_pref),
        ):
            return self._get_impl(
                id=id, view=view, args=args, _prefetched_ref=ref, **_kw
            )

    def _get_impl(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        args: dict[str, Any] | None = None,
        _prefetched_ref: Any = _MISSING,
        **_kw: Any,
    ) -> Response:
        if id is None or (isinstance(id, str) and id.strip() in ("", "/")):
            if (view or "").strip().lower() == "joints":
                # The joint vocabulary is design-independent — it serves
                # without an id so a script/skill author can reach it
                # before any design exists (gr518167).
                return Response(body=se_joints.render_vocabulary())
            if (view or "").strip().lower() in ("completion", "completion_digest"):
                raise BadInput("completion requires a specific SE design id")
            if (view or "").strip().lower() == "surface_deviation":
                raise BadInput(
                    "surface_deviation requires a specific SE design id",
                    next='get {"path": "se/get", "id": "<design>", "view": "surface_deviation", "block": "<bound-block-or-#uid>", "target": {"features": []}, "z_offset_A": 0}'
                    "; features=[] explicitly authors a flat sheet; "
                    "supply your authored feature profiles for a shaped target",
                )
            return self._render_list()
        completion_view = (view or "").strip().lower()
        completion_read = completion_view in ("completion", "completion_digest")
        if _prefetched_ref is not _MISSING:
            ref = _prefetched_ref
        else:
            ref = self.store.get_ref(
                kind="se",
                id=id if completion_read and isinstance(id, int) else str(id).strip(),
            )
        if ref is None:
            raise persist.design_not_found(self.store, str(id).strip())
        if completion_view in ("completion", "completion_digest"):
            from precis_se.completion import read_se_completion

            try:
                body = read_se_completion(
                    self.store,
                    ref.id,
                    args or {},
                    digest=completion_view == "completion_digest",
                )
            except (ValueError, TypeError) as exc:
                raise BadInput(str(exc)) from exc
            if body is None:
                raise NotFound(f"se design {id!r} no longer exists")
            return Response(body=body, ref_id=ref.id)
        tree = persist.load_tree(self.store, ref.id)
        tree.own_slug = str(ref.slug)
        tree.foreign = self._foreign_resolver()
        v = (view or "").strip().lower()
        _vet_view_args(v, args)
        state_map = _state_arg_map(self.store, ref.id, tree, args)
        if state_map:
            _apply_state_arg(tree, state_map)
        if v in ("", "tree"):
            description = str((ref.meta or {}).get("description") or "").strip()
            tag_line = ""
            ref_tags = self.store.tags_for(ref.id)
            if ref_tags:
                tag_line = "\ntags: " + " ".join(str(t) for t in ref_tags)
            return Response(
                body=_render_tree(
                    tree,
                    ref.title or str(ref.slug),
                    description,
                    bound_summaries=se_atomic_render.bound_structure_summaries(
                        self.store, tree
                    ),
                    relax_states=se_atomic_render.bound_relax_states(self.store, tree),
                )
                + tag_line
            )
        if v in ("block", "surface_deviation"):
            # gr503026: 'block' is the canonical selector (every sibling
            # view names it that); 'name' stays accepted as a deprecated
            # alias and appends a hint to the rendered body.
            name = (args or {}).get("block")
            alias = (args or {}).get("name")
            if (
                name is not None
                and alias is not None
                and str(name).strip() != str(alias).strip()
            ):
                raise BadInput(
                    f"{render_verb('get', 'se', view=v)}: args 'block' and 'name' "
                    f"disagree ({str(name).strip()!r} vs "
                    f"{str(alias).strip()!r}) — 'block' is canonical; "
                    "'name' is the deprecated alias"
                )
            sel = name if name is not None else alias
            if not sel or not str(sel).strip():
                raise BadInput(
                    f'{render_verb("get", "se", view=v)} requires "block": "<block>"'
                )
            block_name = str(sel).strip()
            deprecated_hint = (
                '\n\n⚠ "name": "<name>" is a deprecated alias on this '
                'view — use "block": "<block>"'
                if alias is not None
                else ""
            )
            # A label OR a uid ('#41') — :mod:`precis_se.identity`, the
            # agent-facing half of the uid cutover.
            try:
                node = resolve_block(tree, block_name)
            except AmbiguousLabel as exc:
                raise BadInput(str(exc)) from exc
            if node is None:
                raise NotFound(no_block_msg(tree, block_name))
            if v == "surface_deviation":
                from precis_se.atomic.surface_deviation import render_surface_deviation

                return Response(
                    body=render_surface_deviation(
                        self.store, node, args or {}, design_slug=str(ref.slug)
                    )
                    + deprecated_hint
                )
            return Response(
                body=_render_block(tree, node, self.store, ref.id) + deprecated_hint
            )
        if v == "report":
            return Response(body=_render_report(self.store, tree, args))
        if v == "catalogue":
            return Response(body=_render_catalogue(self.store, tree, args))
        if v == "ports":
            return Response(body=_render_ports(tree))
        if v == "connects":
            return Response(body=_render_connects(tree))
        if v == "topology":
            return Response(body=_render_topology(tree))
        if v == "chain":
            return Response(body=_render_chain(tree))
        if v == "export":
            from precis_se.chain.export import render_export

            def _load_structure(slug: str) -> tuple[Any, dict[str, Any]] | None:
                src = self.store.get_ref(kind="structure", id=slug)
                if src is None:
                    return None
                scene, _handles = self.store.structure_load(src.id)
                return scene, dict(src.meta or {})

            return Response(
                body=render_export(
                    tree,
                    (args or {}).get("format"),
                    design=str(ref.slug or id),
                    load_structure=_load_structure,
                )
            )
        if v == "cut":
            return Response(body=self._render_cut(ref, args))
        if v == "revisions":
            return Response(body=self._render_revisions(ref))
        if v == "branches":
            return Response(body=self._render_branches(ref))
        if v == "diff":
            return Response(body=self._render_diff(ref, args))
        if v == "provenance":
            return Response(body=self._render_provenance(ref, args))
        if v == "contracts":
            return Response(body=self._render_contracts(tree, ref))
        if v == "measures":
            return Response(body=_render_measures(tree))
        if v == "datums":
            return Response(body=_render_datums(tree))
        if v == "pockets":
            return Response(body=_render_pockets(tree))
        if v == "ray":
            return Response(body=self._render_ray(tree, ref, args or {}))
        if v == "rays":
            from precis_se import rays as se_rays

            return Response(body=se_rays.render_rays(tree, str(ref.slug)))
        if v == "inspect":
            from precis_se.inspect_view import render_inspect

            return Response(body=render_inspect(tree, str(ref.slug), args or {}))
        if v == "suggest_checks":
            from precis_se import suggest_checks as se_suggest

            return Response(body=se_suggest.render_suggest_checks(tree, str(ref.slug)))
        if v == "validate":
            return Response(body=self._render_validate(tree, ref.id, args))
        if v == "trace":
            return Response(body=self._render_trace(tree, ref.id, args))
        if v == "parameterize":
            return Response(body=self._render_parameterize(tree, ref, args))
        if v == "mechanics":
            return Response(body=se_atomic_render.render_mechanics(self.store, tree))
        if v == "literature":
            block_arg = (args or {}).get("block")
            lit_block: str | None = str(block_arg).strip() if block_arg else None
            if lit_block and lit_block not in tree.blocks:
                raise NotFound(no_block_msg(tree, lit_block))
            return se_atomic_render.render_literature(
                self.hub, self.store, tree, ref, block_name=lit_block
            )
        if v == "clearance":
            return Response(body=_render_clearance(self.store, tree, args))
        if v == "sites":
            with se_atomic_clearance.atomic_help_hint():
                body = se_atomic_sites.render_sites(self.store, tree, args)
            return Response(body=body)
        if v == "sweep":
            return Response(body=_render_sweep(self.store, ref.id, tree))
        if v == "stations":
            return Response(body=_render_stations(self.store, ref.id, tree, args))
        if v == "pick":
            return Response(body=_render_pick(self.store, tree, args))
        if v == "surface":
            from precis_se.properties.surface import render_surface

            name = (args or {}).get("block")
            if not name or not str(name).strip():
                raise BadInput(
                    'get {"path": "se/get", "view": "surface"} requires "block": "<block>"',
                    next="args={'block': '<structure-bound block>', "
                    "'charge'?: 0, 'multiplicity'?: 2, 'format'?: 'json'}",
                )
            try:
                node = resolve_block(tree, str(name).strip())
            except AmbiguousLabel as exc:
                raise BadInput(str(exc)) from exc
            if node is None:
                raise NotFound(no_block_msg(tree, str(name).strip()))
            return Response(body=render_surface(self.store, node, args or {}))
        if v == "flow":
            from precis_se.flow import render_flow

            return Response(body=render_flow(self.store, tree, args or {}))
        if v == "drc":
            # One wall-clock deadline for the whole view (gr529278): the
            # fdm print-status pass and the validate digest share it —
            # the pointer does not open a fresh budget of its own.
            deadline = time.monotonic() + se_validate.VALIDATE_VIEW_BUDGET_S
            body = _render_drc(
                tree,
                self.store,
                ref.id,
                _scenario_line(self.store, ref.id)
                + "\n"
                + _envelope_revision_line(self.store, ref.id),
                args,
            )
            try:
                body += self._fdm_drc_pointer(tree, deadline=deadline)
            except se_printing.PrintUnsupported as exc:
                raise Unsupported(
                    str(exc), next="pip install --force-reinstall 'precis-mcp'"
                ) from exc
            digest, qualifier = self._validate_digest(
                self._validate_findings(tree, ref.id, deadline=deadline)
            )
            if qualifier:
                body = body.replace(
                    "✓ no DRC findings", "no DRC findings" + qualifier, 1
                )
            return Response(body=body.rstrip("\n") + "\n\n" + digest)
        if v == "kinematics":
            return Response(body=self._render_kinematics(tree, ref.id))
        if v == "joints":
            return Response(body=se_joints.render_vocabulary())
        if v == "bom":
            return Response(body=self._render_bom(tree))
        if v == "order":
            return Response(body=self._render_order(tree, ref.id))
        if v == "fasten":
            return Response(body=_render_fasten(tree))
        if v == "fit":
            from precis_se import fit as se_fit

            return Response(body=se_fit.render_fit(self.store, tree, ref, args))
        if v == "interview":
            return Response(body=_render_interview(tree))
        if v == "freedom":
            return Response(body=_render_freedom(tree))
        if v == "assembly_check":
            from precis_se import assembly_check as se_assembly_check

            return Response(
                body=se_assembly_check.render(
                    se_assembly_check.assembly_check(self.store, tree, ref.id)
                )
            )
        if v == "stability":
            return Response(body=_render_stability(tree, args))
        if v == "fret":
            return Response(body=_render_fret(tree))
        if v == "print":
            return self._render_print(tree, ref, args or {})
        if v == "fab":
            return Response(body=self._render_fab(tree))
        if v == "ops":
            from precis_se.ops_export import render_ops

            slug = str(ref.slug)
            return Response(
                body=render_ops(tree, ref.title or slug, args, slug=slug),
                # An oversized unsliced export refuses with the targeted
                # slice call rather than returning a partial payload.
                result_budget_hint=(
                    f"{render_verb('get', 'se', id=slug, view='ops', page='<n>', page_size='<count>')}"
                    " "
                    "fetches one slice of the ops list — the concatenated "
                    "slices' `ops` arrays are the whole replayable export"
                ),
            )
        if v == "links":
            from precis.handlers._links_render import render_links_view

            a = args or {}
            return render_links_view(
                self.store,
                ref,
                sense="se",
                limit=a.get("limit"),
                cursor=a.get("cursor"),
            )
        raise BadInput(
            f"unknown se view {view!r}",
            next=_unknown_view_next(v),
        )

    def eye(
        self,
        *,
        id: str | int | None = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """The fisheye ladder — ``<slug>`` is the note eye, ``<slug>~<focus>``
        the spatial eye (:mod:`precis_se.eyeview`; structure-workspaces
        slice 2e). Focus: ``<block>#<label>`` / ``<block>/<path>`` /
        ``#uid:<path>`` / ``<block>#<ord>`` (one atom), ``frame:<key>``
        (a trace frame), or any region selector (``pi:<block>#<id>``,
        ``atoms:``, ``sites:``, ``mol:``, …). ``eyeview`` lazy-imports
        back into this module for ``_trace_context``/``_atom_lookup``."""
        from precis.handlers._eye import EYE_NEXT
        from precis.utils.eye_render import parse_extent
        from precis_se import eyeview

        try:
            ext, recall = parse_extent(extent)
        except ValueError as exc:
            raise BadInput(str(exc), next=EYE_NEXT) from exc
        s = str(id or "").strip()
        slug, sep, focus = s.partition("~")
        ref = self.store.get_ref(kind="se", id=slug)
        if ref is None:
            raise NotFound(
                f"se design {slug!r} not found",
                next='search {"t": "se", "q": "..."} to find one',
            )
        if not sep or not focus.strip():
            return Response(
                body=eyeview.note_eye(
                    self.store, ref, ext, recall=recall, q=q, ring=ring
                )
            )
        if focus.lstrip("-").isdigit():
            # A digit ~ suffix is the chunk selector, not an atom
            # ordinal — the base eye's note/chunk path owns it.
            return super().eye(id=s, extent=extent, q=q, ring=ring)
        if recall:
            raise Unsupported(eyeview._RECALL_MSG, next=eyeview._RECALL_NEXT)
        tree = persist.load_tree(self.store, ref.id)
        tree.own_slug = str(ref.slug)
        tree.foreign = self._foreign_resolver()
        if focus.startswith("ray:"):
            return Response(
                body=eyeview.ray_eye(
                    self.store, tree, str(ref.slug), focus[len("ray:") :].strip(), ext
                )
            )
        return Response(
            body=eyeview.render(
                self.store, tree, str(ref.slug), focus, ext, q=q, ring=ring
            )
        )

    def _validate_findings(
        self,
        tree: SeTree,
        ref_id: int,
        load_cases: list[se_stability.LoadCase] | None = None,
        deadline: float | None = None,
    ) -> list[Any]:
        """Method seam over :func:`validate_findings` (``view='drc'``)."""
        return validate_findings(
            self.store, tree, ref_id, load_cases=load_cases, deadline=deadline
        )

    def _reply_digest(self, tree: SeTree, ref_id: int) -> str:
        """The one-line validate digest a put/edit reply ends with
        (gr470909 — a silent pile-up stayed silent because nothing on the
        write path said "validate has findings"). Findings, never a
        refusal: the edit is already saved, and a validate crash must not
        turn it into a raised call."""
        try:
            digest, _qualifier = self._validate_digest(
                self._validate_findings(tree, ref_id)
            )
        except Exception as exc:
            log.warning("se: reply validate digest failed for %s: %s", ref_id, exc)
            return "validate: unavailable — see view='validate'"
        return digest

    @staticmethod
    def _validate_digest(findings: list[Any]) -> tuple[str, str]:
        """Method seam over :func:`validate_digest` (``view='drc'``)."""
        return validate_digest(findings)

    def _render_ray(self, tree: SeTree, ref: Any, args: dict[str, Any]) -> str:
        """``view='ray'`` (structure-workspaces 2r): a stored ray by
        ``name`` — or a transient one from ``block``/``origin``/
        ``direction``/``length`` — recomputed; ``from`` resumes past the
        hit cap; ``against`` (``'last'``/digest index/``'v<N>'`` — a
        design revision's checkpoint digest, gr521594) diffs against the
        events recomputed at that digest's structure versions."""
        from precis.utils.units import parse_quantity
        from precis_se import rays as se_rays

        slug = str(ref.slug)
        name = args.get("name")
        try:
            if name:
                hit = se_rays.find_ray(tree, str(name).strip())
                if hit is None:
                    roster = ", ".join(s.name for _b, s in se_rays.all_rays(tree))
                    raise NotFound(
                        f"no ray {name!r} on {slug} (rays: {roster or 'none'})",
                        next=f"{render_verb('get', 'se', id=slug, view='rays')}",
                    )
                block, spec = hit
            else:
                block = str(args.get("block") or "").strip()
                if not block or "length" not in args:
                    raise BadInput(
                        'view=\'ray\' needs "name": "<ray>" or a transient '
                        "ray {'block', 'origin', 'direction', 'length'}",
                        next=f"{render_verb('get', 'se', id=slug, view='rays')}",
                    )
                try:
                    bnode = resolve_block(tree, block)
                except AmbiguousLabel as exc:
                    raise BadInput(
                        str(exc), next="name the block by uid ('#<uid>') instead"
                    ) from exc
                if bnode is None:
                    raise NotFound(
                        no_block_msg(tree, block),
                        next=f"{render_verb('get', 'se', id=slug)} lists the blocks",
                    )
                block = bnode.name
                spec = se_rays.RaySpec(name="(transient)")
                se_rays.apply_fields(spec, args, partial=False)
            obs = se_rays.observe(tree, block, spec, slug=slug)
            if args.get("against") is not None:
                against = args["against"]
                if isinstance(against, str) and re.fullmatch(
                    r"v\d+", against.strip(), re.IGNORECASE
                ):
                    dg = self._ray_digest_at_revision(
                        ref, spec, int(against.strip()[1:])
                    )
                else:
                    dg = se_rays.pick_digest(
                        spec, against, current_hash=se_rays.event_hash(obs)
                    )
                scenes = {}
                for sslug, ver in (dg.get("structures") or {}).items():
                    sref = self.store.get_ref(kind="structure", id=sslug)
                    if sref is None or ver is None:
                        continue
                    scenes[sslug], _h = self.store.structure_load(
                        sref.id, version=int(ver)
                    )
                old = se_rays.observe(tree, block, spec, slug=slug, scenes=scenes)
                vers = " · ".join(
                    f"{s} v{v}→v{obs.structures.get(s)}"
                    for s, v in sorted((dg.get("structures") or {}).items())
                )
                return "\n".join(
                    [
                        se_rays.header(obs),
                        f"against {args['against']} ({dg.get('at')}"
                        + (
                            f" · {', '.join(f'{k} {v}' for k, v in dg['service'].items())}"
                            if dg.get("service")
                            else ""
                        )
                        + f"; {vers or '—'})",
                        *se_rays.diff_lines(old, obs),
                    ]
                )
        except se_rays.RayError as exc:
            raise BadInput(
                str(exc), next=f"{render_verb('get', 'se', id=slug, view='rays')}"
            ) from exc
        start = None
        if args.get("from") is not None:
            raw = args["from"]
            start = (
                float(raw)
                if isinstance(raw, (int, float))
                else float(parse_quantity(str(raw), "length", arg_name="from"))
            )
        lines = [se_rays.header(obs)]
        made = se_rays.made_by_text(self.store, tree, block, spec)
        if made:
            lines.append(made)
        lines.extend(se_rays.hit_lines(obs, start=start))
        return "\n".join(lines)

    def _ray_digest_at_revision(self, ref: Any, spec: Any, n: int) -> dict[str, Any]:
        """``against='v<N>'`` (gr521594): the newest digest the rev-N
        checkpoint stored for this ray. Its ``structures`` map is the
        version pin ``observe(scenes=…)`` replays at — a rev-N snapshot
        carries each block's ``rays`` with their digests, so "what did
        this ray see at rev N" is a checkpoint read, not a replay. The
        digest's ``at`` may predate the rev (digests land on observe,
        checkpoints on save); the versions are what matter."""
        slug = str(ref.slug)
        if n < 1:
            raise BadInput(
                "against='v<N>' — revisions are 1-based",
                next=f"{render_verb('get', 'se', id=slug, view='revisions')}",
            )
        ckpt = design_history.load_checkpoint(self.store, ref.id, f"rev-{n}")
        if ckpt is None:
            revs = design_history.list_revisions(self.store, ref.id)
            raise BadInput(
                f"{slug} has no rev-{n} ({len(revs)} revision(s) recorded)",
                next=f"{render_verb('get', 'se', id=slug, view='revisions')}",
            )
        for b in ckpt.payload.get("blocks") or []:
            ray = (b.get("rays") or {}).get(spec.name)
            if ray is not None and ray.get("digests"):
                return dict(ray["digests"][-1])
        raise BadInput(
            f"rev-{n}'s checkpoint has no digest for ray {spec.name!r} — "
            "the ray was not observed before that revision",
            next=f"{render_verb('get', 'se', id=slug, view='ray', name='<name>', against='last')}",
        )

    def _render_trace(
        self, tree: SeTree, ref_id: int, args: dict[str, Any] | None = None
    ) -> str:
        """``view='trace'`` — the construction-trace asks (spec
        §Construction traces, slice 2t): ``atom`` → who put it here
        (``touched`` adds the modifier frames), ``frame`` → the frame
        card, ``atoms`` → the set's LCA + coverage, ``against`` → run vs
        run diff, no args → the design's trace summary. The stored doc is
        the ``ws_trace`` chunk on the run job (or the design's own ref for
        a containerless import); bound structures' ``maker`` ids index
        into it (:mod:`precis_se.traceview`)."""
        from precis_se import traceview as tv

        a = args or {}
        ctx = _trace_context(tree)
        docs = [bt.doc for bt in ctx.values() if bt.doc is not None]
        if "against" in a:
            raw = str(a.get("against")).strip()
            if not raw.isdigit():
                raise BadInput(
                    f"view='trace' args['against'] is a run job ref id, "
                    f"got {a.get('against')!r}",
                    next=_TRACE_NEXT,
                )
            if not docs:
                raise BadInput(_NO_TRACE, next=_TRACE_NEXT)
            new = next(d for d in docs if d is not None)
            old = (getattr(tree, "traces", None) or (lambda r: None))(
                {"run_job": int(raw)}
            )
            if old is None:
                raise BadInput(
                    f"no ws_trace chunk on ref {raw} — 'against' names a "
                    "run job (or the design ref for a containerless import)",
                    next=_TRACE_NEXT,
                )
            return f"run diff vs {raw}:\n" + tv.render_diff(
                tv.diff(tv.Trace(old), tv.Trace(new)), ws=tv.Trace(new).ws
            )
        if not docs:
            return _NO_TRACE
        traces = {id(d): tv.Trace(d) for d in docs}
        if "atom" in a:
            blk, ref = _split_atom_ref(tree, a["atom"])
            if blk is None:
                blk = str(a.get("block") or "").strip() or None
            hit = _atom_lookup(ctx, tree, blk, ref)
            if isinstance(hit, str):
                raise BadInput(hit, next=_TRACE_NEXT)
            name, ordinal, atom = hit
            bt = ctx[name]
            tr = traces[id(bt.doc)]
            fr = tr.maker_frame(atom.maker)
            if fr is None:
                return (
                    f"{name}/{list(bt.scene.atoms)[ordinal]}: no maker — the "
                    "atom was not placed by a traced call"
                )
            body = tv.chain_line(tr.path(fr), fr, ws=tr.ws)
            if a.get("touched"):
                mods = [f for f in tr.modifiers(ordinal) if f is not fr]
                if mods:
                    body += "\nchanged by: " + " · ".join(
                        tv.line(f, tr.ws) for f in mods
                    )
            return body
        if "atoms" in a:
            items = a["atoms"]
            if not isinstance(items, (list, tuple)):
                items = [x.strip() for x in str(items).split(",") if x.strip()]
            makers: list[int] = []
            bt0: _BlockTrace | None = None
            misses: list[str] = []
            for item in items:
                blk, ref = _split_atom_ref(tree, item)
                if blk is None:
                    blk = str(a.get("block") or "").strip() or None
                hit = _atom_lookup(ctx, tree, blk, ref)
                if isinstance(hit, str):
                    raise BadInput(f"atoms item {item!r}: {hit}", next=_TRACE_NEXT)
                name, _ordinal, atom = hit
                bt = ctx[name]
                if bt.doc is None:
                    misses.append(name)
                    continue
                if bt0 is not None and bt.doc is not bt0.doc:
                    raise BadInput(
                        "the atoms span several run traces — the LCA is "
                        "per-run; query per block or per run",
                        next=_TRACE_NEXT,
                    )
                bt0 = bt
                if atom.maker is not None:
                    makers.append(int(atom.maker))
            if bt0 is None or not makers:
                raise BadInput(
                    _NO_TRACE if not misses else f"no makers on {', '.join(misses)}",
                    next=_TRACE_NEXT,
                )
            tr = traces[id(bt0.doc)]
            lca = tr.lca(makers)
            if lca is None:
                return "no common frame — the atoms have no makers in this trace"
            ids = tr.subtree_ids(str(lca["key"]))
            covered = sum(1 for m in makers if m in ids)
            placed = {
                i
                for i, at in enumerate(bt0.scene.atoms.values())
                if at.maker is not None and int(at.maker) in ids
            }
            parts = [
                f"LCA: {tv.line(lca)} · covers {covered}/{len(makers)}",
            ]
            rest = len(placed) - covered
            if rest > 0:
                parts.append(
                    f"it also made {rest} not in your set → frame:{lca['key']}/rest"
                )
            stray_ids = {m for m in makers if m not in ids}
            if stray_ids:
                stray = sorted(
                    {
                        tv.line(fr)
                        for m in stray_ids
                        if (fr := tr.maker_frame(m)) is not None
                    }
                )
                parts.append("strays into: " + " · ".join(stray))
            return "\n".join(parts)
        if "frame" in a:
            key = str(a["frame"]).strip()
            for bt in ctx.values():
                if bt.doc is None:
                    continue
                tr = traces[id(bt.doc)]
                fr = tr.frame(key)
                if fr is None:
                    continue
                samples = []
                if bt.scene is not None:
                    ids = tr.subtree_ids(key)
                    labels = list(bt.scene.atoms)
                    samples = [
                        f"{next(n for n, b in ctx.items() if b is bt)}/{labels[i]}"
                        for i, at in enumerate(bt.scene.atoms.values())
                        if at.maker is not None and int(at.maker) in ids
                    ][:3]
                return tv.card(tr, key, samples=samples)
            top = [
                f["key"] for tr in traces.values() for f in tr.children.get(None, [])
            ]
            raise BadInput(
                f"frame {key!r} is not in any of this design's traces",
                next=_TRACE_NEXT,
                options=top,
            )
        # No args: the design's trace summary — one line per top frame,
        # then which script line made which block (gr514244 — the macro
        # leg's per-block made-by is the listing a structure-only
        # summary never had). Instance nodes resolve to their
        # template's maker line, so the listing names template blocks.
        out = []
        seen: set[int] = set()
        for name in sorted(ctx):
            bt = ctx[name]
            if bt.doc is None or id(bt.doc) in seen:
                continue
            seen.add(id(bt.doc))
            tr = traces[id(bt.doc)]
            run = tr.run
            out.append(
                f"trace {bt.bound} — workspace {run.get('workspace')}, "
                f"{len(tr.frames)} frames"
            )
            for f in tr.children.get(None, []):
                out.append(f"  {tv.line(f, tr.ws)}")
            if len(out) > 40:
                break
        made = [
            f"  {name}: {line.removeprefix('made-by: ')}"
            for name, node in sorted(tree.blocks.items())
            if node.template is None and (line := _made_by_line(self.store, tree, node))
        ]
        if made:
            out.append("made-by:")
            out.extend(made)
        out.append(
            "asks: args={'atom': '<block>/<path>'|'frame': '<key>'|"
            "'atoms': [...]|'against': <run_job>}"
        )
        return "\n".join(out)

    def _render_parameterize(
        self, tree: SeTree, ref: Any, args: dict[str, Any] | None = None
    ) -> str:
        """``view='parameterize'`` (gr521589) — a trace ``frame`` plus an
        ``arg`` name → the parameter-extracting rewrite of the workspace
        script, as a unified diff. Read-only: the frame's ``args`` digest
        names the value the arg was bound to and ``src``/``line`` locate
        the call site; the script text comes from the workspace's folder
        (the same refs the ``ws-<slug>`` python root materialises —
        ``WorkspaceRoots._folder``/``._files`` are the DB read half of
        it). The agent applies the proposal through the normal
        ``edit(kind='plaintext')`` path and re-runs."""
        from precis.handlers._python_ws import WorkspaceRoots
        from precis_se import parameterize as se_parameterize
        from precis_se import traceview as tv

        a = args or {}
        frame_sel = str(a.get("frame") or "").strip()
        arg = str(a.get("arg") or "").strip()
        if not frame_sel or not arg:
            raise BadInput(
                'view=\'parameterize\' needs "frame": "<key>", "arg": "<arg name>"',
                next=_PARAM_NEXT,
            )
        key = frame_sel.removeprefix("frame:").strip()
        ctx = _trace_context(tree)
        hit: tuple[_BlockTrace, tv.Trace, dict[str, Any]] | None = None
        for bt in ctx.values():
            if bt.doc is None:
                continue
            tr = tv.Trace(bt.doc)
            fr = tr.frame(key)
            if fr is not None:
                hit = (bt, tr, fr)
                break
        if hit is None:
            docs = [bt.doc for bt in ctx.values() if bt.doc is not None]
            if not docs:
                raise BadInput(_NO_TRACE, next=_TRACE_NEXT)
            top = [
                f["key"]
                for tr in {id(d): tv.Trace(d) for d in docs}.values()
                for f in tr.children.get(None, [])
            ]
            raise BadInput(
                f"frame {key!r} is not in any of this design's traces",
                next=_PARAM_NEXT,
                options=top,
            )
        bt, tr, fr = hit
        if not fr.get("src"):
            raise BadInput(
                f"frame {key} has no src — it was minted outside the "
                "workspace script (a driver or library line)",
                next=f"{render_verb('get', 'se', id=str(ref.slug), view='trace', frame=key)}"
                f" shows the frame's site",
            )
        file = str(fr.get("file") or "")
        fargs = fr.get("args") or {}
        if arg not in fargs:
            raise BadInput(
                f"frame {key}'s args digest has no {arg!r} "
                f"(args: {', '.join(sorted(fargs)) or 'none'})",
                next=f'"frame": {json.dumps(key, ensure_ascii=False, default=str)}, "arg": "<digest name>"',
            )
        ws = str((bt.meta.get("generated") or {}).get("workspace") or tr.ws or "")
        if not ws:
            raise BadInput(
                f"frame {key}'s run names no workspace — no script folder to rewrite",
                next="parameterize reads workspace runs only — an op "
                "trace has no script",
            )
        roots = WorkspaceRoots(self.store)
        folder = roots._folder(ws)
        if folder is None:
            raise BadInput(
                f"workspace {ws!r} has no folder ref — its script files "
                "were never synced",
                next=f"re-import with 'files' — {render_verb('edit', 'se', ops=[{'op': 'import_workspace', 'workspace': ws, 'run': {}, 'files': {}}])}",
            )
        folder_id, _ws_meta = folder
        scripts = roots._files(folder_id)
        script = scripts.get(file)
        if script is None:
            raise BadInput(
                f"{file!r} is not in workspace {ws!r}'s folder "
                f"({', '.join(sorted(scripts)) or 'empty'})",
                next="re-sync 'files' via the import_workspace op — the "
                "folder is the script's live copy",
            )
        rw = se_parameterize.parameterize(
            script,
            int(fr.get("line") or 0),
            arg,
            value=fargs[arg],
            src=str(fr.get("src")),
            filename=file,
            frame=fr,
        )
        body = [rw.summary]
        if rw.note:
            body.append(rw.note)
        body += ["", rw.diff]
        if rw.candidates:
            body += [
                "",
                f"candidates — the same literal elsewhere in {rw.scope} "
                "(listed, not rewritten):",
                *(f"  {file}:{c.line}: {c.text}" for c in rw.candidates),
            ]
        file_slug = workspace_import._file_slug(file)
        body.append(
            render_next_section(
                [
                    (
                        f"{render_verb('edit', 'plaintext', id=f'ws-{ws}--{file_slug}', mode='find-replace', find='<find>', text='<text>')}",
                        "apply the diff's hunks — the folder file is the "
                        "live script; re-run the workspace after",
                    ),
                ]
            )
        )
        return "\n".join(body)

    def _render_validate(
        self, tree: SeTree, ref_id: int, args: dict[str, Any] | None = None
    ) -> str:
        """``view='validate'`` — :mod:`precis_se.validate`'s findings plus
        :func:`precis_se.atomic.validate.validate_atomic`'s, under the
        filled-fraction honesty header, on BOTH the clean and the findings
        branch (a fresh scaffold trivially has no findings, and a bare
        check-mark would misread as done).

        :func:`precis_se.validate.validate` stays pure over ``tree`` by
        contract; two store-aware finding sets are appended here instead
        — :func:`precis_se.validate.port_override_unapplied_findings`
        (R2, declared states live in the shared ``design_states`` table,
        not on the tree) and the atomic chemistry checks, which need
        every bound ``structure`` design hydrated
        (:func:`precis_se.atomic.render.hydrate_bound_scenes` — the
        "assemble in the view path, keep the checker pure" split), and a
        design with no ``structure`` binding anywhere hydrates nothing, so
        a plain se design pays one set-comprehension for the atomic tier.

        The header also records **which scenario governed** these checks
        (:func:`_scenario_line`) — a verdict whose production context isn't
        stated can't be re-read later."""
        previous = se_finding_id.parse_previous(args)
        deadline = time.monotonic() + se_validate.VALIDATE_VIEW_BUDGET_S
        findings = self._validate_findings(
            tree,
            ref_id,
            load_cases=_load_cases_arg(tree, args),
            deadline=deadline,
        )
        header_lines = [
            _fill_fraction_line(tree),
            _scenario_line(self.store, ref_id),
            _envelope_revision_line(self.store, ref_id),
        ]
        atomic_line = se_atomic_render.atomic_fill_line(tree)
        if atomic_line:
            header_lines.append(atomic_line)
            header_lines.extend(se_atomic_render.relaxed_by_lines(self.store, tree))
        try:
            fdm_status = self._fdm_print_status(tree, deadline=deadline)
        except se_printing.PrintUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        fdm_checked = sum(
            1 for _, r in fdm_status if r.printed is not None and r.checks_ran
        )
        header_lines.append(
            f"{fdm_checked}/{len(fdm_status)} fdm block(s) print-checked"
        )
        fdm_notes = [
            f"{name}: {note}" for name, r in fdm_status for note in r.check_notes
        ]
        if fdm_notes:
            header_lines.append("fdm print-check: " + "; ".join(fdm_notes))
        fdm_cites = [
            f"{name}/{f.rule}: {f.comparison or f.detail}"
            for name, r in fdm_status
            for f in r.findings
        ]
        if fdm_cites:
            header_lines.append("fdm findings: " + "; ".join(fdm_cites))
        fill_block = "\n".join(header_lines)
        if not findings:
            clean = f"✓ no validator findings\n{fill_block}"
            _, clean_delta = se_finding_id.annotate([], [], previous)
            return f"{clean}\n\n{clean_delta}" if clean_delta else clean
        n_error = sum(1 for f in findings if f.severity == "error")
        n_warn = sum(1 for f in findings if f.severity == "warn")
        n_info = sum(1 for f in findings if f.severity == "info")
        fmap = _finding_frames(tree, [f.subject for f in findings])
        rows, delta_text = se_finding_id.annotate(
            [
                {
                    "severity": f.severity,
                    "rule": f.rule,
                    "subject": f.subject,
                    "measured": f.measured_text,
                    "expected": f.expected_text,
                    "comparison": f.comparison or "",
                    "detail": f.detail,
                    **({"frame": fmap[f.subject]} if f.subject in fmap else {}),
                }
                for f in findings
            ],
            [se_finding_id.finding_id(f.rule, f.subject) for f in findings],
            previous,
        )
        schema = _FINDING_SCHEMA_DELTA if previous is not None else _FINDING_SCHEMA
        if fmap:
            schema = [*schema[:-1], "frame", schema[-1]]
        info_suffix = f", {n_info} info" if n_info else ""
        return (
            f"# {n_error} error(s), {n_warn} warning(s){info_suffix}\n"
            f"{fill_block}\n\n"
            + (delta_text + "\n\n" if delta_text else "")
            + render_agent_table(rows, schema=schema)
        )

    def _render_kinematics(self, tree: SeTree, ref_id: int) -> str:
        """``view='kinematics'`` — R2 (docs/backlog/
        port-rotation-and-lever-composition.md): every declared
        transition's derived swing, ONE :func:`~precis.format.
        render_agent_table` for the whole design
        (:func:`precis_se.kinematics.derive`; ``block`` is a column, not
        a section header — a design with several state-carrying blocks
        gets one table, not one per block). An ordinary block that
        declares no states at all gets its own one-line note instead of
        silently vanishing — the same "say so, don't just omit" rule the
        rest of se's suggestive-by-contract views follow (an instance
        never gets a line: declared states live on its template, which
        renders its own)."""
        result = se_kinematics.derive(self.store, tree, ref_id)
        lines: list[str] = []
        for name in sorted(tree.blocks):
            node = tree.blocks[name]
            if node.template is not None:
                continue
            if name not in result.state_carrying_blocks:
                lines.append(f"{name}: no declared states")
        if result.rows:
            if lines:
                lines.append("")
            lines.append(
                render_agent_table(
                    [_kinematics_row(r) for r in result.rows],
                    schema=[
                        "block",
                        "transition",
                        "port",
                        "axis",
                        "angle",
                        "arm (envelope)",
                        "tip",
                        "step_angle",
                        "note",
                    ],
                )
            )
        if not lines:
            return "(no blocks yet — unfilled)"
        return "\n".join(lines)

    def _render_bom(self, tree: SeTree) -> str:
        """The bought-item rollup: one row per ``component``/``part``,
        quantities multiplied through the tree's array multiplicities
        (:mod:`precis_se.bom`), with unit cost and mass resolved from the
        ``component`` kind's own sourced spec values.

        The one place in se that touches another kind's store surface, and
        deliberately read-only: a BOM is a *view over* the component store,
        never a second copy of it. An item that isn't in the store yet
        renders `—` and is counted as uncovered, exactly as an unpriced
        component does in `component`'s own BOM."""
        totals = se_bom.rollup(tree)
        lines = ["# BOM — bought items (quantities include array multiplicity)"]
        if not totals:
            lines.append("")
            lines.append(
                "(nothing bought yet — add_bom hangs a component/part off a "
                "block or a connect)"
            )
            lines.extend(self._tensioner_instructions(tree))
            return "\n".join(lines)

        rows: list[dict[str, Any]] = []
        total_cost = 0.0
        cost_covered = 0
        total_mass = 0.0
        mass_covered = 0
        unknown: list[str] = []
        unresolved: list[str] = []

        for total in totals:
            resolved = self._resolve_item(total.item_kind, total.item)
            qty_display = "?" if total.total is None else f"{total.total:g}"
            if total.mixed_uom:
                # Summing metres and each is not a quantity — say so
                # instead of picking one and printing a number.
                qty_display += f" ⚠ mixed uom: {', '.join(sorted(total.uoms))}"
            elif total.uom:
                qty_display += f" {total.uom}"
            cost_display = "—"
            mass_display = "—"
            item_display = f"{total.item_kind}:{total.item}"
            if resolved is None:
                unknown.append(item_display)
            else:
                ref_id, label = resolved
                item_display = f"{label} ({item_display})"
                if total.item_kind == "component":
                    cost_num = self._spec_number(ref_id, "unit_cost")
                    if cost_num is not None:
                        cost_display = f"{cost_num:g}"
                        if total.total is not None:
                            total_cost += total.total * cost_num
                            cost_covered += 1
                    mass_num = self._spec_number(ref_id, "mass")
                    if mass_num is not None:
                        mass_display = f"{mass_num:g}"
                        if total.total is not None:
                            total_mass += total.total * mass_num
                            mass_covered += 1
            if total.unresolved:
                unresolved.extend(
                    f"{target} ({total.item_kind}:{total.item})"
                    for target, _qty, occ in total.contributions
                    if occ is None
                )
            rows.append(
                {
                    "item": item_display,
                    "qty": qty_display,
                    "unit_cost": cost_display,
                    "unit_mass": mass_display,
                    "for": ", ".join(
                        f"{target} {qty:g}×{'?' if occ is None else occ}"
                        for target, qty, occ in total.contributions
                    ),
                }
            )

        n = len(rows)
        lines.append(
            render_agent_table(
                rows, schema=["item", "qty", "unit_cost", "unit_mass", "for"]
            )
        )
        lines.append("")
        lines.append(
            f"unit_cost total: {total_cost:g} — priced: {cost_covered} of {n} item(s)"
        )
        lines.append(
            f"mass total: {total_mass:g} — massed: {mass_covered} of {n} item(s)"
        )
        if unknown:
            lines.append("")
            lines.append(
                f"⚠ not in the store: {', '.join(sorted(set(unknown)))} — "
                "totals exclude them (put the component first, or fix the slug)"
            )
        if unresolved:
            lines.append(
                f"⚠ target not in the tree: {', '.join(sorted(set(unresolved)))} "
                "— quantity unknown, excluded from totals"
            )
        lines.extend(self._tensioner_instructions(tree))
        return "\n".join(lines)

    @staticmethod
    def _tensioner_instructions(tree: SeTree) -> list[str]:
        """Assembly lines tying each ``tensioner`` joint's preload to its
        nipple: turns = (preload / rate) / thread pitch (gr334786)."""
        out: list[str] = []
        for c in tree.connects:
            joint = c.joint or {}
            if joint.get("mechanism") != "tensioner":
                continue
            params = joint.get("params") or {}
            plan = se_joints.nipple_turns(params)
            if plan is None:
                continue
            out.append(
                f"- {c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}: tension to "
                f"{params['preload']:g} N = {plan['turns']:.2f} nipple turns "
                f"({plan['extension_m'] * 1000:.3f} mm stretch at "
                f"{plan['pitch_m'] * 1000:.4g} mm thread pitch)"
            )
        return ["", "## Assembly — tensioning", *out] if out else []

    def _render_order(self, tree: SeTree, ref_id: int) -> str:
        """``view='order'`` — "what do I order": the instanced tree walked
        to purchasable leaves and bought-whole assemblies
        (:mod:`precis_se.order`), merged with the design's explicit BOM
        lines, plus a to-make table for what's left. Store-aware the same
        way :meth:`_render_bom` is, but the rollup itself takes the
        plain ``store`` (:func:`precis_se.order.rollup`'s own docstring —
        handler ↔ order would cycle otherwise)."""
        report = se_order.rollup(self.store, tree, ref_id)
        if not report.has_blocks:
            return "# view='order' — what to order\n\n(no blocks yet — unfilled)"

        lines = [
            "# view='order' — what to order (quantities include array multiplicity)"
        ]

        if not report.purchasable:
            lines.append("")
            lines.append(
                "(nothing to order yet — bind a block to a component or "
                "part, or add_bom)"
            )
            lines.append(f"to make: {len(report.to_make)}")
        else:
            rows: list[dict[str, Any]] = []
            total_cost = 0.0
            cost_covered = 0
            total_mass = 0.0
            mass_covered = 0
            unknown: list[str] = []
            for line in report.purchasable:
                item_display = f"{line.item_kind}:{line.item}"
                if line.label:
                    item_display = f"{line.label} ({item_display})"
                if not line.in_store:
                    unknown.append(item_display)
                qty_display = "?" if line.qty is None else f"{line.qty:g}"
                covered = sum(
                    c.covers for c in line.contributions if c.covers is not None
                )
                if covered:
                    qty_display += f" (covers {covered} block(s))"
                cost_display = "—" if line.unit_cost is None else f"{line.unit_cost:g}"
                mass_display = "—" if line.mass is None else f"{line.mass:g}"
                # A priced item whose QTY never resolved (e.g. a bom line
                # naming a block no longer in the tree) is still unpriced
                # from the totals' point of view — nothing to multiply the
                # price by (_render_bom's own rule).
                if line.unit_cost is not None and line.qty is not None:
                    cost_covered += 1
                    total_cost += line.qty * line.unit_cost
                if line.mass is not None and line.qty is not None:
                    mass_covered += 1
                    total_mass += line.qty * line.mass
                used_by = sorted(
                    {c.label for c in line.contributions if c.source == "binding"}
                )
                via = sorted({c.source for c in line.contributions})
                rows.append(
                    {
                        "item": item_display,
                        "qty": qty_display,
                        "category": line.category or "—",
                        "mpn": line.mpn or "—",
                        "unit_cost": cost_display,
                        "unit_mass": mass_display,
                        "used by": ", ".join(used_by) or "—",
                        "via": ", ".join(via),
                    }
                )
            n = len(rows)
            lines.append(
                render_agent_table(
                    rows,
                    schema=[
                        "item",
                        "qty",
                        "category",
                        "mpn",
                        "unit_cost",
                        "unit_mass",
                        "used by",
                        "via",
                    ],
                )
            )
            lines.append("")
            # The P/L pair counts TEMPLATES (one leaf template per binding
            # contribution — a line merges several templates onto one row,
            # and a bom-line-only line contributes none); `priced`/`massed`
            # below stay LINE-based (`n`), the unit the store price/mass
            # actually attaches to.
            purchasable_templates = sum(
                1
                for line in report.purchasable
                for c in line.contributions
                if c.source == "binding"
            )
            leaf_total = purchasable_templates + len(report.to_make)
            lines.append(
                f"purchasable: {purchasable_templates} of {leaf_total} leaf "
                f"template(s) · to make: {len(report.to_make)}"
            )
            lines.append(f"priced: {cost_covered} of {n} line(s)")
            lines.append(f"massed: {mass_covered} of {n} line(s)")
            if cost_covered == n:
                lines.append(f"total: {total_cost:g}")
            else:
                lines.append(
                    f"total: ≥ {total_cost:g} (partial, {cost_covered} of {n})"
                )
            if unknown:
                lines.append("")
                lines.append(
                    f"⚠ not in the store: {', '.join(sorted(set(unknown)))} — "
                    "priced/massed as unknown (put the component first, or "
                    "fix the slug)"
                )

        if report.to_make:
            lines.append("")
            lines.append("## to make")
            lines.append(
                render_agent_table(
                    [
                        {
                            "block": r.block,
                            "mode": r.mode or "—",
                            "qty": f"{r.qty:g}",
                        }
                        for r in report.to_make
                    ],
                    schema=["block", "mode", "qty"],
                )
            )
        return "\n".join(lines)

    def _spec_number(self, ref_id: int, spec_id: str) -> float | None:
        """One component's current numeric value for ``spec_id``, through
        the component store's own single "current value" authority
        (``component_current_spec_value``) — so an se BOM and a
        ``component`` BOM can never disagree about a price."""
        row = self.store.component_current_spec_value(ref_id, spec_id)
        if row is None:
            return None
        value = row.get("value_num")
        return None if value is None else float(value)

    def _resolve_item(self, item_kind: str, item: str) -> tuple[int, str] | None:
        """``(ref_id, label)`` for a BOM line's item, or ``None`` when the
        store has no such row. Never raises — an unresolvable item is a
        *report*, not a failed read."""
        try:
            ref = self.store.get_ref(kind=item_kind, id=item)
        except Exception:  # pragma: no cover — defensive: a kind may be dark
            return None
        if ref is None:
            return None
        return ref.id, str(ref.title or ref.slug or ref.id)

    def _bom_cost_mass_footer(self, tree: SeTree) -> str | None:
        """The same unit_cost/mass total numbers ``view='bom'`` computes
        (:meth:`_render_bom`) — reused by ``view='fab'``'s footer when any
        purchase row exists, se-print-implementer.md's "the view='bom'
        cost/mass line": one BOM total, never two truths. ``None`` when
        nothing is bought at all (``view='bom'``'s own empty case)."""
        totals = self._bom_totals(tree)
        if totals is None:
            return None
        total_cost, cost_covered, total_mass, mass_covered, n = totals
        return (
            f"unit_cost total: {total_cost:g} — priced: {cost_covered} of {n} item(s)\n"
            f"mass total: {total_mass:g} — massed: {mass_covered} of {n} item(s)"
        )

    def _bom_totals(self, tree: SeTree) -> tuple[float, int, float, int, int] | None:
        """``(cost, priced, mass, massed, items)`` over the BOM rollup — the
        one computation behind :meth:`_bom_cost_mass_footer` and a pin's
        headline (:meth:`_headline`). ``None`` when nothing is bought."""
        totals = se_bom.rollup(tree)
        if not totals:
            return None
        total_cost = 0.0
        cost_covered = 0
        total_mass = 0.0
        mass_covered = 0
        for total in totals:
            if total.item_kind != "component" or total.total is None:
                continue
            resolved = self._resolve_item(total.item_kind, total.item)
            if resolved is None:
                continue
            ref_id, _label = resolved
            cost_num = self._spec_number(ref_id, "unit_cost")
            if cost_num is not None:
                total_cost += total.total * cost_num
                cost_covered += 1
            mass_num = self._spec_number(ref_id, "mass")
            if mass_num is not None:
                total_mass += total.total * mass_num
                mass_covered += 1
        return total_cost, cost_covered, total_mass, mass_covered, len(totals)

    def _fdm_print_status(
        self, tree: SeTree, *, deadline: float | None = None
    ) -> list[tuple[str, se_printing.BlockPrintReport]]:
        """Every fdm-family (ordinary, template-owning) block's
        :class:`~precis_se.printing.BlockPrintReport`, name-sorted — the
        one store-aware pass ``view='validate'``'s header line and
        ``view='drc'``'s pointer line both read, so the two counts can
        never drift apart. ``deadline`` (``time.monotonic()`` — the
        validate view's :data:`~precis_se.validate.VALIDATE_VIEW_BUDGET_S`)
        bounds each block's mesh-dependent work: a field-backed solid
        meshes at a capped pitch and a block the deadline has passed gets
        a "not run: budget exceeded" note instead of hanging the view
        (gr529278)."""
        out: list[tuple[str, se_printing.BlockPrintReport]] = []
        for name in sorted(tree.blocks):
            node = tree.blocks[name]
            if node.template is not None:
                continue
            family = se_modes.family_of(node.mode)
            if family is None or family.key != "fdm":
                continue
            budget_s = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            report = se_printing.report_for(
                tree,
                name,
                cad_store_reader=self.store,
                mesh_checks=False,
                budget_s=budget_s,
            )
            assert report is not None  # already gated on family.key == 'fdm'
            out.append((name, report))
        return out

    def _fdm_drc_pointer(self, tree: SeTree, *, deadline: float | None = None) -> str:
        """``view='drc'``'s appended pointer (se-print-implementer.md): one
        line per fdm block naming its process-finding count and
        ``view='print'`` — the design-DRC view stays design-tier, but a red
        print is never missed. The pointer reads the same
        :meth:`_fdm_print_status` ``view='validate'``'s header does, under
        the caller's ``deadline`` — the ``view='drc'`` branch opens one
        :data:`~precis_se.validate.VALIDATE_VIEW_BUDGET_S` deadline at its
        top, shared with the render and the digest, so the view's total
        stays inside a single budget (gr529278); this never opens a fresh
        one."""
        status = self._fdm_print_status(tree, deadline=deadline)
        if not status:
            return ""
        lines = ["", "## fdm print-check (view='print' for the full report)"]
        for name, report in status:
            n = len(report.findings)
            lines.append(
                f"- {name}: {n} process finding(s) — "
                f"view='print' \"block\": {json.dumps(name, ensure_ascii=False, default=str)}"
            )
            lines.extend(
                f"  · {f.rule}: {f.comparison or f.detail}" for f in report.findings
            )
        return "\n" + "\n".join(lines)

    def _render_print(self, tree: SeTree, ref: Any, args: dict[str, Any]) -> Response:
        """``view='print'`` — Engine 3's report
        (:mod:`precis_se.printing`): no args renders one section per
        fdm-family block; ``block=`` alone renders one block's full
        orientation-candidate table; ``block=``+``fmt=`` writes the file
        (``manifold3d`` required — the existing ``Unsupported`` + install
        hint on a broken venv, mirroring ``handlers/cad.py``)."""
        block_arg = args.get("block")
        block = str(block_arg).strip() if block_arg else ""
        fmt_arg = args.get("fmt")
        if fmt_arg is not None and not block:
            raise BadInput("view='print': fmt= needs block= (which block to export)")
        if not block:
            return Response(body=self._render_print_all(tree))
        node = tree.blocks.get(block)
        if node is None:
            raise NotFound(no_block_msg(tree, block))
        if node.template is not None:
            raise BadInput(
                f"block {block!r} is an instance (of {node.template!r}) — print "
                f"status lives on the template; view='print' "
                f'"block": {json.dumps(node.template, ensure_ascii=False, default=str)} instead'
            )
        if se_printgroup.is_group_root(tree, block):
            try:
                group_scale = se_printscale.parse_scale(args.get("scale"))
            except se_printscale.PrintParamError as exc:
                raise BadInput(f"view='print': {exc.reason}") from exc
            if group_scale != 1.0:
                raise BadInput(
                    f"view='print': scale= is not supported for print group "
                    f"root {block!r} — only single-block exports are scaled"
                )
            return self._render_print_group(tree, ref, block, args)
        try:
            scale = se_printscale.parse_scale(args.get("scale"))
            se_printscale.check_floor(tree, block, None, scale)
        except se_printscale.PrintParamError as exc:
            raise BadInput(f"view='print': {exc.reason}") from exc
        except se_printscale.BelowFloor as exc:
            raise BadInput(
                f"view='print': scale {scale:g} is below the printable floor; "
                f"min_scale={exc.min_scale:g}"
            ) from exc
        try:
            report = se_printing.report_for(
                tree, block, cad_store_reader=self.store, scale=scale
            )
        except se_printing.PrintUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        if report is None:
            raise BadInput(
                f"block {block!r}'s resolved mode family isn't fdm — "
                "view='print' only covers fdm blocks; view='fab' covers "
                "every source"
            )
        if fmt_arg is None:
            return Response(body=_render_print_block(report))
        fmt = str(fmt_arg).strip().lower()
        if fmt not in ("stl", "3mf"):
            raise BadInput(
                f"view='print': fmt= must be 'stl' or '3mf', got {fmt_arg!r}"
            )
        raw_path = args.get("path")
        out = (
            Path(str(raw_path)).expanduser()
            if raw_path
            else Path(tempfile.gettempdir())
            / (
                f"{ref.slug}-{block}.{fmt}"
                if scale == 1.0
                else se_printscale.scaled_filename(str(ref.slug), block, scale, fmt)
            )
        )
        try:
            exported = se_printing.export_block_mesh(
                report, fmt, out, title=f"{ref.slug}-{block}"
            )
        except se_printing.PrintUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        except (se_printing.NothingToExport, ExportError) as exc:
            raise BadInput(str(exc)) from exc
        path = exported.path
        assert report.printed is not None and report.chosen_down is not None
        size = path.stat().st_size
        if needs_field_backend(report.printed.spec):
            kernel = (
                "sampled SDF field, marching cubes at pitch "
                + (
                    format_quantity(report.pitch, "length")
                    if report.pitch is not None
                    else "auto"
                )
                + "; blend seams are not exact radii"
            )
        else:
            kernel = "manifold3d mesh"
        shown = exported.findings
        error_findings = [f for f in shown if f.severity == "error"]
        lines = [
            f"# exported {ref.slug}:{block} → {fmt.upper()} ({kernel})",
            f"{path}  ({size:,} bytes)",
            f"build frame: down={se_printing.format_down(report.chosen_down)} "
            f"({'pinned' if report.pinned else 'proposed'})",
        ]
        if error_findings:
            lines.append("")
            lines.append(
                "⚠ exported WITH error-severity finding(s) — a file "
                "never leaves without its warnings:"
            )
            lines.append(_findings_table(error_findings))
        return Response(body="\n".join(lines))

    def _render_print_group(
        self, tree: SeTree, ref: Any, root: str, args: dict[str, Any]
    ) -> Response:
        """``view='print' args={'block': <group root>}`` — the group's one
        frame + per-member findings (:mod:`precis_se.printgroup`); with
        ``fmt='3mf'`` the one-object-per-member export. STL is refused for
        a group (no objects)."""
        try:
            report = se_printgroup.report_for(tree, root, cad_store_reader=self.store)
        except se_printing.PrintUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        assert report is not None
        fmt_arg = args.get("fmt")
        if fmt_arg is None:
            return Response(body=_render_group_block(report))
        fmt = str(fmt_arg).strip().lower()
        if fmt != "3mf":
            raise BadInput(
                f"view='print': a print group exports as fmt='3mf' only (one "
                f"object per member; stl has no objects), got {fmt_arg!r}"
            )
        detail: se_manufacture.ManufactureDetail | None = report.manufacture
        if detail is not None and not detail.realized:
            raise BadInput(
                f"print group {root!r} (intent manufacture) has no fused "
                f"realization to export — realize(block={root!r}, "
                "strategy='manufacture', gap=<m>, fit=<m>) first"
            )
        if detail is None and (not report.exportable or report.chosen_down is None):
            raise BadInput(
                f"print group {root!r} has nothing to export — no realized fdm "
                "member and no stand-in (see view='print' "
                f'"block": {json.dumps(root, ensure_ascii=False, default=str)})'
            )
        if report.chosen_down is None:
            raise BadInput(f"print group {root!r} has no build frame to export in")
        raw_path = args.get("path")
        out = (
            Path(str(raw_path)).expanduser()
            if raw_path
            else Path(tempfile.gettempdir()) / f"{ref.slug}-{root}.3mf"
        )
        mesh_findings: list[se_validate.ValidationIssue] = []
        try:
            path = se_printgroup.write_group_mesh(report, out, mesh_findings)
        except se_printing.PrintUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        except ExportError as exc:
            raise BadInput(str(exc)) from exc
        size = path.stat().st_size
        error_findings = [
            f for f in [*report.findings, *mesh_findings] if f.severity == "error"
        ]
        if detail is not None:
            object_names = [n for n, _v, _t in detail.objects]
            what = "one per connected component of the fused root"
        else:
            object_names = [m.block for m in report.exportable]
            what = "members in world pose"
        lines = [
            f"# exported {ref.slug}:{root} → 3MF (print group, intent "
            f"{report.intent}, {len(object_names)} object(s): "
            + ", ".join(object_names)
            + ")",
            f"{path}  ({size:,} bytes)",
            f"build frame: down={se_printing.format_down(report.chosen_down)} "
            f"({_group_frame_origin(report)}) — shared by every object, {what}",
        ]
        if report.search_skipped:
            lines.append(report.search_skipped)
        if detail is not None:
            lines.extend(
                line
                for line in _manufacture_lines(report)
                if line.startswith(("gap ", "cavity ", "elided fasteners"))
            )
        if error_findings:
            lines.append("")
            lines.append(
                "⚠ exported WITH error-severity finding(s) — a file "
                "never leaves without its warnings:"
            )
            lines.append(_findings_table(error_findings))
        return Response(body="\n".join(lines))

    def _render_print_all(self, tree: SeTree) -> str:
        """``view='print'`` with no args — one section per print group,
        then one per fdm-family block outside any group, then a pointer to
        ``view='fab'`` for everything else."""
        grouped = se_printgroup.grouped_blocks(tree)
        names = sorted(
            name
            for name, node in tree.blocks.items()
            if node.template is None
            and name not in grouped
            and (fam := se_modes.family_of(node.mode)) is not None
            and fam.key == "fdm"
        )
        if not names and not grouped:
            return (
                "# view='print' — no fdm-mode block in this design\n"
                "(set_mode block=... mode='fdm/<material>' first, or "
                "view='fab' for the whole fabrication plan)"
            )
        sections = []
        mesh_skipped: list[str] = []
        for root in se_printgroup.group_roots(tree):
            try:
                group = se_printgroup.report_for(
                    tree, root, cad_store_reader=self.store
                )
            except se_printing.PrintUnsupported as exc:
                raise Unsupported(
                    str(exc), next="pip install --force-reinstall 'precis-mcp'"
                ) from exc
            assert group is not None
            sections.append(_render_group_summary(group))
        for name in names:
            try:
                report = se_printing.report_for(
                    tree, name, cad_store_reader=self.store, mesh_checks=False
                )
            except se_printing.PrintUnsupported as exc:
                raise Unsupported(
                    str(exc), next="pip install --force-reinstall 'precis-mcp'"
                ) from exc
            assert report is not None
            if _summary_skips_mesh_checks(report):
                mesh_skipped.append(name)
            sections.append(_render_print_summary(report))
        if mesh_skipped:
            sections.append(_mesh_checks_not_run_line(mesh_skipped))
        return (
            "\n\n".join(sections)
            + "\n\nNext: view='fab' for the whole fabrication plan."
        )

    def _render_fab(self, tree: SeTree) -> str:
        """``view='fab'`` — the design's whole fabrication plan
        (se-print-implementer.md): one row per implementation-bearing
        block, any source, pointing at each row's own handle. Never
        exports itself — every row's handle is the export route."""
        occ = se_bom.design_occurrences(tree)
        grouped = se_printgroup.grouped_blocks(tree)
        rows: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for name in sorted(tree.blocks):
            node = tree.blocks[name]
            if node.template is not None:
                continue
            qty = occ.get(name, 0)
            mode = node.mode
            family = se_modes.family_of(mode)
            if name in grouped and grouped[name] != name:
                continue  # a group member: its group's one row carries it
            if name in grouped:
                # A print group collapses to one row (se-print-in-place-
                # groups.md's fab behaviour, kept by its successor spec).
                try:
                    group = se_printgroup.report_for(
                        tree, name, cad_store_reader=self.store
                    )
                except se_printing.PrintUnsupported as exc:
                    raise Unsupported(
                        str(exc), next="pip install --force-reinstall 'precis-mcp'"
                    ) from exc
                assert group is not None
                key, source = "fdm", str(mode)
                status, handle = _fab_group_cell(group)
            elif mode is None:
                if node.bound_kind == "pcb" and node.bound:
                    # A bound board is its own realization — no mode to
                    # assign; the pcb DRC findings carry the honesty.
                    key, source, status, handle = (
                        "purchase",
                        "pcb",
                        f"bound: pcb:{node.bound}",
                        f"{node.bound} (pcb kind)",
                    )
                else:
                    key, source, status, handle = "unassigned", "—", "—", "set_mode"
            elif family is None:
                key, source = "unknown", mode
                status, handle = "⚠ unknown family — set_mode to repair", "set_mode"
            elif family.key == "purchase":
                key, source = "purchase", mode
                if node.bound_kind in ("component", "part") and node.bound:
                    status = f"bound: {node.bound_kind}:{node.bound}"
                    handle = f"{node.bound} (view='bom')"
                else:
                    status, handle = "no item", "set_binding"
            elif family.key == "atomic":
                key, source = "atomic", mode
                if node.bound_kind == "structure" and node.bound:
                    status = f"bound: {node.bound}"
                    handle = f"view='block' \"block\": {json.dumps(name, ensure_ascii=False, default=str)}"
                else:
                    status, handle = "unbound", "bind_structure / generate"
            elif family.key == "fdm":
                key, source = "fdm", mode
                try:
                    report = se_printing.report_for(
                        tree, name, cad_store_reader=self.store, mesh_checks=False
                    )
                except se_printing.PrintUnsupported as exc:
                    raise Unsupported(
                        str(exc), next="pip install --force-reinstall 'precis-mcp'"
                    ) from exc
                assert report is not None
                status, handle = _fab_fdm_cell(name, mode, report)
            elif not family.implemented:
                key, source = family.key, mode
                status, handle = (
                    "planned, not checked",
                    f"{family.key} — no implementer yet",
                )
            else:  # pragma: no cover - every implemented family is handled above
                key, source, status, handle = family.key, mode, "—", "—"
            counts[key] = counts.get(key, 0) + 1
            rows.append(
                {
                    "block": name,
                    "qty": f"{qty:g}",
                    "source": source,
                    "status": status,
                    "handle": handle,
                }
            )
        if not rows:
            return "# view='fab' — no blocks in this design"
        lines = [
            "# view='fab' — the fabrication plan (one row per "
            "implementation-bearing block)",
            render_agent_table(
                rows, schema=["block", "qty", "source", "status", "handle"]
            ),
            "",
            "totals: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
        ]
        footer = self._bom_cost_mass_footer(tree)
        if footer:
            lines.append(footer)
        return "\n".join(lines)

    def _render_cut(self, ref: Any, args: dict[str, Any] | None) -> str:
        """``view='cut'`` — the flat-pack cut file itself, body only.

        Regenerates the sheet job from the design's ``meta['flatpack']``
        params home (every export regenerates; nothing stores the panels)
        and runs the ``precis.sheet`` exporter for ``args['format']``
        (``svg`` → LightBurn SVG, ``cricut`` → Design Space SVG, ``dxf`` →
        DXF R12 for the Maslow). The notes live in the file's leading
        comment — the SVG ``<!-- -->`` / DXF group-999 the exporters
        write — parts, sheet size, utilisation, the colour→settings
        table and the figures used. A sibling of ``view='export'``'s
        ``render_export``, not a branch inside it."""
        from precis.sheet.dxf import export_dxf
        from precis.sheet.svg_cricut import export_cricut_svg
        from precis.sheet.svg_laser import export_laser_svg
        from precis_se.flatpack import flatpack_box
        from precis_se.flatpack.panels import FlatpackError

        fmt = str((args or {}).get("format") or "").strip().lower()
        if fmt not in ("svg", "dxf", "cricut"):
            raise BadInput(
                f"cut: format {fmt or '(missing)'!r} — one of svg, dxf, cricut",
                next='get {"path": "se/get", "id": "<id>", "view": "cut", "format": "svg"}',
            )
        params = (ref.meta or {}).get("flatpack")
        if not isinstance(params, dict):
            raise BadInput(
                f"se design {ref.slug!r} has no flatpack params — write it "
                "with a flatpack_box op first",
                next='create {"path": "se/put", "id": "<id>", "ops": [{"op": "flatpack_box", "params": {"W": 50, "H": 50, "D": 50}}]}',
            )
        kw = dict(params)
        if kw.get("sheet") is not None:
            kw["sheet"] = tuple(kw["sheet"])
        try:
            fp = flatpack_box(**kw)
        except (FlatpackError, TypeError, KeyError) as exc:
            raise BadInput(
                f"cut: the stored flatpack params for {ref.slug!r} no "
                f"longer rebuild: {exc}",
                next="re-run the flatpack_box op through edit to refresh "
                "meta['flatpack']",
            ) from exc
        job = fp.job
        if fmt == "dxf":
            return export_dxf(job).text
        if fmt == "cricut":
            return export_cricut_svg(job).text
        return export_laser_svg(job).text

    # ── delete ───────────────────────────────────────────────────────
    def delete(self, *, id: str | int | None = None, **_kw: Any) -> Response:
        if id is None or not str(id).strip():
            raise BadInput(
                'destroy {"path": "se/delete"} requires id= (the design slug)'
            )
        ref = self.store.get_ref(kind="se", id=str(id).strip())
        if ref is None:
            raise persist.design_not_found(self.store, str(id).strip())
        # gr459058: the retire cascades to the structures this design's
        # blocks minted/bound, except ones another live design still binds
        # or the (undecided) building-block promotion protects.
        n, retired, kept = persist.retire_design(self.store, ref.id)
        body = f"retired se design '{ref.slug}' ({n} block(s))"
        if retired:
            body += f"\n\nretired {len(retired)} bound structure(s): " + ", ".join(
                retired
            )
        if kept:
            body += f"\n\n{len(kept)} structure(s) stay live:\n" + "\n".join(
                f"  {s} ({why})" for s, why in sorted(kept.items())
            )
        return Response(body=body)

    # ── tag ──────────────────────────────────────────────────────────
    def tag(
        self,
        *,
        id: Any = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """The shared ref-level tag op, plus the ``STATUS:done`` soft
        finish gate (S4, gr516957): marking a design done appends the
        finish check — parts with no ``principles`` note, connects with
        no ``params.leaf`` — to the ack. Warnings, never a refusal; a
        gate crash must not turn a landed tag into a raised call
        (:meth:`_reply_digest`'s posture)."""
        resp = super().tag(id=id, add=add, remove=remove, **_kw)
        if not any(str(t).strip().upper() == "STATUS:DONE" for t in add or []):
            return resp
        try:
            from precis.utils.slug_ref import resolve_live_slug_ref

            ref = resolve_live_slug_ref(self.store, kind="se", id=id)
            warn = se_dtree_hints.finish_warnings(persist.load_tree(self.store, ref.id))
            if warn:
                resp = replace(resp, body=resp.body + "\n\n" + warn)
        except Exception as exc:
            log.warning("se: finish gate failed for %r: %s", id, exc)
        return resp

    # ── link ─────────────────────────────────────────────────────────
    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add/remove a typed relation from this design to another ref —
        the quest/todo it serves (``rel='serves'``), a sibling variant
        (``rel='related-to'``), a motivating paper (``rel='cites'``); any
        registered relation works (gr332020: designs must not live outside
        the ref graph). The reserved virtual ``rel='parent'`` is folder
        placement — a ``refs.parent_id`` write, never a stored link.
        ``view='links'`` renders the graph both directions."""
        from precis.handlers._placement import RESERVED_PARENT_REL, place_ref
        from precis.handlers._slug_ref_shared import resolve_live_slug_ref
        from precis.utils.link_tag_ops import (
            apply_link_ops,
            format_link_tag_ack,
            require_link_target,
            validate_link_mode,
        )

        if rel == RESERVED_PARENT_REL:
            ref = resolve_live_slug_ref(self.store, kind="se", id=str(id).strip())
            return place_ref(self.store, kind="se", ref=ref, target=target, mode=mode)
        target = require_link_target("se", target)
        validate_link_mode(mode)
        ref = resolve_live_slug_ref(self.store, kind="se", id=str(id).strip())
        n_added, n_removed, proposals = apply_link_ops(
            self.store,
            ref.id,
            link=target if mode == "add" else None,
            unlink=target if mode == "remove" else None,
            rel=rel,
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.spec.kind,
                ref_label=str(ref.slug),
                n_links_added=n_added,
                n_links_removed=n_removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # ── search ───────────────────────────────────────────────────────
    def search(
        self,
        *,
        q: str | None = None,
        mode: str | None = None,
        page_size: int = 20,
        wants: dict[str, Any] | None = None,
        compose: dict[str, Any] | str | None = None,
        **_kw: Any,
    ) -> Response:
        # Ranked library search (blocktree-library-build-plan.md §Slice 4)
        # and the composition proposer (port-pose-and-composition-search.md,
        # precis_se.compose): `wants=` / `compose=` make `q=` optional —
        # with one, the card search narrows the CANDIDATE designs; a narrow
        # to zero falls back to the whole library and says so, rather than
        # reading as "no matches" (this surface is never a strict filter).
        # Checked before the q-only BadInput below, on purpose — that guard
        # is unchanged for the plain-search caller.
        if wants is not None or compose is not None:
            narrowed_slugs: set[str] | None = None
            narrow_note = ""
            if q is not None and str(q).strip():
                # Resolve once here — ``_card_search`` never embeds
                # (gr614312).
                query_vec = None
                if (mode or "").strip().lower() != "lexical":
                    query_vec = embed_query(self.embedder, str(q))
                triples = self._card_search(
                    str(q), query_vec=query_vec, mode=mode, page_size=500
                )
                slugs = {ref.slug for _b, ref, _s in triples}
                if slugs:
                    narrowed_slugs = slugs
                    narrow_note = f"(q={q!r} narrowed to {len(slugs)} design(s))"
                else:
                    narrow_note = (
                        f"(q={q!r} matched no designs — showing the whole library)"
                    )
            return Response(
                body=se_library.render_search(
                    self.store,
                    wants=wants,
                    compose=compose,
                    q=q,
                    narrowed_slugs=narrowed_slugs,
                    narrow_note=narrow_note,
                    page_size=page_size,
                )
            )
        if q is None or not str(q).strip():
            raise BadInput(
                'search {"t": "se"} requires q=',
                next='search {"t": "se", "q": "caster fork wheel"}',
            )
        # Resolve once here — ``_card_search`` never embeds (gr614312).
        query_vec = None
        if (mode or "").strip().lower() != "lexical":
            query_vec = embed_query(self.embedder, str(q))
        triples = self._card_search(
            str(q), query_vec=query_vec, mode=mode, page_size=page_size
        )
        if not triples:
            return Response(
                body=f"no se designs match {q!r}\n\n"
                "Next: widen with mode='semantic', or add a 'description' "
                "to a design so it's findable by purpose."
            )
        lines = [f"# {len(triples)} se design(s) for {q!r}"]
        for _block, ref, _score in triples:
            desc = (ref.meta or {}).get("description") or ""
            lines.append(f"- {ref.slug}  {ref.title}  {desc}".rstrip())
        return Response(body="\n".join(lines))

    def _card_search(
        self,
        q: str,
        *,
        query_vec: list[float] | None,
        mode: str | None,
        page_size: int,
    ) -> list[Any]:
        """``query_vec`` arrives caller-resolved: ``None`` here means the
        lexical leg, never "embed now" — a retry inside this helper would
        hand the store a vector the caller's ``scores_are_distances`` flag
        doesn't know about (gr614312)."""
        if not (q and q.strip()):
            return []
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        return self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind="se",
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
            card_kinds=("card_combined",),
        )

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        page_size: int = 10,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        # Resolve the vector here so the distance flag knows whether
        # the semantic leg ran (gr614312 — distances become similarity).
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        elif query_vec is None:
            query_vec = embed_query(self.embedder, q)
        triples = self._card_search(
            q, query_vec=query_vec, mode=mode, page_size=page_size
        )
        is_distance = scores_are_distances(mode, query_vec)
        self.store.chunks.bump_salience([b.id for b, _r, _s in triples])
        out: list[SearchHit] = []
        for block, ref, score in triples:
            text = (getattr(block, "text", "") or "").strip()
            preview = text if len(text) <= 200 else text[:199].rstrip() + "…"
            out.append(
                SearchHit(
                    score=(
                        distance_as_similarity(score) if is_distance else float(score)
                    ),
                    kind="se",
                    title=ref.title or ref.slug or "",
                    preview=preview,
                    slug=ref.slug,
                    ref_id=ref.id,
                    dedupe_key=f"se:{ref.slug or ref.id}",
                )
            )
        return out

    # ── helpers ──────────────────────────────────────────────────────
    def _render_list(self) -> Response:
        refs = self.store.list_refs(kind="se", order_by="id_desc", limit=50)
        if not refs:
            return Response(
                body='no se designs yet\n\nNext: create {"path": "se/put", "id": "caster1", "text": "{\\"ops\\":[{\\"op\\":\\"add_block\\",\\"name\\":\\"fork\\"}]}"}'
            )
        lines = [f"# {len(refs)} se design(s)"]
        for r in refs:
            desc = (r.meta or {}).get("description") or ""
            lines.append(f"- {r.slug}  {desc}".rstrip())
        return Response(body="\n".join(lines))


# ── payload / rendering (module-level, no store access) ────────────────


def _payload(text: str | None, args: dict[str, Any] | None) -> dict[str, Any]:
    if args:
        return dict(args)
    if text and text.strip():
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BadInput(f"se payload must be JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise BadInput("se payload must be a JSON object {description?, ops}")
        return obj
    return {}


#: The only top-level keys ``put`` consumes.
_PUT_PAYLOAD_KEYS = frozenset({"description", "ops", "scenario", "prefunits"})


def _vet_scenario(store: Any, raw: Any) -> str | None:
    """``put``'s ``scenario`` key → a scenario id that exists, or ``None``
    when the caller didn't name one.

    se's first rental of the shared design core
    (:mod:`precis.design.scenarios`, docs/backlog/design-state-core.md —
    rented exactly as the cad kernel is, no new kind and no verb of its
    own). Checked here, before anything is written, because an unknown
    scenario id would otherwise land as a silent no-governance design: the
    whole point of the scenario is that validate can say which production
    context its verdict assumed."""
    if raw is None:
        return None
    scenario_id = str(raw).strip()
    if not scenario_id:
        return None
    if design_scenarios.get_scenario(store, scenario_id) is None:
        known = " | ".join(
            s.scenario_id for s in design_scenarios.list_scenarios(store)
        )
        raise BadInput(
            f"unknown scenario {scenario_id!r} — known: {known}",
            next='create {"path": "se/put", "id": "caster1", "text": "{\\"scenario\\": \\"prototype\\", \\"ops\\": [...]}"}',
        )
    return scenario_id


def _scenario_line(store: Any, ref_id: int) -> str:
    """The one-line "which production context governed this verdict"
    header carried by ``view='validate'`` and ``view='drc'``.

    No scenario is a real answer, not a gap to paper over (design-state-
    core.md item 3): a design sketched before anyone decided how many to
    build has none, and the honest line says so rather than implying a
    default governed the run."""
    scenario = design_scenarios.design_scenario(store, ref_id)
    if scenario is None:
        return (
            "scenario: none chosen — no production context governed these "
            "checks (set one with put's scenario= key)"
        )
    bits = [f"scenario: {scenario.scenario_id}"]
    if scenario.quantity is not None:
        bits.append(f"{scenario.quantity} off")
    env = scenario.service_environment
    if env is not None:
        bits.append(
            f"lifetime checks {'ON' if scenario.lifetime_checks else 'off'} "
            f"({env.env_id})"
        )
    if scenario.objective_weights:
        weights = ", ".join(
            f"{k} {v:g}" for k, v in sorted(scenario.objective_weights.items())
        )
        bits.append(f"weights: {weights}")
    return " · ".join(bits)


def _envelope_revision_line(store: Any, ref_id: int) -> str:
    """The "scored under envelope revision N" header line beside
    :func:`_scenario_line` in ``view='validate'`` and ``view='drc'``
    (design-state-core.md item 5): a verdict copied out of this view can
    later be checked against :func:`precis.design.history.current_revision`
    and read as stale once an envelope has tightened since."""
    log_rows = design_history.revision_log(store, ref_id)
    if not log_rows:
        return "envelope revision: 0 (no envelope tightened since creation)"
    last = log_rows[-1]
    why = f" — last: {last['reason']}" if last.get("reason") else ""
    return f"envelope revision: {int(last['revision'])}{why}"


#: Design-history ops (design-state-core.md item 5): edit-only, each the
#: sole op of its call, intercepted by :meth:`SeHandler._edit_impl` before
#: the op table — like ``restore_revision``, they act on the design's
#: history (snapshot, restore, branch), not on its tree.
_HISTORY_OPS = ("restore_revision", "checkpoint", "restore", "pin")

#: Checkpoint labels under this prefix are the per-save revision snapshots
#: :func:`_record_revision` writes; a named checkpoint may not take one.
_REV_LABEL_PREFIX = "rev-"


def _opt_text(raw: Any) -> str | None:
    """A stripped string, or ``None`` for absent/blank."""
    text = str(raw).strip() if raw is not None else ""
    return text or None


def _checkpoint_label(op: dict[str, Any], slug: Any) -> str:
    """``checkpoint``/``restore``'s ``label``, vetted: non-empty and not in
    the ``rev-`` namespace the revision snapshots own."""
    label = _opt_text(op.get("label"))
    if label is None:
        raise BadInput(
            f"{op.get('op')} needs a 'label'",
            next=f"{render_verb('edit', 'se', id=str(slug), ops=[{'op': op.get('op'), 'label': 'before-fork-swap'}])}",
        )
    if label.startswith(_REV_LABEL_PREFIX):
        raise BadInput(
            f"checkpoint label {label!r} is reserved — 'rev-N' labels are the "
            "per-save revision snapshots (restore one with restore_revision)"
        )
    return label


def _headline_text(headline: Mapping[str, Any]) -> str:
    """One line of headline numbers, in a fixed key order."""
    if not headline:
        return "no headline recorded"
    return ", ".join(f"{k} {_fmt_headline(v)}" for k, v in sorted(headline.items()))


def _fmt_headline(value: Any) -> str:
    return f"{value:g}" if isinstance(value, float) else str(value)


def _render_branch_result(
    result: Any, parent_slug: str, branch_slug: str, parent_headline: Mapping[str, Any]
) -> str:
    """``pin``'s reply: the :class:`~precis.design.history.BranchResult` as
    a comparison table — headline per side and the delta — plus the
    ``infeasible`` verdict and how to reach both designs."""
    lines = [
        f"# se design '{parent_slug}' pinned → branch '{branch_slug}' "
        f"(branch #{result.branch_id})",
        "",
        f"reason: {result.reason}",
        "",
        f"| headline | {parent_slug} | {branch_slug} | delta |",
        "|---|---|---|---|",
    ]
    keys = sorted(set(parent_headline) | set(result.headline))
    for key in keys:
        was = parent_headline.get(key)
        now = result.headline.get(key)
        delta = result.delta_vs_parent.get(key)
        if delta is None:
            shown = "—"
        elif "delta" in delta:
            pct = delta.get("pct")
            shown = f"{_fmt_headline(delta['delta'])}" + (
                f" ({pct:+.1f}%)" if pct is not None else ""
            )
        else:
            shown = "changed"
        lines.append(
            f"| {key} | {'—' if was is None else _fmt_headline(was)} | "
            f"{'—' if now is None else _fmt_headline(now)} | {shown} |"
        )
    lines.append("")
    if result.infeasible:
        lines.append(
            f"infeasible: {result.infeasible['what_broke']} "
            f"(constraint: {result.infeasible['which_constraint']})"
        )
    else:
        lines.append("feasible: the pin introduced no new validate error")
    lines += [
        "",
        f"both designs stay live: {render_verb('get', 'se', id=parent_slug)} · "
        f"{render_verb('get', 'se', id=branch_slug)} · view='branches' on either",
    ]
    return "\n".join(lines)


def _blocks_by_uid(tree: SeTree) -> dict[int, dict[str, Any]]:
    """``{uid: block as tree_to_json serialises it}`` — the unit
    ``view='diff'`` compares."""
    return {
        int(b["uid"]): b
        for b in persist.tree_to_json(tree)["blocks"]
        if b.get("uid") is not None
    }


def _short(value: Any, limit: int = 60) -> str:
    """A diff cell: the value's repr, cut to ``limit`` characters."""
    text = "none" if value is None else repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _envelope_marks(tree: SeTree) -> dict[int, tuple[str, str | None]]:
    """``{uid: (label, envelope)}`` for every ordinary block that has a
    uid — the before/after evidence :func:`_mint_tightenings` compares.
    Instances are skipped: their envelope lives on the template, which is
    itself an ordinary block in this map."""
    return {
        int(node.uid): (name, node.envelope)
        for name, node in tree.blocks.items()
        if node.uid is not None and node.template is None
    }


def _mint_tightenings(
    store: Any,
    ref_id: int,
    before: dict[int, tuple[str, str | None]],
    tree: SeTree,
    *,
    conn: Any,
    set_by: str,
) -> list[int]:
    """Mint one envelope revision per surviving block whose envelope was
    replaced by a different non-null one in this save; return the
    revisions minted, oldest first.

    "Tightening" is read as *any* replacement of a set envelope, not only a
    geometrically contained one: a cad DSL envelope has no cheap
    containment test, and the revision exists so a stale result is
    detectable — over-minting costs a re-score, under-minting trusts a
    stale one. A block added in this save mints nothing (no result was
    ever scored against it), and a cleared envelope (``null``) mints
    nothing (dropping a constraint cannot make a feasible result
    infeasible). Runs after ``save_tree`` so every block carries its uid,
    and before :func:`_record_revision` so the ``rev-N`` snapshot records
    the revision it was saved under."""
    minted: list[int] = []
    for uid, (name, envelope) in _envelope_marks(tree).items():
        prior = before.get(uid)
        if prior is None or envelope is None or envelope == prior[1]:
            continue
        was = prior[1] if prior[1] is not None else "none"
        minted.append(
            design_history.mint_envelope_revision(
                store,
                ref_id,
                reason=f"{name}: {was} -> {envelope}",
                block_uid=uid,
                set_by=set_by,
                conn=conn,
            )
        )
    return minted


def _tightening_echo(minted: list[int]) -> str | None:
    """The reply line a save that tightened an envelope ends with, or
    ``None`` when nothing tightened."""
    if not minted:
        return None
    revs = ", ".join(str(r) for r in minted)
    return (
        f"envelope revision {minted[-1]} (minted: {revs}) — results scored "
        "under an earlier revision are now stale; see view='validate'"
    )


def _record_revision(
    store: Any,
    ref_id: int,
    *,
    ops: list[dict[str, Any]],
    conn: Any,
    turn: str | None = None,
) -> int:
    """Record this save as the design's next revision (design-workbench-
    web.md slice 2): a ``design_checkpoints`` snapshot labelled ``rev-<N>``
    plus a ``design_revisions`` row pointing at it, carrying ``ops``
    verbatim. Returns N.

    se persists by retire-all/reinsert-all with no version column, so the
    snapshot IS the scene-at-N — and it is taken by re-reading the rows
    just written through the save's own ``conn`` rather than serialising
    the in-memory tree: the rows are canonical where the tree is not
    (connect endpoints sorted, note timestamps stamped), and a revert
    (``load_checkpoint`` → :func:`persist.tree_from_json` →
    :func:`persist.save_tree`) must reproduce exactly what
    :func:`persist.load_tree` would have shown. N is one past the
    recorded count, not a column on the design: the ledger is the
    counter, and ``UNIQUE (ref_id, rev)`` makes two concurrent saves
    collide loudly rather than share a number. Same transaction as the
    save — the revision never outlives a rolled-back tree.
    """
    rev = len(design_history.list_revisions(store, ref_id, conn=conn)) + 1
    snapshot = persist.load_tree(store, ref_id, conn=conn)
    checkpoint = design_history.save_checkpoint(
        store,
        ref_id,
        label=f"rev-{rev}",
        payload=persist.tree_to_json(snapshot),
        headline={"rev": rev, "blocks": len(snapshot.blocks)},
        conn=conn,
    )
    design_history.record_revision(
        store,
        ref_id,
        rev=rev,
        ops=ops,
        turn=turn,
        checkpoint_id=checkpoint.id,
        conn=conn,
    )
    return rev


def _materialize_states(
    store: Any, ref_id: int, tree: SeTree, *, conn: Any, set_by: str
) -> None:
    """Write this call's ``declare_states``/``declare_transitions``/
    ``set_current_state`` ops (:mod:`precis_se.ops`) into the shared
    design-core tables (:mod:`precis.design.states`) — blocktree slice 2's
    second rental of the shared design core, the same posture as
    :func:`_vet_scenario`.

    Deliberately run *after* ``persist.save_tree`` (both ``put`` and
    ``edit`` call this once the save has returned, in the same
    transaction) because the shared tables key on ``block_uid``, which
    only exists once that save has minted or adopted one for every block —
    ``node.pending_states``/``pending_transitions``/
    ``pending_current_state`` (set by the three ops, ``None`` when none of
    them ran for that block) is exactly the payload this was waiting to
    write. States land before transitions before current-state, block by
    block: a call that declares states and transitions (or poses into a
    just-declared state) for the same block in one shot must see its own
    new states already written before its transitions' endpoints are
    checked against the shared FK, or before ``set_current_state`` can
    validate against them."""
    for node in tree.blocks.values():
        if (
            node.pending_states is None
            and node.pending_transitions is None
            and node.pending_current_state is None
            and node.pending_state_poses is None
        ):
            continue
        assert node.uid is not None, (
            "save_tree mints a uid for every block before this runs"
        )
        uid: int = node.uid
        if node.pending_states is not None:
            states = [
                design_states.BlockState(
                    block_uid=uid,
                    name=s["name"],
                    envelope=s["envelope"],
                    port_pose_overrides=s["port_pose_overrides"],
                    descr=s["descr"],
                    occupancy=s.get("occupancy"),
                )
                for s in node.pending_states
            ]
            try:
                design_states.set_states(store, ref_id, uid, states, conn=conn)
            except design_states.StateError as exc:
                raise BadInput(f"declare_states: {exc}") from exc
        if node.pending_transitions is not None:
            # Slice 5 (blocktree-library-build-plan.md): a 'reaction'
            # transition's driver_ref is a claim about a bonded-state
            # PRODUCT — the whole point of pointing it at an rxn slug is
            # the precedent read (precis_se.precedent). A slug that does
            # not resolve is refused here, loudly, in the same transaction
            # as the rest of this edit — never stored as a dangling label.
            for t in node.pending_transitions:
                if t["driver_kind"] != "reaction":
                    continue
                slug = t["driver_ref"]
                if not slug:
                    raise BadInput(
                        "declare_transitions: a driver_kind='reaction' "
                        "transition needs driver_ref=<rxn slug> — "
                        'create {"path": "rxn/put", "id": "<slug>", "rxn_smiles": "<rxn_smiles>"} first'
                    )
                if store.get_ref(kind="rxn", id=slug) is None:
                    raise BadInput(
                        f"declare_transitions: driver_ref {slug!r} does not "
                        f"resolve to an rxn — {render_verb('put', 'rxn', id=slug, rxn_smiles='<rxn_smiles>')}"
                        " first"
                    )
            transitions = [
                design_states.Transition(
                    block_uid=uid,
                    from_state=t["from_state"],
                    to_state=t["to_state"],
                    driver_kind=t["driver_kind"],
                    driver_ref=t["driver_ref"],
                    params=t["params"],
                    requires=t.get("requires") or {},
                )
                for t in node.pending_transitions
            ]
            try:
                design_states.set_transitions(
                    store, ref_id, uid, transitions, conn=conn
                )
            except design_states.StateError as exc:
                raise BadInput(f"declare_transitions: {exc}") from exc
        if node.pending_current_state is not None:
            # No StateError to catch here — set_current_state itself never
            # raises one (design/states.py); an unknown state name would
            # otherwise surface as a raw FK violation, so the known names
            # are checked here instead, se's own rejection-message style
            # (name what IS declared).
            declared = {
                s.name for s in design_states.states_for(store, ref_id, uid, conn=conn)
            }
            if node.pending_current_state not in declared:
                known = ", ".join(sorted(declared)) or "(none — declare_states first)"
                raise BadInput(
                    f"set_current_state: block {node.name!r} has no state "
                    f"{node.pending_current_state!r} — declared: {known}"
                )
            design_states.set_current_state(
                store,
                ref_id,
                uid,
                node.pending_current_state,
                set_by=set_by,
                conn=conn,
            )
        if node.pending_state_poses is not None:
            # A station settle's output (relax_chain state={...}) — the one
            # writer of the derived pose slot. After the states, so a call
            # that declares stations and settles one in one shot stores the
            # pose on the row it just made.
            for state_name, pose in node.pending_state_poses.items():
                try:
                    design_states.set_state_pose(
                        store, ref_id, uid, state_name, pose, conn=conn
                    )
                except design_states.StateError as exc:
                    raise BadInput(f"relax_chain(state=): {exc}") from exc


def _refuse_empty_replace(store: Any, existing: Any, slug: str) -> None:
    """A ``put`` whose op list is empty must not silently turn a populated
    design into an empty one. The shape reaches here two ways — a caller
    passing ``text='{"ops": []}'`` and, more often, a caller whose ops
    never arrived (an ``ops=`` kwarg the MCP ``put`` schema does not carry
    is dropped before dispatch). Either way the design's blocks are the
    evidence, so refuse while they exist; a design with no blocks may be
    re-put empty (an unfilled design is a legitimate first save)."""
    live = persist.load_tree(store, existing.id)
    if not live.blocks:
        return
    raise BadInput(
        f"{render_verb('put', 'se', id=slug)} with no ops would replace a "
        f"{len(live.blocks)}-block design with an empty one — put is a full "
        "replace and the ops list arrived empty (an ops= kwarg is not part of "
        "put's schema; the ops go in text= as JSON). To add to the design use "
        "edit; to start over, delete it first",
        next=(
            f"{render_verb('edit', 'se', id=slug, text='{"ops":[{"op":"add_block","name":"hub"}]}')}"
            f" · {render_verb('delete', 'se', id=slug)}"
        ),
    )


def _vet_put_payload(payload: dict[str, Any]) -> None:
    """Reject an unrecognised top-level ``put`` payload shape loudly,
    before any op is applied or anything is written — ``put`` is a full
    replace, so a payload that isn't the ``{description?, ops}`` shape
    (e.g. a caller's own ``{blocks, connects}`` sketch, mistaken for se's
    op-list vocabulary) must never be quietly discarded as a no-op replace
    that empties a real design (gripe 334778)."""
    strays = sorted(set(payload) - _PUT_PAYLOAD_KEYS)
    if strays:
        known = " | ".join(sorted(_PUT_PAYLOAD_KEYS))
        raise BadInput(
            f'create {{"path": "se/put"}} payload has unrecognised key(s) '
            f"{', '.join(strays)} — valid top-level keys: {known}. put is "
            "a full replace, so an unrecognised shape is rejected rather "
            "than silently emptying the design"
        )


def _card_text(title: str, description: str, tree: SeTree) -> str:
    """The one embeddable summary per design — title + block names + every
    block's desc/use text + the design's own description, so
    ``search(kind='se')`` lands on intent."""
    names = ", ".join(sorted(tree.blocks)) or "(no blocks yet)"
    bits = [b.descr for b in tree.blocks.values() if b.descr]
    bits += [b.use for b in tree.blocks.values() if b.use]
    port_bits = [
        f"{port.name}({', '.join(port.roles)})" if port.roles else port.name
        for block in tree.blocks.values()
        for port in block.ports.values()
    ]
    intent = f" {description}" if description else ""
    body = f" {' '.join(bits)}" if bits else ""
    ports = f" Ports: {', '.join(port_bits)}." if port_bits else ""
    return (
        f"{title} (structural envelope design).{intent} Blocks: {names}.{body}{ports}"
    )


def _fmt_envelope(env: str) -> str:
    """Listing form of a stored envelope: same cad-DSL text, every number
    trimmed to 6 significant digits. Storage keeps full ``repr`` precision
    (lossless re-parse), which leaks Å→m float noise into the view —
    ``h3.3329300000000004e-09`` next to ``r1.41053e-09`` (gr345300). A
    non-DSL envelope (or an unparseable one) is shown verbatim."""
    try:
        spec = cad_dsl.parse(env)
    except Exception:
        return env
    trimmed = {k: float(f"{v:.6g}") for k, v in spec.params.items()}
    return cad_dsl.format_spec(cad_dsl.ShapeSpec(spec.alias, trimmed))


def _fmt3(v: list[float]) -> str:
    return ", ".join(f"{x:g}" for x in v)


def _array_label(spec: dict[str, Any]) -> str:
    """The compact array marker on a tree/block line — e.g.
    ``×6 polar r=0.04 axis=[0, 0, 1]`` / ``×10 linear pitch=0.005
    axis=[0, 0, 1]`` (metres)."""
    axis = spec.get("axis") or [0.0, 0.0, 1.0]
    if spec.get("kind") == "linear":
        return (
            f"×{spec.get('count')} linear pitch={spec.get('pitch'):g} "
            f"axis=[{_fmt3(axis)}]"
        )
    return f"×{spec.get('count')} polar r={spec.get('radius'):g} axis=[{_fmt3(axis)}]"


#: Atomic-mode dof kinds, abbreviated for the one-line tree marker.
_DOF_ABBR = {"rotational": "rot", "translational": "trans"}


def _dof_marker(dof: dict[str, Any] | None) -> str:
    if not dof:
        return ""
    kind = str(dof.get("kind") or "?")
    return f"[{_DOF_ABBR.get(kind, kind)}]"


def _fmt_expected(element: str | None, hybridization: str | None) -> str:
    """The ``expected`` cell of a ports table — the chemistry an atomic
    port demands of the atom it will attach to."""
    bits = [b for b in (element, hybridization) if b]
    return " ".join(bits) if bits else "—"


def _fmt_bound(port: PortSpec) -> str:
    """The port→atom map cell (:class:`~precis_se.ops.PortSpec`'s
    ``bound_design``/``bound_atom`` — the "one fact, two projections"
    port's atom-side half, set by ``bind_structure``). ``axis_atom``/
    ``phase_atom`` (R1, docs/backlog/port-rotation-and-lever-composition.md)
    ride along when the port was mapped with the object form — the frame
    references a measured ``rot`` came from."""
    if not (port.bound_design and port.bound_atom):
        return "—"
    cell = f"{port.bound_design}:{port.bound_atom}"
    if port.axis_atom and port.phase_atom:
        cell += f" (axis={port.axis_atom} phase={port.phase_atom})"
    return cell


#: The atomic mode's own port columns, appended to a ports table only
#: when :func:`_shows_atomic_ports` says something fills them.
_ATOMIC_PORT_SCHEMA = ("expected", "bound")

#: The port-pose column, appended on the same conditional rule as
#: :data:`_ATOMIC_PORT_SCHEMA`: a design whose ports carry no pose (the
#: common case — the slot is nullable by design) renders exactly as it did
#: before this column existed, rather than growing a column of dashes.
_POSE_PORT_SCHEMA = ("pose",)


def _shows_atomic_ports(ports: Iterable[PortSpec]) -> bool:
    """Whether a ports table should carry the two atomic columns —
    mode-scoped help (nm-se-merge.md): a frame of bolted extrusions must
    not grow ``expected``/``bound`` columns of dashes, and an atomic
    design must not hide its chemistry."""
    return any(
        p.expected_element or p.expected_hybridization or p.bound_design for p in ports
    )


def _shows_port_poses(ports: Iterable[PortSpec]) -> bool:
    """Whether a ports table should carry the ``pose`` column — the same
    mode-scoped rule the atomic two get: the slot is nullable on purpose
    (:class:`~precis.blocktree.types.Port`), so a design that never filled
    it must not grow a column of dashes."""
    return any(p.pose is not None for p in ports)


def _fmt_port_pose(port: PortSpec) -> str:
    """The ``pose`` cell — the port's OWN origin (and frame, when it has
    one) in the block's local frame, EACH with its own provenance (R1,
    docs/backlog/port-rotation-and-lever-composition.md: ``pose_source``
    and ``rot_source`` are independent stamps, so they render right next
    to the value they each describe), e.g. ``[0, 0, 0.004] · declared rot
    [0, 1.5708, 0] · bound``. ``rot`` is omitted rather than printed as
    zeros when the port carries none: unrotated and "no rotation stated"
    mean the same thing, unlike ``pose``, whose absence is exactly what
    the dash is there to report."""
    if port.pose is None:
        return "—"
    cell = f"{format_vector(port.pose, 'length')} · {port.pose_source or '?'}"
    if port.rot is not None:
        cell += f" rot {format_vector(port.rot, 'angle')} · {port.rot_source or '?'}"
    return cell


def _port_cells(port: PortSpec, *, atomic: bool, posed: bool = False) -> dict[str, str]:
    """One ports-table row's cells for ``port``. The atomic two and the
    pose one ride along only when the table declares them — a row key
    outside the schema would still reach the JSON backend, which ignores
    ``schema``."""
    cells = {
        "port": port.name,
        "roles": ", ".join(port.roles) or "—",
        "direction": f"[{_fmt3(port.direction)}]" if port.direction else "—",
        "annotations": json.dumps(port.annotations) if port.annotations else "—",
    }
    if posed:
        cells["pose"] = _fmt_port_pose(port)
    if atomic:
        cells["expected"] = _fmt_expected(
            port.expected_element, port.expected_hybridization
        )
        cells["bound"] = _fmt_bound(port)
    return cells


#: The ``fidelity=<word>`` claim a generated block's stored ``desc``
#: carries — rewritten at render time when the bound structure relaxed
#: past the generator's own tier (see :func:`_desc_with_relax`).
_FIDELITY_TOKEN = re.compile(r"\bfidelity=\w+")


def _desc_with_relax(descr: str, lr: dict[str, Any] | None) -> str:
    """Render a block desc's ``fidelity=`` claim against the bound
    structure's recorded last relax — ``fidelity=xtb, converged, max_force
    0.03 eV/Å`` instead of the generator's ``fidelity=stick``. The stored
    provenance itself is untouched (``view='block'``'s ``## generated``
    section still shows it verbatim); this only upgrades the *read* so a
    summary no longer states the preview tier once a real relax rung
    exists. A desc without a ``fidelity=`` claim gains the clause
    appended; ``None`` / absent last_relax leaves the text alone."""
    if not isinstance(lr, dict) or not lr.get("rung"):
        return descr
    state = "converged" if lr.get("converged") else "non-converged"
    clause = f"fidelity={lr['rung']}, {state}"
    if lr.get("max_force") is not None:
        clause += f", max_force {lr['max_force']:g} eV/Å"
    if _FIDELITY_TOKEN.search(descr):
        return _FIDELITY_TOKEN.sub(clause, descr, count=1)
    return f"{descr}; {clause}"


def _bound_last_relax(store: Any, node: SeBlock) -> dict[str, Any] | None:
    """``meta['last_relax']`` of the structure a block binds — the CURRENT
    relax state of its stored atoms, versus the generator's ``fidelity=``
    claim frozen into ``desc`` at mint time. ``None`` when unbound or the
    slug does not resolve (degrades silently, like
    :func:`_generated_section`)."""
    if node.bound_kind != "structure" or not node.bound or store is None:
        return None
    try:
        ref = store.get_ref(kind="structure", id=node.bound)
    except Exception:
        return None
    lr = (getattr(ref, "meta", None) or {}).get("last_relax") if ref else None
    return lr if isinstance(lr, dict) else None


def _block_line(
    tree: SeTree,
    node: SeBlock,
    relax_states: Mapping[str, dict[str, Any] | None] | None = None,
) -> str:
    # AUTHORED (parent-frame) value only — this is the byte-exact argument
    # ``set_pose`` round-trips (precis_se.ops.SeBlock.local_pose/local_rot
    # docstring). Printing the composed WORLD ``node.pose``/``node.rot``
    # here would be a copy-paste trap: a reader pastes the tree-view number
    # back into ``set_pose`` and the block moves a second time. See
    # ``_render_tree``'s header line for the frame legend, and
    # ``view='block'`` for the composed world placement when it differs.
    parts = [node.name]
    if node.template and node.array:
        parts.append(f"(array of {node.template} {_array_label(node.array)})")
    elif node.template:
        parts.append(f"(instance of {node.template})")
    env = effective_envelope(tree, node)
    if env:
        marker = f" (from {node.template})" if node.template else ""
        parts.append(f"env={_fmt_envelope(env)}{marker}")
    parts.append(f"pose={format_vector(node.local_pose, 'length')}")
    if any(node.local_rot):
        parts.append(f"rot={format_vector(node.local_rot, 'angle')}")
    dof = effective_dof(tree, node)
    if dof:
        marker = f" (from {node.template})" if node.template else ""
        parts.append(f"{_dof_marker(dof)}{marker}")
    n_ports = len(effective_ports(tree, node))
    if n_ports:
        parts.append(f"[{n_ports} port{'s' if n_ports != 1 else ''}]")
    if node.descr:
        lr = (
            (relax_states or {}).get(node.bound)
            if node.bound_kind == "structure" and node.bound
            else None
        )
        parts.append(f"— {_desc_with_relax(node.descr, lr)}")
    return "  ".join(parts)


def _sibling_order(tree: SeTree, names: list[str]) -> list[str]:
    """Order one sibling group along its connects, not the alphabet
    (gr334772: a linear chain printed anchor_a, anchor_b, azo, rod_a,
    rod_b and left the reader to re-derive the physical order from
    poses). Connects between two blocks of the group are edges; each
    connected component is walked from its lowest-pose end (a chain's
    degree-1 endpoint when it has one), neighbours by pose; components
    come out lowest-pose first; blocks with no connect in the group
    follow alphabetically. Alphabetical when nothing connects."""
    group = set(names)
    adj: dict[str, set[str]] = {n: set() for n in names}
    for c in tree.connects:
        if c.a_block in group and c.b_block in group and c.a_block != c.b_block:
            adj[c.a_block].add(c.b_block)
            adj[c.b_block].add(c.a_block)
    if not any(adj.values()):
        return sorted(names)

    def _pos(n: str) -> tuple[float, float, float, str]:
        x, y, z = tree.blocks[n].pose
        return (float(x), float(y), float(z), n)

    ordered: list[str] = []
    seen: set[str] = set()
    connected = sorted((n for n in names if adj[n]), key=_pos)
    for start in connected:
        if start in seen:
            continue
        component = {start}
        frontier = [start]
        while frontier:
            n = frontier.pop()
            for m in adj[n]:
                if m not in component:
                    component.add(m)
                    frontier.append(m)
        ends = [n for n in component if len(adj[n]) == 1]
        head = min(ends or component, key=_pos)
        stack = [head]
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            ordered.append(n)
            stack.extend(
                sorted((m for m in adj[n] if m not in seen), key=_pos, reverse=True)
            )
    ordered.extend(sorted(n for n in names if n not in seen))
    return ordered


def _render_tree(
    tree: SeTree,
    title: str,
    description: str,
    *,
    bound_summaries: Mapping[str, dict[str, Any]] | None = None,
    relax_states: Mapping[str, dict[str, Any] | None] | None = None,
) -> str:
    lines = [f"# se design '{title}'"]
    if description:
        lines.append(description)
    if not tree.blocks:
        lines.append("\n(no blocks yet — unfilled)")
        return "\n".join(lines)
    lines.append(
        "(pose/rot below are each block's AUTHORED value, in its parent's "
        "frame — root's parent is world; that is the value set_pose takes, "
        "and the trailing unit is the display unit (stored SI). "
        "view='block' also shows the composed world placement when it "
        "differs.)"
    )
    children: dict[str | None, list[str]] = {}
    for name, node in tree.blocks.items():
        children.setdefault(node.parent, []).append(name)
    reordered = False
    for parent, kids in children.items():
        ordered = _sibling_order(tree, kids)
        if ordered != sorted(kids):
            reordered = True
        children[parent] = ordered
    if reordered:
        lines.append(
            "(siblings listed in connect order — see view='ports' for each peer)"
        )

    # gr514241: a template (instance-named, or ``template: true`` on a
    # workspace block) is a library part — never a placed part, so it
    # leaves the part walk and is listed once, below. Its own
    # ``children`` entries stay keyed under its name: an instance still
    # expands the template's subtree under itself.
    templates = template_names(tree)

    def _walk(name: str, depth: int, path: tuple[str, ...]) -> None:
        node = tree.blocks[name]
        block_line = _block_line(tree, node, relax_states)
        if (
            bound_summaries is not None
            and node.bound_kind == "structure"
            and node.bound
        ):
            bound = bound_summaries.get(node.bound)
            if bound is not None:
                segments = []
                if bound.get("build") is not None:
                    segments.append(
                        se_atomic_validate.build_report_text(bound["build"])
                    )
                segments.append(
                    se_atomic_validate.validator_summary_text(bound.get("validator"))
                )
                block_line += " · " + " · ".join(segments)
        lines.append(f"{'  ' * depth}- {block_line}")
        # A node's subtree comes from up to two keys: blocks parented to
        # THIS node (``children`` under its own name — gr514243: a bolt
        # parented to an *instance* vanished when only the template key
        # was walked) and — for an instance/array — its template's name
        # (the template's subtree resolved here at read time, never
        # copied onto the instance row). ``path`` carries every expansion
        # source already on the walk — defense in depth against a cyclic
        # parent/instance chain that reached storage despite
        # ops._find_instance_cycle (hand-corrupted data): render must
        # never infinite-recurse regardless of what's stored.
        sources = (node.template, name) if node.template else (name,)
        for source in sources:
            if source in path:
                lines.append(
                    f"{'  ' * (depth + 1)}⚠ instance cycle: "
                    f"{' → '.join((*path, source))} — not expanding further"
                )
                continue
            for child in children.get(source, []):
                if child not in templates:
                    _walk(child, depth + 1, (*path, source))

    lines.append("")
    for root in children.get(None, []):
        if root not in templates:
            _walk(root, 0, ())
    if templates:
        instanced_by: dict[str, list[str]] = {t: [] for t in templates}
        for n in tree.blocks.values():
            if n.template is not None and n.template in instanced_by:
                instanced_by[n.template].append(n.name)
        lines.append("")
        lines.append("templates (library parts — instanced, never placed themselves):")

        def _walk_template_kids(parent: str, depth: int, path: tuple[str, ...]) -> None:
            # The template's own subtree is the library part's internal
            # shape — render it nested here too, so a template nothing
            # instances yet still shows what it is made of. Templates
            # inside it (instanced subtrees) get their own row.
            if parent in path:
                return
            for child in children.get(parent, []):
                if child in templates:
                    continue
                cnode = tree.blocks[child]
                lines.append(
                    f"{'  ' * depth}- {_block_line(tree, cnode, relax_states)}"
                )
                _walk_template_kids(child, depth + 1, (*path, parent))

        for tname in sorted(templates):
            tnode = tree.blocks[tname]
            tparts = [tname]
            tenv = effective_envelope(tree, tnode)
            if tenv:
                tparts.append(f"env={_fmt_envelope(tenv)}")
            tn_ports = len(effective_ports(tree, tnode))
            if tn_ports:
                tparts.append(f"[{tn_ports} port{'s' if tn_ports != 1 else ''}]")
            users = sorted(instanced_by[tname])
            if users:
                tparts.append("instanced by: " + ", ".join(users))
            if tnode.descr:
                tparts.append(f"— {_desc_with_relax(tnode.descr, None)}")
            lines.append(f"- {'  '.join(tparts)}")
            _walk_template_kids(tname, 1, ())
    return "\n".join(lines)


def _render_report(store: Any, tree: SeTree, args: dict[str, Any] | None) -> str:
    """Read stored reports for direct blocks.

    The report rows are pure stored-record reads; each bound structure's
    ``validator:`` line beside them deliberately pays a geometry read (one
    ``structure_load`` on a miss, then memoised —
    :func:`precis_se.atomic.render.cached_validator_summary`), so this view
    is no longer strictly geometry-free. A store that cannot load geometry
    at all still renders every report row, with the line degrading to
    ``validator: unavailable`` (never "clean")."""
    selector = (args or {}).get("block")
    if selector is not None:
        if not isinstance(selector, str) or not selector.strip():
            raise BadInput("report block must be a non-empty label or uid")
        try:
            node = resolve_block(tree, selector.strip())
        except AmbiguousLabel as exc:
            raise BadInput(str(exc)) from exc
        if node is None:
            raise NotFound(no_block_msg(tree, selector))
        nodes = [node]
    else:
        nodes = [tree.blocks[name] for name in sorted(tree.blocks)]
    lines = [
        "# Stored build reports",
        "Recorded at build time; not current validation.",
    ]
    if not nodes:
        lines.append("No blocks in this design.")
    for node in nodes:
        lines.extend(["", f"## block '{node.name}'"])
        if node.bound_kind != "structure" or not node.bound:
            lines.append("Stored report unavailable: no bound structure.")
            continue
        lines.append(f"structure: {node.bound}")
        ref = store.get_ref(kind="structure", id=node.bound)
        # The bound structure's CURRENT validator read next to the stored
        # build report (gr486404): the rows below are build-time evidence,
        # this line is what the geometry checks out as now.
        lines.append(
            se_atomic_validate.validator_summary_text(
                se_atomic_render.cached_validator_summary(store, ref)
            )
            + " — current geometry"
        )
        rec = (getattr(ref, "meta", None) or {}).get("generated") if ref else None
        if not isinstance(rec, dict) or not isinstance(rec.get("report"), dict):
            lines.append(
                "Stored report unavailable: structure or build report missing."
            )
            continue
        lines.append(f"generator: {rec.get('generator', '?')}")
        lines.extend(_stored_report_lines(rec))
    return "\n".join(lines)


def _fmt_leak_thresh(th: Any) -> str:
    if isinstance(th, list | tuple) and len(th) == 2:
        return f"{th[0]:g} Å / {th[1]:g}°"
    return "?"


def _withheld_edge_store(withheld: list[Any]) -> Any:
    """The measured-row gate's withheld edge rows as a lookup store."""
    from hexfold.catalogue import MemoryStore

    mem = MemoryStore()
    for r in withheld:
        mem.put(r)
    return mem


def _catalogue_join_lines(
    name: str,
    struct: str,
    rec: dict[str, Any],
    withheld_store: Any,
) -> list[str]:
    """One join block's resolution section, from its (stored or dry-run)
    ``generated`` record — shared by ``view='catalogue'`` and the join dry
    run so the two cannot drift."""
    from hexfold.catalogue import resolve_edge

    lines: list[str] = []
    seam: dict[str, Any] = rec["seam"] if isinstance(rec.get("seam"), dict) else {}
    parts: list[Any] = rec["parts"] if isinstance(rec.get("parts"), list) else []
    lines.extend(
        [
            "",
            f"## block '{name}' (join, rung={seam.get('rung', rec.get('relaxer', '?'))})",
            f"structure: {struct}",
        ]
    )
    types: dict[str, Any] = seam["types"] if isinstance(seam.get("types"), dict) else {}
    radii: dict[str, Any] = (
        seam["radius"] if isinstance(seam.get("radius"), dict) else {}
    )
    radius_src: dict[str, Any] = (
        seam["radius_source"] if isinstance(seam.get("radius_source"), dict) else {}
    )
    cat_rec: dict[str, Any] = (
        seam["catalogue"] if isinstance(seam.get("catalogue"), dict) else {}
    )
    for i, side in enumerate(("a", "b")):
        part: dict[str, Any] = (
            parts[i] if i < len(parts) and isinstance(parts[i], dict) else {}
        )
        rim = types.get(side)
        rim_txt = (
            f"rim {rim[0]}{rim[1]}"
            if isinstance(rim, list) and len(rim) == 2
            else "mixed rim"
        )
        lines.append(
            f"- {side}: {part.get('block', '?')}.{part.get('port', '?')}  {rim_txt}"
        )
        side_rec = cat_rec.get(side)
        if not isinstance(side_rec, dict):
            lines.append(
                f"    resolution label not recorded (pre-2026-10-09 join); "
                f"radius in force {radii.get(side, '?')} "
                f"({radius_src.get(side, '?')})"
            )
            continue
        row = side_rec.get("row")
        if not side_rec.get("consulted"):
            lines.append("    catalogue not consulted (mixed rim or no catalogue)")
        elif isinstance(row, dict):
            lines.append(
                f"    consulted: {side_rec.get('label')} — key "
                f"{str(row.get('key_hash', ''))[:12]} source={row.get('source')} "
                f"radius {row.get('seam_radius')} leak "
                f"{_fmt_leak_thresh(row.get('leak_thresh'))}"
            )
        else:
            lines.append(f"    consulted: {side_rec.get('label')} — no row matched")
        lines.append(
            f"    in force: radius {radii.get(side, '?')} "
            f"({side_rec.get('radius_source')}); leak "
            f"{_fmt_leak_thresh(side_rec.get('thresh'))} "
            f"({side_rec.get('thresh_source')})"
        )
        if side_rec.get("consulted") and isinstance(rim, list) and len(rim) == 2:
            sigma_txt = side_rec.get("sigma")
            w_row, w_label = resolve_edge(
                withheld_store,
                str(rim[0]),
                int(rim[1]),
                str(seam.get("rung", "stick")),
                None,
                sigma=float(sigma_txt) if sigma_txt else None,
            )
            if w_row is None:
                lines.append("    withheld: none for this environment")
            else:
                lines.append(
                    f"    withheld: {w_label} — key {w_row.key.hash()[:12]} "
                    f"radius {w_row.seam_radius} leak "
                    f"{_fmt_leak_thresh(w_row.leak_thresh)} (measured-row gate)"
                )
    return lines


def _render_catalogue(store: Any, tree: SeTree, args: dict[str, Any] | None) -> str:
    """Catalogue rows the design's joins can see, then each join side's
    recorded resolution — the label ``compose`` carried on the seam
    record, never re-derived. The only lookup done here is which withheld
    (measured) row the gate kept from that side, so the common case
    "the pinned constant governed" is visible next to what it displaced."""
    from hexfold.catalogue import EdgeMotif
    from precis_se.atomic.catalogue import UNTRUSTED_SOURCE, DbCatalogueStore

    selector = (args or {}).get("block")
    if selector is not None:
        if not isinstance(selector, str) or not selector.strip():
            raise BadInput("catalogue block must be a non-empty label or uid")
        try:
            node = resolve_block(tree, selector.strip())
        except AmbiguousLabel as exc:
            raise BadInput(str(exc)) from exc
        if node is None:
            raise NotFound(no_block_msg(tree, selector))
        nodes = [node]
    else:
        nodes = [tree.blocks[name] for name in sorted(tree.blocks)]

    cat = DbCatalogueStore(store)
    preferred = [r for r in cat.rows("edge") if isinstance(r, EdgeMotif)]
    withheld = [r for r in cat.measured("edge") if isinstance(r, EdgeMotif)]
    withheld_store = _withheld_edge_store(withheld)

    def _row_cells(r: EdgeMotif, status: str) -> dict[str, str]:
        return {
            "status": status,
            "rim": r.key.rim_type or "mixed",
            "N": "*" if r.key.N is None else str(r.key.N),
            "rung": r.key.rung,
            "sigma": r.key.sigma,
            "radius": str(r.seam_radius),
            "leak": _fmt_leak_thresh(r.leak_thresh),
            "source": r.source,
            "key": r.key.hash()[:12],
        }

    lines = [
        "# Catalogue resolution",
        "Rows as stored now (se_hexfold_catalogue, edge zone); per-join "
        "resolution as recorded at join time. Read-only, no recomputation.",
        "",
        f"## catalogue rows ({len(preferred)} preferred, {len(withheld)} withheld)",
        f"withheld = source={UNTRUSTED_SOURCE!r}, kept from resolve_edge by the "
        "measured-row gate (gripe 456641); a join reads preferred rows only.",
    ]
    rows = [_row_cells(r, "preferred") for r in preferred] + [
        _row_cells(r, "withheld") for r in withheld
    ]
    if rows:
        lines.append(
            render_agent_table(
                rows,
                schema=[
                    "status",
                    "rim",
                    "N",
                    "rung",
                    "sigma",
                    "radius",
                    "leak",
                    "source",
                    "key",
                ],
            )
        )
    else:
        lines.append("No rows: the catalogue has not been seeded (a join seeds it).")

    joins = 0
    for node in nodes:
        rec: Any = None
        if node.bound_kind == "structure" and node.bound:
            ref = store.get_ref(kind="structure", id=node.bound)
            rec = (getattr(ref, "meta", None) or {}).get("generated") if ref else None
        if not isinstance(rec, dict) or rec.get("generator") != "join":
            if selector is not None:
                lines.extend(
                    [
                        "",
                        f"## block '{node.name}'",
                        "Not a join: no catalogue resolution to show "
                        f"(generator={rec.get('generator', '?') if isinstance(rec, dict) else 'none'}).",
                    ]
                )
            continue
        joins += 1
        lines.extend(
            _catalogue_join_lines(node.name, str(node.bound), rec, withheld_store)
        )
    if joins == 0 and selector is None:
        lines.extend(["", "No join blocks in this design."])
    return "\n".join(lines)


def _generated_section(store: Any, node: SeBlock) -> list[str]:
    """``## generated`` — the generator's build record a ``generate`` op
    persisted on the bound structure ref (``meta["generated"]``,
    :func:`precis_se.atomic.generate.generated_record`): what the block
    was compiled from, its ring census, and the build report's findings
    (``extent.snap``, ``fit.propagated``, ``seam.rings``, …). Empty for a
    block that was not generated, is unbound, or whose structure predates
    the record (2026-09-27); a store that cannot resolve the slug degrades
    to nothing rather than failing the whole view."""
    if node.bound_kind != "structure" or not node.bound or store is None:
        return []
    try:
        ref = store.get_ref(kind="structure", id=node.bound)
    except Exception:
        return []
    rec = (getattr(ref, "meta", None) or {}).get("generated") if ref else None
    if not isinstance(rec, dict):
        return []
    lines = [f"## generated ({rec.get('generator', '?')})"]
    facts = []
    for key in (
        "hexfold",
        "seed_kind",
        "n_atoms",
        "n_bonds",
        "chiral_index",
        "radius_A",
    ):
        if key in rec:
            facts.append(f"{key}={rec[key]}")
    rings = rec.get("rings")
    if isinstance(rings, dict) and rings:
        census = ", ".join(
            f"{k}:{v}" for k, v in sorted(rings.items(), key=lambda kv: int(kv[0]))
        )
        facts.append(f"rings={{{census}}}")
    if facts:
        lines.append("  ".join(facts))
    if rec.get("generator") == "hexfold_scene":
        from precis_se.atomic.generators.hexfold_scene import stored_top_diagnostics

        lines.extend(stored_top_diagnostics(rec))
    # ``join``'s own facts (`me630418`, the retired
    # docs/backlog/hexfold-integration.md step 5 slice 1): the two parts it was composed from and the seam itself —
    # a join record carries no ``spec``/``rings`` of its own (module
    # docstring: composed at read time, never persisted whole), so these
    # are its only shape-specific lines.
    if rec.get("generator") == "join":
        parts = rec.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict):
                    continue
                lines.append(
                    f"  part {part.get('block')}: {part.get('structure')} "
                    f"v{part.get('version')} port={part.get('port')} "
                    f"n_atoms={part.get('n_atoms')}"
                )
        seam = rec.get("seam")
        if isinstance(seam, dict) and seam:
            rings = seam.get("rings")
            census = (
                ", ".join(
                    f"{k}:{v}"
                    for k, v in sorted(rings.items(), key=lambda kv: int(kv[0]))
                )
                if isinstance(rings, dict) and rings
                else "{}"
            )
            lines.append(
                f"  seam: motif={seam.get('motif')} k={seam.get('k')} "
                f"N={seam.get('N')} rings={{{census}}} radius={seam.get('radius')}"
            )
    spec = rec.get("spec")
    if isinstance(spec, str) and spec.strip():
        lines.append("")
        lines.append("spec (regeneration input):")
        lines.append("```")
        lines.append(spec.rstrip("\n"))
        lines.append("```")
    lines.extend(_stored_report_lines(rec, aggregate=True))
    return lines


def _made_by_line(
    store: Any, tree: SeTree, node: SeBlock, *, frame_id: int | None = None
) -> str | None:
    """``made-by: ws-hcol::main.bundle (main.py:30) → junction(k=3)#1``
    — the python id first so ``get(kind='python', id=…)`` is one paste
    (structure-workspaces slice 2p, spec §Structure fisheye). The
    block's manifest-entry frame resolves through its bound ref's
    ``generated.trace``; an ``op`` frame reads ``made-by: op <op>
    (call <ledger id>)``. ``None`` when the block carries no trace.
    ``frame_id`` names another frame of the same run — a block child's
    maker (an ``out.ray``, slice 2r) — resolved the same way."""
    owner = tree.blocks.get(node.template) if node.template else node
    owner = owner or node
    if owner.bound_kind not in ("structure", "cad") or not owner.bound or store is None:
        return None
    try:
        bref = store.get_ref(kind=owner.bound_kind, id=owner.bound)
    except Exception:
        return None
    if bref is None:
        return None
    meta = bref.meta or {}
    gen = meta.get("generated") or {}
    fid = frame_id if frame_id is not None else gen.get("frame")
    if fid is None:
        fid = (meta.get("frames") or {}).get(owner.name)
    if fid is None:
        return None
    resolver = getattr(tree, "traces", None)
    doc = resolver(gen.get("trace")) if resolver is not None else None
    if doc is None:
        return None
    from precis_se import traceview as tv

    tr = tv.Trace(doc)
    fr = tr.maker_frame(int(fid))
    if fr is None:
        return None
    if fr.get("kind") == "op":
        return f"made-by: op {fr.get('qual')} (call {fr.get('line')})"
    user = tv.nearest_user(tr, fr)
    ws = gen.get("workspace") or tr.ws
    leaf = tv.line(fr)
    if user is not None and ws:
        head = f"ws-{ws}::{user.get('qual')} ({user.get('file')}:{user.get('line')})"
        return f"made-by: {head}" + ("" if user is fr else f" → {leaf}")
    return f"made-by: {leaf}"


#: WARN codes whose finding rows ``view='block'`` folds into one
#: count+worst+where aggregate — the full row list stays in
#: ``view='report'`` (gr503025: ``geom.angle.dev`` fires per (ring,
#: vertex), so each shared k3 seam junction lists twice and a six-seam
#: record floods the block view).
_AGGREGATE_WARN_CODES = frozenset({"geom.angle.dev"})


def _aggregate_warn_row(code: str, fs: list[dict[str, Any]]) -> dict[str, str]:
    """One table row folding ``code``'s stored findings: ``where`` is the
    distinct locations (numeric sort when they are), the message carries
    the count and the worst offender — max |angle_deg − ideal_deg| from
    the finding ``data`` when present, else the first stored row (the
    checker's own emission order is worst-first)."""
    wheres = list(dict.fromkeys(str(f.get("where") or "—") for f in fs))
    try:
        wheres = sorted(wheres, key=int)
    except ValueError:
        pass

    def deviation(f: dict[str, Any]) -> float | None:
        data = f.get("data")
        if not isinstance(data, dict):
            return None
        try:
            return abs(float(data["angle_deg"]) - float(data["ideal_deg"]))
        except (KeyError, TypeError, ValueError):
            return None

    devs = [(d, f) for f in fs if (d := deviation(f)) is not None]
    worst = max(devs, key=lambda t: t[0])[1] if devs else fs[0]
    return {
        "severity": str(fs[0].get("severity", "")),
        "code": code,
        "where": ", ".join(wheres),
        "message": f"×{len(fs)} — worst: {worst.get('message', '')}; "
        "full list in view='report'",
        "span": "—",
    }


def _stored_report_lines(rec: dict[str, Any], *, aggregate: bool = False) -> list[str]:
    """Shared table for stored build reports; never recomputes findings.
    ``aggregate`` folds :data:`_AGGREGATE_WARN_CODES` WARN rows into one
    count+worst+where row each — the ``view='block'`` read; ``view='report'``
    and the join dry run keep every row."""
    lines: list[str] = []
    report = rec.get("report") if isinstance(rec.get("report"), dict) else None
    findings = report.get("findings") if report is not None else None
    if report is not None and isinstance(findings, list) and findings:
        lines.append("")
        lines.append(
            f"report: {'ok' if report.get('ok') else 'NOT ok'} — "
            f"{len(findings)} finding(s)"
        )
        folded: dict[str, list[dict[str, Any]]] = {}
        if aggregate:
            folded = {
                code: [
                    f
                    for f in findings
                    if isinstance(f, dict)
                    and str(f.get("severity", "")).upper() == "WARN"
                    and str(f.get("code", "")) == code
                ]
                for code in _AGGREGATE_WARN_CODES
            }
            folded = {code: fs for code, fs in folded.items() if fs}
        rows = []
        emitted: set[str] = set()
        for f in findings:
            if not isinstance(f, dict):
                continue
            code = str(f.get("code", ""))
            if code in folded and str(f.get("severity", "")).upper() == "WARN":
                if code not in emitted:
                    emitted.add(code)
                    rows.append(_aggregate_warn_row(code, folded[code]))
                continue
            span = f.get("span")
            rows.append(
                {
                    "severity": str(f.get("severity", "")),
                    "code": code,
                    "where": str(f.get("where") or "—"),
                    "message": str(f.get("message", "")),
                    "span": f"{span[0]}:{span[1]}"
                    if isinstance(span, list) and len(span) == 2
                    else "—",
                }
            )
        lines.append(
            render_agent_table(
                rows, schema=["severity", "code", "where", "message", "span"]
            )
        )
    elif report is not None and isinstance(findings, list):
        lines.append("")
        lines.append(f"report: {'ok' if report.get('ok') else 'NOT ok'} — no findings")
    else:
        lines.append("Stored findings unavailable: missing or malformed findings list.")
    return lines


def _render_block(tree: SeTree, node: SeBlock, store: Any, ref_id: int) -> str:
    # The uid is shown because it is the ADDRESS that survives a relabel —
    # args={'block': '#41'} reaches this block whatever it is called
    # (precis_se.identity). A block added but not yet saved has none.
    uid = f"  (uid #{node.uid})" if node.uid is not None else ""
    lines = [f"# block '{node.name}'{uid}"]
    if node.template and node.array:
        lines.append(f"array of: {node.template}  ({_array_label(node.array)})")
    elif node.template:
        lines.append(f"instance of: {node.template}")
    # gr514241: a template reads as the library part it is — its pose is
    # not a placement, and the facet writes (mode, envelope, ports,
    # measures) are what instances resolve through.
    if node.name in template_names(tree):
        users = sorted(
            n.name
            for n in tree.blocks.values()
            if n.template is not None and n.template == node.name
        )
        lines.append(
            "template (library part — not placed in the assembly"
            + (f"; instanced by: {', '.join(users)}" if users else "")
            + ")"
        )
    lines.append(f"parent: {node.parent or '(root)'}")
    # AUTHORED (parent-frame) value — the byte-exact argument set_pose
    # round-trips (precis_se.ops.SeBlock.local_pose/local_rot docstring).
    # The COMPOSED world placement rides along, separately labelled, only
    # when it actually differs — never confusable with the value above,
    # and never the one to paste back into set_pose.
    if node.posed_by_state:
        # gr458145: with args.state the value below is the state's STORED
        # pose (relax_chain(state=)'s output), not the authored one — say so,
        # and keep the authored value visible so neither reads as the other.
        lines.append(
            f"pose: {format_vector(node.local_pose, 'length')}  (state "
            f"{node.posed_by_state!r}, STORED by relax_chain(state=) — parent "
            "frame; the authored value is the same view without args.state)"
        )
        lines.append(
            f"rot: {format_vector(node.local_rot, 'angle')}  "
            f"(state {node.posed_by_state!r})"
        )
    else:
        lines.append(
            f"pose: {format_vector(node.local_pose, 'length')}  (authored, "
            "parent frame — root's parent is world)"
        )
        lines.append(f"rot: {format_vector(node.local_rot, 'angle')}")
    world_differs = list(node.pose) != list(node.local_pose) or list(node.rot) != list(
        node.local_rot
    )
    if world_differs:
        lines.append(
            f"world pose: {format_vector(node.pose, 'length')}  (composed "
            "from ancestors — NOT what set_pose takes)"
        )
        lines.append(f"world rot: {format_vector(node.rot, 'angle')}")
    if node.template:
        # desc/use stay raw (an instance genuinely has none — those keys
        # are rejected at mint time); envelope resolves via the template,
        # marked as inherited.
        env = effective_envelope(tree, node)
        marker = f" (from {node.template})" if env else ""
        lines.append(f"envelope: {_fmt_envelope(env) if env else '—'}{marker}")
    else:
        lines.append(
            f"envelope: {_fmt_envelope(node.envelope) if node.envelope else '— (unfilled)'}"
        )
    lines.append(
        f"desc: {_desc_with_relax(node.descr, _bound_last_relax(store, node)) if node.descr else '—'}"
    )
    lines.append(f"use: {node.use or '—'}")
    if node.objectives:
        lines.append(f"loads: {json.dumps(node.objectives)}")
    dof = effective_dof(tree, node)
    if dof:
        # Atomic mode only, and shown only when declared — a bolted
        # bracket's record must not carry a 'dof: —' line it can never
        # fill (mode-scoped help, nm-se-merge.md).
        via = f" (from {node.template})" if node.template else ""
        lines.append(f"dof: {json.dumps(dof)}{via}")
    lines.append(_mode_line(tree, node))
    lines.append(_binding_line(tree, node))
    occurrences = se_bom.design_occurrences(tree).get(node.name, 0)
    if occurrences != 1:
        lines.append(f"realized: ×{occurrences} (arrays/instances included)")

    measures_owner = node.template or node.name
    own_measures = [m for m in tree.measures if m.block == measures_owner]
    if own_measures:
        via = f" (via template {node.template!r})" if node.template else ""
        lines.append("")
        lines.append(f"## measures{via}")
        lines.append(
            render_agent_table(
                [_measure_row(m) for m in own_measures],
                schema=["measure", "value", "relation", "strength", "reason"],
            )
        )

    generated = _generated_section(store, node)
    if generated:
        lines.append("")
        lines.extend(generated)
    made_by = _made_by_line(store, tree, node)
    if made_by is not None:
        lines.append(made_by)
    # The bound structure's CURRENT validator read, beside the stored build
    # report above — a clean stored report does not mean the geometry
    # validates (gr486404). Degrades to nothing like ``_generated_section``.
    if node.bound_kind == "structure" and node.bound:
        try:
            bound_ref = store.get_ref(kind="structure", id=node.bound)
        except Exception:
            bound_ref = None
        if bound_ref is not None:
            lines.append(
                se_atomic_validate.validator_summary_text(
                    se_atomic_render.cached_validator_summary(store, bound_ref)
                )
                + " — current geometry"
            )

    # Blocktree slice 2 — declared states + transitions
    # (docs/backlog/blocktree-library-build-plan.md §Slice 2). A LOCAL
    # instance/array shows its TEMPLATE's — the same rule as mode/dof/
    # envelope, since it's the same design's ref_id and the shared tables
    # (:mod:`precis.design.states`) key on (ref_id, block_uid). A
    # CROSS-design template is deliberately skipped here (not resolved):
    # its states live under the FOREIGN design's ref_id, which this design
    # does not have, so guessing would read the wrong row rather than
    # degrade to "none" — states/transitions stay a same-design-only read
    # until cross-design resolution earns its own round. A block that
    # never declared any (the common case today) gets NO section at all —
    # the whole point of "a block with no declared states has exactly one
    # implicit state" is that its rendered shape doesn't change either.
    states_owner: Any = node
    if node.template is not None:
        design_slug, _ = parse_template_ref(node.template)
        states_owner = (
            resolve_template(tree, node.template) if design_slug is None else None
        )
    states_uid: int | None = getattr(states_owner, "uid", None)
    states = (
        design_states.states_for(store, ref_id, states_uid)
        if states_uid is not None
        else []
    )
    if states_uid is not None and states:
        via = f" (from template {node.template!r})" if node.template else ""
        lines.append("")
        lines.append(f"## states{via}")
        lines.append(
            render_agent_table(
                [
                    {
                        "name": s.name,
                        "envelope": s.envelope or "—",
                        "port_pose_overrides": (
                            json.dumps(s.port_pose_overrides)
                            if s.port_pose_overrides
                            else "—"
                        ),
                        "occupancy": (json.dumps(s.occupancy) if s.occupancy else "—"),
                        "pose": (
                            "stored (relaxed)"
                            if s.pose is not None
                            else ("UNRELAXED" if s.occupancy else "—")
                        ),
                        "descr": s.descr or "—",
                    }
                    for s in states
                ],
                schema=[
                    "name",
                    "envelope",
                    "port_pose_overrides",
                    "occupancy",
                    "pose",
                    "descr",
                ],
            )
        )
        transitions = design_states.transitions_for(store, ref_id, states_uid)
        if transitions:
            lines.append("")
            lines.append(f"## transitions{via}")
            lines.append(
                render_agent_table(
                    [
                        {
                            "from": t.from_state,
                            "to": t.to_state,
                            "driver_kind": t.driver_kind,
                            "driver_ref": (
                                f"rxn:{t.driver_ref}"
                                if t.driver_kind == "reaction" and t.driver_ref
                                else (t.driver_ref or "—")
                            ),
                            "params": json.dumps(t.params) if t.params else "—",
                            "requires": json.dumps(t.requires) if t.requires else "—",
                        }
                        for t in transitions
                    ],
                    schema=[
                        "from",
                        "to",
                        "driver_kind",
                        "driver_ref",
                        "params",
                        "requires",
                    ],
                )
            )

    ports = effective_ports(tree, node)
    lines.append("")
    if ports:
        via = f" (resolved via template {node.template!r})" if node.template else ""
        lines.append(f"## ports{via}")
        atomic = _shows_atomic_ports(ports.values())
        posed = _shows_port_poses(ports.values())
        extra = (
            *(_POSE_PORT_SCHEMA if posed else ()),
            *(_ATOMIC_PORT_SCHEMA if atomic else ()),
        )
        lines.append(
            render_agent_table(
                [_port_cells(p, atomic=atomic, posed=posed) for p in ports.values()],
                schema=["port", "roles", "direction", "annotations", *extra],
            )
        )
    else:
        lines.append("## ports\n(none)")

    touching = [c for c in tree.connects if node.name in (c.a_block, c.b_block)]
    lines.append("")
    if touching:
        lines.append("## connects")
        # The atomic ``kind`` column appears only when an edge carries one
        # — the same mode-scoped rule as the ports table's two.
        kind_schema = ["kind"] if any(c.kind for c in touching) else []
        rows = [
            {
                "a": f"{c.a_block}.{c.a_port}",
                "b": f"{c.b_block}.{c.b_port}",
                "joint": json.dumps(c.joint) if c.joint else "—",
                "objectives": json.dumps(c.objectives) if c.objectives else "—",
                **({"kind": c.kind or "—"} if kind_schema else {}),
            }
            for c in touching
        ]
        lines.append(
            render_agent_table(
                rows, schema=["a", "b", "joint", *kind_schema, "objectives"]
            )
        )
    else:
        lines.append("## connects\n(none)")

    threaded = [t for t in tree.threading if node.name in (t.a, t.b)]
    if threaded:
        lines.append("")
        lines.append("## threading")
        lines.append(
            render_agent_table(
                [{"relation": f"{t.a} threaded through {t.b}"} for t in threaded],
                schema=["relation"],
            )
        )

    bought = [
        line
        for line in tree.bom
        if line.block == node.name
        or (line.is_connect and node.name in (line.a_block, line.b_block))
    ]
    if bought:
        lines.append("")
        lines.append("## bought (per occurrence)")
        lines.append(
            render_agent_table(
                [
                    {
                        "item": f"{line.item_kind}:{line.item}",
                        "qty": f"{line.qty:g}" + (f" {line.uom}" if line.uom else ""),
                        "for": line.target,
                        "reason": line.reason or "—",
                    }
                    for line in bought
                ],
                schema=["item", "qty", "for", "reason"],
            )
        )
    return "\n".join(lines)


def _mode_line(tree: SeTree, node: SeBlock) -> str:
    """The block's manufacturing mode, with the honesty marker: a family
    whose implementer hasn't shipped reads as *intent*, never as a checked
    plan (:mod:`precis_se.modes`). An instance shows its template's — LOCAL
    or cross-design (:func:`~precis_se.ops.resolve_template`)."""
    owner = resolve_template(tree, node.template) if node.template else node
    mode = getattr(owner, "mode", None)
    if not mode:
        return "mode: — (unassigned)"
    via = f" (from {node.template})" if node.template else ""
    family = se_modes.family_of(mode)
    if family is None:
        return f"mode: {mode}{via}  ⚠ unknown family — set_mode to repair"
    if not family.implemented:
        return f"mode: {mode}{via}  (recorded intent — no implementer yet)"
    return f"mode: {mode}{via}  — {family.summary}"


def _binding_line(tree: SeTree, node: SeBlock) -> str:
    """The block's L3 realization binding — what its solid actually *is*
    (a cad/nm design, or a bought component/part). An instance shows its
    template's — LOCAL or cross-design
    (:func:`~precis_se.ops.resolve_template`)."""
    owner = resolve_template(tree, node.template) if node.template else node
    bound_kind = getattr(owner, "bound_kind", None)
    bound = getattr(owner, "bound", None)
    if owner is None or not bound_kind or not bound:
        return "realization: — (envelope only)"
    via = f" (from {node.template})" if node.template else ""
    return f"realization: {bound_kind}:{bound}{via}"


def _render_ports(tree: SeTree) -> str:
    """``view='ports'`` — every block's live ports; an instance's/array's
    row resolves from its template (:func:`effective_ports`), marked. The
    ``peer`` column is the other end of every connect on that port
    (gr334772: reconstructing a chain used to cost one view='block' call
    per block)."""
    by_block = {
        name: effective_ports(tree, tree.blocks[name]) for name in sorted(tree.blocks)
    }
    peers: dict[tuple[str, str], list[str]] = {}
    for c in tree.connects:
        peers.setdefault((c.a_block, c.a_port), []).append(f"{c.b_block}.{c.b_port}")
        peers.setdefault((c.b_block, c.b_port), []).append(f"{c.a_block}.{c.a_port}")
    # One design-wide decision, not one per block: a table whose rows had
    # different column sets would be unreadable (and the JSON backend
    # ignores ``schema``, so a stray key would simply appear).
    atomic = _shows_atomic_ports(
        p for ports in by_block.values() for p in ports.values()
    )
    posed = _shows_port_poses(p for ports in by_block.values() for p in ports.values())
    extra = (
        *(_POSE_PORT_SCHEMA if posed else ()),
        *(_ATOMIC_PORT_SCHEMA if atomic else ()),
    )
    rows = []
    for name, ports in by_block.items():
        node = tree.blocks[name]
        block_label = f"{name} (via {node.template})" if node.template else name
        for p in ports.values():
            rows.append(
                {
                    "block": block_label,
                    **_port_cells(p, atomic=atomic, posed=posed),
                    "peer": ", ".join(sorted(peers.get((name, p.name), []))) or "—",
                }
            )
    if not rows:
        return "# se ports\n\n(no ports declared yet)"
    return f"# {len(rows)} port(s)\n" + render_agent_table(
        rows,
        schema=["block", "port", "peer", "roles", "direction", "annotations", *extra],
    )


def _render_connects(tree: SeTree) -> str:
    """``view='connects'`` — the whole-design connects/joints table
    (gr514236): every connect, one row, ``a.port`` ↔ ``b.port`` with its
    ``joint``/``kind``/``objectives`` — the columns ``view='block'``
    shows per block, in a stable order (``tree.connects`` is an
    unordered list)."""
    if not tree.connects:
        return "# se connects\n\n(no connects declared yet)"
    # The atomic ``kind`` column appears only when an edge carries one —
    # the same mode-scoped rule as view='block''s table.
    kind_schema = ["kind"] if any(c.kind for c in tree.connects) else []
    rows = [
        {
            "a": f"{c.a_block}.{c.a_port}",
            "b": f"{c.b_block}.{c.b_port}",
            "joint": json.dumps(c.joint) if c.joint else "—",
            "objectives": json.dumps(c.objectives) if c.objectives else "—",
            **({"kind": c.kind or "—"} if kind_schema else {}),
        }
        for c in sorted(
            tree.connects,
            key=lambda c: (c.a_block, c.a_port, c.b_block, c.b_port),
        )
    ]
    return f"# {len(rows)} connect(s)\n" + render_agent_table(
        rows, schema=["a", "b", "joint", *kind_schema, "objectives"]
    )


def _render_topology(tree: SeTree) -> str:
    """``view='topology'`` — the atomic mode's L2 statements in one table:
    every live threading pair, plus every block's declared dof. Pure over
    ``tree`` (no store access — unlike ``validate``/``clearance``, a
    topology fact never depends on hydrated structure/cad data)."""
    lines = ["# se topology (L2: threading, declared dof, strand domains)", ""]
    lines.append("## threading")
    if tree.threading:
        lines.append(
            render_agent_table(
                [
                    {"a": t.a, "b": t.b, "relation": f"{t.a} threaded through {t.b}"}
                    for t in tree.threading
                ],
                schema=["a", "b", "relation"],
            )
        )
    else:
        lines.append("(none)")
    lines.append("")
    lines.append("## dof")
    dof_rows = []
    for name in sorted(tree.blocks):
        node = tree.blocks[name]
        dof = effective_dof(tree, node)
        if not dof:
            continue
        via = f" (via {node.template})" if node.template else ""
        dof_rows.append(
            {
                "block": f"{name}{via}",
                "kind": dof.get("kind", "—"),
                "axis_ports": ", ".join(dof.get("axis_ports") or []),
            }
        )
    if dof_rows:
        lines.append(
            render_agent_table(dof_rows, schema=["block", "kind", "axis_ports"])
        )
    else:
        lines.append("(none)")
    # The nucleic-acid domain's route rows share this table in the store
    # (``se_topology`` ``kind='domain'``, migration 0015), so they share the
    # view: one place to read every L2 topology fact. The derived pairing
    # and the geometry live in ``view='chain'``, not here.
    lines.append("")
    lines.append("## domains (strand routes — se_topology kind='domain')")
    domain_rows = [
        {
            "strand": d.strand,
            "ord": str(d.ord),
            "helix": d.helix,
            "offsets": f"[{d.start}:{d.end})",
            "dir": "forward" if d.forward else "reverse",
            "loop_before": "—"
            if d.loop_before_nt is None
            else f"{d.loop_before_nt} nt",
            "geometry": d.geometry or "—",
        }
        for d in sorted(tree.domains, key=lambda d: (d.strand, d.ord))
    ]
    if domain_rows:
        lines.append(
            render_agent_table(
                domain_rows,
                schema=[
                    "strand",
                    "ord",
                    "helix",
                    "offsets",
                    "dir",
                    "loop_before",
                    "geometry",
                ],
            )
        )
    else:
        lines.append("(none)")
    return "\n".join(lines)


def _segment_cell(ranges: list[tuple[int, int]], *, laid_out: bool) -> str:
    """``view='chain'``'s ``segments`` cell for one helix.

    Reports the **unit counts of the ranges themselves**, never the
    ``max_seg_len`` they were cut with: a 4-unit helix on the honeycomb has
    one segment of 4 units, and printing the 21-unit cap there reads as a
    claim about the helix (the slice-1 dogfood's complaint). A trailing
    short segment makes the
    spans non-uniform, so the cap is shown as a bound (``≤``) rather than a
    figure. ``laid_out=False`` says outright that these are the segments
    ``layout_chain`` *would* cut, because no child exists yet."""
    if not ranges:
        return "—" if laid_out else "not laid out (no units)"
    spans = {end - start + 1 for start, end in ranges}
    size = f"{spans.pop()}" if len(spans) == 1 else f"≤{max(spans)}"
    body = f"{len(ranges)} × {size} units"
    return body if laid_out else f"not laid out (would be {body})"


def _twist_cell(geom: Any) -> str:
    """A lattice helix's real-twist residual and its register edits
    (:func:`precis_se.chain.layout.twist_residual`); ``—`` for a free path."""
    if geom.lattice is None:
        return "—"
    edits = (
        f"+{geom.insertions}/-{geom.deletions} · "
        if (geom.insertions or geom.deletions)
        else ""
    )
    residual = math.degrees(se_chain_layout.twist_residual(geom))
    return f"{edits}{residual:+.1f}°"


def _render_chain(tree: SeTree) -> str:
    """``view='chain'`` — the nucleic-acid domain's one readout
    (:mod:`precis_se.chain`): every helix with its motif, run
    length, turns, segment tiling and occupancy; every strand with its
    route; and the derived pairing summary.

    Pure over ``tree`` like ``view='topology'`` — a chain fact is a
    function of the declaration and the kernel arithmetic, never of
    hydrated store data. Occupancy is DERIVED here, not stored
    (:func:`precis_se.chain.pairing.derive_pairing`), so the table can
    never disagree with what DRC checks.
    """
    lines = ["# se chain (nucleic acids: helices, strands, derived pairing)", ""]
    pairing = derive_pairing(tree)
    indels = helix_indels(tree)
    tables = group_domains(list(tree.domains))
    helix_rows: list[dict[str, Any]] = []
    geoms: dict[str, Any] = {}
    for name in sorted(tree.blocks):
        node = tree.blocks[name]
        if chain_role(node) != HELIX_ROLE:
            continue
        try:
            geom = se_chain_layout.helix_geometry(node)
        except (ChainError, KeyError, ValueError) as exc:
            helix_rows.append(
                {
                    "helix": name,
                    "motif": f"malformed — {exc}",
                    "n": "—",
                    "turns": "—",
                    "site": "—",
                    "segments": "—",
                    "occupancy": "—",
                    "twist": "—",
                }
            )
            continue
        geoms[name] = geom
        per = se_chain_layout.units_per_segment(geom)
        stored = sorted(
            (
                (child.chain or {})
                for child in tree.blocks.values()
                if chain_role(child) == SEGMENT_ROLE
                and (child.chain or {}).get("helix") == name
            ),
            key=lambda rec: int(rec.get("ord", 0)),
        )
        # The stored children, when there are any — NOT a recomputed tiling.
        # This column is a claim about the tree, and a `max_seg_len` that has
        # changed since `layout_chain` ran would make the two disagree.
        ranges = (
            [(int(rec["start"]), int(rec["end"])) for rec in stored]
            if stored
            else se_chain_layout.segment_ranges(geom.n_units, per)
        )
        segments = _segment_cell(ranges, laid_out=bool(stored))
        counts = {PAIRED: 0, SINGLE: 0, PARALLEL: 0, CROWDED: 0, UNPAIRED: 0}
        for offset in range(geom.n_units):
            occ = pairing.at(name, offset)
            if occ is not None:
                counts[occ.status] += 1
        # A deleted offset holds no base: it is not free for a strand either.
        n_deleted = len(pairing.indels[name].deletions) if name in pairing.indels else 0
        free = geom.n_units - sum(counts.values()) - n_deleted
        occupancy = f"{counts[PAIRED]} paired · {counts[SINGLE]} single · {free} free"
        if n_deleted:
            occupancy += f" · {n_deleted} deleted"
        if counts[UNPAIRED]:
            occupancy += f" · {counts[UNPAIRED]} unpaired"
        if counts[PARALLEL] or counts[CROWDED]:
            occupancy += f" · {counts[PARALLEL] + counts[CROWDED]} CONFLICT"
        lattice_site = ((node.chain or {}).get("path") or {}).get("lattice") or {}
        site = (
            f"{geom.lattice} ({lattice_site.get('row')},{lattice_site.get('col')})"
            if geom.lattice and lattice_site
            else (geom.lattice or "free path")
        )
        helix_rows.append(
            {
                "helix": name,
                "motif": f"{geom.motif.name} ({geom.nucleic})",
                "n": str(geom.n_units),
                "turns": f"{geom.n_units * geom.motif.twist / (2.0 * math.pi):.2f}",
                "site": site,
                "segments": segments,
                "occupancy": occupancy,
                "twist": _twist_cell(geom),
            }
        )
    lines.append("## helices")
    lines.append(
        render_agent_table(
            helix_rows,
            schema=[
                "helix",
                "motif",
                "n",
                "turns",
                "site",
                "segments",
                "occupancy",
                "twist",
            ],
        )
        if helix_rows
        else "(none)"
    )
    strand_rows: list[dict[str, Any]] = []
    for name in sorted(tree.blocks):
        node = tree.blocks[name]
        if chain_role(node) != STRAND_ROLE:
            continue
        route = tables.by_strand.get(name, [])
        record = node.chain or {}
        sequence = record.get("sequence")
        loops = [d.loop_before_nt or 0 for d in route[1:]]
        strand_rows.append(
            {
                "strand": name,
                "nucleic": str(record.get("nucleic") or "DNA"),
                "route_nt": str(strand_length_nt(route, indels)),
                "sequence": f"{len(sequence)} nt" if sequence else "(none)",
                "domains": ", ".join(
                    f"#{d.ord} {d.helix}[{d.start}:{d.end}]{'→' if d.forward else '←'}"
                    for d in route
                )
                or "(none)",
                "loops": ", ".join(f"{n} nt" for n in loops) or "(none)",
            }
        )
    lines.append("")
    lines.append("## strands")
    lines.append(
        render_agent_table(
            strand_rows,
            schema=["strand", "nucleic", "route_nt", "sequence", "domains", "loops"],
        )
        if strand_rows
        else "(none)"
    )
    lines.append("")
    lines.append("## derived pairing (co-occupancy of a helix offset, never declared)")
    if pairing.offsets:
        runs = pairing.single_runs()
        unpaired = f" · {len(pairing.unpaired)} unpaired" if pairing.unpaired else ""
        lines.append(
            f"{len(pairing.pairs)} paired offset(s){unpaired} · "
            f"{len(pairing.singles)} "
            f"single-stranded in {len(runs)} run(s) · {len(pairing.conflicts)} "
            "conflict(s)"
        )
        # The letters, read: an agent (or Reto in the viewer) asking "do
        # these base pairs in fact match" gets a number, not a render. An
        # undeclared pair is judged strict Watson–Crick, a declared one by
        # its family's curated table — the same two verdicts the drc's
        # chain_pairing_mismatch / chain_pairing_geometry rows carry.
        tally = {"complementary": 0, "mismatched": 0, "unverifiable": 0}
        for occ in pairing.pairs:
            a, b = occ.occupants[0].letter, occ.occupants[1].letter
            verdict: bool | None
            if occ.geometry is None:
                verdict = watson_crick(occ)
            elif (
                not a
                or not b
                or se_nucleic.canonical_base(a) is None
                or se_nucleic.canonical_base(b) is None
            ):
                verdict = None
            else:
                verdict = se_nucleic.pair_allowed(occ.geometry, a, b)
            if verdict is None:
                tally["unverifiable"] += 1
            elif verdict:
                tally["complementary"] += 1
            else:
                tally["mismatched"] += 1
        lines.append(
            f"letters: {tally['complementary']} complementary (Watson–Crick, or "
            f"the declared family's table) · {tally['mismatched']} MISMATCHED · "
            f"{tally['unverifiable']} unverifiable (unsequenced or N)"
        )
        lines.append("")
        lines.append(
            render_agent_table(
                [
                    {
                        "span": f"{helix}[{first}:{last + 1}]",
                        "nt": str(pairing.run_nt(helix, first, last)),
                        "contour": format_quantity(
                            pairing.run_nt(helix, first, last)
                            * se_nucleic.SS_CONTOUR_PER_NT_M,
                            "length",
                        ),
                    }
                    for helix, first, last in runs
                ],
                schema=["span", "nt", "contour"],
            )
            if runs
            else (
                "(no single-stranded runs — every occupied offset is paired "
                "or marked unpaired)"
                if pairing.unpaired
                else "(every occupied offset is paired)"
            )
        )
    else:
        lines.append("(no domains — a helix with no strand on it is unoccupied)")
    return "\n".join(lines)


def _fmt_num(v: Any) -> str:
    """``:g`` when the value is a number; ``repr`` otherwise — a
    hand-corrupted stored relation must render legibly (and be flagged by
    DRC), never crash the read path."""
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return repr(v)


def _fmt_len(v: float) -> str:
    """A metre value through the shared neat formatter — ``15 mm``, ``2.3
    nm`` — instead of a bare metre float, so an agent thinking in any
    non-metre unit sees its magnitude in a scale-appropriate unit rather
    than counting zeros."""
    return format_quantity(v, "length")


def _fmt_rel_quantity(v: Any, unit: str) -> str:
    """A relation's ``offset``/``tol`` through the unit formatter when it
    is a number; ``repr`` otherwise (a hand-corrupted stored relation must
    render legibly and be flagged by DRC, never crash the view)."""
    try:
        return _fmt_in_unit(float(v), unit)
    except (TypeError, ValueError):
        return repr(v)


def _fmt_in_unit(v: float | None, unit: str) -> str:
    """``_fmt_len``'s neat-formatter gloss for metre measures; a bare
    ``:g`` + unit word for the rest of the closed registry."""
    if v is None:
        return "—"
    if unit == "m":
        return _fmt_len(v)
    return f"{v:g} {unit}".rstrip()


def _fmt_band(m: Any) -> str:
    """The declared acceptable band, one-sided ends included — the
    declarative set a point ``value`` (if any) was chosen from."""
    if m.min_value is None and m.max_value is None:
        return "—"
    if m.max_value is None:
        return f"≥ {_fmt_in_unit(m.min_value, m.unit)}"
    if m.min_value is None:
        return f"≤ {_fmt_in_unit(m.max_value, m.unit)}"
    return f"[{_fmt_in_unit(m.min_value, m.unit)}, {_fmt_in_unit(m.max_value, m.unit)}]"


def _measure_row(m: Any, tree: Any = None) -> dict[str, str]:
    rel = "—"
    if m.relation is not None:
        if m.relation.get("source"):
            scale = m.relation.get("scale", 1)
            scale_part = "" if scale == 1 else f"{_fmt_num(scale)} × "
            # offset/tol are in the measure's unit: humanize them like the
            # value/band/derived cells beside them, so ``± 50 pm`` reads
            # next to ``2.46 nm`` and a mistyped exponent shows
            # (gr454488 residual 6). A corrupt stored number still
            # renders (repr) rather than crashing the read path.
            rel = (
                f"= {scale_part}{m.relation['source']} "
                f"+ {_fmt_rel_quantity(m.relation.get('offset', 0), m.unit)} "
                f"± {_fmt_rel_quantity(m.relation.get('tol', 0), m.unit)}"
            )
        if m.relation.get("feature"):
            rel = (
                f"feature {m.relation['feature']}"
                if rel == "—"
                else rel + f" · feature {m.relation['feature']}"
            )
    row = {
        # The measurand rides in the name cell only when there is one, so
        # a legacy measure's row stays byte-identical.
        "measure": f"{m.block}.{m.name}"
        + (f" [{measurand_name(m)}]" if getattr(m, "measurand", None) else ""),
        "value": _fmt_in_unit(m.value, m.unit),
        "band": _fmt_band(m),
        "relation": rel,
        "strength": m.strength,
        "origin": m.origin,
        "reason": m.reason or "—",
        "datum": m.datum or "frame",
        "derived": "—",
    }
    is_feature_measure = bool(
        (m.relation or {}).get("feature") or (m.datum and m.datum != "frame")
    )
    if tree is not None and is_feature_measure:
        # The geometric number beside the declared one — evaluation is
        # cheap (envelope ray exits, no field solve) and stateless. Only a
        # measure that names a feature (or a non-frame datum) is a
        # geometric measurement; a plain anchor or a source-related
        # measure has nothing to derive, and evaluating it just appended
        # "no 'feature' selector … nothing to measure" to every row
        # (dogfood 2026-09-27).
        try:
            mv = se_datums.evaluate_measure(tree, m)
        except (se_datums.MeasureError, cad_dsl.DslError):
            mv = None
        if mv is not None:
            if mv.value is not None:
                row["derived"] = _fmt_in_unit(mv.value, m.unit)
                if mv.datum_resolved:
                    row["datum"] = f"{m.datum or 'frame'} → {mv.datum_resolved}"
            if mv.notes:
                row["reason"] = "; ".join(
                    part for part in [m.reason or "", *mv.notes] if part
                )
    return row


def _stackup_rows(results: list[Any]) -> list[dict[str, str]]:
    rows = []
    for r in results:
        if r.derived is not None:
            derived = (
                f"{_fmt_in_unit(r.derived, r.unit)} "
                f"± {_fmt_in_unit(r.tol_accum, r.unit)}"
            )
        elif r.derived_min is not None:
            derived = (
                f"[{_fmt_in_unit(r.derived_min, r.unit)}, "
                f"{_fmt_in_unit(r.derived_max, r.unit)}] "
                f"± {_fmt_in_unit(r.tol_accum, r.unit)}"
            )
        else:
            derived = "—"
        rows.append(
            {
                "measure": r.measure,
                "declared": _fmt_in_unit(r.declared, r.unit),
                "derived": derived,
                "chain": " → ".join(r.chain),
                "status": r.problem or "ok",
            }
        )
    return rows


def _render_measures(tree: SeTree) -> str:
    """``view='measures'`` — every measure (its own unit; metres default)
    with its declared band and tolerance relation, then the stack-up
    evaluation (:func:`precis_se.measures.stackup`): each related
    measure's derived value (or band, from an interval anchor) ±
    accumulated worst-case tolerance, with unresolved/cyclic/mismatching
    chains named in the status column (DRC turns those into findings)."""
    if not tree.measures:
        return (
            "# se measures  (units: metres unless a measure declares "
            "count | ratio | deg)\n\n(no measures declared yet)\n\n"
            'Next: create {"path": "se/edit", "id": "<id>", "ops": [{"op": "add_measure", "block": "wheel", "name": "bore_d", "relation": {"source": "hub.od_d", "offset": 0.0002, "tol": 5e-05}, "strength": "hard"}]}'
        )
    lines = [f"# {len(tree.measures)} measure(s)  (units: metres unless noted)"]
    lines.append(
        render_agent_table(
            [_measure_row(m, tree) for m in tree.measures],
            schema=[
                "measure",
                "value",
                "band",
                "relation",
                "datum",
                "derived",
                "strength",
                "origin",
                "reason",
            ],
        )
    )
    results = se_stackup(tree.measures)
    lines.append("")
    if results:
        lines.append("## stack-up (worst-case linear: Σ|tol| along the chain)")
        lines.append(
            render_agent_table(
                _stackup_rows(results),
                schema=["measure", "declared", "derived", "chain", "status"],
            )
        )
    else:
        lines.append("## stack-up\n(no relations declared — nothing to evaluate)")
    return "\n".join(lines)


def _render_datums(tree: SeTree) -> str:
    """``view='datums'`` — per block: the deterministic datum ranking
    (:func:`precis_se.datums.rank_datums`) with reasons, and which
    measures hang off each datum (declared selector, or ``frame`` when
    the column is NULL — the pose-frame default)."""
    lines = [
        "# se datums  (a datum is a feature of the block, never an "
        "optimiser DOF; NULL datum = pose frame)"
    ]
    if not tree.blocks:
        lines.append("\n(no blocks)")
        return "\n".join(lines)
    for name, node in tree.blocks.items():
        ranked = se_datums.rank_datums(tree, node)
        lines.append(f"\n## {name}")
        # A measure hangs off the datum its selector RESOLVES to — a
        # predicate (`face:largest`, `face:normal=+z`) never string-equals
        # a ranked row's concrete identity, so match on the resolution.
        # Declared text matches directly; else the resolution, in the
        # ranked rows' identity form (`face:<instance>.<tag>`).
        # Unresolvable declared selectors still hang by text (a port
        # without a direction is ranked but not measurable).
        hangs_on: dict[str, set[str]] = {}
        for m in tree.measures:
            if m.block != name:
                continue
            declared = m.datum or "frame"
            ids = {declared}
            try:
                res = se_datums.resolve(tree, node, declared)
            except se_datums.MeasureError:
                res = None
            if res is not None and res.resolved is not None:
                ids.add(f"face:{res.resolved}" if res.kind == "face" else res.resolved)
            hangs_on[m.name] = ids
        rows = []
        for i, r in enumerate(ranked, 1):
            hanging = sorted(
                f"{m.name} (default)"
                if not m.datum
                else f"{m.name} (declared)"
                if m.datum == r.datum
                else f"{m.name} (declared {m.datum})"
                for m in tree.measures
                if m.block == name and r.datum in hangs_on.get(m.name, ())
            )
            rows.append(
                {
                    "rank": str(i),
                    "datum": r.datum,
                    "score": "—" if math.isinf(r.score) else f"{r.score:.4g}",
                    "reason": r.reason,
                    "measures": ", ".join(hanging) if hanging else "—",
                }
            )
        lines.append(
            render_agent_table(
                rows, schema=["rank", "datum", "score", "reason", "measures"]
            )
        )
    return "\n".join(lines)


def _region_measure_line(m: Any, tree: SeTree | None = None) -> str:
    """One region measure as one line: measurand, unit, band/value,
    strength, and whether anything computes it (slice B's computers) — and
    a pinned ``atoms:``/``sites:`` region that has gone stale. A count on
    an ``mcone:`` region reads its wall atoms inside the cone."""
    from precis_se.properties.computers import cone_atom_count

    if m.measurand is not None:
        what = f"measurand {measurand_name(m)} (tn{m.measurand_ref})"
    else:
        legacy = LEGACY_MEASURANDS.get(m.unit)
        what = f"unit {m.unit}" + (f" (≙ measurand {legacy})" if legacy else "")
    parts = [f"{m.block}.{m.name}", what]
    if m.measurand is not None:
        parts.append(f"unit {m.unit or '(categorical)'}")
    parts.append(f"band {_fmt_band(m)}")
    if m.value is not None:
        parts.append(f"value {_fmt_in_unit(m.value, m.unit)}")
    parts.append(m.strength)
    if not is_checked(m.measurand):
        parts.append("realised: — (no computer — measurand_unchecked)")
    elif m.measurand is not None and m.measurand in COMPUTERS and tree is not None:
        computer = COMPUTERS[m.measurand]
        try:
            realised = computer(tree, m)
        except Exception as exc:  # a read-time check never crashes the read
            realised = None
            parts.append(f"realised: — ({type(exc).__name__}: {exc})")
        else:
            if realised is None:
                reason = getattr(computer, "reason", None) or "no value"
                parts.append(f"realised: — ({reason})")
            else:
                parts.append(f"realised: {_fmt_in_unit(realised, m.unit)}")
    elif tree is not None and (cone := cone_atom_count(tree, m)) is not None:
        count, reason = cone
        parts.append(
            f"realised: {count:g} wall atom(s) in cone"
            if count is not None
            else f"realised: — ({reason or 'no value'})"
        )
    else:
        parts.append("realised: —")
    if tree is not None and se_datums.stale_pin_note(tree, m) is not None:
        parts.append(f"pin {m.datum_pin} STALE (region_pin_stale)")
    return "  - " + " · ".join(parts)


def _render_pockets(tree: SeTree) -> str:
    """``view='pockets'`` — every pocket (:mod:`precis_se.pockets`), one
    H2 per pocket so the pager breaks between pockets, then one line per
    region and one per region measure (membership derived from each
    measure's ``datum``). No pockets is an empty list, never an error."""
    found = [
        (name, pocket)
        for name in sorted(tree.blocks)
        for pocket in tree.blocks[name].pockets.values()
    ]
    lines = [
        f"# se pockets — {len(found)} pocket(s)  (a region's measures are "
        "the measures whose datum names its selector)"
    ]
    if not found:
        lines.append(
            "\n(no pockets declared)\n\n"
            'Next: create {"path": "se/edit", "id": "<id>", "ops": [{"op": "add_pocket", "block": "cavity", "name": "site", "regions": [{"selector": "patch:cavity.top@0,0+1e-9x1e-9", "measures": [{"name": "q_top", "measurand": "surface charge density", "min": -1.0, "max": -0.5, "strength": "hard"}]}]}]}'
        )
        return "\n".join(lines)
    for block, pocket in found:
        lines.append(f"\n## {block}.{pocket.name}")
        lines.append(
            f"shape: {pocket.shape or '— (unshaped)'} · regions: {len(pocket.regions)}"
        )
        for selector in pocket.regions:
            # Grouped by measurand identity (the taxon ref id — a slug is
            # only its current name), legacy unit-only measures first.
            members = sorted(
                se_region_measures(tree, block, selector),
                key=lambda m: (m.measurand_ref or 0, m.name),
            )
            lines.append(f"- region {selector} — {len(members)} measure(s)")
            lines.extend(_region_measure_line(m, tree) for m in members)
    return "\n".join(lines)


_NO_TRACE = (
    "no construction trace on this design — view='trace' reads the "
    "trace.json a workspace run stores on its job (structure and "
    "cad-bound macro blocks alike; atom asks stay structure-bound — "
    "precis-workspace-help); hand-built and generator blocks have none"
)

#: ``next=`` hint every ``view='trace'`` refusal carries (mcp-authoring):
#: the copy-pasteable call that lists the asks and their arg shapes.
_TRACE_NEXT = 'get {"path": "se/get", "id": "<slug>", "view": "trace"}'

#: The ``view='parameterize'`` call shape — its refusals' ``next=``.
_PARAM_NEXT = 'get {"path": "se/get", "id": "<slug>", "view": "parameterize", "frame": "<key>", "arg": "<arg name>"}'


class _BlockTrace(NamedTuple):
    """One bound block's trace access for ``view='trace'`` and the
    findings ``frame`` column: the bound scene (``maker`` ids index
    scene order — ``None`` for a cad-bound block, a solid has no atoms)
    and the run's parsed trace doc."""

    bound: str
    scene: Any
    meta: dict[str, Any]
    doc: dict[str, Any] | None


def _trace_context(tree: SeTree) -> dict[str, _BlockTrace]:
    """block name → its bound ref's scene + run trace doc
    (:attr:`SeTree.structures`/``cad_designs``/``traces`` resolvers;
    instance blocks map to their template's binding). Cad-bound (macro)
    blocks map too — ``scene`` is ``None`` — so a macro-only run's
    trace still answers the summary/frame/``against`` asks (gr514244);
    atom asks stay structure-bound (``_atom_lookup`` refuses them).
    Blocks with no binding or no loadable bound ref are absent."""
    resolver = getattr(tree, "structures", None)
    cad_resolver = getattr(tree, "cad_designs", None)
    traces = getattr(tree, "traces", None)
    out: dict[str, _BlockTrace] = {}
    for name, node in tree.blocks.items():
        owner = tree.blocks.get(node.template) if node.template else node
        owner = owner or node
        if not owner.bound:
            continue
        gen: dict[str, Any] = {}
        if owner.bound_kind == "structure":
            if resolver is None:
                continue
            bound = resolver(owner.bound)
            if bound is None:
                continue
            gen = (bound.meta or {}).get("generated") or {}
            doc = traces(gen.get("trace")) if traces is not None else None
            out[name] = _BlockTrace(
                bound=owner.bound,
                scene=bound.scene,
                meta=dict(bound.meta or {}),
                doc=doc,
            )
        elif owner.bound_kind == "cad":
            if cad_resolver is None:
                continue
            got = cad_resolver(owner.bound)
            if got is None:
                continue
            _design, meta = got
            gen = (meta or {}).get("generated") or {}
            doc = traces(gen.get("trace")) if traces is not None else None
            out[name] = _BlockTrace(
                bound=owner.bound,
                scene=None,
                meta=dict(meta or {}),
                doc=doc,
            )
    return out


def _split_atom_ref(tree: SeTree, text: Any) -> tuple[str | None, str | None]:
    """``(block token, atom ref)`` for the ``atom``/``atoms`` ask's forms:
    ``<block>/<AtomPath-or-label>`` (``p/w3/(2,1,A)``), ``<block>#<label>``
    (``p#aC12``), ``<#uid>/<path>`` (``#41/w3/(0,0,A)``), ``<se:UID#ORD>``,
    or a bare label/ordinal (``block`` comes from ``args['block']``)."""
    s = str(text).strip()
    m = re.match(r"^<?se:(\d+)#(\d+)>?$", s)
    if m:
        return f"#{m.group(1)}", m.group(2)
    if s.startswith("#"):
        mm = re.match(r"^#(\d+)[/:]?(.*)$", s)
        if mm:
            return f"#{mm.group(1)}", mm.group(2) or None
    hi = s.find("#")
    si = s.find("/")
    if hi != -1 and (si == -1 or hi < si):
        return s[:hi] or None, s[hi + 1 :]
    if si != -1:
        return s[:si], s[si + 1 :]
    return None, s or None


def _atom_lookup(
    ctx: dict[str, _BlockTrace],
    tree: SeTree,
    block_token: str | None,
    ref: str | None,
) -> tuple[str, int, Any] | str:
    """``(block name, scene ordinal, atom)`` or an error string. ``ref``
    is an ordinal (digits), a label, or an AtomPath — scene labels carry
    the path text, so one lookup covers all three."""
    from precis_se.identity import AmbiguousLabel

    try:
        node = resolve_block(tree, block_token or "")
    except AmbiguousLabel as exc:
        return str(exc)
    if node is None:
        return f"no block {block_token!r} on this design"
    owner = tree.blocks.get(node.template) if node.template else node
    bt = ctx.get((owner or node).name) or ctx.get(node.name)
    if bt is None:
        return f"block {node.name!r} binds no traced structure"
    if bt.scene is None:
        return (
            f"block {node.name!r} is cad-bound — atom asks read "
            "structure-bound (atomic) blocks only; try 'frame' or the "
            "block's made-by on its eye"
        )
    labels = list(bt.scene.atoms)
    if ref is None:
        return f"atom ref missing after {block_token!r}"
    if ref.isdigit():
        i = int(ref)
        if i >= len(labels):
            return f"{node.name!r} has {len(labels)} atoms — no ordinal {i}"
        return node.name, i, bt.scene.atoms[labels[i]]
    bt.scene.number_atoms()
    ref = bt.scene.resolve_atom(ref)
    if ref not in bt.scene.atoms:
        shown = ", ".join(bt.scene.atom_name(la) for la in labels[:8])
        return f"no atom {ref!r} on {node.name!r} (atoms: {shown}…)"
    return node.name, labels.index(ref), bt.scene.atoms[ref]


def _finding_frames(tree: SeTree, subjects: list[str]) -> dict[str, str]:
    """subject → ``main.py:30 bundle → junction#7`` for findings whose
    subject resolves to a traced entity (an atom path's ``maker``, a
    block/port's ``generated.frame``/``annotations.frame``) — the frame
    column ``view='validate'``/``view='drc'`` gain once a workspace-built
    structure is bound. Empty dict when nothing resolves (or no trace
    exists): the column is omitted, not emptied."""
    ctx = _trace_context(tree)
    if not ctx:
        return {}
    from precis_se.traceview import Trace, creator_text

    traces = {id(bt.doc): Trace(bt.doc) for bt in ctx.values() if bt.doc is not None}
    if not traces:
        return {}
    out: dict[str, str] = {}
    for subject in subjects:
        head = subject.split("—")[0].strip()
        got: Any = None
        if "/" in head or "#" in head:
            blk, ref = _split_atom_ref(tree, head)
            hit = _atom_lookup(ctx, tree, blk, ref)
            if not isinstance(hit, str):
                _name, _i, atom = hit
                bt = ctx.get(_name)
                if bt is not None and bt.doc is not None:
                    got = (traces[id(bt.doc)], atom.maker)
        if got is None:
            blk, _, port = head.partition(".")
            node = tree.blocks.get(blk)
            if node is None:
                continue
            owner = tree.blocks.get(node.template) if node.template else node
            bt = ctx.get((owner or node).name) or ctx.get(node.name)
            if bt is None or bt.doc is None:
                continue
            fid = None
            if port:
                p = effective_ports(tree, node).get(port)
                ann = getattr(p, "annotations", None) or {}
                fid = ann.get("frame")
            if fid is None:
                fid = (bt.meta.get("generated") or {}).get("frame")
            got = (traces[id(bt.doc)], fid)
        tr, fid = got
        if fid is None:
            continue
        fr = tr.maker_frame(int(fid))
        if fr is not None:
            out[subject] = creator_text(tr, fr)
    return out


def _anchor_resolves(tree: SeTree, anchor: str) -> bool:
    """An ``about`` anchor resolves as a block name, or as a
    ``'block.measure'`` pair (split on the last dot, the relation-source
    rule)."""
    if anchor in tree.blocks:
        return True
    blk, sep, msr = anchor.rpartition(".")
    if not sep:
        return False
    return any(m.block == blk and m.name == msr for m in tree.measures)


def _note_line(tree: SeTree, n: Any) -> str:
    when = n.created_at.strftime("%Y-%m-%d") if n.created_at else "(unsaved)"
    parts = [f"- **{n.name}** ({n.kind}, {n.origin}, {when}): {n.body}"]
    if n.re is not None:
        target = any(x.name == n.re for x in tree.notes)
        parts.append(
            f"  re: {n.re}" + ("" if target else " (orphaned — that note was removed)")
        )
    if n.about:
        rendered = [
            a if _anchor_resolves(tree, a) else f"{a} (dangling)" for a in n.about
        ]
        parts.append(f"  about: {', '.join(rendered)}")
    return "\n".join(parts)


def _render_interview(tree: SeTree) -> str:
    """``view='interview'`` — the interrogation ledger
    (:mod:`precis_se.notes`): open questions first (what a propose job —
    or a human — should answer next), then the full timeline in created
    order. A question is *open* until a live answer/decision names it in
    ``re`` (derived, never stored)."""
    if not tree.notes:
        return (
            "# se interview\n\n(no notes yet — the ledger is empty)\n\n"
            'Next: create {"path": "se/edit", "id": "<id>", "ops": [{"op": "add_note", "name": "q-bore", "kind": "question", "text": "what bearing bore?", "about": ["wheel.bore_d"]}]}'
            " — answers/decisions link "
            "back via 're'"
        )
    open_qs = se_notes.open_questions(tree.notes)
    lines = [
        f"# se interview — {len(tree.notes)} note(s), {len(open_qs)} open question(s)"
    ]
    if open_qs:
        lines.append("\n## open questions (unanswered — answer or decide)")
        for n in open_qs:
            lines.append(_note_line(tree, n))
    lines.append("\n## timeline")
    for n in tree.notes:
        lines.append(_note_line(tree, n))
    return "\n".join(lines)


def _render_freedom(tree: SeTree) -> str:
    """``view='freedom'`` — :mod:`precis_se.freedom`: what is still
    undecided, and by whom. DRC's honest counterpart — this view lists
    liberties, not defects."""
    report = se_freedom.freedom(tree)
    lines = ["# se freedom — what is still undecided, and by whom"]
    empty = not (
        report.motions
        or report.unconnected
        or report.undecided
        or report.unenveloped
        or report.soft_measures
        or report.loads_recorded
        or report.proposed_facets
    )
    if empty:
        lines.append(
            f"\n(nothing undecided that this view can see — "
            f"{len(tree.blocks)} block(s), {len(tree.measures)} "
            "measure(s). An EMPTY design also reads as fully decided "
            "here: pair with view='validate' for filled-fraction honesty)"
        )
        return "\n".join(lines)
    if report.motions:
        lines.append("\n## kinematic freedom (declared moving joints)")
        for mo in report.motions:
            axis = _fmt3(mo.axis) if mo.axis else "no axis"
            lines.append(f"- {mo.subject}: {mo.klass} ({axis})")
    if report.unconnected:
        lines.append("\n## unconnected blocks (free in all 6 DOF)")
        lines.append("- " + ", ".join(report.unconnected))
    if report.undecided:
        lines.append("\n## undecided measures")
        lines.append(
            render_agent_table(
                [
                    {
                        "measure": u.measure,
                        "state": u.state,
                        "band": (
                            f"[{_fmt_in_unit(u.band[0], u.unit)}, "
                            f"{_fmt_in_unit(u.band[1], u.unit)}]"
                            if u.band
                            else "—"
                        ),
                        "unit": u.unit,
                        "origin": u.origin,
                    }
                    for u in report.undecided
                ],
                schema=["measure", "state", "band", "unit", "origin"],
            )
        )
    if report.unenveloped:
        lines.append("\n## blocks without an envelope (space unclaimed)")
        lines.append("- " + ", ".join(report.unenveloped))
    if report.soft_measures or report.loads_recorded:
        lines.append("\n## declared but unevaluated (no engaged consumer yet)")
        if report.soft_measures:
            lines.append(
                f"- soft measure(s): {', '.join(report.soft_measures)} — "
                "objectives, evaluated by nothing until compliance "
                "advisories ship (ship-order step 6)"
            )
        if report.loads_recorded:
            lines.append(
                f"- {report.loads_recorded} block(s)/connect(s) carry "
                "loads — recorded intent; the deformation/compression "
                "evaluators are ship-order step 6"
            )
    by_whom = ", ".join(f"{k}: {v}" for k, v in sorted(report.measure_origins.items()))
    if by_whom:
        lines.append(f"\nmeasure origins — {by_whom}")
    if report.proposed_facets:
        lines.append(
            "proposed (revisable) facets: " + ", ".join(report.proposed_facets)
        )
    return "\n".join(lines)


def _region_pin_findings(store: Any, tree: SeTree) -> list[se_validate.ValidationIssue]:
    """``region_pin_stale`` (warn): one per ``atoms:``/``sites:`` measure
    whose block is bound to a different structure (or a later version of
    it) than the one the indices were declared against
    (:func:`precis_se.datums.stale_pin_note`). Store-aware — the current
    version is a ``structure`` ref's ``meta['version']`` — so it lives
    here, beside the other store-read passes, not in the store-free
    ``se_drc.drc``."""
    if tree.structure_versions is None:
        tree.structure_versions = persist.structure_version_resolver(store)
    out: list[se_validate.ValidationIssue] = []
    for m in tree.measures:
        note = se_datums.stale_pin_note(tree, m)
        if note is not None:
            out.append(
                se_validate.ValidationIssue(
                    rule="region_pin_stale",
                    subject=f"{m.block}.{m.name}",
                    detail=note,
                    severity="warn",
                )
            )
    return out


_FINDING_SCHEMA = [
    "id",
    "severity",
    "rule",
    "subject",
    "measured",
    "expected",
    "comparison",
    "detail",
]
_FINDING_SCHEMA_DELTA = [
    "id",
    "delta",
    "severity",
    "rule",
    "subject",
    "measured",
    "expected",
    "comparison",
    "detail",
]


def _render_drc(
    tree: SeTree,
    store: Any,
    ref_id: int,
    scenario_line: str = "",
    args: dict[str, Any] | None = None,
) -> str:
    """``view='drc'`` — the graph-tier report (:mod:`precis_se.drc`):
    findings under the filled-fraction header (same honesty rule as
    validate — a clean empty design is unfilled, not done) and the
    governing-scenario line (``scenario_line``, the design core rental —
    the handler resolves it; this stays store-free), then the DOF probe
    outcomes (including honest skips) and any stack-up problems' full
    rows.

    ``se_drc.drc(tree)`` itself stays store-free by contract (its own
    docstring says so); the joining-precedent findings
    (:mod:`precis_se.precedent`, blocktree slice 5) need the store (an
    rxn's ``reaction_class`` + precedent count, a foreign template's
    design ref id) so they are read here, the one place in this render
    that already has ``store``/``ref_id`` on hand, and appended AFTER
    ``drc()``'s own findings — never inside it.

    :func:`precis_se.chain.findings.findings` is the first handler-side
    pass that **replaces** pure findings rather than appending: a
    single-stranded span measured against ssDNA's coded persistence length
    and again against the design's own ``material`` Lp row would be two
    findings about one span, and the store-read value is strictly better
    information. It returns the rules it supersedes alongside its rows and
    the drop happens **here**, at the one place that owns this list —
    never inside the pass, and never by the pass mutating what
    ``se_drc.drc`` returned."""
    previous = se_finding_id.parse_previous(args)
    report = se_drc.drc(tree, load_cases=_load_cases_arg(tree, args))
    report.findings.extend(se_precedent.findings(store, tree, ref_id))
    report.findings.extend(se_kinematics_drc.findings(store, tree, ref_id))
    report.findings.extend(_region_pin_findings(store, tree))
    chain_extra = se_chain_findings.findings(store, tree, ref_id)
    if chain_extra.supersedes:
        report.findings = [
            f for f in report.findings if f.rule not in chain_extra.supersedes
        ]
    report.findings.extend(chain_extra.rows)
    # Flat-pack checks (me694692 build
    # 3): read the design's meta['flatpack'] params home — store-aware,
    # so they live here, not in the store-free drc() — and are appended
    # after the other store-aware passes like the precedent/kinematics
    # rows above.
    report.findings.extend(se_flatpack_checks.findings(store, tree, ref_id))
    # mold.undercut (se-cylinder-wrap-mold slice 2): relief leaves on
    # cad-bound blocks are checked against their own slide pull — an
    # error finding refuses the map until clipped via view='mold'.
    report.findings.extend(se_mold.findings(store, tree, ref_id))
    fill_line = _fill_fraction_line(tree)
    if scenario_line:
        fill_line = f"{fill_line}\n{scenario_line}"
    lines: list[str] = []
    fmap = _finding_frames(tree, [f.subject for f in report.findings])
    drc_rows, delta_text = se_finding_id.annotate(
        [
            {
                "severity": f.severity,
                "rule": f.rule,
                "subject": f.subject,
                "measured": f.measured_text,
                "expected": f.expected_text,
                "comparison": f.comparison or "",
                "detail": f.detail,
                **({"frame": fmap[f.subject]} if f.subject in fmap else {}),
            }
            for f in report.findings
        ],
        [se_finding_id.finding_id(f.rule, f.subject) for f in report.findings],
        previous,
    )
    if not report.findings:
        lines.append(f"✓ no DRC findings\n{fill_line}")
        if delta_text:
            lines.append(f"\n{delta_text}")
    else:
        n_error = sum(1 for f in report.findings if f.severity == "error")
        n_warn = sum(1 for f in report.findings if f.severity == "warn")
        lines.append(f"# {n_error} error(s), {n_warn} warning(s)\n{fill_line}\n")
        if delta_text:
            lines.append(f"{delta_text}\n")
        drc_schema = _FINDING_SCHEMA_DELTA if previous is not None else _FINDING_SCHEMA
        if fmap:
            drc_schema = [*drc_schema[:-1], "frame", drc_schema[-1]]
        lines.append(render_agent_table(drc_rows, schema=drc_schema))
    if report.dof_probes:
        lines.append("")
        lines.append("## declared-vs-derived DOF (axis-travel probe, advisory)")
        lines.append(
            render_agent_table(
                [
                    {"connect": p.subject, "class": p.klass, "outcome": p.outcome}
                    for p in report.dof_probes
                ],
                schema=["connect", "class", "outcome"],
            )
        )
    problems = [r for r in report.stackup if r.problem is not None]
    if problems:
        lines.append("")
        lines.append("## stack-up problems (full rows in view='measures')")
        lines.append(
            render_agent_table(
                _stackup_rows(problems),
                schema=["measure", "declared", "derived", "chain", "status"],
            )
        )
    return "\n".join(lines)


def _findings_table(findings: list[se_validate.ValidationIssue]) -> str:
    """The ``view='print'`` findings table — ``measured``/``expected``/
    ``suggested_fix`` plus the derived ``comparison`` column (gr551980:
    the measured-vs-threshold verdict spelled out, e.g. ``measured
    0.62 mm < 0.80 mm (min_wall)``)."""
    return render_agent_table(
        [
            {
                "severity": f.severity,
                "rule": f.rule,
                "subject": f.subject,
                "measured": f.measured_text,
                "expected": f.expected_text,
                "comparison": f.comparison or "",
                "detail": f.detail,
                "suggested_fix": f.suggested_fix or "",
            }
            for f in findings
        ],
        schema=[
            "severity",
            "rule",
            "subject",
            "measured",
            "expected",
            "comparison",
            "detail",
            "suggested_fix",
        ],
    )


def _frame_origin(report: se_printing.BlockPrintReport) -> str:
    """``pinned`` / ``proposed`` / ``simp`` — the last when the frame was
    baked in by a SIMP solve (:attr:`~precis_se.printing.BlockPrintReport.
    search_skipped`), which is a pin the block did not choose by hand."""
    if report.search_skipped:
        return "simp"
    return "pinned" if report.pinned else "proposed"


def _summary_skips_mesh_checks(report: se_printing.BlockPrintReport) -> bool:
    """True when a ``mesh_checks=False`` report is realized with a build
    frame — the shipped-mesh rules (``floating_island``,
    ``slicer_cantilever``) had a mesh to judge but did not run."""
    return (
        not report.mesh_checked
        and report.printed is not None
        and report.chosen_down is not None
    )


def _mesh_checks_not_run_line(blocks: list[str]) -> str:
    """The summary's one-line notice that the shipped-mesh rules did not run."""
    names = blocks[0] if len(blocks) == 1 else "<block>"
    return (
        "shipped-mesh checks (floating_island, slicer_cantilever) not run in "
        f'this summary — view=\'print\' "block": "{names}" runs them'
    )


def _render_print_summary(report: se_printing.BlockPrintReport) -> str:
    """One ``## block`` section of ``view='print'``'s no-args summary —
    mode, realized/unrealized, the proposed/pinned frame with its score,
    then findings. The shipped-mesh rules do not run here, and a section
    without findings says so rather than reading as a clean mesh."""
    lines = [f"## {report.block} — mode {report.mode}", *report.check_notes]
    if report.printed is None:
        if not report.check_notes:
            lines.append("unrealized — no bound cad design yet")
    else:
        lines.append(
            f"realized: {report.printed.volume_after_m3 * 1e9:.4g} mm³ "
            f"({len(report.printed.features)} stamped feature(s))"
        )
        if report.chosen_down is not None:
            origin = _frame_origin(report)
            score_bit = (
                f", score {report.chosen_score.total:.4g}"
                if report.chosen_score is not None
                else ""
            )
            lines.append(
                f"build frame ({origin}): "
                f"down={se_printing.format_down(report.chosen_down)}{score_bit}"
            )
            if report.best_other:
                lines.append(f"vs best: {report.best_other}")
            if report.search_skipped:
                lines.append(report.search_skipped)
    skipped = _summary_skips_mesh_checks(report)
    if report.findings:
        lines.append(_findings_table(report.findings))
    else:
        lines.append(
            "no findings from the checks run here" if skipped else "no findings"
        )
    return "\n".join(lines)


def _mesh_check_counts_line(report: se_printing.BlockPrintReport) -> str:
    """The block view's one line on the shipped-mesh rules: the counts
    (``0`` included) when they ran, ``not run`` plus the reason when not."""
    skip_reasons = [
        f.detail
        for f in report.findings
        if f.rule in ("floating_island", "slicer_cantilever")
        and f.severity == "info"
        and "skipped" in f.detail
    ]
    if report.pitch is None and report.print_mesh is not None:
        skip_reasons.append("the mode's layer_height does not resolve")
    if not report.mesh_checked or report.print_mesh is None:
        reason = "; ".join(skip_reasons)
        return "shipped-mesh checks: not run" + (f" — {reason}" if reason else "")
    pm = report.print_mesh
    if skip_reasons:
        return "shipped-mesh checks: not run — " + "; ".join(skip_reasons)
    shipped = [f for f in report.findings if f.severity != "info"]
    islands = 0
    for f in shipped:
        if f.rule != "floating_island":
            continue
        m = re.search(r"\((\d+) in total\)", f.detail)
        # the overflow line stands for every island past the listed ones
        islands += int(m.group(1)) - se_printing.MAX_LISTED_ISLANDS if m else 1
    canti = [f for f in shipped if f.rule == "slicer_cantilever"]
    n_err = sum(f.severity == "error" for f in canti)
    n_warn = sum(f.severity == "warn" for f in canti)
    return (
        f"shipped-mesh checks ({len(pm.parts)} part(s), build frame, welded"
        + (f", tail lift tol {pm.tol_mm:.3g} mm" if pm.tol_mm is not None else "")
        + f"): floating_island {islands} · slicer_cantilever {n_err} error / "
        f"{n_warn} warn"
    )


def _render_print_block(report: se_printing.BlockPrintReport) -> str:
    """``view='print' args={'block': ...}`` — one block's full
    orientation-candidate table plus findings."""
    lines = [
        f"# view='print' — {report.block} (mode {report.mode})",
        *report.check_notes,
    ]
    if report.printed is None:
        lines.append("")
        if not report.check_notes:
            lines.append("unrealized — no bound cad design yet")
            lines.append("")
        lines.append(
            _findings_table(report.findings) if report.findings else "no findings"
        )
        return "\n".join(lines)
    lines.append(
        f"volume: {report.printed.volume_before_m3 * 1e9:.4g} mm³ before, "
        f"{report.printed.volume_after_m3 * 1e9:.4g} mm³ after "
        f"{len(report.printed.features)} stamped feature(s)"
    )
    if report.chosen_down is not None:
        origin = _frame_origin(report)
        lines.append("")
        lines.append(
            f"build frame ({origin}): down={se_printing.format_down(report.chosen_down)}"
        )
        if report.best_other:
            lines.append(f"vs best: {report.best_other}")
        if report.search_skipped:
            lines.append(report.search_skipped)
        if report.candidates:
            top = report.candidates[: se_printing.CANDIDATE_TABLE_N]
            term_keys = sorted(top[0].terms.keys())
            lines.append("")
            lines.append(
                render_agent_table(
                    [
                        {
                            "down": se_printing.format_down(c.down),
                            "score": f"{c.score:.4g}",
                            **{k: f"{c.terms[k]:.4g}" for k in term_keys},
                        }
                        for c in top
                    ],
                    schema=["down", "score", *term_keys],
                )
            )
    if report.chosen_down is not None:
        lines.append("")
        lines.append(_mesh_check_counts_line(report))
    lines.append("")
    lines.append(_findings_table(report.findings) if report.findings else "no findings")
    return "\n".join(lines)


def _fab_fdm_cell(
    name: str, mode: str, report: se_printing.BlockPrintReport
) -> tuple[str, str]:
    """``view='fab'``'s ``(status, handle)`` pair for one fdm-family row —
    se-print-implementer.md's status priority: unrealized, else abstract
    joints, else the process-finding count, else the frame's pinned/
    proposed origin."""
    if report.printed is None:
        return "unrealized", f"realize(block={name!r}, mode={mode!r})"
    bits = ["realized"]
    n_abs = sum(1 for f in report.findings if f.rule == "abstract_joint")
    if n_abs:
        bits.append(f"abstract joints: {n_abs}")
    other = [
        f
        for f in report.findings
        if f.rule != "abstract_joint" and f.severity != "info"
    ]
    if other:
        bits.append(f"print-checked: {len(other)} finding(s)")
    elif not n_abs:
        bits.append("pinned" if report.pinned else "proposed")
    handle = f'view=\'print\' "block": {json.dumps(name, ensure_ascii=False, default=str)}, "fmt": "stl"'
    return ", ".join(bits), handle


def _group_frame_origin(report: se_printgroup.GroupPrintReport) -> str:
    """``pinned`` / ``simp`` / ``proposed`` for a group's frame — the same
    vocabulary :func:`_frame_origin` uses for one block."""
    if report.pinned:
        return "pinned"
    if report.search_skipped:
        return "simp"
    return "proposed"


def _group_header_lines(report: se_printgroup.GroupPrintReport) -> list[str]:
    """The lines both group renders share: the roll-up, the frame, the
    skipped-search receipt, one line per member."""
    lines = [
        f"members: {report.member_count} ("
        f"printed {report.count(se_printgroup.PRINTED)}, "
        f"stand-in {report.count(se_printgroup.STAND_IN)}, "
        f"unrealized {report.count(se_printgroup.UNREALIZED)}, "
        f"skipped {report.count(se_printgroup.SKIPPED)}"
        + (
            f", nested groups {n_nested}"
            if (n_nested := report.count(se_printgroup.NESTED))
            else ""
        )
        + ")"
    ]
    if report.chosen_down is not None:
        score_bit = (
            f", score {report.chosen_score.total:.4g} (union of the members)"
            if report.chosen_score is not None
            else ""
        )
        lines.append(
            f"group build frame ({_group_frame_origin(report)}): "
            f"down={se_printing.format_down(report.chosen_down)}{score_bit}"
        )
        if report.best_other:
            lines.append(f"vs best: {report.best_other}")
        if report.search_skipped:
            lines.append(report.search_skipped)
    else:
        lines.append("no build frame — nothing placed")
    lines.extend(f"- {m.block}: {m.note}" for m in report.members)
    if report.manufacture is not None:
        lines.extend(_manufacture_lines(report))
    return lines


def _manufacture_lines(report: se_printgroup.GroupPrintReport) -> list[str]:
    """The ``manufacture`` block of a group render: the joint plan, then —
    once realized — the fused design, its objects, the measured gaps, the
    cavities with their pause heights, the elided fasteners."""
    detail: se_manufacture.ManufactureDetail = report.manufacture
    plan = detail.plan
    lines: list[str] = []
    comps = plan.components()
    lines.append(
        "fused components: "
        + (
            "; ".join("+".join(c) for c in comps)
            if comps
            else "none (no printed member placed)"
        )
    )
    if plan.dof_edges:
        lines.append(
            "DOF joints (each printed side carved back gap/2 from its partner): "
            + "; ".join(f"{e.subject} ({e.klass})" for e in plan.dof_edges)
        )
        if plan.bridged:
            lines.append(
                "BRIDGED by a rigid path — not print-in-place, export refused: "
                + "; ".join(f"{e.a}–{e.b}" for e in plan.bridged)
            )
    else:
        lines.append("DOF joints: none")
    s = detail.summary
    if not detail.realized:
        cav = [str(c["block"]) for c in s.get("cavities") or []]
        lines.append("cavities planned: " + (", ".join(cav) if cav else "none"))
        eli = [str(e["block"]) for e in s.get("elided") or []]
        lines.append("fasteners to elide: " + (", ".join(eli) if eli else "none"))
        lines.append(
            "fused realization: none yet — see the manufacture_unrealized finding"
        )
        return lines
    gap = s.get("gap_m")
    fit = s.get("fit_m")
    lines.append(
        f"fused design {detail.cad_slug!r}: pitch "
        f"{format_quantity(float(s.get('pitch_m') or 0.0), 'length')} "
        f"({s.get('pitch_source')}), gap "
        + (
            f"{format_quantity(float(gap), 'length')} ({s.get('gap_source')}"
            + (
                f", floor {s['gap_floor_mm']:g} mm"
                if s.get("gap_floor_mm") is not None
                else ", floor uncalibrated"
            )
            + ")"
            if gap is not None
            else "— (no DOF joint)"
        )
        + ", fit "
        + (f"{format_quantity(float(fit), 'length')}" if fit is not None else "—")
        + ", blend "
        + (
            f"{format_quantity(float(s.get('blend_m') or 0.0), 'length')}"
            if s.get("blend_m")
            else "0 (plain min)"
        )
        + (" — STALE, see manufacture_stale" if detail.stale else "")
    )
    parts = list(s.get("parts") or [])
    export = dict(s.get("export") or {})
    shape = export.get("shape") or s.get("grid") or []
    lines.append(
        "root: analytic member trees (holes and their compensation intact) + a "
        "field leaf only where a field op is required; export grid "
        + ("x".join(str(int(n)) for n in shape) if shape else "?")
        + f" at pitch {format_quantity(float(s.get('pitch_m') or 0.0), 'length')}"
        + (
            f" ({int(export['cells'])} export cells + "
            f"{int(s.get('field_cells') or 0)} field cells)"
            if export.get("cells") is not None
            else ""
        )
    )
    for p in parts:
        kind = "cavity " if p.get("kind") == "cavity" else ""
        grid_bits = (
            " "
            + "x".join(str(int(n)) for n in p["grid"])
            + f" = {p.get('cells')} cells"
            if p.get("grid")
            else ""
        )
        lines.append(f"- {kind}{p.get('block')}: {p.get('form')}{grid_bits}")
    objs = s.get("objects") or []
    lines.append(
        f"objects ({len(objs)}, one per connected component): "
        + ", ".join(str(o["name"]) for o in objs)
    )
    for g in detail.gaps:
        lines.append(
            f"gap {g['a']}–{g['b']}: measured "
            f"{format_quantity(float(g['measured_m']), 'length')} min separation "
            f"({g['subject']})"
        )
    if detail.pauses:
        for block, height, source in detail.pauses:
            lines.append(
                f"cavity {block!r} ({source}): top layer at "
                f"{format_quantity(height, 'length')} above the bed — mid-print "
                "pause here to insert the part (no insertion path is searched; "
                "the bambuuzle rung injects the pause)"
            )
    elif detail.cavities:
        lines.append(
            "cavities: "
            + ", ".join(str(c["block"]) for c in detail.cavities)
            + " (pause heights need a build frame)"
        )
    else:
        lines.append("cavities: none")
    lines.append(
        "elided fasteners: " + (", ".join(detail.elided) if detail.elided else "none")
    )
    return lines


def _render_group_summary(report: se_printgroup.GroupPrintReport) -> str:
    """One ``## group`` section of ``view='print'``'s no-args summary."""
    lines = [
        f"## {report.root} — print group, intent {report.intent}, mode {report.mode}",
        *_group_header_lines(report),
    ]
    lines.append(_findings_table(report.findings) if report.findings else "no findings")
    return "\n".join(lines)


def _render_group_block(report: se_printgroup.GroupPrintReport) -> str:
    """``view='print' args={'block': <group root>}`` — the group frame, the
    candidate table (when a search ran), every member's findings."""
    lines = [
        f"# view='print' — {report.root} (print group, intent "
        f"{report.intent}, mode {report.mode})",
        "",
        *_group_header_lines(report),
    ]
    if report.candidates:
        top = report.candidates[: se_printing.CANDIDATE_TABLE_N]
        term_keys = sorted(top[0].terms.keys())
        lines.append("")
        lines.append(
            render_agent_table(
                [
                    {
                        "down": se_printing.format_down(c.down),
                        "score": f"{c.score:.4g}",
                        **{k: f"{c.terms[k]:.4g}" for k in term_keys},
                    }
                    for c in top
                ],
                schema=["down", "score", *term_keys],
            )
        )
    lines.append("")
    lines.append(_findings_table(report.findings) if report.findings else "no findings")
    lines.append("")
    if report.manufacture is not None and not report.manufacture.realized:
        lines.append(
            f"Next: realize(block={report.root!r}, strategy='manufacture', "
            "gap=<m>, fit=<m>, blend=<m>?) fuses the group; then view='print' "
            f'"block": {json.dumps(report.root, ensure_ascii=False, default=str)}, "fmt": "3mf" writes one object '
            "per connected component."
        )
    elif report.manufacture is not None:
        lines.append(
            f'Next: view=\'print\' "block": {json.dumps(report.root, ensure_ascii=False, default=str)}, "fmt": "3mf" '
            "writes one 3MF, one object per connected component of the fused "
            "root, in the group frame."
        )
    else:
        lines.append(
            f'Next: view=\'print\' "block": {json.dumps(report.root, ensure_ascii=False, default=str)}, "fmt": "3mf" '
            "writes one 3MF, one object per member, in the group frame."
        )
    return "\n".join(lines)


def _fab_group_cell(report: se_printgroup.GroupPrintReport) -> tuple[str, str]:
    """``view='fab'``'s ``(status, handle)`` for a print group's one row:
    the intent, member count, stand-in count, and the artifact handle."""
    bits = [
        f"print group (intent {report.intent})",
        f"{report.member_count} member(s)",
    ]
    if report.manufacture is not None:
        detail: se_manufacture.ManufactureDetail = report.manufacture
        if detail.realized:
            bits.append(
                f"intent manufacture, {len(detail.summary.get('objects') or [])} "
                f"objects, {len(detail.cavities)} cavities, "
                f"{len(detail.elided)} elided"
            )
        else:
            bits.append("intent manufacture, not fused yet")
    else:
        bits.append(f"{report.count(se_printgroup.STAND_IN)} stand-in(s)")
    serious = [f for f in report.findings if f.severity != "info"]
    if serious:
        bits.append(f"{len(serious)} finding(s)")
    elif report.chosen_down is not None:
        bits.append(_group_frame_origin(report))
    handle = f'view=\'print\' "block": {json.dumps(report.root, ensure_ascii=False, default=str)}, "fmt": "3mf"'
    return ", ".join(bits), handle


#: Share of a donor's excitation an UNDECLARED pair has to reach before
#: it is worth a finding — a comm-system crosstalk threshold, not a
#: numerical tolerance (hence no ``*_EPS``/``*_TOL`` name): below it, two
#: chromophores merely being in the same design is not actionable; above
#: it, an agent that thought it was building one channel has quietly
#: built two.
_CROSSTALK_NOTABLE_FRACTION = 0.05


def _fret_length(value_m: float) -> str:
    """One FRET-scale length for a human reader — same neat SI-prefixed
    formatter the rest of se's views use (:func:`_mm`'s sibling), so a
    5 nm separation reads as ``5 nm`` and not ``5e-09 m``."""
    return format_quantity(value_m, "length")


def _isolation_str(db: float) -> str:
    if math.isinf(db):
        return "+∞ dB" if db > 0 else "−∞ dB"
    return f"{db:+.1f} dB"


def _fret_chromophores(
    tree: SeTree,
) -> tuple[
    dict[str, tuple[fret.Chromophore, NDArray[np.float64], NDArray[np.float64]]],
    list[str],
]:
    """Every block with an effective chromophore, resolved to its physics
    card plus its world-space position/dipole — the collection step
    shared by every section of ``view='fret'``.

    World placement matches ``view='clearance'``'s own v1 convention
    (:func:`_pair_clearance`/``precis_se.validate._posed_component``): a
    block's own ``pose``/``rot`` ARE its world placement, never composed
    through a parent chain — nested-frame inheritance is a later
    increment, tracked in the same place clearance's is, and this view
    stays consistent with the rest of se rather than quietly disagreeing
    about what "world space" means.

    A card that fails to build (a stored dipole that norms to zero, a
    donor emission spectrum that integrates to zero) is excluded rather
    than raised through — se designs are suggestive by contract, and a
    half-built optical card is a finding for the header, never a crash
    for the whole view."""
    chromo: dict[
        str, tuple[fret.Chromophore, NDArray[np.float64], NDArray[np.float64]]
    ] = {}
    bad: list[str] = []
    for name in sorted(tree.blocks):
        node = tree.blocks[name]
        raw = effective_chromophore(tree, node)
        if raw is None:
            continue
        try:
            card = fret.chromophore_from_spec(raw)
            position = np.asarray([float(v) for v in node.pose], dtype=np.float64)
            r_world = cad_rotation(*(float(v) for v in node.rot)).R
            world_dip = fret.world_dipole(card.dipole, r_world)
        except (fret.FretError, TypeError, ValueError, IndexError) as exc:
            bad.append(f"{name}: {exc}")
            continue
        chromo[name] = (card, position, world_dip)
    return chromo, bad


def _render_fret(tree: SeTree) -> str:
    """``view='fret'`` — the L4 optical-link (FRET) budget: every
    chromophore-bearing block's realised transfer channels, solved
    together per donor (:func:`precis_se.fret.solve_donor` — the
    competition the physics enforces, never a per-pair number in
    isolation), checked against any connect's declared ``optical``
    requirement, and flagged for the geometry pitfalls the r⁻⁶ formula
    itself cannot see (an orientation null, a too-close Dexter pair,
    unintended crosstalk to a block nobody declared a link to).

    Never stored: a design's poses move underneath it on every edit, so
    this is recomputed from the realised geometry on every read — the
    same rule ``view='clearance'``/``view='drc'`` already follow.
    """
    optics = tree.optics or {}
    medium_declared = tree.optics is not None
    medium_index = float(optics.get("medium_index", fret.DEFAULT_MEDIUM_INDEX))
    excitation_nm = optics.get("excitation_nm")

    chromo, bad = _fret_chromophores(tree)
    lines: list[str] = [f"# fret — {len(chromo)} chromophore block(s)"]
    if medium_declared:
        lines.append(f"medium index: {medium_index:g} (declared)")
    else:
        lines.append(
            f"medium index: {medium_index:g} (ASSUMED — set_optics not "
            "declared; this is precis_se.fret.DEFAULT_MEDIUM_INDEX, not a "
            "measured value)"
        )
    if excitation_nm is not None:
        lines.append(f"pump: {float(excitation_nm):g} nm")
    else:
        lines.append(
            "pump: not declared (set_optics excitation_nm=) — "
            "spectral crosstalk NOT evaluated"
        )
    for msg in bad:
        lines.append(f"⚠ {msg} — excluded from the budget")
    # An array node is ONE row in `tree.blocks`; its members are derived at
    # read time and have no poses here. Counting it once at the array
    # node's own pose is an undercount of N-1 emitters, and an undercount
    # that looks like an answer is worse than no answer — so say it.
    arrayed = sorted(
        name
        for name, node in tree.blocks.items()
        if node.array is not None and effective_chromophore(tree, node) is not None
    )
    for name in arrayed:
        lines.append(
            f"⚠ '{name}' is an array of chromophore blocks — counted ONCE at "
            "the array node's own pose. Members are derived at read time and "
            "are not expanded here, so this budget undercounts both the "
            "emitters and the crosstalk between them"
        )

    if not chromo:
        lines.append("")
        lines.append(
            "no optical domain in this design — no block carries a "
            "chromophore card (set_chromophore to add one)"
        )
        return "\n".join(lines)

    ids = {name: i for i, name in enumerate(sorted(chromo))}
    id_names = {i: name for name, i in ids.items()}
    budgets: dict[str, fret.DonorBudget] = {}
    for donor_name, (donor_card, donor_pos, donor_dip) in chromo.items():
        acceptors = [
            fret.PairGeometry(
                block_uid=ids[acc_name],
                chromophore=acc_card,
                separation=acc_pos - donor_pos,
                world_dipole=acc_dip,
            )
            for acc_name, (acc_card, acc_pos, acc_dip) in chromo.items()
            if acc_name != donor_name
        ]
        budgets[donor_name] = fret.solve_donor(
            donor_uid=ids[donor_name],
            donor=donor_card,
            donor_world_dipole=donor_dip,
            acceptors=acceptors,
            refractive_index=medium_index,
        )

    if len(chromo) == 1:
        (only,) = chromo
        lines.append("")
        lines.append(
            f"only one chromophore block ('{only}') — a donor with no "
            "acceptor in range is not an error"
        )
        return "\n".join(lines)

    lines.append("")
    lines.append("## per-donor budget (channels strongest-first)")
    for name in sorted(chromo):
        card = chromo[name][0]
        budget = budgets[name]
        lines.append("")
        lines.append(f"### {name} — donor, τ={card.lifetime_s:g} s")
        if not budget.channels:
            lines.append("(no other chromophore block)")
        else:
            lines.append(
                render_agent_table(
                    [
                        {
                            "acceptor": id_names[ch.block_uid],
                            "separation": _fret_length(ch.separation_m),
                            "kappa_sq": f"{ch.kappa_sq:.3f}",
                            "R0": _fret_length(ch.forster_radius_m),
                            "efficiency": f"{ch.efficiency * 100:.2f}%",
                            "regime": ch.regime.value,
                        }
                        for ch in budget.channels
                    ],
                    schema=[
                        "acceptor",
                        "separation",
                        "kappa_sq",
                        "R0",
                        "efficiency",
                        "regime",
                    ],
                )
            )
        lines.append(f"residual (own decay): {budget.residual_efficiency * 100:.2f}%")

    declared_pairs: set[frozenset[str]] = set()
    verdict_rows: list[dict[str, Any]] = []
    findings: list[str] = []
    # Narrowed once here rather than re-``float()``-ed at the call site:
    # ``excitation_nm`` comes off a jsonb payload as ``Any | None``, and a
    # bare ``float(...)`` guarded by a separate bool is something mypy
    # cannot follow.
    pump_nm = float(excitation_nm) if excitation_nm is not None else None
    show_crosstalk = pump_nm is not None
    for c in tree.connects:
        if c.optical is None:
            continue
        a, b = c.a_block, c.b_block
        declared_pairs.add(frozenset((a, b)))
        min_eff = float(c.optical["min_efficiency"])
        row: dict[str, Any] = {
            "link (a→b, a=donor)": f"{a} → {b}",
            "min_efficiency": f"{min_eff * 100:.1f}%",
        }
        if a not in chromo or b not in chromo:
            missing = ", ".join(x for x in (a, b) if x not in chromo)
            row |= {
                "efficiency": "—",
                "verdict": "N/A",
                "isolation": "—",
                "sensitivity": "—",
            }
            if show_crosstalk:
                row["crosstalk"] = "—"
            verdict_rows.append(row)
            findings.append(
                f"declared link {a}→{b}: {missing} has no chromophore card "
                "— set_chromophore, or clear the link, to resolve"
            )
            continue
        budget = budgets[a]
        channel = budget.channel_for(ids[b])
        assert (
            channel is not None
        )  # every other chromophore block is a candidate acceptor
        verdict = "PASS" if channel.efficiency >= min_eff else "FAIL"
        row |= {
            "efficiency": f"{channel.efficiency * 100:.2f}%",
            "verdict": verdict,
            "isolation": _isolation_str(budget.isolation_db(ids[b])),
            # Sensitivity is meaningful only where the r⁻⁶ law is what
            # governs. Quoting ×6.00 for a coincident or nulled pair would
            # be the limit of a formula for a link that does not exist —
            # exactly the plausible-but-empty number the rest of this leg
            # refuses to print.
            "sensitivity": (
                f"×{fret.distance_sensitivity(channel.efficiency):.2f} "
                "efficiency error per unit distance error"
                if channel.regime is fret.Regime.FORSTER
                else "—"
            ),
        }
        if pump_nm is not None:
            donor_card, acc_card = chromo[a][0], chromo[b][0]
            xtalk = fret.spectral_crosstalk(donor_card, acc_card, pump_nm)
            row["crosstalk"] = (
                "∞ (pump misses donor)" if math.isinf(xtalk) else f"{xtalk:.3g}"
            )
        verdict_rows.append(row)

        if verdict == "FAIL":
            findings.append(
                f"declared link {a}→{b} FAILS its {min_eff * 100:.1f}% "
                f"requirement: realised {channel.efficiency * 100:.2f}%"
            )
        if channel.regime is fret.Regime.ORIENTATION_NULL:
            headroom = fret.orientation_headroom(channel.kappa_sq)
            findings.append(
                f"declared link {a}→{b} is orientation-nulled (κ²="
                f"{channel.kappa_sq:.4f}, {headroom * 100:.1f}% of "
                "isotropic) — the fix is rotating one of the two blocks, "
                "not moving them"
            )
        elif channel.regime is fret.Regime.DEXTER:
            findings.append(
                f"declared link {a}→{b} is inside the Dexter crossover "
                f"({_fret_length(channel.separation_m)} apart) — no "
                "Förster number is quoted: exchange transfer competes and "
                "the point-dipole model is unsafe this close"
            )
        elif channel.regime is fret.Regime.NEGLIGIBLE:
            findings.append(
                f"declared link {a}→{b} is negligible at this separation "
                f"({_fret_length(channel.separation_m)}, R0="
                f"{_fret_length(channel.forster_radius_m)}) — not a "
                "working link"
            )
        elif channel.regime is fret.Regime.COINCIDENT:
            findings.append(
                f"declared link {a}→{b} has both blocks at the same pose — "
                "no separation vector, so no efficiency can be computed. "
                "set_pose on one of them; this is what an unplaced design "
                "looks like, not a broken one"
            )

    if verdict_rows:
        lines.append("")
        lines.append("## declared links")
        crosstalk_schema = ["crosstalk"] if show_crosstalk else []
        lines.append(
            render_agent_table(
                verdict_rows,
                schema=[
                    "link (a→b, a=donor)",
                    "min_efficiency",
                    "efficiency",
                    "verdict",
                    "isolation",
                    "sensitivity",
                    *crosstalk_schema,
                ],
            )
        )

    for donor_name in sorted(chromo):
        budget = budgets[donor_name]
        for ch in budget.channels:
            if ch.regime is not fret.Regime.FORSTER:
                continue
            if ch.efficiency < _CROSSTALK_NOTABLE_FRACTION:
                continue
            acc_name = id_names[ch.block_uid]
            if frozenset((donor_name, acc_name)) in declared_pairs:
                continue
            findings.append(
                f"undeclared crosstalk: {donor_name} transfers "
                f"{ch.efficiency * 100:.1f}% to {acc_name} though no "
                "optical link declares this pair — set_optical_link if "
                "intended, or move/rotate the blocks apart if not"
            )

    lines.append("")
    if findings:
        lines.append(f"## findings ({len(findings)})")
        for finding in findings:
            lines.append(f"- {finding}")
    else:
        lines.append("✓ no fret findings")
    return "\n".join(lines)


def _load_cases_arg(
    tree: SeTree, args: dict[str, Any] | None
) -> list[se_stability.LoadCase] | None:
    """``args={'load_cases': [{'name': '<case>', 'loads': {'<block>':
    [x, y, z], …}}, …]}`` → the normalized ``(name, {block: vec})`` list
    the complementarity bridge takes — the view-layer load-case
    vocabulary (complementarity-solver's open question, resolved
    2026-10-13: named cases are an argument, never stored objectives; the
    stored ``objectives.force`` field is always the implicit ``'declared'``
    case). Accepted by ``view='stability'|'drc'|'validate'``."""
    raw = (args or {}).get("load_cases")
    if raw is None:
        return None
    shape = (
        "[{'name': '<case>', 'loads': {'<block>': [x, y, z]}}] — a named "
        "case's 'loads' is that case's complete per-block force field"
    )
    if not isinstance(raw, list) or not raw:
        raise BadInput(f"load_cases must be a non-empty list {shape}")
    out: list[se_stability.LoadCase] = []
    for case in raw:
        if not isinstance(case, dict):
            raise BadInput(f"each load case must be an object — {shape}")
        name = str(case.get("name") or "").strip()
        if not name:
            raise BadInput(f"each load case needs a non-empty 'name' — {shape}")
        if name == se_stability.DECLARED_CASE:
            raise BadInput(
                f"load case name {se_stability.DECLARED_CASE!r} is the "
                "implicit stored-objectives case — pick another name"
            )
        loads = case.get("loads")
        if not isinstance(loads, dict):
            raise BadInput(f"load case {name!r} needs a 'loads' map — {shape}")
        normed: dict[str, list[float]] = {}
        for block, vec in loads.items():
            block_name = str(block)
            if block_name not in tree.blocks:
                raise BadInput(
                    f"load case {name!r}: block {block_name!r} does not "
                    "exist in this design"
                )
            try:
                vec3 = [float(v) for v in vec]
            except (TypeError, ValueError) as exc:
                raise BadInput(
                    f"load case {name!r}: force on {block_name!r} must be "
                    f"a 3-vector, got {vec!r}"
                ) from exc
            if len(vec3) != 3 or not all(math.isfinite(v) for v in vec3):
                raise BadInput(
                    f"load case {name!r}: force on {block_name!r} must be "
                    f"a finite 3-vector, got {vec!r}"
                )
            normed[block_name] = vec3
        out.append((name, normed))
    return out


def _bistable_arg(args: dict[str, Any] | None) -> tuple[str, float, float] | None:
    """``args={'bistable': {'member': 'a.port—b.port', 'trans': <m>,
    'cis': <m>}}`` → ``(member subject, length_a, length_b)`` for the
    slice-3 two-equilibria probe on ``view='stability'``."""
    raw = (args or {}).get("bistable")
    if raw is None:
        return None
    shape = "{'member': 'a.port—b.port', 'trans': <m>, 'cis': <m>}"
    if not isinstance(raw, dict):
        raise BadInput(f"bistable must be an object {shape}")
    member = str(raw.get("member") or "").strip()
    if not member:
        raise BadInput(f"bistable needs a 'member' subject — {shape}")
    lengths: list[float] = []
    for key in ("trans", "cis"):
        val: Any = raw.get(key)
        try:
            length = float(val)
        except (TypeError, ValueError) as exc:
            raise BadInput(
                f"bistable {key!r} must be a positive free length in metres — {shape}"
            ) from exc
        if not math.isfinite(length) or length <= 0.0:
            raise BadInput(
                f"bistable {key!r} must be a positive free length in "
                f"metres, got {val!r}"
            )
        lengths.append(length)
    return member, lengths[0], lengths[1]


def _render_stability(tree: SeTree, args: dict[str, Any] | None = None) -> str:
    """``view='stability'`` — the Maxwell/Calladine report
    (:mod:`precis_se.stability`): counts, verdict, and the per-member
    self-stress state, under the model-assumption header (pin nodes at
    port world positions, axial subgraph only — the honesty the tripwire contract
    demands); then the complementarity bridge's taut/slack section (the
    pin-reduction active-set solve per load case —
    :func:`se_stability.load_path_report`) and, when
    ``args={'bistable': ...}`` names a member's ``{trans, cis}`` free
    lengths, the slice-3 two-equilibria probe
    (:func:`se_stability.probe_member_bistability`)."""
    report = se_stability.classify(tree)
    lines = [
        "# stability — axial subgraph (Maxwell/Calladine)",
        "model: axial members attach at their PORT world positions "
        "(block pose + port pose); a block whose members meet it at "
        "different points is a 6-DOF rigid body, otherwise a pin node at "
        "its pose; rigid connects merge their blocks into one rigid body; "
        "fixed pins each grounded block's point on its body (x/y/z; "
        "x+y+z on a body's only support clamps all 6 DOF; rx/ry/rz ground "
        "rotations; pinned=true keeps rotations free, a ball joint); pin-ended axial members only — other non-axial "
        "connects and envelope contact are NOT modelled",
        "",
        f"j={report.j} node(s)  b={report.b} member(s)  c={report.c} "
        f"grounded DOF(s)  rank={report.rank}",
        f"m={report.m} mechanism(s) (rb={report.rb_dim} rigid-body, "
        f"internal={report.m_internal})  s={report.s} self-stress state(s)",
        "",
    ]
    if report.partial:
        lines += [
            f"PARTIAL ANALYSIS: {len(report.unmodelled_connects)} rigid "
            "connect(s) are not modelled — read the verdict as axial-only",
            "",
        ]
    lines.append(f"verdict: {report.verdict}")
    for note in report.notes:
        lines.append(f"note: {note}")
    if report.members:
        lines.append("")
        lines.append(
            render_agent_table(
                [
                    {
                        "member": row.subject,
                        "role": row.role,
                        "length": "—" if row.length is None else f"{row.length:g} m",
                        "self_stress": "—"
                        if row.self_stress is None
                        else f"{row.self_stress:+.3f}",
                        "note": row.skipped or "",
                    }
                    for row in report.members
                ],
                schema=["member", "role", "length", "self_stress", "note"],
            )
        )
        if any(row.self_stress is not None for row in report.members):
            lines.append(
                "self_stress: tension-positive coefficients of the "
                "reported state, normalized to the largest magnitude — "
                "a ray, so only ratios and signs mean anything"
            )
    prestress = se_stability.prestress_report(tree)
    if prestress is not None:
        lines.append("")
        lines.append("## prestress — declared preloads vs the self-stress space")
        if prestress.nothing_to_verify:
            lines.append("no preload declared — nothing to verify")
        elif prestress.compatible is None:
            lines.append("not checkable: no analysable axial system")
        elif prestress.compatible:
            lines.append(
                "declared preload(s) ARE a self-stress state — "
                f"out-of-balance {prestress.residual:g} N ≤ tolerance "
                f"{prestress.tolerance:g} N"
            )
        else:
            lines.append(
                "declared preload(s) are NOT a self-stress state — "
                f"out-of-balance {prestress.residual:g} N at node "
                f"'{prestress.worst_node}' (tolerance "
                f"{prestress.tolerance:g} N)"
            )
        lines.append(
            render_agent_table(
                [
                    {
                        "member": row.subject,
                        "role": row.role,
                        "declared": "—"
                        if row.declared is None
                        else f"{row.declared:g} N",
                        "implied": "—" if row.implied is None else f"{row.implied:g} N",
                        "note": row.skipped or row.flag or "",
                    }
                    for row in prestress.rows
                ],
                schema=["member", "role", "declared", "implied", "note"],
            )
        )
        lines.append(
            "implied: the completed self-stress member force (tension-positive N)"
        )
        for note in prestress.notes:
            lines.append(f"note: {note}")
        for f in prestress.findings:
            lines.append(f"finding: {f.subject} — {f.detail}")

    load_path = se_stability.load_path_report(
        tree, load_cases=_load_cases_arg(tree, args)
    )
    if load_path is not None:
        lines.append("")
        lines.append(
            "## load path — taut/slack per member under each load case "
            "(active-set complementarity solve; pin reduction of the "
            "assembled system)"
        )
        for case in load_path.cases:
            if case.error is not None:
                lines.append(f"case {case.name!r}: NOT SOLVED — {case.error}")
            else:
                lines.append(
                    f"case {case.name!r}: solved in {case.iterations} "
                    f"active-set iteration(s), residual {case.residual:.3g}"
                )
                lines.append(
                    render_agent_table(
                        [
                            {
                                "member": m.subject,
                                "role": m.role,
                                "idiom": m.idiom,
                                "force": f"{m.force:g} N",
                                "status": m.status,
                            }
                            for m in case.members
                        ],
                        schema=["member", "role", "idiom", "force", "status"],
                    )
                )
            for solved_member in case.members:
                if solved_member.travel_issue:
                    lines.append(
                        f"finding: {solved_member.subject} — {solved_member.travel_issue}"
                    )
            if case.note:
                lines.append(f"note: {case.note}")
        if load_path.skipped:
            lines.append(
                "skipped members (not in the solve — UNCHECKED, not clear): "
                + "; ".join(
                    f"{subject} ({reason})" for subject, reason in load_path.skipped
                )
            )
        for note in load_path.notes:
            lines.append(f"note: {note}")

    joint_springs = solve_joint_springs(tree)
    if joint_springs:
        lines.extend(
            (
                "",
                "## Joint springs — single-axis equilibrium under declared joint loads",
            )
        )
        for spring in joint_springs:
            lines.append(
                f"{spring.subject} ({spring.kind}): {spring.load:g} {spring.load_unit} "
                f"at {spring.displacement:g} {spring.travel_unit}"
            )
            if spring.issue:
                lines.append(f"finding: {spring.subject} — {spring.issue}")

    bistable = _bistable_arg(args)
    if bistable is not None:
        member, length_a, length_b = bistable
        probe = se_stability.probe_member_bistability(tree, member, length_a, length_b)
        lines.append("")
        lines.append(
            f"## bistability probe — {probe.member} "
            f"(trans={probe.length_a:g} m, cis={probe.length_b:g} m free "
            "length, two assignments over the same topology)"
        )
        if probe.error is not None:
            lines.append(f"not checked: {probe.error}")
        else:
            assert probe.result is not None
            res = probe.result
            lines.append(f"bistable: {'YES' if res.bistable else 'no'}")
            for label, state in zip(("trans", "cis"), res.states, strict=True):
                if state.stable:
                    verdict = "stable equilibrium"
                elif state.solved:
                    verdict = "solved but NOT second-order stable"
                else:
                    verdict = f"no equilibrium ({state.error})"
                lines.append(f"state {label}: {verdict}")
            if res.barrier is not None:
                lines.append(f"barrier estimate: {res.barrier:.6g} (energy units)")
            for note in res.notes:
                lines.append(f"note: {note}")
            for label, state in zip(("trans", "cis"), res.states, strict=True):
                for note in state.notes:
                    lines.append(f"note ({label}): {note}")
        for note in probe.notes:
            lines.append(f"note: {note}")
    return "\n".join(lines)


def _mm(value: float | None) -> str:
    """One length for a human reader, through the shared neat formatter
    (``15 mm``, ``2.3 m``) — se stores metres; every number in this view
    is converted once, here, and the string carries its own unit, so a
    view that mixed units would be the bug this subsystem keeps having,
    printed."""
    return "—" if value is None else format_quantity(value, "length")


def _n(value: float | None) -> str:
    """One force for a human reader (``12 N``, ``1.2 kN``) — the same
    one-place rule as :func:`_mm`, for the bolted-joint table's
    newtons."""
    return "—" if value is None else format_quantity(value, "force")


def _fmt_v3n(v: list[float]) -> str:
    """A bare 3-vector of newtons / newton-metres — the unit lives on the
    line, matching the `[x y z]` style the loads vocabulary writes."""
    return " ".join(f"{c:g}" for c in v)


def _render_fasten(tree: SeTree) -> str:
    """``view='fasten'`` — what each screw joint does to the parts it
    joins (:mod:`precis_se.fasten`): the stack its axis walks through, the
    grip and length check, the thread's lead and travel limits, which
    driver can reach the head (rung 3b), and every feature it stamps —
    the clearance holes, the head's countersink or counterbore, and the
    far end, which on a printed member is whatever
    ``params.thread_strategy`` named and nothing at all when it named
    nothing (rung 3c). Screw connects clamping the same members close as
    bolted joints — their pooled declared load shared out across the
    bolts with each bolt's shear, tension and margin
    (:mod:`precis_se.bolt_group`, gr827329).

    The holes are **derived**: regenerated from the connect on every read,
    stored nowhere, so this view is the feature list — there is no other
    copy of it to drift."""
    results = se_fasten.fasten(tree)
    if not results:
        return (
            "✓ no screw joints\n"
            "This view covers connects whose joint declares the `screw` "
            "mechanism (threaded fastening) or the `screw` kinematic class "
            "(a helical pair). Nothing here declares either yet."
        )
    lines: list[str] = [f"# {len(results)} screw joint(s)"]
    for res in results:
        who = res.component or res.fastener or "no fastener"
        head = f"\n## {res.subject} — {who}"
        if res.thread_size:
            head += f" ({res.thread_size})"
        lines.append(head)
        if res.why_not:
            lines.append(f"⚠ {res.why_not}")
        if res.members:
            lines.append(
                render_agent_table(
                    [
                        {
                            "member": m.block,
                            "from": _mm(m.t_in),
                            "to": _mm(m.t_out),
                            "thickness": _mm(m.thickness_m),
                            "note": (
                                f"bought {m.form}"
                                if m.bought and m.form
                                else "bought"
                                if m.bought
                                else "designed"
                            ),
                            "made by": m.mode or "—",
                        }
                        for m in res.members
                    ],
                    schema=["member", "from", "to", "thickness", "note", "made by"],
                )
            )
            lines.append(
                f"grip {_mm(res.grip_m)} · stack {_mm(res.stack_m)}"
                # Only the nut is worth saying here: 'tapped' is the
                # internal "no nut in the stack" classification, and
                # printing it beside a far end the pass refused to decide
                # was two lines of one view contradicting each other.
                + (" · terminated by a nut" if res.termination == "nut" else "")
                + f" · screw is {_mm(res.length_m)} under the head, needs "
                f"{_mm(res.required_length_m)}"
            )
            if res.tool:
                lines.append(f"driven with: {res.tool}")
            lines.append(
                "far end: "
                + (
                    f"{res.thread_strategy} into "
                    f"{res.material_class or 'an undeclared material'}"
                    if res.thread_strategy
                    else "UNDECIDED — see the finding below"
                )
            )
        if res.thread is not None:
            t = res.thread
            txt = (
                f"thread: {_mm(t.lead_m)} of travel per turn "
                f"(pitch {_mm(t.pitch_m)} × {t.starts} start)"
            )
            if t.engagement_m is not None and t.turns is not None:
                txt += (
                    f" — {_mm(t.engagement_m)} engaged, "
                    f"{t.turns:.1f} turns from first thread to seated"
                )
            if res.declared_lead_m is not None:
                txt += f" · joint declares {_mm(res.declared_lead_m)}/turn"
            lines.append(txt)
        if res.holes:
            lines.append(
                f"holes stamped by this joint (derived from the connect, "
                f"regenerated on every read) — fit {res.fit.fit_class!r}"
                if res.fit
                else "holes stamped by this joint"
            )
            lines.append(
                render_agent_table(
                    [
                        {
                            "feature": h.name,
                            "member": h.block,
                            "kind": h.kind,
                            "diameter": _mm(h.diameter_m),
                            "depth": _mm(h.depth_m),
                            # A blind tapped/core hole is drilled past its
                            # full-form thread; both numbers matter to the
                            # person cutting it.
                            "full thread": (
                                _mm(h.thread_depth_m) if h.thread_depth_m else "—"
                            ),
                            "across flats": (
                                _mm(h.across_flats_m) if h.across_flats_m else "—"
                            ),
                        }
                        for h in res.holes
                    ],
                    schema=[
                        "feature",
                        "member",
                        "kind",
                        "diameter",
                        "depth",
                        "full thread",
                        "across flats",
                    ],
                )
            )
            # Where each non-clearance number came from, once per kind. A
            # shop rule and a published table must not read alike, and the
            # table has no room to say which is which.
            seen: set[str] = set()
            for h in res.holes:
                if h.kind == "clearance" or not h.source or h.kind in seen:
                    continue
                seen.add(h.kind)
                lines.append(f"  {h.kind}: {h.source}")
        for f in res.findings:
            mark = {"info": "ℹ", "error": "✗"}.get(getattr(f, "severity", "warn"), "⚠")
            lines.append(f"{mark} {f.rule}: {f.detail}")
    # Bolted-joint load sharing (gr827329): one section per member-set,
    # each bolt's share of the pooled declared load and its margin.
    groups: list[se_bolt_group.BoltGroup] = []
    for res in results:
        grp = res.bolt_group
        if grp is not None and all(grp is not seen for seen in groups):
            groups.append(grp)
    for grp in groups:
        lines.append(
            f"\n## bolted joint {' + '.join(grp.members)} — "
            f"{len(grp.bolts)} bolt(s) share the declared load"
        )
        lines.append(
            "load at the stiffness centroid "
            f"[{_mm(grp.centroid[0])} {_mm(grp.centroid[1])} {_mm(grp.centroid[2])}]: "
            f"force [{_fmt_v3n(grp.force)}] N · "
            f"moment about it [{_fmt_v3n(grp.moment)}] N·m"
        )
        lines.append(
            render_agent_table(
                [
                    {
                        "joint": share.subject,
                        "bolt": share.fastener or "—",
                        "share": f"{share.weight:.0%}",
                        "shear": _n(share.shear_n),
                        "axial share": _n(share.tension_share_n),
                        "tension": _n(share.tension_n),
                        "shear margin": _n(share.shear_margin_n),
                        "tension margin": _n(share.tension_margin_n),
                        "clamp left": _n(share.clamp_margin_n),
                    }
                    for share in grp.bolts
                ],
                schema=[
                    "joint",
                    "bolt",
                    "share",
                    "shear",
                    "axial share",
                    "tension",
                    "shear margin",
                    "tension margin",
                    "clamp left",
                ],
            )
        )
        for note in grp.notes:
            lines.append(f"  note: {note}")
    return "\n".join(lines)


def _fill_fraction_line(tree: SeTree) -> str:
    """``view='validate'``'s filled-fraction honesty header (the maze.py
    lesson, nm's ``_fill_fraction_line`` transferred): at this round a
    block is "filled" when it declares an envelope (L1) — the L3 binding
    notion arrives with realization. Ordinary blocks only: an instance/
    array fills exactly when its template does, and a template
    (gr514241, :func:`precis_se.ops.template_names`) is a library part —
    its envelope is what the instances inherit, so it is nobody's
    "filled" here."""
    templates = template_names(tree)
    ordinary = [
        n
        for n in tree.blocks.values()
        if n.template is None and n.name not in templates
    ]
    if not ordinary:
        if tree.blocks:
            return (
                "0/0 block(s) filled — every block is an instance or a "
                "library template (templates carry the envelope their "
                "instances inherit; view='tree' lists them)"
            )
        return "0/0 block(s) filled — no blocks declared yet (unfilled)"
    filled = [n for n in ordinary if n.envelope]
    line = f"{len(filled)}/{len(ordinary)} block(s) have envelopes (L1 filled)"
    if not filled:
        line += (
            " — UNFILLED scaffold: zero findings below means nothing is "
            "wrong YET, not that this design is done"
        )
    return line


#: Views that accept a TRANSIENT ``args={'state': {block: state_name}}``
#: pose override (blocktree slice 2's get-time posing rung,
#: :func:`_state_arg_map`/:func:`_apply_state_arg`) — se's discrete-domain
#: analogue of cad's ``CadHandler._state_arg`` continuous joint state.
#: ``tree``/``block`` so a posed block's own summary/record reads
#: correctly; ``clearance`` so a posed pair can be probed for clash the
#: same way an unposed one already is (the plan's "posed in either,
#: probed for clash in each"). Deliberately NOT ``drc`` — wiring per-state
#: clash into its own findings is a later round (docs/backlog/
#: blocktree-library-build-plan.md §Slice 2, "leave drc.py alone" this
#: round) — nor any other view; se has no ``view='sweep'`` at all yet.
_STATE_VIEWS = frozenset({"", "tree", "block", "clearance", "chain", "drc"})

#: ``view='inspect'``'s arg grammar (the structure kind's, one definition).
_INSPECT_ARGS = inspectview.INSPECT_ARGS

#: Every ``get(kind='se')`` view's accepted ``args=`` keys — the single
#: source :func:`_vet_view_args` checks a caller's ``args`` dict against
#: (nm's ``_VIEW_ARGS`` transferred by the merge, extended to se's views).
#: Only a view listed here gets checked at all; an unrecognized ``view=``
#: falls through to the plain "unknown se view" error unchanged, from
#: :meth:`SeHandler.get`.
_VIEW_ARGS: dict[str, frozenset[str]] = {
    "completion": frozenset({"shown_design_token"}),
    "completion_digest": frozenset({"shown_design_token"}),
    "": frozenset({"state"}),
    "tree": frozenset({"state"}),
    "block": frozenset({"block", "name", "state"}),
    "report": frozenset({"block"}),
    "catalogue": frozenset({"block"}),
    "surface_deviation": frozenset({"block", "name", "target", "z_offset_A"}),
    "ports": frozenset(),
    "connects": frozenset(),
    "topology": frozenset(),
    "chain": frozenset({"state"}),
    "export": frozenset({"format"}),
    "cut": frozenset({"format"}),
    "measures": frozenset(),
    "revisions": frozenset(),
    "branches": frozenset(),
    "diff": frozenset({"against"}),
    "provenance": frozenset({"margin"}),
    "contracts": frozenset(),
    "datums": frozenset(),
    "pockets": frozenset(),
    "ray": frozenset(
        {
            "name",
            "from",
            "against",
            "block",
            "origin",
            "direction",
            "length",
            "fields",
            "step",
            "reach",
            "frame",
            "kind",
            "bundle",
        }
    ),
    "rays": frozenset(),
    "inspect": frozenset({"block", *_INSPECT_ARGS}),
    "suggest_checks": frozenset(),
    "validate": frozenset({"previous", "load_cases"}),
    "clearance": frozenset(
        {"a", "b", "state", "previous", "sweep", "pocket_gap_A", "lining", "cargo_A3"}
    ),
    "sites": frozenset(
        {
            "block",
            "a",
            "b",
            "face",
            "exposure_A",
            "pocket_gap_A",
            "limit",
            "page",
            "page_size",
        }
    ),
    "sweep": frozenset(),
    "stations": frozenset({"walker", "cursor", "target"}),
    "pick": frozenset({"block", "atom", "token"}),
    "surface": frozenset(
        {"block", "charge", "multiplicity", "scale", "density", "format"}
    ),
    "drc": frozenset({"state", "previous", "load_cases"}),
    "trace": frozenset({"atom", "atoms", "frame", "touched", "against", "block"}),
    "parameterize": frozenset({"frame", "arg"}),
    "kinematics": frozenset(),
    "joints": frozenset(),
    "bom": frozenset(),
    "order": frozenset(),
    "fasten": frozenset(),
    "fit": frozenset({"recompute"}),
    "interview": frozenset(),
    "freedom": frozenset(),
    "assembly_check": frozenset(),
    "stability": frozenset({"load_cases", "bistable"}),
    "mechanics": frozenset(),
    "literature": frozenset({"block"}),
    "fret": frozenset(),
    "flow": frozenset(
        {
            "block",
            "inlet",
            "outlet",
            "dv",
            "n",
            "nx",
            "frames",
            "profile",
            "zplane",
            "seed",
            "seed_z",
            "alpha",
            "mu",
            "rho",
            "dp",
            "u0",
            "particle_d",
            "rho_p",
            "molecular_d",
            "mean_free_path",
            "format",
        }
    ),
    # view='links': limit/cursor page the shared link table (gr627629)
    "links": frozenset({"limit", "cursor"}),
    "print": frozenset({"block", "fmt", "path", "scale"}),
    "fab": frozenset(),
    "ops": frozenset({"offset", "limit", "page", "page_size"}),
}
assert {v for v, keys in _VIEW_ARGS.items() if "state" in keys} == _STATE_VIEWS

#: args keys every view accepts — display knobs, not view inputs.
#: ``prefunits`` (``"nm,deg,kg"`` or a ``{dimension: unit}`` map) overrides
#: the sticky ``meta.prefunits`` for this call's rendered quantities.
_GLOBAL_ARGS = frozenset({"prefunits"})


def _meta_prefunits(meta: Any) -> dict[Dimension, str]:
    """The sticky ``meta.prefunits`` on a ref, resolved to the canonical
    ``{dimension: symbol}`` — corrupt stored prefs read as absent (they
    are a display knob, not data; a get must not fail over one)."""
    if not isinstance(meta, dict) or meta.get("prefunits") is None:
        return {}
    try:
        return parse_prefunits(meta["prefunits"], arg_name="meta.prefunits")
    except BadInput:
        return {}


def _vet_view_args(view: str, args: dict[str, Any] | None) -> None:
    """Reject any ``args=`` key a view doesn't accept — loudly, rather
    than silently ignoring it (gripe 334766: ``args={'state': ...}`` used
    to be accepted and dropped on every view, returning a confident answer
    over the wrong (or just the default) geometry with no error at all).
    ``state`` poses declared block states (blocktree slice 2) on the views
    listed in :data:`_STATE_VIEWS`; elsewhere it still gets its own
    pointed message rather than a generic "unknown key", since a caller
    reaching for it on, say, ``view='drc'`` is reaching for a real
    capability that just isn't wired there yet. Checked against
    :data:`_VIEW_ARGS` — the same table both this function and every
    ``view=`` branch above implicitly agree on, so an accepted key can
    never silently drift out of sync with what a view actually reads."""
    if not args:
        return
    allowed = _VIEW_ARGS.get(view)
    if allowed is None:
        return  # unrecognized view — the dispatch above raises its own error
    unknown = sorted(set(args) - allowed - _GLOBAL_ARGS)
    if not unknown:
        return
    accepted = ", ".join(sorted(allowed | _GLOBAL_ARGS))
    if "state" in unknown:
        supported = ", ".join(sorted(f"{v or 'tree'!r}" for v in _STATE_VIEWS))
        raise BadInput(
            f"state is not supported on view={view or 'tree'!r} — declared "
            f"block states pose on view={supported} only",
            next=f"accepted args for view={view or 'tree'!r}: {accepted}",
        )
    raise BadInput(
        f"unknown args key(s) {unknown} for view={view or 'tree'!r}; "
        f"accepted: {accepted}"
    )


def _state_arg_map(
    store: Any, ref_id: int, tree: SeTree, args: dict[str, Any] | None
) -> dict[str, design_states.BlockState]:
    """``args.state`` → ``{block label: BlockState}`` — se's discrete-domain
    analogue of cad's ``CadHandler._state_arg`` (blocktree slice 2's
    get-time posing rung). The resolution itself is
    :func:`precis_se.state_arg.resolve_state_arg`, shared with the
    ``relax_chain`` op's ``state=`` key so both reject an unknown block or
    an undeclared state the same way, naming what IS available. Only
    called once :func:`_vet_view_args` has confirmed ``view`` accepts
    ``state`` at all (:data:`_STATE_VIEWS`)."""
    if not args or args.get("state") is None:
        return {}
    return resolve_state_arg(store, ref_id, tree, args["state"])


def _apply_state_arg(
    tree: SeTree, resolved: dict[str, design_states.BlockState]
) -> None:
    """Mutate ``tree`` in place so every downstream view reads the posed
    geometry — TRANSIENT, for this one ``get`` only: the tree is a fresh
    load discarded at the end of the call (nothing here ever reaches
    ``save_tree``; the persistent counterpart is the ``set_current_state``
    op, materialized by :func:`_materialize_states`).

    Envelope: the state's own (``None`` = unchanged, the block keeps its
    default). Ports: ``port_pose_overrides``, keyed by port name
    (vetted at ``declare_states`` time,
    :func:`~precis_se.ops._vet_port_pose_overrides`) —

    * ``direction`` replaces the port's direction outright (already
      unit-normalized at write time);
    * ``pose``/``rot`` are a rigid DELTA in the block frame: the
      translation adds to the port's own origin, the rotation composes on
      top of the port's own frame.

    A delta on a port whose own :attr:`~precis.blocktree.types.Port.pose`
    is ``None`` is **not** applied — the pose stays null and the
    consumers keep their envelope approximation, because there is no
    origin to displace and inventing one (implicitly ``[0,0,0]``) would
    manufacture a position the design never declared. The state row still
    shows the raw override JSON, so the intent is visible either way.

    An override naming a port the block doesn't currently have is skipped
    rather than raised — the same read-time honesty a dangling reference
    gets elsewhere in se; wiring a checker for it is drc.py's job, out of
    scope this round.

    Walker states (``se-walker-light-protocol``) add two facets, applied
    in this order: the state's stored **pose** first (the block's own
    parent-relative ``{xyz, rot}``, written by ``relax_chain(state=)``;
    world poses are recomposed so children follow), then the states'
    merged **occupancy**, which rewrites the tree's domain rows for this
    read (:func:`precis_se.chain.occupancy.apply_occupancy`) so pairing,
    the chain findings and ``view='chain'`` all report the station."""
    posed = False
    for name, state in resolved.items():
        node = tree.blocks[name]
        if state.pose is not None:
            xyz = state.pose.get("xyz")
            rot = state.pose.get("rot")
            if xyz is not None:
                node.local_pose = [float(v) for v in xyz]
            if rot is not None:
                node.local_rot = [float(v) for v in rot]
            node.posed_by_state = state.name  # read-time marker (gr458145)
            posed = True
        if state.envelope is not None:
            node.envelope = state.envelope
        for port_name, override in (state.port_pose_overrides or {}).items():
            port = node.ports.get(port_name)
            if port is None or not isinstance(override, dict):
                continue
            direction = override.get("direction")
            if direction is not None:
                port.direction = list(direction)
            _apply_port_delta(port, override)
    if posed:
        compose_world_pose(tree)
    occupancy = merged_occupancy(resolved)
    if occupancy:
        tree.domains = se_chain_occupancy.apply_occupancy(tree.domains, occupancy)


def _apply_port_delta(port: PortSpec, override: dict[str, Any]) -> None:
    """Apply one state's rigid ``pose``/``rot`` delta to ``port``, in the
    block's local frame. No-op for a pose-less port (see
    :func:`_apply_state_arg`) — R2 (docs/backlog/
    port-rotation-and-lever-composition.md) checks that precondition
    itself: :func:`precis_se.validate.port_override_unapplied_findings`
    (write-time echo) and a pose-less port's ``view='kinematics'`` row
    (:mod:`precis_se.kinematics`). Rotation composes through the cad
    kernel's own transforms rather than a second Euler implementation
    here — a null port ``rot`` reads as zeros, and the composed matrix
    goes back to Euler radians via
    :func:`~precis.cad.vec.euler_rad_from_matrix`.

    Frame: the delta rotation is expressed in the BLOCK frame — the same
    frame the ``pose`` delta is added in — so the result is
    ``R_delta @ R_port`` (a hinge swinging the port about a block axis),
    NOT the port-local ``R_port @ R_delta`` that a scene mate's spin uses.
    Off-axis base + delta pairs do not commute, so the order is pinned by
    a multi-axis test, not just the single-axis ones. The matrix
    arithmetic itself is :func:`precis_se.kinematics.compose_port_rot` —
    factored out there (not here) so :mod:`precis_se.kinematics` can read
    the composed matrix directly, without this function's Euler
    round-trip, and the two can never drift onto different arithmetic."""
    delta_pose = override.get("pose")
    delta_rot = override.get("rot")
    if (delta_pose is None and delta_rot is None) or port.pose is None:
        return
    if delta_pose is not None:
        port.pose = [p + float(d) for p, d in zip(port.pose, delta_pose, strict=True)]
    if delta_rot is not None:
        composed_R = se_kinematics.compose_port_rot(port.rot, delta_rot)
        # ``-0.0`` is what the arcsin/arctan2 round trip hands back for an
        # untouched axis; it compares equal to zero but RENDERS as "-0",
        # which reads like a real (tiny, negative) angle. Normalize once,
        # here, rather than teaching every renderer about it.
        port.rot = [0.0 if x == 0.0 else x for x in cad_euler_rad(composed_R)]


def _kinematics_row(row: se_kinematics.KinematicsRow) -> dict[str, str]:
    """One ``view='kinematics'`` table row, formatted (:meth:`SeHandler.
    _render_kinematics`) — the three-way note (module docstring of
    :mod:`precis_se.kinematics`): ``no pose`` (the precondition failed —
    never confused with a real ``—``), ``— (no change)`` (a real
    comparison, the frame just didn't move), or the sourced ``step_angle``
    provenance / its disagreement with the derived angle."""
    if row.no_pose:
        return {
            "block": row.block,
            "transition": row.transition,
            "port": row.port,
            "axis": "no pose",
            "angle": "no pose",
            "arm (envelope)": "—",
            "tip": "—",
            "step_angle": "—",
            "note": "no pose",
        }
    if row.axis is None:
        axis_str = "—"
        angle_str = "—"
        note = "— (no change)"
    else:
        axis_str = " ".join(f"{c:.3f}" for c in row.axis)
        angle_str = format_quantity(row.angle_rad, "angle")
        if row.disagree:
            note = "sourced step_angle disagrees"
        elif row.step_angle_source:
            note = row.step_angle_source
        else:
            note = "—"
    return {
        "block": row.block,
        "transition": row.transition,
        "port": row.port,
        "axis": axis_str,
        "angle": angle_str,
        "arm (envelope)": (
            "—" if row.arm_m is None else format_quantity(row.arm_m, "length")
        ),
        "tip": "—" if row.tip_m is None else format_quantity(row.tip_m, "length"),
        "step_angle": (
            "—"
            if row.step_angle_rad is None
            else format_quantity(row.step_angle_rad, "angle")
        ),
        "note": note,
    }


def _clearance_verdict(gap: float, resolution: float) -> str:
    """Verdict for a signed gap, honest about the query's own resolution.

    ``resolution`` is :attr:`~precis.cad.relate.ClearanceResult.resolution`
    — a fraction of the smaller block's size, so the band means the same
    thing whatever the design is drawn in. A gap inside it is *not* clear
    and *not* interference: the query cannot tell (gr334763 — printing an
    unqualified "clear" for a sub-resolution gap is how a real
    interpenetration read as clearance)."""
    if gap < -resolution:
        return "interference"
    if abs(gap) <= resolution:
        return "≈ touching (within resolution)"
    return "clear"


#: Cap on the number of unique CONNECTS pairs the no-args clearance digest
#: (gr338444) will actually query — a survey, not an unbounded fan-out of
#: SDF solves. Pairs beyond this many are simply not computed; the digest
#: says so ("showing first N of M") rather than silently truncating.
_CLEARANCE_DIGEST_BUDGET = 64


@dataclass
class _PairClearance:
    """One pairwise clearance query's result, already reduced to display
    units (metres) — the shared payload both the targeted ``view='clearance'``
    render and the no-args all-pairs digest build their output from."""

    a_name: str
    b_name: str
    gap_m: float
    resolution_m: float
    verdict: str
    witness_m: list[float]
    #: which path measured it — ``"envelope"`` (cad kernel SDF) or
    #: ``"atoms"`` (structure-bound vdW); the digest shows it so the two
    #: verdict vocabularies can't be misread as one scale.
    via: str = "envelope"


class _ClearanceUnavailable(Exception):
    """A clearance query between two named blocks could not run — no
    effective envelope on one side, incompatible scales, or a corrupt
    stored envelope. Raised by :func:`_pair_clearance` only; the targeted
    ``view='clearance'`` (explicit ``a=``/``b=``) re-raises this as
    ``BadInput`` since the caller asked about that one pair specifically,
    while the no-args all-pairs digest catches it and renders a one-line
    skip note instead — a survey shouldn't abort on one bad pair."""


def _pair_clearance(
    tree: SeTree,
    a_name: str,
    b_name: str,
    bound_full_scenes: Mapping[str, Any] | None = None,
) -> _PairClearance:
    """Signed minimum gap between two named blocks. Two paths, chosen by
    what the blocks are bound to: **both structure-bound** (atomic mode)
    measures atom-to-atom with van der Waals radii in Å
    (:mod:`precis_se.atomic.clearance` — the valve spec's clearance stub);
    anything else measures the envelope SDF
    (:func:`precis.cad.relate.clearance`, the exact-sign CSG SDF at
    metres — nm's ``_render_clearance`` transferred; its shaft-in-bored-hub
    case is literally se's hub-through-wheel interface). **Nested blocks
    v1**: a block's envelope is its own only — a child's envelope is never
    unioned into its parent's; array members are not expanded (the array
    node is posed once, at its own pose).

    Raises ``NotFound`` for an unknown block name, and
    :class:`_ClearanceUnavailable` for any condition that keeps the query
    from running at all (see that class's docstring)."""
    a_node = tree.blocks.get(a_name)
    if a_node is None:
        raise NotFound(no_block_msg(tree, a_name))
    b_node = tree.blocks.get(b_name)
    if b_node is None:
        raise NotFound(no_block_msg(tree, b_name))

    # gr514241: a template is a library part, never placed — its stored
    # pose (usually the origin) would measure a phantom part. Its
    # instances carry the real geometry.
    tmpl = template_names(tree)
    for name in (a_name, b_name):
        if name in tmpl:
            raise _ClearanceUnavailable(
                f"block {name!r} is a template (library part), not a "
                "placed part — query one of its instances instead "
                "(view='tree' lists the design's templates)"
            )

    if se_atomic_clearance.is_atomic_pair(a_node, b_node):
        hit = se_atomic_clearance.pair_gap_m(a_node, b_node, bound_full_scenes or {})
        if hit is None:
            raise _ClearanceUnavailable(
                f"blocks {a_name!r} and {b_name!r} are structure-bound, but "
                "a bound structure is missing or has no atoms — the atomic "
                "clearance path can't measure this pair"
            )
        gap_m, verdict, witness_m = hit
        verdict = se_atomic_clearance.pair_relation(tree, a_name, b_name) or verdict
        return _PairClearance(
            a_name=a_name,
            b_name=b_name,
            gap_m=gap_m,
            resolution_m=0.0,
            verdict=verdict,
            witness_m=witness_m,
            via="atoms",
        )

    envelopes: dict[str, str] = {}
    for name, node in ((a_name, a_node), (b_name, b_node)):
        env = effective_envelope(tree, node)
        if not env:
            raise _ClearanceUnavailable(
                f"block {name!r} has no effective envelope — set one "
                "(set_envelope, or instance a block that has one) before "
                "requesting clearance"
            )
        envelopes[name] = env

    design = CadDesign()
    # Out-of-band designs (nanoscale, planetary) are normalized into kernel
    # units at this seam — the kernel's tolerances are absolute in the
    # numbers it is handed (see validate.kernel_scale); results divide back
    # to metres below.
    scale = se_validate.kernel_scale(
        (envelopes[a_name], a_node), (envelopes[b_name], b_node)
    )
    if scale is None:
        raise _ClearanceUnavailable(
            f"blocks {a_name!r} and {b_name!r} differ too much in size to "
            "share one clearance query (the SDF grid cannot resolve both "
            "bodies at once) — cross-scale seating is a v1 limit; check "
            "each block against a similar-sized neighbour instead"
        )
    for name, node in ((a_name, a_node), (b_name, b_node)):
        if (
            se_validate._posed_component(design, name, envelopes[name], node, scale)
            is None
        ):
            # A stored-but-now-invalid envelope (hand-corrupted data) must
            # surface as a legible message, not a raw traceback — the
            # write path validates via the same parser, but this is a
            # read-time re-check over whatever is actually stored. Re-run
            # the parse/build here purely to name the cause (the seam's
            # shared helper swallowed it into its None).
            try:
                cad_dsl.build_config(envelopes[name])
                cause = "parsed, but its solid is degenerate at this scale"
            except (cad_dsl.DslError, ValueError) as exc:
                cause = str(exc)
            raise _ClearanceUnavailable(
                f"block {name!r} has an invalid envelope {envelopes[name]!r}: {cause}"
            )
    result = cad_relate.clearance(design, a_name, b_name)
    # Verdict thresholds live in kernel space — judge the RAW gap against
    # the RAW resolution; dividing first would re-break nanoscale. Display
    # converts both back to metres below.
    verdict = _clearance_verdict(result.gap, result.resolution)
    return _PairClearance(
        a_name=a_name,
        b_name=b_name,
        gap_m=result.gap / scale,
        resolution_m=result.resolution / scale,
        verdict=verdict,
        witness_m=[float(x) / scale for x in result.point],
    )


def _joint_class_for(tree: SeTree, a_name: str, b_name: str) -> str | None:
    """The declared ``joint`` class (``rigid``/``revolute``/...) of the
    CONNECTS edge between ``a_name`` and ``b_name``, order-independent, or
    ``None`` when no connect names that pair or it declares no joint."""
    pair = frozenset((a_name, b_name))
    for conn in tree.connects:
        if frozenset((conn.a_block, conn.b_block)) != pair:
            continue
        joint = getattr(conn, "joint", None)
        if joint and joint.get("class"):
            return str(joint["class"])
    return None


def _render_clearance(store: Store, tree: SeTree, args: dict[str, Any] | None) -> str:
    """``view='clearance'`` — with ``args={'a': ..., 'b': ...}``, one
    targeted signed gap between two named blocks: atom-and-vdW when both
    are structure-bound (:mod:`precis_se.atomic.clearance`, which also
    takes ``sweep``/``pocket_gap_A`` for the rotor-angle table and the
    pocket census), the envelope SDF otherwise. With no args
    (or an empty dict), an all-pairs digest instead: every unique block
    pair named by the design's CONNECTS, worst gap first — a design-wide
    interference/contact survey rather than a single probe (gr338444)."""
    a_name = (args or {}).get("a")
    b_name = (args or {}).get("b")
    if not a_name and not b_name:
        return _render_clearance_digest(store, tree, se_finding_id.parse_previous(args))
    if not a_name or not b_name:
        raise BadInput(
            'get {"path": "se/get", "view": "clearance"} requires '
            '"a": "<block>", "b": "<block>"'
        )
    a_name, b_name = str(a_name).strip(), str(b_name).strip()
    if a_name == b_name:
        raise BadInput(
            'get {"path": "se/get", "view": "clearance"}: \'a\' and \'b\' must differ'
        )
    a_node, b_node = tree.blocks.get(a_name), tree.blocks.get(b_name)
    if a_node is None:
        raise NotFound(no_block_msg(tree, a_name))
    if b_node is None:
        raise NotFound(no_block_msg(tree, b_name))
    if se_atomic_clearance.is_atomic_pair(a_node, b_node):
        with se_atomic_clearance.atomic_help_hint():
            return se_atomic_clearance.render_atomic_clearance(
                store, tree, a_name, b_name, args or {}
            )
    for key in ("sweep", "pocket_gap_A", "lining", "cargo_A3"):
        if (args or {}).get(key) is not None:
            raise BadInput(
                f"view='clearance' {key!r} only applies to an atomic pair — "
                f"{a_name!r} vs {b_name!r} is not two structure-bound "
                "blocks; drop it to query the envelope gap",
                next=se_atomic_clearance.ATOMIC_HELP_HINT,
            )
    try:
        pc = _pair_clearance(tree, a_name, b_name)
    except _ClearanceUnavailable as exc:
        raise BadInput(str(exc)) from None
    return _render_pair_clearance(tree, pc)


def _render_pair_clearance(tree: SeTree, pc: _PairClearance) -> str:
    lines = [f"# clearance: {pc.a_name!r} vs {pc.b_name!r}"]
    lines.append(f"gap: {format_quantity(pc.gap_m, 'length')}  ({pc.verdict})")
    lines.append(
        f"resolution: ±{format_quantity(pc.resolution_m, 'length')} (scale-relative)"
    )
    lines.append(f"witness point: [{_fmt3(pc.witness_m)}] m")
    for name in (pc.a_name, pc.b_name):
        kids_with_env = [
            c.name
            for c in tree.blocks.values()
            if c.parent == name and effective_envelope(tree, c)
        ]
        if kids_with_env:
            lines.append(
                f"note: block {name!r} has children with their own "
                f"envelope(s) ({', '.join(sorted(kids_with_env))}) — v1 "
                f"clearance uses only {name!r}'s own envelope, not a "
                "subtree union (a later increment)"
            )
    return "\n".join(lines)


def _render_clearance_digest(
    store: Store, tree: SeTree, previous: list[str] | None = None
) -> str:
    """All-pairs clearance survey: every unique block pair named by a
    CONNECTS edge (self-connects excluded), worst gap first. A pair that
    can't be queried (missing/invalid envelope, incompatible scales, a
    dangling structure binding) is skipped with a one-line note rather
    than aborting the whole survey. Atomic pairs (both structure-bound)
    measure atoms, the rest measure envelopes — mixed designs get both
    paths on the same rows."""
    seen: set[frozenset[str]] = set()
    pairs: list[tuple[str, str]] = []
    for conn in tree.connects:
        if conn.a_block == conn.b_block:
            continue
        key = frozenset((conn.a_block, conn.b_block))
        if key in seen:
            continue
        seen.add(key)
        pairs.append((conn.a_block, conn.b_block))

    if not pairs:
        return (
            "# clearance digest\n"
            "no CONNECTS in this design yet — nothing to survey. connect "
            "two block.port endpoints, or query a pair directly: "
            'view=\'clearance\', "a": "<a>", "b": "<b>"'
        )

    total_pairs = len(pairs)
    truncated = total_pairs > _CLEARANCE_DIGEST_BUDGET
    if truncated:
        pairs = pairs[:_CLEARANCE_DIGEST_BUDGET]

    needs_scenes = any(
        (na := tree.blocks.get(a_name)) is not None
        and (nb := tree.blocks.get(b_name)) is not None
        and se_atomic_clearance.is_atomic_pair(na, nb)
        for a_name, b_name in pairs
    )
    _bound_scenes, bound_full_scenes = (
        se_atomic_render.hydrate_bound_scenes(store, tree) if needs_scenes else ({}, {})
    )

    computed: list[_PairClearance] = []
    notes: list[str] = []
    for a_name, b_name in pairs:
        try:
            computed.append(
                _pair_clearance(
                    tree, a_name, b_name, bound_full_scenes=bound_full_scenes
                )
            )
        except (_ClearanceUnavailable, NotFound) as exc:
            notes.append(f"- {a_name!r} vs {b_name!r}: skipped — {exc}")

    # Worst (most negative = deepest interference) gap first; a bonded or
    # nested atomic pair overlaps by construction, so it ranks after the
    # measured clearances.
    relation_tags = set(se_atomic_clearance.RELATION_NOTES)
    computed.sort(key=lambda pc: (pc.verdict in relation_tags, pc.gap_m))

    # id = the pair, never the gap: a deeper interference between the same
    # two blocks is the same row (``still``), not gone + new.
    gap_unit, gap_cells = format_quantity_column(
        [pc.gap_m for pc in computed], "length"
    )
    gap_key = f"gap ({gap_unit})" if gap_unit else "gap"
    rows, delta_text = se_finding_id.annotate(
        [
            {
                "a": pc.a_name,
                "b": pc.b_name,
                "joint": _joint_class_for(tree, pc.a_name, pc.b_name) or "—",
                gap_key: gap_cell,
                "via": pc.via,
                "tag": pc.verdict,
            }
            for pc, gap_cell in zip(computed, gap_cells, strict=True)
        ],
        [
            se_finding_id.finding_id("clearance", f"{pc.a_name}—{pc.b_name}")
            for pc in computed
        ],
        previous,
    )
    header = f"# clearance digest — {len(computed)} pair(s) from CONNECTS"
    if truncated:
        header += f" (showing first {_CLEARANCE_DIGEST_BUDGET} of {total_pairs})"
    # Atomic rows carry each bound structure's relaxation rung in the
    # header, like the targeted view — 'stick' means preview geometry.
    rungs = {
        name: se_atomic_clearance._rung_of(store, tree.blocks[name])
        for pc in computed
        if pc.via == "atoms"
        for name in (pc.a_name, pc.b_name)
        if name in tree.blocks
    }
    if rungs:
        header += (
            "\nrungs: "
            + ", ".join(f"{name}={rung}" for name, rung in rungs.items())
            + " — stick/preview geometry unless the bound structures "
            "were relaxed"
        )
    schema = ["id", "a", "b", "joint", gap_key, "via", "tag"]
    if previous is not None:
        schema.insert(1, "delta")
    table = render_agent_table(rows, schema=schema)
    body = f"{header}\n\n" + (f"{delta_text}\n\n" if delta_text else "") + table
    shown = sorted({pc.verdict for pc in computed} & relation_tags)
    if shown:
        body += "\n\n" + "\n".join(
            f"{tag}: {se_atomic_clearance.RELATION_NOTES[tag]}" for tag in shown
        )
    if notes:
        body += "\n\n" + "\n".join(notes)
    return body


# ── view='pick' — every level an atom belongs to ────────────────────────
# (se-pick-hierarchy, the chain-design instance)


def _render_pick(store: Any, tree: SeTree, args: dict[str, Any] | None) -> str:
    """``view='pick'`` — ``args={'block': <label or #uid>, 'atom': <ordinal
    or scene label>}`` or ``args={'token': '<se:…>'}``: the level list
    :mod:`precis_se.pick` derives, innermost first, one citable token per
    row. The atom form is what turns a finding's ``aO44`` into "O3' of DA
    8" on ``stem@3``; the token form reads any row's token back."""
    args = args or {}
    subject, levels = pick_levels(
        store,
        tree,
        block=str(args.get("block") or "").strip(),
        atom=args.get("atom"),
        token=str(args.get("token") or "").strip(),
    )
    lines = [f"# pick — {subject}", "", "| level | what | token |", "|---|---|---|"]
    lines += [f"| {row.level} | {row.label} | `{row.token}` |" for row in levels]
    return "\n".join(lines) + "\n"


def pick_levels(
    store: Any, tree: SeTree, *, block: str = "", atom: Any = None, token: str = ""
) -> tuple[str, list[se_pick.PickLevel]]:
    """``(subject, levels)`` for ``view='pick'`` and the web viewer's
    ``/se/<slug>/pick`` route — one resolution, two renderings. Takes
    ``block`` + ``atom`` or ``token``; raises :class:`BadInput` /
    :class:`NotFound` with the message that says what would resolve."""
    if (
        bool(token) == bool(block)
        or (block and atom is None)
        or (token and atom is not None)
    ):
        raise BadInput(
            'get {"path": "se/get", "view": "pick"} takes args={\'block\': <label or #uid>, '
            '\'atom\': <0-based ordinal or scene label>} OR "token": "<se:UID|se:UID#ATOM|se:UID/REGION|se:UID@OFFSET>"'
        )
    try:
        if token:
            ref = se_pick.parse_token(token)
            node = block_by_uid(tree, ref.uid)
        else:
            ref = None
            node = resolve_block(tree, block)
            if node is None:
                raise NotFound(no_block_msg(tree, block))
        labels, record = (
            se_atomic_render.bound_pick_inputs(store, node)
            if node is not None
            else (None, None)
        )
        if ref is not None:
            subject = token
            levels = se_pick.resolve_token(tree, ref, labels=labels, record=record)
        else:
            assert node is not None
            if labels is None:
                # Name the block's own token: its uid is shown nowhere else
                # on this path, and a bare '<se:UID>' leaves the agent to
                # find it.
                levels_hint = (
                    f', or pass "token": {json.dumps(se_pick.format_token(int(node.uid)), ensure_ascii=False, default=str)}'
                    f" for its block levels"
                    if node.uid is not None
                    else ""
                )
                raise BadInput(
                    f"view='pick': block {node.name!r} has no bound structure, so "
                    f"it has no atoms to pick — realize it first{levels_hint}"
                )
            ordinal = _pick_ordinal(atom, labels, node.name)
            levels = se_pick.atom_levels(
                tree, node, ordinal, labels=labels, record=record
            )
            name = se_pick.atom_name(labels, record, ordinal)
            subject = f"atom {ordinal} ({name}) of {node.name!r}"
    except (se_pick.PickError, AmbiguousLabel) as exc:
        raise BadInput(f"view='pick': {exc}") from exc
    return subject, levels


def _pick_ordinal(atom: Any, labels: list[str], block: str) -> int:
    """``atom`` as a 0-based ordinal: an int (or digit string) is one, any
    other string is a scene label — the form a finding prints."""
    if isinstance(atom, int) and not isinstance(atom, bool):
        return atom
    text = str(atom).strip()
    if text.isdigit():
        return int(text)
    if text in labels:
        return labels.index(text)
    raise se_pick.PickError(
        f"the structure bound to {block!r} has no atom labelled {text!r} — "
        "pass a 0-based ordinal or a label from the structure's own listing"
    )


# ── view='stations' — the walker's cursor per station ───────────────────
# (se-walker-light-protocol slice C)


def _render_stations(
    store: Any, ref_id: int, tree: SeTree, args: dict[str, Any] | None
) -> str:
    """``view='stations'`` — ``args={'walker': <block>, 'cursor'?: <port>,
    'target'?: '<block>.<port>'}``: one row per declared state of the
    walker, posed from the state's STORED pose exactly as
    ``args={'state': ...}`` would pose it (:func:`_apply_state_arg` over
    the same snapshot/restore the sweep uses), reporting the walker's world
    position, its cursor port's world position and, against a target
    port, the straight-line distance and the approach angle (0° = the
    cursor's direction points straight into the target port's; a
    ``realize_chain`` ``sites`` port such as ``f1.n5_c5m`` is the intended
    target — the feedstock site the cursor must reach). A station whose
    occupancy is declared but never settled has no stored pose and gets an
    ``UNRELAXED`` row with no geometry rather than the walker's default
    pose dressed up as a station. Surface gaps are ``view='clearance'``'s
    (``args={'a': <walker>, 'b': <foothold>, 'state': {...}}``), not
    repeated here."""
    args = args or {}
    walker = str(args.get("walker") or "").strip()
    if not walker:
        raise BadInput(
            'get {"path": "se/get", "view": "stations"} requires args={\'walker\': <block>, '
            "'cursor'?: '<port on the walker>', 'target'?: '<block>.<port>'}"
        )
    node = tree.blocks.get(walker)
    if node is None:
        raise NotFound(no_block_msg(tree, walker))
    if node.uid is None:
        raise BadInput(f"view='stations': block {walker!r} is not saved yet")
    states = design_states.states_for(store, ref_id, node.uid)
    if not states:
        raise BadInput(
            f"view='stations': block {walker!r} has no declared states — "
            "declare_stations (or declare_states with occupancy) first"
        )
    cursor_arg = args.get("cursor")
    cursor = (
        str(cursor_arg).strip()
        if cursor_arg
        else ("cursor" if "cursor" in node.ports else None)
    )
    if cursor is not None and cursor not in node.ports:
        raise BadInput(
            f"view='stations': {walker!r} has no port {cursor!r} — its ports: "
            f"{', '.join(sorted(node.ports)) or 'none'}"
        )
    target_arg = args.get("target")
    target: tuple[str, str] | None = None
    if target_arg:
        text = str(target_arg).strip()
        if "." not in text:
            raise BadInput(
                f"view='stations': target {text!r} must be '<block>.<port>' (a "
                "realize_chain sites port such as 'f1.n5_c5m', a layout_chain "
                "helix end such as 'f1.s0.3p', or any posed port)"
            )
        t_block, t_port = text.rsplit(".", 1)
        t_node = tree.blocks.get(t_block)
        if t_node is None:
            raise NotFound(no_block_msg(tree, t_block))
        if t_port not in t_node.ports:
            raise BadInput(
                f"view='stations': {t_block!r} has no port {t_port!r} — its ports: "
                f"{', '.join(sorted(t_node.ports)) or 'none'}"
            )
        if t_node.ports[t_port].pose is None:
            raise BadInput(
                f"view='stations': target port {text!r} has no pose — a distance "
                "needs a point (set_port_pose, a layout_chain segment's 5p/3p "
                "end, or a realize_chain sites port)"
            )
        target = (t_block, t_port)

    def world_point(
        block: SeBlock, port_name: str
    ) -> tuple[np.ndarray, np.ndarray | None]:
        port = block.ports[port_name]
        rot = np.asarray(cad_rotation(*(float(v) for v in block.rot)).R, dtype=float)
        origin = np.asarray(block.pose, dtype=float).reshape(3)
        local = np.asarray(
            port.pose if port.pose is not None else (0.0, 0.0, 0.0), dtype=float
        )
        direction = (
            rot @ np.asarray(port.direction, dtype=float).reshape(3)
            if port.direction is not None
            else None
        )
        return origin + rot @ local.reshape(3), direction

    schema = ["state", "pose", "walker xyz"]
    if cursor is not None:
        schema.append("cursor xyz")
    if target is not None:
        schema += ["to target", "approach"]
    rows: list[dict[str, str]] = []
    originals = _snapshot_sweep_domain(tree, [walker])
    try:
        for state in states:
            _restore_sweep_domain(tree, originals)
            row: dict[str, str] = {"state": state.name}
            if state.pose is None and state.occupancy:
                row["pose"] = "UNRELAXED"
                for key in schema[2:]:
                    row[key] = "—"
                rows.append(row)
                continue
            row["pose"] = "stored" if state.pose is not None else "default"
            _apply_state_arg(tree, {walker: state})
            posed = tree.blocks[walker]
            row["walker xyz"] = f"[{_fmt3([float(v) for v in posed.pose])}] m"
            point = np.asarray(posed.pose, dtype=float).reshape(3)
            heading: np.ndarray | None = None
            if cursor is not None:
                point, heading = world_point(posed, cursor)
                row["cursor xyz"] = f"[{_fmt3([float(v) for v in point])}] m"
            if target is not None:
                t_point, t_dir = world_point(tree.blocks[target[0]], target[1])
                row["to target"] = format_quantity(
                    float(np.linalg.norm(t_point - point)), "length"
                )
                if heading is not None and t_dir is not None:
                    h = heading / (np.linalg.norm(heading) or 1.0)
                    d = t_dir / (np.linalg.norm(t_dir) or 1.0)
                    cos = float(np.clip(np.dot(h, -d), -1.0, 1.0))
                    row["approach"] = f"{math.degrees(math.acos(cos)):.0f}°"
                else:
                    row["approach"] = "— (no direction on cursor or target)"
            rows.append(row)
    finally:
        _restore_sweep_domain(tree, originals)

    what = f"walker {walker!r}"
    if cursor is not None:
        what += f", cursor {walker}.{cursor}"
    if target is not None:
        what += f", target {target[0]}.{target[1]}"
    lines = [
        f"# stations — {what}",
        "(each row is posed from the state's STORED pose, the one "
        "relax_chain(state=) settled; UNRELAXED = occupancy declared, never "
        "settled — no geometry is invented for it)",
        "",
        render_agent_table(rows, schema=schema),
    ]
    n_unrelaxed = sum(1 for r in rows if r["pose"] == "UNRELAXED")
    if n_unrelaxed:
        lines.append("")
        lines.append(
            f"{n_unrelaxed} station(s) UNRELAXED — {
                render_verb(
                    'edit',
                    'se',
                    id='<id>',
                    ops=[{'op': 'relax_chain', 'state': {walker: '<state>'}}],
                )
            } settles one"
        )
    return "\n".join(lines)


# ── sweep ────────────────────────────────────────────────────────────────

#: Cap on the number of discrete-state COMBINATIONS ``view='sweep'`` will
#: actually check. N state-carrying blocks with k states each is k^N
#: combinations — same shape of problem as the clearance digest's pair
#: count (:data:`_CLEARANCE_DIGEST_BUDGET`), same fix: a hard count cap,
#: and combinations beyond it are reported UNCHECKED, never silently
#: dropped (blocktree-library-build-plan.md §Slice 2's "swept across all
#: states" — an honest partial sweep, not a truncated one that reads as
#: complete).
_SWEEP_COMBO_BUDGET = 64

#: Overall wall-clock budget for the WHOLE sweep, seconds — NOT one
#: allowance per combination. Each combination's ``envelope_overlaps``
#: call used to get its own fresh ``validate._OVERLAP_BUDGET_S`` (30s)
#: allowance, so a full ``_SWEEP_COMBO_BUDGET``-combination sweep could
#: run up to combo_budget × 30s ≈ 32 minutes while every other se view
#: caps near 30s (pre-ship review, blocktree slice 2). One deadline for
#: the whole sweep, shared across every combination's call (each call is
#: passed whatever time is actually left), keeps the ceiling the same
#: order of magnitude as a single ``envelope_overlaps`` call regardless of
#: how many combinations are in the domain. Same value as
#: ``validate._OVERLAP_BUDGET_S`` by design — duplicated rather than
#: imported since that name is private to its own module.
_SWEEP_WALL_BUDGET_S = 30.0


def _sweep_domain(
    store: Any, ref_id: int, tree: SeTree
) -> list[tuple[str, list[design_states.BlockState]]]:
    """Every STATE-CARRYING ordinary block in this design (more than one
    declared state — :func:`precis.design.states.state_carrying_uids`, the
    A9 rule's own gate on what may enter a product at all), paired with
    its declared states, in block-name order for a deterministic combo
    enumeration. A block that never called ``declare_states``, or declared
    exactly one, has exactly one implicit state and contributes NOTHING to
    the product — including it would multiply the combination count for a
    block that can never actually differ, which is exactly the mistake
    this helper exists to avoid.

    Instance/array blocks are skipped — the same "declared states live on
    the template" rule :func:`_state_arg_map` already enforces; an
    instance's uid never carries its own ``design_states`` rows."""
    carrying = design_states.state_carrying_uids(store, ref_id)
    domain: list[tuple[str, list[design_states.BlockState]]] = []
    if not carrying:
        return domain
    for name in sorted(tree.blocks):
        node = tree.blocks[name]
        if node.template is not None or node.uid is None or node.uid not in carrying:
            continue
        domain.append((name, design_states.states_for(store, ref_id, node.uid)))
    return domain


def _combo_label(
    domain_names: list[str], combo: tuple[design_states.BlockState, ...]
) -> str:
    return ", ".join(
        f"{name}={s.name}" for name, s in zip(domain_names, combo, strict=True)
    )


#: One block's un-posed sweep baseline: its envelope, plus each port's
#: ``(direction, pose, rot)`` — every field :func:`_apply_state_arg` can
#: touch. A ``pose``/``rot`` override is a *delta* (it accumulates), so
#: missing one here would silently compound across combinations rather
#: than merely leaking one.
_PortBaseline = dict[
    str, tuple[list[float] | None, list[float] | None, list[float] | None]
]
_BlockBaseline = tuple[str | None, _PortBaseline, list[float], list[float]]


@dataclass
class _SweepBaseline:
    """The un-posed sweep baseline: per state-carrying block its envelope,
    ports and parent-relative pose (a walker state's stored pose replaces
    it), plus the design's domain rows as declared (a walker state's
    occupancy rewrites them)."""

    blocks: dict[str, _BlockBaseline]
    domains: list[Any]


#: The chain rules the sweep reports per combination — the two a station
#: changes: a leg that cannot reach its foothold, and tubes that touch.
_SWEEP_CHAIN_RULES = frozenset({"chain_loop_short", "chain_clash"})


def _snapshot_sweep_domain(tree: SeTree, domain_names: list[str]) -> _SweepBaseline:
    """Each state-carrying block's UN-posed envelope + per-port
    direction/pose/rot, before the sweep touches anything — the base every
    combination resets to (:func:`_pose_sweep_combo`) so combo *i+1* never
    inherits combo *i*'s overrides, and the tree is restored to exactly
    this once the sweep is done (the loaded tree is discarded at the end of
    ``get`` regardless, but a mid-call reader — e.g. a future finding that
    runs after this one in the same call — must not see a stale posed
    state)."""
    return _SweepBaseline(
        blocks={
            name: (
                tree.blocks[name].envelope,
                {
                    p: (
                        list(port.direction) if port.direction is not None else None,
                        list(port.pose) if port.pose is not None else None,
                        list(port.rot) if port.rot is not None else None,
                    )
                    for p, port in tree.blocks[name].ports.items()
                },
                list(tree.blocks[name].local_pose),
                list(tree.blocks[name].local_rot),
            )
            for name in domain_names
        },
        domains=list(tree.domains),
    )


def _restore_sweep_domain(tree: SeTree, originals: _SweepBaseline) -> None:
    for name, (env0, ports0, local_pose, local_rot) in originals.blocks.items():
        node = tree.blocks[name]
        node.envelope = env0
        node.local_pose = list(local_pose)
        node.local_rot = list(local_rot)
        for port_name, (direction, pose, rot) in ports0.items():
            port = node.ports.get(port_name)
            if port is None:
                continue
            port.direction = None if direction is None else list(direction)
            port.pose = None if pose is None else list(pose)
            port.rot = None if rot is None else list(rot)
    tree.domains = list(originals.domains)
    compose_world_pose(tree)


def _pose_sweep_combo(
    tree: SeTree,
    originals: _SweepBaseline,
    domain_names: list[str],
    combo: tuple[design_states.BlockState, ...],
) -> None:
    """Reset every state-carrying block to its snapshot, then pose this ONE
    combination via :func:`_apply_state_arg` — the same transient posing
    surface ``args={'state': ...}`` already uses, reused rather than
    reinvented."""
    _restore_sweep_domain(tree, originals)
    state_map = dict(zip(domain_names, combo, strict=True))
    _apply_state_arg(tree, state_map)


def _render_sweep(store: Any, ref_id: int, tree: SeTree) -> str:
    """``view='sweep'`` — "does anything collide in ANY declared state?"
    (blocktree-library-build-plan.md §Slice 2's "Done when": "swept across
    all states"). cad's ``view='sweep'`` finds collision windows across a joint's
    continuous ``limits:``; se's discrete-domain mirror enumerates the
    cross product of every state-carrying block's declared states instead
    — same question, discrete domain, same report shape (per-combination
    hits, an honest budget line rather than a silent truncation).

    A loop over posed evaluations reusing what already exists —
    :func:`_apply_state_arg` for the pose,
    :func:`precis_se.validate.envelope_overlaps` for the clash — never a
    second geometry engine. No caching/memoization here at all (the A9
    hysteresis rule's warning is moot for a sweep: every combination is
    computed fresh, never looked up by a configuration-only key).

    A design with no state-carrying blocks is a sensible, non-error
    result — se's absence-is-not-failure posture, not an empty-design
    error.

    Bounded two ways, complementary and separately reported:
    :data:`_SWEEP_COMBO_BUDGET` caps how many combinations are even
    attempted; :data:`_SWEEP_WALL_BUDGET_S` caps the whole loop's
    wall-clock, shared across every attempted combination's
    ``envelope_overlaps`` call rather than handed out fresh per call — a
    combination cannot silently borrow another combination's time budget
    and blow the total past what every other se view is bounded by."""
    domain = _sweep_domain(store, ref_id, tree)
    if not domain:
        return (
            "# sweep\n\nno state-carrying blocks in this design (a block "
            "needs 2+ declared states to enter the sweep) — nothing to "
            'check\n\nNext: create {"path": "se/edit", "id": "<id>", "ops": [{"op": "declare_states", "block": "<name>", "states": [{"name": "a"}, {"name": "b"}]}]}'
        )
    domain_names = [name for name, _ in domain]
    state_lists = [states for _, states in domain]
    total_combos = 1
    for states in state_lists:
        total_combos *= len(states)
    truncated = total_combos > _SWEEP_COMBO_BUDGET
    combos = list(
        itertools.islice(itertools.product(*state_lists), _SWEEP_COMBO_BUDGET)
    )

    originals = _snapshot_sweep_domain(tree, domain_names)
    hit_rows: list[dict[str, Any]] = []
    chain_rows: list[dict[str, str]] = []
    unrelaxed_combos = 0
    cross_scale_seen: set[tuple[str, str]] = set()
    unchecked_geometry: set[tuple[str, str]] = set()
    checked = 0
    # One deadline for the whole sweep (:data:`_SWEEP_WALL_BUDGET_S`), not
    # one fresh allowance per combination — each ``envelope_overlaps`` call
    # below is passed whatever's actually left of it, so a wide domain
    # degrades to reporting the tail as unchecked rather than running
    # unbounded (pre-ship review, blocktree slice 2).
    deadline = time.monotonic() + _SWEEP_WALL_BUDGET_S
    time_budget_exceeded = False
    try:
        for combo in combos:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                time_budget_exceeded = True
                break
            label = _combo_label(domain_names, combo)
            unrelaxed = [
                (name, st.name)
                for name, st in zip(domain_names, combo, strict=True)
                if st.occupancy and st.pose is None
            ]
            if unrelaxed:
                # A station with no settled pose: the walker would sit at
                # its default pose, which is a guess — report, don't check.
                unrelaxed_combos += 1
                for name, st in unrelaxed:
                    chain_rows.append(
                        {
                            "states": label,
                            "rule": "chain_state_unrelaxed",
                            "subject": f"{name}={st}",
                            "detail": (
                                "occupancy declared but no stored pose — "
                                "relax_chain state={...} settles and stores it; "
                                "this combination's geometry is unchecked"
                            ),
                        }
                    )
                continue
            _pose_sweep_combo(tree, originals, domain_names, combo)
            overlaps, cross_scale, unchecked_budget = se_validate.envelope_overlaps(
                tree, budget_s=remaining
            )
            checked += 1
            for issue in se_chain_drc.findings(tree):
                if issue.rule in _SWEEP_CHAIN_RULES:
                    chain_rows.append(
                        {
                            "states": label,
                            "rule": issue.rule,
                            "subject": issue.subject,
                            "detail": issue.detail,
                        }
                    )
            for a_name, b_name, gap in overlaps:
                hit_rows.append(
                    {
                        "states": label,
                        "pair": f"{a_name} ↔ {b_name}",
                        "gap": gap,
                    }
                )
            cross_scale_seen.update(cross_scale)
            unchecked_geometry.update(unchecked_budget)
    finally:
        # Leave the tree exactly as loaded — the sweep's own poses are
        # every bit as transient as a single args={'state': ...} read's
        # (never written back; use set_current_state to persist one).
        _restore_sweep_domain(tree, originals)

    failing = {r["states"] for r in hit_rows} | {
        r["states"] for r in chain_rows if r["rule"] != "chain_state_unrelaxed"
    }
    verdict = (
        "no interference in any checked state ✓"
        if not failing
        else f"⚠ {len(failing)} failing combination(s)"
    )
    if unrelaxed_combos:
        verdict += f"; {unrelaxed_combos} UNRELAXED (chain_state_unrelaxed)"
    lines = [
        f"# sweep — {len(domain)} state-carrying block(s), "
        f"{checked}/{total_combos} combination(s) checked: {verdict}",
        "states swept: "
        + "; ".join(
            f"{name} ({', '.join(s.name for s in states)})" for name, states in domain
        ),
    ]
    if truncated:
        lines.append(
            f"⚠ {total_combos - len(combos)} combination(s) UNCHECKED — the "
            f"sweep's combination budget ({_SWEEP_COMBO_BUDGET}) ran out "
            "before reaching them; they are unchecked, not clear (narrow "
            "the state-carrying set to sweep it in full)"
        )
    if time_budget_exceeded:
        lines.append(
            f"⚠ {len(combos) - checked} combination(s) UNCHECKED — the "
            f"sweep's overall wall-clock budget ({_SWEEP_WALL_BUDGET_S:g}s) "
            "ran out before reaching them; they are unchecked, not clear. "
            "This is a separate cap from the combination-budget count "
            "(time, not a combination count) — narrow the state-carrying "
            "set or the design's geometry to sweep it in full"
        )
    body = "\n".join(lines) + "\n"
    if hit_rows:
        gap_unit, gap_cells = format_quantity_column(
            [float(r["gap"]) for r in hit_rows], "length"
        )
        gap_key = f"gap ({gap_unit})" if gap_unit else "gap"
        for row, cell in zip(hit_rows, gap_cells, strict=True):
            row.pop("gap")
            row[gap_key] = cell
        body += "\n" + render_agent_table(hit_rows, schema=["states", "pair", gap_key])
    if chain_rows:
        body += "\n" + render_agent_table(
            chain_rows, schema=["states", "rule", "subject", "detail"]
        )
    if cross_scale_seen:
        pairs_sorted = sorted(cross_scale_seen)
        shown = ", ".join(f"{a}—{b}" for a, b in pairs_sorted[:5])
        more = f" (+{len(pairs_sorted) - 5} more)" if len(pairs_sorted) > 5 else ""
        body += (
            f"\n\n⚠ cross-scale unverifiable in {len(pairs_sorted)} pair(s) "
            f"(at least one checked state): {shown}{more} — block sizes "
            "differ too much to share one SDF query"
        )
    if unchecked_geometry:
        pairs_sorted = sorted(unchecked_geometry)
        shown = ", ".join(f"{a}—{b}" for a, b in pairs_sorted[:5])
        more = f" (+{len(pairs_sorted) - 5} more)" if len(pairs_sorted) > 5 else ""
        body += (
            f"\n\n⚠ {len(pairs_sorted)} pair(s) UNCHECKED by the per-state "
            f"geometry budget (at least one checked state): {shown}{more} "
            "— not clear, not reached"
        )
    return body


#: ``get``'s view roster, grouped by family — the ``next=`` hint on an
#: unknown ``view=``. Every dispatched view appears exactly once; the
#: families keep the ~45 names scannable (gr514236: the old one-line
#: ~50-view wall named everything and was findable in nothing).
_VIEW_FAMILIES: tuple[tuple[str, str], ...] = (
    (
        "shape",
        "tree block ports connects topology chain datums pockets surface_deviation",
    ),
    (
        "records",
        "completion completion_digest report catalogue measures contracts "
        "provenance revisions branches diff interview freedom ops links "
        "export cut trace parameterize joints",
    ),
    (
        "checks",
        "validate drc clearance sites sweep stations pick stability "
        "assembly_check mechanics kinematics surface flow fret fit "
        "suggest_checks",
    ),
    ("build", "bom order fasten print fab ray rays inspect literature"),
)

#: Every view name in :data:`_VIEW_FAMILIES` — difflib's candidate list
#: for the nearest-match suggestion.
_VIEWS_ALL = sorted({v for _fam, names in _VIEW_FAMILIES for v in names.split()})

#: Words a caller reaches for when they want the connects/joints table
#: under a near-miss spelling — these get a pointed answer naming the
#: real view instead of the roster. ('joints' IS a real view — the
#: joint vocabulary, gr518167.)
_CONNECT_LIKE_VIEWS = frozenset({"connect", "joint"})


def _unknown_view_next(v: str) -> str:
    """The ``next=`` for an unrecognized ``view=`` (gr514236). Connects
    and joints get a pointed answer naming where they actually render.
    Anything else gets the closest real view name plus
    :data:`_VIEW_FAMILIES` — every view, one line per family, instead of
    the old ~50-view single-line wall."""
    if v in _CONNECT_LIKE_VIEWS:
        return (
            "view='connects' is the whole-design connects/joints table; "
            "per-port peers also show in view='ports' (the 'peer' column) "
            'and per-block in view=\'block\' "block": "<block>"; '
            "view='clearance' with no args is the all-pairs CONNECTS digest"
        )
    nearest = get_close_matches(v, _VIEWS_ALL, n=1, cutoff=0.0)
    roster = "\n".join(
        f"{fam}: " + " ".join(f"view={n!r}" for n in names.split())
        for fam, names in _VIEW_FAMILIES
    )
    if nearest:
        return f"did you mean view={nearest[0]!r}?\n{roster}"
    return roster
