"""``asks_triage`` — the LLM triage tick over the asks ("needs you")
list, gr652333.

The model call is stubbed: tests pass ``llm`` a callable returning an
:class:`~precis.utils.llm.router.LlmResult` keyed on the row handle in
the prompt; no real LLM touches the suite. Covered: kept/resolved/
routed/rearmed outcomes with the tag + status + ``meta.asks_triage``
stamp each writes, the kept outcome's ``meta.ask`` rewrite through the
guards lint (and its ``ask-user:<question>`` tag swap), the
proof/unknown-route downgrades, malformed replies leaving the row
unstamped, the post-call lock/revalidation (an answer landed mid-call
is never overwritten), the terminal-row by-rule keep (gr812552 —
needs-terminal/credentials only; hands rows still go to the model,
review td812767) and its locked recheck both ways (an owner-only tag
landing mid-call downgrades a ``routed`` verdict; the marker removed
mid-pass drops the by-rule keep unstamped), the recovery sweep that
restores a pre-fix mis-routed owner-only row to the owner's list, the
terminal exception in the re-arm's refused-audit path, chore batching,
the re-arm's prior-attempt audit (verified → released; refused →
coordinator route), and the service_config dark gate.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from psycopg import Connection, OperationalError

from precis.store import Store
from precis.store.revision_context import trust_producer
from precis.store.types import Tag
from precis.todo import asks_view
from precis.utils.llm.router import LlmResult, Tier
from precis.workers import asks_triage

pytestmark = pytest.mark.db


def _light(store: Store, prio: int = 1, host: str = "*") -> None:
    """Light (or dim, ``prio=0``) ``asks_triage`` for ``host`` — the
    ``*`` wildcard lights every host; an exact-host row beats it
    (:func:`asks_triage.asks_triage_enabled`)."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO service_config (host, service, prio) "
            "VALUES (%s, 'asks_triage', %s) "
            "ON CONFLICT (host, service) DO UPDATE SET prio = EXCLUDED.prio",
            (host, prio),
        )


def _todo(store: Store, title: str, *, meta: dict | None = None) -> int:
    return int(store.insert_ref(kind="todo", slug=None, title=title, meta=meta).id)


def _job(store: Store, parent_id: int, *, meta: dict | None = None) -> int:
    """A ``plan_tick`` job child — the unit the re-arm audit reads."""
    return int(
        store.insert_ref(
            kind="job",
            slug=None,
            title="plan_tick",
            meta={"job_type": "plan_tick", **(meta or {})},
            parent_id=parent_id,
        ).id
    )


def _chunk(store: Store, ref_id: int, ord_: int, kind: str, text: str) -> None:
    from precis.store.types import ChunkInsert

    store.chunks.insert_chunks(
        ref_id, [ChunkInsert(ord=ord_, text=text, meta={"chunk_kind": kind})]
    )


#: Minimal stream-json transcripts for the prior-attempt audit:
#: init + a terminal result is a complete read-only stream; an
#: assistant ``tool_use`` for a non-read tool fails the audit.
_SAFE_TRANSCRIPT = "\n".join(
    [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "reading"}]},
            }
        ),
        json.dumps({"type": "result", "is_error": False}),
    ]
)
_WRITE_TRANSCRIPT = "\n".join(
    [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "Bash",
                            "input": {"command": "echo hi"},
                        }
                    ]
                },
            }
        ),
        json.dumps({"type": "result", "is_error": False}),
    ]
)


def _ask_todo(
    store: Store,
    title: str,
    *,
    tag: str = "ask-user",
    meta: dict | None = None,
) -> int:
    """A todo on the asks list — the ``ask-user`` tag is the listing
    tag; ``meta.ask`` carries the question shape the view renders."""
    rid = _todo(
        store,
        title,
        meta={
            "ask": {
                "kind": "ruling",
                "options": ["yes", "no"],
                "blocks": "nothing",
                "context": "waits on the owner",
            },
            **(meta or {}),
        },
    )
    store.add_tag(rid, Tag.open(tag), set_by="agent")
    return rid


def _misroute(store: Store, rid: int) -> None:
    """Hand-stamp the pre-gr812552 mis-route shape — the ask markers
    shed for ``waiting-for:coordinator`` and the ``asks-triage:routed``
    stamp on tag and meta — the state the first prod tick left
    td530697/td530699/td657320 in (routed rows are hidden from the asks
    model, so no pass verb can recreate it)."""
    for t in _tags(store, rid):
        if t == "ask-user" or t.startswith("ask-user:") or t == "waiting-for:reto":
            store.remove_tag(rid, Tag.open(t))
    store.add_tag(rid, Tag.open("waiting-for:coordinator"), set_by="system")
    store.add_tag(rid, Tag.open("asks-triage:routed"), set_by="system")
    store.stamp_ref_meta(
        rid,
        {
            "asks_triage": {
                "outcome": "routed",
                "route": "coordinator",
                "reason": "not a decision",
                "at": "2026-11-29T13:36:00+00:00",
            }
        },
    )


def _llm(verdicts: dict[int, Any]) -> Any:
    """A stubbed per-row call: parse ``handle: td<N>`` out of the
    prompt's row block and reply with that row's verdict."""

    def call(prompt: str) -> LlmResult:
        m = re.search(r"handle: td(\d+)", prompt)
        assert m, f"prompt carries no todo handle:\n{prompt}"
        payload = verdicts[int(m.group(1))]
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return LlmResult(
            text=text,
            cost_usd=0.0,
            turns_used=None,
            model="stub",
            tier=Tier.FRONTIER,
            data=payload if isinstance(payload, dict) else None,
        )

    return call


def _tags(store: Store, ref_id: int) -> set[str]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'OPEN'",
            (ref_id,),
        ).fetchall()
    return {str(r[0]) for r in rows}


def _status(store: Store, ref_id: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
            (ref_id,),
        ).fetchone()
    return str(row[0]) if row else "open"


def _meta(store: Store, ref_id: int) -> dict[str, Any]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return dict(row[0]) if row and isinstance(row[0], dict) else {}


def test_dark_without_service_config(store: Store) -> None:
    rid = _ask_todo(store, "Approve the carve-out?")
    stranded = _ask_todo(store, "Set the vendor key in the prod vault")
    store.add_tag(stranded, Tag.open("credentials"), set_by="agent")
    _misroute(store, stranded)
    result = asks_triage.run_asks_triage_pass(
        store, llm=_llm({rid: {"outcome": "kept", "reason": "x"}})
    )
    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert "asks-triage:kept" not in _tags(store, rid)
    # Dark means dark: the recovery sweep doesn't run either.
    assert "recovered" not in result.extra
    assert "asks-triage:routed" in _tags(store, stranded)


def test_outcomes_applied(store: Store) -> None:
    """The fake model returns one of each outcome; each row gets its
    tags/status/rewrite and the ``asks-triage:<outcome>`` stamp."""
    _light(store)
    kept = _ask_todo(store, "Vague ask the model sharpens")
    resolved = _ask_todo(store, "Already answered ask")
    coord = _ask_todo(store, "Coordinator ticket, not a question")
    chore = _ask_todo(store, "Paper metadata chore")
    llm = _llm(
        {
            kept: {
                "outcome": "kept",
                "reason": "real decision, sharpened",
                "question": "Approve the staged rollout?",
                "ask": {
                    "kind": "approval",
                    "options": ["staged rollout", "full rollout", "hold"],
                    "blocks": "nothing",
                    "context": "the model rewrote it",
                },
            },
            resolved: {
                "outcome": "resolved",
                "reason": "the answer already landed",
                "proof": "gr1",
            },
            coord: {
                "outcome": "routed",
                "route": "coordinator",
                "reason": "a lane decision, not an owner question",
            },
            chore: {
                "outcome": "routed",
                "route": "chore:paper-metadata",
                "reason": "mechanical metadata fix",
            },
        }
    )
    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (4, 4, 0)

    # kept: stamp + rewritten meta.ask through the guards lint + retitle.
    tags = _tags(store, kept)
    assert "asks-triage:kept" in tags
    assert "ask-user" in tags  # kept rows keep their ask marker
    meta = _meta(store, kept)
    assert meta["asks_triage"]["outcome"] == "kept"
    assert meta["ask"]["kind"] == "approval"
    assert meta["ask"]["options"] == ["staged rollout", "full rollout", "hold"]
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (kept,)
        ).fetchone()
    assert row is not None and "Approve the staged rollout?" in str(row[0])

    # resolved: STATUS:done + stamp, off the asks model.
    assert _status(store, resolved) == "done"
    assert "asks-triage:resolved" in _tags(store, resolved)

    # routed coordinator: ask markers shed for waiting-for:coordinator.
    tags = _tags(store, coord)
    assert "asks-triage:routed" in tags
    assert "waiting-for:coordinator" in tags
    assert "ask-user" not in tags

    # routed chore: chore:<kind> tag + part-of a minted batch todo.
    tags = _tags(store, chore)
    assert "asks-triage:routed" in tags
    assert "chore:paper-metadata" in tags
    assert "ask-user" not in tags
    with store.pool.connection() as conn:
        batch = conn.execute(
            "SELECT l.dst_ref_id, r.meta->>'chore_batch' FROM links l "
            "JOIN refs r ON r.ref_id = l.dst_ref_id "
            "WHERE l.src_ref_id = %s AND l.relation = 'part-of'",
            (chore,),
        ).fetchone()
    assert batch is not None and batch[1] == "paper-metadata"


def test_unparseable_reply_leaves_row_unstamped(store: Store) -> None:
    _light(store)
    rid = _ask_todo(store, "Approve the carve-out?")
    result = asks_triage.run_asks_triage_pass(
        store, llm=_llm({rid: "not json at all, sorry"})
    )
    assert (result.claimed, result.ok) == (1, 0)
    assert not _meta(store, rid).get("asks_triage")
    assert "asks-triage:kept" not in _tags(store, rid)
    # And the row still sits on the asks list, untriaged.
    model = asks_view.asks_model(store)
    row = next(r for r in model.rows if r.ref_id == rid)
    assert row.triage == ""


def test_resolved_without_proof_downgrades_to_kept(store: Store) -> None:
    """A ``resolved`` verdict with no verifiable proof must not close
    the row — it stays with the owner, stamped kept with the note."""
    _light(store)
    rid = _ask_todo(store, "Approve the carve-out?")
    result = asks_triage.run_asks_triage_pass(
        store,
        llm=_llm({rid: {"outcome": "resolved", "reason": "trust me", "proof": ""}}),
    )
    assert (result.claimed, result.ok) == (1, 1)
    assert _status(store, rid) == "open"
    tags = _tags(store, rid)
    assert "asks-triage:kept" in tags
    assert "asks-triage:resolved" not in tags
    assert "proof" in _meta(store, rid)["asks_triage"]["note"]


def test_owner_only_rows_kept_by_rule_without_model_call(store: Store) -> None:
    """gr812552: a terminal row — ``needs-terminal`` or ``credentials`` —
    is stamped ``asks-triage:kept`` by rule and never reaches the model:
    the model reads "not a decision" as "not for the owner" and routes
    it to the coordinator queue, where no session can supply the key.
    The row keeps its ask markers and stays on the owner's list. Hands
    rows (``needs-hands``/``want-paper``) are NOT by-rule kept (review
    td812767): they still reach the model, which can resolve them with
    proof or route them to the chore queue — stamping them kept without
    a call would park the ~85 paper chores on the owner's list for
    good."""
    _light(store)
    term = _ask_todo(store, "Reto at the terminal: clear the stale git locks")
    store.add_tag(term, Tag.open("needs-terminal"), set_by="agent")
    cred = _ask_todo(store, "Set PRECIS_FARNELL_API_KEY in the prod vault")
    store.add_tag(cred, Tag.open("credentials"), set_by="agent")
    paper = _ask_todo(store, "Fetch by hand: the paywalled paper")
    store.add_tag(paper, Tag.open("want-paper"), set_by="agent")

    stub = _llm(
        {paper: {"outcome": "resolved", "reason": "the paper landed", "proof": "pa123"}}
    )

    def llm(prompt: str) -> LlmResult:
        m = re.search(r"handle: td(\d+)", prompt)
        assert m and int(m.group(1)) == paper, (
            f"terminal rows never reach the model:\n{prompt}"
        )
        return stub(prompt)

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (3, 3, 0)
    for rid in (term, cred):
        tags = _tags(store, rid)
        assert "asks-triage:kept" in tags
        assert "ask-user" in tags
        assert "waiting-for:coordinator" not in tags
        stamp = _meta(store, rid)["asks_triage"]
        assert stamp["outcome"] == "kept" and "model" not in stamp
    # The want-paper row went to the model and was resolved with proof.
    assert _status(store, paper) == "done"
    assert "asks-triage:resolved" in _tags(store, paper)
    rows = {r.ref_id: r for r in asks_view.asks_model(store).rows}
    assert (rows[term].needs, rows[term].triage) == ("terminal", "kept")
    assert rows[cred].needs == "terminal"
    assert paper not in rows


def test_owner_only_tag_landed_mid_call_downgrades_routed(store: Store) -> None:
    """Review td812767: the by-rule keep reads a selection snapshot, so
    the write re-reads the tags under the row lock — an owner-only tag
    (``needs-terminal``/``credentials``) landing DURING the model call
    downgrades a ``routed`` verdict to ``kept`` instead of stripping
    the owner's wait tag for a queue no session can act on."""
    _light(store)
    rid = _ask_todo(store, "Approve the vault rotation plan?")

    def llm(prompt: str) -> LlmResult:
        # The owner-only marker lands while the model is thinking.
        store.add_tag(rid, Tag.open("needs-terminal"), set_by="agent")
        return LlmResult(
            text=json.dumps(
                {
                    "outcome": "routed",
                    "route": "coordinator",
                    "reason": "not a decision",
                }
            ),
            cost_usd=0.0,
            turns_used=None,
            model="stub",
            tier=Tier.FRONTIER,
            data=None,
        )

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (1, 1, 0)
    tags = _tags(store, rid)
    assert "asks-triage:kept" in tags
    assert "asks-triage:routed" not in tags
    assert "ask-user" in tags  # the owner's wait tag survives
    assert "waiting-for:coordinator" not in tags
    stamp = _meta(store, rid)["asks_triage"]
    assert stamp["outcome"] == "kept"
    assert "owner-only" in stamp["note"]
    assert stamp["model"] == "stub"  # the call WAS spent on this row
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
    assert (row.needs, row.triage) == ("terminal", "kept")


def test_owner_only_marker_removed_mid_pass_drops_the_by_rule_keep(
    store: Store,
) -> None:
    """Review td812767: the by-rule keep is decided from the selection
    snapshot — if the owner-only marker is gone by the write (removed
    while an earlier row's model call ran), the verdict drops UNSTAMPED
    instead of permanently stamping an ordinary ask kept; the next tick
    spends the model call on it."""
    _light(store)
    ordinary = _ask_todo(store, "Approve the carve-out?")
    term = _ask_todo(store, "Reto at the terminal: rotate the key")
    store.add_tag(term, Tag.open("needs-terminal"), set_by="agent")

    def llm(prompt: str) -> LlmResult:
        # While the first row is with the model, the terminal chore
        # is done and its marker comes off.
        store.remove_tag(term, Tag.open("needs-terminal"))
        return LlmResult(
            text=json.dumps({"outcome": "kept", "reason": "a real decision"}),
            cost_usd=0.0,
            turns_used=None,
            model="stub",
            tier=Tier.FRONTIER,
            data=None,
        )

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (2, 1, 0)
    assert result.extra["skipped"] == 1
    assert "asks-triage:kept" in _tags(store, ordinary)
    # The ex-terminal row is NOT stamped kept by rule — it is an
    # ordinary ask again, still waiting for its model call.
    tags = _tags(store, term)
    assert not any(t.startswith("asks-triage:") for t in tags)
    assert "ask-user" in tags
    assert not _meta(store, term).get("asks_triage")
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == term)
    assert (row.needs, row.triage) == ("chat", "")

    # The next tick triages it through the model.
    result = asks_triage.run_asks_triage_pass(
        store, llm=_llm({term: {"outcome": "kept", "reason": "a real decision"}})
    )
    assert (result.claimed, result.ok) == (1, 1)
    stamp = _meta(store, term)["asks_triage"]
    assert stamp["outcome"] == "kept" and stamp["model"] == "stub"


def test_uncertain_halt_rearmed(store: Store) -> None:
    """An ``ask-user:uncertain-halt-outcome`` row is a halt park, not a
    question: the pass releases it through halt_recovery's release
    helper once the prior attempt VERIFIES (the job's own
    ``retry_safe`` receipt here), stamps ``asks-triage:rearmed``, and
    never calls the model."""
    _light(store)
    rid = _todo(store, "Slice parked on an uncertain halt", meta={"llm_tier": None})
    jid = _job(store, rid)
    receipt = {
        "class": "infra",
        "job_ref": jid,
        "retry_safe": True,
        "tag": "waiting-for:infra",
    }
    store.stamp_ref_meta(jid, {"halt": receipt})
    store.stamp_ref_meta(rid, {"halt": receipt})
    store.add_tag(rid, Tag.open("ask-user:uncertain-halt-outcome"), set_by="system")
    called = []

    def llm(prompt: str) -> LlmResult:
        called.append(prompt)
        raise AssertionError("rearmed rows never reach the model")

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (1, 1, 0)
    assert not called
    tags = _tags(store, rid)
    assert "asks-triage:rearmed" in tags
    assert "ask-user:uncertain-halt-outcome" not in tags
    assert _meta(store, rid)["halt"]["retry_released"] is True
    # Off the owner's list entirely — the park marker is gone.
    assert all(r.ref_id != rid for r in asks_view.asks_model(store).rows)


def test_uncertain_halt_rearmed_on_transcript_audit(store: Store) -> None:
    """No halt receipt on the job, but its stored ``meta.transcript``
    re-audits read-only — the release is verified and re-arms."""
    _light(store)
    rid = _todo(store, "Slice parked on an uncertain halt", meta={"llm_tier": None})
    jid = _job(store, rid, meta={"transcript": _SAFE_TRANSCRIPT})
    store.stamp_ref_meta(
        rid, {"halt": {"class": "infra", "job_ref": jid, "retry_safe": False}}
    )
    store.add_tag(rid, Tag.open("ask-user:uncertain-halt-outcome"), set_by="system")
    result = asks_triage.run_asks_triage_pass(store)
    assert (result.claimed, result.ok) == (1, 1)
    tags = _tags(store, rid)
    assert "asks-triage:rearmed" in tags
    assert "ask-user:uncertain-halt-outcome" not in tags


def test_uncertain_halt_audit_refusal_routes_to_coordinator(store: Store) -> None:
    """A park whose prior attempt can't verify read-only is never
    blindly re-armed — the post-execution stream audit can't un-write a
    duplicate (review td676676). The release holds, the park marker
    sheds for ``waiting-for:coordinator`` (a lane decision, not an
    owner question), the row stamps ``asks-triage:routed`` with the
    audit attached, and ``retry_released`` is never stamped."""
    _light(store)
    rid = _todo(store, "Slice parked on an uncertain halt", meta={"llm_tier": None})
    jid = _job(store, rid, meta={"transcript": _WRITE_TRANSCRIPT})
    store.stamp_ref_meta(
        rid, {"halt": {"class": "infra", "job_ref": jid, "retry_safe": False}}
    )
    store.add_tag(rid, Tag.open("ask-user:uncertain-halt-outcome"), set_by="system")
    called = []

    def llm(prompt: str) -> LlmResult:
        called.append(prompt)
        raise AssertionError("uncertain-halt rows never reach the model")

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok) == (1, 1)
    assert not called
    tags = _tags(store, rid)
    assert "asks-triage:routed" in tags
    assert "waiting-for:coordinator" in tags
    assert "ask-user:uncertain-halt-outcome" not in tags
    assert "retry_released" not in _meta(store, rid).get("halt", {})
    assert "re-arm refused" in _meta(store, rid)["asks_triage"]["note"]
    # On the coordinator queue, off the owner's asks list.
    assert any(r.ref_id == rid for r in asks_view.coordinator_model(store))
    assert all(r.ref_id != rid for r in asks_view.asks_model(store).rows)


def test_uncertain_halt_refusal_keeps_a_terminal_row(store: Store) -> None:
    """gr812552 (review td812767): the uncertain-halt branch runs BEFORE
    the by-rule terminal keep, and its refused audit used to route the
    row to the coordinator queue — where no session can act on an
    owner-only row. A terminal row's refused release now holds the park
    ON the owner's list, stamped ``asks-triage:kept``."""
    _light(store)
    rid = _todo(
        store,
        "Reto at the terminal: clear the stale git locks",
        meta={"llm_tier": None},
    )
    jid = _job(store, rid, meta={"transcript": _WRITE_TRANSCRIPT})
    store.stamp_ref_meta(
        rid, {"halt": {"class": "infra", "job_ref": jid, "retry_safe": False}}
    )
    store.add_tag(rid, Tag.open("ask-user:uncertain-halt-outcome"), set_by="system")
    store.add_tag(rid, Tag.open("needs-terminal"), set_by="agent")
    called = []

    def llm(prompt: str) -> LlmResult:
        called.append(prompt)
        raise AssertionError("uncertain-halt rows never reach the model")

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok) == (1, 1)
    assert not called
    tags = _tags(store, rid)
    assert "asks-triage:kept" in tags
    assert "asks-triage:routed" not in tags
    assert "waiting-for:coordinator" not in tags
    assert "ask-user:uncertain-halt-outcome" in tags  # the park holds
    stamp = _meta(store, rid)["asks_triage"]
    assert stamp["outcome"] == "kept"
    assert "re-arm refused" in stamp["note"]
    assert "retry_released" not in _meta(store, rid).get("halt", {})
    # On the owner's queue in the TERMINAL group, off the coordinator's.
    assert all(r.ref_id != rid for r in asks_view.coordinator_model(store))
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
    assert (row.needs, row.triage) == ("terminal", "kept")
    assert any(r.ref_id == rid for r in asks_view.reto_queue(store))


def test_misrouted_owner_only_rows_recovered(store: Store) -> None:
    """gr812552 (review td812767): a row the pre-fix tick routed to the
    coordinator queue is stranded — the ``routed`` stamp hides it from
    the asks model and the by-rule keep reads only unstamped rows. The
    tick's recovery sweep restores an owner-only mis-route to the
    owner's list (``waiting-for:reto``, restamped ``kept``); a routed
    row with no owner-only tag stays on the coordinator queue."""
    _light(store)
    term = _ask_todo(store, "Reto at the terminal: clear the stale git locks")
    store.add_tag(term, Tag.open("needs-terminal"), set_by="agent")
    _misroute(store, term)
    cred = _ask_todo(store, "Set PRECIS_FARNELL_API_KEY in the prod vault")
    store.add_tag(cred, Tag.open("credentials"), set_by="agent")
    _misroute(store, cred)
    lane = _ask_todo(store, "A lane decision for the coordinator")
    _misroute(store, lane)

    def llm(prompt: str) -> LlmResult:
        raise AssertionError("recovered rows are stamped — no model call")

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert result.extra["recovered"] == 2
    for rid in (term, cred):
        tags = _tags(store, rid)
        assert "waiting-for:reto" in tags
        assert "waiting-for:coordinator" not in tags
        assert "asks-triage:routed" not in tags
        assert "asks-triage:kept" in tags
        stamp = _meta(store, rid)["asks_triage"]
        assert stamp["outcome"] == "kept" and "route" not in stamp
        assert "recovered" in stamp["note"]
    # A routed row with no owner-only tag is NOT recovered.
    tags = _tags(store, lane)
    assert "waiting-for:coordinator" in tags
    assert "asks-triage:routed" in tags
    needs = {r.ref_id: r.needs for r in asks_view.reto_queue(store)}
    assert needs[term] == asks_view.NEED_TERMINAL
    assert needs[cred] == asks_view.NEED_TERMINAL
    assert lane not in needs
    assert {r.ref_id for r in asks_view.coordinator_model(store)} == {lane}
    # The recovery is self-limiting: a second tick finds nothing.
    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert "recovered" not in result.extra


def test_misrouted_auto_timeout_row_stays_closed(store: Store) -> None:
    _light(store)
    rid = _ask_todo(store, "Recover the terminal job")
    store.add_tag(rid, Tag.open("needs-terminal"), set_by="agent")
    _misroute(store, rid)
    store.add_tag(rid, Tag.closed("STATUS", "auto-timeout"), set_by="system")

    def llm(prompt: str) -> LlmResult:
        raise AssertionError("closed rows do not need a model call")

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert "recovered" not in result.extra
    assert _status(store, rid) == "auto-timeout"
    tags = _tags(store, rid)
    assert "waiting-for:coordinator" in tags
    assert "asks-triage:routed" in tags
    assert "waiting-for:reto" not in tags
    assert "asks-triage:kept" not in tags


def test_chore_rows_fold_into_one_batch(store: Store) -> None:
    """Two rows routed ``chore:paper-metadata`` land on the SAME batch
    todo — one worker todo per kind (spec slice 5)."""
    _light(store)
    a = _ask_todo(store, "Fix title of pa1")
    b = _ask_todo(store, "Fix authors of pa2")
    llm = _llm(
        {
            a: {"outcome": "routed", "route": "chore:paper-metadata", "reason": "r"},
            b: {"outcome": "routed", "route": "chore:paper-metadata", "reason": "r"},
        }
    )
    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok) == (2, 2)
    with store.pool.connection() as conn:
        batches = conn.execute(
            "SELECT DISTINCT dst_ref_id FROM links WHERE relation = 'part-of' "
            "AND src_ref_id = ANY(%s)",
            ([a, b],),
        ).fetchall()
    assert len(batches) == 1
    batch_id = int(batches[0][0])
    assert _meta(store, batch_id)["chore_batch"] == "paper-metadata"
    assert "chore:paper-metadata" in _tags(store, batch_id)
    # Each routed row lands a comment line on the batch.
    with store.pool.connection() as conn:
        comments = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'todo_comment' ORDER BY ord",
            (batch_id,),
        ).fetchall()
    body = "\n".join(str(c[0]) for c in comments)
    assert f"td{a}" in body and f"td{b}" in body


def test_chore_routed_member_parks_off_dispatch(store: Store) -> None:
    """A member routed ``chore:<kind>`` that kept a dispatch signal
    (``meta.llm_tier``, ``meta.executor`` or an ``executor:*`` tag)
    must NOT stay a dispatch candidate: ``chore:`` is no exclusion —
    the batch todo carries the same tag and must stay runnable — and
    the ``part-of`` link doesn't block dispatch either, so an unparked
    member mints its own job AND sits in the batch's worklist: the
    same chore executed twice (review td676676). The member parks on
    ``waiting-for:chore-batch``; the batch stays a candidate."""
    from precis.workers.dispatch import _candidate_parent_ids

    _light(store)
    tiered = _ask_todo(store, "llm_tier chore", meta={"llm_tier": "sonnet"})
    execd = _ask_todo(store, "executor chore", meta={"executor": "claude_inproc"})
    tagged = _ask_todo(store, "executor-tag chore")
    store.add_tag(tagged, Tag.open("executor:fetch"), set_by="agent")
    llm = _llm(
        {
            rid: {
                "outcome": "routed",
                "route": "chore:paper-metadata",
                "reason": "mechanical",
            }
            for rid in (tiered, execd, tagged)
        }
    )
    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok) == (3, 3)
    ids = _candidate_parent_ids(store, limit=50)
    batch_ids: set[int] = set()
    for rid in (tiered, execd, tagged):
        tags = _tags(store, rid)
        assert "chore:paper-metadata" in tags
        assert "waiting-for:chore-batch" in tags
        assert rid not in ids
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT dst_ref_id FROM links WHERE src_ref_id = %s "
                "AND relation = 'part-of'",
                (rid,),
            ).fetchone()
        assert row is not None
        batch_ids.add(int(row[0]))
    # One shared batch, and the batch itself IS the dispatch candidate
    # the chore queue drains — ``chore:`` stays runnable by design.
    assert len(batch_ids) == 1
    assert batch_ids.pop() in ids


def test_malformed_verdict_leaves_row_unstamped(store: Store) -> None:
    """A reply that isn't a well-formed verdict — a bare ``{}``, an
    ``outcome`` outside the closed set, a missing ``reason``, or a
    supplied field of the wrong type — is REJECTED unstamped, never
    laundered into a permanent ``kept`` stamp and never silently shorn
    of a rewrite it claimed to carry (review td676676)."""
    _light(store)
    empty = _ask_todo(store, "Ask the model answers with an empty object")
    bogus = _ask_todo(store, "Ask the model answers with a bogus outcome")
    noreason = _ask_todo(store, "Ask the model answers with no reason")
    badask = _ask_todo(store, "Ask the model answers with a list ask")
    badroute = _ask_todo(store, "Ask the model answers with a numeric route")
    result = asks_triage.run_asks_triage_pass(
        store,
        llm=_llm(
            {
                empty: {},
                bogus: {"outcome": "bogus", "reason": "made up"},
                noreason: {"outcome": "kept"},
                badask: {"outcome": "kept", "reason": "real", "ask": []},
                badroute: {"outcome": "routed", "reason": "x", "route": 5},
            }
        ),
    )
    assert (result.claimed, result.ok) == (5, 0)
    for rid in (empty, bogus, noreason, badask, badroute):
        assert "asks-triage:kept" not in _tags(store, rid)
        assert not _meta(store, rid).get("asks_triage")
        row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
        assert row.triage == ""


def test_kept_question_replaces_ask_user_tag(store: Store) -> None:
    """A kept rewrite's new question must replace the ``ask-user:<q>``
    tag — retitling alone leaves the OLD question on the asks view's
    ``?`` line and the web answer form (review td676676). The rewrite
    goes through the same ``see-chunk-N`` overflow redirect every tag
    path uses."""
    _light(store)
    rid = _ask_todo(store, "Approve the old plan?")
    # Trade the bare marker for a legacy question-bearing tag.
    store.remove_tag(rid, Tag.open("ask-user"))
    store.add_tag(rid, Tag.open("ask-user:ship-the-old-plan"), set_by="agent")
    result = asks_triage.run_asks_triage_pass(
        store,
        llm=_llm(
            {
                rid: {
                    "outcome": "kept",
                    "reason": "real decision, sharpened",
                    "question": "Approve the staged rollout?",
                }
            }
        ),
    )
    assert result.ok == 1
    tags = _tags(store, rid)
    assert "ask-user:ship-the-old-plan" not in tags
    # The asks model resolves the NEW question through the tag (the
    # whitespace question overflowed to a see-chunk-N handle).
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
    assert row.question == "Approve the staged rollout?"
    with store.pool.connection() as conn:
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (rid,)
        ).fetchone()
    assert title is not None and "Approve the staged rollout?" in str(title[0])


def test_kept_rewrite_on_trust_stamped_row(store: Store) -> None:
    """gr812697: a kept question rewrite on a version-1 trust-stamped
    todo writes under the pass's own trust context — an unconverted
    writer's retitle raises ``trust: … cannot change its content`` and
    the row stays unstamped, refilling every tick's oldest-first batch.
    Under the context the retitle lands as a ``revise`` act and the row
    re-stamps ``generated/hunch``."""
    _light(store)
    with trust_producer("generated", actor_type="agent"):
        rid = _ask_todo(store, "Vague ask minted by a converted writer")
    state = store.trust_state("ref", rid)
    assert state is not None and state.version == 1
    result = asks_triage.run_asks_triage_pass(
        store,
        llm=_llm(
            {
                rid: {
                    "outcome": "kept",
                    "reason": "real decision, sharpened",
                    "question": "Ship the staged rewrite?",
                }
            }
        ),
    )
    assert result.ok == 1 and result.failed == 0
    assert "asks-triage:kept" in _tags(store, rid)
    with store.pool.connection() as conn:
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (rid,)
        ).fetchone()
    assert title is not None and str(title[0]) == "Ship the staged rewrite?"
    after = store.trust_state("ref", rid)
    assert after is not None
    assert (after.origin, after.confidence, after.version) == (
        "generated",
        "hunch",
        1,
    )


@pytest.mark.parametrize("failure", ["check", "operational", "programming"])
def test_kept_refused_rewrite_still_stamps_kept(
    store: Store, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Roll back partial writes and stamp only a recognized refusal."""
    _light(store)
    original = "Approve the original proposal?"
    rewritten = "Approve the revised proposal?"
    rid = _ask_todo(store, original, tag=f"ask-user:{original}")
    original_ask = _meta(store, rid)["ask"]

    def refuse_ask(
        self: Store,
        ref_id: int,
        updates: dict[str, Any],
        *,
        conn: Connection | None = None,
    ) -> None:
        if "ask" not in updates:
            stamp_ref_meta(self, ref_id, updates, conn=conn)
            return
        assert conn is not None
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
        assert title == (rewritten,)
        if failure == "operational":
            raise OperationalError("connection interrupted")
        if failure == "programming":
            raise RuntimeError("unexpected rewrite error")
        conn.execute(
            "DO $$ BEGIN RAISE EXCEPTION 'test rewrite check refused' "
            "USING ERRCODE = 'check_violation'; END $$"
        )

    stamp_ref_meta = Store.stamp_ref_meta
    monkeypatch.setattr(Store, "stamp_ref_meta", refuse_ask)
    result = asks_triage.run_asks_triage_pass(
        store,
        llm=_llm(
            {
                rid: {
                    "outcome": "kept",
                    "reason": "real decision",
                    "question": rewritten,
                    "ask": {"kind": "ruling", "blocks": "nothing"},
                }
            }
        ),
    )
    tags = _tags(store, rid)
    # Open-tag values store lowercased (Tag.open) — assert the stored form.
    assert f"ask-user:{original.lower()}" in tags
    assert f"ask-user:{rewritten.lower()}" not in tags
    meta = _meta(store, rid)
    assert meta["ask"] == original_ask
    with store.pool.connection() as conn:
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (rid,)
        ).fetchone()
        comments = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'todo_comment'",
            (rid,),
        ).fetchall()
    assert title == (original,)
    if failure == "check":
        assert result.ok == 1 and result.failed == 0
        assert "asks-triage:kept" in tags
        assert meta["asks_triage"]["outcome"] == "kept"
        assert any(
            "rewrite refused: test rewrite check refused" in row[0] for row in comments
        )
    else:
        assert result.ok == 0 and result.failed == 1
        assert "asks-triage:kept" not in tags
        assert "asks_triage" not in meta
        assert not comments


def test_answered_during_model_call_is_not_overwritten(store: Store) -> None:
    """The verdict applies under a lock that revalidates the row is
    still an open asks row: an answer landed between the model call and
    the write (the ask marker removed) must not be overwritten by a
    stale verdict (review td676676)."""
    _light(store)
    rid = _ask_todo(store, "Approve the carve-out?")

    def llm(prompt: str) -> LlmResult:
        # The owner answers while the model is thinking.
        store.remove_tag(rid, Tag.open("ask-user"))
        return LlmResult(
            text=json.dumps({"outcome": "resolved", "reason": "x", "proof": "gr1"}),
            cost_usd=0.0,
            turns_used=None,
            model="stub",
            tier=Tier.FRONTIER,
            data=None,
        )

    result = asks_triage.run_asks_triage_pass(store, llm=llm)
    assert (result.claimed, result.ok) == (1, 0)
    assert "asks-triage:resolved" not in _tags(store, rid)
    assert not _meta(store, rid).get("asks_triage")
    assert _status(store, rid) == "open"


def test_prompt_carries_second_hop_context(store: Store) -> None:
    """``build_prompt`` hands the verdict real evidence: a linked
    gripe's own body lead and its latest comment, not bare titles and
    statuses (review td676676)."""
    rid = _ask_todo(store, "Is the fix landed?")
    with store.tx() as conn:
        gripe = int(
            store.insert_ref(
                kind="gripe", slug=None, title="gripe about it", conn=conn
            ).id
        )
        store.add_tag(gripe, Tag.parse_strict("STATUS:open", kind="gripe"), conn=conn)
    store.add_link(src_ref_id=rid, dst_ref_id=gripe, relation="cites")
    _chunk(store, gripe, 0, "gripe_body", "Body: the fix landed in sha abc123.")
    _chunk(store, gripe, 1, "gripe_comment", "resolved: verified on main")
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
    prompt = asks_triage.build_prompt(store, row, ["ask-user"])
    assert "gripe about it" in prompt
    assert "the fix landed in sha abc123" in prompt
    assert "resolved: verified on main" in prompt


def test_prompt_carries_neighbour_second_hop(store: Store) -> None:
    """The second hop: evidence linked FROM the row's parent or its
    blocked slice reaches the verdict — the deciding gripe usually
    hangs off a neighbour, not the ask itself, so bodies/comments alone
    miss it (review td676676)."""
    parent = _todo(store, "the parent epic")
    with store.tx() as conn:
        gripe = int(
            store.insert_ref(
                kind="gripe", slug=None, title="deciding gripe", conn=conn
            ).id
        )
        store.add_tag(gripe, Tag.parse_strict("STATUS:open", kind="gripe"), conn=conn)
    store.add_link(src_ref_id=parent, dst_ref_id=gripe, relation="cites")
    _chunk(store, gripe, 0, "gripe_body", "parent-hop proof: landed in sha def456")

    slice_id = _todo(store, "the blocked slice")
    mem = int(store.insert_ref(kind="memory", slug=None, title="slice memory").id)
    store.add_link(src_ref_id=slice_id, dst_ref_id=mem, relation="cites")
    _chunk(store, mem, 0, "memory_body", "slice-hop note: the ruling was yes")

    rid = int(
        store.insert_ref(
            kind="todo",
            slug=None,
            title="Is it done?",
            parent_id=parent,
            meta={
                "ask": {
                    "kind": "ruling",
                    "options": ["yes", "no"],
                    "blocks": f"td{slice_id}",
                    "context": "waits on the owner",
                }
            },
        ).id
    )
    store.add_tag(rid, Tag.open("ask-user"), set_by="agent")
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == rid)
    assert row.blocks == slice_id
    prompt = asks_triage.build_prompt(store, row, ["ask-user"])
    # The parent's own linked evidence — headline plus body lead.
    assert f"parent linked: gr{gripe}" in prompt
    assert "deciding gripe" in prompt
    assert "parent-hop proof: landed in sha def456" in prompt
    # The blocked slice's own linked evidence.
    assert f"slice linked: me{mem}" in prompt
    assert "slice memory" in prompt
    assert "slice-hop note: the ruling was yes" in prompt


def test_refusal_ask_is_never_taken_by_the_model_pass(store: Store) -> None:
    """The brief step's refusal ask goes to the owner: it is born stamped
    ``kept``, so the pass claims nothing, never calls the model, and the
    row stays a decision on the owner's list."""
    from precis.plans.templates import mint_todo_build
    from precis.plans.todo_chain import refuse_source

    source = _todo(store, "Make the widget stop leaking.")
    store.add_tag(source, Tag.closed("STATUS", "open"), set_by="agent")
    store.add_tag(source, Tag.open("factory:build"), set_by="agent")
    mint = mint_todo_build(store, None, todo_id=source)
    ask = refuse_source(store, mint.root_id, source, "rewrite", "no Where line")
    _light(store)

    def never(prompt: str) -> LlmResult:
        raise AssertionError(f"the model pass took the refusal ask:\n{prompt}")

    result = asks_triage.run_asks_triage_pass(store, llm=never)
    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert "ask-user" in _tags(store, ask)
    assert "asks-triage:kept" in _tags(store, ask)
    assert _status(store, ask) == "open"
    stamp = _meta(store, ask)["asks_triage"]
    assert stamp["outcome"] == "kept" and "model" not in stamp
    assert stamp["at"] and "owner rules" in stamp["reason"]
    row = next(r for r in asks_view.asks_model(store).rows if r.ref_id == ask)
    assert row.klass == asks_view.DECISION and row.triage == "kept"
