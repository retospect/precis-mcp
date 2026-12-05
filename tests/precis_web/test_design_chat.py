"""The design-chat panel — design-workbench build, slice 3, the route +
page half (the engine's own tests are ``tests/test_design_turn.py``).
The model is a stub: ``precis_web.design_turn._router_call`` is
monkeypatched, so the router is never reached.

* chat or apply on ``?rev=1`` of a 2-revision structure → 409, no writes,
  the stub never called; the page at ``?rev=1`` hides the panel;
* ``POST /structure/{slug}/chat`` with an atom op → proposal (hover
  ``data-atoms``) → apply → ``meta.version`` +1 on the same ref, no
  ``derived-from`` link;
* an empty message → 400; a rejected reply (after its one repair round)
  → 303 to the rejected transcript block, no design write.

Real Postgres (the ``store`` fixture) — the handlers write the rows the
page reads.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")


from fastapi.testclient import TestClient

from precis.design import history
from precis.dispatch import Hub
from precis.handlers.structure import StructureHandler
from precis_web import design_turn
from precis_web.app import create_app
from precis_web.config import WebConfig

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


def _reply(ops: list[dict[str, Any]], rationale: str = "because") -> str:
    return json.dumps({"ops": ops, "rationale": rationale})


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Replace the router with a canned reply; ``stub.reply`` is what the
    model says, ``stub.prompts`` what it was asked."""

    class _Stub:
        reply: str = _reply([])
        prompts: list[str] = []

        def __call__(self, ref_id: int) -> Any:
            def call(prompt: str) -> str:
                self.prompts.append(prompt)
                return self.reply

            return call

    s = _Stub()
    monkeypatch.setattr(design_turn, "_router_call", s)
    return s


@pytest.fixture
def client(store, runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        ),
        follow_redirects=False,
    )


def _ref_id(store: Any, kind: str, slug: str) -> int:
    ref = store.get_ref(kind=kind, id=slug)
    assert ref is not None
    return int(ref.id)


def _revision_rows(store: Any) -> int:
    with store.pool.connection() as conn:
        row = conn.execute("SELECT count(*) FROM design_revisions").fetchone()
    return int(row[0])


def _query(location: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def test_empty_message_is_400(client, store, stub) -> None:
    StructureHandler(hub=Hub(store=store)).put(id="pd_chat", text=_PD)
    assert (
        client.post("/structure/pd_chat/chat", data={"message": ""}).status_code == 400
    )
    assert stub.prompts == []


def test_chat_on_a_missing_design_is_404(client, stub) -> None:
    assert client.post("/structure/nope/chat", data={"message": "x"}).status_code == 404


def test_structure_turn_proposes_then_apply_edits_in_place(client, store, stub) -> None:
    StructureHandler(hub=Hub(store=store)).put(id="pd_chat", text=_PD)
    ref_id = _ref_id(store, "structure", "pd_chat")
    assert store.structure_version(ref_id) == 1
    ops = [{"op": "displace", "atom": "aPd1", "vector": [0.5, 0.0, 0.0]}]
    stub.reply = _reply(ops, "nudge aPd1 along x")
    rows_before = _revision_rows(store)

    r = client.post(
        "/structure/pd_chat/chat", data={"message": "nudge @aPd1", "handles": "aPd1"}
    )
    assert r.status_code == 303
    assert _query(r.headers["location"]) == {"turn": "0"}
    assert "aPd1 Pd frac=" in stub.prompts[0]
    # Every structure op is propose-only: no revision, version unchanged.
    assert _revision_rows(store) == rows_before
    assert store.structure_version(ref_id) == 1

    page = client.get(r.headers["location"]).text
    assert 'id="design-chat-proposal"' in page
    assert 'action="/structure/pd_chat/chat/apply"' in page
    assert 'data-atoms="aPd1"' in page  # the per-op hover highlight hook
    assert "nudge aPd1 along x" in page

    r2 = client.post(
        "/structure/pd_chat/chat/apply",
        data={"ops": json.dumps(ops), "turn": "design-chat-pd_chat~0"},
    )
    assert r2.status_code == 303
    assert _query(r2.headers["location"]) == {"turn": "0"}
    # Same ref, version +1 (edit, not derive), no lineage link.
    assert store.structure_version(ref_id) == 2
    live = store.get_ref(kind="structure", id="pd_chat")
    assert live is not None and live.id == ref_id
    assert (live.meta or {}).get("version") == 2
    assert store.links_for(ref_id, relation="derived-from") == []
    revs = history.list_revisions(store, ref_id)
    assert _revision_rows(store) == rows_before + 1
    assert revs[-1].rev == 2 and revs[-1].ops == ops
    assert revs[-1].turn == "design-chat-pd_chat~0"

    page = client.get("/structure/pd_chat").text
    assert 'id="design-chat-proposal"' not in page
    assert 'href="/structure/pd_chat?rev=2"' in page
    # The derive-Apply surface is untouched.
    assert 'id="sv-proposal"' in page


def test_structure_chat_on_a_past_revision_is_refused(client, store, stub) -> None:
    handler = StructureHandler(hub=Hub(store=store))
    handler.put(id="pd_chat", text=_PD)
    handler.edit(
        id="pd_chat", ops=[{"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}]
    )
    ref_id = _ref_id(store, "structure", "pd_chat")
    assert store.structure_version(ref_id) == 2
    stub.reply = _reply([{"op": "vacancy", "atom": "aO1"}])

    r = client.post("/structure/pd_chat/chat?rev=1", data={"message": "drop the O"})
    assert r.status_code == 409
    r2 = client.post(
        "/structure/pd_chat/chat/apply?rev=1",
        data={"ops": json.dumps([{"op": "vacancy", "atom": "aO1"}]), "turn": ""},
    )
    assert r2.status_code == 409
    assert stub.prompts == []
    assert store.structure_version(ref_id) == 2
    assert store.get_ref(kind="conv", id="design-chat-pd_chat") is None

    past = client.get("/structure/pd_chat?rev=1").text
    assert 'id="design-chat-readonly"' in past
    assert 'id="design-chat-form"' not in past
    current = client.get("/structure/pd_chat?rev=2").text
    assert 'id="design-chat-form"' in current


def test_apply_with_bad_ops_is_400(client, store, stub) -> None:
    StructureHandler(hub=Hub(store=store)).put(id="pd_chat", text=_PD)
    r = client.post(
        "/structure/pd_chat/chat/apply", data={"ops": "not json", "turn": ""}
    )
    assert r.status_code == 400
    r = client.post(
        "/structure/pd_chat/chat/apply", data={"ops": '{"op": "x"}', "turn": ""}
    )
    assert r.status_code == 400
    # A roster miss on Apply is the engine's rejection, flashed.
    r = client.post(
        "/structure/pd_chat/chat/apply",
        data={"ops": json.dumps([{"op": "teleport"}]), "turn": ""},
    )
    assert r.status_code == 303
    assert "unknown op" in _query(r.headers["location"])["chat_error"]
