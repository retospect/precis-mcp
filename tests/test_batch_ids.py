"""``get``/``tag``/``link``/``edit`` with ``id=[...]`` on gripe, alert,
todo, memory, finding and Anki (tag only for Anki). Finding supports
get/tag only — link stays the single-id
Taproot door, and alert/job have no ``edit``.

Batch ``get`` is summary-shaped by default (one block per id, order
kept, missing ids are a one-line block); a ``view=`` maps the kind's own
single-id view over the batch. Batch ``tag`` is one transaction (one bad
id rolls every id back); batch ``link`` fans one target/rel across every
source id, also in one transaction; batch ``edit`` applies the same edit
to every id, again all-or-nothing (gr514482). All share the
``_coerce_ids`` normaliser; every other verb and every other
kind still refuses a list with a ``BadInput`` naming the batch form,
never an ``Internal``.

``edit(id=[...])`` is uniform across every kind (gr514482): the
handler's ``edit_id_list`` picks ``'native'`` (its own list-taking
batch), ``'repeat'`` (the dispatcher replays the scalar edit per id
inside ``store.atomic()`` — store-backed kinds whose per-id edit fits
one transaction) or ``'refuse'`` — refusal with a ``BadInput`` naming
the per-id call (file-backed kinds that can't honour the rollback
claim; structure, whose per-design in-process relax is too long for
one transaction). ``None`` means undeclared and fails the parity test
below, so a new kind that adds ``edit`` must pick a policy.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any

import pytest

from precis.alerts import STATE_OPEN, STATE_RESOLVED
from precis.config import PrecisConfig
from precis.dispatch import Hub, boot
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers._numeric_ref import BATCH_ID_CAP
from precis.handlers.alert import AlertHandler
from precis.handlers.anki import AnkiHandler
from precis.handlers.gripe import GripeHandler
from precis.handlers.job import JobHandler
from precis.handlers.memory import MemoryHandler
from precis.handlers.quest import QuestHandler
from precis.handlers.todo import TodoHandler
from precis.mcpd.calls import extract
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import Store, Tag
from precis.testing.alerts import raise_alert_row
from precis.tools import core
from precis.tools.mcp_slim import make_slim_verb
from tests.conftest import id_of
from tests.hintcheck import parse_hint


def _gripes(hub: Hub, n: int) -> tuple[GripeHandler, list[int]]:
    handler = GripeHandler(hub=hub)
    return handler, [
        id_of(handler.put(text=f"batch gripe {i}\nmore body").body) for i in range(n)
    ]


def _batch(*ids: int | str | None) -> list[str | int]:
    """The ``id=[...]`` argument, typed as the verbs declare it."""
    return [i for i in ids if i is not None]


def _tags(store: Store, ref_id: int) -> set[str]:
    return {str(t) for t in store.tags_for(ref_id)}


# ── get ────────────────────────────────────────────────────────────


def test_get_batch_gripe_is_summary_shaped_in_order(hub: Hub) -> None:
    handler, ids = _gripes(hub, 3)
    handler.tag(id=ids[1], add=["STATUS:triaged", "PRIO:high"])
    handler.link(id=ids[0], target=f"gripe:{ids[2]}", rel="related-to")
    missing = max(ids) + 100_000
    body = handler.get(id=_batch(ids[2], missing, ids[0], ids[1])).body
    assert body.startswith("# 4 gripe (batch)")
    blocks = body.split("\n\n")[1:5]
    assert blocks[0].startswith(f"gr{ids[2]}  ")
    assert blocks[1] == f"gr{missing}  not found"
    assert blocks[2].startswith(f"gr{ids[0]}  ")
    assert "links=1" in blocks[2]
    assert "STATUS:triaged" in blocks[3] and "prio=" in blocks[3]
    # first line only — never the full render
    assert "batch gripe 1" in blocks[3] and "more body" not in body
    assert "## comment" not in body


def test_get_batch_marks_deleted_and_accepts_handles(hub: Hub) -> None:
    handler, ids = _gripes(hub, 2)
    handler.delete(id=ids[1])
    body = handler.get(id=_batch(f"gr{ids[0]}", f"gripe:{ids[1]}", str(ids[0]))).body
    assert "# 2 gripe (batch)" in body  # duplicate collapsed
    assert f"gr{ids[1]}  deleted" in body


@pytest.mark.parametrize("stale", ["deleted", "missing", "foreign"])
def test_get_batch_read_hint_selects_first_live(hub: Hub, stale: str) -> None:
    handler, ids = _gripes(hub, 2)
    if stale == "deleted":
        handler.delete(id=ids[0])
        stale_id = ids[0]
    elif stale == "foreign":
        stale_id = id_of(TodoHandler(hub=hub).put(text="foreign batch row").body)
    else:
        stale_id = max(ids) + 100_000
    body = handler.get(id=_batch(stale_id, ids[1])).body
    assert f"{render_verb('get', 'gripe', id=ids[1], view='full')}" in body
    assert f'get {{"path": "gripe/get", "id": {stale_id}' not in body
    # The advertised read must succeed instead of raising Gone/NotFound.
    assert f"# gripe {ids[1]}" in handler.get(id=ids[1], view="full").body


def test_get_batch_without_live_rows_omits_actions(hub: Hub) -> None:
    handler, ids = _gripes(hub, 1)
    handler.delete(id=ids[0])
    missing = ids[0] + 100_000
    body = handler.get(id=_batch(ids[0], missing)).body
    assert f"gr{ids[0]}  deleted" in body
    assert f"gr{missing}  not found" in body
    assert 'get {"path"' not in body
    assert '/tag"' not in body


def test_get_batch_alert_shows_state(store: Store, hub: Hub) -> None:
    a, _ = raise_alert_row(
        store, source="s", fingerprint="fp-a", title="alert A\ndetail"
    )
    b, _ = raise_alert_row(store, source="s", fingerprint="fp-b", title="alert B")
    body = AlertHandler(hub=hub).get(id=_batch(a, b)).body
    assert f"al{a}  {STATE_OPEN}" in body
    assert "alert B" in body and "detail" not in body


def test_get_batch_todo_skips_ancestry(hub: Hub) -> None:
    handler = TodoHandler(hub=hub)
    root = id_of(handler.put(text="root todo").body)
    leaf = handler.put(text="leaf todo", parent_id=root).ref_id
    body = handler.get(id=_batch(leaf, root)).body
    assert body.index(f"td{leaf}") < body.index(f"td{root}")
    assert "STATUS:open" in body
    assert "ancestry" not in body.lower()


def _findings(store: Store, hub: Hub, n: int) -> tuple[Any, list[int]]:
    """Mint ``n`` chase findings off one seeded paper chunk."""
    from precis.handlers.finding import FindingHandler
    from precis.store.types import ChunkInsert

    handler = FindingHandler(hub=hub)
    paper = store.insert_ref(
        kind="paper", slug="batchsrc23a", title="batch source paper", meta={}
    )
    store.chunks.insert_chunks(
        paper.id, [ChunkInsert(ord=0, text="source body.", meta={})]
    )
    ids = [
        id_of(
            handler.put(
                title=f"batch finding {i}",
                body=f"claim body {i}",
                cited_in="batchsrc23a~0",
            ).body
        )
        for i in range(n)
    ]
    return handler, ids


def test_get_batch_job_summary_shaped(store: Store, hub: Hub) -> None:
    # gr516881: job refused id=[...] ("one call per ref") while the other
    # numeric kinds batch — now the same summary shape.
    handler = JobHandler(hub=hub)
    a = store.insert_ref(kind="job", slug=None, title="job one")
    b = store.insert_ref(kind="job", slug=None, title="job two")
    missing = max(a.id, b.id) + 100_000
    body = handler.get(id=_batch(b.id, missing, a.id)).body
    assert body.startswith("# 3 job (batch)")
    blocks = body.split("\n\n")[1:4]
    assert blocks[0].startswith(f"jo{b.id}  ")
    assert blocks[1] == f"jo{missing}  not found"
    assert blocks[2].startswith(f"jo{a.id}  ")
    assert "job two" in blocks[0] and "job one" in blocks[2]


def test_get_batch_finding_summary_in_order(store: Store, hub: Hub) -> None:
    # gr506770: reading N findings cost N get calls; now one batch.
    handler, ids = _findings(store, hub, 3)
    missing = max(ids) + 100_000
    body = handler.get(id=_batch(ids[2], missing, ids[0])).body
    assert body.startswith("# 3 finding (batch)")
    assert body.index(f"fi{ids[2]}") < body.index(f"fi{missing}  not found")
    assert body.index(f"fi{missing}  not found") < body.index(f"fi{ids[0]}")
    assert "batch finding 0" in body


@pytest.mark.parametrize("view", ["title", "index"])
def test_get_batch_finding_title_index_views_are_the_summary(
    store: Store, hub: Hub, view: str
) -> None:
    # gr648736: agents guess view='title'/'index' on a batch read.
    handler, ids = _findings(store, hub, 2)
    plain = handler.get(id=_batch(*ids)).body
    assert handler.get(id=_batch(*ids), view=view).body == plain


def test_get_batch_view_titles_returns_full_titles(store: Store, hub: Hub) -> None:
    # gr685126: the default batch summary and view='list' cut titles at
    # the 180-char list-view budget, so a title-drift check against draft
    # bullets missed tail rewordings. view='titles' returns titles whole.
    from precis.handlers.finding import FindingHandler

    handler = FindingHandler(hub=hub)
    tail = " — tail wording the drift check needs verbatim"
    long_title = "A" * 170 + tail
    a = store.insert_ref(kind="finding", slug=None, title=long_title).id
    b = store.insert_ref(kind="finding", slug=None, title="short title").id
    deleted = store.insert_ref(kind="finding", slug=None, title="gone").id
    store.retire_ref(deleted)
    missing = max(a, b, deleted) + 100_000
    body = handler.get(id=_batch(a, b, deleted, missing), view="titles").body
    assert body.startswith("# 4 finding (batch, view='titles')")
    lines = body.splitlines()[2:]
    assert lines[0] == f"fi{a}  {long_title}"
    assert lines[1] == f"fi{b}  short title"
    assert lines[2] == f"fi{deleted}  deleted"
    assert lines[3] == f"fi{missing}  not found"
    assert "…" not in body
    # the drift-check use: the summary hid the tail, the titles view has it
    summary = handler.get(id=_batch(a, b)).body
    assert tail not in summary
    assert tail in body


def test_get_batch_summary_names_the_titles_view_only_when_a_title_is_cut(
    store: Store,
    hub: Hub,
) -> None:
    from precis.handlers.finding import FindingHandler

    handler = FindingHandler(hub=hub)
    a = store.insert_ref(kind="finding", slug=None, title="C" * 200).id
    b = store.insert_ref(kind="finding", slug=None, title="short").id
    cut = handler.get(id=_batch(a, b)).body
    assert f"{render_verb('get', 'finding', id=[a, b], view='titles')}" in cut
    assert "untruncated" in cut
    # nothing cut → no hint pointing at a read the caller doesn't need
    assert "view='titles'" not in handler.get(id=_batch(b)).body


def test_get_single_id_titles_view_refuses_with_the_batch_shape(
    store: Store,
    hub: Hub,
) -> None:
    from precis.handlers.finding import FindingHandler

    handler = FindingHandler(hub=hub)
    a = store.insert_ref(kind="finding", slug=None, title="some claim").id
    with pytest.raises(Unsupported, match="reads many finding at once"):
        handler.get(id=a, view="titles")


@pytest.mark.parametrize("kind", ["finding", "gripe", "job", "memory"])
def test_get_batch_view_titles_through_dispatch(
    runtime_with_store: PrecisRuntime,
    store: Store,
    kind: str,
) -> None:
    title = "D" * 190 + " — verbatim tail"
    if kind == "gripe":
        # No 190-char gripe title exists: put derives and caps the stored
        # title at TITLE_MAX (precis.handlers._gripe_title, gr524014), and
        # a gripe ref must carry exactly one STATUS tag (gripe_status_check),
        # so the bare insert_ref below is refused twice over. Mint through
        # the handler and expect the stored title back, verbatim.
        ref_id = id_of(GripeHandler(hub=runtime_with_store.hub).put(text=title).body)
        stored = store.get_ref(kind="gripe", id=ref_id, include_deleted=True)
        assert stored is not None
        expect = stored.title or ""
    else:
        ref_id = store.insert_ref(kind=kind, slug=None, title=title).id
        expect = title
    body, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": kind, "id": [ref_id], "view": "titles"}
    )
    assert not is_error, body
    assert body.startswith(f"# 1 {kind} (batch, view='titles')")
    assert expect in body


def test_link_batch_finding_is_refused_with_the_single_door(
    store: Store, hub: Hub
) -> None:
    # gr506770: batch get/tag landed but link stays single-id — a fan-in
    # would bypass the per-source Taproot door.
    handler, ids = _findings(store, hub, 2)
    with pytest.raises(BadInput, match="one source id per call"):
        handler.link(id=_batch(*ids), target="me1", rel="related-to")


def test_tag_batch_finding_applies_to_all(store: Store, hub: Hub) -> None:
    handler, ids = _findings(store, hub, 2)
    body = handler.tag(id=_batch(*ids), add=["topic:batch-probe"]).body
    assert "tagged 2 finding" in body
    assert all("topic:batch-probe" in _tags(handler.store, int(rid)) for rid in ids)


def test_tag_batch_anki_refiles_a_set_of_cards(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    """The reported 74-card deck move: one call, every card's tags and
    ``meta.deck`` follow (beyond the 50-id cap of block reads)."""
    handler = AnkiHandler(hub=hub)
    ids = [
        id_of(handler.put(text=f"{{{{c1::card {n}}}}}", tags=["deck-old"]).body)
        for n in range(74)
    ]
    body = runtime_with_store.dispatch(
        "tag",
        {"kind": "anki", "id": ids, "add": ["deck-new"], "remove": ["deck-old"]},
    )
    assert "tagged 74 anki card" in body
    for rid in ids:
        tags = _tags(handler.store, int(rid))
        assert "deck-new" in tags and "deck-old" not in tags
        ref = handler.store.get_ref(kind="anki", id=int(rid))
        assert ref is not None and ref.meta["deck"] == "Precis::new"


def test_search_filter_accepts_an_in_use_unregistered_axis(
    store: Store, hub: Hub
) -> None:
    # gr504808: machine-stamped axes (MATERIAL:, METHOD:, …) live in the
    # tags table without a _CLOSED_VOCAB entry — a read filter naming one
    # must pass, while a truly-unknown axis still refuses (writes stay
    # strict via Tag.parse_strict). MATERIAL itself is registered since
    # ontology-v2 slice 0 (data/axes yaml) and kind-gated off gripe, so the
    # probe uses an axis no registry knows.
    handler, ids = _gripes(hub, 1)
    store.add_tag(ids[0], Tag.closed("PROBEAXIS", "mof"), set_by="agent")
    body = handler.search(q="batch gripe", tags=["PROBEAXIS:mof"]).body
    assert f"gripe {ids[0]}" in body
    with pytest.raises(BadInput, match="unknown closed-prefix axis"):
        handler.search(q="batch gripe", tags=["STATSU:open"])


def test_get_batch_cap_empty_view_and_foreign_handle(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput, match=f"at most {BATCH_ID_CAP}"):
        handler.get(id=_batch(*range(1, BATCH_ID_CAP + 2)))
    with pytest.raises(BadInput, match="empty"):
        handler.get(id=[])
    with pytest.raises(BadInput, match="todo handle, not gripe"):
        handler.get(id=_batch("td5"))
    mixed: list[Any] = [1, 2.5]
    with pytest.raises(BadInput, match=r"id\[1\] must be an integer"):
        handler.get(id=mixed)


def test_get_batch_cap_next_shows_the_split(hub: Hub) -> None:
    """gr547806: 'split into calls of 50 or fewer' told the shape, not
    the split — sessions re-issued the whole list. ``next=`` now shows
    the same call re-issued verbatim in batches of BATCH_ID_CAP."""
    handler = GripeHandler(hub=hub)
    ids = _batch(*range(1, BATCH_ID_CAP + 11))
    with pytest.raises(BadInput) as exc:
        handler.get(id=ids)
    nxt = str(exc.value.next)
    assert f'"id": {json.dumps(ids[:BATCH_ID_CAP])}' in nxt
    assert f'"id": {json.dumps(ids[BATCH_ID_CAP:])}' in nxt
    assert "; " in nxt


def test_list_id_refused_cleanly_elsewhere(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    handler = AnkiHandler(hub=hub)
    with pytest.raises(BadInput, match="does not take id=") as refused:
        handler.get(id=_batch(1, 2))
    assert "gripe" in str(refused.value.next) and "memory" in str(refused.value.next)
    assert 'get {"path": "anki/get", "id": 1}' in str(refused.value.next)
    assert 'search {"t": "anki"' in str(refused.value.next)
    assert "take id=[...]: " in str(refused.value.next)
    assert "anki" not in str(refused.value.next).split("take id=[...]: ")[1]
    # A non-batch kind's link still refuses a list.
    with pytest.raises(BadInput, match="does not take id="):
        handler.link(id=_batch(1, 2), target="anki:3")
    tag_refused = runtime_with_store.dispatch(
        "tag", {"kind": "quest", "id": [1, 2], "add": ["batch-probe"]}
    )
    assert "quest does not take id=[...]" in tag_refused
    takers = tag_refused.split("take id=[...]: ")[1].splitlines()[0].split(", ")
    assert "anki" in takers and "quest" not in takers


def test_get_batch_memory_renders_full_bodies_in_order(hub: Hub) -> None:
    handler = MemoryHandler(hub=hub)
    first = id_of(handler.put(text="first memory\nlong tail line one").body)
    second = id_of(handler.put(text="second memory\nlong tail line two").body)
    missing = max(first, second) + 100_000
    body = handler.get(id=_batch(second, missing, first)).body
    assert body.startswith("# 3 memory (batch)")
    assert body.index("long tail line two") < body.index(f"me{missing}  not found")
    assert body.index(f"me{missing}  not found") < body.index("long tail line one")
    assert "\n---\n" in body
    assert body.count("Next:") == 1
    assert f"{render_verb('get', 'memory', id=second, extent='fisheye+1hop')}" in body


@pytest.mark.parametrize("stale", ["deleted", "missing", "foreign"])
def test_get_batch_memory_hint_selects_first_live(hub: Hub, stale: str) -> None:
    handler = MemoryHandler(hub=hub)
    first = id_of(handler.put(text="stale memory").body)
    second = id_of(handler.put(text="live memory\nbody to read").body)
    if stale == "deleted":
        handler.delete(id=first)
        stale_id = first
    elif stale == "foreign":
        stale_id = id_of(TodoHandler(hub=hub).put(text="foreign batch row").body)
    else:
        stale_id = max(first, second) + 100_000
    body = handler.get(id=_batch(stale_id, second)).body
    assert f"{render_verb('get', 'memory', id=second, extent='fisheye+1hop')}" in body
    assert f'get {{"path": "memory/get", "id": {stale_id}' not in body
    assert "body to read" in handler.eye(id=second, extent="fisheye+1hop").body


def test_get_batch_memory_without_live_rows_omits_next(hub: Hub) -> None:
    handler = MemoryHandler(hub=hub)
    first = id_of(handler.put(text="retired memory").body)
    handler.delete(id=first)
    foreign = id_of(TodoHandler(hub=hub).put(text="foreign batch row").body)
    missing = max(first, foreign) + 100_000
    body = handler.get(id=_batch(first, missing, foreign)).body
    assert f"me{first}  deleted" in body
    assert f"me{missing}  not found" in body
    assert f"me{foreign}  not found" in body
    assert "Next:" not in body


def test_get_batch_memory_dedupes_title_echo(hub: Hub) -> None:
    """gr504805: bodies whose first line repeats the title (digests,
    one-liners) must not print that text twice per batch block."""
    handler = MemoryHandler(hub=hub)
    first = id_of(handler.put(text="# Digest heading\n\nDigest body text").body)
    second = id_of(handler.put(text="one liner body").body)
    body = handler.get(id=_batch(first, second)).body
    assert body.count("Digest heading") == 1
    assert "Digest body text" in body
    assert body.count("one liner body") == 1


def test_tag_batch_memory_is_one_transaction(hub: Hub) -> None:
    handler = MemoryHandler(hub=hub)
    ids: list[str | int] = [
        id_of(handler.put(text=f"tag batch {i}").body) for i in range(2)
    ]
    body = handler.tag(id=ids, add=["batch-probe"]).body
    assert "tagged 2 memory" in body
    assert all("batch-probe" in _tags(handler.store, int(rid)) for rid in ids)


def test_get_batch_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    _handler, ids = _gripes(hub, 2)
    body = runtime_with_store.dispatch("get", {"kind": "gripe", "id": ids})
    assert "# 2 gripe (batch)" in body
    assert "[error" not in body


# ── tag ────────────────────────────────────────────────────────────


def test_tag_batch_gripe_applies_to_all_with_per_id_lines(hub: Hub) -> None:
    handler, ids = _gripes(hub, 3)
    body = handler.tag(id=_batch(*ids), add=["STATUS:triaged", "PRIO:high"]).body
    assert body.startswith("tagged 3 gripe in one transaction")
    lines = body.splitlines()[1:]
    assert [ln.split(":")[0] for ln in lines] == [f"gr{i}" for i in ids]
    for rid in ids:
        assert "STATUS:triaged" in _tags(handler.store, rid)
        ref = handler.store.get_ref(kind="gripe", id=rid)
        assert ref is not None and ref.prio is not None


def test_tag_batch_one_bad_id_rolls_back_all(hub: Hub) -> None:
    handler, ids = _gripes(hub, 3)
    missing = max(ids) + 100_000
    with pytest.raises(NotFound, match=f"gr{missing}: .*rolled back, nothing applied"):
        handler.tag(id=_batch(*ids, missing), add=["STATUS:triaged", "PRIO:high"])
    for rid in ids:
        tags = _tags(handler.store, rid)
        assert "STATUS:open" in tags and "STATUS:triaged" not in tags
        ref = handler.store.get_ref(kind="gripe", id=rid)
        assert (
            ref is not None and ref.prio is None
        )  # set_prio ran outside tx(), still undone


def test_tag_batch_todo_prio_and_open_tag(hub: Hub) -> None:
    handler = TodoHandler(hub=hub)
    ids = [rid for i in range(2) if (rid := handler.put(text=f"batch todo {i}").ref_id)]
    body = handler.tag(id=_batch(*ids), add=["context:batch"], prio=2).body
    assert "tagged 2 todo" in body
    for rid in ids:
        assert "context:batch" in _tags(handler.store, rid)
        ref = handler.store.get_ref(kind="todo", id=rid)
        assert ref is not None and ref.prio == 2


def test_tag_batch_alert_resolve_syncs_column(store: Store, hub: Hub) -> None:
    a, _ = raise_alert_row(store, source="s", fingerprint="fp-1", title="one")
    b, _ = raise_alert_row(store, source="s", fingerprint="fp-2", title="two")
    AlertHandler(hub=hub).tag(
        id=_batch(a, b), add=[STATE_RESOLVED], remove=[STATE_OPEN]
    )
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT resolved_at FROM refs WHERE ref_id = ANY(%s)", ([a, b],)
        ).fetchall()
    assert len(rows) == 2 and all(r[0] is not None for r in rows)
    assert STATE_RESOLVED in _tags(store, a) and STATE_OPEN not in _tags(store, b)


def test_tag_batch_rejects_bad_tag_before_any_write(hub: Hub) -> None:
    handler, ids = _gripes(hub, 2)
    with pytest.raises(BadInput):
        handler.tag(id=_batch(*ids), add=["STATUS:bogus"])
    for rid in ids:
        assert "STATUS:open" in _tags(handler.store, rid)


def test_tag_batch_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    handler, ids = _gripes(hub, 2)
    body = runtime_with_store.dispatch(
        "tag", {"kind": "gripe", "id": ids, "add": ["STATUS:triaged"]}
    )
    assert "tagged 2 gripe" in body and "[error" not in body
    assert all("STATUS:triaged" in _tags(handler.store, rid) for rid in ids)


# ── get with view= mapped over the batch ───────────────────────────


def test_get_batch_view_alert_detail(store: Store, hub: Hub) -> None:
    a, _ = raise_alert_row(store, source="s", fingerprint="fp-da", title="alert A")
    b, _ = raise_alert_row(store, source="s", fingerprint="fp-db", title="alert B")
    body = AlertHandler(hub=hub).get(id=_batch(a, b), view="detail").body
    assert body.startswith("# 2 alert (batch, view='detail')")
    assert f"# alert {a} [open]" in body and f"# alert {b} [open]" in body
    assert "fingerprint: fp-da" in body and "severity:" in body


def test_get_batch_view_gripe_comments_and_missing(hub: Hub) -> None:
    handler, ids = _gripes(hub, 2)
    handler.put(id=ids[0], text="note on first")
    missing = max(ids) + 100_000
    body = handler.get(id=_batch(ids[0], missing, ids[1]), view="comments").body
    assert body.startswith("# 3 gripe (batch, view='comments')")
    assert "note on first" in body
    assert f"gr{missing}  not found" in body


def test_get_batch_view_pages_whole_blocks(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr515524: a batch view join that would overflow the fold emits the
    whole per-id blocks that fit and names the unread ids as the next
    call — never a mid-text cut behind a more() cursor."""
    monkeypatch.setattr("precis.handlers._numeric_ref.GRIPE_EXPORT_PAGE_BYTES", 3500)
    handler = GripeHandler(hub=hub)
    ids = [
        id_of(handler.put(text=f"paged batch {i}\n" + "x" * 1200).body)
        for i in range(4)
    ]
    resp = handler.get(id=_batch(*ids), view="full")
    body = resp.body
    assert body.startswith("# gripes 1-2 of 4 (batch, view='full')")
    assert f"# gripe {ids[0]}" in body and f"# gripe {ids[1]}" in body
    assert f"# gripe {ids[2]}" not in body and f"# gripe {ids[3]}" not in body
    assert (
        f"2 more — next: {render_verb('get', 'gripe', id=[ids[2], ids[3]], view='full')}"
        in body
    )
    assert resp.result_count == 2
    # The named continuation is the remaining ids verbatim — re-issuing
    # it returns them whole, no cursor needed.
    rest = handler.get(id=_batch(ids[2], ids[3]), view="full").body
    assert rest.startswith("# gripes 1-2 of 2 (batch, view='full')")
    assert f"# gripe {ids[2]}" in rest and f"# gripe {ids[3]}" in rest
    assert "more — next:" not in rest


def test_get_batch_view_stated_max_bytes_pages_past_frame(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr676312: a caller-stated ``args={'max_bytes': N}`` on a batch
    view read pages the blocks at the stated size, and the ``next:``
    cursor re-states the bound so a continuation keeps it."""
    from precis._result_budget import body_bytes

    # The gripe cohort export path pages at its own cap (covered below);
    # this test pins the shared per-block pager.
    monkeypatch.setattr(GripeHandler, "cohort_read", False)
    handler = GripeHandler(hub=hub)
    ids = [
        id_of(handler.put(text=f"stated page {i}\n" + "y" * 3000).body)
        for i in range(3)
    ]
    # Measure the batch's own blocks: a batch block can carry framing
    # the singleton read does not.
    whole = body_bytes(handler.get(id=_batch(*ids), view="full", max_bytes=10**6).body)
    block = whole // 3
    three = 768 + 2 * block + block // 2
    # Frame cap sized to admit exactly one block: the rest ride the
    # cursor without the stated bound.
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", str(block + block // 2 + 768))
    resp = handler.get(id=_batch(*ids), view="full")
    assert "2 more — next:" in resp.body
    assert f"# gripe {ids[1]}" not in resp.body
    # A stated bound sized to admit exactly two blocks: two show, the
    # third rides a cursor that re-states the acknowledgement.
    resp = handler.get(id=_batch(*ids), view="full", max_bytes=three)
    body = resp.body
    assert f"# gripe {ids[0]}" in body and f"# gripe {ids[1]}" in body
    assert f"# gripe {ids[2]}" not in body
    assert (
        f"1 more — next: {render_verb('get', 'gripe', id=[ids[2]], view='full', max_bytes=three)}"
        in body
    )
    # Garbage refuses the same way the chokepoint refuses it.
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="positive integer"):
        handler.get(id=_batch(*ids), view="full", max_bytes="lots")


def test_get_batch_view_cohort_export_honours_stated_max_bytes(hub: Hub) -> None:
    """gr676312: the gripe cohort export pages at the stated bound too."""
    from precis._result_budget import body_bytes

    handler = GripeHandler(hub=hub)
    ids = [
        id_of(handler.put(text=f"export page {i}\n" + "z" * 3000).body)
        for i in range(3)
    ]
    one = body_bytes(handler.get(id=ids[0], view="full").body)
    stated = 2 * one + 900
    resp = handler.get(id=_batch(*ids), view="full", max_bytes=stated)
    assert resp.stated_max_bytes == stated
    assert resp.result_count is not None and resp.result_count < 3
    assert f'"max_bytes": {stated}' in resp.body


def test_get_batch_view_unknown_view_raises(hub: Hub) -> None:
    handler, ids = _gripes(hub, 1)
    with pytest.raises(Unsupported, match="unknown view"):
        handler.get(id=_batch(*ids), view="bogus")


def test_get_batch_view_raw_base_view(hub: Hub) -> None:
    handler, ids = _gripes(hub, 1)
    body = handler.get(id=_batch(*ids), view="raw").body
    assert "batch, view='raw'" in body


def test_get_batch_view_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    _handler, ids = _gripes(hub, 2)
    body = runtime_with_store.dispatch(
        "get", {"kind": "gripe", "id": ids, "view": "raw"}
    )
    assert "batch, view='raw'" in body and "[error" not in body


def test_get_batch_comments_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    # gr492451: the full MCP path, not just the handler, for the
    # gripe-only ``comments`` view over a batch.
    handler, ids = _gripes(hub, 2)
    handler.put(id=ids[1], text="note on second")
    body = runtime_with_store.dispatch(
        "get", {"kind": "gripe", "id": ids, "view": "comments"}
    )
    assert "batch, view='comments'" in body and "[error" not in body
    assert "note on second" in body


# ── gr552235: list route before single-id view branches ────────────


def test_get_batch_view_job_single_id_views(store: Store, hub: Hub) -> None:
    """gr552235: job's single-id get views refused ``id=[...]`` with
    'takes one integer or handle' while the refusal's own ``next=``
    named get as a list-taker — the list route now runs first and the
    view maps one block per id."""
    handler = JobHandler(hub=hub)
    a = store.insert_ref(kind="job", slug=None, title="job one")
    b = store.insert_ref(kind="job", slug=None, title="job two")
    body = handler.get(id=_batch(a.id, b.id), view="transcript").body
    assert body.startswith("# 2 job (batch, view='transcript')")
    assert f"job {a.id} has no recorded transcript" in body
    assert f"job {b.id} has no recorded transcript" in body


def test_get_batch_view_job_sha_stays_builds_only(store: Store, hub: Hub) -> None:
    a = store.insert_ref(kind="job", slug=None, title="job")
    with pytest.raises(BadInput, match="/builds") as exc:
        JobHandler(hub=hub).get(id=_batch(a.id), view="transcript", sha="abc123")
    assert 'get {"path": "job/get", "id": "/builds"' in str(exc.value.next)


def test_get_batch_view_gripe_comment_selectors_forward(hub: Hub) -> None:
    """gr552235: ``args={'comment': K}``/``{'comments': K}`` on a batch
    used to drop silently — they window every block now."""
    handler, ids = _gripes(hub, 2)
    for i in range(3):
        handler.put(id=ids[0], text=f"c{i} on first")
    handler.put(id=ids[1], text="only on second")
    body = handler.get(id=_batch(*ids), view="comments", comments=1).body
    assert "c2 on first" in body and "c0 on first" not in body
    assert "only on second" in body


def test_get_batch_bare_comment_selector_reads_as_comments(hub: Hub) -> None:
    """gr552235 + gr523120: a comment selector on a bare batch get has
    the same one reading as a singleton — view='comments'."""
    handler, ids = _gripes(hub, 1)
    handler.put(id=ids[0], text="the note")
    resp = handler.get(id=_batch(*ids), comment=1)
    assert resp.body.startswith("interpreted: ")
    assert "batch, view='comments'" in resp.body
    assert "the note" in resp.body


# ── link fan-in (``id=[...]``) ──────────────────────────────────────


def _memories(hub: Hub, n: int) -> tuple[MemoryHandler, list[int]]:
    handler = MemoryHandler(hub=hub)
    return handler, [id_of(handler.put(text=f"link batch {i}").body) for i in range(n)]


def _out_links(store: Store, ref_id: int) -> list[tuple[int, str]]:
    return [
        (lk.dst_ref_id, lk.relation) for lk in store.links_for(ref_id, direction="out")
    ]


def test_link_batch_fans_in_one_target(hub: Hub) -> None:
    handler, ids = _memories(hub, 3)
    target = id_of(handler.put(text="the shared target").body)
    body = handler.link(
        id=_batch(*ids), target=f"memory:{target}", rel="qualifies"
    ).body
    assert body == (
        f"linked 3 memory -> memory:{target} [qualifies] in one transaction"
    )
    for rid in ids:
        assert _out_links(handler.store, rid) == [(target, "qualifies")]


def test_link_batch_one_bad_id_rolls_back_all(hub: Hub) -> None:
    handler, ids = _memories(hub, 2)
    target = id_of(handler.put(text="target").body)
    missing = max(*ids, target) + 100_000
    with pytest.raises(NotFound, match="rolled back, nothing applied"):
        handler.link(id=_batch(*ids, missing), target=f"memory:{target}")
    for rid in ids:
        assert not _out_links(handler.store, rid)


def test_link_batch_remove_and_bad_mode(hub: Hub) -> None:
    handler, ids = _memories(hub, 2)
    target = id_of(handler.put(text="target").body)
    handler.link(id=_batch(*ids), target=f"memory:{target}")
    body = handler.link(id=_batch(*ids), target=f"memory:{target}", mode="remove").body
    assert body.startswith("unlinked 2 memory")
    assert "[" not in body  # no rel= → no relation claimed in the ack
    for rid in ids:
        assert not _out_links(handler.store, rid)
    with pytest.raises(BadInput, match="'add' or 'remove'"):
        handler.link(id=_batch(*ids), target=f"memory:{target}", mode="bogus")


def test_link_batch_requires_target_and_caps(hub: Hub) -> None:
    handler, ids = _memories(hub, 1)
    with pytest.raises(BadInput, match="requires target="):
        handler.link(id=_batch(*ids))
    with pytest.raises(BadInput, match=f"at most {BATCH_ID_CAP}"):
        handler.link(id=_batch(*range(BATCH_ID_CAP + 1)), target="memory:1")


def test_link_batch_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    handler, ids = _memories(hub, 2)
    target = id_of(handler.put(text="shared target").body)
    body = runtime_with_store.dispatch(
        "link",
        {
            "kind": "memory",
            "id": ids,
            "target": f"memory:{target}",
            "rel": "related-to",
        },
    )
    assert "linked 2 memory" in body and "[error" not in body
    for rid in ids:
        assert _out_links(handler.store, rid) == [(target, "related-to")]


# ── edit ───────────────────────────────────────────────────────────


def test_edit_batch_gripe_retitles_all(hub: Hub) -> None:
    # gr514482: edit took id=[...] as a refusal while get/tag/link
    # already batched — now the same one-transaction shape.
    handler, ids = _gripes(hub, 3)
    body = handler.edit(id=_batch(*ids), title="Area: one retitle").body
    assert body.startswith("edited 3 gripe in one transaction")
    lines = body.splitlines()[1:]
    assert [ln.split(":")[0] for ln in lines] == [f"gr{i}" for i in ids]
    for rid in ids:
        ref = handler.store.get_ref(kind="gripe", id=rid)
        assert ref is not None and ref.title == "Area: one retitle"


def test_edit_batch_one_bad_id_rolls_back_all(hub: Hub) -> None:
    handler, ids = _gripes(hub, 2)
    missing = max(ids) + 100_000
    with pytest.raises(NotFound, match="rolled back, nothing applied"):
        handler.edit(id=_batch(*ids, missing), title="Area: retitle")
    for rid in ids:
        ref = handler.store.get_ref(kind="gripe", id=rid)
        assert ref is not None and "batch gripe" in (ref.title or "")


def test_edit_batch_memory_replaces_bodies(hub: Hub) -> None:
    handler = MemoryHandler(hub=hub)
    ids = [id_of(handler.put(text=f"old body {i}").body) for i in range(2)]
    body = handler.edit(id=_batch(*ids), mode="replace", text="the new body").body
    assert body.startswith("edited 2 memory in one transaction")
    for rid in ids:
        assert "the new body" in handler.get(id=rid).body


def test_edit_batch_carries_dependants_lines(hub: Hub) -> None:
    """Review td681243 / gr626866: the per-id first-line trim dropped
    the ``dependants:`` ack every real edit appends — it now rides
    indented under the id's outcome line."""
    handler = MemoryHandler(hub=hub)
    m1 = id_of(handler.put(text="first cited note").body)
    m2 = id_of(handler.put(text="second uncited note").body)
    dep = handler.store.insert_ref(
        kind="finding", slug=None, title="claim relying on m1"
    ).id
    handler.store.add_link(src_ref_id=dep, dst_ref_id=m1, relation="cites")
    body = handler.edit(id=_batch(m1, m2), mode="replace", text="new body").body
    assert body.startswith("edited 2 memory in one transaction")
    # the cited memory reports its dependant, the plain one reports 0 —
    # neither line may silently vanish.
    assert "dependants: 1 shown of 1" in body
    assert "dependants: 0 shown of 0" in body


def test_edit_batch_dry_run_keeps_dependants_block(hub: Hub) -> None:
    """The batch's dry-run previews likewise carry their
    ``## Dependants`` block, indented under each per-id outcome."""
    handler = MemoryHandler(hub=hub)
    m1 = id_of(handler.put(text="alpha one").body)
    m2 = id_of(handler.put(text="alpha two").body)
    dep = handler.store.insert_ref(
        kind="finding", slug=None, title="claim relying on m1"
    ).id
    handler.store.add_link(src_ref_id=dep, dst_ref_id=m1, relation="cites")
    body = handler.edit(
        id=_batch(m1, m2),
        mode="find-replace",
        find="alpha",
        text="omega",
        dry_run=True,
    ).body
    assert body.count("## Dependants") == 2
    assert f"fi{dep}" in body
    # nothing written: the bodies keep their alpha
    for rid in (m1, m2):
        assert "alpha" in handler.get(id=rid).body


def test_edit_batch_todo_retitles_all(hub: Hub) -> None:
    handler = TodoHandler(hub=hub)
    ids = [rid for i in range(2) if (rid := handler.put(text=f"batch todo {i}").ref_id)]
    body = handler.edit(id=_batch(*ids), mode="replace", text="one new title").body
    assert body.startswith("edited 2 todo in one transaction")
    for rid in ids:
        ref = handler.store.get_ref(kind="todo", id=rid)
        assert ref is not None and ref.title == "one new title"


def test_edit_batch_finding_rewrites_bodies(store: Store, hub: Hub) -> None:
    handler, ids = _findings(store, hub, 2)
    body = handler.edit(
        id=_batch(*ids), mode="replace", text="the corrected claim"
    ).body
    assert body.startswith("edited 2 finding in one transaction")
    for rid in ids:
        assert "the corrected claim" in handler.get(id=rid).body


def test_edit_batch_refusals(hub: Hub) -> None:
    handler, _ids = _gripes(hub, 1)
    with pytest.raises(BadInput, match="empty"):
        handler.edit(id=[], title="x")
    with pytest.raises(BadInput, match=f"at most {BATCH_ID_CAP}"):
        handler.edit(id=_batch(*range(1, BATCH_ID_CAP + 2)), title="x")
    # batch_ids doesn't grant the verb — alert has no edit at all.
    with pytest.raises(Unsupported, match="does not support edit"):
        AlertHandler(hub=hub).edit(id=_batch(1, 2))
    # A non-batch numeric kind with edit refuses the list cleanly.
    list_id: Any = _batch(
        1, 2
    )  # quest's edit signature has no list arm — that's the point
    with pytest.raises(BadInput, match="got list"):
        QuestHandler(hub=hub).edit(id=list_id, text="x")


def test_edit_batch_through_dispatch(
    runtime_with_store: PrecisRuntime, hub: Hub
) -> None:
    _handler, ids = _gripes(hub, 2)
    body = runtime_with_store.dispatch(
        "edit", {"kind": "gripe", "id": ids, "title": "Area: via dispatch"}
    )
    assert "edited 2 gripe" in body and "[error" not in body


# ── store.atomic ───────────────────────────────────────────────────


def test_store_atomic_joins_self_connected_ops(store: Store) -> None:
    """Ops that open their own pooled connection run inside the scope's
    transaction: an exception after them undoes their writes."""
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="memory", slug=None, title="atomic probe", conn=conn
        )
    with pytest.raises(RuntimeError, match="boom"), store.atomic():
        store.set_prio(ref.id, 3)
        store.add_tag(ref.id, Tag.open("atomic-probe"), set_by="agent")
        raise RuntimeError("boom")
    fetched = store.get_ref(kind="memory", id=ref.id)
    assert fetched is not None and fetched.prio is None
    assert "atomic-probe" not in _tags(store, ref.id)
    with store.atomic():
        store.set_prio(ref.id, 4)
    fetched = store.get_ref(kind="memory", id=ref.id)
    assert fetched is not None and fetched.prio == 4


# ── edit id=[...] uniform across kinds (gr514482) ──────────────────


def test_edit_id_list_every_handler_declares_a_mode(store: Store) -> None:
    """Parity guard over the real registry: every kind exposing ``edit``
    declares ``edit_id_list`` explicitly — ``'native'`` / ``'repeat'`` /
    ``'refuse'``. ``None`` means undeclared and fails here, so a new
    kind that adds ``edit`` must pick a policy. ``'native'`` means its
    ``edit`` really declares a list-taking ``id``; ``'repeat'`` and
    ``'refuse'`` mean it doesn't (the dispatcher owns the list path)."""
    full = boot(store=store)
    problems: list[str] = []
    for kind in sorted(full.handlers):
        handler = full.handlers[kind]
        mode = handler.edit_id_list
        if mode not in (None, "native", "repeat", "refuse"):
            problems.append(f"{kind}: edit_id_list={mode!r}")
            continue
        if not handler.spec.supports("edit"):
            continue
        if mode is None:
            problems.append(f"{kind}: exposes edit but edit_id_list is unset")
            continue
        param = inspect.signature(handler.edit).parameters.get("id")
        ann = str(param.annotation) if param is not None else "<no id param>"
        if mode == "native" and "list" not in ann:
            problems.append(f"{kind}: 'native' but edit(id: {ann})")
        if mode in ("repeat", "refuse") and "list" in ann:
            problems.append(f"{kind}: {mode!r} but edit(id: {ann})")
    assert not problems, problems


def test_edit_id_list_repeat_folder_through_dispatch(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A scalar-id kind whose edit is store-backed gets the dispatcher's
    per-id repeat — one transaction, per-id outcome lines."""
    a = store.insert_ref(kind="folder", slug=None, title="fold a", meta={})
    b = store.insert_ref(kind="folder", slug=None, title="fold b", meta={})
    body = runtime_with_store.dispatch(
        "edit", {"kind": "folder", "id": [a.id, b.id], "text": "renamed"}
    )
    assert "[error" not in body
    assert body.startswith("edited 2 folder in one transaction")
    for rid in (a.id, b.id):
        ref = store.get_ref(kind="folder", id=rid)
        assert ref is not None and ref.title == "renamed"


def test_edit_id_list_repeat_rolls_back_all(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """One bad id aborts the whole repeat — the surviving id keeps its
    old title (the per-id writes joined ``store.atomic()``)."""
    a = store.insert_ref(kind="folder", slug=None, title="keep a", meta={})
    missing = a.id + 100_000
    body = runtime_with_store.dispatch(
        "edit", {"kind": "folder", "id": [a.id, missing], "text": "renamed"}
    )
    assert "[error" in body
    assert "rolled back, nothing applied" in body
    ref = store.get_ref(kind="folder", id=a.id)
    assert ref is not None and ref.title == "keep a"


def test_edit_id_list_repeat_keeps_full_per_id_body(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A draft ``dry_run`` list edit shows each chunk's proposed diff —
    the diff lives below the reply's first line, which is all the old
    one-line-per-id shape kept (gripe:285774)."""
    proj = store.insert_ref(kind="todo", slug=None, title="proj", meta={}).id
    ref, _title = store.drafts.create_draft(name="dryb", title="T", project_ref_id=proj)
    a, b = (
        store.drafts.add_chunks(
            ref_id=ref.id, chunk_kind="paragraph", text=t, at={"last": True}
        )[0].dc
        for t in ("alpha body", "beta body")
    )
    body = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "draft",
            "id": [a, b],
            "find": "body",
            "text": "corpse",
            "dry_run": True,
        },
    )
    assert "[error" not in body
    assert body.startswith("edited 2 draft in one transaction")
    assert f"{a}:" in body and f"{b}:" in body
    assert "-alpha body" in body and "+alpha corpse" in body
    assert "-beta body" in body and "+beta corpse" in body


def test_edit_id_list_repeat_dedupes_and_caps(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    a = store.insert_ref(kind="folder", slug=None, title="fold d", meta={})
    body = runtime_with_store.dispatch(
        "edit", {"kind": "folder", "id": [a.id, a.id], "text": "once"}
    )
    assert "[error" not in body
    assert body.startswith("edited 1 folder in one transaction")
    body = runtime_with_store.dispatch(
        "edit",
        {"kind": "folder", "id": list(range(BATCH_ID_CAP + 1)), "text": "x"},
    )
    assert "[error" in body
    assert f"at most {BATCH_ID_CAP}" in body
    # gr547806: the refusal names the batched split, not just the cap.
    assert f'"id": {json.dumps(list(range(BATCH_ID_CAP)))}' in body


def test_edit_id_list_repeat_dedupes_spelling_variants(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``fo5`` == ``FO5`` == ``5`` == ``'5'`` == ``'folder:5'`` — every
    spelling of one ref collapses to a single edit; a second find-
    replace pass would fail and roll the whole batch back."""
    a = store.insert_ref(kind="folder", slug=None, title="fold v", meta={})
    ids: list[Any] = [
        a.id,
        str(a.id),
        f"fo{a.id}",
        f"FO{a.id}",
        f"folder:{a.id}",
    ]
    body = runtime_with_store.dispatch(
        "edit", {"kind": "folder", "id": ids, "text": "once"}
    )
    assert "[error" not in body
    assert body.startswith("edited 1 folder in one transaction")


def test_edit_id_list_refused_on_structure(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr514482 ruling: structure's per-design in-process relax is too
    long for one transaction, so a list refuses naming the per-id call —
    before any handler work runs."""
    body, is_error = runtime_with_store.dispatch_with_status(
        "edit", {"kind": "structure", "id": ["d1", "d2"]}
    )
    assert is_error
    assert "one id= at a time" in body
    assert "call it once per id" in body


def test_edit_id_list_refused_on_file_kind(store: Store, tmp_path: Path) -> None:
    """File-backed kinds can't honour the rollback claim, so their
    ``edit_id_list='refuse'`` turns a list into a BadInput naming the
    per-id call — never a silent first-ref edit."""
    runtime = PrecisRuntime(
        config=PrecisConfig(), hub=boot(store=store, precis_root=str(tmp_path))
    )
    (tmp_path / "a.md").write_text("# A\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# B\n", encoding="utf-8")
    body, is_error = runtime.dispatch_with_status(
        "edit",
        {
            "kind": "markdown",
            "id": ["a", "b"],
            "mode": "find-replace",
            "find": "A",
            "text": "X",
        },
    )
    assert is_error
    assert "one id= at a time" in body
    assert "call it once per id" in body
    assert 'create {"path": "markdown/edit", "id": "a"' in body
    assert "# A" in (tmp_path / "a.md").read_text(encoding="utf-8")


def test_batch_tag_prefixes(hub: Hub) -> None:
    handler, ids = _gripes(hub, 2)
    for rid in ids:
        for tag in ("thread:x", "fix:code", "cluster:y"):
            handler.store.add_tag(rid, Tag.open(tag), set_by="system")
    assert "[thread:x]" not in handler.get(id=_batch(*ids)).body
    body = handler.get(id=_batch(*ids), tag_prefixes="thread,fix").body
    assert body.count("[thread:x]") == 2
    assert body.count("[fix:code]") == 2
    assert "[cluster:y]" not in body
    assert "[thread:x]" not in handler.get(id=_batch(*ids)).body


@pytest.mark.parametrize("handler_type", [GripeHandler, MemoryHandler])
@pytest.mark.parametrize("view", ["list", "ids"])
def test_batch_list_view_300(hub: Hub, handler_type: Any, view: str) -> None:
    handler = handler_type(hub=hub)
    first = id_of(handler.put(text="compact first\nbody detail").body)
    deleted = id_of(handler.put(text="compact deleted").body)
    handler.delete(id=deleted, reason="batch test")
    other = id_of(TodoHandler(hub=hub).put(text="foreign kind").body)
    missing = first + 100_000
    ids = [first, deleted, other, *range(missing, missing + 117)]
    lines = handler.get(id=ids, view=view).body.splitlines()
    assert len(lines) == 120
    prefix = "gr" if handler_type is GripeHandler else "me"
    assert [line.split()[0] for line in lines] == [f"{prefix}{rid}" for rid in ids]
    assert lines[1] == f"{prefix}{deleted}  deleted"
    assert lines[2] == f"{prefix}{other}  not found"
    assert lines[3] == f"{prefix}{missing}  not found"
    assert ("compact first" in lines[0]) == (view == "list")
    assert "body detail" not in "\n".join(lines)
    assert (
        len(
            handler.get(
                id=list(range(missing, missing + 300)), view=view
            ).body.splitlines()
        )
        == 300
    )


@pytest.mark.parametrize("handler_type", [GripeHandler, MemoryHandler])
def test_batch_default_cap_still_50(hub: Hub, handler_type: Any) -> None:
    handler = handler_type(hub=hub)
    with pytest.raises(BadInput, match="at most 50"):
        handler.get(id=list(range(1, 52)))
    for view in ("list", "ids"):
        with pytest.raises(BadInput, match="at most 300") as exc:
            handler.get(id=list(range(1, 302)), view=view)
        assert f'"view": "{view}"' in str(exc.value.next)


def test_batch_list_tag_prefixes(hub: Hub) -> None:
    handler, ids = _gripes(hub, 1)
    handler.tag(id=ids[0], add=["topic:compact", "project:batch"])
    body = handler.get(id=_batch(*ids), view="list", tag_prefixes="topic").body
    assert "compact" in body and "project:batch" not in body
    assert (
        "compact"
        not in handler.get(id=_batch(*ids), view="list", tag_prefixes="other").body
    )


def test_get_batch_view_titles_pages_whole_entries_through_dispatch(
    runtime_with_store: PrecisRuntime,
    store: Store,
    hub: Hub,
) -> None:
    # gr685126 review: 50 x 500-char titles overflow the runtime's
    # 24,576-byte cap; the view pages whole entries and names the rest.
    from precis.handlers.finding import FindingHandler

    _handler = FindingHandler(hub=hub)
    ids = [
        store.insert_ref(kind="finding", slug=None, title=f"{i:02d}" + "E" * 498).id
        for i in range(50)
    ]
    body = runtime_with_store.dispatch(
        "get", {"kind": "finding", "id": ids, "view": "titles"}
    )
    assert 'more — next: get {"path": "finding/get", "id": [' in body
    shown = [i for i in ids if f"fi{i}  " in body.split("more — next")[0]]
    assert 0 < len(shown) < 50
    rest_part = body.split('"id": [', 1)[1].split("]", 1)[0]
    assert rest_part == ", ".join(str(i) for i in ids[len(shown) :])
    assert all("E" * 498 in ln for ln in body.splitlines() if ln.startswith("fi"))


def _big_gripes(hub: Hub, n: int, size: int = 2000) -> tuple[GripeHandler, list[int]]:
    handler = GripeHandler(hub=hub)
    return handler, [
        id_of(handler.put(text=f"big {i}\n" + "x" * size).body) for i in range(n)
    ]


def test_batch_view_packs_to_budget(hub: Hub) -> None:
    handler, ids = _big_gripes(hub, 10)
    seen: list[int] = []
    call: list[int] = ids
    first = True
    for _ in range(10):
        body = handler.get(id=_batch(*call), view="full").body
        blocks = body.count("# gripe ")
        if first:
            assert blocks >= 8
            first = False
        assert "chars cut" not in body
        seen += [i for i in call if f"# gripe {i}\n" in body]
        if "more — next:" not in body:
            break
        tail = body.rsplit('"id": [', 1)[1].split("]")[0]
        call = [int(x) for x in tail.split(",")]
    assert seen == ids


def test_batch_full_blocks_are_uncut(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    gid = id_of(handler.put(text="long\n" + "b" * 6000).body)
    for i in range(8):
        handler.put(id=gid, text=f"comment {i} " + "c" * 300)
    batch = handler.get(id=_batch(gid, gid), view="full").body
    assert "b" * 6000 in batch
    assert "chars cut" not in batch and "elided" not in batch
    for i in range(8):
        assert f"comment {i} " in batch
    single = handler.get(id=gid, view="full").body
    assert "chars cut" in single or "elided" in single


def _cursor(body: str, prefix: str) -> dict[str, Any]:
    line = next(line for line in body.splitlines() if line.startswith(prefix))
    rest = line[len(prefix) :]
    found = extract(rest)
    assert found, line
    (start, end), *_ = found[0]
    _verb, kwargs = parse_hint(rest[start:end])
    return kwargs


def test_stated_gripe_block_cursor_replays_at_the_same_bound(
    hub: Hub, runtime_with_store: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = GripeHandler(hub=hub)
    large = "🍎" * 2400
    first = id_of(handler.put(text="oversized with a bound\n" + large).body)
    second = id_of(handler.put(text="separate tail").body)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "1700")
    cap = 4500
    body = core.get(
        kind="gripe", id=_batch(first, second), view="full", args={"max_bytes": cap}
    )
    prefix = f"… gripe block truncated — rest of gr{first}: "
    assert isinstance(body, str), body
    tail = _cursor(body, "1 more — next: ")
    assert tail["id"] == [second]
    assert tail["args"] == {"max_bytes": cap}

    seen = ""
    offset = 0
    for _ in range(4):
        assert isinstance(body, str), body
        assert len(body.encode("utf-8")) <= cap
        seen += "".join(char for char in body if char == "🍎")
        if prefix not in body:
            break
        cursor = _cursor(body, prefix)
        assert cursor["id"] == [first]
        assert cursor["args"]["max_bytes"] == cap
        assert cursor["args"]["block_offset"] > offset
        offset = cursor["args"]["block_offset"]
        body = core.get(**cursor)
    assert seen == large
    # The batch pager can build a tail while resuming a block. The offset
    # belongs to that block and must never be copied to the tail's IDs.
    resumed = handler._get_batch_view(
        [first, second], view="full", max_bytes=cap, block_offset=offset
    )
    assert _cursor(resumed.body, "1 more — next: ") == tail
    rest = core.get(**tail)
    assert isinstance(rest, str), rest
    assert "separate tail" in rest


def test_cohort_full_view_pages_whole_cohort(
    hub: Hub,
    store: Store,
    runtime_with_store: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler, ids = _big_gripes(hub, 30, size=3000)
    root = store.insert_ref(kind="memory", slug=None, title="cohort scope").id
    for rid in ids:
        handler.tag(id=rid, add=["STATUS:needs_spec"])
        if rid != ids[-2]:
            store.add_link(src_ref_id=rid, dst_ref_id=root, relation="part-of")
    for rid in ids[1:3]:
        handler.put(id=rid, text="Reto 2026-11-14: keep this ruling")
        handler.put(id=rid, text="dup-suggest: omit this comment")
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    search = make_slim_verb("search", core.search)
    scope = {
        "under": f"me{root}",
        "id_min": ids[1],
        "id_max": ids[-2],
        "sort": "recency",
    }
    call: dict[str, Any] = {
        "kind": "gripe",
        "status": "needs_spec",
        "view": "full",
        "args": {**scope, "comments": "rulings"},
    }
    expected = store.list_refs(
        kind="gripe",
        tags=["STATUS:needs_spec"],
        order_by="updated_desc",
        id_min=ids[1],
        id_max=ids[-2],
        include_ref_ids=ids[:-2],
        limit=50,
    )
    seen: list[int] = []
    for _ in range(30):
        body = search(**call)
        assert isinstance(body, str), body
        assert "of 27 · STATUS:needs_spec" in body
        assert "dup-suggest:" not in body
        page_ids = [int(x) for x in re.findall(r"^# gripe (\d+)$", body, re.M)]
        assert page_ids
        assert body.count("x" * 3000) == len(page_ids)
        tag_lines = [line for line in body.splitlines() if line.startswith("tags: ")]
        assert len(tag_lines) == len(page_ids)
        assert all("STATUS:needs_spec" in line for line in tag_lines)
        if ids[1] in page_ids:
            assert "Reto 2026-11-14: keep this ruling" in body
        seen.extend(page_ids)
        if "next: search {" not in body:
            assert "complete" in body.splitlines()
            break
        call = _cursor(body, "next: ")
        assert call["args"]["offset"] == len(seen)
        assert call["args"]["comments"] == "rulings"
        # ``sort`` is a search-level key, so the next call carries it top-level
        assert call["sort"] == scope["sort"]
        assert all(
            call["args"][key] == value for key, value in scope.items() if key != "sort"
        )
    assert seen == [ref.id for ref in expected]


def test_export_fits_utf8_blocks_and_replays_oversized_block(
    hub: Hub, runtime_with_store: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = GripeHandler(hub=hub)
    large = "🍎" * 5400
    large_id = id_of(handler.put(text="oversized\n" + large).body)
    handler.put(id=large_id, text="spec: keep this comment")
    small = "é" * 1750
    small_ids = [id_of(handler.put(text=f"small {i}\n" + small).body) for i in range(3)]
    handler.tag(id=[large_id, *small_ids], add=["STATUS:needs_spec"])
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "9000")
    get = core.get
    search = make_slim_verb("search", core.search)
    body = search(
        kind="gripe", status="needs_spec", view="full", args={"comments": "rulings"}
    )
    prefix = f"… gripe block truncated — rest of gr{large_id}: "
    seen = ""
    cohort_cursor = _cursor(body, "next: ")
    for _ in range(5):
        assert isinstance(body, str), body
        assert len(body.encode("utf-8")) <= 9000
        seen += "".join(c for c in body if c == "🍎")
        if prefix not in body:
            assert "spec: keep this comment" in body
            break
        body = get(**_cursor(body, prefix))
    assert seen == large
    body = search(**cohort_cursor)
    assert isinstance(body, str), body
    assert len(body.encode("utf-8")) <= 9000
    assert body.count(small) == 2
    assert "truncated" not in body
    body = search(**_cursor(body, "next: "))
    assert isinstance(body, str), body
    assert body.count(small) == 1
    assert "complete" in body.splitlines()


def test_gripe_cohort_applies_closure_bounds(
    hub: Hub,
    store: Store,
    runtime_with_store: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _handler, ids = _big_gripes(hub, 4)
    for rid in (ids[0], ids[2]):
        store.add_tag(
            rid, Tag.closed("STATUS", "done"), set_by="agent", replace_prefix=True
        )
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    monkeypatch.setattr("precis.handlers._numeric_ref.GRIPE_EXPORT_PAGE_BYTES", 2500)
    search = make_slim_verb("search", core.search)
    body = search(kind="gripe", view="body", args={"closed_since": "2000-01-01"})
    assert isinstance(body, str), body
    assert f"# gripe {ids[2]}\n" in body
    assert "1-1 of 2" in body
    cursor = _cursor(body, "next: ")
    assert "closed_since" in cursor["args"]
    body = search(**cursor)
    assert isinstance(body, str), body
    assert f"# gripe {ids[0]}\n" in body
    assert "2-2 of 2" in body
    assert "complete" in body.splitlines()
    empty = search(kind="gripe", view="body", args={"closed_since": "2999-01-01"})
    assert isinstance(empty, str), empty
    assert "# gripes 0 of 0" in empty
    assert "complete" in empty.splitlines()


def test_rulings_filter_keeps_ruling_and_spec_comments(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    gid = id_of(handler.put(text="ruled\nbody").body)
    handler.put(id=gid, text="Reto 2026-11-14: do it")
    handler.put(id=gid, text="dup-suggest: gr1 maybe")
    handler.put(id=gid, text="spec: build the thing")
    body = handler.get(id=_batch(gid), view="full", comments="rulings").body
    assert "Reto 2026-11-14: do it" in body and "spec: build the thing" in body
    assert "dup-suggest" not in body
    assert "1 comments hidden" in body
