"""Shared comment timeline for gripe and todo: append, display policy, hide.

Why a policy and not "render everything": gr470905 grew 12 comment chunks
(~30 KB), overflowed the response frame, and the *newest* comment — usually
the one carrying the current state — landed on page 2. A bare ``get`` on a
kind that renders comments renders the newest few visible comments in full
(newest first), older visible ones as one-liners (so their existence and
gist are not lost), and a footer naming the ways to see more.

gr499040 (Reto ruling 2026-10-19) took gripe's bare get further: title +
tags + comment count only — the body and timeline come only through
``view='body'`` / ``view='comments'``. gr514351 (and gr515189) put the
bounded body and a one-line gist of the newest comment back on the card;
the full timeline still lives behind ``view='comments'``. The comments
view is selectable
(``args={'comments': K}`` newest K, ``args={'comments': 'A-B'}`` an ord
window, ``args={'comment': K}`` one) and pages whole comments under
:data:`COMMENT_PAGE_CHARS` — never a mid-text cut (gr515093) — naming
the next window's call when a page can't hold the rest. ``view='full'``
bounds the same way. Todo caps its newest three comments at 2000 characters
each (plus cut slack and marker), preserving head and tail. ``spec:`` and
``brief:`` work orders stay whole so builders never act on a cut instruction.

Comments are chunks (``gripe_comment`` / ``todo_comment``); chunks are
append-only, so "hiding a stale comment" is not a chunk write. The hidden
comment numbers live in ``refs.meta['hidden_comments']`` (a sorted int list,
written through :meth:`Store.stamp_ref_meta`). The chunk is untouched — still
searchable, still in ``view='comments'`` (marked ``[hidden]``) — and
``delete(..., args={'comment': K, 'restore': True})`` removes K from the list.
A comment's number K is its chunk ``ord``: stable, shown in every header.

Comment kinds that do not live at ``ord >= 0`` — ``paper_note``
(gr521094), stored in its own ``ord < 0`` band so no body predicate,
body rewrite or re-ingest can touch it — ride the same machinery
through three seams: ``lister`` (which chunks count for numbering),
``ord_for`` (comment number K → stored ``ord``) and ``number_of``
(stored ``ord`` → K). With none supplied a comment's K is its ``ord``
— the gripe/todo shape.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from typing import Any, NamedTuple

from psycopg.errors import ForeignKeyViolation, UniqueViolation

from precis.errors import BadInput, Upstream
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.store.revision_context import current_revision_context
from precis.store.types import ChunkInsert, ChunkRow, Ref
from precis.utils import record_frame
from precis.utils.idem import idem_lock_key, normalize_key

#: Comments rendered in full on a bare ``get`` (the default policy).
FULL_COMMENTS = 3
#: One-liner cap for the older visible comments.
ONE_LINER_CAP = 20
#: Characters of comment text in a one-liner.
ONE_LINER_CHARS = 100

#: Whole-comment page budget inside gripe's ``view='comments'`` /
#: ``view='full'`` (gr514350, gr515093): comments render whole — the
#: view never cuts inside one — as many oldest-first as fit under the
#: budget, then a line names the ``args={'comments': 'A-B'}`` window
#: that reaches the rest in one call. A single comment larger than the
#: page still renders whole; the transport fold, not the view, is the
#: bound there. ``args={'comment': K}`` stays the one-comment read.
COMMENT_PAGE_CHARS = 3000

HIDDEN_META_KEY = "hidden_comments"


class _Policy(NamedTuple):
    """Default-read comment budgets for one kind.

    ``full_count``: how many of the newest visible comments render in
    full. ``full_chars``: per-comment head cap on those full renders
    (``None`` = uncapped). ``one_liner_cap``: how many older visible
    comments get a one-line gist before ``+N older``.
    """

    full_count: int
    full_chars: int | None
    one_liner_cap: int


_DEFAULT_POLICY = _Policy(FULL_COMMENTS, None, ONE_LINER_CAP)
#: Kinds whose bare get renders a leaner comment timeline than the
#: default. Gripe left the table entirely on 2026-10-19 (gr499040): its
#: bare get is the title card + bounded body + newest-comment gist
#: (gr514351/gr515189) — the timeline lives behind ``view='comments'``.
#: Paper (gr521094): the newest note only — the overview card is
#: already dense, so older notes stay one-liners.
_KIND_POLICY: dict[str, _Policy] = {
    "todo": _Policy(3, 2000, ONE_LINER_CAP),
    "paper": _Policy(1, None, ONE_LINER_CAP),
}


def _policy(kind: str) -> _Policy:
    return _KIND_POLICY.get(kind, _DEFAULT_POLICY)


#: A text up to ``budget * CUT_SLACK`` renders whole: cutting a body 22%
#: over budget at a line boundary hid 704 of 1833 chars (gr489192), more
#: than the overage it saved.
CUT_SLACK = 1.25
#: Share of the kept budget that goes to the head; the rest is the tail.
#: Comments and gripe bodies end on the current-state ask ("Needs …",
#: "Fix shape"), so a head-only cut dropped exactly that (gr489190).
HEAD_SHARE = 0.6


def clip_middle(text: str, budget: int | None, pointer: str) -> str:
    """Keep the head and the tail of an over-budget ``text``, cut the middle.

    ``budget=None`` or a text within ``budget * CUT_SLACK`` passes through
    whole. Otherwise the head gets ``HEAD_SHARE`` of the budget and the
    tail the rest, each cut at a line boundary when one falls in the
    outer half of its share (else at a space, else hard). The marker
    names the cut size and ``pointer`` — the read that has the whole
    text (gr489191).
    """
    if budget is None or len(text) <= budget * CUT_SLACK:
        return text
    head_n = int(budget * HEAD_SHARE)
    tail_n = budget - head_n
    head_end = text.rfind("\n", 0, head_n)
    if head_end < head_n // 2:
        head_end = text.rfind(" ", 0, head_n)
    if head_end < head_n // 2:
        head_end = head_n
    floor = len(text) - tail_n
    tail_start = text.find("\n", floor, floor + tail_n // 2)
    if tail_start < 0:
        tail_start = text.find(" ", floor, floor + tail_n // 2)
    tail_start = floor if tail_start < 0 else tail_start + 1
    return (
        text[:head_end].rstrip()
        + f"\n[… {tail_start - head_end} chars cut — {pointer} …]\n"
        + text[tail_start:].lstrip()
    )


#: ``args=`` keys ``delete`` reads on a comment-capable kind.
DELETE_ARGS_KEYS = frozenset({"comment", "restore"})


def hidden_comments(ref: Ref) -> set[int]:
    """The comment numbers hidden on ``ref`` (empty when none)."""
    raw = (ref.meta or {}).get(HIDDEN_META_KEY) or []
    return {int(n) for n in raw if isinstance(n, int) and not isinstance(n, bool)}


def _number_by_ord(chunk: ChunkRow) -> int:
    """Default ``number_of``: a comment's number is its ``ord``."""
    return chunk.ord


def _stamp(chunk: ChunkRow) -> str:
    return chunk.created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%MZ")


def _one_liner(chunk: ChunkRow, number: int) -> str:
    gist = " ".join(record_frame.neutralize(chunk.text).split())
    if len(gist) > ONE_LINER_CHARS:
        gist = gist[:ONE_LINER_CHARS].rstrip() + "…"
    return f"comment {number} · {_stamp(chunk)} · {gist}"


def render_comments(
    ref: Ref,
    comments: list[ChunkRow],
    *,
    kind: str,
    full: bool = False,
    number_of: Callable[[ChunkRow], int] | None = None,
) -> str:
    """The comment part of a ``get`` ("" when the ref has no comments).

    ``full=False`` is the bare-``get`` policy (``_KIND_POLICY``);
    ``full=True`` is ``view='comments'`` (all, oldest first, hidden
    ones marked) — the complete read the footer points at.
    ``number_of`` maps a chunk to its caller-facing comment number
    (default: its ``ord``); ord<0 comment kinds pass their band's
    K↔ord mapping (``lister``/``ord_for`` on :func:`append_comment`).
    """
    if not comments:
        return ""
    num = number_of or _number_by_ord
    ordered = sorted(comments, key=lambda c: num(c))
    hidden = hidden_comments(ref)
    if full:
        parts = [
            f"## comment {num(c)} · {_stamp(c)}"
            f"{' [hidden]' if num(c) in hidden else ''}\n{record_frame.fence_body(c.text)}"
            for c in ordered
        ]
        return "\n\n".join(parts)
    policy = _policy(kind)
    visible = [c for c in ordered if num(c) not in hidden]
    newest = list(reversed(visible[-policy.full_count :]))
    older = (
        list(reversed(visible[: -policy.full_count]))
        if len(visible) > policy.full_count
        else []
    )
    parts = [
        f"## comment {num(c)} · {_stamp(c)}\n"
        + record_frame.fence_body(
            clip_middle(
                c.text,
                None
                if kind == "todo" and c.text.startswith(("spec:", "brief:"))
                else policy.full_chars,
                f"{render_verb('get', kind, id=ref.id, view='comments', comment=num(c))}",
            )
        )
        for c in newest
    ]
    if older:
        lines = [_one_liner(c, num(c)) for c in older[: policy.one_liner_cap]]
        if len(older) > policy.one_liner_cap:
            lines.append(f"+{len(older) - policy.one_liner_cap} older")
        parts.append("\n".join(lines))
    n_hidden = len([c for c in ordered if num(c) in hidden])
    if n_hidden:
        parts.append(
            f"{n_hidden} hidden comment{'s' if n_hidden != 1 else ''} — "
            "view='comments' shows them"
        )
    if policy.full_chars is None:
        shown = (
            "newest in full"
            if policy.full_count == 1
            else f"newest {policy.full_count} in full"
        )
    else:
        shown = (
            "newest (long ones cut mid-text)"
            if policy.full_count == 1
            else f"newest {policy.full_count} (long ones cut mid-text)"
        )
    parts.append(
        f"comments: {shown}, older as one-liners · "
        f"all, oldest first: {render_verb('get', kind, id=ref.id, view='comments')} · "
        f"hide a stale one: {render_verb('delete', kind, id=ref.id, comment='<K>')}"
    )
    return "\n\n".join(parts)


#: How many comment numbers a gapped refusal lists before folding to
#: "+N more": the listing is the correction, but a long timeline as one
#: line is its own wall of text.
_VALID_LIST_CAP = 12


def valid_numbers_note(ords: list[int]) -> str:
    """The "what exists" trailer for a comment-number refusal.

    Contiguous numbers keep the compact ``valid: A..B`` span. Gapped
    numbers — a replaced comment leaves a hole (the factory's re-brief
    deletes the stale chunk and re-appends at max+1, so build nodes
    accumulate gaps) — must not print as a span: ``valid: 1..6`` claims
    comment 5 exists when it no longer does, and gr819216's sessions
    re-issued in-range numbers 89 times, getting out only by dropping
    the selector. The gapped form lists the actual numbers, capped at
    :data:`_VALID_LIST_CAP`.
    """
    if not ords:
        return " (0 comments)"
    if ords[-1] - ords[0] + 1 == len(ords):
        return f" — it has {len(ords)} comments, valid: {ords[0]}..{ords[-1]}"
    shown = ords[:_VALID_LIST_CAP]
    tail = f" … (+{len(ords) - len(shown)} more)" if len(ords) > len(shown) else ""
    return (
        f" — it has {len(ords)} comments, valid numbers: "
        + ", ".join(str(o) for o in shown)
        + tail
    )


def _selector_footer(ref: Ref, kind: str, note: str) -> str:
    """The ``view='comments'`` trailer: window note + selector spellings."""
    one = render_verb("get", kind, id=ref.id, view="comments", args={"comment": "<K>"})
    newest = render_verb(
        "get", kind, id=ref.id, view="comments", args={"comments": "<K>"}
    )
    window = render_verb(
        "get", kind, id=ref.id, view="comments", args={"comments": "<A>-<B>"}
    )
    full = render_verb("get", kind, id=ref.id, view="full")
    return f"{note} · one: {one} · newest K: {newest} · range A-B: {window} · +body: {full}"


def _comment_piece(c: ChunkRow, hidden: set[int], number: int) -> str:
    mark = " [hidden]" if number in hidden else ""
    return f"## comment {number} · {_stamp(c)}{mark}\n{record_frame.fence_body(c.text)}"


def render_comment_view(
    ref: Ref,
    comments: list[ChunkRow],
    *,
    kind: str,
    last: int | None = None,
    only: int | None = None,
    lo: int | None = None,
    hi: int | None = None,
    budget: int | None = COMMENT_PAGE_CHARS,
    number_of: Callable[[ChunkRow], int] | None = None,
) -> str:
    """The selectable ``view='comments'`` render (gr499040, gr515093).

    ``only=K`` is one comment, uncapped. ``last=K`` is the newest K and
    ``lo``/``hi`` a comment-number window (``args={'comments': 'A-B'}``);
    both render oldest first like the complete view. Everything pages
    whole comments under ``budget`` — the view never cuts inside one —
    and a page that can't hold the rest names the elided ords and the
    one windowed call that reaches them. Hidden comments render marked
    ``[hidden]`` everywhere (the chunk is never the thing hidden).
    ``number_of`` maps a chunk to its comment number (default: ``ord``).
    """
    if not comments:
        return ""
    num = number_of or _number_by_ord
    ordered = sorted(comments, key=lambda c: num(c))
    hidden = hidden_comments(ref)
    if only is not None:
        c = next((c for c in ordered if num(c) == only), None)
        if c is None:
            return ""
        return (
            _comment_piece(c, hidden, num(c))
            + "\n\n"
            + _selector_footer(
                ref, kind, f"comment {num(c)} of {len(ordered)} — uncapped"
            )
        )
    window = [
        c
        for c in ordered
        if (lo is None or num(c) >= lo) and (hi is None or num(c) <= hi)
    ]
    if last is not None:
        window = window[-last:]
    shown: list[ChunkRow] = []
    used = 0
    for c in window:
        piece_len = len(_comment_piece(c, hidden, num(c)))
        if budget is not None and shown and used + piece_len > budget:
            break
        shown.append(c)
        used += piece_len
    remaining = window[len(shown) :]
    if lo is not None or hi is not None:
        span = f"{lo if lo is not None else ''}-{hi if hi is not None else ''}"
        note = f"comments: {span} of {len(ordered)}"
    elif last is not None and len(ordered) > last:
        note = f"comments: newest {last} of {len(ordered)}"
    else:
        note = f"comments: all {len(ordered)}"
    parts = [_comment_piece(c, hidden, num(c)) for c in shown]
    if remaining:
        span = f"{num(remaining[0])}-{num(remaining[-1])}"
        parts.append(
            f"… comments {span} elided — the page held "
            f"{num(shown[0])}-{num(shown[-1])} whole; one call reads the "
            f"rest: {render_verb('get', kind, id=ref.id, view='comments', comments=str(span))}"
        )
    parts.append(_selector_footer(ref, kind, note))
    return "\n\n".join(parts)


def parse_comment_selectors(
    *,
    kind: str,
    ref_id: int,
    ords: list[int],
    comment: Any = None,
    comments: Any = None,
    last: Any = None,
) -> tuple[int | None, int | None, int | None, int | None]:
    """Validate comment selectors → ``(only, last, lo, hi)``.

    The ``view='comments'`` selector spellings (gr567276 — todo callers
    reached for ``last``/``comment`` and got a bare args refusal):
    ``comment`` is one comment number, ``comments`` a newest-K count or
    an ``'A-B'`` ord window, ``last`` a newest-K count. ``ords`` is the
    ref's sorted comment numbers, used to refuse a number that does
    not exist instead of rendering an empty page.
    """
    # gr573039: a bare ord list is not a callable ``next=`` (rule 2) —
    # the session re-issued the failing range get. The next is the call
    # that works: the full valid window, or the card when there are no
    # comments (gr551839's single-comment twin).
    span_next = (
        render_verb(
            "get",
            kind,
            id=ref_id,
            view="comments",
            args={"comments": f"{ords[0]}-{ords[-1]}"},
        )
        if ords
        else f"{render_verb('get', kind, id=ref_id)}"
    )
    if comment is not None and (comments is not None or last is not None):
        raise BadInput(
            'pass "comment": "<K>" or "comments": "<K>"/"last": "<K>", not both',
            next=render_verb(
                "get", kind, id=ref_id, view="comments", args={"comments": 5}
            ),
        )
    if comments is not None and last is not None:
        raise BadInput(
            'pass "comments": "<K>" or "last": "<K>", not both — '
            "they spell the same newest-K read",
            next=render_verb(
                "get", kind, id=ref_id, view="comments", args={"comments": 5}
            ),
        )
    if comment is not None:
        try:
            number = int(comment)
        except (TypeError, ValueError):
            raise BadInput(
                f"args['comment'] must be a comment number, got {comment!r}",
                next=span_next,
            ) from None
        if number not in ords:
            if not ords:
                raise BadInput(
                    f"{kind} {ref_id} has no comments (0 comments); "
                    "stop requesting comment numbers",
                    next=f"{render_verb('get', kind, id=ref_id, view='full')}",
                )
            raise BadInput(
                f"{kind} {ref_id} has no comment {number}" + valid_numbers_note(ords),
                next=(
                    # gr819216: the number fell in a hole a replaced
                    # comment left — the working read is the whole
                    # timeline, which shows the real numbering.
                    render_verb("get", kind, id=ref_id, view="comments")
                    if ords[-1] - ords[0] + 1 != len(ords)
                    else render_verb(
                        "get",
                        kind,
                        id=ref_id,
                        view="comments",
                        args={"comment": ords[-1]},
                    )
                ),
            )
        return number, None, None, None
    if comments is not None:
        text = str(comments).strip()
        lo_s, sep, hi_s = text.partition("-")
        if sep and lo_s.isdigit() and (hi_s.isdigit() or hi_s == ""):
            lo, hi = int(lo_s), int(hi_s) if hi_s else None
            if lo < 1 or (hi is not None and hi < lo):
                raise BadInput(
                    "args['comments'] range must be 'A-B' with "
                    f"1 <= A <= B, got {comments!r}",
                    next=span_next,
                )
            if not any(o >= lo and (hi is None or o <= hi) for o in ords):
                raise BadInput(
                    f"{kind} {ref_id} has no comments in range {text!r}"
                    + valid_numbers_note(ords),
                    next=span_next,
                )
            return None, None, lo, hi
        try:
            count = int(text)
        except (TypeError, ValueError):
            raise BadInput(
                f"args['comments'] must be a count or 'A-B' range, got {comments!r}",
                next=render_verb(
                    "get", kind, id=ref_id, view="comments", args={"comments": 5}
                ),
            ) from None
        if count < 1:
            raise BadInput(
                f"args['comments'] must be >= 1, got {count}",
                next=render_verb(
                    "get", kind, id=ref_id, view="comments", args={"comments": 5}
                ),
            )
        return None, count, None, None
    if last is not None:
        try:
            count = int(last)
        except (TypeError, ValueError):
            raise BadInput(
                f"args['last'] must be a count, got {last!r}",
                next=render_verb(
                    "get", kind, id=ref_id, view="comments", args={"last": 5}
                ),
            ) from None
        if count < 1:
            raise BadInput(
                f"args['last'] must be >= 1, got {count}",
                next=render_verb(
                    "get", kind, id=ref_id, view="comments", args={"last": 5}
                ),
            )
        return None, count, None, None
    return None, None, None, None


def _insert_next(
    store: Any,
    ref_id: int,
    comment_kind: str,
    text: str,
    *,
    lister: Callable[[], list[ChunkRow]] | None = None,
    number_of: Callable[[ChunkRow], int] | None = None,
    ord_for: Callable[[int], int] | None = None,
    meta: dict[str, Any] | None = None,
) -> int:
    lister = lister or (lambda: store.chunks.list_chunks_for_ref(ref_id))
    num = number_of or _number_by_ord
    existing = lister()
    number = max((num(c) for c in existing), default=0) + 1
    with store.tx() as conn:
        store.chunks.insert_chunks(
            ref_id,
            [
                ChunkInsert(
                    ord=ord_for(number) if ord_for is not None else number,
                    text=text,
                    meta={"chunk_kind": comment_kind, **(meta or {})},
                )
            ],
            conn=conn,
        )
    return number


def append_comment(
    store: Any,
    ref: Ref,
    *,
    kind: str,
    comment_kind: str,
    text: str,
    lister: Callable[[], list[ChunkRow]] | None = None,
    number_of: Callable[[ChunkRow], int] | None = None,
    ord_for: Callable[[int], int] | None = None,
    meta: dict[str, Any] | None = None,
    # Blind-retry dedupe (gr658432): a caller-supplied key stamped on the
    # comment chunk's ``meta.idem_key``; a same-key append on this ref
    # returns the existing comment's number instead of posting twice.
    idem_key: str | None = None,
) -> Response:
    """Append ``text`` as a ``comment_kind`` chunk on ``ref``.

    The new ord is ``max(existing ord, 0) + 1`` (not a chunk count): it can
    never collide with the body chunk or a tag-overflow chunk, even when ords
    have gaps. Comment numbers therefore start at 1.

    ``lister``/``number_of``/``ord_for`` are the ord<0 band seams (module
    docstring): ``lister`` supplies the chunks the next comment number is
    computed from (default: the ref's ``ord >= 0`` chunks), ``number_of``
    maps a chunk to its number, ``ord_for`` maps the new number back to
    the ord it stores under. ``meta`` merges into the chunk's meta dict
    (e.g. ``{"no_index": "true"}``). ``idem_key`` dedupes a retried append
    under a transaction-scoped advisory lock — see
    :mod:`precis.utils.idem`.
    """

    # The author stamp (gr549420): the revision-context actor lands in
    # ``meta.authored_by`` — a web comment records the signed-in login
    # (``deps.human_write_context``), an MCP call the session's actor.
    # Callers' explicit meta wins.
    merged_meta = dict(meta or {})
    ctx = current_revision_context()
    if ctx is not None and ctx.actor:
        merged_meta.setdefault("authored_by", ctx.actor)
    # The write principal (td575705 G1) is server-set — a caller-supplied
    # ``meta.principal`` never survives the merge.
    from precis import principal

    merged_meta["principal"] = principal.current()

    def _ins() -> int:
        return _insert_next(
            store,
            ref.id,
            comment_kind,
            text,
            lister=lister,
            number_of=number_of,
            ord_for=ord_for,
            meta=merged_meta,
        )

    if idem_key is not None:
        key = normalize_key(idem_key, kind=kind)
        merged_meta["idem_key"] = key
        num_of = number_of or _number_by_ord
        read = lister or (lambda: store.chunks.list_chunks_for_ref(ref.id))
        # Lock-then-lookup inside one pinned transaction: a concurrent
        # same-key append serializes on the advisory lock, so the second
        # caller's read sees the first's committed chunk.
        with store.atomic() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (idem_lock_key(f"{comment_kind}:{ref.id}:{key}"),),
            )
            hit = next(
                (
                    c
                    for c in read()
                    if c.chunk_kind == comment_kind and c.meta.get("idem_key") == key
                ),
                None,
            )
            if hit is not None:
                return Response(
                    body=(
                        f"existing comment {num_of(hit)} on {kind} {ref.id} "
                        f"for idem_key={key!r} (returning it instead of "
                        "appending a duplicate)"
                    ),
                    reused=True,
                )
            try:
                number = _ins()
            except UniqueViolation:
                # Same ord race as the unkeyed path below — the advisory
                # lock serializes only same-key appends; a different-key
                # append can still take the ord first. Recompute once.
                number = _ins()
        return Response(body=f"appended comment {number} to {kind} {ref.id}.")

    try:
        number = _ins()
    except UniqueViolation:
        # A concurrent append (or first body write) took the same ord;
        # recompute once. A second collision surfaces as an error.
        number = _ins()
    except ForeignKeyViolation as e:
        # ``chunks.chunk_kind`` FK against ``chunk_kinds.slug``: the seed
        # migration for this comment kind is missing on this DB — server-side
        # schema drift, not user error.
        raise Upstream(
            f"could not append {comment_kind} chunk to {kind} id={ref.id} — "
            "likely missing chunk_kind seed",
            next=[
                f"verify: SELECT slug FROM chunk_kinds WHERE slug='{comment_kind}'",
                "re-apply the migration that seeds it (gripe_comment: 0005, "
                "todo_comment: 0195, paper_note: 0262) against this DB",
            ],
        ) from e
    # The ack is one line (gr570089): put|gripe comment calls repeat ~8k
    # times a fortnight, mostly from bulk loops that read none of it, so
    # the display-policy pointer and hide-a-comment spelling moved off the
    # ack — the reads still live in the view='comments' footer and the
    # create ack's Next block.
    return Response(body=f"appended comment {number} to {kind} {ref.id}.")


def _set_hidden(store: Any, ref_id: int, number: int, *, hide: bool) -> None:
    """Add/remove ``number`` in ``meta['hidden_comments']`` atomically.

    One UPDATE computes the new set from the row's current value, so two
    concurrent hides of different comments cannot drop one (a Python
    read-modify-write could). The ``comment_hidden`` / ``comment_restored``
    ref_events row is the audit trail (``view='log'``).
    """
    op = (
        "(SELECT COALESCE(jsonb_agg(DISTINCT v ORDER BY v), '[]'::jsonb) FROM ("
        "SELECT (x)::int AS v FROM jsonb_array_elements_text("
        "COALESCE(meta->'hidden_comments', '[]'::jsonb)) x "
        + ("UNION SELECT %s" if hide else "EXCEPT SELECT %s")
        + ") s)"
    )
    with store.tx() as conn:
        conn.execute(
            "UPDATE refs SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), "
            f"'{{hidden_comments}}', {op}), updated_at = now() WHERE ref_id = %s",
            (number, ref_id),
        )
        store.append_event(
            ref_id,
            source="agent",
            event="comment_hidden" if hide else "comment_restored",
            payload={"comment": number},
            conn=conn,
        )


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def delete_comment(
    store: Any,
    ref: Ref,
    *,
    kind: str,
    comment_kind: str,
    args: dict[str, Any],
    dry_run: bool,
    chunks: list[ChunkRow] | None = None,
    number_of: Callable[[ChunkRow], int] | None = None,
) -> Response:
    """``delete(kind, id=N, args={'comment': K[, 'restore': True]})``.

    Hides (or restores) comment K by editing ``refs.meta['hidden_comments']``.
    Never touches the chunk and never retires the ref. ``chunks`` overrides
    the candidate list (default: the ref's ``ord >= 0`` chunks — ord<0
    comment kinds pass their own list so K resolves there); ``number_of``
    maps a chunk to its comment number (default: ``ord``).
    """
    raw = args.get("comment")
    if isinstance(raw, bool) or raw is None:
        raise BadInput(
            '"comment": "<K>" needs the comment number K (the \'comment K\' '
            "in its header)",
            next=f"{render_verb('delete', kind, id=ref.id, comment='<K>')}",
        )
    try:
        number = int(raw)
    except (TypeError, ValueError):
        raise BadInput(
            f"comment must be an integer, got {raw!r}",
            next=f"{render_verb('delete', kind, id=ref.id, comment='<K>')}",
        ) from None
    num = number_of or _number_by_ord
    chunks = chunks if chunks is not None else store.chunks.list_chunks_for_ref(ref.id)
    numbers = sorted(num(c) for c in chunks if c.chunk_kind == comment_kind)
    target = next((c for c in chunks if num(c) == number), None)
    if target is not None and target.chunk_kind != comment_kind:
        raise BadInput(
            f"{number} is the {kind}'s {target.chunk_kind.split('_')[-1]}, not a "
            "comment — only comments can be hidden",
            next=(
                f"comments on {kind} {ref.id}: {numbers}"
                if numbers
                else f"{kind} {ref.id} has no comments"
            ),
        )
    if target is None:
        raise BadInput(
            f"{kind} {ref.id} has no comment {number}",
            next=(
                f"comments on {kind} {ref.id}: {numbers}"
                if numbers
                else f"{kind} {ref.id} has no comments"
            ),
        )
    hidden = hidden_comments(ref)
    if _truthy(args.get("restore")):
        if number not in hidden:
            return Response(body=f"comment {number} of {kind} {ref.id} was not hidden.")
        if dry_run:
            return Response(
                body=f"dry run: would restore comment {number} of {kind} {ref.id}."
            )
        _set_hidden(store, ref.id, number, hide=False)
        return Response(body=f"restored comment {number} of {kind} {ref.id}.")
    if number in hidden:
        return Response(body=f"comment {number} of {kind} {ref.id} is already hidden.")
    if dry_run:
        return Response(
            body=f"dry run: would hide comment {number} of {kind} {ref.id}."
        )
    _set_hidden(store, ref.id, number, hide=True)
    return Response(
        body=(
            f"hid comment {number} of {kind} {ref.id} (still searchable; "
            "view='comments' shows it marked [hidden]). Undo: "
            f"{render_verb('delete', kind, id=ref.id, comment=number, restore=True)}"
            f"."
        )
    )
