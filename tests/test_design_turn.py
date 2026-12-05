"""Workbench turn engine — design-workbench build, slice 3, acceptance
**S3** (:mod:`precis_web.design_turn`). The model is a stub everywhere;
the router is never reached.

* structure: a valid atom op → proposal ``valid=True``, no revision;
  :func:`apply_proposal` → one revision via ``edit``, version bumped in
  place, no ``derived-from`` link.
"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from precis.design import history
from precis.dispatch import Hub
from precis.handlers.structure import StructureHandler
from precis.store import Store
from precis_web import design_turn
from precis_web.design_turn import apply_proposal, run_turn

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


@pytest.fixture
def structure(store: Store) -> StructureHandler:
    return StructureHandler(hub=Hub(store=store))


def _ref_id(store: Store, kind: str, slug: str) -> int:
    ref = store.get_ref(kind=kind, id=slug)
    assert ref is not None
    return int(ref.id)


def _stub(*replies: str) -> Any:
    """A model that answers ``replies`` in order (the last one repeats —
    a single reply is what the repair round gets back too)."""
    seen: list[str] = []

    def call(prompt: str) -> str:
        seen.append(prompt)
        return replies[min(len(seen), len(replies)) - 1]

    cast(Any, call).seen = seen
    return call


def _kind_counts(store: Store) -> dict[str, int]:
    with store.pool.connection() as c:
        rows = c.execute("SELECT kind, count(*) FROM refs GROUP BY kind").fetchall()
    return {str(k): int(n) for k, n in rows}


def test_signature_tables_name_only_real_ops() -> None:
    assert set(design_turn._STRUCTURE_OP_SIGNATURES) <= design_turn.roster("structure")
    # Every structure op is in the digest by name.
    vocab = design_turn.op_vocabulary("structure")
    for name in design_turn.roster("structure"):
        assert name in vocab
    assert "move_atom{atom,site:{type:top|bridge|hollow|fcc|hcp" in vocab


def test_structure_digest_truncates_past_the_atom_cap(
    hub: Hub, store: Store, structure: StructureHandler, monkeypatch: Any
) -> None:
    structure.put(id="pd_pair", text=_PD)
    monkeypatch.setattr(design_turn, "MAX_DIGEST_ATOMS", 1)
    digest = design_turn.build_digest(hub, kind="structure", slug="pd_pair")
    assert "aPd1 Pd" in digest
    assert "1 more atoms not listed" in digest
    assert "add_atom{" in digest


def test_structure_atom_op_proposes_then_apply_edits_in_place(
    hub: Hub, store: Store, structure: StructureHandler
) -> None:
    structure.put(id="pd_pair", text=_PD)
    ref_id = _ref_id(store, "structure", "pd_pair")
    n = len(history.list_revisions(store, ref_id))
    version = store.structure_version(ref_id)
    ops = [{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}]
    stub = _stub(json.dumps({"ops": ops, "rationale": "an O on top"}))

    res = run_turn(
        hub, kind="structure", slug="pd_pair", message="add an O", model_call=stub
    )
    assert "aPd1 Pd frac=" in stub.seen[0]
    assert res.applied is False and res.proposal == ops and res.valid is True
    assert res.error is None and res.revision is None
    assert len(history.list_revisions(store, ref_id)) == n
    assert store.structure_version(ref_id) == version
    assert res.turn == f"{design_turn.conv_slug('pd_pair')}~0"

    applied = apply_proposal(
        hub, kind="structure", slug="pd_pair", ops=ops, turn=res.turn
    )
    assert applied.applied is True and applied.error is None
    # Same ref, version +1 (edit, not derive), the revision carries the turn.
    assert store.structure_version(ref_id) == version + 1
    live = store.get_ref(kind="structure", id="pd_pair")
    assert live is not None and live.id == ref_id
    assert (live.meta or {}).get("version") == version + 1
    revs = history.list_revisions(store, ref_id)
    assert len(revs) == n + 1
    assert revs[-1].ops == ops and revs[-1].turn == res.turn
    assert applied.revision == revs[-1].rev == version + 1
    assert store.links_for(ref_id, relation="derived-from") == []
    assert _kind_counts(store).get("structure", 0) == 1
    assert "aO1" in store.structure_load(ref_id)[0].atoms


def test_structure_invalid_op_is_an_invalid_proposal(
    hub: Hub, store: Store, structure: StructureHandler
) -> None:
    structure.put(id="pd_pair", text=_PD)
    ops = [{"op": "vacancy", "atom": "aXx99"}]
    reply = json.dumps({"ops": ops, "rationale": "x"})
    res = run_turn(
        hub, kind="structure", slug="pd_pair", message="m", model_call=_stub(reply)
    )
    assert res.applied is False and res.proposal == ops and res.valid is False
    assert res.error is not None and "aXx99" in res.error


def test_structure_relax_is_not_in_the_vocabulary(
    hub: Hub, store: Store, structure: StructureHandler
) -> None:
    structure.put(id="pd_pair", text=_PD)
    reply = json.dumps({"ops": [{"op": "relax", "fidelity": "emt"}], "rationale": "x"})
    res = run_turn(
        hub, kind="structure", slug="pd_pair", message="m", model_call=_stub(reply)
    )
    assert res.applied is False and res.proposal is None
    assert res.error is not None and "relax" in res.error


def test_apply_proposal_regates_the_roster(
    hub: Hub, store: Store, structure: StructureHandler
) -> None:
    structure.put(id="pd_pair", text=_PD)
    ref_id = _ref_id(store, "structure", "pd_pair")
    res = apply_proposal(
        hub,
        kind="structure",
        slug="pd_pair",
        ops=[{"op": "import_fragment", "design": "pd_pair"}],
        turn=None,
    )
    assert res.applied is False and res.error is not None
    assert "import_fragment" in res.error
    assert store.structure_version(ref_id) == 1
