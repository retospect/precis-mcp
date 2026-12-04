"""gripe #39254 — whitespace-in-tag guard + long-yield redirect.

Agent prose (an ``ask-user:``/``halt:`` yield narrative) was leaking into
a tag *value* verbatim. Reto's rule: a tag value carries no whitespace.
The coupling is that ``ask-user:``/``halt:`` are the planner's legitimate
yield mechanism and their values are prose-with-spaces — so the long-yield
redirect (``handlers._tag_redirect``) must run on *every* tag write path
*before* ``Tag.parse_strict``'s whitespace guard, shortening a real yield
to a space-free ``see-chunk-N`` handle. Only a genuinely-malformed
(non-yield) whitespace tag then reaches the reject.

These tests exercise all four write paths:

* ``TodoHandler.put``  (create-time tags)  → redirected
* ``TodoHandler.tag``  (existing todo)     → redirected
* generic ``_create``  (memory put)        → redirected
* generic ``tag``      (memory tag)         → redirected

plus the reject for a non-yield whitespace tag on each family.
"""

from __future__ import annotations

import re

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.memory import MemoryHandler
from precis.handlers.todo import TodoHandler
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.store.types import Tag
from tests.conftest import id_of

# The real prod #39254 shape: single-line prose, no newline, 120–200 chars.
_PROSE = (
    "ask-user:file writes are disabled in the sandbox so I cannot create "
    "the file you asked for; please enable writes or tell me a different "
    "path to use"
)


@pytest.fixture
def todo(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


@pytest.fixture
def memory(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


def _tag_values(store: Store, ref_id: int) -> list[str]:
    return [str(t) for t in store.tags_for(ref_id)]


# ── the #39254 prose is a single-line yield, not multi-line ──────────


def test_prose_shape_is_single_line() -> None:
    """Sanity: the motivating value is a single line (the first-pass
    newline guard would have missed it) but carries spaces (the broadened
    whitespace guard catches / the redirect handles it)."""
    assert "\n" not in _PROSE and "\r" not in _PROSE
    assert " " in _PROSE
    assert 80 < len(_PROSE) < 200  # slips past both the 200-cap and newline guard


# ── TodoHandler.put — create-time tags ───────────────────────────────


def test_put_redirects_long_yield_tag(todo: TodoHandler) -> None:
    """A space-carrying ``ask-user:`` yield supplied at create time is
    redirected to ``ask-user:see-chunk-N`` and the prose lands in a
    ``tag_overflow`` chunk — NOT rejected."""
    resp = todo.put(text="do the thing", tags=[_PROSE])
    ref_id = id_of(resp.body)
    values = _tag_values(todo.store, ref_id)
    handles = [v for v in values if v.startswith("ask-user:")]
    assert handles, values
    assert handles[0].startswith("ask-user:see-chunk-")
    assert " " not in handles[0]
    # The prose is recoverable from the tag_overflow chunk.
    slug = handles[0].split(":", 1)[1]
    resolved = todo.store.drafts.resolve_ask_question(ref_id, slug)
    assert "file writes are disabled" in resolved


def test_put_rejects_nonyield_whitespace_tag(todo: TodoHandler) -> None:
    """A non-yield (non ``ask-user:``/``halt:``) tag carrying whitespace is
    prose and must be rejected with a typed BadInput — the redirect only
    shortens the yield namespaces, so this reaches the guard."""
    with pytest.raises(BadInput, match="whitespace"):
        todo.put(text="do the thing", tags=["topic:carbon capture sweep"])


# ── TodoHandler.tag — existing todo ──────────────────────────────────


def test_tag_redirects_long_yield_tag(todo: TodoHandler) -> None:
    resp = todo.put(text="parent task")
    ref_id = id_of(resp.body)
    todo.tag(id=ref_id, add=[_PROSE])
    handles = [v for v in _tag_values(todo.store, ref_id) if v.startswith("ask-user:")]
    assert handles and handles[0].startswith("ask-user:see-chunk-")
    assert " " not in handles[0]


def test_tag_rejects_nonyield_whitespace_tag(todo: TodoHandler) -> None:
    resp = todo.put(text="parent task")
    ref_id = id_of(resp.body)
    with pytest.raises(BadInput, match="whitespace"):
        todo.tag(id=ref_id, add=["topic:carbon capture"])


# ── generic path (memory) — _create + tag ────────────────────────────


def test_memory_put_redirects_long_yield_tag(memory: MemoryHandler) -> None:
    """The generic ``NumericRefHandler._create`` path (every non-todo
    kind) redirects the yield too."""
    resp = memory.put(text="a note", tags=[_PROSE])
    ref_id = id_of(resp.body)
    handles = [
        v for v in _tag_values(memory.store, ref_id) if v.startswith("ask-user:")
    ]
    assert handles and handles[0].startswith("ask-user:see-chunk-")
    assert " " not in handles[0]
    slug = handles[0].split(":", 1)[1]
    assert "file writes are disabled" in memory.store.drafts.resolve_ask_question(
        ref_id, slug
    )


def test_memory_tag_redirects_long_yield_tag(memory: MemoryHandler) -> None:
    """The generic ``NumericRefHandler.tag`` path redirects the yield."""
    ref_id = id_of(memory.put(text="a note").body)
    memory.tag(id=ref_id, add=[_PROSE])
    handles = [
        v for v in _tag_values(memory.store, ref_id) if v.startswith("ask-user:")
    ]
    assert handles and handles[0].startswith("ask-user:see-chunk-")


def test_memory_put_rejects_nonyield_whitespace_tag(memory: MemoryHandler) -> None:
    with pytest.raises(BadInput, match="whitespace"):
        memory.put(text="a note", tags=["topic:carbon capture"])


# ── gr518632: search-filter whitespace tag names a working call ──────

_SLACK_TAG = "user:Reto Stamm (<@UP4JTH873>, human)"


def test_search_filter_whitespace_tag_names_slugified_retry() -> None:
    """gr518632: an agent pasted a whole Slack mention as a ``tags=``
    filter on ``search(kind='memory')`` and kept resubmitting it — the
    generic "prose is not a tag" message gave no concrete fix. The
    refusal must carry the space-free slug of *their own value* (and the
    prose alternative), the same ``next=`` whatever path validates."""
    with pytest.raises(BadInput, match="whitespace") as exc:
        Tag.normalize_filter([_SLACK_TAG], kind=None)
    hint = str(exc.value.next)
    assert "user:reto-stamm-up4jth873-human" in hint
    assert "q=" in hint  # the prose alternative on the read path


def test_search_filter_whitespace_tag_hint_slug_is_itself_valid() -> None:
    """The suggested slug is a working call, not a trap: it must pass
    the same ``parse_strict`` the caller's retry hits (no whitespace,
    no placeholder brackets, under the length cap)."""
    with pytest.raises(BadInput) as exc:
        Tag.normalize_filter([_SLACK_TAG], kind=None)
    m = re.search(r"'([^']+)'", str(exc.value.next))
    assert m is not None
    assert str(Tag.parse_strict(m.group(1))) == "user:reto-stamm-up4jth873-human"


def test_memory_put_whitespace_tag_names_slugified_retry(
    memory: MemoryHandler,
) -> None:
    """gr518633: the same Slack mention pasted as a ``tags=`` label on
    ``put(kind='memory')`` (12 identical retries) hit the identical
    raise — the write path's refusal must equally name the slugified
    label and the ``text=`` alternative the prose belongs in."""
    with pytest.raises(BadInput, match="whitespace") as exc:
        memory.put(text="a note", tags=[_SLACK_TAG])
    hint = str(exc.value.next)
    assert "user:reto-stamm-up4jth873-human" in hint
    assert "text=" in hint  # the prose alternative on the write path


def test_memory_create_rolls_back_on_rejected_tag(memory: MemoryHandler) -> None:
    """A rejected whitespace tag on create writes nothing — the ref insert
    rolls back with the tx (parse_strict now runs inside the create tx)."""
    before = len(memory.store.list_refs(kind="memory", limit=1000))
    with pytest.raises(BadInput, match="whitespace"):
        memory.put(text="ghost note", tags=["topic:carbon capture"])
    after = len(memory.store.list_refs(kind="memory", limit=1000))
    assert after == before


@pytest.mark.parametrize(
    ("invalid", "label"),
    [
        (_SLACK_TAG, "user:reto-stamm-up4jth873-human"),
        ("user:Rocky (<@U0AKBJ0A0VA>, bot)", "user:rocky-u0akbj0a0va-bot"),
    ],
)
def test_memory_user_tag_refusals_name_corrected_calls(
    memory: MemoryHandler, invalid: str, label: str
) -> None:
    with pytest.raises(BadInput, match="whitespace") as search_error:
        memory.search(tags=[invalid])
    with pytest.raises(BadInput, match="whitespace") as put_error:
        memory.put(text="a note", tags=[invalid], auto_refresh_days=180)
    for error in (search_error.value, put_error.value):
        assert f"{render_verb('search', 'memory', tags=[label])}" in str(error)
        assert (
            f"{render_verb('put', 'memory', text='<memory text>', tags=[label])}"
            in str(error)
        )
    created = id_of(memory.put(text="a note", tags=[label]).body)
    assert label in _tag_values(memory.store, created)
    assert "a note" in memory.search(tags=[label]).body


# ── short space-free yields stay plain tags (no redirect) ────────────


def test_short_spacefree_yield_is_not_redirected(todo: TodoHandler) -> None:
    """A short, space-free ``halt:`` handle is a legitimate tag label and
    must pass through untouched (no chunk, no see-chunk rewrite)."""
    ref_id = id_of(todo.put(text="task").body)
    todo.tag(id=ref_id, add=["halt:missing-credentials"])
    values = _tag_values(todo.store, ref_id)
    assert "halt:missing-credentials" in values
    assert not any("see-chunk" in v for v in values)


# ── gr651179: a forged see-chunk handle must not land dangling ──────


def test_tag_forged_see_chunk_handle_refused(todo: TodoHandler) -> None:
    """``ask-user:see-chunk-N`` is a handle the yield redirect mints
    itself. A caller-supplied one with no backing ``tag_overflow``
    chunk used to sail through — short and space-free, it trips
    neither redirect test — and landed as a pointer at nothing
    (gr651179: ``ask-user:see-chunk-2`` on a todo whose chunk 2 did
    not exist). Refuse it and name the inline-question retry."""
    ref_id = id_of(todo.put(text="task").body)
    with pytest.raises(BadInput) as exc:
        todo.tag(id=ref_id, add=["ask-user:see-chunk-2"])
    assert "dangling" in str(exc.value)
    assert "ask-user:" in str(exc.value.next)
    assert not any("see-chunk" in v for v in _tag_values(todo.store, ref_id))


def test_put_forged_see_chunk_handle_refused(todo: TodoHandler) -> None:
    """The same refusal covers the create-time tags= list — and the
    ref insert rolls back with it."""
    before = len(todo.store.list_refs(kind="todo", limit=1000))
    with pytest.raises(BadInput, match="dangling"):
        todo.put(text="task", tags=["ask-user:see-chunk-0"])
    assert len(todo.store.list_refs(kind="todo", limit=1000)) == before


def test_memory_forged_see_chunk_handle_refused(memory: MemoryHandler) -> None:
    """The generic numeric-ref tag/put paths refuse the forged handle
    too, for either redirectable namespace."""
    ref_id = id_of(memory.put(text="a note").body)
    with pytest.raises(BadInput, match="dangling"):
        memory.tag(id=ref_id, add=["ask-user:see-chunk-3"])
    with pytest.raises(BadInput, match="dangling"):
        memory.put(text="b note", tags=["halt:see-chunk-0"])


def test_genuine_see_chunk_handle_readds(todo: TodoHandler) -> None:
    """A ``see-chunk-N`` handle backed by a real ``tag_overflow`` chunk
    on the same ref is a genuine redirect — re-adding it is the
    idempotent pass-through, not the forged-pointer refuse."""
    ref_id = id_of(todo.put(text="task").body)
    todo.tag(id=ref_id, add=[_PROSE])
    handle = next(
        v
        for v in _tag_values(todo.store, ref_id)
        if v.startswith("ask-user:see-chunk-")
    )
    todo.tag(id=ref_id, remove=[handle])
    todo.tag(id=ref_id, add=[handle])
    assert handle in _tag_values(todo.store, ref_id)


def test_see_chunk_resolves_only_tag_overflow_chunks(todo: TodoHandler) -> None:
    """resolve_ask_question must not read a non-overflow chunk that
    merely sits at ord N — a dangling ``see-chunk-N`` used to echo the
    ref's own body text back as the 'question' (gr651179)."""
    ref_id = id_of(todo.put(text="title", body="the details body").body)
    assert todo.store.drafts.resolve_ask_question(ref_id, "see-chunk-0") == ""


# ── review td652026: the OPEN: sentinel must not bypass the checks ────
#
# ``Tag.parse_strict`` strips a leading ``OPEN:`` (the DB namespace
# sentinel displays leak into copy-pasted tag strings, gr192827) — but it
# runs *after* the redirect, so ``OPEN:ask-user:see-chunk-2`` used to skip
# the forged-handle refuse and persist the same dangling pointer.


def test_tag_open_prefix_forged_see_chunk_refused(todo: TodoHandler) -> None:
    """``OPEN:ask-user:see-chunk-N`` is the same forged handle once
    ``parse_strict`` strips the sentinel — the redirect's dangling-pointer
    refuse must see through the prefix on the existing-ref tag path."""
    ref_id = id_of(todo.put(text="task").body)
    with pytest.raises(BadInput) as exc:
        todo.tag(id=ref_id, add=["OPEN:ask-user:see-chunk-2"])
    assert "dangling" in str(exc.value)
    assert "ask-user:" in str(exc.value.next)
    assert not any("see-chunk" in v for v in _tag_values(todo.store, ref_id))


def test_put_open_prefix_forged_see_chunk_refused(todo: TodoHandler) -> None:
    """Same refusal on the create-time tags= list — and the ref insert
    rolls back with it."""
    before = len(todo.store.list_refs(kind="todo", limit=1000))
    with pytest.raises(BadInput, match="dangling"):
        todo.put(text="task", tags=["OPEN:ask-user:see-chunk-0"])
    assert len(todo.store.list_refs(kind="todo", limit=1000)) == before


def test_memory_open_prefix_forged_see_chunk_refused(
    memory: MemoryHandler,
) -> None:
    """The generic numeric-ref tag/put paths see through the sentinel too,
    for either redirectable namespace."""
    ref_id = id_of(memory.put(text="a note").body)
    with pytest.raises(BadInput, match="dangling"):
        memory.tag(id=ref_id, add=["OPEN:ask-user:see-chunk-3"])
    with pytest.raises(BadInput, match="dangling"):
        memory.put(text="b note", tags=["OPEN:halt:see-chunk-0"])


def test_tag_open_prefix_yield_redirects(todo: TodoHandler) -> None:
    """A sentinel-carried prose yield still redirects: the ``OPEN:`` form
    of the #39254 shape becomes a ``see-chunk-N`` handle backed by a real
    ``tag_overflow`` chunk, not a reject and not a verbatim prose tag."""
    ref_id = id_of(todo.put(text="parent task").body)
    todo.tag(id=ref_id, add=[f"OPEN:{_PROSE}"])
    handles = [v for v in _tag_values(todo.store, ref_id) if v.startswith("ask-user:")]
    assert handles and handles[0].startswith("ask-user:see-chunk-")
    assert " " not in handles[0]
    slug = handles[0].split(":", 1)[1]
    assert "file writes are disabled" in todo.store.drafts.resolve_ask_question(
        ref_id, slug
    )


def test_put_open_prefix_yield_redirects(todo: TodoHandler) -> None:
    """The create-time tags= list redirects the sentinel-carried yield the
    same way."""
    ref_id = id_of(todo.put(text="do the thing", tags=[f"OPEN:{_PROSE}"]).body)
    handles = [v for v in _tag_values(todo.store, ref_id) if v.startswith("ask-user:")]
    assert handles and handles[0].startswith("ask-user:see-chunk-")
    slug = handles[0].split(":", 1)[1]
    assert "file writes are disabled" in todo.store.drafts.resolve_ask_question(
        ref_id, slug
    )


def test_tag_open_prefix_genuine_handle_readds(todo: TodoHandler) -> None:
    """A sentinel-carried handle *backed* by a real ``tag_overflow`` chunk
    is the same idempotent re-add — not the forged-pointer refuse."""
    ref_id = id_of(todo.put(text="task").body)
    todo.tag(id=ref_id, add=[_PROSE])
    handle = next(
        v
        for v in _tag_values(todo.store, ref_id)
        if v.startswith("ask-user:see-chunk-")
    )
    todo.tag(id=ref_id, remove=[handle])
    todo.tag(id=ref_id, add=[f"OPEN:{handle}"])
    assert handle in _tag_values(todo.store, ref_id)
