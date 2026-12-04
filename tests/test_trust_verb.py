"""Graph trust state through the verbs (slice 1; runtime/trust_verb.py).

The read surfaces (the trust line on ``get``, the edit receipt, the
compatibility report) and the producer each ingress stamps: an MCP agent's
own text is generated, a logged-in web user's typed note is human, a
worker door is its own producer unless a converted caller wraps it.
"""

from __future__ import annotations

import re

import pytest

from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.runtime.trust_verb import producer_kwargs
from precis.store import Store
from precis.store.revision_context import (
    RevisionContext,
    revision_context,
    trust_door,
)


def _put_memory(runtime: PrecisRuntime, text: str, **extra: object) -> int:
    out = runtime.dispatch("put", {"kind": "memory", "text": text, **extra})
    m = re.search(r"\bme(\d+)\b", out)
    assert m, out
    return int(m.group(1))


def _sha(store: Store, kind: str, target_id: int) -> str | None:
    state = store.trust_state(kind, target_id)
    assert state is not None
    return state.sha


def _stamp(store: Store, kind: str, target_id: int) -> tuple[str, str, int]:
    state = store.trust_state(kind, target_id)
    assert state is not None
    return (state.origin, state.confidence, state.version)


def test_agent_put_is_generated_hunch_with_an_attributed_act(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mid = _put_memory(runtime_with_store, "Cu(100) favours NH3 at low coverage")
    assert _stamp(store, "ref", mid) == ("generated", "hunch", 1)
    (act,) = store.trust_acts_for("ref", mid)
    assert (act["action"], act["actor"], act["actor_type"]) == (
        "create",
        "agent",
        "agent",
    )


def _consider_calls(text: str) -> list[dict[str, object]]:
    """The ``mode='trust'`` edit calls ``text`` advertises (their kwargs).

    Read through ``tests.hintcheck.parse_hint``, so the answer is the same
    whichever call form the footer is rendered in.
    """
    from tests.hintcheck import extract_hints, parse_hint

    return [
        kw
        for verb, kw in map(parse_hint, extract_hints(text, whole_body=True))
        if verb == "edit" and kw.get("mode") == "trust"
    ]


def test_get_renders_the_trust_line_with_the_sha(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mid = _put_memory(runtime_with_store, "a note to read back")
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": mid})
    sha = _sha(store, "ref", mid)
    assert f"trust: generated · hunch · sha {sha}" in out
    # gr496226: the footer is a runnable consider call — real kind, ref
    # id and sha filled in; only the reason stays a quoted placeholder.
    assert (
        f"{render_verb('edit', 'memory', id=mid, mode='trust', trust={'confidence': 'considered', 'reason': '<why you trust it>', 'expected_sha': str(sha)})}"
        in out
    )


def test_get_marks_legacy_rows_unstamped(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = store.insert_ref(kind="memory", slug=None, title="legacy note", meta={})
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": ref.id})
    assert "trust: unknown · unknown (unstamped)" in out


def test_read_scope_footer_has_no_edit_recipe(
    runtime_with_store: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read-scoped run cannot run the consider call — the footer keeps
    the stamp and sha only, on every read (gr499041)."""
    mid = _put_memory(runtime_with_store, "a note a read token reads")
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": mid})
    sha = _sha(store, "ref", mid)
    assert f"trust: generated · hunch · sha {sha}" in out
    assert _consider_calls(out) == []
    monkeypatch.delenv("PRECIS_MCP_READ_ONLY")
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": mid})
    assert [c["id"] for c in _consider_calls(out)] == [mid]


def test_considered_on_put_needs_a_reason_and_returns_a_receipt(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "checked against fi176861 twice",
            "__extras__": {
                "trust": {"confidence": "considered", "reason": "re-derived"}
            },
        },
    )
    m = re.search(r"\bme(\d+)\b", out)
    assert m, out
    mid = int(m.group(1))
    assert f"trust: ref {mid} recorded considered" in out
    assert _stamp(store, "ref", mid) == ("generated", "considered", 1)
    bare = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "no reason given",
            "__extras__": {"trust": {"confidence": "considered"}},
        },
    )
    assert "give a reason" in bare


def test_mcp_cannot_assert_human_origin(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "I am a human",
            "__extras__": {"trust": {"origin": "human"}},
        },
    )
    assert "cannot assert human origin" in out


def test_payload_origin_overrides_the_kind_producer(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mid = _put_memory(
        runtime_with_store,
        "verbatim: 'the onset potential is -0.2 V'",
        __extras__={"trust": {"origin": "extracted"}},
    )
    assert _stamp(store, "ref", mid) == ("extracted", "hunch", 1)


def test_edit_trust_considers_demotes_and_refuses_stale(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mid = _put_memory(runtime_with_store, "to be considered")
    sha = _sha(store, "ref", mid)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "read the source",
                    "expected_sha": sha,
                }
            },
        },
    )
    assert f"trust: ref {mid} hunch -> considered (generated)" in out, out
    assert "by agent (agent)" in out
    stale = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "hunch",
                    "reason": "second thoughts",
                    "expected_sha": "0" * 16,
                }
            },
        },
    )
    assert "stale act" in stale
    demoted = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": f"me{mid}",
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "hunch",
                    "reason": "source retracted",
                    "expected_sha": sha,
                }
            },
        },
    )
    assert "considered -> hunch" in demoted, demoted
    actions = [a["action"] for a in store.trust_acts_for("ref", mid)]
    assert actions == ["create", "consider", "demote"]


def test_edit_trust_refuses_origin_correction_over_mcp(
    runtime_with_store: PrecisRuntime,
) -> None:
    mid = _put_memory(runtime_with_store, "origin stays put")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {"origin": "extracted", "reason": "x", "expected_sha": "y"}
            },
        },
    )
    assert "operator acts" in out


def test_content_edit_through_the_verb_revises_to_hunch(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mid = _put_memory(runtime_with_store, "first wording")
    sha = _sha(store, "ref", mid)
    runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "ok",
                    "expected_sha": sha,
                }
            },
        },
    )
    runtime_with_store.dispatch(
        "edit",
        {"kind": "memory", "id": mid, "mode": "replace", "text": "second wording"},
    )
    assert _stamp(store, "ref", mid) == ("generated", "hunch", 1)


def test_web_human_ingress_stamps_human_for_typed_text(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    with revision_context(
        actor="user:reto", trust_origin="human", trust_actor_type="human"
    ):
        mid = _put_memory(runtime_with_store, "quick note from the browser")
    assert _stamp(store, "ref", mid) == ("human", "hunch", 1)
    (act,) = store.trust_acts_for("ref", mid)
    assert (act["actor"], act["actor_type"]) == ("user:reto", "human")


def test_human_ingress_does_not_relabel_fetched_or_unconverted_kinds() -> None:
    human = RevisionContext(trust_origin="human", trust_actor_type="human")
    # an acquisition keeps its producer, an unconverted kind is cleared
    assert producer_kwargs("put", "paper", "extracted", None, human) == {
        "trust_origin": "extracted"
    }
    assert producer_kwargs("put", "web", None, None, human) == {"trust_origin": ""}
    # the person's own text kind keeps human
    assert producer_kwargs("put", "memory", "generated", None, human) == {}


def test_unconverted_kind_sends_no_trust_context() -> None:
    assert producer_kwargs("put", "paper", None, None, None) == {}
    with pytest.raises(BadInput, match="no trust producer"):
        producer_kwargs(
            "put", "paper", None, {"confidence": "considered", "reason": "x"}, None
        )


def test_link_verb_stamps_the_link_and_edit_considers_it(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    a = _put_memory(runtime_with_store, "node a")
    b = _put_memory(runtime_with_store, "node b")
    runtime_with_store.dispatch(
        "link",
        {"kind": "memory", "id": a, "target": f"memory:{b}", "rel": "related-to"},
    )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT link_id, trust_origin, trust_confidence, trust_write_version "
            "  FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "   AND relation = 'related-to'",
            (a, b),
        ).fetchone()
    assert row is not None and row[1:] == ("generated", "hunch", 1)
    lid = int(row[0])
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": a,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "checked both ends",
                    "expected_sha": _sha(store, "link", lid),
                    "link": lid,
                }
            },
        },
    )
    assert f"trust: link {lid} hunch -> considered" in out, out


def test_worker_door_converts_unless_the_caller_is_converted(store: Store) -> None:
    @trust_door("computed")
    def _door() -> int:
        return store.insert_ref(
            kind="memory", slug=None, title="from a door", meta={}
        ).id

    assert _stamp(store, "ref", _door()) == ("computed", "hunch", 1)
    with revision_context(trust_origin="generated", trust_actor_type="agent"):
        inside = _door()
    assert _stamp(store, "ref", inside) == ("generated", "hunch", 1)


def test_unconverted_edit_of_a_stamped_ref_is_a_bad_input(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A writer outside every context hitting version-1 content gets the
    trigger's named rule, not an internal error."""
    from precis.store._review_ops import trust_refusal

    mid = _put_memory(runtime_with_store, "stamped by the verb")
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation) as exc:
        with store.pool.connection() as conn:
            conn.execute("UPDATE refs SET title = 'raw' WHERE ref_id = %s", (mid,))
    refusal = trust_refusal(exc.value)
    assert refusal is not None and "version 1" in refusal.cause
    assert refusal.next and "revision_context(trust_origin" in str(refusal.next)


# ── kg-review stamps — a reviewer's structured consider mark ────────────


def test_kg_review_stamp_records_model_and_date_structured(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A reviewer marks a node considered with
    ``kg-review:<model>:<YYYY-MM-DD>:ok|fixed`` — reviewer and date land
    queryable (the act's ``model`` / ``payload.kg_review`` and the
    revision row's ``model``), not only in the reason's prose."""
    mid = _put_memory(runtime_with_store, "reviewed and stamped")
    sha = _sha(store, "ref", mid)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "kg-review:claude-opus-5-5:2026-10-22:ok",
                    "expected_sha": sha,
                }
            },
        },
    )
    assert "hunch -> considered" in out, out
    (review,) = [
        a for a in store.trust_acts_for("ref", mid) if a["action"] == "consider"
    ]
    assert review["model"] == "claude-opus-5-5"
    assert review["payload"]["kg_review"] == {
        "model": "claude-opus-5-5",
        "date": "2026-10-22",
        "verdict": "ok",
    }
    models = [r.model for r in store.revisions_for("ref", mid) if r.model]
    assert models[-1] == "claude-opus-5-5"


@pytest.mark.parametrize("close_verb", ["put", "tag"])
def test_memory_review_close_requires_current_stamp(
    runtime_with_store: PrecisRuntime, store: Store, close_verb: str
) -> None:
    runtime = runtime_with_store
    mid = _put_memory(runtime, "claim to review")
    created = runtime.dispatch(
        "put",
        {
            "kind": "todo",
            "text": "review the claim",
            "tags": ["memory-review"],
            "link": f"memory:{mid}",
            "rel": "raises-concern-about",
        },
    )
    handle = re.search(r"\btd\d+\b", created)
    assert handle, created
    tid = int(handle[0][2:])
    close = (
        {"tags": ["STATUS:done"], "text": "Checked the evidence. No change."}
        if close_verb == "put"
        else {"add": ["STATUS:done"]}
    )

    def close_todo() -> tuple[str, bool]:
        return runtime.dispatch_with_status(
            close_verb, {"kind": "todo", "id": tid, **close}
        )

    def assert_close_refused() -> None:
        body, is_error = close_todo()
        assert is_error, body
        assert body.startswith(
            "[error:BadInput] memory review needs a current kg-review trust stamp"
        ), body
        assert "STATUS:open" in {str(tag) for tag in store.tags_for(tid)}

    def stamp(reason: str) -> None:
        runtime.dispatch(
            "edit",
            {
                "kind": "memory",
                "id": mid,
                "mode": "trust",
                "__extras__": {
                    "trust": {
                        "confidence": "considered",
                        "reason": reason,
                        "expected_sha": _sha(store, "ref", mid),
                    },
                },
            },
        )

    assert_close_refused()
    stamp("plain consideration")
    assert_close_refused()
    stamp("kg-review:fixture:2026-11-23:ok")
    runtime.dispatch(
        "edit",
        {"kind": "memory", "id": mid, "mode": "replace", "text": "repaired claim"},
    )
    stamp("checked the edited wording")
    assert_close_refused()
    stamp("kg-review:fixture:2026-11-23:fixed")
    body, is_error = close_todo()
    assert not is_error, body
    assert "STATUS:done" in {str(tag) for tag in store.tags_for(tid)}


def test_memory_review_corroboration_can_close_with_an_explicit_reason(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    runtime = runtime_with_store
    mid = _put_memory(runtime, "claim corroborated by a sibling")
    from precis.handlers.todo import TodoHandler

    todo = TodoHandler(hub=runtime.hub)
    created = todo.put(
        text="review the claim",
        tags=["memory-review"],
        link=f"memory:{mid}",
        rel="raises-concern-about",
    )
    assert created.ref_id is not None
    todo.put(id=created.ref_id, text="The dated sibling check corroborated the claim.")
    with pytest.raises(BadInput, match="current kg-review trust stamp"):
        todo.tag(
            id=created.ref_id, add=["STATUS:done"], reason="repo-check-unavailable:"
        )
    todo.tag(
        id=created.ref_id,
        add=["STATUS:done"],
        reason="repo-check-unavailable: python kind disabled in this build",
    )
    assert "STATUS:done" in {str(tag) for tag in store.tags_for(created.ref_id)}
    assert _stamp(store, "ref", mid) == ("generated", "hunch", 1)


def test_kg_review_stamp_on_put_marks_the_reviewer(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The create-time consider act takes the same stamp: ``kg_review``
    on the act payload and the write context's ``model``."""
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "created considered",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "kg-review:fable-1:2026-10-21:fixed",
                }
            },
        },
    )
    m = re.search(r"\bme(\d+)\b", out)
    assert m, out
    (act,) = store.trust_acts_for("ref", int(m.group(1)))
    assert act["payload"]["kg_review"] == {
        "model": "fable-1",
        "date": "2026-10-21",
        "verdict": "fixed",
    }
    assert act["model"] == "fable-1"


@pytest.mark.parametrize(
    "reason",
    [
        "kg-review:",
        "kg-review:opus",
        "kg-review:opus:2026-10-22",
        "kg-review:opus:2026-10-22:maybe",
        "kg-review:opus:2026-13-40:ok",
        "kg-review::2026-10-22:ok",
        "kg-review:opus:2026-10-22:ok and I checked it",
    ],
)
def test_kg_review_reason_format_is_refused(
    runtime_with_store: PrecisRuntime, store: Store, reason: str
) -> None:
    """A reason that opens with ``kg-review:`` but does not match the
    stamp format in full is refused — a malformed stamp must not land as
    prose."""
    mid = _put_memory(runtime_with_store, "format probe")
    sha = _sha(store, "ref", mid)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": reason,
                    "expected_sha": sha,
                }
            },
        },
    )
    assert "kg-review:<model>:<YYYY-MM-DD>:ok|fixed" in out, out
    assert _stamp(store, "ref", mid) == ("generated", "hunch", 1)


@pytest.mark.parametrize("verdict", ["ok", "fixed"])
def test_verdict_as_confidence_points_at_the_reason_token(
    runtime_with_store: PrecisRuntime, store: Store, verdict: str
) -> None:
    """gr759085: ``fixed``/``ok`` in ``confidence`` is refused with the
    kg-review reason shape that carries the verdict."""
    mid = _put_memory(runtime_with_store, "verdict probe")
    sha = _sha(store, "ref", mid)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "trust",
            "__extras__": {"trust": {"confidence": verdict, "expected_sha": sha}},
        },
    )
    assert "kg-review verdict, not a trust confidence" in out, out
    assert f"kg-review:<model>:<YYYY-MM-DD>:{verdict}" in out, out
    assert _stamp(store, "ref", mid) == ("generated", "hunch", 1)


def test_kg_review_format_is_refused_on_put(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "bad stamp",
            "__extras__": {
                "trust": {
                    "confidence": "considered",
                    "reason": "kg-review:opus",
                }
            },
        },
    )
    assert "kg-review:<model>:<YYYY-MM-DD>:ok|fixed" in out, out


def test_trust_act_refuses_a_malformed_kg_review() -> None:
    """Every door shares the check: a malformed stamp is a ValueError at
    TrustAct construction (the operator CLI's refusal), while the MCP
    path refuses earlier with BadInput."""
    from precis.store.revision_context import TrustAct

    with pytest.raises(ValueError, match="kg-review"):
        TrustAct(
            action="consider",
            target_kind="ref",
            target_id=1,
            expected_sha="x",
            reason="kg-review:opus",
        )
