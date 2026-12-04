"""StructureHandler end-to-end against a live store (increment 2).

Exercises the DB round-trip: author via put, read the TOC, probe an atom /
neighbourhood / bonds / the validator, apply an op via edit, and soft-delete.
Uses the same ``store`` fixture every DB-backed handler test uses (auto
``pytest.mark.db``).
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.structure import StructureHandler, guard_energy_comparable
from precis.store import Store
from tests._timing import budget

_PD = json.dumps(
    {
        "cell": {"a": 10.0, "b": 10.0, "c": 10.0, "pbc": [True, True, False]},
        "ops": [
            {"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]},
            {"op": "add_atom", "element": "Pd", "frac": [0.26, 0.0, 0.0]},
            {"op": "add_bond", "i": "aPd1", "j": "aPd2", "order": 1},
        ],
    }
)

# gripe 285774: an all-organic, non-periodic, formally-neutral molecule —
# the case ``route_ml_model`` should default toward the organic MLIP.
# Realistic bond lengths (C-H ~1.09 Å, C-O ~1.43 Å as fractional offsets in
# this 20 Å cell) so the pre-dispatch validator's overlap/valence gate
# doesn't trip before the routing choice is ever reached.
_ORGANIC_MOLECULE = json.dumps(
    {
        "cell": {"a": 20.0, "b": 20.0, "c": 20.0, "pbc": [False, False, False]},
        "ops": [
            {"op": "add_atom", "element": "C", "frac": [0.5, 0.5, 0.5]},
            {"op": "add_atom", "element": "H", "frac": [0.5545, 0.5, 0.5]},
            {"op": "add_atom", "element": "O", "frac": [0.5, 0.5715, 0.5]},
        ],
    }
)


@pytest.fixture
def structure(store):
    return StructureHandler(hub=Hub(store=store))


@pytest.fixture
def no_local_mlip(monkeypatch):
    """Force the ML relax backend absent so an ``ml`` rung takes the
    dispatch-to-GPU-node path deterministically. The gate container
    installs ``[dft-ml]`` (Dockerfile ``uv sync --all-extras``), so without
    this the handler would relax inline instead of minting a struct_relax job —
    which is only correct on a host that *has* the backend, not the data hosts
    these dispatch tests model."""
    import importlib

    # NB: the ``precis.structure`` package re-exports the ``relax`` *function*,
    # shadowing the submodule name — reach the module via importlib.
    relax_mod = importlib.import_module("precis.structure.relax")

    def _no_mlip(model, **_kw):
        raise relax_mod.RelaxUnsupported("no MLIP backend (test)")

    monkeypatch.setattr(relax_mod, "_ml_calculator", _no_mlip)
    monkeypatch.setattr(relax_mod, "_check_ml_backend", _no_mlip)


def test_put_creates_lists_and_round_trips(structure):
    resp = structure.put(id="pd_pair", text=_PD)
    assert "created" in resp.body
    assert "Pd2" in resp.body and "Pd1" in resp.body and "pbc[TTF]" in resp.body
    # listing shows it
    assert "pd_pair" in structure.get().body
    # TOC reloads from the DB
    toc = structure.get(id="pd_pair")
    assert "Pd2" in toc.body and "1 bonds" in toc.body


def test_slab_op_refusal_carries_a_working_example_as_next(structure):
    """gr547306: a quest proposal's slab op missing ``size`` came back as
    'missing element/size' with only a generic skill pointer. The refusal
    now names the field and leads with a valid op, the skill pointer as
    ``next=``, and the example survives the quest's rejected-proposal note
    cap."""
    pytest.importorskip("ase")
    from precis.quest.compute import _reject_reason

    spec = {"ops": [{"op": "slab", "element": "Cu", "layers": 4}]}
    with pytest.raises(BadInput) as exc:
        structure.put(id="cu_no_size", text=json.dumps(spec))
    assert "'size' ([nx, ny, nz]; absent)" in exc.value.cause
    assert exc.value.cause.startswith('op error: valid form: {"op":"slab"')
    assert isinstance(exc.value.next, str)
    assert "precis-structure-slab-help" in exc.value.next
    assert '"size":[3,3,4]' in _reject_reason(exc.value)


def test_put_explicit_null_cell_means_absent_not_a_crash(structure):
    """gr681307: an LLM spec carrying ``"cell": null`` reached
    ``_build_cell(None)``, and the quest tick's rejection note surfaced the
    raw ``'NoneType' object has no attribute 'get'``. An explicit null reads
    as absent (the ops layer's convention), so a cell-establishing op still
    supplies the cell."""
    pytest.importorskip("ase.build")
    resp = structure.put(
        id="pd_slab_null_cell",
        text=json.dumps(
            {
                "cell": None,
                "ops": [{"op": "slab", "element": "Pd", "size": [2, 2, 3]}],
            }
        ),
    )
    assert "created" in resp.body
    assert "Pd12" in resp.body


def test_put_null_cell_without_a_cell_op_is_a_named_refusal(structure):
    """``"cell": null`` and no cell-establishing op → the ordinary
    needs-a-cell refusal, not a raw AttributeError."""
    with pytest.raises(BadInput, match="cell"):
        structure.put(id="no_cell", text=json.dumps({"cell": None, "ops": []}))


def test_put_non_object_cell_is_a_named_refusal(structure):
    """A ``cell`` that isn't an object (or null) names the field instead of
    crashing inside ``_build_cell``."""
    with pytest.raises(BadInput, match="cell"):
        structure.put(id="bad_cell", text=json.dumps({"cell": "fcc", "ops": []}))


def test_put_null_cell_fields_fall_back_to_defaults(structure):
    """``pbc``/angle ``null``s inside a cell object read as absent —
    ``_op_slab``'s explicit-null convention applied to the cell spec."""
    resp = structure.put(
        id="null_fields",
        text=json.dumps(
            {
                "cell": {
                    "a": 10.0,
                    "b": 10.0,
                    "c": 10.0,
                    "pbc": None,
                    "alpha": None,
                },
                "ops": [{"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]}],
            }
        ),
    )
    assert "created" in resp.body
    assert "pbc[TTT]" in resp.body


def test_put_non_numeric_cell_is_a_named_refusal(structure):
    """A non-number where a cell field wants a number is a BadInput naming
    the field, not a raw TypeError."""
    with pytest.raises(BadInput, match="cell"):
        structure.put(
            id="nan_cell",
            text=json.dumps({"cell": {"a": "big", "b": 10.0, "c": 10.0}, "ops": []}),
        )


def test_put_non_list_ops_is_a_named_refusal(structure):
    """``ops`` as an object (one op not wrapped in a list) is a named
    refusal, not a dict-keys iteration that errors on its first key."""
    with pytest.raises(BadInput, match="ops"):
        structure.put(
            id="dict_ops",
            text=json.dumps(
                {
                    "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
                    "ops": {"op": "slab", "element": "Pd"},
                }
            ),
        )


def test_derive_null_op_entry_is_a_named_refusal(structure):
    """``derive_from`` with a ``null`` ops entry used to hit ``o.get('op')``
    on None in the relax pre-check — gr681307's second ``'NoneType' …
    'get'`` crash site. It now falls through to the malformed-op refusal."""
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput, match="op"):
        structure.put(
            id="pd_pair_child",
            args={"derive_from": "pd_pair", "ops": [None]},
        )


def test_atom_and_neighborhood_and_bonds_probes(structure):
    structure.put(id="pd_pair", text=_PD)
    atom = structure.get(id="pd_pair", view="atom", args={"atom": "aPd1"})
    assert "Pd2" in atom.body and "2.6" in atom.body
    nb = structure.get(
        id="pd_pair", view="neighborhood", args={"center": "Pd1", "radius": 3.0}
    )
    assert "Pd2" in nb.body
    bonds = structure.get(id="pd_pair", view="bonds")
    assert "Pd1" in bonds.body and "Pd2" in bonds.body


# gr830784: a rejected-or-never-relaxed template — atoms and a cell but no
# declared bonds and no relax ever run — stores zero ``struct_bonds`` rows.
# The O·Si·C motif mirrors the quest's case (an over-valent O whose third
# neighbour is the carbon a vacancy fix targets): O–C 1.43 Å and O–Si 1.8 Å
# sit inside the 1.2× covalent-sum cutoffs; C–Si (2.30 Å) and Si–Si
# (3.6 Å) do not.
_NO_BONDS_SIO = json.dumps(
    {
        "cell": {"a": 20.0, "b": 20.0, "c": 20.0, "pbc": [False, False, False]},
        "ops": [
            {"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]},
            {"op": "add_atom", "element": "C", "frac": [0.5715, 0.5, 0.5]},
            {"op": "add_atom", "element": "Si", "frac": [0.5, 0.59, 0.5]},
            {"op": "add_atom", "element": "Si", "frac": [0.5, 0.41, 0.5]},
        ],
    }
)


def test_bonds_view_exposes_inferred_adjacency_for_never_relaxed(structure):
    """gr830784: ``view='bonds'`` and the TOC bond count fell back to
    geometry-inferred bonds (``provenance='inferred'``) when the stored
    graph is empty — the same rule the web routes already applied."""
    structure.put(id="sio_tmpl", text=_NO_BONDS_SIO)
    bonds = structure.get(id="sio_tmpl", view="bonds")
    assert "# 3 bonds (inferred from geometry" in bonds.body
    assert "inferred" in bonds.body
    for name in ("O1", "C2", "Si3", "Si4"):
        assert name in bonds.body
    toc = structure.get(id="sio_tmpl")
    assert "3 bonds (inferred — no stored bond graph)" in toc.body
    # The stored-graph gates are untouched: validate still reports the
    # over-valent O (coordination is distance-computed, declared-bond rules
    # skip inferred edges) and the design saved no inferred rows.
    val = structure.get(id="sio_tmpl", view="validate")
    assert "over_valence" in val.body


def test_bond_graph_nav_views_use_inferred_adjacency(structure):
    """gr830784 remainder: fragments/path/bonds_in_sphere read the inferred
    graph for a stored-graph-empty design, not an empty one."""
    structure.put(id="sio_tmpl", text=_NO_BONDS_SIO)
    frag = structure.get(id="sio_tmpl", view="fragments")
    assert "1 fragment(s)" in frag.body and "C1O1Si2" in frag.body
    path = structure.get(id="sio_tmpl", view="path", args={"a": "Si3", "b": "C2"})
    assert "2 bonds" in path.body and "O1" in path.body
    sphere = structure.get(
        id="sio_tmpl",
        view="bonds_in_sphere",
        args={"center": [10.0, 10.0, 10.0], "radius": 2.0},
    )
    assert "# 3 bonds" in sphere.body
    assert "C2" in sphere.body and "Si3" in sphere.body and "Si4" in sphere.body


def test_edit_applies_ops_and_persists(structure):
    structure.put(id="pd_pair", text=_PD)
    resp = structure.edit(
        id="pd_pair",
        ops=[{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}],
    )
    assert "edited" in resp.body and "O3" in resp.body
    # persisted: a fresh TOC shows the O
    assert "O1" in structure.get(id="pd_pair").body


def test_externally_stamped_meta_survives_an_edit(structure, store):
    # gr: structure_save's update path used to wholesale-replace refs.meta,
    # silently erasing anything a quest harvest pass stamped (barrier, span,
    # quest_harvested_upto, ...) the next time the design is edited.
    structure.put(id="pd_pair", text=_PD)
    ref = store.get_ref(kind="structure", id="pd_pair")
    store.stamp_ref_meta(ref.id, {"barrier": 0.9, "quest_harvested_upto": 3})
    structure.edit(
        id="pd_pair",
        ops=[{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}],
    )
    meta = store.get_ref(kind="structure", id="pd_pair").meta or {}
    assert meta.get("barrier") == 0.9
    assert meta.get("quest_harvested_upto") == 3
    # structure_save's own fields still refresh normally
    assert meta.get("version", 0) >= 1


def test_set_element_stamps_live_composition_not_label_hi(structure, store):
    # gr345340: label_hi is label-minting bookkeeping keyed by the (stable)
    # label prefix, so a doped slab kept reading as clean Pd there. The
    # live-element rollup lives in meta.composition; label_hi stays as-is so
    # a later vacancy + add_atom can never reissue aPd1.
    structure.put(id="pd_pair", text=_PD)
    before = store.get_ref(kind="structure", id="pd_pair").meta or {}
    assert before.get("composition") == {"Pd": 2}
    structure.edit(
        id="pd_pair",
        ops=[{"op": "set_element", "atom": "aPd1", "element": "Ag"}],
    )
    meta = store.get_ref(kind="structure", id="pd_pair").meta or {}
    assert meta.get("composition") == {"Pd": 1, "Ag": 1}
    assert meta.get("label_hi") == {"Pd": 2}


def test_validate_view_flags_overlap(structure):
    bad = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "H", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "H", "frac": [0.03, 0.0, 0.0]},
            ],
        }
    )
    structure.put(id="clash", text=bad)
    findings = structure.get(id="clash", view="validate")
    assert "atom_overlap" in findings.body


def test_validate_view_flags_too_long_bond(structure):
    bad = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "O", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "H", "frac": [0.4, 0.0, 0.0]},  # 4 Å
                {"op": "add_bond", "i": "aO1", "j": "aH1", "order": 1},
            ],
        }
    )
    structure.put(id="longbond_view", text=bad)
    findings = structure.get(id="longbond_view", view="validate")
    assert "bond_too_long" in findings.body and "O1,H2" in findings.body


def test_legacy_dopants_keep_atom_numbers_across_clone_and_vacancy(
    structure: StructureHandler, store: Store
) -> None:
    structure.put(
        id="legacy-dopants",
        text=json.dumps(
            {
                "cell": {"a": 10, "b": 10, "c": 10},
                "ops": [
                    {
                        "op": "add_atom",
                        "element": "Al",
                        "label": "aB1",
                        "frac": [0, 0, 0],
                    },
                    {
                        "op": "add_atom",
                        "element": "P",
                        "label": "aN1",
                        "frac": [0.1, 0, 0],
                    },
                ],
            }
        ),
    )
    parent = store.get_ref(kind="structure", id="legacy-dopants")
    assert parent is not None
    with store.tx() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta - 'atom_numbers' WHERE ref_id = %s",
            (parent.id,),
        )
    findings = structure.get(id="legacy-dopants", view="validate").body
    assert "Al1,P2" in findings and "aB1" not in findings and "aN1" not in findings
    assert "1.542" in findings
    structure.derive(
        id="legacy-dopants",
        to="ga-dopants",
        ops=[{"op": "set_element", "atom": f"st{parent.id}#1", "element": "Ga"}],
    )
    child = store.get_ref(kind="structure", id="ga-dopants")
    assert child is not None
    atoms = structure.get(id="ga-dopants", view="atoms").body
    assert "Ga1" in atoms and f"st{child.id}#1" in atoms and "Al1" not in atoms
    structure.edit(
        id="ga-dopants",
        ops=[
            {"op": "vacancy", "atoms": ["Ga1", 2]},
            {"op": "add_atom", "element": "C", "frac": [0, 0, 0]},
        ],
    )
    scene, _ = store.structure_load(child.id)
    assert scene.atom_name(next(iter(scene.atoms))) == "C3"


def test_bad_payload_and_missing_atom_raise(structure):
    with pytest.raises(BadInput):
        structure.put(id="nope", text="{not json")
    with pytest.raises(BadInput):
        structure.put(id="nocell", text=json.dumps({"ops": []}))
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(NotFound):
        structure.get(id="pd_pair", view="atom", args={"atom": "aXx9"})


def test_error_hints_carry_a_real_next(structure):
    """gr494831 M3: a refusal names the fix. A representative raise per
    surface asserts the hint is a copy-pasteable call (next=) or the
    closed vocabulary (options=), not prose."""
    with pytest.raises(BadInput) as excinfo:
        structure.put(id="nope", text="{not json")
    assert 'create {"path": "structure/put"' in str(excinfo.value.next)

    with pytest.raises(BadInput) as excinfo:
        structure.edit()
    assert 'get {"path": "structure/get"}' in str(excinfo.value.next)

    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput) as excinfo:
        structure.edit(id="pd_pair", ops=[{"element": "O"}])
    assert "add_atom" in str(excinfo.value.next)

    with pytest.raises(NotFound) as not_found:
        structure.get(id="pd_pair", view="atom", args={"atom": "aXx9"})
    assert '"view": "atoms"' in str(not_found.value.next)

    with pytest.raises(BadInput) as excinfo:
        structure.get(id="pd_pair", view="line")
    assert "direction" in str(excinfo.value.next)

    with pytest.raises(BadInput) as excinfo:
        structure.edit(id="pd_pair", ops=[{"op": "relax", "cell": "bogus"}])
    assert excinfo.value.options == ["inplane", "full"]


def test_delete_retires(structure):
    structure.put(id="pd_pair", text=_PD)
    out = structure.delete(id="pd_pair")
    assert "retired" in out.body
    # gone from the listing
    assert "pd_pair" not in structure.get().body


def test_search_finds_by_description(structure):
    spec = json.loads(_PD)
    spec["description"] = "a palladium dimer for adsorption screening"
    structure.put(id="pd_pair", text=json.dumps(spec))
    resp = structure.search(q="adsorption screening", mode="lexical")
    assert "pd_pair" in resp.body
    # search_hits feeds the cross-kind merge
    hits = structure.search_hits(q="adsorption screening", mode="lexical")
    assert hits and hits[0].kind == "structure" and hits[0].slug == "pd_pair"


def test_search_requires_q(structure):
    with pytest.raises(BadInput):
        structure.search()


def test_export_views(structure):
    from precis.errors import Unsupported
    from precis.structure import export

    structure.put(id="pd_pair", text=_PD)
    poscar = structure.get(id="pd_pair", view="poscar")
    assert "Direct" in poscar.body and "Pd2" in poscar.body
    xyz = structure.get(id="pd_pair", view="extxyz")
    assert "Lattice=" in xyz.body and "aPd1" in xyz.body and 'pbc="T T F"' in xyz.body
    # CIF is ASE-gated
    if export.ase_available():
        assert "data_" in structure.get(id="pd_pair", view="cif").body.lower()
    else:
        with pytest.raises(Unsupported):
            structure.get(id="pd_pair", view="cif")


def test_relax_clean_via_edit(structure):
    structure.put(id="pd_pair", text=_PD)  # Pd-Pd at 2.6 Å (< covalent 2.78)
    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "clean"}])
    assert "relax[clean]" in resp.body and "converged" in resp.body
    # the relax summary persists on the design and shows on a fresh TOC
    assert "relax[clean]" in structure.get(id="pd_pair").body


def test_relax_ml_rung_dispatches_without_a_todo(structure, no_local_mlip):
    """An energy rung with no local backend is *derived compute*:
    it dispatches a struct_relax job parented on the structure itself — no
    todo required — instead of raising. (Pre-0044 this rung raised Unsupported
    demanding a parent todo.)"""
    structure.put(id="pd_pair", text=_PD)
    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "dispatched" in resp.body and '"view": "runs"' in resp.body


def test_relax_dispatch_pins_to_env_dft_node(
    structure, store, no_local_mlip, monkeypatch
):
    """With no MLIP group rendered, the mint pins ``target_node`` to
    PRECIS_DFT_NODE verbatim — the value deploy renders from topology
    (precis_capabilities.dft), never a node literal baked into code (the
    2026-08-29 spruce retirement made that a 4-day silent wedge)."""
    monkeypatch.setenv("PRECIS_DFT_NODE", "dft-twin")
    for env in ("PRECIS_MLIP_NODES", "PRECIS_AUTOCATPATH_ROUTE_NODE"):
        monkeypatch.delenv(env, raising=False)
    structure.put(id="pd_pair", text=_PD)
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    jobs = _child_jobs2(store, ref.id)
    assert jobs, "relax dispatch minted no job"
    assert jobs[-1]["params"]["target_node"] == "dft-twin"


def test_relax_dispatch_spreads_an_ml_rung_over_the_mlip_group(
    structure, store, no_local_mlip, monkeypatch
):
    """An ``ml`` rung relaxes in-process on the claiming worker (gr346449), so
    it is not tied to the DFT node's image/GPU/NFS — the mint pins it into the
    compute group instead."""
    monkeypatch.setenv("PRECIS_DFT_NODE", "dft-twin")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta")
    structure.put(id="pd_pair", text=_PD)
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    jobs = _child_jobs2(store, ref.id)
    assert jobs, "relax dispatch minted no job"
    assert jobs[-1]["params"]["target_node"] in {"alpha", "beta"}


def test_relax_dispatch_refuses_without_dft_node(structure, no_local_mlip, monkeypatch):
    """Unset PRECIS_DFT_NODE refuses the mint loudly instead of pinning a
    ghost node the job would wait on forever."""
    from precis.errors import Internal

    monkeypatch.delenv("PRECIS_DFT_NODE", raising=False)
    for env in ("PRECIS_MLIP_NODES", "PRECIS_AUTOCATPATH_ROUTE_NODE"):
        monkeypatch.delenv(env, raising=False)
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(Internal, match="PRECIS_DFT_NODE"):
        structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])


# ── rung 'xtb' is dispatch-only from the request path (gripe 496562) ───────

#: The budget an xtb relax must answer inside — the gripe's calls blocked
#: 300 s+ inline; the assert leaves headroom for the local clean pre-relax
#: and the DB writes without ever paying GFN2's per-step SCF.
_XTB_REQUEST_BUDGET_S = 20.0


@pytest.fixture
def no_inline_xtb(monkeypatch):
    """Tripwire proving rung 'xtb' never computes in the request path:
    building the tblite calculator raises, so any inline attempt fails the
    test loudly instead of spending real SCF time."""
    import importlib

    relax_mod = importlib.import_module("precis.structure.relax")

    def _no_xtb(**_kw):
        raise AssertionError("xtb calculator built in the request path")

    monkeypatch.setattr(relax_mod, "_xtb_calculator", _no_xtb)


def test_relax_xtb_dispatches_a_job_never_inline(
    structure, store, no_inline_xtb, monkeypatch
):
    """With tblite importable or not, an ``xtb`` relax mints a queued
    struct_relax job and returns its id inside the budget — GFN2 never runs
    inside the MCP call (gr496562's three hung hexfold relaxes)."""
    import time

    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta")
    structure.put(id="pd_pair", text=_PD)
    t0 = time.monotonic()
    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "xtb"}])
    assert time.monotonic() - t0 < budget(_XTB_REQUEST_BUDGET_S)
    assert "dispatched" in resp.body and "job id=" in resp.body
    assert "STATUS:queued" in resp.body
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    jobs = _child_jobs2(store, ref.id)
    assert len(jobs) == 1, "xtb relax minted no job"
    params = jobs[0]["params"]
    assert params["fidelity"] == "xtb" and params["model"] == "gfn2-xtb"
    assert params["target_node"] in {"alpha", "beta"}


def test_relax_xtb_defers_slow_preflight_and_writes_no_revision(
    structure, store, no_inline_xtb, monkeypatch
):
    """gr524236: every slow phase belongs to the queued job, not edit()."""
    import importlib
    import time

    from precis.structure import probe

    handler = importlib.import_module("precis.handlers.structure")
    preflight = importlib.import_module("precis.structure.preflight")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="organic", text=_ORGANIC_MOLECULE)
    ref = store.get_ref(kind="structure", id="organic")
    version = store.structure_version(ref.id)
    before, _ = store.structure_load(ref.id)

    calls = []

    def slow_phase(*_args, **_kwargs):
        calls.append("slow")
        time.sleep(5)
        pytest.fail("request entered a deferred preflight/save phase")

    monkeypatch.setenv("PRECIS_STRUCTURE_PREFLIGHT", "1")
    monkeypatch.setattr(handler, "_preflight_relax", slow_phase)
    monkeypatch.setattr(preflight, "_settle", slow_phase)
    monkeypatch.setattr(probe, "pi_crosscheck", slow_phase)
    monkeypatch.setattr(handler, "_relax_cache_address", slow_phase)
    t0 = time.monotonic()
    response = structure.edit(id="organic", ops=[{"op": "relax", "fidelity": "xtb"}])
    assert time.monotonic() - t0 < budget(1.0)
    assert "job id=" in response.body
    assert calls == []
    assert store.structure_version(ref.id) == version
    runs = store.structure_runs(ref.id)
    assert len(runs) == 1
    assert runs[0]["fidelity"] == "clean" and runs[0]["status"] == "queued"
    assert not runs[0]["converged"] and runs[0]["n_steps"] == 0
    after, _ = store.structure_load(ref.id)
    for label, atom in before.atoms.items():
        np.testing.assert_array_equal(after.atoms[label].frac, atom.frac)
    with store.pool.connection() as conn:
        revisions = conn.execute(
            "SELECT COUNT(*) FROM design_revisions WHERE ref_id = %s", (ref.id,)
        ).fetchone()
    assert revisions[0] == 1


def test_relax_dispatch_records_one_honest_pending_run_on_resubmission(
    structure, store, monkeypatch
):
    """The immediate clean row announces queued work without claiming compute."""
    import importlib

    handler = importlib.import_module("precis.handlers.structure")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="pending_relax", text=_ORGANIC_MOLECULE)
    ref = store.get_ref(kind="structure", id="pending_relax")
    version = store.structure_version(ref.id)

    def no_preflight(*args, **kwargs):
        pytest.fail("dispatch must only announce preflight, not execute it")

    monkeypatch.setattr(handler, "_preflight_relax", no_preflight)
    first = structure.edit(id="pending_relax", ops=[{"op": "relax", "fidelity": "xtb"}])
    repeated = structure.edit(
        id="pending_relax", ops=[{"op": "relax", "fidelity": "xtb"}]
    )
    assert first.ref_id is not None and repeated.ref_id == first.ref_id
    assert len(_child_jobs2(store, ref.id)) == 1
    runs = store.structure_runs(ref.id)
    assert len(runs) == 1
    pending = runs[0]
    assert pending["fidelity"] == "clean" and pending["status"] == "queued"
    assert pending["on_version"] == version
    assert not pending["converged"]
    assert pending["n_steps"] == 0 and pending["max_disp"] == 0
    assert pending["energy"] is None and pending["max_force"] is None
    assert pending["forces"] is None
    last = store.get_ref(kind="structure", id=ref.id).meta["last_relax"]
    assert last["rung"] == "clean" and last["status"] == "queued"
    assert not last["converged"] and last["n_steps"] == 0
    assert last.get("energy") is None and last.get("max_force") is None
    assert store.structure_version(ref.id) == version


def test_relax_xtb_refuses_fast_without_a_compute_node(
    structure, no_inline_xtb, monkeypatch
):
    """No compute host configured ⇒ the xtb rung refuses inside the budget
    with a next=, instead of running inline or pinning a ghost node."""
    import time

    from precis.errors import Internal

    for env in (
        "PRECIS_DFT_NODE",
        "PRECIS_MLIP_NODES",
        "PRECIS_AUTOCATPATH_ROUTE_NODE",
    ):
        monkeypatch.delenv(env, raising=False)
    structure.put(id="pd_pair", text=_PD)
    t0 = time.monotonic()
    with pytest.raises(Internal, match="PRECIS_DFT_NODE") as excinfo:
        structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "xtb"}])
    assert time.monotonic() - t0 < budget(_XTB_REQUEST_BUDGET_S)
    assert excinfo.value.next and "'clean'" in str(excinfo.value.next)


def test_relax_xtb_validator_refusal_is_fast_and_mints_no_job(
    structure, store, no_inline_xtb
):
    """A dirty block fails the pre-dispatch validator promptly — BadInput
    with a next=, no job row — before any staging happens."""
    import time

    bad = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "H", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "H", "frac": [0.03, 0.0, 0.0]},
            ],
        }
    )
    structure.put(id="clash_xtb", text=bad)
    ref = structure.store.get_ref(kind="structure", id="clash_xtb")
    t0 = time.monotonic()
    with pytest.raises(BadInput) as excinfo:
        structure.edit(id="clash_xtb", ops=[{"op": "relax", "fidelity": "xtb"}])
    assert time.monotonic() - t0 < budget(_XTB_REQUEST_BUDGET_S)
    assert "aH1" in str(excinfo.value) and "'clean'" in str(excinfo.value.next)
    assert _child_jobs2(store, ref.id) == []


# ── pre-flight gate ahead of cloud dispatch (gripe 51393) ──────────────────


def _child_jobs2(store, parent_id: int) -> list:
    """Local twin of the module-level ``_child_jobs`` helper defined further
    down this file — kept name-distinct so these tests can sit next to the
    dispatch test they extend without a forward reference."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT meta FROM refs WHERE parent_id = %s AND kind = 'job' "
            "AND retired_at IS NULL ORDER BY ref_id",
            (parent_id,),
        ).fetchall()
    return [r[0] for r in rows]


def test_dispatch_rejects_clashing_pair_and_mints_no_job(
    structure, store, no_local_mlip
):
    """The hard-reject gate (gripe 51393) runs before anything is staged for
    the GPU node: a sub-covalent clash raises BadInput naming the atom pair,
    and no struct_relax job is created."""
    bad = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "H", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "H", "frac": [0.03, 0.0, 0.0]},
            ],
        }
    )
    structure.put(id="clash", text=bad)
    ref = structure.store.get_ref(kind="structure", id="clash")
    with pytest.raises(BadInput) as exc:
        structure.edit(id="clash", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "aH1" in str(exc.value) and "aH2" in str(exc.value)
    assert _child_jobs2(store, ref.id) == []


def test_dispatch_rejects_over_valent_atom_and_mints_no_job(
    structure, store, no_local_mlip
):
    ops: list[dict] = [{"op": "add_atom", "element": "C", "frac": [0.5, 0.5, 0.5]}]
    for dx, dy, dz in [
        (0.09, 0, 0),
        (-0.09, 0, 0),
        (0, 0.09, 0),
        (0, -0.09, 0),
        (0, 0, 0.09),
    ]:
        ops.append(
            {"op": "add_atom", "element": "H", "frac": [0.5 + dx, 0.5 + dy, 0.5 + dz]}
        )
    structure.put(
        id="overval",
        text=json.dumps({"cell": {"a": 10.0, "b": 10.0, "c": 10.0}, "ops": ops}),
    )
    ref = structure.store.get_ref(kind="structure", id="overval")
    with pytest.raises(BadInput) as exc:
        structure.edit(id="overval", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "aC1" in str(exc.value)
    assert _child_jobs2(store, ref.id) == []


def test_dispatch_rejects_absurd_bond_length_and_mints_no_job(
    structure, store, no_local_mlip
):
    spec = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "O", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "H", "frac": [0.4, 0.0, 0.0]},  # 4 Å
                {"op": "add_bond", "i": "aO1", "j": "aH1", "order": 1},
            ],
        }
    )
    structure.put(id="longbond", text=spec)
    ref = structure.store.get_ref(kind="structure", id="longbond")
    with pytest.raises(BadInput) as exc:
        structure.edit(id="longbond", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "aO1" in str(exc.value) and "aH1" in str(exc.value)
    assert _child_jobs2(store, ref.id) == []


def test_dispatch_still_succeeds_for_physical_geometry(structure, store, no_local_mlip):
    """The gate only blocks impossible geometry — an ordinary, physically
    fine design still dispatches exactly as before (no regression)."""
    structure.put(id="pd_pair_ok", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_ok")
    resp = structure.edit(id="pd_pair_ok", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "dispatched" in resp.body
    assert len(_child_jobs2(store, ref.id)) == 1


def test_dispatch_preflight_cleans_geometry_before_staging(
    structure, store, no_local_mlip
):
    """The worker repairs a mild clash before staging, after edit returns."""
    from precis.structure import export, probe

    structure.put(id="pd_pair_dirty", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_dirty")
    version = store.structure_version(ref.id)
    structure.edit(id="pd_pair_dirty", ops=[{"op": "relax", "fidelity": "ml"}])

    assert store.structure_version(ref.id) == version
    pending = store.structure_runs(ref.id)
    assert len(pending) == 1 and pending[0]["status"] == "queued"
    jobs = _child_jobs2(store, ref.id)
    assert len(jobs) == 1
    prepared = structure.prepare_relax_job(jobs[0]["params"])

    # write-back: the design itself moved off the as-authored 2.6 Å.
    scene, _ = structure.store.structure_load(ref.id)
    assert probe.distance(scene, "aPd1", "aPd2") > 2.65

    # the staged POSCAR is exported from that same cleaned scene, not the
    # pre-preflight geometry.
    assert prepared["poscar"] == export.to_poscar(scene)

    # a run recorded the pre-relax (write-back parity with an ordinary
    # local 'clean' relax — the run-cube isn't silently skipped).
    runs = structure.store.structure_runs(ref.id)
    assert len(runs) == 1 and runs[0]["id"] == pending[0]["id"]
    assert runs[0]["fidelity"] == "clean" and runs[0]["status"] == "succeeded"
    assert runs[0]["n_steps"] > 0


def test_dispatch_cache_hit_after_preflight_is_resolved_by_worker(
    structure, store, no_local_mlip
):
    """Preflight cache lookup remains zero-compute, but happens in the job."""
    from precis.structure import cache as relax_cache
    from precis.structure import relax as run_relax

    structure.put(id="pd_pair_cached", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_cached")

    # What the preflight 'clean' pre-relax will produce: relax a copy of the
    # same as-authored geometry the same way _preflight_relax does.
    cleaned_scene, _ = structure.store.structure_load(ref.id)
    run_relax(cleaned_scene, fidelity="clean", steps=200)

    order = relax_cache.canonical_order(cleaned_scene)
    key = relax_cache.run_cache_key(
        cleaned_scene, fidelity="ml", model="mace_mp", params={"steps": 200}
    )
    sha = relax_cache.structure_sha(cleaned_scene)
    structure.store.structure_record_run(
        ref.id,
        fidelity="ml",
        on_version=structure.store.structure_version(ref.id),
        converged=True,
        n_steps=9,
        max_disp=0.01,
        energy=-5.55,
        max_force=0.02,
        model="mace_mp",
        curve=[0.3, 0.05, 0.01],
        cache_key=key,
        structure_sha=sha,
        final_geometry=relax_cache.serialize_geometry(cleaned_scene, order),
    )

    resp = structure.edit(id="pd_pair_cached", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "dispatched" in resp.body
    jobs = _child_jobs2(store, ref.id)
    assert len(jobs) == 1
    prepared = structure.prepare_relax_job(jobs[0]["params"])
    assert prepared["cached_run_id"]
    runs = store.structure_runs(ref.id)
    assert runs[0]["fidelity"] == "ml" and runs[0]["converged"]


def test_preflight_repair_with_more_validator_errors_is_not_committed(
    structure, store, monkeypatch
):
    """A failed repair cannot replace the input or claim its forces (gr524236)."""
    import importlib

    from precis.structure import RelaxResult, export, validate

    handler = importlib.import_module("precis.handlers.structure")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="repair_regression", text=_PD)
    ref = store.get_ref(kind="structure", id="repair_regression")
    before, _ = store.structure_load(ref.id)
    version = store.structure_version(ref.id)
    assert validate(before) == []
    structure.edit(id="repair_regression", ops=[{"op": "relax", "fidelity": "xtb"}])

    def broken_repair(scene, **kwargs):
        assert kwargs["fidelity"] == "clean"
        scene.atoms["aPd2"].frac = scene.atoms["aPd1"].frac.copy()
        assert validate(scene)
        return RelaxResult(
            rung="clean",
            converged=True,
            n_steps=1,
            max_disp=2.6,
            forces={"aPd1": [7.0, 0.0, 0.0], "aPd2": [-7.0, 0.0, 0.0]},
        )

    monkeypatch.setattr(handler, "run_relax", broken_repair)
    prepared = structure.prepare_relax_job(_child_jobs2(store, ref.id)[0]["params"])
    assert prepared["poscar"] == export.to_poscar(before)
    assert "validator errors increased" in prepared["preflight_warning"]
    assert store.structure_version(ref.id) == version
    after, _ = store.structure_load(ref.id)
    assert export.to_poscar(after) == export.to_poscar(before)
    runs = store.structure_runs(ref.id)
    assert len(runs) == 1 and runs[0]["fidelity"] == "clean"
    assert not runs[0]["converged"]
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT params, forces FROM struct_runs WHERE ref_id = %s", (ref.id,)
        ).fetchone()
    assert "validator errors increased" in row[0]["warning"]
    assert not row[1]


def test_relax_job_preparation_refuses_stale_design_version(
    structure, store, monkeypatch
):
    """A queued snapshot must not overwrite an edit made while it waited."""
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="stale_relax", text=_PD)
    ref = store.get_ref(kind="structure", id="stale_relax")
    structure.edit(id="stale_relax", ops=[{"op": "relax", "fidelity": "xtb"}])
    params = _child_jobs2(store, ref.id)[0]["params"]
    structure.edit(
        id="stale_relax",
        ops=[{"op": "add_atom", "element": "H", "frac": [0.5, 0.5, 0.5]}],
    )
    version = store.structure_version(ref.id)
    with pytest.raises(BadInput):
        structure.prepare_relax_job(params)
    assert store.structure_version(ref.id) == version
    runs = store.structure_runs(ref.id)
    assert len(runs) == 1 and runs[0]["status"] == "queued"
    assert not runs[0]["converged"] and runs[0]["n_steps"] == 0


def test_nav_views_line_fragments_pov(structure):
    structure.put(id="pd_pair", text=_PD)  # aPd1 at 0,0,0 ; aPd2 at 0.26,0,0 ; bonded
    # a ray down the x axis through both atoms
    line = structure.get(
        id="pd_pair",
        view="line",
        args={"origin": [0, 0, 0], "direction": [1, 0, 0], "radius": 0.5},
    )
    assert "Pd1" in line.body and "Pd2" in line.body
    # one bonded fragment of size 2
    frags = structure.get(id="pd_pair", view="fragments")
    assert "1 fragment" in frags.body and "Pd2" in frags.body
    # embodiment readout
    pov = structure.get(id="pd_pair", view="pov", args={"support": "Pd1", "reach": 3.0})
    assert "i_am=atom" in pov.body and "Pd2" in pov.body


def test_diff_view_compares_two_designs(structure):
    structure.put(id="pd_pair", text=_PD)
    moved = json.loads(_PD)
    moved["ops"][1]["frac"] = [0.40, 0.0, 0.0]  # push aPd2 out
    structure.put(id="pd_moved", text=json.dumps(moved))
    d = structure.get(id="pd_moved", view="diff", args={"other": "pd_pair"})
    assert "RMSD" in d.body and "Pd2" in d.body


def test_clean_relax_records_a_run(structure):
    structure.put(id="pd_pair", text=_PD)
    # no runs before a relax
    assert "no compute runs yet" in structure.get(id="pd_pair", view="runs").body
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "clean"}])
    runs = structure.get(id="pd_pair", view="runs")
    assert "1 compute run" in runs.body and "clean" in runs.body
    # clean has no energy — it's undefined, shown as the em-dash, not 0
    assert "—" in runs.body


def test_clean_rung_is_never_cached(structure):
    # clean is instant + pure + energy-free: it records a run but stamps no
    # cache_key, so the cube never grows a clean cache entry.
    structure.put(id="pd_pair", text=_PD)
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "clean"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    with structure.store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM struct_runs "
            "WHERE ref_id = %s AND cache_key IS NOT NULL",
            (ref.id,),
        ).fetchone()[0]
    assert n == 0


# -- per-atom forces (gripe 161576) ------------------------------------------


def test_migration_0087_columns_exist(structure):
    """The tail migration applied cleanly — struct_runs carries the new
    nullable forces/charges columns (the harness auto-applies migrations at
    fixture setup; this just confirms the columns are queryable)."""
    with structure.store.pool.connection() as conn:
        row = conn.execute("SELECT forces, charges FROM struct_runs LIMIT 0").fetchone()
    assert row is None  # no rows yet — the point is the query didn't error


def test_declared_atom_charge_round_trips_through_the_store(structure):
    """gr285775: ``add_atom``'s ``charge`` persists on ``struct_atoms`` and
    survives a ``structure_load`` — the declared-formal-charge intent, not a
    run-derived partial charge."""
    payload = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {
                    "op": "add_atom",
                    "element": "N",
                    "frac": [0.5, 0.5, 0.5],
                    "charge": 1,
                },
                {"op": "add_atom", "element": "O", "frac": [0.6, 0.5, 0.5]},
            ],
        }
    )
    structure.put(id="charged_n", text=payload)
    ref = structure.store.get_ref(kind="structure", id="charged_n")
    scene, _ = structure.store.structure_load(ref.id)
    assert scene.atoms["aN1"].charge == 1
    assert scene.atoms["aO1"].charge == 0  # undeclared -> neutral default
    atom_view = structure.get(id="charged_n", view="atom", args={"atom": "aN1"})
    assert "charge=+1" in atom_view.body


def test_struct_atoms_row_without_an_explicit_charge_loads_as_zero(structure):
    """gr285775: a pre-migration row (inserted before ``charge`` existed as a
    concept the app writes) relies on the column's ``NOT NULL DEFAULT 0``
    backfill — simulate that by inserting directly via SQL, omitting
    ``charge``, and confirming ``structure_load`` reads it back as neutral."""
    structure.put(id="legacy_row", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="legacy_row")
    with structure.store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO struct_atoms "
            "(ref_id, label, element, fa, fb, fc, added_version) "
            "VALUES (%s, 'aPd99', 'Pd', 0.9, 0.9, 0.9, 1)",
            (ref.id,),
        )
    scene, _ = structure.store.structure_load(ref.id)
    assert scene.atoms["aPd99"].charge == 0


def test_emt_relax_records_per_atom_forces_shown_in_atom_view(structure):
    """A real 'emt' relax (ASE-EMT, no MACE needed) records a per-atom force
    array of the right length; view='atom' surfaces |F| for one atom, tagged
    'computed' (not 'approx')."""
    pytest.importorskip("ase")
    structure.put(id="pd_pair_emt", text=_PD)
    structure.edit(id="pd_pair_emt", ops=[{"op": "relax", "fidelity": "emt"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair_emt")
    runs = structure.store.structure_runs(ref.id)
    emt_run = next(r for r in runs if r["fidelity"] == "emt")
    assert emt_run["forces"] is not None
    vectors = emt_run["forces"]["vectors"]
    labels = emt_run["forces"]["labels"]
    assert len(vectors) == 2 and len(labels) == 2  # aPd1, aPd2
    assert set(labels) == {"aPd1", "aPd2"}  # label-paired (gripe 161576 FIX 1)
    assert emt_run["forces"]["approx"] is False
    assert emt_run["forces"]["source"] == "emt"

    atom_view = structure.get(id="pd_pair_emt", view="atom", args={"atom": "aPd1"})
    assert "|F| =" in atom_view.body
    assert "computed" in atom_view.body
    assert "Charges: —" in atom_view.body


def test_view_atom_run_arg_selects_a_specific_run(structure):
    """``run=<id>`` pins the atom-view force readout to one recorded run,
    not just the latest force-bearing one."""
    pytest.importorskip("ase")
    structure.put(id="pd_pair_runs", text=_PD)
    structure.edit(id="pd_pair_runs", ops=[{"op": "relax", "fidelity": "emt"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair_runs")
    first_run_id = structure.store.structure_runs(ref.id)[0]["id"]

    # a second op-free 'clean' relax records another run (a no-op geometry
    # repair, since emt already converged the pair) so there's a later run
    # to disambiguate against.
    structure.edit(id="pd_pair_runs", ops=[{"op": "relax", "fidelity": "clean"}])

    pinned = structure.get(
        id="pd_pair_runs",
        view="atom",
        args={"atom": "aPd1", "run": first_run_id},
    )
    assert f"[r{first_run_id}]" in pinned.body

    with pytest.raises(NotFound):
        structure.get(
            id="pd_pair_runs",
            view="atom",
            args={"atom": "aPd1", "run": 999999},
        )


def test_clean_relax_on_emt_supported_elements_surfaces_approx_force(structure):
    """A clean-only design on an EMT-supported element set (Pd) surfaces an
    approximate per-atom force, clearly labeled — never confused with a real
    emt/ml relax force."""
    pytest.importorskip("ase")
    structure.put(id="pd_pair_clean", text=_PD)
    structure.edit(id="pd_pair_clean", ops=[{"op": "relax", "fidelity": "clean"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair_clean")
    runs = structure.store.structure_runs(ref.id)
    clean_run = next(r for r in runs if r["fidelity"] == "clean")
    assert clean_run["forces"] is not None
    assert clean_run["forces"]["approx"] is True
    assert clean_run["forces"]["source"] == "emt"

    atom_view = structure.get(id="pd_pair_clean", view="atom", args={"atom": "aPd1"})
    assert "|F| =" in atom_view.body
    assert "approx" in atom_view.body


def test_clean_relax_outside_emt_coverage_surfaces_no_forces(structure):
    """An element set outside EMT's coverage never gets a fabricated force —
    the clean-run's forces column stays NULL, and view='atom' says so."""
    unsupported = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.0]},
                {"op": "add_atom", "element": "Fe", "frac": [0.2, 0.0, 0.0]},
            ],
        }
    )
    structure.put(id="fe_pair", text=unsupported)
    structure.edit(id="fe_pair", ops=[{"op": "relax", "fidelity": "clean"}])
    ref = structure.store.get_ref(kind="structure", id="fe_pair")
    runs = structure.store.structure_runs(ref.id)
    clean_run = next(r for r in runs if r["fidelity"] == "clean")
    assert clean_run["forces"] is None

    atom_view = structure.get(id="fe_pair", view="atom", args={"atom": "aFe1"})
    assert "|F|: unavailable" in atom_view.body
    assert "Charges: —" in atom_view.body


def test_forces_join_is_label_stable_not_rank_derived(structure, monkeypatch):
    """gripe 161576 FIX 1 regression: the stored forces join is by LABEL,
    captured together with the vectors at write time — never by re-deriving
    canonical_order (which sorts on fractional position, and so can reorder
    across a relax on a periodic same-element slab) at read time. Proven two
    ways: (1) each atom's displayed |F| matches exactly its own recorded
    vector, never a neighbor's; (2) the read path never even calls
    canonical_order, so an adversarial rank flip can't touch it."""
    pytest.importorskip("ase")
    from precis.structure import cache as relax_cache

    spec = json.dumps(
        {
            "cell": {"a": 10.0, "b": 10.0, "c": 10.0},
            "ops": [
                {"op": "add_atom", "element": "Pd", "frac": [0.10, 0.0, 0.0]},
                {"op": "add_atom", "element": "Pd", "frac": [0.40, 0.0, 0.0]},
                {"op": "add_atom", "element": "Pd", "frac": [0.70, 0.0, 0.0]},
            ],
        }
    )
    structure.put(id="pd_trio", text=spec)
    structure.edit(id="pd_trio", ops=[{"op": "relax", "fidelity": "emt"}])
    ref = structure.store.get_ref(kind="structure", id="pd_trio")
    run = next(
        r for r in structure.store.structure_runs(ref.id) if r["fidelity"] == "emt"
    )
    stored = run["forces"]
    assert stored is not None
    # Ground truth: label -> vector, exactly as recorded (labels/vectors are
    # index-paired, so zip is a faithful reconstruction of the write-time map).
    truth = dict(zip(stored["labels"], stored["vectors"], strict=True))
    assert {"aPd1", "aPd2", "aPd3"} <= set(truth)

    # Poison canonical_order so the read path fails loudly if it's ever
    # called — the fix's whole point is that the forces join no longer
    # depends on it at all.
    def _boom(scene):
        raise AssertionError("canonical_order must not run on the forces read path")

    monkeypatch.setattr(relax_cache, "canonical_order", _boom)

    for label in ("aPd1", "aPd2", "aPd3"):
        resp = structure.get(id="pd_trio", view="atom", args={"atom": label})
        fx, fy, fz = truth[label]
        mag = (fx * fx + fy * fy + fz * fz) ** 0.5
        assert f"{mag:.4f}" in resp.body, f"{label} did not show its own force"


def test_view_atom_no_run_arg_ignores_a_stale_older_version_run(structure):
    """gripe 161576 FIX 2: without an explicit run=, forces must come from a
    run at the design's CURRENT version — a superseded version's forces never
    silently surface as if current. It falls through to the on-demand
    estimate (Pd is EMT-covered) instead of the stale run; the pinned run=
    selector still answers explicitly with that exact (stale) run."""
    pytest.importorskip("ase")
    structure.put(id="pd_pair_stale", text=_PD)
    structure.edit(id="pd_pair_stale", ops=[{"op": "relax", "fidelity": "emt"}])
    ref = structure.store.get_ref(kind="structure", id="pd_pair_stale")
    stale_run_id = structure.store.structure_runs(ref.id)[0]["id"]

    # A further edit bumps the design version with no new force-bearing run
    # — the emt run above is now stale relative to the current version.
    structure.edit(
        id="pd_pair_stale",
        ops=[{"op": "add_atom", "element": "Pd", "frac": [0.6, 0.0, 0.0]}],
    )
    resp = structure.get(id="pd_pair_stale", view="atom", args={"atom": "aPd1"})
    assert f"[r{stale_run_id}]" not in resp.body  # not silently shown as current
    assert "on-demand estimate" in resp.body  # falls through (Pd is EMT-covered)

    pinned = structure.get(
        id="pd_pair_stale",
        view="atom",
        args={"atom": "aPd1", "run": stale_run_id},
    )
    assert f"[r{stale_run_id}]" in pinned.body  # explicit pin still answers


def test_toc_default_view_never_runs_the_live_emt_estimate(structure, monkeypatch):
    """gripe 161576 FIX 3: the default TOC / per-atom list |F| column is a
    cheap DB read only — the live EMT single-point estimate runs ONLY for an
    explicit view='atom', never on a plain get(kind='structure', id=...)."""
    import precis.handlers.structure as structure_mod

    def _boom(scene):
        raise AssertionError("estimate_forces_emt must not run on the default TOC")

    monkeypatch.setattr(structure_mod, "estimate_forces_emt", _boom)
    # Pd is EMT-covered — if the guard failed, this would call _boom and raise.
    structure.put(
        id="pd_pair_toc", text=_PD
    )  # no relax at all — no recorded run either
    resp = structure.get(id="pd_pair_toc")
    assert "—" in resp.body  # the |F| column shows the dash, not a live estimate


def test_cache_hit_short_circuits_a_gated_rung(structure, monkeypatch):
    """A pre-seeded run-cube entry makes the (otherwise gated) ``ml`` rung a
    zero-compute hit — it returns the cached envelope instead of raising
    Unsupported, proving the cache short-circuits *before* the backend."""
    import importlib

    from precis.structure import cache as relax_cache

    relax_module = importlib.import_module("precis.structure.relax")
    monkeypatch.setattr(relax_module, "_ml_calculator", lambda *a, **kw: object())
    monkeypatch.setattr(relax_module, "_check_ml_backend", lambda *a, **kw: "mace_mp")

    structure.put(id="pd_pair", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    scene, _ = structure.store.structure_load(ref.id)

    # Seed the cube as if an ml relax had already converged on this geometry,
    # relaxing aPd2 from 0.26 → 0.24.
    order = relax_cache.canonical_order(scene)
    key = relax_cache.run_cache_key(
        scene, fidelity="ml", model="mace_mp", params={"steps": 200}
    )
    sha = relax_cache.structure_sha(scene)
    relaxed = structure.store.structure_load(ref.id)[0]
    relaxed.atoms["aPd2"].frac = np.array([0.24, 0.0, 0.0])
    structure.store.structure_record_run(
        ref.id,
        fidelity="ml",
        on_version=structure.store.structure_version(ref.id),
        converged=True,
        n_steps=7,
        max_disp=0.02,
        energy=-3.21,
        max_force=0.04,
        model="mace_mp",
        curve=[0.5, 0.1, 0.04],
        cache_key=key,
        structure_sha=sha,
        final_geometry=relax_cache.serialize_geometry(relaxed, order),
    )

    # ml would normally raise Unsupported (no MACE installed); the cache hits.
    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "relax[ml]" in resp.body and "converged" in resp.body
    # the cached relaxed geometry was written back onto the design.
    reloaded, _ = structure.store.structure_load(ref.id)
    assert round(float(reloaded.atoms["aPd2"].frac[0]), 4) == 0.24


def test_store_cache_round_trip(structure):
    structure.put(id="pd_pair", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    assert structure.store.structure_find_cached_run("nope") is None
    structure.store.structure_record_run(
        ref.id,
        fidelity="ml",
        on_version=1,
        converged=True,
        n_steps=5,
        max_disp=0.01,
        energy=-1.0,
        max_force=0.03,
        model="mace_mp",
        curve=[0.2, 0.03],
        cache_key="k123",
        structure_sha="sha123",
        final_geometry={"frac": [[0.0, 0.0, 0.0]], "lattice": None},
    )
    hit = structure.store.structure_find_cached_run("k123")
    assert hit is not None
    assert hit["converged"] is True and hit["model"] == "mace_mp"
    assert hit["curve"] == [0.2, 0.03]
    assert hit["final_geometry"] == {"frac": [[0.0, 0.0, 0.0]], "lattice": None}
    assert hit["forces"] is None  # no forces payload was recorded on this run


def test_cache_hit_propagates_forces_onto_the_fresh_run_row(structure, monkeypatch):
    """A cache hit still records a fresh struct_runs row (append-only audit,
    §9/§12) — its forces payload rides along from the cached run rather than
    silently going missing."""
    import importlib

    from precis.structure import cache as relax_cache

    relax_module = importlib.import_module("precis.structure.relax")
    monkeypatch.setattr(relax_module, "_ml_calculator", lambda *a, **kw: object())
    monkeypatch.setattr(relax_module, "_check_ml_backend", lambda *a, **kw: "mace_mp")

    structure.put(id="pd_pair_hitforce", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_hitforce")
    scene, _ = structure.store.structure_load(ref.id)

    order = relax_cache.canonical_order(scene)
    key = relax_cache.run_cache_key(
        scene, fidelity="ml", model="mace_mp", params={"steps": 200}
    )
    sha = relax_cache.structure_sha(scene)
    forces_payload = {
        "vectors": [[0.1, 0.0, 0.0], [-0.1, 0.0, 0.0]],
        "labels": ["aPd1", "aPd2"],
        "approx": False,
        "source": "mace_mp",
    }
    structure.store.structure_record_run(
        ref.id,
        fidelity="ml",
        on_version=structure.store.structure_version(ref.id),
        converged=True,
        n_steps=5,
        max_disp=0.01,
        energy=-4.0,
        max_force=0.1,
        model="mace_mp",
        curve=[0.2, 0.05],
        cache_key=key,
        structure_sha=sha,
        final_geometry=relax_cache.serialize_geometry(scene, order),
        forces=forces_payload,
    )

    structure.edit(id="pd_pair_hitforce", ops=[{"op": "relax", "fidelity": "ml"}])
    runs = structure.store.structure_runs(ref.id)
    assert runs[0]["forces"] == forces_payload  # newest = the fresh hit row


def _child_jobs(store, parent_id: int) -> list[dict]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT meta FROM refs WHERE parent_id = %s AND kind = 'job' "
            "AND retired_at IS NULL ORDER BY ref_id",
            (parent_id,),
        ).fetchall()
    return [r[0] for r in rows]


def test_energy_rung_mints_a_struct_relax_job_parented_on_the_structure(
    structure, store, no_local_mlip
):
    """An energy rung that misses the cache and has no local backend dispatches
    a struct_relax job to the GPU node — parented on the
    *structure*, not a todo (compute lane) — carrying the content
    address + staged geometry the run-cube write-back needs."""
    structure.put(id="pd_pair", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")

    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "dispatched" in resp.body and '"view": "runs"' in resp.body

    # The job hangs off the structure ref, not any todo.
    jobs = _child_jobs(store, ref.id)
    assert len(jobs) == 1
    meta = jobs[0]
    assert meta["job_type"] == "struct_relax" and meta["executor"] == "ssh_node"
    params = meta["params"]
    assert params["structure_ref_id"] == ref.id
    assert params["fidelity"] == "ml"
    assert params["input_scene"]
    prepared = structure.prepare_relax_job(params)
    assert prepared["cache_key"] and prepared["structure_sha"]
    assert "Pd" in prepared["poscar"]
    assert set(prepared["poscar_labels"]) == {"aPd1", "aPd2"}


def test_relax_cell_mode_rides_the_dispatch_and_keys(structure, store, no_local_mlip):
    """A variable-cell relax carries its ``cell`` mode into the struct_relax job
    params (the GPU container honours it) and folds into the run-cube cache key,
    while an atoms-only relax keeps the historical key shape (no ``cell`` param)
    so the existing cube stays a hit."""
    structure.put(id="slab_a", text=_PD)
    ref_a = structure.store.get_ref(kind="structure", id="slab_a")
    structure.edit(
        id="slab_a", ops=[{"op": "relax", "fidelity": "ml", "cell": "inplane"}]
    )
    params = _child_jobs(store, ref_a.id)[0]["params"]
    assert params["cell"] == "inplane"
    key_inplane = structure.prepare_relax_job(params)["cache_key"]

    structure.put(id="slab_b", text=_PD)  # same geometry, atoms-only relax
    ref_b = structure.store.get_ref(kind="structure", id="slab_b")
    structure.edit(id="slab_b", ops=[{"op": "relax", "fidelity": "ml"}])
    params_b = _child_jobs(store, ref_b.id)[0]["params"]
    assert "cell" not in params_b  # historical param shape preserved
    assert key_inplane != structure.prepare_relax_job(params_b)["cache_key"]


def test_relax_cell_mode_requires_energy_rung(structure):
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput):
        structure.edit(
            id="pd_pair",
            ops=[{"op": "relax", "fidelity": "clean", "cell": "inplane"}],
        )


def test_relax_unknown_cell_mode_is_bad_input(structure):
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput):
        structure.edit(
            id="pd_pair", ops=[{"op": "relax", "fidelity": "ml", "cell": "sideways"}]
        )


def test_relax_fmax_rides_the_dispatch_and_keys(structure, store, no_local_mlip):
    """An explicit fmax reaches the struct_relax job params (the worker's
    optimiser honours it) and folds into the run-cube key — a tight-fmax run
    never collides with a default one; omitting it keeps the historical key."""
    structure.put(id="slab_a", text=_PD)
    ref_a = structure.store.get_ref(kind="structure", id="slab_a")
    structure.edit(id="slab_a", ops=[{"op": "relax", "fidelity": "ml", "fmax": 0.01}])
    params = _child_jobs(store, ref_a.id)[0]["params"]
    assert params["fmax"] == 0.01
    key_tight = structure.prepare_relax_job(params)["cache_key"]

    structure.put(id="slab_b", text=_PD)  # same geometry, default relax
    ref_b = structure.store.get_ref(kind="structure", id="slab_b")
    structure.edit(id="slab_b", ops=[{"op": "relax", "fidelity": "ml"}])
    params_b = _child_jobs(store, ref_b.id)[0]["params"]
    assert "fmax" not in params_b  # historical param shape preserved
    assert key_tight != structure.prepare_relax_job(params_b)["cache_key"]


def test_relax_fmax_requires_an_energy_rung(structure):
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput):
        structure.edit(
            id="pd_pair", ops=[{"op": "relax", "fidelity": "clean", "fmax": 0.01}]
        )


def test_relax_bad_fmax_is_bad_input(structure):
    structure.put(id="pd_pair", text=_PD)
    for bad in (-0.1, 0, "tight"):
        with pytest.raises(BadInput):
            structure.edit(
                id="pd_pair", ops=[{"op": "relax", "fidelity": "ml", "fmax": bad}]
            )


def test_relax_fmax_runs_the_local_rung_and_audits(structure, store):
    """fmax= on a locally-computed rung actually reaches the optimiser and is
    recorded on the run row (calc identity), not silently floored at 0.05."""
    pytest.importorskip("ase.calculators.emt")
    structure.put(id="pd_pair", text=_PD)
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "emt", "fmax": 0.01}])
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT params FROM struct_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row[0]["fmax"] == 0.01


def test_relax_fmax_refused_on_a_geometry_rung() -> None:
    """The same guard at the relax() layer — a fmax on 'clean'/'geo' or a
    non-positive target raises rather than being silently dropped."""
    from precis.structure import Scene
    from precis.structure.cell import Cell
    from precis.structure.ops import apply_ops
    from precis.structure.relax import RelaxUnsupported
    from precis.structure.relax import relax as run_relax_fn

    scene = Scene(cell=Cell(np.diag([10.0, 10.0, 10.0]), pbc=(True,) * 3))
    apply_ops(scene, [{"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]}])
    with pytest.raises(RelaxUnsupported):
        run_relax_fn(scene, fidelity="clean", fmax=0.01)
    with pytest.raises(RelaxUnsupported):
        run_relax_fn(scene, fidelity="emt", fmax=-1.0)


def test_relax_dispersion_folds_into_the_cache_key(structure):
    """The subtle one: D3 changes the energy, so a dispersion-corrected relax
    must NOT collide with a bare-MLIP run of the same geometry. Keyed in only
    when on, so every pre-existing (dispersion-free) run-cube row stays a hit."""
    from precis.handlers.structure import _relax_cache_address
    from precis.structure import Scene
    from precis.structure.cell import Cell
    from precis.structure.ops import apply_ops

    scene = Scene(cell=Cell(np.diag([10.0, 10.0, 10.0]), pbc=(True, True, False)))
    apply_ops(scene, [{"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]}])
    key_off, _, _ = _relax_cache_address(
        scene, fidelity="ml", model="mace_mp", steps=200, cell_mode=None
    )
    key_on, _, _ = _relax_cache_address(
        scene,
        fidelity="ml",
        model="mace_mp",
        steps=200,
        cell_mode=None,
        dispersion=True,
    )
    assert key_on != key_off
    # dispersion=False is byte-identical to omitting it — historical keys hold
    key_explicit_off, _, _ = _relax_cache_address(
        scene,
        fidelity="ml",
        model="mace_mp",
        steps=200,
        cell_mode=None,
        dispersion=False,
    )
    assert key_explicit_off == key_off


def test_relax_dispersion_refuses_to_dispatch(structure, store, no_local_mlip):
    """The GPU container contract carries no dispersion flag, so a dispatched
    job would compute D3-free and sink it under a dispersion=True cache key.
    Refuse with Unsupported instead of minting a job that would lie."""
    from precis.errors import Unsupported

    structure.put(id="pd_disp", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_disp")
    with pytest.raises(Unsupported, match="dispatched"):
        structure.edit(
            id="pd_disp",
            ops=[{"op": "relax", "fidelity": "ml", "dispersion": True}],
        )
    assert _child_jobs(store, ref.id) == []  # nothing was staged


def test_relax_dispersion_requires_the_ml_rung(structure):
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(BadInput):
        structure.edit(
            id="pd_pair",
            ops=[{"op": "relax", "fidelity": "clean", "dispersion": True}],
        )


def test_relax_routes_organic_molecule_to_mace_off_by_default(
    structure, store, no_local_mlip
):
    """gripe 285774: no explicit model= on an all-organic, non-periodic,
    neutral scene routes the 'ml' rung to the organic MLIP rather than the
    materials default — visible in the dispatched job's params (and, on a
    host with a local backend, in the run's calc: identity via res.model)."""
    structure.put(id="organic_mol", text=_ORGANIC_MOLECULE)
    ref = structure.store.get_ref(kind="structure", id="organic_mol")
    structure.edit(id="organic_mol", ops=[{"op": "relax", "fidelity": "ml"}])
    params = _child_jobs(store, ref.id)[0]["params"]
    assert params["model"] == "mace_off"


def test_relax_routes_periodic_metal_to_mace_mp_by_default(
    structure, store, no_local_mlip
):
    """The historical materials default is unchanged for a periodic/metallic
    design — routing only redirects the organic, non-periodic, neutral case."""
    structure.put(id="pd_pair_route", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_route")
    structure.edit(id="pd_pair_route", ops=[{"op": "relax", "fidelity": "ml"}])
    params = _child_jobs(store, ref.id)[0]["params"]
    assert params["model"] == "mace_mp"


def test_relax_explicit_model_wins_over_routing(structure, store, no_local_mlip):
    """An explicit model= is never overridden by the composition heuristic —
    even for a scene that would otherwise route to the organic default."""
    structure.put(id="organic_mol_explicit", text=_ORGANIC_MOLECULE)
    ref = structure.store.get_ref(kind="structure", id="organic_mol_explicit")
    structure.edit(
        id="organic_mol_explicit",
        ops=[{"op": "relax", "fidelity": "ml", "model": "mace_mp"}],
    )
    params = _child_jobs(store, ref.id)[0]["params"]
    assert params["model"] == "mace_mp"


def test_energy_rung_with_requester_wires_the_wait(structure, store, no_local_mlip):
    """``requested_by=<todo>`` on the relax op links the todo ``requested`` →
    the job and arms a ``derived_job_succeeded`` auto_check so the intentful
    caller (a planner tick, a human) blocks on the build."""
    from precis.dispatch import Hub
    from precis.handlers.todo import TodoHandler
    from tests.conftest import id_of

    structure.put(id="pd_pair", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    todo = TodoHandler(hub=Hub(store=store)).put(text="relax pd_pair on spruce")
    todo_id = id_of(todo.body)

    resp = structure.edit(
        id="pd_pair",
        ops=[{"op": "relax", "fidelity": "ml", "requested_by": todo_id}],
    )
    assert "dispatched" in resp.body and f"todo #{todo_id}" in resp.body

    # Job parents on the structure; the todo reaches it via ``requested``.
    jobs = _child_jobs(store, ref.id)
    assert len(jobs) == 1
    links = store.links_for(todo_id, direction="out", relation="requested")
    assert len(links) == 1
    job_row = store.get_ref(kind="job", id=links[0].dst_ref_id)
    assert job_row.meta["job_type"] == "struct_relax"

    # The wait is armed on the requester.
    todo_ref = store.get_ref(kind="todo", id=todo_id)
    assert todo_ref.meta["auto_check"] == {"type": "derived_job_succeeded"}


# ── T4: provenance guards (migration 0084) ────────────────────


def _insert_external_run(
    store,
    ref_id: int,
    *,
    method: dict,
    energy: float = -12.34,
    fidelity: str = "dft-tight",
) -> None:
    """Seed an external-provenance ``struct_runs`` row directly — T3's
    import path (``structure_import``) isn't necessarily landed yet, so the
    guard tests seed via raw SQL the way ``tests/test_struct_runs_method_
    provenance.py`` does."""
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO struct_runs "
            "(ref_id, fidelity, on_version, energy, provenance, method) "
            "VALUES (%s, %s, 1, %s, 'external', %s::jsonb)",
            (ref_id, fidelity, energy, json.dumps(method)),
        )


def test_edit_refuses_an_externally_sourced_design(structure, store):
    structure.put(id="oc20_slab", text=_PD)
    ref = store.get_ref(kind="structure", id="oc20_slab")
    _insert_external_run(store, ref.id, method={"functional": "PBE", "cutoff_eV": 500})
    with pytest.raises(BadInput, match="derive a variant"):
        structure.edit(
            id="oc20_slab",
            ops=[{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}],
        )
    # a purely computed design is unaffected
    structure.put(id="pd_pair", text=_PD)
    resp = structure.edit(
        id="pd_pair",
        ops=[{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}],
    )
    assert "edited" in resp.body


def test_put_refuses_overwriting_an_externally_sourced_design(structure, store):
    structure.put(id="oc20_ext", text=_PD)
    ref = store.get_ref(kind="structure", id="oc20_ext")
    _insert_external_run(store, ref.id, method={"functional": "PBE", "cutoff_eV": 500})
    # re-put on the same slug would overwrite the mirror in place — refuse it
    with pytest.raises(BadInput, match="derive a variant"):
        structure.put(id="oc20_ext", text=_PD)
    # a fresh slug is unaffected
    resp = structure.put(id="fresh_slab", text=_PD)
    assert "created" in resp.body


def test_runs_view_labels_provenance_and_method(structure, store):
    structure.put(id="oc20_slab", text=_PD)
    ref = store.get_ref(kind="structure", id="oc20_slab")
    _insert_external_run(store, ref.id, method={"functional": "PBE", "cutoff_eV": 500})
    resp = structure.get(id="oc20_slab", view="runs")
    assert "external" in resp.body
    assert "PBE" in resp.body and "500" in resp.body

    # a computed run shows "computed" and no method fingerprint
    structure.put(id="pd_pair", text=_PD)
    structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "clean"}])
    computed_resp = structure.get(id="pd_pair", view="runs")
    assert "computed" in computed_resp.body
    assert "PBE" not in computed_resp.body


# -- calculator identity (gripe 161576 remainder) ---------------------------


def test_view_atom_shows_calc_identity_with_params_digest_for_computed_run(structure):
    """A run we computed (0043) surfaces its model plus a short digest of
    its load-bearing ``params`` — never the whole jsonb blob."""
    from precis.structure import cache as relax_cache

    structure.put(id="pd_pair_calc", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="pd_pair_calc")
    scene, _ = structure.store.structure_load(ref.id)
    order = relax_cache.canonical_order(scene)
    structure.store.structure_record_run(
        ref.id,
        fidelity="ml",
        on_version=structure.store.structure_version(ref.id),
        converged=True,
        n_steps=7,
        max_disp=0.02,
        energy=-3.21,
        max_force=0.04,
        model="mace_mp",
        curve=[0.5, 0.1, 0.04],
        cache_key="calc-identity-computed",
        structure_sha=relax_cache.structure_sha(scene),
        final_geometry=relax_cache.serialize_geometry(scene, order),
        params={"steps": 200},
    )
    resp = structure.get(id="pd_pair_calc", view="atom", args={"atom": "aPd1"})
    assert "calc: mace_mp (steps=200)" in resp.body


def test_view_atom_shows_calc_identity_for_an_external_run(structure, store):
    """An imported dataset row (0084) surfaces its method fingerprint plus
    an explicit ``external`` marker + its dataset DOI — a PBE energy is
    never mistaken for one we computed."""
    structure.put(id="oc20_calc", text=_PD)
    ref = store.get_ref(kind="structure", id="oc20_calc")
    _insert_external_run(
        store,
        ref.id,
        method={
            "functional": "PBE",
            "cutoff_eV": 500,
            "dataset_doi": "10.1038/s41597-020-00554-8",
        },
    )
    resp = structure.get(id="oc20_calc", view="atom", args={"atom": "aPd1"})
    assert "calc: PBE/500eV — external — 10.1038/s41597-020-00554-8" in resp.body


def test_view_atom_calc_identity_absent_without_a_run(structure):
    """No struct_runs row at all -> no ``calc:`` header — never invented."""
    structure.put(id="pd_pair_norun", text=_PD)
    resp = structure.get(id="pd_pair_norun", view="atom", args={"atom": "aPd1"})
    assert "calc:" not in resp.body


def test_guard_energy_comparable_refuses_a_mismatched_fingerprint():
    external_pbe = {
        "provenance": "external",
        "method": {"functional": "PBE", "cutoff_eV": 500},
    }
    computed_mace = {"provenance": "computed", "model": "mace"}
    with pytest.raises(BadInput, match="category error"):
        guard_energy_comparable(external_pbe, computed_mace)


def test_guard_energy_comparable_allows_a_matching_fingerprint():
    a = {"provenance": "external", "method": {"functional": "PBE", "cutoff_eV": 500}}
    b = {"provenance": "external", "method": {"cutoff_eV": 500, "functional": "PBE"}}
    guard_energy_comparable(a, b)  # no raise

    same_model_a = {"provenance": "computed", "model": "mace"}
    same_model_b = {"provenance": "computed", "model": "mace"}
    guard_energy_comparable(same_model_a, same_model_b)  # no raise


# ── gr459568: summary head by default, one probe arg key, validate tally ──


def _big_pd(n: int = 45) -> str:
    return json.dumps(
        {
            "cell": {"a": 40.0, "b": 40.0, "c": 40.0, "pbc": [False, False, False]},
            "ops": [
                {"op": "add_atom", "element": "Pd", "frac": [0.02 * i, 0.5, 0.5]}
                for i in range(n)
            ],
        }
    )


def test_default_get_is_summary_head_above_threshold(structure):
    structure.put(id="big_pd", text=_big_pd(45))
    body = structure.get(id="big_pd").body
    assert "45 atoms" in body and "bbox" in body and "# validate:" in body
    assert "view='atoms'" in body
    assert "Pd7" not in body  # no per-atom rows
    full = structure.get(id="big_pd", view="atoms").body
    assert "Pd7" in full and "# bbox" in full


def test_default_get_is_summary_head_and_names_the_title(structure):
    """gr592665: the default TOC never inlines the per-atom table — no size
    threshold; ``view='atoms'`` is the per-atom read at any size. The head
    also names the structure's title (a handle→candidate lookup used to
    cost a second get)."""
    structure.put(id="pd_pair", text=_PD, title="Pd pair catalyst")
    body = structure.get(id="pd_pair").body
    assert body.splitlines()[0].startswith("# pd_pair · Pd pair catalyst ·")
    assert "# validate:" in body and "atoms not listed" in body
    assert "Pd1" not in body  # no per-atom rows, even below the old 40 cap
    full = structure.get(id="pd_pair", view="atoms").body
    assert "Pd1" in full and "atoms not listed" not in full


def test_default_get_head_survives_an_untitled_structure(structure):
    structure.put(id="pd_pair", text=_PD)
    body = structure.get(id="pd_pair").body
    # put defaults title to the slug — not repeated on the head line.
    assert body.splitlines()[0].startswith("# pd_pair · Pd2 ·")


def test_atom_views_require_atom_key(structure):
    structure.put(id="pd_pair", text=_PD)
    for view in ("atom", "neighborhood"):
        with pytest.raises(BadInput, match="atom"):
            structure.get(id="pd_pair", view=view, args={})
        with pytest.raises(NotFound):
            structure.get(id="pd_pair", view=view, args={"atom": "aZz9"})
    nb = structure.get(id="pd_pair", view="neighborhood", args={"atom": "aPd1"})
    assert "Pd2" in nb.body
    alias = structure.get(id="pd_pair", view="neighborhood", args={"center": "Pd1"})
    assert "Pd2" in alias.body


def test_validate_leads_with_count_by_rule_table(structure):
    structure.put(
        id="clash",
        text=json.dumps(
            {
                "cell": {"a": 10.0, "b": 10.0, "c": 10.0, "pbc": [False] * 3},
                "ops": [
                    {"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]},
                    {"op": "add_atom", "element": "O", "frac": [0.51, 0.5, 0.5]},
                ],
            }
        ),
    )
    lines = structure.get(id="clash", view="validate").body.splitlines()
    assert lines[0].startswith("# ")
    assert "count" in lines[1]


#: A ``meta['generated']`` record in the hexfold_scene shape (the
#: normalized params live under ``scene`` — see
#: ``precis_se.atomic.generate.generated_record``).
_GENERATED_RECORD = {
    "generator": "hexfold_scene",
    "n_atoms": 1422,
    "n_bonds": 2200,
    "seed_kind": "prism",
    "rings": {"6": 432, "8": 126},
    "scene": {
        "features": [
            {
                "name": "hex",
                "type": "prism-k3-120-z",
                "rows": 6,
                "seams": "++++++",
                "periods": 8,
                "strip_rows": 4,
            }
        ],
        "k_tether": 1.0,
    },
    "spec": "hexfold 0.2\nlattice: element=C sigma=1.42\norigin hex\n",
}


def test_generator_view_renders_record(structure, store):
    """gr514060: ``view='generator'`` shows the stored generator record —
    name, the key facts, the authored params under ``scene``, and the
    regeneration ``spec``."""
    structure.put(id="pd_pair", text=_PD)
    ref = store.get_ref(kind="structure", id="pd_pair")
    store.stamp_ref_meta(ref.id, {"generated": dict(_GENERATED_RECORD)})
    body = structure.get(id="pd_pair", view="generator").body
    assert "generator hexfold_scene" in body
    assert "n_atoms=1422" in body and "rings={6:432, 8:126}" in body
    assert '"periods": 8' in body and '"seams": "++++++"' in body
    assert "spec (regeneration input)" in body and "hexfold 0.2" in body


def test_generator_view_refuses_without_record(structure):
    """gr514060: a hand-authored design carries no record — refuse with a
    next= rather than rendering an empty panel."""
    structure.put(id="pd_pair", text=_PD)
    with pytest.raises(NotFound) as excinfo:
        structure.get(id="pd_pair", view="generator")
    assert excinfo.value.next


def test_structure_search_row_shows_generator_params(structure, store):
    """gr514060: a search hit names the generator AND its key params, so
    'hex (hexfold_scene generator)' shows what it was built from."""
    spec = json.loads(_PD)
    spec["description"] = "a palladium dimer for adsorption screening"
    structure.put(id="pd_pair", text=json.dumps(spec))
    ref = store.get_ref(kind="structure", id="pd_pair")
    store.stamp_ref_meta(ref.id, {"generated": dict(_GENERATED_RECORD)})
    body = structure.search(q="adsorption screening", mode="lexical").body
    assert "hexfold_scene" in body
    assert "periods=8" in body and "seams=++++++" in body


def test_neighborhood_exposes_vacancy_labels_and_periodic_coordinates(
    structure: Any,
) -> None:
    """gr700540: choose a Pd vacancy adjacent to Rh across the cell boundary."""
    structure.put(
        id="rh_pd_boundary",
        text=json.dumps(
            {
                "cell": {"a": 10.0, "b": 10.0, "c": 10.0, "pbc": [True, True, False]},
                "ops": [
                    {"op": "add_atom", "element": "Rh", "frac": [0.05, 0.5, 0.5]},
                    {"op": "add_atom", "element": "Pd", "frac": [0.79, 0.5, 0.5]},
                    {"op": "add_atom", "element": "Pd", "frac": [0.5, 0.5, 0.5]},
                ],
            }
        ),
    )
    summary = structure.get(id="rh_pd_boundary").body
    assert "view='neighborhood'" in summary
    assert "coordinates" in summary
    body = structure.get(
        id="rh_pd_boundary", view="neighborhood", args={"atom": "Rh1", "radius": 3.0}
    ).body
    assert "Pd2" in body
    assert "Pd3" not in body
    assert "2.600" in body
    assert "-1,0,0" in body
    assert "0.790000,0.500000,0.500000" in body
    assert "-2.100000,5.000000,5.000000" in body
    assert "minimum image" in body
