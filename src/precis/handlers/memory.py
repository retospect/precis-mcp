"""MemoryHandler — capture notes, decisions, ideas, questions.

Numeric-id ref kind. Subclasses :class:`NumericRefHandler` — the shared
CRUD shape lives in one place across memory / todo / gripe / anki / conv.

Fisheye batches live in ``eye`` because the dispatcher routes ``extent=``
there before ``get``. They reuse scalar eyes and the plain batch ID policy,
keeping each memory's own context and whole blocks in caller order.

Storage (migration 0050): a memory's **prose lives in a ``memory_body``
chunk**, and ``refs.title`` holds a short **title** — the header. This is
the ``gripe_body`` shape: the body chunk is embedded + keyworded by the
standard workers for free, and display reads a real title instead of
re-splitting the first line off the body every time. Dreams are memories,
so this is the "a dream lives in a chunk, not the ref header" model.

Semantics (`precis-memory-help`):
    - put(text=..., title=...)     — create; text=body prose, title=header
                                     (title derived from the first line when
                                     omitted). Emit the body, then the title.
    - edit(id=N, text=..., title=) — in-place body rewrite (+ optional title)
    - edit(id=N, mode='find-replace'|'insert', find=..., text=...)
                                   — anchored edit of the body, same grammar
                                     as the file kinds (before/after/match/
                                     nth/where/dry_run)
    - edit(id=N, ops=[{find, text, ...}, ...])
                                   — several anchored ops in one call, applied
                                     in order and written in one transaction
                                     (a bad op refuses the whole call)
    - edit(id=N, mode='append', text=...)
                                   — tack text onto the end of the body
                                     (no anchor)
    - tag(id=N, add=[...])         — add/replace tags on memory N
    - link(id=N, target='kind:id') — cross-link memory N to another ref
    - delete(id=N)                 — soft-delete memory N
    - get(id=N)                    — read title + body + tags
    - get(id=N, view='body')       — the ``~body`` read: body prose, no
                                     header/links; id='me<N>~<section>'
                                     reads one ``#``-headed part
    - get(id=N, view='meta')       — the ref's meta dict as JSON
    - get(id=[...])                — batch; ``me<N>~<sel>`` elements read
                                     their sections, plain ids whole nodes
    - get(id=N, view='links', args={'rel': 'part-of', 'of_kind': 'todo',
                                    'direction': 'out'})
                                   — the link graph, narrowed by relation,
                                     endpoint kind and/or direction
    - get(id=N, view='processing') — current-revision processing evidence;
                                     check before testing recall
    - get(id=N, view='grounding')  — claim-level support/coverage
                                     drill-down: per-claim status, cited
                                     evidence, audit history, affected
                                     consumers when stale (gr634490)
    - get(id=N, view='trust')      — the node's trust stamp alone
                                     (gr823455): the ``grounding:`` /
                                     ``written:`` / ``trust:`` block a
                                     bare read trails, as the answer
    - get(id='/recent')            — list recent memories
    - get(id='/toc')               — the kind's TOC: every root of the
                                     live graph, paged (gr568237); the
                                     bare ``get(view='toc')`` spells it
                                     too, and ``get(id=N, view='toc')``
                                     walks one node's part-of subtree
    - get(id='/threads')           — the live-threads roster: top-level
                                     ``section:threads`` nodes edited in
                                     the last 14 days, the CLI index's
                                     list; ``args={'days': N}`` widens
                                     it (gr681310)
    - get(id='/review')            — the lint/health view: memories under
                                     review (an open ``memory-review``
                                     todo or gripe) plus stalled
                                     processing on the 50 most recently
                                     edited memories; ``args={'hours': N}``
                                     (default 6) sets the stall floor
                                     (gr681310)
    - get(id=N, extent='fisheye'|'fisheye+1hop'|'fisheye+2hop'[+recall])
                                   — the walk: link rings via
                                     ``eye_render.render_eye``; ``+recall``
                                     fills k from the focus's ``SPACE:``
                                     tag inside the semantic search
                                     (the view= label is the deprecated
                                     spelling — dispatch folds it to
                                     extent=, gr568808)
    - get(id=N, view='environment', args={'hops': 2})
                                   — the graph neighbourhood (gr570722):
                                     per-node stats + edges + computed
                                     shape smells + session co-read pairs;
                                     ``args={'mermaid': true}`` adds a sketch
                                     (:mod:`precis.handlers._memory_environment`)
    - search(view='shape', args={'under': 'me<hub>'})
                                   — the same smells rolled up over a scope
    - search(q=...)                — hybrid search over the body chunks
    - search(q=..., view='index')  — recall: each hit as the session-start
                                     bullet (handle, mirror filename, hook),
                                     shared with ``precis memory index --q``;
                                     ``view='count'`` forwards to the
                                     generic search like no view
    - search(view='reads')         — paged lifetime read/size inventory;
                                     one SELECT, no read-counter updates
                                     (:mod:`precis.handlers._memory_reads`)
    - search(tags=['ruling'], view='rulings')
                                   — ruling nodes grouped by status
                                     (``utils.memory_rulings``; gr548835);
                                     absorbed/archived/retired rulings drop
                                     out of the default and index recall

Attribution gate (``handlers/_attribution.py``): every body write
(create / edit / supersede) checks that a unit-bearing number next to a
citation token appears in the cited text. A miss tags the memory
``AUDIT:ungrounded-number`` (system-set, cleared by a clean rewrite) and
adds an advisory line to the ack; ``PRECIS_MEMORY_ATTRIBUTION_GATE=reject``
refuses the write instead. A lookup error fails open and changes no tag.
``scripts/memory-attribution-audit`` retro-applies the same check.

Shape checks (``handlers/_memory_shape.py``) run alongside attribution on
agent put/edit, but are always advisory; non-agent puts skip them. Each
checked code maintains its own system-owned ``AUDIT`` tag; a clean rewrite
clears it. Hand-set flags retain their owner even on a matching finding.
A ``link`` write that adds or removes a route edge (``cites`` /
``derived-from``) re-derives ``missing-route`` alone: the edge feeds that
check and no body write follows it (gr688899). The same re-derivation
runs when another kind's door moves the memory's outgoing route — a
passive ``cited-by`` stores ``memory -cites-> that kind`` — through
``apply_link_ops`` and the numeric door's cross-kind hook (review
td771291).
``edit(mode='audit')`` re-runs every detector on one node without a body
write — the re-audit door an ``AUDIT:``-tagged search result names in its
``Next:`` block (gr688899 spec item 2).
Preview responses
include proposed titles for grab-bags. Unavailable checks leave flags
untouched; tag maintenance has a savepoint so failures cannot poison the
body write.

Anchored body edits reuse ``utils.edit_resolve``. All handler body writes
lock the owning ref; anchored writes also compare the previous body with
the resolver's snapshot inside the transaction. The comparison alone
would race between the store's read and delete; ``FOR NO KEY UPDATE``
serializes competing edits while allowing mention links' FK key-share
locks (``FOR UPDATE`` deadlocked reciprocal mentions). The mention
wrapper requires healthy ``INTRANS`` after the shared best-effort
helper: COMMIT can silently roll back an aborted transaction, and
psycopg can discard a closed/``UNKNOWN`` connection without raising.
Checking only ``INERROR`` missed that second false-success path. This
pre-commit check does not certify later commit-time connection failures.
Conflicts roll back the chunk replacement, derived-row cascade and audit
event rather than losing a concurrent writer's prose. Whole-body
replacement remains explicit. Creation fields (title, rule, warrant and
hook) travel in a call-local ``put_meta`` payload; staging them on the
shared handler let concurrent puts overwrite or clear each other's
metadata, even on failed requests. Edit writes additionally run inside
:func:`precis.utils.db_retry.retry_locked` (bounded, full jitter): a
``lock_timeout`` collision during an edit burst retries in-process
instead of costing the agent a turn (gr504486); an exhausted budget
refuses with ``Upstream`` naming the live lock holder(s) resolved by
the lock manager's own wait queue (gr631568, td632689) + a ``next=``
naming the re-read.

Retirement scans live memory prose inside its transaction, independently
of mention edges. Current mentions require a successor or explicit force;
dated history is reported but exempt. The capped receipt anchors edits on
sentences, since replacing a handle alone cannot correct an obsolete claim.
Successors are full handles, including file-backed ``md:path~section``;
the runtime follows those addresses while retired view preserves the record.

Retitles preserve the legacy echo decision in fingerprinted ref metadata.
Rows retitled before this fix without a stamp still show their old prefix.
Full replacements store exact prose, including a lead equal to the new header. Complete
displayed-body anchors replace the hidden prefix too, while explicit stored
title anchors remain compatible. Raw snapshots still guard concurrent writes
and populate audit history; generated entity footers never enter edit buffers.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, cast

from psycopg import Connection
from psycopg.errors import DeadlockDetected, LockNotAvailable
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from precis._result_budget import (
    body_bytes,
    result_context_cap,
    row_size_cell,
    size_cell,
)
from precis.corrected_call import retry_call
from precis.errors import (
    BadInput,
    Gone,
    NotFound,
    Unsupported,
    Upstream,
)
from precis.handlers._argument_view import render_argument_view
from precis.handlers._attribution import (
    AUDIT_VALUE,
    UngroundedNumber,
    gate_mode,
    grounding_failures,
    ungrounded_cited_numbers,
)
from precis.handlers._audited_retirement import AuditedRetirementHandler
from precis.handlers._eye import EYE_LADDER, is_eye_view
from precis.handlers._interpret import interpreted
from precis.handlers._memory_link_receipt import (
    link_effect_receipt,
    preview_link_effects,
    unresolved_mention_notice,
)
from precis.handlers._memory_shape import SHAPE_CODES, ShapeAudit, audit_shape
from precis.handlers._memory_smells import (
    count_smell_nodes,
    render_memory_smells,
    render_smell_rollup,
)
from precis.handlers._mode_help import require_mode
from precis.handlers._numeric_ref import (
    _BASE_VIEWS,
    BATCH_ID_CAP,
    NumericRefHandler,
    _id_batch_next,
    _parse_id_range,
    _parse_window_bound,
    batch_view_page_cap,
)
from precis.handlers._tag_redirect import redirect_long_tag_values
from precis.handlers.plaintext import _require_find_and_text
from precis.mcpd.verbcall import render_verb
from precis.protocol import KindSpec
from precis.response import Response
from precis.store import Tag
from precis.store._chunks_ops import ChunkLinkRehome
from precis.store._links_ops import MACHINE_EDGE_META_KEYS, canonical_relation
from precis.store._search_cut import semantic_fold_distance
from precis.store._secret_scope import secret_fence
from precis.store.types import ActorSlug, ChunkInsert, Ref
from precis.utils import handle_registry, record_frame, search_trace
from precis.utils.db_retry import retry_locked
from precis.utils.edit_resolve import (
    EditOp,
    EditResult,
    _nearest_lines,
    find_candidates,
    fold_anchor,
    format_unified_diff,
    normalize_dry_run,
    relaxed_candidates,
    render_dry_run_full,
    render_dry_run_header,
    select_candidates,
    splice_edit,
)
from precis.utils.link_tag_ops import merge_link_reason, validate_relation
from precis.utils.link_target import canonical_python_target, parse_link_target
from precis.utils.match_all import fold_match_all_q
from precis.utils.memory_fusion import GOTCHAS_TAG, FusionFlags
from precis.utils.memory_fusion import rerank as rerank_fused
from precis.utils.memory_hubs import (
    NEW_MEMORY,
    MemoryDraft,
    band_factors,
    draft_link_hints,
    draft_tag_values,
    draft_thread_dup_hint,
    link_hints,
    narrowing_hints,
    refuse_unregistered_sections,
    space_tag_of,
    sub_hub_hints,
    thread_dup_hint,
    validate_stored_sections,
)
from precis.utils.memory_rulings import (
    META_KEYS as _RULING_META_KEYS,
)
from precis.utils.memory_rulings import (
    RULING_TAG,
    count_rulings,
    drop_legacy_status_tags,
    hidden_ids,
    render_rulings,
    validate_ruling_meta,
)
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import SearchHit
from precis.utils.secret_scan import mask_secrets
from precis.utils.timeutil import as_utc
from precis.workers.embed import nudge_fresh_embed

if TYPE_CHECKING:
    from precis.store.store import Store

#: Heading line that opens a memory-body section — the ``~<slug>``
#: selector grammar (``me<id>~<section>``) splits on these.
_SECTION_HEAD_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.M)

log = logging.getLogger(__name__)

#: Outgoing relations the ``missing-route`` shape audit counts as a route.
_ROUTE_RELATIONS = frozenset({"cites", "derived-from"})

# Batch editing keeps only each child's first receipt line. Collect advisory
# ids call-locally so its outer receipt retains one processing hint, without
# repeating the status queries or sharing mutable state between requests.
_PROCESSING_HINT_IDS: ContextVar[list[int] | None] = ContextVar(
    "memory_processing_hint_ids", default=None
)

#: Derived tag the attribution gate maintains (a number next to a citation
#: that the cited text does not carry). See :mod:`precis.handlers._attribution`.
_AUDIT_UNGROUNDED = Tag.closed("AUDIT", AUDIT_VALUE)

#: Bytes paged listings (``view='members'``, ``view='index'`` pages)
#: reserve for the header + ``next:``/note lines the dispatcher may
#: prepend, so the emitted page itself always fits the binding cap.
_PAGED_FOOTER_BYTES = 400

#: Bytes a paged ``~body`` read (gr685357) reserves for the
#: ``(chars K..E of T)`` header plus the ``rest:`` clip footer, so the
#: emitted page itself always fits the cap that bound the read.
_BODY_PAGE_RESERVE = 288

#: Write-retry budget for a memory write (gr631568): a fresh or
#: just-edited memory is processed in the background — embed / keywords /
#: summary, each claiming at the head of the interactive lanes the write
#: itself nudged — and those stages cycle short write locks on the same
#: rows for tens of seconds. ``retry_locked``'s default 4 attempts
#: (~15-20 s under prod's ``lock_timeout=5s``) lost that race outright on
#: a node only minutes old; 8 attempts roughly doubles the window an
#: interactive edit rides out before the refusal is earned.
_WRITE_LOCK_ATTEMPTS = 8

#: Row-lock probes replaying the row locks a memory body/meta write
#: takes on this node's rows, in the order the write reaches them
#: (gr631568, reworked for td632689). Granted row locks never reach
#: ``pg_locks`` — they live in the tuple header, and a raw ``xmax``
#: cannot say whether the number it holds is an xid or a multixact:
#: that flag lives in ``t_infomask``, which no SQL-visible column
#: exposes, and the two ID spaces overlap, so guessing by lookup
#: success can name a backend that has nothing to do with the row.
#: Instead a dedicated connection asks for each lock itself: ``FOR
#: UPDATE`` conflicts with every row-lock mode including the ``FOR KEY
#: SHARE`` a worker's foreign-key write takes, and when it waits, the
#: lock manager itself resolves the holder — a shared lock's multixact
#: expands to its live member xids, a stale ``xmax`` from a finished
#: transaction blocks nobody — so every backend the wait names really
#: holds the lock.
_ROW_LOCK_PROBES: tuple[tuple[str, str], ...] = (
    ("refs", "SELECT 1 FROM refs WHERE ref_id = %(ref)s FOR UPDATE"),
    ("chunks", "SELECT 1 FROM chunks WHERE ref_id = %(ref)s FOR UPDATE"),
    ("ref_tags", "SELECT 1 FROM ref_tags WHERE ref_id = %(ref)s FOR UPDATE"),
    (
        "links",
        "SELECT 1 FROM links WHERE src_ref_id = %(ref)s OR dst_ref_id = %(ref)s "
        "FOR UPDATE",
    ),
    (
        "chunk_claims",
        "SELECT 1 FROM chunk_claims cc "
        "JOIN chunks c ON c.chunk_id = cc.chunk_id "
        "WHERE c.ref_id = %(ref)s FOR UPDATE OF cc",
    ),
    (
        "chunk_embeddings",
        "SELECT 1 FROM chunk_embeddings ce "
        "JOIN chunks c ON c.chunk_id = ce.chunk_id "
        "WHERE c.ref_id = %(ref)s FOR UPDATE OF ce",
    ),
    (
        "chunk_summaries",
        "SELECT 1 FROM chunk_summaries cs "
        "JOIN chunks c ON c.chunk_id = cs.chunk_id "
        "WHERE c.ref_id = %(ref)s FOR UPDATE OF cs",
    ),
)

#: The table-level half of the same probe: ROW EXCLUSIVE is the mode
#: the write's INSERT/DELETE takes, so only the modes that genuinely
#: conflict with it (SHARE and above) can hold it up — a
#: ``ShareUpdateExclusive`` holder such as a vacuum never makes the
#: probe wait and can no longer be reported as the blocker (td632689).
_TABLE_LOCK_PROBE_SQL = (
    "LOCK TABLE refs, chunks, ref_tags, links, ref_events, "
    "chunk_claims, chunk_embeddings, chunk_summaries, tags "
    "IN ROW EXCLUSIVE MODE"
)

#: Per-statement wait bound on the lock-taker: long enough for the
#: observer's poll to see the queued request, short enough that
#: replaying every lock the write needed stays a bounded diagnostic
#: on a path that has already burned its retry budget.
_LOCK_PROBE_TIMEOUT_MS = 400

#: Observer cadence and total budget for the probe pair.
_LOCK_PROBE_POLL_S = 0.025
_LOCK_PROBE_BUDGET_S = 8.0

#: What the lock-taker backend is currently waiting on, joined to the
#: backends blocking it. ``pg_blocking_pids`` walks the wait queue with
#: the lock manager's own conflict matrix — for a shared row lock it
#: reports the live members of the multixact, which is the resolution
#: reading ``xmax`` could only guess at.
_LOCK_WAIT_SQL = """
    SELECT l.locktype, l.mode, l.relation::regclass::text AS rel,
           l.transactionid::text AS xid,
           unnest(pg_blocking_pids(l.pid)) AS blocker
      FROM pg_locks l
     WHERE l.pid = %(pid)s AND NOT l.granted
"""

#: backend pid → its live session row. ``query`` resolves for same-role
#: backends, so a worker stage's claim/write SQL shows verbatim.
_BLOCKER_BACKEND_SQL = """
    SELECT a.pid, a.usename,
           a.application_name AS app, a.backend_type AS btype,
           a.state::text AS state,
           COALESCE(a.wait_event_type || ':' || a.wait_event, '-') AS wait,
           EXTRACT(epoch FROM now() - a.xact_start)::int AS age_s,
           left(a.query, 120) AS query
      FROM pg_stat_activity a
     WHERE a.pid = ANY(%(pids)s)
"""

#: Max memories that one ``supersede`` call may fold into a survivor.
#: A guardrail, not a quota — the agent can do several small merges.
#: Bounds the blast radius / review cost of a single consolidation;
#: a 30-way merge is almost always over-eager.
_SUPERSEDE_MAX_MERGE = 10

#: Provenance tag forced onto every supersede survivor.
_DREAM_CONSOLIDATED = Tag.closed("DREAM", "consolidated")
# DREAM values only system code mints: ``consolidated`` (the supersede merge)
# and ``acquire`` (paper stubs). ``speculative`` stays agent-writable -- the
# dream agent itself marks its hunches with it through ``put``.
_DREAM_SYSTEM_VALUES = frozenset({"consolidated", "acquire"})


def _refuse_system_dream(tags: list[str] | None, *, verb: str) -> None:
    for t in tags or []:
        if not isinstance(t, str):
            continue
        # The *resolved* closed namespace and value decide (gr802627
        # review): the closed ``DREAM:<value>`` spelling and a bare
        # flag ``Tag.parse_strict`` canonicalises into it on this
        # kind (``consolidated`` lands as ``DREAM:consolidated`` at
        # the parser) both refuse — while an ``OPEN:``-sentinel
        # spelling resolves to the stored open row it names, never
        # the closed axis, and writes through.
        stored = _stored_tag_form(t.strip())
        prefix, sep, value = stored.partition(":")
        if sep and prefix == "DREAM" and value in _DREAM_SYSTEM_VALUES:
            raise BadInput(
                f"{verb} on the memory kind cannot write {t!r} -- "
                f"DREAM:{value} is system-set provenance, "
                "not author-writable",
                next=(
                    "DREAM:consolidated is stamped by "
                    "supersede merges; DREAM:acquire only by paper "
                    "stubs. Mark a low-confidence hunch with "
                    "tags=['DREAM:speculative'] instead"
                ),
            )


def _refuse_system_stale(tags: list[str] | None, *, verb: str) -> None:
    """``STALE:`` is system-set, not author-writable — the
    retraction-ripple hook recomputes and sets/clears it on every
    retraction-edge add or remove, so an author write would fight the
    recompute (the next ripple silently overwrites it anyway).

    The *resolved* closed namespace decides (gr802627 review): the
    closed ``STALE:<value>`` spelling and a bare flag
    ``Tag.parse_strict`` canonicalises into the axis on this kind
    (``retracted-premise`` lands as ``STALE:retracted-premise`` at
    the parser) both refuse — while an ``OPEN:``-sentinel spelling
    resolves to the stored open row it names and passes."""
    for t in tags or []:
        if not isinstance(t, str):
            continue
        stored = _stored_tag_form(t.strip())
        head, sep, _ = stored.partition(":")
        if sep and head == "STALE":
            raise BadInput(
                f"{verb} on the memory kind cannot write {t!r} — "
                "STALE: is system-set, not author-writable",
                next=(
                    "STALE:retracted-premise is derived and recomputed "
                    "automatically by the retraction-ripple hook "
                    " whenever a retracts/raises-concern-about "
                    'edge is added or removed — see get {"path": "memory/get", '
                    '"id": "<N>", "view": "argument"} to read it, not '
                    'create {"path": "memory/tag"} to set it'
                ),
            )


#: Chunk kind holding a memory's body prose (migration 0050). The prose
#: moved off ``refs.title`` — the header is a short title, the body a chunk
#: (embedded + keyworded like ``gripe_body``).
_BODY_KIND = "memory_body"

#: ``view=`` spellings agents reach for on a concrete ``get`` that mean
#: "just read the node" or the link neighbourhood (gr503547 — 7 refusals
#: across 3 gardening sessions). The plain read already is the complete
#: node (body + meta + hook), so ``'full'`` folds to the default view;
#: ``'index'`` reads as the links view (the hub index). ``'body'`` is
#: the ``~body`` section read and ``'meta'`` the shared meta view —
#: each handled on its own branch, not folded (gr631571: the fold
#: answered "show me the body/meta" with the card plus its link rows);
#: ``'trust'`` likewise reads its own branch (gr823455 review: the fold
#: returned the card minus the trust stamp the view asked for).
#: Each alias runs the canonical call and returns with the
#: ``interpreted:`` reading line (gr494831's shape, via
#: :mod:`precis.handlers._interpret`).
_VIEW_ALIASES: dict[str, str | None] = {
    "full": None,
    "index": "links",
    # gr823455: ``'abstract'`` is a paper/patent view — on a memory it
    # is read as "just the node" (the card carries body, meta, hook).
    "abstract": None,
}

# ── dream-write guards (2026-10 dream hygiene) ──────────────────
#
# The dream's Step-6c threads flooded recall (11k dreams, ~3% recalled in
# 30d), so the writer's discipline lives at the write boundary, not in the
# prompt: a dream-thread create is capped per day and refused when an
# embedding-nearest live thread memory already covers it.

#: Open-tag literals marking a dream thread memory: ``dream-thread``
#: (current — gr504795 moved it off the bare ``thread:``, an empty-valued
#: collision with the gripe ``thread:<slug>`` axis) plus the legacy
#: ``thread:`` pre-rename memories still carry. A ``thread:<slug>``
#: (non-empty value) is a gripe axis tag, never a dream thread.
_THREAD_TAGS = ("dream-thread", "thread:")


#: Max thread-tagged memories any agent may create per rolling 24h —
#: env ``PRECIS_THREAD_DAILY_CAP``, default 6 (twice the prompt's
#: per-cycle cap of three).
def _thread_daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("PRECIS_THREAD_DAILY_CAP", "6")))
    except ValueError:
        return 6


#: Cosine distance at which a new thread body is a near-duplicate of
#: the closest live thread memory's body embedding — tighter than the
#: corpus relevance floor (these are supposed to be *distinct* threads).
_THREAD_DUP_MAX_DISTANCE = 0.15

#: Default ``auto_refresh_days`` stamped on a DREAM-tagged memory when the
#: writer didn't set one — thread dreams decay slower (the
#: consolidation sweep gives them a 90-day horizon) than plain dreams (60d).
_DREAM_REFRESH_DAYS = 60
_DREAM_THREAD_REFRESH_DAYS = 90


def _dream_stamp_defaults(tags: list[str] | None) -> tuple[int | None, bool]:
    """``(auto_refresh_days, add_space_research)`` a DREAM-tagged create
    should default to. ``add_space_research`` is True when the tag list
    carries a ``DREAM:*`` but no ``SPACE:*`` — system writers pass
    ``default_tags=False`` and would otherwise land a dream unspaced.

    The scan reads each tag's *stored* form, not its raw spelling: a
    bare ``speculative`` parses to ``DREAM:speculative`` on this kind
    (gr802627), so a raw ``startswith`` check would skip the refresh
    default the write's own ``parse_strict`` is about to engage (and a
    bare ``personal`` — stored ``SPACE:personal`` — would wrongly
    trigger the ``SPACE:research`` stamp)."""
    canon = [_stored_tag_form(t) for t in tags or []]
    if not canon or not any(t.startswith("DREAM:") for t in canon):
        return None, False
    days = (
        _DREAM_THREAD_REFRESH_DAYS
        if any(t in canon for t in _THREAD_TAGS)
        else _DREAM_REFRESH_DAYS
    )
    has_space = any(t.startswith("SPACE:") for t in canon)
    return days, not has_space


#: Longest auto-derived title (first line, capped) when a writer doesn't
#: pass an explicit ``title=``. Matches the migration-0050 backfill rule.
_TITLE_MAX = 80

#: ``meta=`` keys a caller may write on put/edit. ``hook`` is the one-line
#: index text of a ``SPACE:repo-dev`` memory (``precis memory index``);
#: ``expires`` is the node's declared expiry instant (the garden's
#: review-due signal — and on ``SPACE:scratch`` the auto-retire override,
#: gr568398); ``order`` is a numeric reading-order rank a child's
#: ``view='toc'`` parent listing sorts on (gr631890).
_META_ALLOWED = ("hook", "type", "expires", "order")

#: ``meta.expires`` duration grammar — mirrors the alias handler's
#: ``expires=`` (``'7d'``/``'12h'``/``'30m'``/``'2w'``), resolved at write
#: into the absolute instant the stored meta carries.
_EXPIRES_DURATION_RE = re.compile(r"^(\d+)\s*([mhdw])$")
_EXPIRES_DURATION_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

#: Upper bound of ``id='/threads'``'s ``args={'days': N}`` window.
_THREADS_MAX_DAYS = 3650

#: ``id='/review'``'s stall floor (gr681310): a memory counts as
#: processing-outstanding only after sitting untouched this many hours —
#: a fresh write is expected to be pending while the workers tick.
_REVIEW_STALL_HOURS = 6

#: Upper bound of ``id='/review'``'s ``args={'hours': N}`` window.
_REVIEW_MAX_HOURS = 24 * 365

#: ``id='/review'``'s processing scan reads only this many newest edits —
#: ``processing_report`` costs one statement per memory.
_REVIEW_PROCESSING_SAMPLE = 50

#: ``args={'scratch_for': '<owner>'}`` on ``put`` — the task-scratch pair
#: (gr605669): ``SPACE:scratch`` plus the ``scratch-for:<owner>`` tag a
#: ring ``tags`` filter or ``search(tags=[…])`` scopes to one task. The
#: owner is a handle-shaped id (``td575121``, ``gr605669`` — the task
#: whose agents share the scratch); a ``scratch-for:`` prefix is
#: tolerated and stripped, and case folds the way open tags do.
_SCRATCH_OWNER_RE = re.compile(r"^(?:scratch-for:)?([a-z]{2}\d+)$")


def _stored_tag_form(tag: Any) -> str:
    """The canonical string ``Tag.parse_strict`` stores for ``tag`` — the
    ``OPEN:`` display sentinel stripped, open tags case-folded — or the
    raw spelling when it won't parse (the downstream yield redirect may
    still rewrite it, and the same ``BadInput`` surfaces there)."""
    try:
        return str(Tag.parse_strict(tag, kind="memory"))
    except BadInput:
        return tag if isinstance(tag, str) else str(tag)


def _scratch_for_tags(
    tags: list[str] | None,
    untags: list[str] | None,
    scratch_for: Any,
) -> list[str]:
    """``tags`` plus the task-scratch pair ``scratch_for`` spells —
    ``SPACE:scratch`` and ``scratch-for:<owner>`` — deduped. The pair is
    one partition: a supplied ``SPACE:`` other than scratch, a different
    ``scratch-for:`` owner, or an ``untags`` touching either contradicts
    it and is refused. The checks compare each tag's *stored* form, not
    its raw spelling — ``OPEN:scratch-for:<other>`` or
    ``Scratch-For:<other>`` would otherwise slip a second owner past a
    raw-string test and land it beside ``scratch_for``'s (td607021)."""
    m = _SCRATCH_OWNER_RE.match(str(scratch_for).strip().lower())
    if m is None:
        raise BadInput(
            f"args['scratch_for'] must be a handle-shaped owner like "
            f"'td575121' or 'gr605669', got {scratch_for!r}",
            next='create {"path": "memory/put", "text": "…", "scratch_for": "td<N>"}',
        )
    owner = m.group(1)
    out = list(tags or [])
    stored = [_stored_tag_form(t) for t in out]
    foreign_space = [
        s for s in stored if s.startswith("SPACE:") and s != "SPACE:scratch"
    ]
    if foreign_space:
        raise BadInput(
            f"args['scratch_for'] sets SPACE:scratch — it can't combine "
            f"with the {foreign_space} tag(s) already passed",
            next="drop the SPACE tag (the scratch pair is the partition), "
            "or pass tags=[...] without scratch_for",
        )
    other_owner = [
        s
        for s in stored
        if s.startswith("scratch-for:") and s != f"scratch-for:{owner}"
    ]
    if other_owner:
        raise BadInput(
            f"args['scratch_for'] sets scratch-for:{owner} — the tags "
            f"already name {other_owner}; one task owns a scratch node",
            next="drop the conflicting scratch-for tag, or drop scratch_for",
        )
    if untags:
        stored_untags = [_stored_tag_form(t) for t in untags]
        clash = [
            s
            for s in stored_untags
            if s == "SPACE:scratch" or s.startswith("scratch-for:")
        ]
        if clash:
            raise BadInput(
                f"args['scratch_for'] sets the task-scratch pair; untags "
                f"{clash} contradicts it",
                next="drop scratch_for, or drop the clashing untags",
            )
    for tag in ("SPACE:scratch", f"scratch-for:{owner}"):
        if tag not in stored:
            out.append(tag)
            stored.append(tag)
    return out


def _expires_meta(value: Any) -> str:
    """Normalize a writable ``meta.expires`` to ``YYYY-MM-DDTHH:MM:SSZ`` —
    an ISO date/datetime, a ``datetime``, or a ``<n>[mhdw]`` duration from
    now. Anything else is a BadInput: a stored value the sweep and garden
    cannot parse would silently act as no expiry at all."""
    when = as_utc(value)
    if when is None and isinstance(value, str):
        m = _EXPIRES_DURATION_RE.match(value.strip().lower())
        if m:
            when = datetime.now(UTC) + timedelta(
                **{_EXPIRES_DURATION_UNITS[m.group(2)]: int(m.group(1))}
            )
    if when is None:
        raise BadInput(
            f"meta['expires'] must be an ISO date or a duration like '30d', "
            f"got {value!r}",
            next="meta={'expires': '7d'} or meta={'expires': '2026-12-31'}",
        )
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


#: Keys one ``ops=[{...}]`` dict may carry on ``edit`` — the single-op
#: anchored vocabulary plus ``op`` for the op kind (the
#: ``ops=[{'op': ...}]`` convention the structure kind already uses).
_OPS_KEYS = frozenset(
    {"op", "find", "text", "before", "after", "where", "match", "nth"}
)
_OPS_KINDS = ("find-replace", "insert", "append")
_MEMORY_TYPES = ("user", "feedback", "project", "reference")
_CREATE_EDGE_META_KEYS = frozenset((*MACHINE_EDGE_META_KEYS, "evidence"))


def _validate_meta(
    meta: Any,
    *,
    ruling: bool = False,
    existing: dict[str, Any] | None = None,
    creating: bool = False,
) -> dict[str, Any]:
    """Check a caller's ``meta=`` and return the cleaned patch.

    ``hook`` is a non-empty single-line ``str`` (stripped); ``type`` is one of
    user/feedback/project/reference (the mirror export's ``metadata.type``).
    A node tagged ``ruling`` (``ruling=True``) also takes ``ruled_by`` /
    ``ruled_on`` / ``status`` / ``review_by``
    (:func:`precis.utils.memory_rulings.validate_ruling_meta`; ``existing`` =
    the node's meta on an edit, ``None`` on a create, which stamps the
    defaults). Anything else raises :class:`BadInput` naming the allowed keys.
    ``creating=True`` (a ``put``) also makes a rejection of creation-edge keys
    (model/run_id/why/evidence…) point at the ``put(link=…)`` route; an edit
    never gets that hint, since it would steer a repair into a second memory.
    """
    example = "meta={'hook': 'one-line index text'}"
    ruling_note = f"; a node tagged {RULING_TAG!r} also takes {list(_RULING_META_KEYS)}"
    if not isinstance(meta, dict):
        raise BadInput(
            f"meta= must be a dict, got {type(meta).__name__}; "
            f"allowed keys: {list(_META_ALLOWED)}{ruling_note}",
            next=example,
        )
    unknown = sorted(
        str(k) for k in meta if k not in _META_ALLOWED and k not in _RULING_META_KEYS
    )
    if unknown:
        next_step = example
        edge_keys = sorted(set(unknown) & _CREATE_EDGE_META_KEYS)
        if creating and edge_keys:
            # The caller is following the creation-edge annotation shape
            # (precis-memory-help) without a link= for it to land on —
            # name that route instead of the bare allowlist (gr725289).
            next_step = (
                f"meta key(s) {edge_keys} annotate the creation edge, not "
                'the memory: pass them on create {"path": "memory/put", "link": "<target>", "rel": "derived-from", "meta": {}}'
                " so they land on the edge, "
                "or drop them"
            )
        raise BadInput(
            f"meta= key(s) {unknown} not writable on the memory kind; "
            f"allowed keys: {list(_META_ALLOWED)}{ruling_note}",
            next=next_step,
        )
    ruling_keys = {k: meta[k] for k in _RULING_META_KEYS if k in meta}
    if ruling_keys and not ruling:
        raise BadInput(
            f"meta= key(s) {sorted(ruling_keys)} only apply to a node tagged "
            f"{RULING_TAG!r}, and this one is not",
            next='create {"path": "memory/put", "tags": ["ruling"], "text": "…", "meta": {"ruled_by": "Reto"}}'
            " for a new ruling, or "
            'create {"path": "memory/tag", "id": "<N>", "add": ["ruling"]} first',
        )
    out: dict[str, Any] = {}
    if "hook" in meta:
        hook = meta["hook"]
        if not isinstance(hook, str):
            raise BadInput(
                f"meta['hook'] must be a str, got {type(hook).__name__}",
                next=example,
            )
        hook = hook.strip()
        if not hook:
            raise BadInput("meta['hook'] must be non-empty", next=example)
        if "\n" in hook or "\r" in hook:
            raise BadInput("meta['hook'] must be one line (no newline)", next=example)
        out["hook"] = hook
    if "type" in meta:
        if meta["type"] not in _MEMORY_TYPES:
            raise BadInput(
                f"meta['type'] must be one of {list(_MEMORY_TYPES)}, "
                f"got {meta['type']!r}",
                # The repo-dev section taxonomy (threads/gotchas/…) is a
                # *tag* axis, not meta['type'] — agents conflate them
                # (gr484231). Name both spellings so the recovery lands.
                next=(
                    "meta={'type': 'reference'} — for the repo-dev node "
                    "type use the tag axis instead: "
                    "tags=['section:threads|runbooks|gotchas|workflow|reference']"
                ),
            )
        out["type"] = meta["type"]
    if "expires" in meta:
        out["expires"] = _expires_meta(meta["expires"])
    if "order" in meta:
        order = meta["order"]
        if isinstance(order, bool) or not isinstance(order, (int, float)):
            raise BadInput(
                f"meta['order'] must be a number, got {order!r}",
                next=(
                    "meta={'order': 3} ranks a child in its parent's "
                    "view='toc' listing — lower reads first"
                ),
            )
        out["order"] = order
    if ruling:
        out.update(validate_ruling_meta(ruling_keys, existing=existing))
    return out


def _bracketed_id_list(raw: str) -> list[str] | None:
    """``'[me1~body, me2~body]'`` → ``['me1~body', 'me2~body']``.

    An ``id=[...]`` batch stringified to one string on the way in
    (gr631571). ``None`` when the value isn't bracketed or any element
    parses empty — it keeps its ordinary single-id error path.
    """
    s = raw.strip()
    if len(s) < 3 or not (s.startswith("[") and s.endswith("]")):
        return None
    items = [t.strip().strip("'\"").strip() for t in s[1:-1].split(",")]
    if not items or any(not t for t in items):
        return None
    return items


def _ruling_ack(meta: dict[str, Any]) -> str:
    """The create ack's line naming the ruling keys the write stamped."""
    stamped = ", ".join(f"{k}={meta[k]}" for k in _RULING_META_KEYS if k in meta)
    return f"\nruling meta: {stamped}" if stamped else ""


def _rehome_ack(rehome: ChunkLinkRehome | None) -> str:
    """The body-edit ack's edge re-home tail (gr782951): the re-points,
    then the disclosure for an edge the rewrite still loses — one that
    would collapse onto an identical surviving edge or self-loop, whose
    ``evidence_anchors`` go with it."""
    if rehome is None:
        return ""
    out = ""
    if rehome.moved:
        out += f" re-pointed {rehome.moved} edge(s) onto the new body chunk."
    if rehome.dropped:
        out += (
            f" dropped {len(rehome.dropped)} edge(s) that could not "
            "re-point (collided with an identical surviving edge, or "
            "self-looped on the rewrite)"
        )
        if rehome.evidence_lost:
            out += f" — {rehome.evidence_lost} evidence anchor(s) went with them"
        out += "."
    return out


def _expiry_line(store: Store, ref: Ref, tags: list[Tag]) -> str | None:
    """Render the applicable sweep action or the garden review date."""
    from precis.utils.memory_threads import STALE_DAYS, expiry_line
    from precis.workers.memory_thread_sweep import (
        scratch_retirement_date,
        thread_has_pending_ask,
        thread_sweep_rule,
    )

    if ref.retired_at is not None:
        return None
    sections = frozenset(
        t.value[len("section:") :]
        for t in tags
        if t.namespace == "open" and t.value.startswith("section:")
    )
    spaces = {t.value for t in tags if t.prefix == "SPACE"}
    help_ref = "see precis-architecture-help"
    if "index" not in sections and spaces == {"scratch"}:
        expires = scratch_retirement_date(
            store, ref.meta or {}, ref.updated_at, [str(t) for t in tags]
        )
        return (
            f"scratch sweep retires from recall on or after {expires.date().isoformat()} "
            f"(rule s) — {help_ref}"
        )
    if "threads" in sections and "index" not in sections:
        rule = thread_sweep_rule(store, ref.id)
        if rule in {"a", "b"}:
            return f"retires from recall on the next thread sweep (rule {rule}) — {help_ref}"
        if thread_has_pending_ask(store, ref.id):
            return (
                "ask pending in the daily review (thread sweep: extend / retire / "
                f"transfer; the thread stays in recall until answered) — {help_ref}"
            )
        if rule == "s":
            return (
                f"thread review deferred while the body has a recent date — {help_ref}"
            )
        due = (ref.updated_at + timedelta(days=STALE_DAYS)).date().isoformat()
        return (
            f"review due {due} (thread sweep asks extend/retire/transfer; "
            f"stays in recall) — {help_ref}"
        )
    if any(t.prefix == "DREAM" for t in tags):
        return None
    return expiry_line(ref.title or "", sections, ref.meta or {}, ref.updated_at)


class MemoryHandler(AuditedRetirementHandler):
    #: Agent-authored assertions (graph-node-trust-state slice 1).
    trust_origin: ClassVar[str | None] = "generated"
    spec: ClassVar[KindSpec] = KindSpec(
        kind="memory",
        title="Memory",
        description=(
            "Notes, decisions, ideas, questions. Numeric id assigned on "
            "create. Short title in the header, body prose in a chunk. "
            "Sub-kind via 'kind:' open tag."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        modes=("process",),
        # In-place rewrite via edit(mode='replace', text='...') (broad-pass
        # finding #5), or an anchored find-replace / insert. Same id, links stay attached, audit trail lands
        # in ref_events as a ``body_replaced`` row (view='log').
        supports_edit=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
        # edit()'s accepted modes: 'replace' (whole body), the file-kind
        # anchored pair, and 'append' (tack text= onto the end, no anchor —
        # the word agents reach for when updating a thread/resume node;
        # gr484228). 'audit' re-runs every AUDIT detector without a body
        # write (gr688899 — the re-audit door for a stale flag). See
        # todo.py's annotation (gr292913) for why an omitted mode= still
        # needs this declaration.
        edit_modes=(
            "replace",
            "find-replace",
            "insert",
            "append",
            "delete",
            "audit",
        ),
    )

    kind: ClassVar[str] = "memory"
    sense: ClassVar[str] = "memory"

    # Every memory lands in a space; a caller's own ``SPACE:`` tag replaces
    # this (closed tags add with ``replace_prefix``). ``repo-dev`` is the
    # dev-harness memory (me690866).
    default_tags_on_create: ClassVar[tuple[str, ...]] = ("SPACE:research",)

    # The body lives in a `memory_body` chunk (ord>=0), embedded + keyworded
    # by the standard workers — that chunk is the memory's single embed
    # source. The body-text card is gone (migration 0050): emitting it too
    # would double-embed the same prose. ``emits_card`` stays False; the
    # separate *header* card (title + hook only, never the body — migration
    # 0198) is written by ``ChunksOps.sync_header_card`` on every write path
    # and opted into search via ``search_card_kinds``.
    emits_card: ClassVar[bool] = False
    search_card_kinds: ClassVar[tuple[str, ...] | None] = ("card_combined",)

    # On create/edit, resolve `kind:ref` handles in the body and write
    # `related-to` links to them — so a memory is findable from the refs
    # it cites, not just by its own text. See `_sync_mention_links`.
    autolink_mentions: ClassVar[bool] = True

    # Reinforce first-line discipline at write time (filler-title nudge +
    # skill pointer in the create ack). See precis-firstline-help.
    firstline_discipline: ClassVar[bool] = True

    # Prose lives in the `memory_body` chunk, so search the chunks grouped
    # by ref (base title-only search would miss the body). Heat salience on
    # the hits — memories are the dream frontier. Shared machinery in
    # NumericRefHandler._search_body_chunks / _body_search_hits.
    search_body_chunks: ClassVar[bool] = True
    heat_salience_on_body_search: ClassVar[bool] = True
    # Recall fusion (gr548265): rescue, recency prior, gotcha quota over the
    # fused pool — :meth:`_rerank_fused`, ``precis.utils.memory_fusion``.
    fused_rerank: ClassVar[bool] = True

    #: ``view='index'`` is this kind's complete-handle-list render —
    #: ``view='ids'``/``'list'`` are refused by ``_search_inner``, so the
    #: weak-match fold hint must name 'index' (gr538076).
    search_ids_view: ClassVar[str] = "index"
    #: An overflowing queryless list names its ``section:`` groups
    #: (threads/gotchas/runbooks/workflow/reference — gr639965): the one
    #: axis every graph-memory node carries.
    facet_axis: ClassVar[str | None] = "section"
    # get/tag/link take id=[...]; get is overridden below to render each memory in
    # full (memories are short — the point of batching them is to read them).
    batch_ids: ClassVar[bool] = True
    #: ``edit(id=[...])`` runs the handler's own one-transaction batch.
    edit_id_list: ClassVar[str] = "native"

    # Carry call-local title/argument/index fields through the base's create
    # plumbing; shared handler instances must never stage request state.
    accepts_put_meta: ClassVar[bool] = True

    def link(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        **kw: Any,
    ) -> Response:
        """Selection records keep candidate rejection reasons on their edges.

        ``reason=`` is the kwarg spelling of ``meta={'reason': …}`` —
        folded in by :func:`merge_link_reason` (gr626896: the refusal
        that suggests ``reason='.'`` names a call that now works).
        """
        if id is None:
            raise BadInput(
                "memory link requires id=",
                next='create {"path": "memory/link", "id": "<record>", "target": "kind:id", "rel": "..."}',
            )
        if isinstance(id, list):
            if meta is not None or reason is not None:
                raise BadInput(
                    "link meta requires a single memory id",
                    next="link each selection record separately with its own meta.reason",
                )
            response = self._link_batch(id, target=target, mode=mode, rel=rel)
        else:
            response = self._link(
                id=id,
                target=target,
                mode=mode,
                rel=rel,
                meta=merge_link_reason(meta, reason, mode=mode),
            )
        try:
            # Inspect both ends after the write (and after a batch commits):
            # adding a part-of edge grows the target's child collection.
            ref_ids = {
                self._coerce_id(i) for i in (id if isinstance(id, list) else [id])
            }
            if target is not None:
                # Target inspection is optional. The source hints still apply
                # if the target cannot be resolved after the write.
                try:
                    resolved = parse_link_target(
                        canonical_python_target(
                            target,
                            hub=self.hub,
                            store=self.store,
                            remove=mode == "remove",
                        ),
                        store=self.store,
                        include_retired=mode == "remove",
                    )
                    if resolved.kind == "memory":
                        ref_ids.add(resolved.ref_id)
                except Exception:
                    log.debug("memory link ack target lookup failed", exc_info=True)
            hints = [
                hint for rid in sorted(ref_ids) for hint in sub_hub_hints(self, rid)
            ]
            body = response.body + render_next_section(hints)
            return replace(response, body=body)
        except Exception:
            log.debug("memory link ack hints skipped", exc_info=True)
            return response

    def _link(
        self,
        *,
        id: str | int,
        target: str | None,
        mode: str,
        rel: str | None,
        meta: dict[str, Any] | None = None,
    ) -> Response:
        """A route edge is an audit input: its write re-checks the flag.

        ``AUDIT:missing-route`` used to move only on a body write, so a node
        fixed by ``link(rel='cites')`` stayed in the audit queue (gr688899).
        A passive spelling stores the edge on the target. A bare remove
        deletes only the caller's outgoing edges.
        """
        response = super()._link(id=id, target=target, mode=mode, rel=rel, meta=meta)
        try:
            relation = validate_relation(rel, store=self.store)
            flipped = canonical_relation(relation)
            bare_remove = mode == "remove" and rel is None
            if bare_remove or (flipped or relation) in _ROUTE_RELATIONS:
                ends = set() if flipped else {self._coerce_id(id)}
                if flipped:
                    # The write already acted on the canonical spelling; a
                    # target that no longer parses must not skip the source.
                    try:
                        dst = parse_link_target(
                            canonical_python_target(
                                target or "",
                                hub=self.hub,
                                store=self.store,
                                remove=mode == "remove",
                            ),
                            store=self.store,
                            include_retired=True,
                        )
                    except (BadInput, NotFound):
                        dst = None
                    if dst is not None and dst.kind == self.kind:
                        ends.add(dst.ref_id)
                    if not ends:
                        ends.add(self._coerce_id(id))
                for ref_id in sorted(ends):
                    self._reaudit_route(ref_id)
        except Exception:
            log.warning("memory route re-audit failed open", exc_info=True)
        return response

    # ── list-view filters (id='/<view>') ────────────────────────────

    def _supported_list_views(self) -> tuple[str, ...]:
        # /recent (base) + /sticky (union of sticky:thread and
        # sticky:global). Broad-pass finding #10. The sticky scope
        # distinction (per-thread vs global) lives on the tag; this
        # view shows the union so the agent can see "what's pinned
        # right now" at a glance. /toc is the kind's generated table
        # of contents (gr568237): every root of the live graph, the
        # same paged forest render ``search(view='toc')`` runs. /threads
        # is the live-threads roster (gr681310): ``args={'days': N}``.
        # /review is the lint/health view (gr681310): memories under
        # review plus stalled processing; ``args={'hours': N}``.
        return ("recent", "sticky", "toc", "threads", "review")

    #: ``id='/toc'`` pages under the byte budget like the tag forest —
    #: ``args={'page': N, 'page_size': M}`` (gr568237).
    paged_list_views: ClassVar[frozenset[str]] = frozenset({"toc"})

    def _list_view(
        self,
        view: str,
        *,
        page: int = 1,
        page_size: int | None = None,
        sort: str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
    ) -> Response | None:
        if view == "toc":
            if sort is not None:
                raise BadInput(
                    "sort= is not applied by id='/toc' — it orders by title",
                    next='get {"path": "memory/get", "id": "/toc"}',
                )
            if closed_since is not None or closed_until is not None:
                raise BadInput(
                    "closed_since=/closed_until= bound a closure list — "
                    "id='/toc' is the live forest",
                    next='get {"path": "memory/get", "id": "/toc"}',
                )
            from precis.handlers._memory_toc import render_kind_toc

            return render_kind_toc(self.store, page=page, page_size=page_size)
        if view == "sticky":
            return self._render_sticky()
        if view == "threads":
            return self._render_threads()
        if view == "review":
            return self._render_review()
        return super()._list_view(view)

    def _render_threads(self, days: int | str | None = None) -> Response:
        """``id='/threads'``: the live-threads roster (gr681310).

        Top-level ``section:threads`` nodes of ``SPACE:repo-dev`` edited in
        the last ``days`` days, newest first — the list ``precis memory
        index`` renders, through the same ``_live_thread_lines``.
        """
        from precis.cli.memory import (
            LIVE_THREAD_DAYS,
            SPACE_TAG,
            THREADS_TAG,
            _live_thread_lines,
            _load_nodes,
        )

        try:
            n = LIVE_THREAD_DAYS if days is None else int(str(days))
        except ValueError:
            n = 0
        if not 1 <= n <= _THREADS_MAX_DAYS:
            raise BadInput(
                f"days= must be a positive integer up to {_THREADS_MAX_DAYS}, "
                f"got {days!r}",
                next=render_verb("get", "memory", id="/threads", days=LIVE_THREAD_DAYS),
            )
        lines, total = _live_thread_lines(
            self.store, _load_nodes(self.store), days=n, now=None
        )
        scope = f"{SPACE_TAG} {THREADS_TAG}"
        out = [
            f"# {len(lines)} live thread{'' if len(lines) == 1 else 's'} "
            f"({scope}, edited ≤{n} days)"
            if lines
            else f"no threads edited in the last {n} days ({scope})",
            *lines,
        ]
        older = total - len(lines)
        if older:
            out.append(
                f"(+{older} older thread node{'' if older == 1 else 's'}: "
                f"{render_verb('get', 'memory', id='/threads', days=min(2 * n, _THREADS_MAX_DAYS))})"
            )
        return Response(body="\n".join(out))

    def _render_review(self, hours: int | str | None = None) -> Response:
        """``id='/review'``: memories under review or stalled (gr681310).

        *Under review* lists live memories carrying an open
        ``memory-review`` todo
        (:func:`precis.utils.memory_hubs.review_todos`) or an open
        ``raises-concern-about`` gripe
        (:func:`precis.utils.memory_hubs.open_memory_gripes`), each with
        the todo or gripe handle and date. *Processing outstanding*
        checks the 50 most recently edited memories untouched for
        ``hours`` hours (default ``_REVIEW_STALL_HOURS``) and reports the
        ones whose :func:`precis.handlers._memory_processing.processing_report`
        still has an outstanding stage — one statement per candidate, so
        the 50-row sample and the stall floor keep the view cheap.
        """
        from precis.handlers._memory_processing import _stamp, processing_report
        from precis.utils.memory_hubs import open_memory_gripes, review_todos

        try:
            h = _REVIEW_STALL_HOURS if hours is None else int(str(hours))
        except ValueError:
            h = -1
        if not 0 <= h <= _REVIEW_MAX_HOURS:
            raise BadInput(
                f"hours= must be a non-negative integer up to "
                f"{_REVIEW_MAX_HOURS}, got {hours!r}",
                next=render_verb(
                    "get", "memory", id="/review", hours=_REVIEW_STALL_HOURS
                ),
            )
        refs = self.store.list_refs(kind=self.kind, order_by="updated_desc", limit=None)
        by_id = {int(r.id): r for r in refs}
        ids = sorted(by_id)
        todos = review_todos(self.store, ids)
        gripes = open_memory_gripes(self.store, ids)
        gripe_days = {
            gid: g.created_at.astimezone(UTC).strftime("%Y-%m-%d")
            for gid, g in self.store.fetch_refs_by_ids(
                (g for gs in gripes.values() for g, _t in gs),
                include_deleted=False,
            ).items()
        }
        flagged = sorted(
            set(todos) | set(gripes),
            key=lambda rid: by_id[rid].updated_at,
            reverse=True,
        )
        n_flagged = len(flagged)
        out = [
            "# /review — memories under review or with stalled processing",
            "",
            f"## Under review — {n_flagged} "
            f"memor{'y' if n_flagged == 1 else 'ies'} with an open "
            "review todo or gripe",
        ]
        for rid in flagged:
            handle = handle_registry.try_format("memory", rid) or f"me{rid}"
            bits = []
            if rid in todos:
                bits.append(", ".join(f"todo {t}" for t in todos[rid].split(",")))
            if rid in gripes:
                bits.append(
                    ", ".join(
                        f"gripe {handle_registry.try_format('gripe', g) or f'gr{g}'}"
                        f":{gripe_days.get(g, 'unknown')}"
                        for g, _t in gripes[rid]
                    )
                )
            out.append(f"- {handle} {by_id[rid].title or ''} — {' · '.join(bits)}")
        if not flagged:
            out.append("none")
        cutoff = datetime.now(UTC) - timedelta(hours=h)
        candidates = [
            r for r in refs[:_REVIEW_PROCESSING_SAMPLE] if r.updated_at <= cutoff
        ]
        stalled: list[tuple[datetime, Ref, str]] = []
        for r in candidates:
            try:
                report = processing_report(self.store, int(r.id))
            except NotFound:
                continue  # retired between the listing and the scan
            stages = [s for s in report.stages if s.outstanding_since is not None]
            if not stages:
                continue
            oldest = min(s.outstanding_since for s in stages if s.outstanding_since)
            names = "; ".join(f"{s.name} ({s.state})" for s in stages)
            stalled.append((oldest, r, names))
        stalled.sort(key=lambda item: item[0])
        out += [
            "",
            f"## Processing outstanding — {len(stalled)} of the "
            f"{len(candidates)} most recently edited memories untouched "
            f"≥{h}h (of {_REVIEW_PROCESSING_SAMPLE} sampled)",
        ]
        for oldest, r, names in stalled:
            handle = handle_registry.try_format("memory", int(r.id)) or f"me{r.id}"
            out.append(
                f"- {handle} {r.title or ''} — {names} "
                f"— oldest outstanding since {_stamp(oldest)}"
            )
            out.append(
                f"  {render_verb('get', 'memory', id=str(handle), view='processing')}"
            )
        if not stalled:
            out.append("none")
        return Response(body="\n".join(out))

    def _render_sticky(self) -> Response:
        """Union of sticky:thread and sticky:global, recency-ordered."""
        thread = self.store.list_refs(kind=self.kind, tags=["sticky:thread"], limit=50)
        glob = self.store.list_refs(kind=self.kind, tags=["sticky:global"], limit=50)
        # Dedup by ref.id (a memory can carry both tags).
        seen: set[int] = set()
        refs = []
        for r in sorted(
            list(thread) + list(glob),
            key=lambda r: r.updated_at,
            reverse=True,
        ):
            if r.id in seen:
                continue
            seen.add(r.id)
            refs.append(r)
        if not refs:
            return Response(
                body=(
                    "no sticky memories. pin one: "
                    'create {"path": "memory/tag", "id": "<N>", "add": ["sticky:thread"]}'
                )
            )
        header = (
            f"# {len(refs)} sticky {self._sense()} "
            f"entr{'y' if len(refs) == 1 else 'ies'}"
        )
        return Response(body=f"{header}\n{self._render_hits_table(refs)}")

    # ── get: default single-ref + view='argument' ─────

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        # ``view='diff'``'s sha (``args={'since': <sha>}``) — forwarded to
        # the base dispatch; declared so the extras gate accepts it here.
        since: str | int | None = None,
        # ``view='members'``'s cursor args (``args={'offset': N,
        # 'depth': D}``) — declared so the extras gate accepts them.
        # ``offset``/``limit`` also page ``view='considerations'``'s
        # judgment history. ``offset`` alone also pages the ``~body``
        # read (gr685357): an over-cap body continues at
        # ``args={'offset': <characters shown>}``.
        offset: int | str | None = None,
        depth: int | str | None = None,
        limit: int | str | None = None,
        event_id: int | str | None = None,
        # ``view='log'``'s payload continuation (gr821012):
        # ``args={'event_id': N, 'payload_offset': M}`` pages the
        # selected event's stored JSON by character — the spelling the
        # drilldown's ``next:`` emits on every numeric-ref kind.
        # ``offset`` keeps the same reading when ``event_id`` is set
        # (the older contract); a disagreeing pair refuses.
        payload_offset: int | str | None = None,
        # ``view='environment'``'s neighbourhood args
        # (``args={'hops': N, 'mermaid': true}``) — declared so the
        # extras gate accepts them (gr570722).
        hops: int | str | None = None,
        mermaid: bool | str | None = None,
        # ``view='links'``'s filters (``args={'rel': 'part-of',
        # 'of_kind': 'todo', 'direction': 'out'}``) — forwarded to the
        # shared links render; declared so the extras gate accepts them
        # (gr631571).
        rel: str | None = None,
        of_kind: str | None = None,
        direction: str | None = None,
        # ``view='grounding'``'s audit selector (``args={'audit':
        # <review_id>}``) renders the named prior judgment — recorded
        # statuses, pins and the decisive passage the audit read —
        # instead of the latest row (gr634490).
        audit: int | str | None = None,
        # The kind TOC (``id='/toc'`` or bare ``view='toc'``) uses
        # ``page`` and ``page_size``. Node members and TOC use ``offset``
        # and ``page_size``. For log and considerations, ``page_size``
        # aliases ``limit``.
        page: int | str | None = None,
        page_size: int | str | None = None,
        # ``id='/threads'``'s recency window (``args={'days': N}``,
        # gr681310) — declared so the extras gate accepts it.
        days: int | str | None = None,
        # ``id='/review'``'s stall floor (``args={'hours': N}``,
        # gr681310) — declared so the extras gate accepts it.
        hours: int | str | None = None,
        # ``args={'max_bytes': N}`` — the caller's stated read bound on
        # a batch of ids (gr676312); forwarded to the per-id view render
        # so its blocks page at the stated size, and re-stated on the
        # ``next:`` continuation. Declared so the args= extras gate
        # passes it; the dispatch chokepoint reads the same value for
        # the fitted-body cap.
        max_bytes: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        if view == "audit":
            view = "retired"
        if days is not None:
            if id != "/threads":
                raise BadInput(
                    'days= only applies to get {"path": "memory/get", "id": "/threads"}',
                    next='get {"path": "memory/get", "id": "/threads", "days": 14}',
                )
            self._check_list_id_view(id, view)
            if any(v is not None for v in (q, page, page_size, hours, _kw.get("sort"))):
                raise BadInput(
                    'id=\'/threads\' takes only "days": "<N>"',
                    next='get {"path": "memory/get", "id": "/threads", "days": 14}',
                )
            return self._render_threads(days)
        if hours is not None:
            if id != "/review":
                raise BadInput(
                    'hours= only applies to get {"path": "memory/get", "id": "/review"}',
                    next='get {"path": "memory/get", "id": "/review", "hours": 6}',
                )
            self._check_list_id_view(id, view)
            if any(v is not None for v in (q, page, page_size, _kw.get("sort"))):
                raise BadInput(
                    'id=\'/review\' takes only "hours": "<N>"',
                    next='get {"path": "memory/get", "id": "/review", "hours": 6}',
                )
            return self._render_review(hours)
        if id == "/links" or (view == "links" and _kw.get("reason") == "missing"):
            return super().get(
                id=id,
                view=view,
                q=q,
                rel=rel,
                of_kind=of_kind,
                direction=direction,
                limit=limit,
                **_kw,
            )
        if page is not None:
            _kw["page"] = page
        if page_size is not None:
            if view in {"log", "considerations"} and q is None:
                if limit is not None and str(limit) != str(page_size):
                    raise BadInput(
                        "page_size= and limit= disagree",
                        next='get {"path": "memory/get", "id": "<N>", "view": "log", "offset": 0, "limit": 10}',
                    )
                limit = page_size
            elif view not in {"members", "toc"} and id != "/toc":
                raise BadInput(
                    "page_size= only applies to paged memory views",
                    next='get {"path": "memory/get", "id": "<N>", "view": "log", "offset": 0, "limit": 10}',
                )
            else:
                _kw["page_size"] = page_size
        # Log offsets count events, or payload characters when event_id
        # selects one event — the drilldown emits the unambiguous
        # ``payload_offset`` spelling, which names payload characters
        # only. Keep members' independent cursor contract.
        if depth is not None and (
            view not in {"members", "toc", "dependants"} or q is not None
        ):
            raise BadInput(
                'depth= only applies to get {"path": "memory/get", '
                '"view": "<members|toc|dependants>"}',
                next='get {"path": "memory/get", "id": "<N>", "view": "members", "depth": 1}',
            )
        if any(v is not None for v in (hops, mermaid)) and (
            view != "environment" or q is not None
        ):
            raise BadInput(
                'hops=/mermaid= only apply to get {"path": "memory/get", "view": "environment"}',
                next='get {"path": "memory/get", "id": "<N>", "view": "environment", "hops": 2}',
            )
        # The ~body read pages by character offset (gr685357): allowed on
        # a single ~body selector or the view='body' spelling, refused
        # everywhere else below.
        body_offset = (
            offset is not None
            and q is None
            and (
                (view == "body" and id is not None and not isinstance(id, list))
                or (
                    isinstance(id, str)
                    and "~" in id
                    and _bracketed_id_list(id) is None
                    and id.rpartition("~")[2].strip() == "body"
                )
            )
        )
        if (
            offset is not None
            and not body_offset
            and (
                view not in {"members", "log", "toc", "considerations"} or q is not None
            )
        ):
            raise BadInput(
                "offset= can only apply to memory view='members', 'log', "
                "'toc', 'considerations' or the ~body read",
                next='get {"path": "memory/get", "id": "me<N>~body", "offset": 0}',
            )
        if limit is not None and (
            view not in {"log", "considerations", "dependants"} or q is not None
        ):
            raise BadInput(
                "limit= only applies to memory view='log', 'considerations' "
                "or 'dependants'",
                next='get {"path": "memory/get", "id": "<N>", "view": "log"}',
            )
        if payload_offset is not None and (
            view != "log" or q is not None or event_id is None
        ):
            raise BadInput(
                "payload_offset= pages the JSON of one selected log "
                'event — it needs view=\'log\' and "event_id": "<N>"',
                next='get {"path": "memory/get", "id": "<N>", "view": "log", "event_id": "<N>"}',
            )
        if event_id is not None and (view != "log" or q is not None):
            raise BadInput(
                "event_id= only applies to memory view='log'",
                next='get {"path": "memory/get", "id": "<N>", "view": "log"}',
            )
        if (
            payload_offset is not None
            and offset is not None
            and str(offset) != str(payload_offset)
        ):
            raise BadInput(
                "offset= and payload_offset= disagree — with event_id "
                "they name the same payload character offset",
                next='get {"path": "memory/get", "id": "<N>", "view": "log", "event_id": "<N>", "payload_offset": "<M>"}',
            )
        if any(v is not None for v in (rel, of_kind, direction)) and (
            view != "links" or q is not None
        ):
            raise BadInput(
                "rel=/of_kind=/direction= only apply to memory view='links'",
                next=(
                    'get {"path": "memory/get", "id": "<N>", "view": "links", "rel": "part-of", "direction": "out"}'
                ),
            )
        if view == "log" and any(
            v is not None for v in (limit, offset, event_id, payload_offset)
        ):
            if (
                id is None
                or isinstance(id, list)
                or (isinstance(id, str) and (id.startswith("/") or "~" in id))
            ):
                raise BadInput(
                    "log arguments require one whole memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "log"}',
                )
        if view == "log" and id is not None and not isinstance(id, list) and q is None:
            from precis.handlers._event_log_render import log_integer, render_event_log

            ref = self._resolve_live_ref(self._coerce_id(id))
            count = (
                50 if limit is None else log_integer(limit, "limit", ref.id, minimum=1)
            )
            raw_off = offset if payload_offset is None else payload_offset
            off = (
                0
                if raw_off is None
                else log_integer(
                    raw_off,
                    "offset" if payload_offset is None else "payload_offset",
                    ref.id,
                    minimum=0,
                )
            )
            selected = (
                None
                if event_id is None
                else log_integer(event_id, "event_id", ref.id, minimum=1)
            )
            return render_event_log(
                self.store,
                ref.id,
                newest_first=True,
                limit=min(count, 100),
                offset=off,
                event_id=selected,
            )
        if isinstance(id, str):
            # An ``id=[...]`` list stringified on the way in —
            # ``'[me1~body, me2~body]'`` (gr631571): parse it back so
            # the batch forms below still apply.
            listed = _bracketed_id_list(id)
            if listed is not None:
                id = cast("list[str | int]", listed)
        if isinstance(id, str) and "~" in id:
            return self._get_section(id=id, view=view, q=q, offset=offset)
        if isinstance(id, list) and any(isinstance(i, str) and "~" in i for i in id):
            return self._get_selector_batch(id, view=view, q=q)
        if (
            isinstance(id, list)
            and view == "links"
            and any(v is not None for v in (rel, of_kind, direction))
        ):
            return self._get_batch_view(
                self._coerce_ids(id),
                view=view,
                max_bytes=max_bytes,
                rel=rel,
                of_kind=of_kind,
                direction=direction,
            )
        if (r := self._route_find(id=id, view=view, q=q)) is not None:
            return r
        # view='argument' on a concrete id renders the kind-scoped argument
        # graph (proof tree + stale-premise + inherited-caveat flags).
        # Path-views (id='/recent', id='/sticky') and the base views
        # (links/log/raw) fall through to NumericRefHandler.get unchanged
        # — same dispatch shape as QuestHandler.get's view='tree'.
        concrete = id is not None and not (isinstance(id, str) and id.startswith("/"))
        if view == "processing":
            if not concrete or isinstance(id, list):
                raise BadInput(
                    "view='processing' requires one memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "processing"}',
                )
            from precis.handlers._memory_processing import processing_report

            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=processing_report(self.store, ref.id).render())
        if view == "smells" and concrete:
            if isinstance(id, list):
                return self._get_batch(id, view=view, max_bytes=max_bytes)
            return render_memory_smells(
                self.store, self._resolve_live_ref(self._coerce_id(id))
            )
        if view == "environment" and concrete:
            if isinstance(id, list):
                raise BadInput(
                    "view='environment' requires one memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "environment", "hops": 2}',
                )
            from precis.handlers import _memory_environment as env

            try:
                n_hops = int(str(hops)) if hops is not None else env._HOPS_DEFAULT
            except (TypeError, ValueError):
                n_hops = 0
            if not 1 <= n_hops <= env._HOPS_MAX:
                raise BadInput(
                    f"hops= must be an integer in 1..{env._HOPS_MAX}, got {hops!r}",
                    next='get {"path": "memory/get", "id": "<N>", "view": "environment", "hops": 3}',
                )
            ref = self._resolve_live_ref(self._coerce_id(id))
            return env.render_environment(
                self.store,
                ref,
                hops=n_hops,
                mermaid=mermaid not in (None, False, "false", "0", ""),
            )
        if view == "members" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return self._render_members(
                ref, offset=offset, depth=depth, page_size=page_size
            )
        if view == "toc" and id is None:
            # gr568237: the kind's own TOC — every root of the live
            # graph, the same paged forest render the tag-scoped
            # ``search(view='toc')`` runs. The ``id='/toc'`` spelling
            # routes through the base's list-view door below.
            if depth is not None or offset is not None:
                raise BadInput(
                    "depth=/offset= bound one node's toc — the kind toc "
                    'pages by "page": "<N>", "page_size": "<M>"',
                    next='get {"path": "memory/get", "id": "<N>", "view": "toc", "depth": 1}',
                )
            from precis.handlers._memory_toc import render_kind_toc

            return interpreted(
                render_kind_toc(self.store, page=page, page_size=page_size),
                ["view='toc' with no id= read as id='/toc' — the kind TOC"],
            )
        if view == "toc" and concrete:
            from precis.handlers._memory_toc import render_node_toc

            ref = self._resolve_live_ref(self._coerce_id(id))
            return render_node_toc(
                self.store, ref, depth=depth, offset=offset, page_size=page_size
            )
        if view == "argument" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return render_argument_view(self.store, ref)
        if view == "grounding" and concrete:
            # gr634490: the claim-level drill-down behind the read's
            # ``grounding:`` line — per-claim status and evidence, the
            # audit history, and the consumers a stale audit reaches.
            if isinstance(id, list):
                raise BadInput(
                    "view='grounding' requires one memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "grounding"}',
                )
            from precis.handlers._memory_grounding import render_grounding_view

            ref = self._resolve_live_ref(self._coerce_id(id))
            return render_grounding_view(self.store, ref, audit_id=audit)
        if view == "considerations" and concrete:
            # gr662069 (me626852): the scope's verdict ledger — current
            # judgments, the reopen queue and the judgment history (one
            # page; ``args={'limit': N, 'offset': M}`` pages it).
            if isinstance(id, list):
                raise BadInput(
                    "view='considerations' requires one memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "considerations"}',
                )
            from precis.handlers._memory_considerations import (
                render_considerations,
            )

            ref = self._resolve_live_ref(self._coerce_id(id))

            def _page_int(value: Any, name: str, minimum: int) -> int:
                try:
                    parsed = int(str(value))
                except (TypeError, ValueError):
                    parsed = minimum - 1
                if parsed < minimum:
                    raise BadInput(
                        f"{name}= must be an integer >= {minimum}, got {value!r}",
                        next=render_verb(
                            "get",
                            "memory",
                            id="<N>",
                            view="considerations",
                            **{name: "<int>"},
                        ),
                    )
                return parsed

            page_limit = 10 if limit is None else _page_int(limit, "limit", 1)
            page_offset = 0 if offset is None else _page_int(offset, "offset", 0)
            return render_considerations(
                self.store,
                ref,
                history_limit=page_limit,
                history_offset=page_offset,
            )
        if concrete and is_eye_view(view):
            return self.eye(id=id, extent=view, q=q)
        if concrete and q is None and view == "body":
            # ``~body`` under the view= spelling (gr631571): the body
            # prose alone, not the card + link rows the fold used to
            # answer. A batch maps it per id via ``_get_batch_view``.
            if isinstance(id, list):
                return self._get_batch_view(
                    self._coerce_ids(id), view="body", max_bytes=max_bytes
                )
            ref = self._resolve_live_ref(self._coerce_id(id))
            handle = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
            return interpreted(
                self._render_section(ref, "body", offset=offset),
                [f"view='body' read as id='{handle}~body'"],
            )
        if concrete and q is None and view == "trust":
            # gr823455 review (td823502): ``view='trust'`` asks for the
            # trust stamp — the ``grounding:``/``written:``/``trust:``
            # block the dispatcher appends to a bare get
            # (:meth:`DispatchMixin._append_trust_line` runs only on
            # ``view=None``). Folding it to the default read returned
            # strictly less than a bare get, so it gets its own branch
            # (the gr631571 precedent just above).
            if isinstance(id, list):
                raise BadInput(
                    "view='trust' requires one memory id",
                    next='get {"path": "memory/get", "id": "<N>", "view": "trust"}',
                )
            ref = self._resolve_live_ref(self._coerce_id(id))
            return interpreted(
                self._render_trust_stamp(ref),
                ["view='trust' read as the node's trust stamp"],
            )
        if concrete and q is None and view in _VIEW_ALIASES:
            canon = _VIEW_ALIASES[view]
            shown = f"view={canon!r}" if canon is not None else "the default view"
            resp = super().get(
                id=id, view=canon, q=q, since=since, max_bytes=max_bytes, **_kw
            )
            if canon is None and not isinstance(id, list):
                resp = self._with_budget_outline(resp, id)
            return interpreted(resp, [f"view={view!r} read as {shown}"])
        if isinstance(id, list) and view in {"list", "ids", "titles"}:
            return self._get_batch(
                id,
                view=view,
                tag_prefixes=_kw.get("tag_prefixes", ...),
            )
        if concrete and view is not None and view not in _BASE_VIEWS:
            legal = [
                "argument",
                "body",
                "considerations",
                "environment",
                "grounding",
                "members",
                "processing",
                "toc",
                "trust",
                *EYE_LADDER,
                *_BASE_VIEWS,
            ]
            close = difflib.get_close_matches(view, legal, n=1)
            # gr613469: lead with the corrected call — the caller's own
            # get (every arg preserved, review td680653) with the
            # nearest valid view swapped in — ahead of the vocabulary
            # walk-through.
            corrected = (
                retry_call("get", kind="memory", id=id, view=close[0])
                if close
                else None
            )
            nexts = [corrected] if corrected else []
            nexts.append(
                (f"did you mean {close[0]!r}? " if close else "")
                + "view='argument' (kind:lemma/kind:inference proof tree) "
                f"· {'|'.join(EYE_LADDER)}, optionally +recall (the eye) "
                "· body (the ~body read) · members (paged part-of listing) "
                "· toc (generated part-of tree) "
                "· grounding (claim-level support/coverage drill-down) "
                "· trust (the node's trust stamp) "
                "· processing (before recall) "
                "· environment (graph neighbourhood + shape smells) "
                "· links, log, raw (generic)"
            )
            raise Unsupported(
                f"unknown view {view!r} for the memory kind",
                options=legal,
                next=nexts,
            )
        resp = super().get(
            id=id,
            view=view,
            q=q,
            since=since,
            rel=rel,
            of_kind=of_kind,
            direction=direction,
            max_bytes=max_bytes,
            # ``depth``/``limit`` are memory's own view args — forward them
            # to the base only when the view is the dependants walk they
            # actually bound (gr626866); every other view keeps them.
            depth=depth if view == "dependants" else None,
            limit=limit if view == "dependants" else None,
            **_kw,
        )
        if view is None and q is None and concrete and not isinstance(id, list):
            resp = self._with_budget_outline(resp, id)
        return resp

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """Eye render; on a ``section:index`` hub the over-cap trailer also
        names the paged member listing (``view='members'``) as the way to
        read every member in cap-sized chunks (gr538449/gr538490)."""
        if isinstance(id, list):
            return self._eye_batch(id, extent=extent, q=q, ring=ring)
        ref = self._resolve_live_ref(self._coerce_id(id))
        resp = super().eye(id=int(ref.id), extent=extent, q=q, ring=ring)
        from precis.utils.eye_render import _is_hub

        if _is_hub(self.store, ref.id):
            hint = f"{render_verb('get', 'memory', id=ref.id, view='members')}"
            resp = replace(resp, result_budget_hint=resp.result_budget_hint or hint)
        return resp

    def _eye_batch(
        self,
        ids: list[Any],
        *,
        extent: Any,
        q: str | None,
        ring: Any,
    ) -> Response:
        """Bounded scalar eyes, with plain batch validation and missing-ID blocks."""
        ref_ids = self._coerce_ids(ids)
        header = f"# {len(ref_ids)} memory (batch, extent={extent!r})\n\n"
        page_cap = batch_view_page_cap()
        block_budget = page_cap - body_bytes(header)
        blocks: list[str] = []
        used = body_bytes(header)
        with record_frame.nonce_scope():
            for rid in ref_ids:
                try:
                    resp = self.eye(id=rid, extent=extent, q=q, ring=ring)
                    block = resp.body
                except NotFound:
                    block = f"me{rid}  not found"
                except Gone:
                    block = f"me{rid}  deleted"
                # The record frame is boundary structure — the page cut
                # measures the inner render, keeping the tag pair whole
                # (gr739333).
                blines = block.splitlines()
                open_tag = close_tag = ""
                if (
                    len(blines) > 2
                    and blines[0].startswith("<record ")
                    and blines[-1].startswith("</record ")
                ):
                    open_tag, close_tag = blines[0], blines[-1]
                    inner = "\n".join(blines[1:-1])
                else:
                    inner = block
                inner_budget = block_budget - (
                    body_bytes(open_tag) + body_bytes(close_tag) + 2 if open_tag else 0
                )
                if body_bytes(inner) > inner_budget:
                    # The scalar read, not a hub's members hint: the cut text
                    # can be the body, which view='members' does not show.
                    whole_read = f"{render_verb('get', 'memory', id=rid, extent=extent, q=q, ring=ring)}"
                    trailer = f"… cut — full read: {whole_read}"
                    lines: list[str] = []
                    size = body_bytes(trailer)
                    for line in inner.splitlines():
                        size += body_bytes(line) + 1
                        if size > inner_budget:
                            break
                        lines.append(line)
                    inner = "\n".join([*lines, trailer])
                    block = inner
                    if open_tag:
                        block = f"{open_tag}\n{inner}\n{close_tag}"
                if blocks and used + body_bytes(block) > page_cap:
                    break
                blocks.append(block)
                used += body_bytes(block) + 2
        body = header + "\n\n".join(blocks)
        rest = ref_ids[len(blocks) :]
        if rest:
            body += (
                f"\n\n{len(rest)} more — next: "
                f"{render_verb('get', 'memory', id=rest, extent=extent, q=q, ring=ring)}"
            )
        return Response(body=body, result_count=len(blocks))

    def _render_members(
        self,
        ref: Ref,
        *,
        offset: int | str | None,
        depth: int | str | None,
        page_size: int | str | None = None,
    ) -> Response:
        """``view='members'``: the ref's part-of subtree as index bullets.

        Emits whole lines until the context cap (gr538449's "members in
        chunks under the result cap"). ``page_size`` caps the number of
        member rows per page. ``args={'offset': N}`` resumes at
        the member after the last one shown — the footer's ``next:`` line
        carries the ready-made call. Rows sort by ref_id, not recency:
        band order shifts when a reader touches a member mid-walk, which
        would skip or repeat rows between pages. ``args={'depth': D}``
        bounds the walk (``1`` = direct members); default is the whole
        subtree, matching ``under=``'s scope.
        """
        from precis.cli.memory import bullet_line
        from precis.utils.eye_render import _first_body_lines

        try:
            off = int(str(offset)) if offset is not None else 0
        except (TypeError, ValueError):
            off = -1
        if off < 0:
            raise BadInput(
                f"offset= must be a non-negative integer, got {offset!r}",
                next=f"{render_verb('get', 'memory', id=ref.id, view='members')}",
            )
        n_depth: int | None = None
        if depth is not None:
            try:
                n_depth = int(str(depth))
            except (TypeError, ValueError):
                n_depth = 0
            if n_depth < 1:
                raise BadInput(
                    f"depth= must be a positive integer, got {depth!r}",
                    next=(
                        "depth=1 lists direct members; omit it for the whole subtree"
                    ),
                )
        handle = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
        found = self.store.fetch_refs_by_ids(
            sorted(self.store.part_of_descendants(ref.id, depth=n_depth))
        )
        ordered = sorted(
            (r for r in found.values() if r.kind == self.kind),
            key=lambda r: r.id,
        )
        non_memory = len(found) - len(ordered)
        total = len(ordered)
        if total == 0:
            return Response(body=f"{self._sense()} {handle} has no part-of members")
        if off >= total:
            return Response(
                body=(
                    f"no members past offset {off} — {total} total; "
                    f"next: {render_verb('get', 'memory', id=ref.id, view='members')}"
                )
            )
        # Reserve room for the header + the continuation/footer lines so
        # the emitted page itself always fits the cap that binds reads.
        budget = max(200, result_context_cap() - _PAGED_FOOTER_BYTES)
        n_size = None
        if page_size is not None:
            from precis.handlers._event_log_render import log_integer

            n_size = log_integer(page_size, "page_size", ref.id, minimum=1)
        rest = ordered[off : off + n_size] if n_size is not None else ordered[off:]
        firsts = _first_body_lines(
            self.store, [r.id for r in rest if not (r.meta or {}).get("hook")]
        )
        sizes = self.store.chunks.body_byte_counts([r.id for r in rest])
        lines: list[str] = []
        used = 0
        for r in rest:
            line = bullet_line(
                r,
                cut_hooks=True,
                filename=True,
                fallback_hook=firsts.get(r.id, ""),
                size=row_size_cell(sizes.get(r.id, 0)),
            )
            cost = len(line.encode("utf-8")) + 1
            if lines and used + cost > budget:
                break
            lines.append(line)
            used += cost
        end = off + len(lines)
        depth_note = f" (depth ≤ {n_depth})" if n_depth else ""
        header = f"# memory {handle} — {total} part-of members{depth_note}"
        body = f"{header}\n" + "\n".join(lines)
        if end < total:
            body += (
                f"\n… {end} of {total} shown — next: "
                f"{render_verb('get', 'memory', id=ref.id, view='members', offset=end, depth=n_depth if n_depth else None, page_size=n_size)}"
            )
        if non_memory:
            body += (
                f"\n… {non_memory} linked non-memory member"
                f"{'s' if non_memory != 1 else ''} not listed "
                f"(view='links' shows them)"
            )
        return Response(
            body=body,
            result_count=len(lines),
            result_ids=[int(r.id) for r in rest[: len(lines)]],
        )

    def _get_section(
        self, *, id: str, view: str | None, q: str | None, offset: Any = None
    ) -> Response:
        """``get(id='<id>~<section>')`` — one headed part of the body.

        The targeted read an over-cap whole-node read advertises: the
        body's ``#``-headed sections each get a slug, and ``~body``
        always reads the body prose (no links/tags wrapper), paged by
        character offset when the body is over the transport cap
        (gr685357) — ``args={'offset': N}`` continues at character N.
        """
        if view is not None or q is not None:
            raise BadInput(
                "a memory ~<section> read takes no view= or q=",
                next='get {"path": "memory/get", "id": "<id>~<section>"}',
            )
        base, _, selector = id.partition("~")
        sel = selector.strip()
        if not sel:
            raise BadInput(
                f"malformed memory id {id!r}: empty selector after '~'",
                next='get {"path": "memory/get", "id": "<id>~<section>"}',
            )
        ref = self._resolve_live_ref(self._coerce_id(base))
        if offset is not None and sel != "body":
            raise BadInput(
                f"offset= only pages the ~body read, not ~{sel}",
                next=f"{render_verb('get', 'memory', id=f'me{ref.id}~body', offset=0)}",
            )
        return self._render_section(ref, sel, offset=offset)

    @staticmethod
    def _section_slug(title: str) -> str:
        s = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")
        return s or "section"

    def _body_sections(self, body: str) -> list[tuple[str, str, str]]:
        """``(slug, title, text)`` per ``#``-headed section, body order."""
        matches = list(_SECTION_HEAD_RE.finditer(body))
        out: list[tuple[str, str, str]] = []
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            title = m.group(1).strip()
            out.append(
                (self._section_slug(title), title, body[m.start() : end].rstrip())
            )
        return out

    def _render_section(self, ref: Ref, sel: str, offset: Any = None) -> Response:
        body = self._body_text(ref)
        handle = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
        sections = self._body_sections(body)
        if sel == "body":
            return self._render_body(ref, offset=offset)
        match = next((s for s in sections if s[0] == sel), None)
        if match is None:
            match = next((s for s in sections if s[1].lower() == sel.lower()), None)
        if match is None:
            legal = [s[0] for s in sections] or ["body"]
            raise NotFound(
                f"no section ~{sel!r} in {handle}",
                options=legal,
                next=f"{render_verb('get', 'memory', id=f'{handle}~{legal[0]}')}",
            )
        slug, title, text = match
        out = f"# memory {ref.id}~{slug} — {title}\n\n{record_frame.neutralize(text)}"
        out += render_next_section(
            [
                (f"{render_verb('get', 'memory', id=ref.id)}", "the whole node"),
                (
                    f"{render_verb('get', 'memory', id=ref.id, extent='fisheye+1hop')}",
                    "read with linked neighbours",
                ),
            ]
        )
        return self._frame_response(ref, Response(body=out))

    def _body_page_call(self, ref_id: int, offset: int | None = None) -> str:
        """The paging call the ~body clip footer names (gr685357)."""
        handle = handle_registry.try_format(self.kind, ref_id) or str(ref_id)
        return render_verb("get", "memory", id=f"{handle}~body", offset=offset)

    def _render_body(self, ref: Ref, *, offset: Any = None) -> Response:
        """The ``~body`` read — raw body prose, paged by character offset.

        Offsets count characters of the displayed body, mirroring the
        log payload door (``view='log', args={'event_id': N,
        'payload_offset': M}``): an over-cap page is cut at a character
        boundary and its footer names the call continuing at the first
        unread character,
        so following the footers reassembles the whole body. An offset
        at or past the end refuses, naming the body's character count.
        """
        # Marker lookalikes are escaped before the offsets count — a
        # paged read stays self-consistent (gr739333).
        text = record_frame.neutralize(self._display_body(ref, self._body_text(ref)))
        total = len(text)
        start = 0
        if offset is not None:
            try:
                start = int(str(offset))
            except (TypeError, ValueError):
                start = -1
            if start < 0:
                raise BadInput(
                    f"offset= must be an integer >= 0, got {offset!r}",
                    next=self._body_page_call(ref.id),
                )
            if start >= total:
                raise BadInput(
                    f"offset={start} is at or past the end of memory {ref.id}'s "
                    f"body ({total} characters)",
                    next=self._body_page_call(ref.id),
                )
        sliced = text[start:]

        def _fit_page(budget: int) -> str:
            # Reserve the header + clip footer so the emitted page itself
            # always fits the cap that bound the read.
            part = sliced.encode("utf-8")[: max(0, budget - _BODY_PAGE_RESERVE)].decode(
                "utf-8", errors="ignore"
            )
            end = start + len(part)
            page = f"# memory {ref.id}~body (chars {start}..{end} of {total})\n\n{part}"
            if end < total:
                page += (
                    f"\n\n… showing chars {start}..{end} of {total}; "
                    f"rest: {self._body_page_call(ref.id, end)}"
                )
            return page

        if offset is not None:
            return self._frame_response(
                ref,
                Response(
                    body=(
                        f"# memory {ref.id}~body (chars {start}..{total} of {total})"
                        f"\n\n{sliced}"
                    ),
                    result_budget_hint=self._body_page_call(ref.id, start),
                    budget_fit=_fit_page,
                ),
            )
        return self._frame_response(
            ref,
            Response(
                body=f"# memory {ref.id}~body\n\n{text}"
                + render_next_section(
                    [
                        (
                            f"{render_verb('get', 'memory', id=ref.id)}",
                            "header + links too",
                        )
                    ]
                ),
                result_budget_hint=self._body_page_call(ref.id),
                budget_fit=_fit_page,
            ),
        )

    def _render_trust_stamp(self, ref: Ref) -> Response:
        """``view='trust'`` — the trust block a bare read trails, as the
        answer rather than a footer (gr823455): the ``grounding:``
        summary, the ``written:`` writer stamp and the ``trust:`` line
        carrying the sha ``edit(mode='trust')`` names as
        ``expected_sha``. The runnable consider recipe follows the bare
        read's own serve policy — once per session, never in a
        read-scoped run (:func:`precis.runtime.trust_verb.served_line`).
        Best-effort like the dispatcher's append — a stamp or a writer
        lookup that fails to resolve reads as a line naming the gap,
        never a failed get."""
        from precis.graph.garden.grounding import grounding_line
        from precis.runtime.trust_verb import (
            served_line,
            trust_footer,
            written_line,
        )

        handle = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
        try:
            footer = trust_footer(self.store, self.kind, ref.id)
        except Exception:
            log.debug("trust stamp for me%s failed", ref.id, exc_info=True)
            return Response(body=f"# {handle} trust\n\ntrust: (lookup failed)")
        if footer is None:
            return Response(body=f"# {handle} trust\n\ntrust: no stamp resolved")
        try:
            written = written_line(self.store, self.kind, ref.id)
        except Exception:
            log.debug("written line for me%s failed", ref.id, exc_info=True)
            written = "written: (lookup failed)"
        parts = [
            grounding_line(self.store, footer.ref_id),
            written,
            served_line(footer),
        ]
        return Response(
            body=f"# {handle} trust\n\n" + "\n\n".join(p for p in parts if p)
        )

    def _with_budget_outline(self, resp: Response, id: Any) -> Response:
        """Attach the ``~<section>`` map an over-cap read prints — lazily.

        The thunk keeps the ref resolve + body load + section parse off
        every under-cap get; the fitter calls it only when a cap binds.
        The hint names the paged ``~body`` read (gr685357) — always a
        valid explicit read — so it too costs no body load here.
        """
        from dataclasses import replace

        return replace(
            resp,
            budget_outline=lambda: self._outline_text(id),
            result_budget_hint=resp.result_budget_hint
            or f"{self._body_page_call(self._coerce_id(id))} pages the body — "
            'its cut footer names "offset": "<N>" for the rest',
        )

    def _outline_text(self, id: Any) -> str | None:
        ref = self._resolve_live_ref(self._coerce_id(id))
        body = self._body_text(ref)
        handle = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
        from precis.format import render_agent_table

        sections = self._body_sections(body)
        rows = [
            {
                "section": f"{handle}~{slug}",
                "size": size_cell(len(text.encode("utf-8"))),
                "title": title,
            }
            for slug, title, text in sections
        ]
        rows.append(
            {
                "section": f"{handle}~body",
                "size": size_cell(len(body.encode("utf-8"))),
                "title": "",
            }
        )
        return render_agent_table(rows, schema=["section", "size", "title"])

    def _get_batch(
        self,
        ids: list[Any],
        *,
        view: str | None,
        tag_prefixes: Any = ...,
        max_bytes: int | str | None = None,
    ) -> Response:
        """``get(id=[...])``: each memory in full, in the order given.

        Same body as a single ``get``, minus a ``Next:`` trailer per memory;
        one trailer at the end points at the fisheye neighbourhood. A missing
        or deleted id is a one-line block. ``max_bytes`` (the caller's
        stated bound, gr676312) pages the per-id view form the same way
        the base pages it.
        """
        if view in {"list", "ids", "titles"}:
            return super()._get_batch(ids, view=view, tag_prefixes=tag_prefixes)
        ref_ids = self._coerce_ids(ids)
        if view is not None:
            return self._get_batch_view(ref_ids, view=view, max_bytes=max_bytes)
        blocks: list[str] = []
        first_live: int | None = None
        for rid in ref_ids:
            handle = handle_registry.try_format(self.kind, rid) or str(rid)
            try:
                blocks.append(NumericRefHandler.get(self, id=rid).body)
                if first_live is None:
                    first_live = rid
            except NotFound:
                blocks.append(f"{handle}  not found")
            except Gone:
                blocks.append(f"{handle}  deleted")
        body = f"# {len(ref_ids)} memory (batch)\n\n" + "\n\n---\n\n".join(blocks)
        if first_live is None:
            return Response(body=body)
        body += render_next_section(
            [
                (
                    f"{render_verb('get', 'memory', id=first_live, extent='fisheye+1hop')}",
                    "read one with its linked neighbours",
                )
            ]
        )
        return Response(body=body)

    def _get_selector_batch(
        self, ids: list[Any], *, view: str | None, q: str | None
    ) -> Response:
        """``get(id=[...])`` where elements carry ``~<section>`` ids
        (gr631571): each ``me<N>~<sel>`` renders its section read, a
        plain element the whole node — one block per element, caller
        order. A missing, deleted or malformed element is a one-line
        block, never an error for the whole call — the same contract
        as :meth:`_get_batch`. The list honours the same
        :data:`BATCH_ID_CAP` as a plain id batch — the ``~`` route
        never reaches :meth:`_coerce_ids`, so the check lives here.
        """
        if len(ids) > BATCH_ID_CAP:
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("get", self.kind, ids),
            )
        if view is not None or q is not None:
            raise BadInput(
                "a ~<section> batch takes no view= or q=",
                next='get {"path": "memory/get", "id": ["me<N>~body"]}',
            )
        blocks: list[str] = []
        for raw in ids:
            handle = str(raw)
            try:
                if isinstance(raw, str) and "~" in raw:
                    # Dispatch rewrites a scalar ``me<N>~<sel>`` to the
                    # public id upstream; inside a list the element
                    # arrives verbatim, so fold the own-kind handle here.
                    base, _, sel = raw.partition("~")
                    parsed = handle_registry.parse(base)
                    if parsed is not None and parsed[0] == self.kind and not parsed[1]:
                        raw = f"{parsed[2]}~{sel}"
                    blocks.append(self._get_section(id=raw, view=None, q=None).body)
                else:
                    ref_id = self._coerce_ids([raw])[0]
                    blocks.append(NumericRefHandler.get(self, id=ref_id).body)
            except NotFound as exc:
                blocks.append(f"{handle}  {exc.cause or 'not found'}")
            except Gone:
                blocks.append(f"{handle}  deleted")
            except BadInput as exc:
                blocks.append(f"{handle}  {exc.cause}")
        body = f"# {len(ids)} memory (batch)\n\n" + "\n\n---\n\n".join(blocks)
        return Response(body=body, result_count=len(ids))

    # ── put / create: ref (title) + memory_body chunk ───────────────

    @unresolved_mention_notice
    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        rule: str | None = None,
        warrant: str | None = None,
        meta: dict[str, Any] | None = None,
        dry_run: bool | str = False,
        stages: list[str] | None = None,
        action: str | None = None,
        wait_s: float | None = None,
        scratch_for: str | None = None,
        # Blind-retry dedupe (gr658432): a caller-supplied key stamped on
        # the minted ref's ``meta.idem_key``; a same-key retry returns
        # the first memory instead of minting a duplicate.
        idem_key: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Create a memory. ``text=`` is the body prose, ``title=`` the short
        header. Emit the body first, then a title once its point is clear.

        ``dry_run=True`` writes nothing and returns the create ack's
        ``Next:`` block (``id='<new>'`` for the memory it would create), the
        nearest same-SPACE memories by embedding distance, and a proposed
        kind by rule (:mod:`precis.handlers._put_preview`).

        A handle mention that resolves to nothing live — a ``[meN]`` bracket
        naming a node that does not exist yet — is named in the ack instead
        of passing silently: no mention edge is created for it, and the
        notice says so at write time (gr570723).

        When ``title=`` is omitted it's derived from the body's first line
        (capped at 80 chars) — but an explicit title reads better and is
        easier to navigate, so pass one. The body lands in a ``memory_body``
        chunk (embedded + keyworded); ``refs.title`` carries the header.

        ``rule=`` / ``warrant=`` (the argument graph) label a
        ``kind:inference`` memory's reasoning step — ``rule`` the operator
        (e.g. ``'and-intro'``, ``'modus-ponens'``, free text allowed),
        ``warrant`` free-text prose for *why* the step holds. Author
        assertions; precis stores and surfaces them, never verifies
        validity. Meaningless (but harmless) on a non-inference memory.

        ``meta={'hook': '...'}`` sets the memory's one-line index text
        (``refs.meta.hook``); ``type`` (user/feedback/project/reference) is the other writable key.
        When ``link=`` is supplied, ``meta.model``, ``prompt_version``,
        ``run_id``, ``why`` and ``evidence`` describe the creation edge.

        ``args={'scratch_for': 'td<N>'}`` stamps the task-scratch pair —
        ``SPACE:scratch`` + ``scratch-for:td<N>`` — in one call
        (gr605669): the node lives in the throwaway space and is owned
        by the task, so a sibling task's ring ``tags`` filter or
        ``search(tags=[…])`` never sees it.

        ``mode='process'`` schedules bounded current-revision embeddings;
        request/replay and refusal contracts live in :mod:`._memory_process`.
        """
        if mode == "process":
            from precis.handlers._memory_process import process_memory

            if id is None or isinstance(id, (list, bool)):
                raise BadInput(
                    "mode='process' requires exactly one memory id",
                    next='create {"path": "memory/put", "id": "<N>", "mode": "process", "stages": ["embeddings"]}',
                )
            extras = (
                text,
                title,
                tags,
                untags,
                link,
                unlink,
                rel,
                auto_refresh_days,
                rule,
                warrant,
                meta,
                scratch_for,
            )
            if (
                any(value is not None for value in extras)
                or normalize_dry_run(dry_run) is not None
                or _kw
            ):
                raise BadInput(
                    "mode='process' accepts only id, stages, action and wait_s",
                    next=f"{render_verb('put', 'memory', id=id, mode='process', stages=['embeddings'])}",
                )
            ref = self._resolve_live_ref(self._coerce_id(id))
            return process_memory(
                self.store, ref.id, stages=stages, action=action, wait_s=wait_s
            )
        if any(value is not None for value in (stages, action, wait_s)):
            raise BadInput(
                "stages, action and wait_s require mode='process'",
                next='create {"path": "memory/put", "id": "<N>", "mode": "process", "stages": ["embeddings"]}',
            )
        if scratch_for is not None:
            tags = _scratch_for_tags(tags, untags, scratch_for)
        dry = normalize_dry_run(dry_run) is not None
        if id is not None and dry:
            raise BadInput(
                'dry_run= previews a new memory; create {"path": "memory/put", '
                '"id": "<id>"} attaches a link to an existing one',
                next='create {"path": "memory/put", "text": "...", "title": "...", "dry_run": true}',
            )
        if id is not None:
            return self._put_on_existing(
                id=id,
                text=text,
                title=title,
                mode=mode,
                tags=tags,
                untags=untags,
                link=link,
                unlink=unlink,
                rel=rel,
                rule=rule,
                warrant=warrant,
                meta=meta,
            )
        # This fresh payload is passed down the stack, never staged on self.
        # Validate the public meta allowlist before adding internal fields.
        # Automated writers cannot rephrase: mask here. Agent verb calls are
        # refused at the dispatch boundary (runtime/dispatch.py) first.
        _refuse_system_dream(tags, verb="put")
        _refuse_system_stale(tags, verb="put")
        refuse_unregistered_sections(
            self.store, tags, space=self.default_tags_on_create[0]
        )
        guard_thread = tags is not None and any(t in tags for t in _THREAD_TAGS)
        guard_deferred = guard_thread and idem_key is not None and not dry
        if guard_thread and not guard_deferred:
            # Unkeyed (and every dry-run) path keeps the early check; a
            # keyed create defers it into ``create()`` below — a same-key
            # retry's own mint is exactly the 'live thread memory' the
            # guard would refuse, so the key lookup must answer first
            # (gr658432).
            self._guard_thread_create(text or "")
        text, title = mask_secrets(text), mask_secrets(title)
        rule, warrant = mask_secrets(rule), mask_secrets(warrant)
        is_ruling = any(
            isinstance(t, str) and t.strip() == RULING_TAG for t in tags or []
        )
        edge_meta: dict[str, Any] = {}
        if link is not None and isinstance(meta, dict):
            edge_meta = {k: v for k, v in meta.items() if k in _CREATE_EDGE_META_KEYS}
            meta = {k: v for k, v in meta.items() if k not in _CREATE_EDGE_META_KEYS}
        create_meta = (
            _validate_meta(meta or {}, ruling=is_ruling, creating=True)
            if meta is not None or is_ruling
            else {}
        )
        for key, value in (("title", title), ("rule", rule), ("warrant", warrant)):
            if isinstance(value, str) and value.strip():
                create_meta[key] = value.strip()
        if "hook" in create_meta:
            create_meta["hook"] = mask_secrets(create_meta["hook"])
        if dry:
            self._reject_mutating_put(
                id=None, mode=mode, untags=untags, unlink=unlink, rel=rel, link=link
            )
            return self._put_dry_run(
                text=text, tags=tags, link=link, rel=rel, put_meta=create_meta
            )

        if edge_meta:
            # Carry the edge annotation separately through the shared put
            # plumbing. The store admits and writes it in the create transaction.
            create_meta["edge_meta"] = edge_meta
        base_put = super().put  # zero-arg super() can't see self inside create()

        def create() -> Response:
            if guard_thread and guard_deferred:
                self._guard_thread_create(text or "")
            resp = base_put(
                id=id,
                text=text,
                mode=mode,
                tags=tags,
                untags=untags,
                link=link,
                unlink=unlink,
                rel=rel,
                auto_refresh_days=auto_refresh_days,
                meta=create_meta,
            )
            if is_ruling:
                resp = replace(resp, body=resp.body + _ruling_ack(create_meta))
            return resp

        if idem_key is not None:
            return self._run_idempotent(idem_key, create)
        return create()

    def _guard_thread_create(self, body: str) -> None:
        """Refuse a dream-thread create that busts the daily cap or
        duplicates a live thread memory by embedding (the write-boundary
        half of the dream's thread discipline — the prompt can only ask
        nicely). The thread set is ``dream-thread`` plus legacy ``thread:``."""
        with self.store.pool.connection() as conn:
            n_row = conn.execute(
                "SELECT count(*) FROM refs r "
                "WHERE r.kind = 'memory' AND r.retired_at IS NULL "
                "AND r.created_at > now() - interval '24 hours' "
                f"AND {secret_fence('r', path='memory_count')} "
                "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
                "  ON t.tag_id = rt.tag_id WHERE rt.ref_id = r.ref_id "
                "  AND t.namespace = 'OPEN' AND t.value = ANY(%s))",
                (list(_THREAD_TAGS),),
            ).fetchone()
        n_today = int(n_row[0]) if n_row else 0
        cap = _thread_daily_cap()
        if n_today >= cap:
            raise BadInput(
                f"dream-thread memories are capped at {cap} per day "
                f"({n_today} already live today)",
                next="skip this thread, or fold it into an existing "
                'thread memory via create {"path": "memory/edit", "mode": "append"}',
            )
        embedder = getattr(self.hub, "embedder", None)
        if embedder is None or not body.strip():
            return
        try:
            vec = embedder.embed_one(body)
        except Exception:
            log.warning("memory: thread-dedup embed failed; skipping", exc_info=True)
            return
        with self.store.pool.connection() as conn:
            emb = conn.execute(
                "SELECT name FROM embedders WHERE is_default = TRUE LIMIT 1"
            ).fetchone()
            embedder_name = str(emb[0]) if emb else None
            if embedder_name is None:
                return
            row = conn.execute(
                "SELECT c.ref_id, ce.vector <=> %s::vector AS dist "
                "FROM chunks c "
                "JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id "
                " AND ce.embedder = %s AND ce.status = 'ok' "
                "JOIN refs r ON r.ref_id = c.ref_id AND r.retired_at IS NULL "
                "WHERE c.chunk_kind = 'memory_body' AND c.retired_at IS NULL "
                f"AND {secret_fence('r', path='memory_count')} "
                "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
                "  ON t.tag_id = rt.tag_id WHERE rt.ref_id = r.ref_id "
                "  AND t.namespace = 'OPEN' AND t.value = ANY(%s)) "
                "ORDER BY ce.vector <=> %s::vector LIMIT 1",
                (
                    str(list(vec)),
                    embedder_name,
                    list(_THREAD_TAGS),
                    str(list(vec)),
                ),
            ).fetchone()
        if row is not None and float(row[1]) <= _THREAD_DUP_MAX_DISTANCE:
            raise BadInput(
                f"thread memory me{int(row[0])} already covers this "
                f"(embedding distance {float(row[1]):.3f} "
                f"<= {_THREAD_DUP_MAX_DISTANCE})",
                next=f"{render_verb('edit', 'memory', id=int(row[0]), mode='append', text='…')}"
                " to add a follow-up, or skip the thread",
            )

    def _put_on_existing(
        self,
        *,
        id: str | int,
        text: str | None,
        title: str | None,
        mode: str | None,
        tags: list[str] | None,
        untags: list[str] | None,
        link: str | None,
        unlink: str | None,
        rel: str | None,
        rule: str | None,
        warrant: str | None,
        meta: dict[str, Any] | None,
    ) -> Response:
        """``put(id=N, ...)`` on memory: delegate the link shape, refuse the rest.

        ``id`` + ``link`` (+``rel``/``tags``) is "attach an edge" and runs
        through ``link()``; anything else on an existing memory points at
        the verb that does it (gr495608).
        """
        n = self._coerce_id(id)
        if mode is not None or untags is not None or unlink is not None:
            raise BadInput(
                f"put creates new memories; memory id={n} already exists, "
                "and mode=/untags=/unlink= are not put arguments",
                next=(
                    f"{render_verb('link', 'memory', id=n, target='kind:slug', mode='remove')} "
                    "to drop an edge / "
                    f"{render_verb('tag', 'memory', id=n, remove=['...'])} to drop a tag / "
                    f"{render_verb('edit', 'memory', id=n, mode='replace', text='<new body>')} "
                    "to rewrite the body"
                ),
            )
        has_body = any(
            v is not None and v != {} for v in (text, title, rule, warrant, meta)
        )
        if link is None or has_body:
            raise BadInput(
                f"put creates new memories; memory id={n} already exists",
                next=(
                    f"{render_verb('edit', 'memory', id=n, mode='replace', text='<new body>')} / "
                    f"{render_verb('edit', 'memory', id=n, mode='find-replace', find='<old>', text='<new>')} / "
                    f"{render_verb('edit', 'memory', id=n, title='<title>', hook='<one-line index>')} to fix title/meta.hook / "
                    f"{render_verb('put', 'memory', text='...', link=f'memory:{n}', rel='part-of')}"
                ),
            )
        before = self.store.count_links_for_refs([n]).get(n, 0)
        out = self.link(id=n, target=link, rel=rel or "related-to")
        added = self.store.count_links_for_refs([n]).get(n, 0) > before
        if tags:
            self.tag(id=n, add=tags)
        body = out.body if added else f"already linked, nothing added: {out.body}"
        return self._with_processing_hint(
            n,
            Response(
                body=body
                + (
                    f'\nlinked via create {{"path": "memory/link"}}; next time use '
                    f"{render_verb('link', 'memory', id=n, target='<target>', rel='<rel>')}"
                )
            ),
        )

    def _create(self, **kw: Any) -> Response:
        return self._create_with_id(**kw)[0]

    def _create_with_id(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        put_meta: dict[str, Any] | None = None,
        set_by: ActorSlug = "agent",
        system_meta: dict[str, Any] | None = None,
        default_tags: bool = True,
    ) -> tuple[Response, int]:
        # Mirror NumericRefHandler._create, but the body prose goes into a
        # `memory_body` chunk (not `refs.title`) and the header gets a short
        # title. The body chunk picks up embeddings + keywords from the
        # standard workers automatically — no `card_combined` card.
        from precis.utils.link_tag_ops import guard_add_link, validate_relation
        from precis.utils.link_target import (
            mint_lazy_link_target,
            parse_link_target,
        )

        if text is None or not text.strip():
            raise BadInput(
                f"creating a {self._sense()} requires text= (the body prose)",
                next=(
                    f"{render_verb('put', self.kind, text='the thought', title='short title')}"
                ),
            )
        body = text
        create_meta = put_meta or {}
        title = create_meta.get("title") or _derive_title(body)
        relation = validate_relation(rel)
        if link is not None:
            link = canonical_python_target(link, hub=self.hub)
            mint_lazy_link_target(link, store=self.store, hub=self.hub)
        target = parse_link_target(link, store=self.store) if link is not None else None
        if target is not None:
            # Taxon hierarchy rules (me693578) and the relation's constraint
            # row (gr753894): this create path writes its own link, so it
            # calls the shared guard.
            guard_add_link(self.store, None, target, relation, src_kind=self.kind)

        # meta.rule / meta.warrant — stamped at create time
        # when the D3-shortcut kwargs were passed; omitted keys entirely
        # when absent (an inference gains them incrementally via edit()
        # too, so a rule-first / warrant-later authoring order works).
        meta: dict[str, Any] = {
            k: create_meta[k]
            for k in (
                "rule",
                "warrant",
                "hook",
                "type",
                "expires",
                "order",
                *_RULING_META_KEYS,
            )
            if k in create_meta
        }
        if system_meta:
            meta.update(system_meta)

        all_tag_strs: list[str] = (
            list(self.default_tags_on_create) if default_tags else []
        )
        if tags:
            all_tag_strs.extend(tags)
        # Dream stamping (2026-10 hygiene): every agent-written
        # DREAM-tagged memory carries SPACE:research and an
        # auto_refresh_days floor unless the writer set one — decay is
        # what keeps the dream corpus self-limiting between consolidation
        # sweeps. ``default_tags=False`` writers (``write_system``) stamp
        # their own tags and keep their no-default-SPACE contract.
        if default_tags:
            dream_days, add_space = _dream_stamp_defaults(all_tag_strs)
            if add_space:
                all_tag_strs.append("SPACE:research")
            if auto_refresh_days is None:
                auto_refresh_days = dream_days

        # Attribution gate: before any write, so ``reject`` mode leaves nothing.
        misses = self._attribution_misses(body, reject=set_by == "agent")
        shape = None
        if set_by == "agent":
            shape = self._shape_audit(
                title=title,
                body=body,
                tags=all_tag_strs,
                meta=meta,
                has_evidence=target is not None and relation in _ROUTE_RELATIONS,
            )
        facts_deferred = 0

        with self.store.tx() as conn:
            ref = self.store.insert_ref(
                kind=self.kind,
                slug=None,
                title=title,
                meta=meta,
                auto_refresh_days=auto_refresh_days,
                conn=conn,
            )
            # Body → memory_body chunk at pos 0, written *before* the tag
            # redirect below (which appends any overflow chunk at the next
            # free ord), so the body always sits at ord 0.
            body_blocks = self.store.chunks.insert_chunks(
                ref.id,
                [ChunkInsert(ord=0, text=body, meta={"chunk_kind": _BODY_KIND})],
                conn=conn,
            )
            # Redirect long/whitespace ask-user:/halt: yields into an
            # overflow chunk before parse_strict's whitespace guard fires
            # (gripe #39254). On the create connection so it lands atomically.
            redirected, _redirected_chunks = redirect_long_tag_values(
                self.store, ref_id=ref.id, tags=all_tag_strs, conn=conn
            )
            parsed_tags = [Tag.parse_strict(t, kind=self.kind) for t in redirected]
            for tag in parsed_tags:
                self.store.add_tag(
                    ref.id,
                    tag,
                    set_by=set_by,
                    replace_prefix=(tag.namespace == "closed"),
                    conn=conn,
                )
            if target is not None:
                self.store.add_link(
                    src_ref_id=ref.id,
                    dst_ref_id=target.ref_id,
                    dst_pos=target.pos,
                    relation=relation,
                    meta=create_meta.get("edge_meta"),
                    conn=conn,
                )
            if misses:
                self._apply_attribution_tag(ref.id, misses, conn=conn)
            self._apply_shape_tags(ref.id, shape, conn=conn)
            if self.autolink_mentions:
                facts_deferred = self._sync_mention_links(ref.id, body, conn=conn)
            self.store.chunks.sync_header_card(ref.id, conn=conn)
            # Embed the new body + header card within seconds so a split's
            # children are recallable immediately (gr563669).
            nudge_fresh_embed(self.store, conn=conn, reason="put memory")
        # Attribute the new memory's body chunk to the current agent run
        # (Slice B provenance) — a no-op unless PRECIS_CURRENT_AGENTLOG is
        # set (e.g. the dream pass), so a dream's own memories walk back to
        # the tick that wrote them. After the tx above commits, so the
        # attribution query sees the just-inserted chunk row.
        from precis import agentlog

        agentlog.touch_from_env(self.store, chunk_ids=[b.id for b in body_blocks])
        ack = self._with_first_line_nudge(self._render_create_ack(ref.id), title)
        ack = self._facts_note(ack, facts_deferred)
        ack = self._with_attribution_advisory(ack, misses, shape)
        return self._with_processing_hint(ref.id, ack), int(ref.id)

    def _put_dry_run(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None,
        put_meta: dict[str, Any],
    ) -> Response:
        """The ``put(dry_run=True)`` preview (gr548271): the create path's
        validation and its ack's ``Next:`` rows, computed from the draft;
        nothing is written."""
        from precis.handlers import _put_preview
        from precis.utils.link_tag_ops import guard_add_link, validate_relation
        from precis.utils.link_target import pending_lazy_link_target

        if text is None or not text.strip():
            raise BadInput(
                f"creating a {self._sense()} requires text= (the body prose)",
                next='create {"path": "memory/put", "text": "the thought", "title": "short title", "dry_run": true}',
            )
        title = put_meta.get("title") or _derive_title(text)
        all_tags = [*self.default_tags_on_create, *(tags or [])]
        if _dream_stamp_defaults(all_tags)[1]:
            all_tags.append("SPACE:research")
        from precis.handlers._tag_redirect import (
            REDIRECTABLE_NAMESPACES,
            _value_needs_redirect,
        )

        def _redirected(t: str) -> bool:
            ns, sep, value = t.partition(":")
            return (
                bool(sep)
                and ns in REDIRECTABLE_NAMESPACES
                and (_value_needs_redirect(value))
            )

        # A prose ask-user:/halt: value becomes an overflow chunk on the real
        # create, not a tag, so it neither refuses nor feeds the hints here.
        values = draft_tag_values(
            [t for t in all_tags if not _redirected(t)], kind=self.kind
        )
        parents: tuple[int, ...] = ()
        notes: list[str] = []
        if link is not None:
            relation = validate_relation(rel)
            # The real put mints a lazy target (a skill, python, file or
            # part anchor) before it parses; a dry run never mints, so it
            # takes the anchor the mint would create as the target.
            link = canonical_python_target(link, hub=self.hub)
            target = pending_lazy_link_target(link, store=self.store, hub=self.hub)
            if target is not None:
                notes.append(
                    f"link target {link!r}: no {target.kind} ref yet — the "
                    "real put creates its anchor"
                )
            else:
                target = parse_link_target(link, store=self.store)
            guard_add_link(self.store, None, target, relation, src_kind=self.kind)
            if relation == "part-of" and not target.pending:
                parents = (int(target.ref_id),)
        draft = MemoryDraft(
            title=title,
            body=text,
            hook=put_meta.get("hook"),
            tags=values,
            parents=parents,
        )
        rows = [
            *draft_thread_dup_hint(self.store, draft),
            (
                'get {"path": "skill/get", "id": "precis-firstline-help"}',
                "title conventions (lead with the conclusion)",
            ),
            *draft_link_hints(self, draft),
            *_roundtrip_rows(title, NEW_MEMORY),
        ]
        space = next((v for v in sorted(values) if v.startswith("SPACE:")), None)
        dups = _put_preview.nearest_duplicates(
            self, f"{title}\n{text}", kind=self.kind, space=space
        )
        ack = _put_preview.render_preview(
            self.kind,
            dups=dups,
            space=space,
            next_rows=rows,
            rule=_put_preview.kind_rule(text),
            notes=notes,
        )
        shape = self._shape_audit(
            title=title,
            body=text,
            tags=all_tags,
            meta=put_meta,
            has_evidence=link is not None and rel in _ROUTE_RELATIONS,
        )
        return self._with_shape_advisory(ack, shape, dry_run=True)

    # ── attribution gate (precis.handlers._attribution) ──

    def write_system(
        self,
        *,
        text: str,
        title: str | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        """Create a memory on behalf of a system writer; return its ref id.

        The same path as an agent ``put`` (title short, body in a
        ``memory_body`` chunk, mention autolink, attribution audit), minus
        what only makes sense for an agent: tags are stamped
        ``set_by='system'``, ``meta`` may carry arbitrary keys (not just the
        public allowlist), and ``PRECIS_MEMORY_ATTRIBUTION_GATE=reject``
        never drops the write -- an ungrounded number is still tagged
        ``AUDIT:ungrounded-number``, the memory still lands. No default
        ``SPACE:`` tag: a system digest is not research recall.
        """
        text = mask_secrets(text) or ""
        put_meta = {"title": mask_secrets(title).strip()} if title else None
        _resp, ref_id = self._create_with_id(
            text=text,
            tags=tags,
            link=None,
            put_meta=put_meta,
            set_by="system",
            system_meta=meta,
            default_tags=False,
        )
        return ref_id

    def _attribution_misses(
        self, body: str, *, reject: bool = True
    ) -> list[UngroundedNumber] | None:
        """Numbers in ``body`` pinned to a citation whose text lacks them.

        Fails open: a lookup error never blocks a memory write and returns
        ``None`` ("not checked": callers change no tag). In
        ``PRECIS_MEMORY_ATTRIBUTION_GATE=reject`` mode a miss raises
        :class:`BadInput` (before the caller writes anything).
        """
        try:
            misses = grounding_failures(ungrounded_cited_numbers(self.store, body))
        except Exception:
            log.warning("memory attribution gate failed open", exc_info=True)
            return None
        if misses and reject and gate_mode() == "reject":
            raise BadInput(
                "\n".join(m.advisory() for m in misses),
                next=(
                    "drop the attribution (remove the handle from that "
                    "sentence) or mark the figure your own: write "
                    "'≈10 nm (my estimate)'; then retry the write"
                ),
            )
        return misses

    def _apply_attribution_tag(
        self, ref_id: int, misses: list[UngroundedNumber] | None, *, conn: Connection
    ) -> None:
        """Set ``AUDIT:ungrounded-number`` on a miss, clear it on a clean body.

        Derived like ``STALE:retracted-premise``: the latest body decides.
        ``misses=None`` (gate failed open) changes nothing. Ownership is
        read before writing, the same rule ``_apply_shape_tags`` follows:
        ``add_tag`` upserts ``set_by``, so adding on a miss without the
        check would claim an author-set flag for the gate — and a later
        clean audit would then delete it (review td771291). A hand-set
        flag is neither claimed nor cleared.
        """
        if misses is None:
            return
        row = conn.execute(
            "SELECT rt.set_by FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'AUDIT' AND t.value = %s",
            (ref_id, AUDIT_VALUE),
        ).fetchone()
        if row is not None and row[0] != "system":
            return
        if misses:
            self.store.add_tag(
                ref_id,
                _AUDIT_UNGROUNDED,
                set_by="system",
                system_owned_only=True,
                conn=conn,
            )
        elif row is not None:
            self.store.remove_tag(
                ref_id, _AUDIT_UNGROUNDED, system_owned_only=True, conn=conn
            )

    @staticmethod
    def _with_attribution_advisory(
        ack: Response,
        misses: list[UngroundedNumber] | None,
        shape: ShapeAudit | None = None,
    ) -> Response:
        if misses:
            lines = "\n".join(m.advisory() for m in misses)
            ack = replace(ack, body=f"{ack.body}\n\n{lines}")
        return MemoryHandler._with_shape_advisory(ack, shape)

    @staticmethod
    def _shape_audit(**kwargs: Any) -> ShapeAudit | None:
        """Advisory checks fail open; unavailable checks change no tags."""
        try:
            return audit_shape(**kwargs)
        except Exception:
            log.warning("memory shape audit failed open", exc_info=True)
            return None

    def _shape_for_edit(
        self,
        ref: Ref,
        body: str,
        *,
        old_body: str,
        new_title: str | None,
        meta_patch: dict[str, Any],
    ) -> ShapeAudit | None:
        """Audit the resulting title/body and current evidence before writing."""
        try:
            title = new_title or ref.title or ""
            if new_title is None and title == _derive_title(old_body):
                title = _derive_title(body)
            return self._shape_audit(
                title=title,
                body=body,
                tags=[str(tag) for tag in self.store.tags_for(ref.id)],
                meta={**(ref.meta or {}), **meta_patch},
                has_evidence=any(
                    link.relation in _ROUTE_RELATIONS
                    for link in self.store.links_for(ref.id, direction="out")
                ),
            )
        except Exception:
            log.warning("memory shape context unavailable", exc_info=True)
            return None

    def _apply_shape_tags(
        self, ref_id: int, shape: ShapeAudit | None, *, conn: Connection
    ) -> None:
        """Maintain system-owned flags; a failed audit never poisons a write.

        The savepoint makes tag maintenance best effort without swallowing a
        SQL error into an aborted body transaction. Each code coexists with
        the other AUDIT codes, including attribution and author-set flags.
        Read ownership before adding: add_tag upserts would otherwise take
        over an author-set flag and let a later clean rewrite erase it.
        """
        if shape is None:
            return
        found = {finding.code for finding in shape.findings}
        try:
            with conn.transaction():
                for code in sorted(shape.checked_codes):
                    tag = Tag.closed("AUDIT", code)
                    row = conn.execute(
                        "SELECT rt.set_by FROM ref_tags rt JOIN tags t "
                        "ON t.tag_id = rt.tag_id WHERE rt.ref_id = %s "
                        "AND t.namespace = 'AUDIT' AND t.value = %s",
                        (ref_id, code),
                    ).fetchone()
                    if row is not None and row[0] != "system":
                        continue
                    # The read above only skips the write early; the
                    # system_owned_only guard is what stays correct when a
                    # tag() write lands between it and the mutation.
                    if code in found:
                        self.store.add_tag(
                            ref_id,
                            tag,
                            set_by="system",
                            system_owned_only=True,
                            conn=conn,
                        )
                    elif row is not None:
                        self.store.remove_tag(
                            ref_id, tag, system_owned_only=True, conn=conn
                        )
        except Exception:
            log.warning("memory shape tags failed open", exc_info=True)

    def reaudit_route(self, ref_id: int) -> None:
        """Re-derive ``missing-route`` after another kind's link door moved an edge."""
        self._reaudit_route(ref_id)

    def _reaudit_route(self, ref_id: int) -> None:
        """Re-derive ``missing-route`` alone: a link write changes no other input."""
        with self.store.tx() as conn:
            # The same FOR NO KEY UPDATE the body writers and
            # ``edit(mode='audit')`` take: whoever commits second re-reads
            # under the lock, so a link's re-audit and an audit door can
            # never apply a snapshot from before the other's write
            # (review td771291).
            conn.execute(
                "SELECT 1 FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref_id,),
            )
            shape = self._shape_after_write(ref_id, None, conn=conn)
            if shape is not None:
                route_only = replace(
                    shape, checked_codes=shape.checked_codes & {"missing-route"}
                )
                self._apply_shape_tags(ref_id, route_only, conn=conn)

    def _edit_audit(self, ref_id: int, *, dry_mode: str | None) -> Response:
        """``mode='audit'``: re-run every AUDIT detector on the live node.

        The gardening door for a flag whose inputs moved without a body
        write (gr688899 — ``link`` already re-derives ``missing-route`` on
        its own, but a detector fixed retroactively or a route added
        through another kind's link door leaves a stale tag until prose
        changes). Runs the same checks a body write runs — the
        attribution gate plus every shape code, Git lookup included —
        and applies the same system-owned tag maintenance, so a hand-set
        flag survives exactly as it would on a clean rewrite.
        ``dry_run`` reports the findings and writes nothing.

        The write pass re-derives under the same ``FOR NO KEY UPDATE``
        refs lock ``_write_body`` and ``_reaudit_route`` take, reading
        body, tags and links on the locked row: applying the unlocked
        preflight could overwrite a concurrent body edit or route link's
        fresher verdict with a stale one (review td771291). The
        preflight still runs — ``dry_run`` previews it and its Git
        findings carry onto an identical locked title/body, exactly like
        a body write.
        """
        ref = self._resolve_live_ref(ref_id)
        body = self._body_text(ref)
        misses = self._attribution_misses(body, reject=False)
        shape = self._shape_audit(
            title=str(ref.title or ""),
            body=body,
            tags=[str(tag) for tag in self.store.tags_for(ref.id)],
            meta=ref.meta or {},
            has_evidence=any(
                link.relation in _ROUTE_RELATIONS
                for link in self.store.links_for(ref.id, direction="out")
            ),
        )
        handle = handle_registry.try_format(self.kind, ref.id) or f"me{ref.id}"
        if dry_mode is not None:
            ack = Response(
                body=f"dry run — {self._audit_summary(handle, misses, shape)}; "
                "no tags changed (repeat without dry_run= to apply)"
            )
            return self._with_attribution_advisory(ack, misses, shape)

        def _do() -> tuple[
            list[UngroundedNumber] | None, ShapeAudit | None, set[str], set[str]
        ]:
            # atomic(): the citation reads below open their own pooled
            # checkouts; pinned, they join this connection instead of
            # needing a second one (one-connection pool, review td771291).
            with self.store.atomic() as conn:
                row = conn.execute(
                    "SELECT title, retired_at FROM refs "
                    "WHERE ref_id = %s AND kind = 'memory' FOR NO KEY UPDATE",
                    (ref_id,),
                ).fetchone()
                if row is None:
                    raise NotFound(
                        f"memory {ref_id} not found",
                        next='search {"t": "memory", "q": "<topic>"} for the live id',
                    )
                if row[1] is not None:
                    raise Gone(
                        f"memory {ref_id} has been deleted",
                        next='search {"t": "memory", "q": "<topic>"} for a live '
                        "memory on the topic",
                    )
                locked_body = next(
                    (
                        chunk.text
                        for chunk in self.store.chunks.list_chunks_for_ref(
                            ref_id, conn=conn
                        )
                        if chunk.chunk_kind == _BODY_KIND
                    ),
                    str(row[0] or ""),
                )
                locked_misses = self._attribution_misses(locked_body, reject=False)
                checked = self._shape_after_write(ref_id, shape, conn=conn)
                before = {
                    str(tag)
                    for tag in self.store.tags_for(ref.id, conn=conn)
                    if str(tag).startswith("AUDIT:")
                }
                self._apply_attribution_tag(ref.id, locked_misses, conn=conn)
                self._apply_shape_tags(ref.id, checked, conn=conn)
                after = {
                    str(tag)
                    for tag in self.store.tags_for(ref.id, conn=conn)
                    if str(tag).startswith("AUDIT:")
                }
                return locked_misses, checked, before, after

        locked_misses, checked, before, after = self._write_retried(
            ref.id, "audit", _do
        )
        parts = [self._audit_summary(handle, locked_misses, checked)]
        if added := sorted(after - before):
            parts.append("set " + ", ".join(added))
        if cleared := sorted(before - after):
            parts.append("cleared " + ", ".join(cleared))
        if len(parts) == 1:
            parts.append("AUDIT flags unchanged")
        ack = Response(body="; ".join(parts))
        return self._with_attribution_advisory(ack, locked_misses, checked)

    @staticmethod
    def _audit_summary(
        handle: str,
        misses: list[UngroundedNumber] | None,
        shape: ShapeAudit | None,
    ) -> str:
        """The ack's first line — names every detector that did not run.

        ``misses=None`` means the attribution gate failed open;
        ``shape=None`` the whole shape audit. A locked recheck keeps
        ``old-sha`` only when it carried the preflight's Git context —
        an identical locked title/body — so a row another writer
        changed since preflight leaves the Git check unrun, and a
        fail-opened preflight leaves it unrun twice over (review
        td771291). Naming the gap matters more than the grammar: a
        flag the skipped detector owns must not read as re-checked.
        """
        skipped = [AUDIT_VALUE] if misses is None else []
        if shape is None:
            skipped.append("shape checks")
        else:
            skipped.extend(sorted(SHAPE_CODES - shape.checked_codes))
        if skipped:
            return (
                f"audited {handle}: AUDIT detectors re-run except {', '.join(skipped)}"
            )
        return f"audited {handle}: all AUDIT detectors re-run"

    def _edit_batch_detail(self, resp: Response) -> list[str]:
        """Keep an audit door's findings in a batch line (review td771291).

        ``mode='audit'`` acks append the detector advisories after the
        outcome line; the base batch render keeps only line one plus
        dependants, so a documented ``id=[...]`` dry run would report
        "audited" per id while omitting what the detectors found. The
        audit acks this handler emits are the only memory responses whose
        tail block is advisory content — other edit acks end on their
        ``Next:`` section, which stays dropped as before.
        """
        lines = super()._edit_batch_detail(resp)
        if resp.body.startswith(("audited ", "dry run — audited ")):
            _, _, tail = resp.body.partition("\n\n")
            lines.extend(tail.splitlines())
        return lines

    def _shape_after_write(
        self, ref_id: int, prior: ShapeAudit | None, *, conn: Connection
    ) -> ShapeAudit | None:
        """Check locked, final state; reuse Git only for identical title/body.

        A title or metadata writer may have committed since the preflight.
        Rechecking on the body transaction prevents its clean snapshot from
        clearing flags for that writer's new claim. Git stays outside locks.
        """
        try:
            with conn.transaction():
                row = conn.execute(
                    "SELECT title, meta FROM refs WHERE ref_id = %s", (ref_id,)
                ).fetchone()
                if row is None:
                    return None
                title = str(row[0] or "")
                chunks = self.store.chunks.list_chunks_for_ref(ref_id, conn=conn)
                body = next(
                    (chunk.text for chunk in chunks if chunk.chunk_kind == _BODY_KIND),
                    title,
                )
                evidence = conn.execute(
                    "SELECT 1 FROM links WHERE src_ref_id = %s "
                    "AND relation IN ('cites', 'derived-from') LIMIT 1",
                    (ref_id,),
                ).fetchone()
                final = self._shape_audit(
                    title=title,
                    body=body,
                    tags=[str(tag) for tag in self.store.tags_for(ref_id, conn=conn)],
                    meta=row[1] or {},
                    has_evidence=evidence is not None,
                    check_git=False,
                )
                if (
                    final is not None
                    and prior is not None
                    and prior.git_context == (title, body)
                ):
                    final = replace(
                        final,
                        findings=final.findings
                        + tuple(
                            finding
                            for finding in prior.findings
                            if finding.code == "old-sha"
                        ),
                        checked_codes=final.checked_codes | {"old-sha"},
                        git_context=prior.git_context,
                    )
                return final
        except Exception:
            log.warning("locked memory shape context unavailable", exc_info=True)
            return None

    @staticmethod
    def _with_shape_advisory(
        ack: Response, shape: ShapeAudit | None, *, dry_run: bool = False
    ) -> Response:
        if shape is None or not shape.findings:
            return ack
        lines = [finding.advisory() for finding in shape.findings]
        if dry_run:
            for finding in shape.findings:
                if finding.titles:
                    lines.append("Proposed atomic titles:")
                    lines.extend(f"- {title}" for title in finding.titles)
        return replace(ack, body=ack.body + "\n\n" + "\n".join(lines))

    def _dependants_preview(self, ref_id: int, *, body_write: bool = True) -> str:
        """``## Dependants`` block for edit dry-runs (gr626866), plus the
        chunk-pinned edge plan when the previewed call rewrites the body
        — the re-homes and the drops a plain dependants list cannot show
        (gr782951)."""
        from precis.handlers._dependants_view import dependants_block

        block = dependants_block(
            self.store, kind=self.kind, ref_id=ref_id, id_arg=str(ref_id)
        )
        if body_write:
            plan = self.store.chunks.chunk_link_rehome_preview(
                ref_id, chunk_kind=_BODY_KIND
            )
            if plan is not None:
                parts: list[str] = []
                if plan.moved:
                    parts.append(
                        f"{plan.moved} would re-point onto the rewritten chunk"
                    )
                if plan.dropped:
                    drop = (
                        f"{len(plan.dropped)} would drop — colliding with "
                        "an identical surviving edge or self-looping"
                    )
                    if plan.evidence_lost:
                        drop += (
                            f" ({plan.evidence_lost} evidence anchor(s) lost with it)"
                        )
                    parts.append(drop)
                block += "\n\nChunk-pinned edges: " + "; ".join(parts) + "."
        return block

    def _dependants_ack(self, ref_id: int) -> str:
        """The ``dependants: X shown of Y`` ack line (gr626866)."""
        from precis.handlers._dependants_view import dependants_summary

        return dependants_summary(self.store, ref_id=ref_id)

    def _create_ack_next_hints(self, ref_id: int) -> list[tuple[str, str]]:
        """Lead the create-ack trailer with the title/first-line convention,
        a duplicate-thread nudge when the new ``section:threads`` node's
        title prefix matches a live peer (gr485358 — one thread node per
        campaign, so a same-prefix ``put`` should have been an in-place
        rewrite), then the generic read/tag/delete recipes."""
        return [
            *thread_dup_hint(self.store, ref_id),
            (
                'get {"path": "skill/get", "id": "precis-firstline-help"}',
                "title conventions (lead with the conclusion)",
            ),
            *link_hints(self, ref_id),
            *_roundtrip_hint(self, ref_id),
            *super()._create_ack_next_hints(ref_id),
        ]

    def _render_create_ack(self, ref_id: int) -> Response:
        """Create ack + the same ``expires: …`` line a ``get`` ends with.

        The ack names the node's TTL at birth — a writer-set
        ``meta={'expires': '21d'}`` and a shape default (a fresh
        ``section:threads`` node's 14 days) both read identically here and
        on ``get`` (gr676320). A ``section:threads`` node whose body does
        not open with a ``Left: …`` line gets a warning (gr746642): the
        sweep reads that line as the node's resume state, and an asked-
        about node with no ``Left:`` line shows the reviewer no open work.
        """
        resp = super()._render_create_ack(ref_id)
        ref = self.store.fetch_refs_by_ids([ref_id]).get(ref_id)
        if ref is None:
            return resp
        tags = self.store.tags_for(ref_id)
        expiry = _expiry_line(self.store, ref, tags)
        if expiry:
            resp = replace(resp, body=resp.body + f"\n{expiry}")
        from precis.utils.memory_threads import THREADS_TAG, first_left

        if (
            any(str(t) == THREADS_TAG for t in tags)
            and first_left(self._body_text(ref)) is None
        ):
            resp = replace(
                resp,
                body=resp.body
                + "\nwarn: section:threads node without a 'Left: …' first line "
                "— the sweep reads that line as its resume state; without it "
                "an age-out ask shows no open work (see precis-architecture-help)",
            )
        return resp

    # ── edit: in-place body rewrite (+ optional title) ──────────────

    @link_effect_receipt
    def edit(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        mode: str = "replace",
        text: str | None = None,
        title: str | None = None,
        rule: str | None = None,
        warrant: str | None = None,
        meta: dict[str, Any] | None = None,
        hook: str | None = None,
        find: str | None = None,
        before: str = "",
        after: str = "",
        where: str | None = None,
        match: str = "unique",
        nth: int | None = None,
        replace_all: bool | str | None = None,
        ops: list[dict[str, Any]] | None = None,
        dry_run: bool | str = False,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """In-place edit of a memory's body prose, and/or its argument-graph
        ``meta.rule`` / ``meta.warrant``.

        Three body modes:

        - ``mode='replace'`` (the default for a direct handler call):
          ``text=`` is the whole new body; ``title=`` optionally updates the
          header (omit to keep it).
        - ``mode='find-replace'``: ``find=`` locates an anchored span in the body
          and ``text=`` replaces it (``text=''`` deletes the span).
          ``args={'replace_all': True}`` aliases ``match='all'``.
        - ``mode='insert'``: ``text=`` goes ``where='before'|'after'`` the
          ``find=`` match.
        - ``mode='append'``: ``text=`` is tacked onto the end of the body —
          no anchor (the "add an update" door).
        - ``mode='audit'``: re-runs every ``AUDIT`` detector on the node —
          no content args. The re-audit door for a stale flag (gr688899);
          ``dry_run`` reports findings without writing.
        - ``ops=[{...}, ...]``: several anchored ops in one call. Each dict
          takes the anchored grammar — ``find`` / ``text`` / ``before`` /
          ``after`` / ``match`` / ``nth``, ``'op': 'insert'`` + ``'where'``
          switches op kind (default ``'find-replace'``), ``'op': 'append'``
          needs only ``text``. The ops apply in order, each against the
          previous op's result, and the batch lands in a single
          transaction — a bad op refuses the whole call with ``ops[i]``
          naming the failing one and nothing written. Top-level
          find=/text= and the anchor args are refused alongside ``ops=``
          (they belong inside each op dict); ``title=``, ``rule=``,
          ``warrant=``, ``meta=``, ``reason=`` and ``dry_run=`` apply to
          the whole call.

        The anchored pair takes the file kinds' vocabulary — ``before=`` /
        ``after=`` anchors, ``match='unique'|'first'|'all'|'nth'`` + ``nth=``,
        ``dry_run=True`` (unified diff, nothing written) — resolved by the
        shared :mod:`precis.utils.edit_resolve`, so a one-word fix in a large
        body needs no re-send. ``dry_run`` previews the other doors too:
        a whole-body ``mode='replace'`` rewrite diffs old against new, and
        a metadata-only call names the meta keys and title it would
        change (gr753021). A ``find`` that misses verbatim is retried
        folded (whitespace, quotes, dashes, ligatures — gr688478) before
        the error fires, so a retyped span still lands. ``title=`` /
        ``rule=`` / ``warrant=`` /
        ``meta=`` ride every mode's one transaction (gr506768) — a retitle
        or an argument-label fix pairs with an anchored body edit in one
        call; ``title=`` alone (with ``mode='replace'``) is the retitle
        door.

        Every body write keeps the old body in ``ref_events`` (recoverable /
        auditable via ``get(kind='memory', id=N, view='log')``) and
        delete+reinserts the ``memory_body`` chunk so semantic search +
        keywords re-derive from the new prose (an in-place UPDATE would leave
        a stale embedding). A body write also re-derives ``refs.title``
        from the new first line when the stored title still reads as the
        old body's derivation — a hand-set title is kept, and a same-call
        ``title=`` always wins (gr538501); the ack says
        ``title re-derived: '…'`` when it fires.

        ``rule=`` / ``warrant=`` patch a ``kind:inference`` memory's
        reasoning-step label / free-text justification without requiring a
        body rewrite — pass either (or both) alone to refine the warrant as
        understanding sharpens, no ``text=`` required. ``meta={'hook': '...'}``
        sets the one-line index text (``refs.meta.hook``), likewise alone or
        with a body edit; ``args={'hook': '...'}`` is the flat spelling of
        the same write (gr538472). At least one of ``text=``, ``title=``,
        ``rule=``, ``warrant=``, ``meta=``, ``hook=`` must be given.

        The MCP ``edit`` verb defaults ``mode`` to ``'find-replace'``, so an
        omitted ``mode=`` arrives as that. With ``find=`` it is an anchored
        edit; with neither ``find=`` nor ``text=`` it is the meta / rule /
        warrant patch — a metadata-only call (``title=`` / ``hook=`` /
        ``meta=`` / ``rule=`` / ``warrant=``, no ``find=``/``text=``)
        patches under either no-anchor mode (``'replace'`` or the MCP
        default ``'find-replace'``; gr538472), while the body modes
        ``'insert'`` / ``'append'`` / ``'delete'`` still demand their
        anchors. ``text=`` alone is refused — it would otherwise
        silently overwrite the whole body — and points at ``mode='replace'``.

        ``reason=`` is recorded first in the body edit's ``ref_events`` row, so
        ``view='log'`` shows it beside the diff: a recall that found the memory
        wrong writes ``reason='misled: <what was wrong, how found>'``.

        Distinct from ``supersede`` (the consolidate-into-new verb): edit
        keeps the same id and every inbound link — the "polish the wording"
        affordance. That includes edges pinned on the body chunk itself
        (``memory:chunk:<id>``): the chunk's delete+reinsert re-points them
        onto the replacement, never cascade-dropping them (gr782951), and
        the ack counts the re-points — and discloses the one loss, an
        edge whose re-point would collide with an identical surviving
        edge or self-loop (its ``evidence_anchors`` go with it).

        ``id=[...]`` (``batch_ids``) applies the same edit to every id in
        one transaction — :meth:`_edit_batch` (gr514482).
        """
        if replace_all is not None:
            if not isinstance(replace_all, bool) and replace_all not in (
                "true",
                "false",
            ):
                raise BadInput(
                    "replace_all requires a boolean",
                    next="use match='all' to replace every matching span",
                )
            if mode != "find-replace" or not find or text is None or ops is not None:
                raise BadInput(
                    "replace_all requires a single find-replace operation",
                    next='create {"path": "memory/edit", "id": "<N>", "find": "old", "text": "new", "match": "all"}',
                )
            if replace_all is True or replace_all == "true":
                if match not in ("unique", "all") or nth is not None:
                    raise BadInput(
                        "replace_all=True conflicts with match= or nth=",
                        next="use match='all' without nth=, or drop replace_all",
                    )
                match = "all"
        if isinstance(id, list):
            pending_ids: list[int] = []
            token = _PROCESSING_HINT_IDS.set(pending_ids)
            try:
                resp = self._edit_batch(
                    id,
                    mode=mode,
                    text=text,
                    title=title,
                    rule=rule,
                    warrant=warrant,
                    meta=meta,
                    hook=hook,
                    find=find,
                    before=before,
                    after=after,
                    where=where,
                    match=match,
                    nth=nth,
                    ops=ops,
                    dry_run=dry_run,
                    reason=reason,
                    **_kw,
                )
            finally:
                _PROCESSING_HINT_IDS.reset(token)
            pending_ids = [
                ref_id
                for ref_id in dict.fromkeys(pending_ids)
                if self._processing_hint_reason(ref_id) is not None
            ]
            if pending_ids:
                handles = ", ".join(f"me{n}" for n in pending_ids)
                resp = replace(
                    resp,
                    body=resp.body + f"\nCheck processing for {handles}: "
                    f"{render_verb('get', 'memory', id=pending_ids[0], view='processing')} "
                    "before testing recall; check each listed memory.",
                )
            return resp
        if id is None:
            raise BadInput(
                'create {"path": "memory/edit"} requires id=',
                next='create {"path": "memory/edit", "id": "<N>", "mode": "replace", "text": "new body"}',
            )
        require_mode(spec=self.spec, verb="edit", mode=mode)
        ref_id = self._coerce_id(id)
        ref = self._resolve_live_ref(ref_id)
        if mode == "audit":
            # The re-audit door (gr688899): re-run every AUDIT detector on
            # the live node and maintain the system-owned flags — the same
            # checks a body write runs, minus the write. No content args:
            # it inspects, it never edits. It runs ahead of
            # ``validate_stored_sections``: that guard refuses a body
            # rewrite on a node carrying an unregistered ``section:`` tag,
            # but the audit writes no body — and such a node is exactly
            # where a stale flag needs sweeping. Gating audit on it would
            # refuse the dry-run too and, in a batch, roll the earlier
            # ids' audits back (review td771291).
            extra = [
                name
                for name, given in (
                    ("text", text is not None),
                    ("title", title is not None),
                    ("rule", rule is not None),
                    ("warrant", warrant is not None),
                    ("meta", meta is not None),
                    ("hook", hook is not None),
                    ("find", find is not None),
                    ("before", bool(before)),
                    ("after", bool(after)),
                    ("where", where is not None),
                    ("nth", nth is not None),
                    ("ops", ops is not None),
                    ("reason", reason is not None),
                )
                if given
            ]
            if extra:
                raise BadInput(
                    f'create {{"path": "memory/edit", "mode": "audit"}} takes id= only — '
                    f"no {'/'.join(extra)}= (it re-runs the AUDIT detectors; "
                    "the body and meta are untouched)",
                    next=f"{render_verb('edit', 'memory', id=id, mode='audit')}",
                )
            return self._edit_audit(ref_id, dry_mode=normalize_dry_run(dry_run))
        validate_stored_sections(self.store, ref_id)
        delete_span = mode == "delete"
        if delete_span:
            # Explicit span deletion (gr503460): several MCP clients
            # mangle an empty ``text=''`` argument before the call ever
            # reaches the server, so the delete-by-empty-text shape got
            # a first-class mode. Alias of find-replace with text=''.
            if text is not None and text != "":
                raise BadInput(
                    "mode='delete' takes find= only",
                    next=(
                        'create {"path": "memory/edit", "id": "<N>", "mode": "delete", "find": "exact span to remove"}'
                        " — or mode='find-replace' "
                        "with text='' where the client passes it through"
                    ),
                )
            if not find:
                raise BadInput(
                    "mode='delete' requires find= (the exact span to remove)",
                    next='create {"path": "memory/edit", "id": "<N>", "mode": "delete", "find": "exact text"}',
                )
            mode, text = "find-replace", ""
        text, title = mask_secrets(text), mask_secrets(title)
        rule, warrant = mask_secrets(rule), mask_secrets(warrant)
        hook = mask_secrets(hook)
        reason = mask_secrets(reason)
        has_text = text is not None and text.strip()
        rule_clean = rule.strip() if isinstance(rule, str) and rule.strip() else None
        warrant_clean = (
            warrant.strip() if isinstance(warrant, str) and warrant.strip() else None
        )
        meta_clean = self._edit_meta(id, meta) if meta is not None else {}
        if "hook" in meta_clean:
            meta_clean["hook"] = mask_secrets(meta_clean["hook"])
        if hook is not None:
            if "hook" in meta_clean:
                raise BadInput(
                    "the hook was passed twice — hook= and meta={'hook': …}",
                    next='create {"path": "memory/edit", "id": "<N>", "hook": "one-line index text"}',
                )
            meta_clean["hook"] = _validate_meta({"hook": hook})["hook"]
        new_title = title.strip() if isinstance(title, str) and title.strip() else None
        dry_mode = normalize_dry_run(dry_run)
        if ops is not None:
            if mode not in ("find-replace", "replace"):
                raise BadInput(
                    f"ops= cannot combine with mode={mode!r} — each op "
                    "dict carries its own 'op': 'find-replace'|'insert'|"
                    "'append' (default 'find-replace')",
                    next=(
                        f"{render_verb('edit', 'memory', id=id, ops=[{'find': 'old', 'text': 'new'}])}"
                    ),
                )
            mixed = [
                name
                for name, val in (
                    ("find", find),
                    ("text", text),
                    ("before", before or None),
                    ("after", after or None),
                    ("where", where),
                    ("nth", nth),
                    ("match", match if match != "unique" else None),
                )
                if val is not None
            ]
            if mixed:
                raise BadInput(
                    f"{'/'.join(mixed)}= is a per-op argument — with ops= "
                    "each op dict carries its own find/text/before/after/"
                    "where/match/nth; title=/rule=/warrant=/hook= still "
                    "apply to the whole call",
                    next=(
                        f"{render_verb('edit', 'memory', id=id, ops=[{'find': 'old', 'text': 'new'}])}"
                    ),
                )
            # ``title=`` / ``rule=`` / ``warrant=`` are ref-level, not
            # per-span — they ride the batch's one transaction the way they
            # ride an anchored edit's (gr506768; gr568375 — the skill
            # promised this and the refusal broke it). ``hook=`` already
            # merged into ``meta_clean`` above.
            ops_meta = dict(meta_clean)
            if rule_clean is not None:
                ops_meta["rule"] = rule_clean
            if warrant_clean is not None:
                ops_meta["warrant"] = warrant_clean
            return self._after_status_write(
                ref_id,
                meta_clean,
                dry_mode,
                self._edit_ops(
                    ref_id=ref_id,
                    ops=ops,
                    dry_mode=dry_mode,
                    meta_patch=ops_meta,
                    new_title=new_title,
                    reason=reason,
                ),
            )
        # Only the MCP default with neither body argument is a metadata
        # patch. Explicit insert/append and even empty text must validate
        # anchors (append's check is its own "no anchor" rule).
        if mode in ("insert", "append") or (
            mode == "find-replace" and (find is not None or text is not None)
        ):
            # ``title=`` / ``rule=`` / ``warrant=`` ride the anchored
            # edit's one transaction the way ``meta=`` always did
            # (gr506768 — agents repeatedly pair a span fix with a
            # retitle; refusing split one intent into two calls).
            anchored_meta = dict(meta_clean)
            if rule_clean is not None:
                anchored_meta["rule"] = rule_clean
            if warrant_clean is not None:
                anchored_meta["warrant"] = warrant_clean
            return self._after_status_write(
                ref_id,
                meta_clean,
                dry_mode,
                self._edit_anchored(
                    ref_id=ref_id,
                    mode=mode,
                    find=find,
                    text=text,
                    before=before,
                    after=after,
                    where=where,
                    match=match,
                    nth=nth,
                    dry_mode=dry_mode,
                    meta_patch=anchored_meta,
                    new_title=new_title,
                    reason=reason,
                    delete_span=delete_span,
                ),
            )
        if (
            not has_text
            and new_title is None
            and rule_clean is None
            and warrant_clean is None
            and not meta_clean
        ):
            raise BadInput(
                'create {"path": "memory/edit"} requires text=, title=, hook=, rule=, '
                "warrant=, or meta=",
                next=(
                    'create {"path": "memory/edit", "id": "<N>", "mode": "replace", "text": "new body"} '
                    'or create {"path": "memory/edit", "id": "<N>", "mode": "find-replace", "find": "old", "text": "new"}'
                    " "
                    'or create {"path": "memory/edit", "id": "<N>", "title": "new title", "hook": "one-line index text"}'
                    " "
                    'or create {"path": "memory/edit", "id": "<N>", "mode": "replace", "warrant": "updated justification"}'
                ),
            )
        meta_patch: dict[str, Any] = {}
        if rule_clean is not None:
            meta_patch["rule"] = rule_clean
        if warrant_clean is not None:
            meta_patch["warrant"] = warrant_clean
        meta_patch.update(meta_clean)
        previous_body = self._body_text(ref)
        shape = self._shape_for_edit(
            ref,
            text if has_text and text is not None else previous_body,
            old_body=previous_body,
            new_title=new_title,
            meta_patch=meta_patch,
        )
        if dry_mode is not None:
            return self._replace_dry_preview(
                ref,
                text if has_text and text is not None else previous_body,
                old_body=previous_body,
                new_title=new_title,
                meta_patch=meta_patch,
                has_body=bool(has_text),
                dry_mode=dry_mode,
                shape=shape,
            )
        final_shape: list[ShapeAudit | None] = []
        if not has_text:
            # Meta-only patch (rule=/warrant=/meta=, no body rewrite) — skip the
            # chunk delete+reinsert and mention re-sync entirely; nothing
            # in the prose changed.
            def _patch_meta() -> None:
                with self.store.tx() as conn:
                    row = conn.execute(
                        "SELECT title, meta FROM refs WHERE ref_id = %s "
                        "FOR NO KEY UPDATE",
                        (ref.id,),
                    ).fetchone()
                    patch = dict(meta_patch)
                    if new_title is not None and row is not None:
                        current = replace(ref, title=row[0], meta=row[1] or {})
                        raw = next(
                            (
                                chunk.text
                                for chunk in self.store.chunks.list_chunks_for_ref(
                                    ref.id, conn=conn
                                )
                                if chunk.chunk_kind == _BODY_KIND
                            ),
                            current.title or "",
                        )
                        patch["_memory_body_display"] = self._body_display_policy(
                            raw,
                            self._body_echo_title(raw, current.title, current.meta),
                        )
                    self.store.update_ref(ref.id, meta_patch=patch, conn=conn)
                    if new_title is not None:
                        self.store.chunks.set_ref_title(
                            ref.id, new_title, source="agent", conn=conn
                        )
                    self.store.chunks.sync_header_card(ref.id, conn=conn)
                    # The re-emitted header card carries a new chunk id —
                    # nudge so its vector lands within seconds (gr563669).
                    nudge_fresh_embed(self.store, conn=conn, reason="edit memory meta")
                    checked = self._shape_after_write(ref.id, shape, conn=conn)
                    self._apply_shape_tags(ref.id, checked, conn=conn)
                    final_shape[:] = [checked]

            self._write_retried(ref.id, "meta edit", _patch_meta)
            changed = ", ".join(
                k
                for k in (
                    "rule",
                    "warrant",
                    "hook",
                    "type",
                    "order",
                    *_RULING_META_KEYS,
                )
                if k in meta_patch
            )
            out = f"updated {self._sense()} id={ref.id} meta: {changed}"
            if new_title is not None:
                out += f". title now: {new_title!r}"
            out += f"\n\n{self._dependants_ack(ref.id)}"
            return self._after_status_write(
                ref.id,
                meta_clean,
                dry_mode,
                self._with_shape_advisory(
                    Response(body=out + render_next_section(link_hints(self, ref.id))),
                    final_shape[0],
                ),
            )

        assert text is not None
        misses = self._attribution_misses(text)
        deferred: list[int] = []
        derived_title: list[str] = []
        repointed: list[ChunkLinkRehome] = []
        old_body = self._write_body(
            ref.id,
            text,
            new_title=new_title,
            meta_patch=meta_patch,
            misses=misses,
            shape=shape,
            shape_out=final_shape,
            reason=reason,
            deferred_out=deferred,
            derived_title_out=derived_title,
            repointed_out=repointed,
        )
        nudge = self._first_line_nudge(new_title) if new_title is not None else None
        old_words = len((old_body or "").split())
        new_words = len(text.split())
        body = (
            f"replaced body of {self._sense()} id={ref.id} "
            f"({old_words} → {new_words} words)."
        )
        if new_title is not None:
            body += f" title now: {new_title!r}."
        elif derived_title:
            body += f" title re-derived: {derived_title[0]!r}."
        body += " view='log' for the full diff."
        body += _rehome_ack(repointed[0] if repointed else None)
        if nudge:
            body += f"\n\nhint: {nudge}"
        lead = self._thread_lead_hint(
            ref.id, self._display_body(ref, old_body or ""), text
        )
        if lead:
            body += f"\n\nhint: {lead}"
        body += f"\n\n{self._dependants_ack(ref.id)}"
        body += render_next_section(link_hints(self, ref.id))
        return self._after_status_write(
            ref.id,
            meta_clean,
            dry_mode,
            self._with_attribution_advisory(
                self._facts_note(Response(body=body), deferred[0] if deferred else 0),
                misses,
                final_shape[0],
            ),
        )

    def _edit_meta(self, id: str | int | list[str | int], meta: Any) -> dict[str, Any]:
        """``_validate_meta`` for an edit: a ruling key needs the node's tags
        and current meta (a no-op unless the call carries one)."""
        if not isinstance(meta, dict) or not any(k in meta for k in _RULING_META_KEYS):
            return _validate_meta(meta)
        ref = self._resolve_live_ref(self._coerce_id(id))
        tags = self.store.ref_tags_bulk([ref.id]).get(ref.id, [])
        return _validate_meta(
            meta,
            ruling=RULING_TAG in {v for _ns, v in tags},
            existing=dict(ref.meta or {}),
        )

    def _after_status_write(
        self,
        ref_id: int,
        meta_clean: dict[str, Any],
        dry_mode: Any,
        resp: Response,
    ) -> Response:
        """Add processing evidence guidance; after a ``meta.status`` edit, drop the backfill's
        duplicate ``status:<value>`` tag so tag and meta cannot disagree, and
        say so in the ack. Skipped on a dry run."""
        if dry_mode is not None:
            return resp
        resp = self._with_processing_hint(ref_id, resp)
        if "status" not in meta_clean:
            return resp
        dropped = drop_legacy_status_tags(self.store, ref_id)
        if not dropped:
            return resp
        return replace(
            resp,
            body=resp.body
            + f"\ndropped tag(s) {dropped} — ruling status now lives in meta.status",
        )

    def _with_processing_hint(self, ref_id: int, resp: Response) -> Response:
        """One advisory line after a successful write; never undo its receipt.

        Status reads use a separate pool connection. Batch edits only collect
        ids here; the outer edit checks them after the transaction commits so
        the read sees the writes and waits for no connection while holding locks.
        """
        if (pending_ids := _PROCESSING_HINT_IDS.get()) is not None:
            pending_ids.append(ref_id)
            return resp
        reason = self._processing_hint_reason(ref_id)
        if reason is None:
            return resp
        return replace(
            resp,
            body=resp.body
            + f"\n{reason}: {render_verb('get', 'memory', id=ref_id, view='processing')}"
            " before testing recall.",
        )

    def _processing_hint_reason(self, ref_id: int) -> str | None:
        """Read committed status; an unavailable advisory never fails a write."""
        from precis.handlers._memory_processing import processing_report

        try:
            if not processing_report(self.store, ref_id).outstanding:
                return None
            return "processing outstanding"
        except Exception:
            log.warning(
                "memory processing receipt unavailable for %s", ref_id, exc_info=True
            )
            return "processing status unavailable"

    def _thread_lead_hint(
        self, ref_id: int, old_body: str | None, new_body: str
    ) -> str | None:
        """Reminder for a ``section:threads`` node whose lead line survived a body edit.

        The first body line of a thread node is its ``Left: …`` state line
        (what the session-start render shows); an edit that leaves it
        untouched probably left it stale. ``None`` for non-thread nodes or a
        changed first line.
        """

        def first(text: str | None) -> str:
            return next(
                (ln.strip() for ln in (text or "").splitlines() if ln.strip()), ""
            )

        tags = self.store.ref_tags_bulk([ref_id]).get(ref_id, [])
        if "section:threads" not in {v for _ns, v in tags}:
            return None
        # The write already committed; a concurrent retirement must not turn
        # its optional receipt hint into a failed edit acknowledgement.
        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        if ref is None:
            return None
        displayed = self._display_body(ref, new_body)
        lead = first(displayed)
        if not lead or lead != first(old_body):
            return None
        shown = lead if len(lead) <= 120 else lead[:119].rstrip() + "…"
        anchor = lead if len(lead) <= 120 else lead[:60]
        if displayed.count(anchor) == 1:
            action = f"{render_verb('edit', 'memory', id=ref_id, mode='find-replace', find=anchor, text='Left: …')}"
        else:
            action = (
                f"{render_verb('edit', 'memory', id=ref_id, mode='replace', text='…')}"
            )
        return (
            f"lead line still reads {shown!r} — still true? update: "
            f"{action} · finished: "
            f"{render_verb('delete', 'memory', id=ref_id)}"
        )

    @staticmethod
    def _describe_locker(row: dict[str, Any]) -> str:
        who = row["app"] or row["usename"] or "?"
        age = f"{row['age_s']}s" if row["age_s"] is not None else "unknown-age"
        detail = f"pid {row['pid']} {who!r} ({row['btype']}, xact {age}, {row['state']}"
        if row["wait"] and row["wait"] != "-":
            detail += f", waiting on {row['wait']}"
        if row["query"]:
            detail += f", running {row['query']!r}"
        return detail + ")"

    @staticmethod
    def _wait_context(row: dict[str, Any], label: str) -> str:
        if row["locktype"] == "relation":
            return f"{row['mode']} table lock on {row['rel']}"
        if row["locktype"] == "transactionid":
            return f"row lock on {label} (xact {row['xid']})"
        if row["locktype"] == "tuple":
            return f"tuple lock on {row['rel']}"
        return f"{row['locktype']} lock on {row['rel'] or label}"

    def _lock_holder_report(self, ref_id: int) -> str:
        """Name the backend(s) currently blocking this memory's write.

        Best-effort, run on a fresh pair of pool connections AFTER the
        failed attempt's transaction is dead (the aborted tx could not
        query anyway). Granted row locks never reach ``pg_locks`` —
        they live in the tuple header, and a raw ``xmax`` cannot tell
        an xid from a multixact without ``t_infomask`` — so a
        lock-taker connection replays the locks the write needed
        (:data:`_ROW_LOCK_PROBES` and :data:`_TABLE_LOCK_PROBE_SQL`,
        each bounded by :data:`_LOCK_PROBE_TIMEOUT_MS`) while a second
        connection reads the wait queue (:data:`_LOCK_WAIT_SQL`): the
        lock manager itself names the holder — the "who actually holds
        it" gr631568's "locked by another writer" refused to say — so a
        stale ``xmax``, an xid/multixact overlap or a compatible table
        lock can never be reported (td632689). A miss means the
        holders cycle too fast to catch (the processing stages a fresh
        or just-edited memory churns through), not a long write
        nobody can find. Never raises: a broken probe degrades the
        report, never the refusal.
        """
        parts: list[str] = []
        blockers: dict[int, set[str]] = {}
        # ``state`` crosses the lock-taker thread boundary by assignment
        # only — single-writer values stay GIL-atomic.
        state: dict[str, Any] = {}
        done = threading.Event()

        def _take(taker: Connection) -> None:
            try:
                taker.execute(f"SET LOCAL lock_timeout = '{_LOCK_PROBE_TIMEOUT_MS}ms'")
                own = taker.execute("SELECT pg_backend_pid()").fetchone()
                if own is not None:
                    state["pid"] = own[0]
                for label, sql in _ROW_LOCK_PROBES:
                    state["label"] = label
                    taker.execute("SAVEPOINT lock_probe")
                    try:
                        taker.execute(sql, {"ref": ref_id})
                    except (LockNotAvailable, DeadlockDetected):
                        pass
                    # After a timeout the tx needs the savepoint rollback
                    # to go on; after a success it frees the row locks
                    # the probe just took, so the diagnostic cannot
                    # itself stall the writer it is blaming.
                    taker.execute("ROLLBACK TO SAVEPOINT lock_probe")
                state["label"] = "tables"
                try:
                    taker.execute(_TABLE_LOCK_PROBE_SQL)
                except (LockNotAvailable, DeadlockDetected):
                    pass
            except Exception:
                log.warning("memory %s: lock-taker probe failed", ref_id, exc_info=True)
            finally:
                done.set()

        try:
            # Checkout on the BASE pool, not ``pool.connection``: the
            # probe needs two genuinely separate connections — under
            # ``pin_connection`` (``store.atomic()``) ``connection()``
            # would hand both the caller's pinned conn, putting the
            # lock-taker thread and the observer on one connection and
            # the probe locks inside the caller's transaction. The
            # bypass also skips ``SET LOCAL ROLE``: taking row locks
            # wants the login role's write privileges, not a read-only
            # envelope.
            with (
                ConnectionPool.connection(self.store.pool) as taker,
                ConnectionPool.connection(self.store.pool) as probe,
                probe.cursor(row_factory=dict_row) as cur,
            ):
                worker = threading.Thread(
                    target=_take,
                    args=(taker,),
                    daemon=True,
                    name="precis-lock-probe",
                )
                worker.start()
                deadline = time.monotonic() + _LOCK_PROBE_BUDGET_S
                while not done.wait(_LOCK_PROBE_POLL_S):
                    if time.monotonic() > deadline:
                        break
                    pid = state.get("pid")
                    if pid is None:
                        continue
                    for row in cur.execute(_LOCK_WAIT_SQL, {"pid": pid}).fetchall():
                        blocker = row["blocker"]
                        if blocker != pid:
                            blockers.setdefault(blocker, set()).add(
                                self._wait_context(row, state.get("label", ""))
                            )
                worker.join(timeout=_LOCK_PROBE_BUDGET_S)
                if worker.is_alive():
                    # Statements are bounded by lock_timeout; one that
                    # outlived the budget anyway is cancelled so the
                    # pooled conn is never checked in under a live
                    # statement.
                    taker.cancel()
                    worker.join(timeout=2.0)
                if blockers:
                    for row in cur.execute(
                        _BLOCKER_BACKEND_SQL, {"pids": sorted(blockers)}
                    ).fetchall():
                        ctx = "; ".join(sorted(blockers.get(row["pid"], ())))
                        parts.append(
                            f"{self._describe_locker(row)} blocking {ctx or 'a lock'}"
                        )
        except Exception:
            log.warning("memory %s: lock-holder probe failed", ref_id, exc_info=True)
            return "; lock holder unresolved (probe failed)"
        if not parts:
            return (
                "; no live row-lock holder resolved on this memory — the "
                "block was most likely repeated short writes from the "
                "worker stages still processing it"
            )
        return "; lock held by " + "; ".join(parts[:8])

    def _write_retried[T](self, ref_id: int, what: str, fn: Callable[[], T]) -> T:
        """Run one memory write under bounded lock-contention retry.

        Prod roles run ``lock_timeout='5s'``; a burst of edits against one
        node (a memory-graph hygiene pass, a thread node hit by several
        sessions) surfaced as ``Upstream LockNotAvailable`` — 18 lost
        turns in the 2026-10-21 22:00Z hour (gr504486). Each attempt
        re-invokes ``fn`` so it opens a fresh ``store.tx()`` — the contract
        :func:`retry_locked` requires (an aborted transaction can never be
        continued). A retry that reaches the lock but finds the body
        changed by the holder still refuses through ``expected_body`` as
        before — only the lock-wait itself is replayed. The budget is
        :data:`_WRITE_LOCK_ATTEMPTS`, not the helper default: a fresh or
        just-edited node's own processing stages churn its rows' locks for
        tens of seconds (gr631568). When the budget runs out the call
        refuses with the resolved lock holder(s) and a ``next=`` instead
        of leaking the bare psycopg error.
        """
        try:
            return retry_locked(
                fn,
                attempts=_WRITE_LOCK_ATTEMPTS,
                label=f"memory {what} ref_id={ref_id}",
            )
        except (LockNotAvailable, DeadlockDetected) as exc:
            raise Upstream(
                f"memory {ref_id} {what} exhausted its lock-retry budget"
                + self._lock_holder_report(ref_id),
                next=(
                    f"{render_verb('get', 'memory', id=ref_id, view='processing')} "
                    "to see the worker stages still writing this node, "
                    "then retry the edit — a fresh or just-edited memory "
                    "is processed in the background; if it repeats, file "
                    "a gripe naming the id"
                ),
            ) from exc

    def editor_body(self, ref: Ref) -> tuple[str, str]:
        """Return editable prose and a revision token for an interactive editor."""
        raw = self._body_text(ref)
        return self._display_body(ref, raw), self._body_display_policy(raw, "")[
            "sha256"
        ]

    def save_editor_body(
        self,
        ref: Ref,
        text: str,
        *,
        revision: str,
        source: str,
        reason: str | None = None,
    ) -> None:
        """Save the prose of an authorized ref against the editor's snapshot."""
        raw = self._body_text(ref)
        if self._body_display_policy(raw, "")["sha256"] != revision:
            raise BadInput(
                f"Memory me{ref.id} changed while you were editing.",
                next="Review the current body and reapply your changes.",
            )
        clean = mask_secrets(text.replace("\r\n", "\n").replace("\r", "\n"))
        if clean == self._display_body(ref, raw):
            return
        self._write_body(
            ref.id,
            clean,
            new_title=None,
            meta_patch={},
            expected_body=raw,
            exact_body=True,
            source=source,
            misses=self._attribution_misses(clean),
            reason=reason,
        )

    def _write_body(
        self,
        ref_id: int,
        new_text: str,
        *,
        new_title: str | None,
        meta_patch: dict[str, Any],
        expected_body: str | None = None,
        exact_body: bool = False,
        misses: list[UngroundedNumber] | None = None,
        shape: ShapeAudit | None = None,
        shape_out: list[ShapeAudit | None] | None = None,
        reason: str | None = None,
        op: str | None = None,
        deferred_out: list[int] | None = None,
        derived_title_out: list[str] | None = None,
        repointed_out: list[ChunkLinkRehome] | None = None,
        source: str = "agent",
    ) -> str | None:
        """The one body-write path shared by every edit mode.

        One transaction: delete+reinsert the ``memory_body`` chunk (old body
        to ``ref_events``; never an in-place UPDATE, so embeddings
        re-derive), patch meta, optionally retitle, and re-sync the
        auto-mention links to the new prose. Lock the ref before reading
        the previous body so simultaneous handler writes serialize. An
        anchored edit must still match its snapshot; a conflict rolls back
        the replacement and its derived-row cascade. ``misses`` is the
        attribution gate's verdict on ``new_text`` (``None`` = not checked):
        it sets or clears ``AUDIT:ungrounded-number`` in the same
        transaction. Shape checks re-read the final stored context under the
        same lock, and return their verdict through ``shape_out`` for the
        ack; Git preflight results apply only to identical title/body text.
        Returns the old body.

        Title derivation (gr538501): when no explicit ``new_title`` was
        given and the stored title still reads as the old body's derived
        title — ``title == _derive_title(old_body)``, i.e. it tracks the
        first line — a body write re-derives it from the new prose the
        same way ``put`` does, so a lead-line edit doesn't leave a stale
        header. A hand-set title (one that never was the derivation) is
        left alone; the re-derived value goes to ``derived_title_out``
        for the caller's ack. Replacing the complete visible body leaves
        its hidden title alone: dropping that prefix for display is not
        an authored first-line edit.
        """

        def _do() -> str | None:
            with self.store.tx() as conn:
                row = conn.execute(
                    "SELECT title, retired_at, meta FROM refs "
                    "WHERE ref_id = %s AND kind = 'memory' FOR NO KEY UPDATE",
                    (ref_id,),
                ).fetchone()
                if row is None:
                    raise NotFound(
                        f"memory {ref_id} not found",
                        next='search {"t": "memory", "q": "<topic>"} for the live id',
                    )
                if row[1] is not None:
                    raise Gone(
                        f"memory {ref_id} has been deleted",
                        next='search {"t": "memory", "q": "<topic>"} for a live '
                        "memory on the topic",
                    )
                old_body = self.store.chunks.replace_body_chunk(
                    ref_id,
                    new_text,
                    chunk_kind=_BODY_KIND,
                    source=source,
                    reason=reason.strip() if reason and reason.strip() else None,
                    op=op,
                    conn=conn,
                    repointed_out=repointed_out,
                )
                previous = old_body if old_body is not None else (row[0] or "")
                if expected_body is not None and previous != expected_body:
                    raise BadInput(
                        f"memory {ref_id} changed during the edit; nothing written",
                        next=(
                            f"{render_verb('get', 'memory', id=ref_id)}, then retry the "
                            "anchored edit against the current body"
                        ),
                    )
                current_meta = row[2] or {}
                echo_title = self._body_echo_title(previous, row[0] or "", current_meta)
                had_echo = self._strip_title_echo(previous, echo_title) != previous
                applied_title = new_title
                if (
                    applied_title is None
                    and not (exact_body and had_echo)
                    and old_body is not None
                    and (row[0] or "") == _derive_title(old_body)
                ):
                    derived = _derive_title(new_text)
                    if derived != (row[0] or ""):
                        applied_title = derived
                        if derived_title_out is not None:
                            # ``retry_locked`` can re-invoke this closure —
                            # assign, never append (same rule as
                            # ``deferred_out``).
                            derived_title_out[:] = [derived]
                patch = dict(meta_patch)
                policy = current_meta.get("_memory_body_display")
                stamped = policy == self._body_display_policy(previous, echo_title)
                echo_survives = had_echo and (
                    self._strip_title_echo(new_text, echo_title) != new_text
                )
                if exact_body or expected_body is None:
                    # A whole displayed-body rewrite is authored prose, even
                    # when its first line matches the header.
                    patch["_memory_body_display"] = self._body_display_policy(
                        new_text, ""
                    )
                elif new_title is not None or (
                    stamped and (not had_echo or echo_survives)
                ):
                    # Retitles preserve the locked row's old display decision.
                    # Ordinary edits only carry a live stamp forward; an empty
                    # echo also stays explicit when authored prose is edited.
                    patch["_memory_body_display"] = self._body_display_policy(
                        new_text, echo_title if echo_survives else ""
                    )
                if patch:
                    self.store.update_ref(ref_id, meta_patch=patch, conn=conn)
                if applied_title is not None:
                    self.store.chunks.set_ref_title(
                        ref_id, applied_title, source="agent", conn=conn
                    )
                if meta_patch or applied_title is not None:
                    self.store.chunks.sync_header_card(ref_id, conn=conn)
                # Re-sync auto-mention links to the rewritten body: add
                # links for new mentions; an edge whose mention the text
                # dropped stays, named by the receipt's keep-hint
                # (gr826807) — removal is an explicit link(mode='remove').
                # The hint compares the pre-edit body (``previous_text``)
                # with the rewrite, so only a mention this edit removed is
                # named. A still-named edge keeps its row and fingerprint;
                # hand-added links survive.
                deferred = self._sync_mention_links(
                    ref_id,
                    new_text,
                    conn=conn,
                    replace=True,
                    previous_text=old_body if old_body is not None else "",
                )
                if deferred_out is not None:
                    # ``retry_locked`` can re-invoke this closure — assign,
                    # never append, so the sink stays single-valued.
                    deferred_out[:] = [deferred]
                if misses is not None:
                    self._apply_attribution_tag(ref_id, misses, conn=conn)
                checked = self._shape_after_write(ref_id, shape, conn=conn)
                self._apply_shape_tags(ref_id, checked, conn=conn)
                if shape_out is not None:
                    shape_out[:] = [checked]
                # The replacement body chunk is semantically invisible
                # until it carries a vector — embed it within seconds so a
                # trimmed/split body stays recallable (gr563669).
                nudge_fresh_embed(self.store, conn=conn, reason="edit memory body")
            return old_body

        return self._write_retried(ref_id, "body edit", _do)

    def _sync_mention_links(
        self,
        ref_id: int,
        text: str,
        *,
        conn: Connection,
        replace: bool = False,
        notices_out: list[str] | None = None,
        previous_text: str | None = None,
    ) -> int:
        """Keep best-effort resolution, but require a healthy caller transaction.

        The shared helper catches SQL errors as well as resolution failures.
        PostgreSQL rolls back an aborted transaction; psycopg may silently
        discard a closed connection (UNKNOWN). Both callers own an explicit
        transaction, so only INTRANS may reach their commit boundary. This
        check does not guarantee success if the connection fails later.
        A refused create can be retried as submitted. An edit should reread
        the existing memory first because another writer may have changed it.
        """
        added = super()._sync_mention_links(
            ref_id,
            text,
            conn=conn,
            replace=replace,
            notices_out=notices_out,
            previous_text=previous_text,
        )
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise Upstream(
                "memory mention synchronization failed in the database; "
                "the memory write did not commit",
                next=(
                    f"{render_verb('get', 'memory', id=ref_id)}, then retry the edit "
                    "against the current memory"
                    if replace
                    else 'retry the original create {"path": "memory/put"} with the same arguments'
                ),
            )
        return added

    def _edit_anchored(
        self,
        *,
        ref_id: int,
        mode: str,
        find: str | None,
        text: str | None,
        before: str,
        after: str,
        where: str | None,
        match: str,
        nth: int | None,
        dry_mode: str | None,
        meta_patch: dict[str, Any],
        new_title: str | None = None,
        reason: str | None = None,
        delete_span: bool = False,
    ) -> Response:
        """``mode='find-replace'`` / ``'insert'`` / ``'append'`` on the body prose.

        Resolves the edit over the current body with the shared pure
        resolver (same vocabulary and error shapes as the file kinds), then
        writes the result through :meth:`_write_body`. ``'append'`` needs
        no anchor — it tacks ``text=`` onto the end of the body (the file
        kinds' append semantics: one blank line between old tail and new
        text), which is the call agents reach for when appending an update
        to a thread/resume node (gr484228).
        """
        if mode == "append":
            return self._edit_append(
                ref_id=ref_id,
                find=find,
                text=text,
                before=before,
                after=after,
                where=where,
                match=match,
                nth=nth,
                dry_mode=dry_mode,
                meta_patch=meta_patch,
                new_title=new_title,
                reason=reason,
            )
        if not find:
            # text= alone on the MCP-default mode: refuse rather than guess
            # a whole-body overwrite.
            raise BadInput(
                f"mode={mode!r} requires find= (the exact text to locate)",
                next=(
                    (
                        f"{render_verb('edit', 'memory', id=ref_id, mode='insert', find='exact text', text='text to insert', where='after')}"
                    )
                    if mode == "insert"
                    else 'create {"path": "memory/edit", "id": "<N>", "mode": "find-replace", "find": "exact text", "text": "replacement"}'
                    " — or, to overwrite "
                    'the whole body, create {"path": "memory/edit", "id": "<N>", "mode": "replace", "text": "new body"}'
                ),
            )
        op_kind = (
            "delete-span"
            if delete_span
            else "edit"
            if mode == "find-replace"
            else "insert"
        )
        _require_find_and_text(
            op_kind=op_kind,
            kind=self.kind,
            slug=str(ref_id),
            find=find,
            text=text,
            before=before,
            after=after,
            where=where,
            match=match,
            nth=nth,
        )
        assert text is not None
        if mode == "find-replace" and re.search(
            r'</text>[ \t]*\r?\n[ \t]*<parameter name="(?:reason|title)">', text
        ):
            raise BadInput(
                "memory replacement text contains tool parameter markup",
                next="Resend the replacement prose in text= and pass "
                "reason= and title= as separate arguments.",
            )
        ref = self._resolve_live_ref(ref_id)
        label = f"{self.kind} {ref.id}"
        # where/match arrive as plain str from the wire; EditOp's
        # __post_init__ validates both against the exact Literal sets and
        # raises BadInput on a bad value, so the casts are sound at runtime.
        op = EditOp(
            op="insert" if op_kind == "insert" else "edit",
            find=find,
            text=text,
            before=before,
            after=after,
            where=cast("Any", where),
            match=cast("Any", match),
            nth=nth,
            region_label=label,
        )
        old_body = self._body_text(ref)
        result, exact_body = self._apply_body_edit(ref, old_body, op)
        new_body = result.new_buffer
        if not new_body.strip():
            raise BadInput(
                f"edit would leave {label} with an empty body",
                next=(
                    f"{render_verb('delete', 'memory', id=ref.id)} to remove the memory, "
                    "or edit with replacement text"
                ),
            )
        shape = self._shape_for_edit(
            ref, new_body, old_body=old_body, new_title=new_title, meta_patch=meta_patch
        )
        if dry_mode is not None:
            preview_link_effects(self.store, ref.id, new_body, previous_text=old_body)
            header = render_dry_run_header(
                region_label=label,
                edited_spans=result.edited_spans,
                match_policy=op.match,
            )
            if dry_mode == "full":
                body = render_dry_run_full(
                    new_body, edited_spans=result.edited_spans, region_label=label
                )
            else:
                diff = format_unified_diff(old_body, new_body, file_label=label)
                body = diff.rstrip("\n") or "(no diff - pre and post are identical)"
            if new_title is not None:
                body += f"\n(title would become {new_title!r})"
            resp_body = "\n".join(
                [*header, "", body, "", self._dependants_preview(ref.id)]
            )
            return self._with_shape_advisory(
                Response(body=resp_body), shape, dry_run=True
            )
        misses = self._attribution_misses(new_body)
        deferred: list[int] = []
        derived_title: list[str] = []
        repointed: list[ChunkLinkRehome] = []
        final_shape: list[ShapeAudit | None] = []
        self._write_body(
            ref.id,
            new_body,
            new_title=new_title,
            meta_patch=meta_patch,
            expected_body=old_body,
            exact_body=exact_body,
            misses=misses,
            shape=shape,
            shape_out=final_shape,
            reason=reason,
            op=op_kind if op_kind == "delete-span" else None,
            deferred_out=deferred,
            derived_title_out=derived_title,
            repointed_out=repointed,
        )
        verb = (
            "edited"
            if op_kind == "edit"
            else "deleted from"
            if op_kind == "delete-span"
            else "inserted into"
        )
        n_spans = len(result.edited_spans)
        ack = (
            f"{verb} body of {self._sense()} id={ref.id} "
            f"({len(old_body.split())} → {len(new_body.split())} words, "
            f"{n_spans} span{'s' if n_spans != 1 else ''}). "
            "view='log' for the full diff."
        )
        ack += _rehome_ack(repointed[0] if repointed else None)
        if new_title is not None:
            ack += f" title now: {new_title!r}."
            nudge = self._first_line_nudge(new_title)
            if nudge:
                ack += f"\n\nhint: {nudge}"
        elif derived_title:
            ack += f" title re-derived: {derived_title[0]!r}."
        lead = self._thread_lead_hint(
            ref.id, self._display_body(ref, old_body), new_body
        )
        if lead:
            ack += f"\n\nhint: {lead}"
        ack += f"\n\n{self._dependants_ack(ref.id)}"
        ack += render_next_section(link_hints(self, ref.id))
        return self._with_attribution_advisory(
            self._facts_note(Response(body=ack), deferred[0] if deferred else 0),
            misses,
            final_shape[0],
        )

    def _edit_append(
        self,
        *,
        ref_id: int,
        find: str | None,
        text: str | None,
        before: str,
        after: str,
        where: str | None,
        match: str,
        nth: int | None,
        dry_mode: str | None,
        meta_patch: dict[str, Any],
        new_title: str | None = None,
        reason: str | None = None,
    ) -> Response:
        """``mode='append'`` — tack ``text=`` onto the end of the body.

        No anchor: the append point is the end of the body. The file
        kinds' convention carries over — old tail rstripped, one blank
        line, then the new text rstripped.
        """
        if not text or not text.strip():
            raise BadInput(
                "mode='append' requires text= (the text to tack on)",
                next=(
                    f"{render_verb('edit', 'memory', id=ref_id, mode='append', text='...')}"
                ),
            )
        anchors = [
            name
            for name, val in (
                ("find", find),
                ("before", before or None),
                ("after", after or None),
                ("where", where),
                ("nth", nth),
                ("match", match if match != "unique" else None),
            )
            if val is not None
        ]
        if anchors:
            raise BadInput(
                f"mode='append' takes no anchors ({'/'.join(anchors)}= given) — "
                "it always writes at the end of the body",
                next=(
                    f"{render_verb('edit', 'memory', id=ref_id, mode='append', text='...')}"
                    " — or mode='insert' with find= to anchor "
                    "inside the body"
                ),
            )
        ref = self._resolve_live_ref(ref_id)
        label = f"{self.kind} {ref.id}"
        old_body = self._body_text(ref)
        new_body = (
            f"{old_body.rstrip()}\n\n{text.strip()}"
            if old_body.strip()
            else text.strip()
        )
        shape = self._shape_for_edit(
            ref, new_body, old_body=old_body, new_title=new_title, meta_patch=meta_patch
        )
        if dry_mode is not None:
            preview_link_effects(self.store, ref.id, new_body, previous_text=old_body)
            start = old_body.count("\n") + 1
            end = new_body.count("\n") + 1
            header = render_dry_run_header(
                region_label=label,
                edited_spans=((start, end),),
                match_policy="append",
            )
            if dry_mode == "full":
                body = render_dry_run_full(
                    new_body, edited_spans=((start, end),), region_label=label
                )
            else:
                diff = format_unified_diff(old_body, new_body, file_label=label)
                body = diff.rstrip("\n") or "(no diff - pre and post are identical)"
            resp_body = "\n".join(
                [*header, "", body, "", self._dependants_preview(ref.id)]
            )
            return self._with_shape_advisory(
                Response(body=resp_body), shape, dry_run=True
            )
        misses = self._attribution_misses(new_body)
        deferred: list[int] = []
        derived_title: list[str] = []
        repointed: list[ChunkLinkRehome] = []
        final_shape: list[ShapeAudit | None] = []
        self._write_body(
            ref.id,
            new_body,
            new_title=new_title,
            meta_patch=meta_patch,
            expected_body=old_body,
            misses=misses,
            shape=shape,
            shape_out=final_shape,
            reason=reason,
            deferred_out=deferred,
            derived_title_out=derived_title,
            repointed_out=repointed,
        )
        ack = (
            f"appended to body of {self._sense()} id={ref.id} "
            f"({len(old_body.split())} → {len(new_body.split())} words). "
            "view='log' for the full diff."
        )
        ack += _rehome_ack(repointed[0] if repointed else None)
        if new_title is not None:
            ack += f" title now: {new_title!r}."
        elif derived_title:
            ack += f" title re-derived: {derived_title[0]!r}."
        lead = self._thread_lead_hint(
            ref.id, self._display_body(ref, old_body), new_body
        )
        if lead:
            ack += f"\n\nhint: {lead}"
        ack += f"\n\n{self._dependants_ack(ref.id)}"
        ack += render_next_section(link_hints(self, ref.id))
        return self._with_attribution_advisory(
            self._facts_note(Response(body=ack), deferred[0] if deferred else 0),
            misses,
            final_shape[0],
        )

    def _replace_dry_preview(
        self,
        ref: Ref,
        new_body: str,
        *,
        old_body: str,
        new_title: str | None,
        meta_patch: dict[str, Any],
        has_body: bool,
        dry_mode: str,
        shape: ShapeAudit | None,
    ) -> Response:
        """``mode='replace'`` / meta-patch ``dry_run`` preview (gr753021).

        A whole-body rewrite previews the same way an anchored edit does
        — the ``DRY RUN`` header, a unified diff (or the ``'full'``
        post-edit view), a ``(title would become …)`` note and the
        ``## Dependants`` block — while a metadata-only call (``title=`` /
        ``rule=`` / ``warrant=`` / ``meta=`` with no ``text=``) previews
        the patch itself, since there is no body diff to show. Nothing
        is written either way.
        """
        label = f"{self.kind} {ref.id}"
        if has_body:
            preview_link_effects(self.store, ref.id, new_body, previous_text=old_body)
            edited_spans = ((1, new_body.count("\n") + 1),)
            header = render_dry_run_header(
                region_label=label,
                edited_spans=edited_spans,
                match_policy="replace",
            )
            if dry_mode == "full":
                body = render_dry_run_full(
                    new_body, edited_spans=edited_spans, region_label=label
                )
            else:
                diff = format_unified_diff(old_body, new_body, file_label=label)
                body = diff.rstrip("\n") or "(no diff - pre and post are identical)"
            if new_title is not None:
                body += f"\n(title would become {new_title!r})"
            resp_body = "\n".join(
                [*header, "", body, "", self._dependants_preview(ref.id)]
            )
            return self._with_shape_advisory(
                Response(body=resp_body), shape, dry_run=True
            )
        changed = ", ".join(sorted(k for k in meta_patch if not k.startswith("_")))
        lines = [
            f"DRY RUN - would update {self._sense()} id={ref.id} "
            f"meta: {changed or '(none)'}"
        ]
        if new_title is not None:
            lines.append(f"(title would become {new_title!r})")
        resp_body = "\n".join(
            [*lines, "", self._dependants_preview(ref.id, body_write=False)]
        )
        return self._with_shape_advisory(Response(body=resp_body), shape, dry_run=True)

    def _edit_ops(
        self,
        *,
        ref_id: int,
        ops: Any,
        dry_mode: str | None,
        meta_patch: dict[str, Any],
        new_title: str | None = None,
        reason: str | None = None,
    ) -> Response:
        """``ops=[{find, text, ...}]`` — several anchored edits in one call.

        Each dict is one anchored edit with the single-op vocabulary —
        ``find``/``text``/``before``/``after``/``match``/``nth`` plus
        ``'op'`` for the op kind (``'find-replace'`` default, ``'insert'``
        with ``'where'``, ``'append'`` needing only ``text`` — the
        ``ops=[{'op': ...}]`` convention the structure kind already
        uses). Ops resolve in order, each against the previous op's
        result; the final buffer then lands through the single
        :meth:`_write_body` transaction (retried under
        :func:`retry_locked` like every body write). Any bad op refuses
        the whole call with ``ops[i]`` naming the failing index — nothing
        is written, so a batch can't leave a half-applied body.
        ``new_title`` retitles in the same transaction, the way an
        anchored edit's ``title=`` does (gr568375).
        """
        if not isinstance(ops, list) or not ops:
            raise BadInput(
                "ops= must be a non-empty list of op dicts",
                next=(
                    'create {"path": "memory/edit", "id": "<N>", "ops": [{"find": "old", "text": "new"}]}'
                ),
            )
        ref = self._resolve_live_ref(ref_id)
        label = f"{self.kind} {ref.id}"
        old_body = self._body_text(ref)
        new_body = old_body
        echo_title = self._body_echo_title(old_body, ref.title, ref.meta)
        exact_body = False
        spans: list[tuple[int, int]] = []
        for i, raw in enumerate(ops):
            if not isinstance(raw, dict):
                raise BadInput(
                    f"ops[{i}]: each op must be a dict, got {type(raw).__name__}",
                    next="ops=[{'find': 'exact text', 'text': 'replacement'}]",
                )
            unknown = sorted(str(k) for k in raw if k not in _OPS_KEYS)
            if unknown:
                raise BadInput(
                    f"ops[{i}]: unknown key(s) {unknown}; allowed: {sorted(_OPS_KEYS)}",
                    next="ops=[{'find': 'exact text', 'text': 'replacement'}]",
                )
            op_kind = raw.get("op", "find-replace")
            if op_kind not in _OPS_KINDS:
                raise BadInput(
                    f"ops[{i}]: unknown 'op' {op_kind!r}",
                    options=list(_OPS_KINDS),
                    next="drop 'op' (default 'find-replace') or set 'insert'/'append'",
                )
            try:
                if op_kind == "append":
                    new_body, span = self._op_append(raw, new_body)
                else:
                    new_body, span, projected = self._op_anchored(
                        raw,
                        new_body,
                        op_kind=op_kind,
                        label=label,
                        ref=ref,
                        echo_title=echo_title,
                    )
                    if projected:
                        exact_body = True
                        echo_title = ""
            except BadInput as exc:
                raise BadInput(
                    f"ops[{i}]: {exc.cause}", next=exc.next, options=exc.options
                ) from exc
            spans.extend(span)
        if not new_body.strip():
            raise BadInput(
                f"ops= would leave {label} with an empty body",
                next=(
                    f"{render_verb('delete', 'memory', id=ref.id)} to remove the "
                    "memory, or keep some body text"
                ),
            )
        shape = self._shape_for_edit(
            ref, new_body, old_body=old_body, new_title=new_title, meta_patch=meta_patch
        )
        if dry_mode is not None:
            preview_link_effects(self.store, ref.id, new_body, previous_text=old_body)
            header = render_dry_run_header(
                region_label=label,
                edited_spans=tuple(spans),
                match_policy=f"{len(ops)} ops",
            )
            if dry_mode == "full":
                body = render_dry_run_full(
                    new_body, edited_spans=tuple(spans), region_label=label
                )
            else:
                diff = format_unified_diff(old_body, new_body, file_label=label)
                body = diff.rstrip("\n") or "(no diff - pre and post are identical)"
            if new_title is not None:
                body += f"\n(title would become {new_title!r})"
            resp_body = "\n".join(
                [*header, "", body, "", self._dependants_preview(ref.id)]
            )
            return self._with_shape_advisory(
                Response(body=resp_body), shape, dry_run=True
            )
        misses = self._attribution_misses(new_body)
        deferred: list[int] = []
        derived_title: list[str] = []
        repointed: list[ChunkLinkRehome] = []
        final_shape: list[ShapeAudit | None] = []
        self._write_retried(
            ref.id,
            "body edit",
            lambda: self._write_body(
                ref.id,
                new_body,
                new_title=new_title,
                meta_patch=meta_patch,
                expected_body=old_body,
                exact_body=exact_body,
                misses=misses,
                shape=shape,
                shape_out=final_shape,
                reason=reason,
                deferred_out=deferred,
                derived_title_out=derived_title,
                repointed_out=repointed,
            ),
        )
        ack = (
            f"edited body of {self._sense()} id={ref.id} "
            f"({len(old_body.split())} → {len(new_body.split())} words, "
            f"{len(ops)} ops). view='log' for the full diff."
        )
        ack += _rehome_ack(repointed[0] if repointed else None)
        if new_title is not None:
            ack += f" title now: {new_title!r}."
            nudge = self._first_line_nudge(new_title)
            if nudge:
                ack += f"\n\nhint: {nudge}"
        elif derived_title:
            ack += f" title re-derived: {derived_title[0]!r}."
        lead = self._thread_lead_hint(
            ref.id, self._display_body(ref, old_body), new_body
        )
        if lead:
            ack += f"\n\nhint: {lead}"
        ack += f"\n\n{self._dependants_ack(ref.id)}"
        ack += render_next_section(link_hints(self, ref.id))
        return self._with_attribution_advisory(
            self._facts_note(Response(body=ack), deferred[0] if deferred else 0),
            misses,
            final_shape[0],
        )

    @staticmethod
    def _op_append(
        raw: dict[str, Any], buffer: str
    ) -> tuple[str, tuple[tuple[int, int], ...]]:
        """One ``'op': 'append'`` dict — tack ``text`` onto the body end."""
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            raise BadInput(
                "'op': 'append' requires 'text' (the text to tack on)",
                next='create {"path": "memory/edit", "id": "<N>", "ops": [{"op": "append", "text": "..."}]}',
            )
        text = mask_secrets(text)
        anchored = [
            k for k in ("find", "before", "after", "where", "nth") if raw.get(k)
        ] + (["match"] if raw.get("match") not in (None, "unique") else [])
        if anchored:
            raise BadInput(
                f"'op': 'append' takes no anchors ({'/'.join(anchored)} "
                "given) — it always writes at the end of the body",
                next=(
                    "drop the anchors, or use 'op': 'insert' with 'find' and "
                    "'where' to write at a position"
                ),
            )
        new_buffer = (
            f"{buffer.rstrip()}\n\n{text.strip()}" if buffer.strip() else text.strip()
        )
        span = ((buffer.count("\n") + 1, new_buffer.count("\n") + 1),)
        return new_buffer, span

    def _op_anchored(
        self,
        raw: dict[str, Any],
        buffer: str,
        *,
        op_kind: str,
        label: str,
        ref: Ref,
        echo_title: str,
    ) -> tuple[str, tuple[tuple[int, int], ...], bool]:
        """Resolve one ``'find-replace'``/``'insert'`` dict against the current body."""
        find = raw.get("find")
        if not isinstance(find, str) or not find:
            raise BadInput(
                f"'op': {op_kind!r} requires 'find' (the exact text to locate)",
                next=(
                    'create {"path": "memory/edit", "id": "<N>", "ops": [{"op": "find-replace", "find": "old text", "text": "new text"}]}'
                ),
            )
        text = raw.get("text")
        if not isinstance(text, str):
            raise BadInput(
                f"'op': {op_kind!r} requires 'text' — pass 'text': '' to "
                "delete the matched span",
                next=(
                    'create {"path": "memory/edit", "id": "<N>", "ops": [{"op": "find-replace", "find": "old text", "text": "new text"}]}'
                ),
            )
        before = raw.get("before", "")
        after = raw.get("after", "")
        where = raw.get("where")
        match = raw.get("match", "unique")
        nth = raw.get("nth")
        for key, val in (
            ("before", before),
            ("after", after),
            ("where", where),
            ("match", match),
        ):
            if val is not None and not isinstance(val, str):
                raise BadInput(
                    f"'{key}' must be a string",
                    next=f"pass '{key}' as a string, or leave it out",
                )
        if nth is not None and not isinstance(nth, int):
            raise BadInput(
                "'nth' must be an int",
                next="pass 'nth' as an int with 'match': 'nth', or leave it out",
            )
        # find/before/after are locators, like the single-op path's — they
        # address already-stored text and never land in the body, so
        # masking them would only break a legitimate anchor (gr688478).
        op = EditOp(
            op="edit" if op_kind == "find-replace" else "insert",
            find=find,
            text=mask_secrets(text),
            before=cast(str, before),
            after=cast(str, after),
            where=cast("Any", where),
            match=cast("Any", match or "unique"),
            nth=nth,
            region_label=label,
        )
        result, exact_body = self._apply_body_edit(
            ref, buffer, op, echo_title=echo_title
        )
        return result.new_buffer, result.edited_spans, exact_body

    # ── tag: refuse author add/remove of the system-set STALE: axis ──

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """Add/remove tags — same as the base, except ``STALE:`` is refused.

        ``STALE:retracted-premise`` is a system-set,
        derived flag: the retraction-ripple hook recomputes and
        sets/clears it on every retraction-edge add or remove. An author
        `tag(add=['STALE:...'])` or `tag(remove=['STALE:...'])` would fight
        that recompute (the next ripple silently overwrites it anyway), so
        reject at the write boundary with a pointer at the real mechanism —
        mirrors how ``SRC:`` / ``CACHE:`` / ``DENSITY:`` are system-only
        elsewhere in the corpus.
        """
        _refuse_system_dream(add, verb="tag")
        _refuse_system_stale([*(add or []), *(remove or [])], verb="tag")
        if not isinstance(id, list) and any(
            isinstance(t, str)
            and t.strip().removeprefix("OPEN:").lower().startswith("section:")
            for t in add or []
        ):
            # A batch reaches here once per id (``_tag_batch``).
            ref_id = self._coerce_id(id)
            refuse_unregistered_sections(
                self.store, add, space=space_tag_of(self.store, ref_id)
            )
        return super().tag(id=id, add=add, remove=remove, **_kw)

    # ── read: title header + body chunk ─────────────────────────────

    @staticmethod
    def _stored_body(store: Store, ref: Ref) -> str:
        """The stored body bytes every read projects — the first
        ``memory_body`` chunk. The note eye fingerprints this same chunk
        for the ``_memory_body_display`` stamp (gr715698): joined ord≥0
        text can carry a second body chunk or a ``tag_overflow`` and miss
        it. Reads the ``memory_body`` rows alone, not the ref's whole
        chunk list; ``ord >= 0`` keeps the ``list_chunks_for_ref`` meaning
        (the by-kind read also returns the off-body ord<0 band)."""
        for block in store.chunks.list_chunks_for_ref_by_kind(ref.id, _BODY_KIND):
            if block.ord >= 0:
                return block.text
        return ref.title or ""

    def _body_text(self, ref: Ref) -> str:
        """The memory's body prose from its ``memory_body`` chunk.

        Falls back to ``refs.title`` for any pre-0050 row that never got a
        body chunk (defensive — the migration backfilled every live memory).
        """
        return self._stored_body(self.store, ref)

    @staticmethod
    def _body_display_policy(body: str, echo_title: str) -> dict[str, str]:
        return {
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "echo_title": echo_title,
        }

    @staticmethod
    def _body_echo_title(
        body: str,
        title: str,
        meta: dict[str, Any],
    ) -> str:
        """Use a matching display stamp, otherwise today's title-echo rule.

        The fingerprint keeps an external body replacement from inheriting
        an obsolete decision. Only the supplied body, title and metadata
        participate; reads neither query history nor repair stored data.
        """
        policy = meta.get("_memory_body_display")
        if (
            isinstance(policy, dict)
            and policy.get("sha256")
            == MemoryHandler._body_display_policy(body, "")["sha256"]
            and isinstance(policy.get("echo_title"), str)
        ):
            return str(policy["echo_title"])

        return title

    @staticmethod
    def _display_body(ref: Ref, raw_body: str) -> str:
        """The body as every read renders it: the raw chunk minus its
        stamped legacy title echo. The note eye shares this projection
        (gr715698 — its raw-chunk render kept the hidden lead visible)."""
        echo_title = MemoryHandler._body_echo_title(
            raw_body, ref.title or "", ref.meta or {}
        )
        return MemoryHandler._strip_title_echo(raw_body, echo_title)

    def _apply_body_edit(
        self,
        ref: Ref,
        buffer: str,
        op: EditOp,
        *,
        echo_title: str | None = None,
    ) -> tuple[EditResult, bool]:
        """Resolve prose only; a complete visible-body match replaces its echo.

        Explicit legacy title anchors still address the raw chunk. A writer
        matching the complete displayed body instead replaces the whole
        authored body, so its invisible prefix cannot survive the rewrite.
        A delete is not a rewrite: it stays on the raw buffer.
        Generated headers and entity footers never enter either buffer.

        A literal miss retries folded (gr688478): the agent retyped a span
        it saw and drifted on whitespace, quotes, dashes or ligatures —
        ``relaxed_candidates`` maps the folded hit back to raw offsets, so
        the splice still lands real bytes under the same match policy.
        """
        if echo_title is None:
            echo_title = self._body_echo_title(buffer, ref.title or "", ref.meta or {})
        visible = self._strip_title_echo(buffer, echo_title)
        whole_visible = (
            op.op == "edit"
            and bool(op.text)
            and bool(visible)
            and op.match == "unique"
            and op.nth is None
            and not op.before
            and not op.after
        )
        exact_body = whole_visible and op.find == visible
        basis = visible if exact_body else buffer
        candidates = find_candidates(basis, op)
        if not candidates:
            exact_body = whole_visible and fold_anchor(op.find) == fold_anchor(visible)
            basis = visible if exact_body else buffer
            candidates = relaxed_candidates(basis, op)
        if not candidates:
            raise self._anchor_miss(ref, buffer, op)
        chosen = select_candidates(candidates, op, buffer=basis)
        return splice_edit(basis, op, chosen, n_matches=len(candidates)), exact_body

    def _anchor_miss(self, ref: Ref, buffer: str, op: EditOp) -> BadInput:
        """The 'anchor not found' BadInput, with a diagnosis when one shows.

        The read the agent copied from renders more than the body — the
        ``# memory N:`` header, a ``tags:`` line, the referenced-entities
        courtesy footer — none of it editable through the body anchor.
        Name the likely culprit and list the nearest real body lines the
        way the file kinds' not-found error does.
        """
        notes: list[str] = []
        if "…" in op.find or "..." in op.find:
            notes.append(
                "find= carries an ellipsis — anchors need the complete "
                "stored span, not a copy cut by a truncated view"
            )
        title = (ref.title or "").strip()
        if title and title in op.find and title not in buffer:
            notes.append(
                "find= matches the title — it lives in the generated "
                "'# memory N:' header, not the body"
            )
        if "# memory" in op.find or "referenced entities" in op.find:
            notes.append(
                "the '# memory N:' header and referenced-entities footer "
                "are rendered on read, not stored in the body"
            )
        nearest = _nearest_lines(buffer, op.find, base_line=1)
        if nearest:
            notes.append("nearest body lines:")
            notes.extend(
                "  "
                + (
                    f"L{ln}  "
                    + (txt if len(txt) <= 80 else txt[:77].rstrip() + "…")
                    + f"  ({ratio:.0%} similar)"
                )
                for ln, txt, ratio in nearest
            )
        title_next = (
            " or pass title= to retitle"
            if title and title in op.find and title not in buffer
            else ""
        )
        cause = f"anchor not found in memory {ref.id} body"
        if notes:
            cause += "\n" + "\n".join(notes)
        return BadInput(
            cause,
            next=(
                f"{render_verb('get', 'memory', id=f'me{ref.id}~body')}, then retry "
                f"with an anchor from the body prose{title_next}"
            ),
        )

    def _hit_text(self, ref: Ref, block: Any) -> str:
        """Search-hit text: the body prose, even when the best-ranked chunk
        was the title+hook header card (so a card hit still shows a snippet)."""
        if getattr(block, "chunk_kind", None) == "card_combined":
            return self._body_text(ref)
        return str(block.text or "")

    @staticmethod
    def _strip_title_echo(body: str, title: str) -> str:
        """Drop a leading line identified as a legacy title echo.

        ``_derive_title`` copies the first non-empty body line into the
        title, so digest-style bodies (``# Heading`` opener) and
        single-line memories would otherwise print the same text twice —
        once in the ``# memory <id>: <title>`` header, once as the body's
        first line (gr504805). The caller supplies the stable echo title
        from matching metadata or the current header. An empty echo title
        preserves explicitly rewritten prose, even when it repeats the
        header. Stored chunks are untouched; this is display-only.
        """
        if not title:
            return body
        lines = body.split("\n")
        first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
        if first is None or lines[first].strip() != title.strip():
            return body
        rest = lines[first + 1 :]
        if rest and not rest[0].strip():
            rest = rest[1:]
        return "\n".join(rest)

    def _render_one(self, ref: Ref, tags: list[Tag]) -> str:
        """Single-ref view: ``# memory <id>: <title>`` + body + tag line."""
        from precis.utils.entity_courtesy import (
            courtesy_lines,
            entity_handles,
            safe_entity_states,
        )
        from precis.utils.eye_render import _NEIGHBOR_GROUP_CAP

        title = record_frame.neutralize(ref.title or "")
        header = f"# {self._sense()} {ref.id}"
        if title:
            header += f": {title}"
        out = [header]
        raw_body = self._body_text(ref)
        body = self._display_body(ref, raw_body)
        if body:
            # <body> fence: the author's stored text, apart from the
            # courtesy/meta/tag system lines (gr739333).
            out += ["", record_frame.fence_body(body)]
        handles = entity_handles(raw_body)
        courtesy = courtesy_lines(
            handles, safe_entity_states(self.store, handles), cap=_NEIGHBOR_GROUP_CAP
        )
        if courtesy:
            out += ["", courtesy]
        # meta.rule / meta.warrant — a kind:inference memory's
        # reasoning-step label + free-text justification, rendered right
        # after the body so a proof-tree reader sees the operator + the
        # "why" without a separate call.
        meta = ref.meta or {}
        rule = meta.get("rule")
        warrant = meta.get("warrant")
        if rule or warrant:
            out.append("")
            if rule:
                out.append(f"rule: {rule}")
            if warrant:
                out.append(f"warrant: {warrant}")
        if tags:
            out.append("")
            out.append("tags: " + " ".join(str(t) for t in tags))
            if any(str(t) == str(_AUDIT_UNGROUNDED) for t in tags):
                out.append(
                    f"{_AUDIT_UNGROUNDED}: a number next to a citation is not "
                    "in the cited text; check it before trusting it"
                )
        return "\n".join(out)

    def _render_one_footer(self, ref: Ref, tags: list[Tag]) -> str:
        expiry = _expiry_line(self.store, ref, tags)
        return f"\n\n{expiry}" if expiry else ""

    def _render_hits_table(
        self, refs: list[Ref], *, row_tag_prefixes: tuple[str, ...] | None = None
    ) -> str:
        """List view: ``refs.title`` is now a real title, so show it verbatim
        as the summary and count the body words hidden behind the id.

        Body-word counts come from one batched query over the ``memory_body``
        chunks (no N+1) rather than the base class's first-line split. An
        ``exp`` column marks each hit's shared-rule expiry — the date, or
        ``EXPIRED`` when past (gr676320) — and appears only when at least
        one hit carries one.
        """

        from precis import word_handle_session
        from precis.format import render_agent_table
        from precis.handle_words import to_words2
        from precis.utils import handle_registry
        from precis.utils.memory_threads import effective_expiry

        if not refs:
            return ""
        ref_ids = [r.id for r in refs]
        link_counts = self.store.count_links_for_refs(ref_ids)
        body_words = self.store.chunks.chunk_word_counts(ref_ids, chunk_kind=_BODY_KIND)
        sizes = self.store.chunks.body_byte_counts(ref_ids)
        now = datetime.now(UTC)
        words_on = word_handle_session.enabled()
        with self.store.pool.connection() as conn:
            expiry_tag_rows = conn.execute(
                "SELECT rt.ref_id, t.namespace, t.value "
                "FROM ref_tags rt JOIN tags t USING (tag_id) "
                "WHERE rt.ref_id = ANY(%s) AND (t.namespace = 'DREAM' OR "
                "(t.namespace = 'OPEN' AND starts_with(t.value, 'section:')))",
                (ref_ids,),
            ).fetchall()
        sections_by_ref: dict[int, set[str]] = {}
        dream_ids: set[int] = set()
        for rid, namespace, value in expiry_tag_rows:
            if namespace == "DREAM":
                dream_ids.add(int(rid))
            else:
                sections_by_ref.setdefault(int(rid), set()).add(
                    value.removeprefix("section:")
                )
        exp_cells: dict[int, str] = {}
        for r in refs:
            if r.id in dream_ids:
                continue
            expires, _src = effective_expiry(
                r.title or "",
                frozenset(sections_by_ref.get(r.id, set())),
                r.meta or {},
                r.updated_at,
            )
            if expires is not None:
                exp_cells[r.id] = (
                    "EXPIRED" if expires <= now else expires.strftime("%Y-%m-%d")
                )
        rows: list[dict[str, str]] = []
        for r in refs:
            age_days = max(0, (now - r.updated_at).days)
            rows.append(
                {
                    "kind": self.kind,
                    "id": handle_registry.try_format(self.kind, r.id) or str(r.id),
                    **({"word": to_words2(r.id)} if words_on else {}),
                    "summary": r.title or "",
                    "body_words": str(body_words.get(r.id, 0)),
                    "links": str(link_counts.get(r.id, 0)),
                    "age": str(age_days),
                    "size [kB] (default 1kB)": row_size_cell(sizes.get(r.id, 0)),
                }
            )
        schema = [
            "kind",
            "id",
            *(["word"] if words_on else []),
            "summary",
            "body_words",
            "links",
            "age",
            "size [kB] (default 1kB)",
        ]
        if exp_cells:
            for row, r in zip(rows, refs, strict=True):
                row["exp"] = exp_cells.get(r.id, "")
            schema.insert(len(schema) - 1, "exp")
        return render_agent_table(rows, schema=schema)

    # ── search: body-chunk search + cross-kind hits come from the base
    # (NumericRefHandler._search_body_chunks / _body_search_hits) via the
    # search_body_chunks opt-in above. ``view='index'`` is the one addition:
    # the hit *is* the session-start index bullet. ──────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        tags: list[str] | None = None,
        page_size: int = 10,
        page: int = 1,
        mode: str | None = None,
        view: str | None = None,
        group_by: str | list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        scope: str | None = None,
        # The dispatcher resolves under=/depth= into include_ref_ids and
        # re-hands the caller's spelling to kinds that declare it — the
        # index listing re-renders it in its next-page hint (gr538490).
        under: str | int | None = None,
        depth: int | str | None = None,
        status: str | None = None,
        sort: str | None = None,
        space: str | None = None,
        min_chars: int | None = None,
        min_reads: int | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        detector: str | None = None,
        members: bool | str | None = None,
        include_speculative: bool | None = None,
        **kw: Any,
    ) -> Response:
        """Memory search. An unscoped query whose hits cluster in one hub or
        ``section:<type>`` gets a one-line narrowing hint appended
        (:func:`~precis.utils.memory_hubs.narrowing_hints`; ``under=`` itself
        is the dispatcher's generic part-of scope). The parameters are spelled
        out because dispatch routes by this signature: it follows cooperative
        superclass forwarding, not the private ``_search_inner`` helper.

        ``args={'id_min': N, 'id_max': M}`` sets inclusive ref ID bounds.
        Either bound can be omitted. For ranges beyond the ranked search
        limit, omit ``q`` and page through ``view='index'``.

        ``view='rulings'`` lists the nodes tagged ``ruling`` grouped by
        status (:func:`~precis.utils.memory_rulings.render_rulings`);
        ``status=`` (``args={'status': '*'}``) widens it past in-force. The
        default and ``view='index'`` renders leave absorbed, archived and
        retired rulings out of recall.

        ``view='smells'`` rolls garden proposals up by detector and type;
        ``args={'detector': '<name>', 'members': True}`` keeps one detector
        and lists the handles behind each row
        (:func:`~precis.handlers._memory_smells.render_smell_rollup`).

        A domain-bound connection defaults to the domain's ``SPACE:``
        set when ``tags=`` names no ``SPACE:`` axis (gr572723); a
        caller-supplied ``SPACE:`` tag wins, and the footer names the
        door when the default dropped hits.

        Explicit lexical, verbatim and literal handle lookups include
        speculative memories by default so reference sweeps can find
        every live mention (gr828470). ``args={'include_speculative': …}``
        overrides that default or lifts the fence for prose recall."""
        q_is_handle = isinstance(q, str) and handle_registry.is_well_formed(q.strip())
        if include_speculative is None:
            include_speculative = q_is_handle and (mode or "").strip().lower() in {
                "lexical",
                "verbatim",
                "literal",
            }
        if group_by is not None and view != "count":
            raise BadInput(
                "group_by= only applies to view='count'",
                next='search {"t": "memory", "view": "count", "group_by": "tag:SPACE"}',
            )
        if (detector is not None or members is not None) and view != "smells":
            raise BadInput(
                "detector=/members= require view='smells'",
                next=(
                    'search {"t": "memory", "view": "smells", "under": "me<hub>", "detector": "<detector>", "members": true}'
                ),
            )
        id_lo, id_hi = _parse_id_range(id_min, id_max, kind=self.kind)
        # Ordinary search and counts take bounds directly. The ranked index
        # and specialized views share the include-ID filter with subtree scope.
        if (
            view not in (None, "count")
            and (view != "index" or (fold_match_all_q(q) or "").strip())
            and (id_lo is not None or id_hi is not None)
        ):
            include_ref_ids = self._include_ids_in_range(
                include_ref_ids, id_lo=id_lo, id_hi=id_hi
            )
        domain = self._domain_space_default(tags, space)
        caller_tags = list(tags or [])
        caller_include = include_ref_ids
        if domain is not None and domain.spaces:
            if len(domain.spaces) == 1:
                tags = [*caller_tags, f"SPACE:{next(iter(domain.spaces))}"]
            else:
                space_ids = self._memory_ids_in_spaces(domain.spaces)
                include_ref_ids = (
                    sorted(space_ids & set(caller_include))
                    if caller_include is not None
                    else sorted(space_ids)
                )
        if view == "reads":
            from precis.handlers._memory_reads import count_reads, render_reads

            unapplied = {
                "q": fold_match_all_q(q),
                "mode": mode,
                "scope": scope,
                "status": status,
                **kw,
            }
            rejected = [
                name
                for name, value in unapplied.items()
                if value is not None
                and value != ""
                and not (name == "q" and isinstance(value, str) and not value.strip())
            ]
            if rejected:
                raise BadInput(
                    f"{', '.join(rejected)}= is not applied by view='reads'",
                    next='search {"t": "memory", "view": "reads", "space": "repo-dev"}',
                )
            return self._domain_space_footer(
                render_reads(
                    self.store,
                    sort=sort,
                    space=space,
                    min_chars=min_chars,
                    min_reads=min_reads,
                    page=page,
                    page_size=page_size,
                    tags=tags,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                ),
                domain=domain,
                q=None,
                exclude_ref_ids=exclude_ref_ids,
                before=(caller_tags, caller_include),
                after=(tags, include_ref_ids),
                count=lambda scope_tags, scope_ids: count_reads(
                    self.store,
                    space=space,
                    min_chars=min_chars,
                    min_reads=min_reads,
                    tags=scope_tags,
                    include_ref_ids=scope_ids,
                    exclude_ref_ids=exclude_ref_ids,
                ),
            )
        if any(value is not None for value in (space, min_chars, min_reads)):
            raise BadInput(
                "space=/min_chars=/min_reads= require view='reads'",
                next='search {"t": "memory", "view": "reads"}',
            )
        if sort is not None:
            kw["sort"] = sort
        if view == "smells":
            return self._domain_space_footer(
                render_smell_rollup(
                    self.store,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    tags=tags,
                    under=under,
                    q=q,
                    page=page,
                    mode=mode,
                    scope=scope,
                    status=status,
                    detector=detector,
                    members=members,
                ),
                domain=domain,
                q=None,
                exclude_ref_ids=exclude_ref_ids,
                before=(caller_tags, caller_include),
                after=(tags, include_ref_ids),
                count=lambda scope_tags, scope_ids: count_smell_nodes(
                    self.store,
                    include_ref_ids=scope_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    tags=scope_tags,
                    detector=detector,
                ),
            )
        if view == "shape":
            # gr570722: the reviewer's computed smells over a scope —
            # the read-side twin of view='smells' (the proposal ledger).
            from precis.handlers._memory_environment import (
                count_shape_nodes,
                render_shape,
            )

            return self._domain_space_footer(
                render_shape(
                    self.store,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    tags=tags,
                    under=under,
                    q=q,
                    page=page,
                    mode=mode,
                    scope=scope,
                    status=status,
                    sort=sort,
                ),
                domain=domain,
                q=None,
                exclude_ref_ids=exclude_ref_ids,
                before=(caller_tags, caller_include),
                after=(tags, include_ref_ids),
                count=lambda scope_tags, scope_ids: count_shape_nodes(
                    self.store,
                    include_ref_ids=scope_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    tags=scope_tags,
                ),
            )
        if view == "rulings":
            return self._domain_space_footer(
                self._rulings_view(
                    q=q,
                    tags=tags,
                    page=page,
                    mode=mode,
                    scope=scope,
                    status=status,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                ),
                domain=domain,
                q=None,
                exclude_ref_ids=exclude_ref_ids,
                before=(caller_tags, caller_include),
                after=(tags, include_ref_ids),
                count=lambda scope_tags, scope_ids: count_rulings(
                    self.store,
                    status=status,
                    tags=scope_tags,
                    include_ref_ids=scope_ids,
                    exclude_ref_ids=exclude_ref_ids,
                ),
            )
        if view == "toc":
            # gr631890: the tag's forest — matched nodes whose own
            # part-of parents are unmatched (``spec:*``-shape entries
            # prefix-match inside the view; the exact filter can't
            # spell them). A listing, so mode/scope/status/sort don't
            # apply; ``q=`` filters the roots (gr702042 — agents kept
            # passing it and meeting a BadInput). ``under=`` arrives
            # resolved into include_ref_ids.
            from precis.handlers._memory_toc import count_tag_toc, render_tag_toc

            folded_q = fold_match_all_q(q)
            rejected = [
                name
                for name, val in (
                    ("mode", mode),
                    ("scope", scope),
                    ("status", status),
                    ("sort", sort),
                )
                if val not in (None, "")
            ]
            if rejected:
                raise BadInput(
                    f"{', '.join(rejected)}= is not applied by view='toc'",
                    next='search {"t": "memory", "tags": ["spec:*"], "view": "toc"}',
                )
            return self._domain_space_footer(
                render_tag_toc(
                    self.store,
                    tags=tags,
                    q=folded_q,
                    page=page,
                    page_size=page_size,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    under=under,
                    depth=depth,
                ),
                domain=domain,
                q=None,
                exclude_ref_ids=exclude_ref_ids,
                before=(caller_tags, caller_include),
                after=(tags, include_ref_ids),
                count=lambda scope_tags, scope_ids: count_tag_toc(
                    self.store,
                    tags=scope_tags,
                    q=folded_q,
                    include_ref_ids=scope_ids,
                    exclude_ref_ids=exclude_ref_ids,
                ),
            )
        if status is not None:
            kw["status"] = status
        semantic_exclude_ref_ids = None
        if view in (None, "index") and (out_of_force := hidden_ids(self.store)):
            # Retirement sweeps need text mentions in out-of-force rulings.
            # Keep those rulings out of the embedding candidate pool.
            if q_is_handle and (mode or "").strip().lower() != "semantic":
                semantic_exclude_ref_ids = out_of_force
            else:
                exclude_ref_ids = sorted({*(exclude_ref_ids or ()), *out_of_force})
        created_after = created_before = None
        if (
            domain is not None
            and view in (None, "count")
            and not (fold_match_all_q(q) or "").strip()
            and not kw.get("link")
        ):
            # Resolve relative bounds once so the listing and footer use
            # the same instants.
            created_after = _parse_window_bound(kw.get("since"), "since")
            created_before = _parse_window_bound(kw.get("until"), "until")
            if created_after is not None:
                kw["since"] = created_after
            if created_before is not None:
                kw["until"] = created_before
        resp = self._search_inner(
            q=q,
            tags=tags,
            page_size=page_size,
            page=page,
            mode=mode,
            view=view,
            group_by=group_by,
            exclude_ref_ids=exclude_ref_ids,
            semantic_exclude_ref_ids=semantic_exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            scope=scope,
            under=under,
            depth=depth,
            id_min=id_lo,
            id_max=id_hi,
            include_speculative=include_speculative,
            **kw,
        )
        if (
            view in (None, "index")
            and resp.result_count
            and any(str(t).startswith("AUDIT:") for t in caller_tags)
        ):
            # The queue listing names the re-audit door (gr688899): a
            # flag that went stale without a body write clears through
            # edit(mode='audit'), one node at a time — no prose rewrite.
            example = f"me{resp.result_ids[0]}" if resp.result_ids else "<a hit above>"
            resp = replace(
                resp,
                body=resp.body.rstrip()
                + render_next_section(
                    [
                        (
                            render_verb("edit", "memory", id=example, mode="audit"),
                            "re-run every AUDIT detector on one memory",
                        )
                    ]
                ),
            )
        if q and q.strip():
            try:
                ids = [
                    int(m)
                    for m in re.findall(r"(?:^## memory |\bme)(\d+)\b", resp.body, re.M)
                ]
                hints = narrowing_hints(self.store, ids, q)
            except Exception:
                hints = []
            if hints:
                resp = replace(
                    resp, body=resp.body.rstrip() + "\n\n" + "\n".join(hints)
                )
        return self._domain_space_footer(
            resp,
            domain=domain,
            q=q,
            exclude_ref_ids=exclude_ref_ids,
            before=(caller_tags, caller_include),
            after=(tags, include_ref_ids),
            id_min=id_lo,
            id_max=id_hi,
            created_after=created_after,
            created_before=created_before,
            include_speculative=include_speculative,
        )

    def _domain_space_default(
        self, tags: list[str] | None, space: str | None
    ) -> Any | None:
        """The connection's :class:`~precis.runtime.scope.Domain` when a
        default ``SPACE:`` filter applies, else ``None`` (gr572723 C4).

        ``None`` when the connection's domain leaves the ``spaces`` axis
        open (``'all'``), when the caller already named ``SPACE:`` in
        ``tags=`` — a caller-supplied ``SPACE:`` tag wins, either
        polarity — or when the reads view's ``space=`` named one.

        The ``tags=`` scan reads the *stored* form of each entry: a
        bare flag that parses to a ``SPACE:`` value on this kind
        (``personal`` → ``SPACE:personal``, gr802627) engages the axis
        exactly like the spelled-out form — without it the domain's
        ``SPACE:`` filter would AND on top of the canonicalised tag
        and demand both spaces at once.
        """
        from precis.runtime.scope import current_domain

        domain = current_domain()
        if domain.spaces is None or space is not None:
            return None
        for t in tags or []:
            body = str(t).strip()
            if body.startswith("!"):
                body = body[1:].lstrip()
            if _stored_tag_form(body).startswith("SPACE:"):
                return None
        return domain

    def _memory_ids_in_spaces(self, spaces: frozenset[str]) -> set[int]:
        """Live ref_ids carrying a ``SPACE:`` value in ``spaces`` — the
        axis is a partition, so membership is the OR a tag-AND filter
        cannot spell for a multi-space domain."""
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT rt.ref_id FROM ref_tags rt"
                " JOIN tags t ON t.tag_id = rt.tag_id"
                " JOIN refs r ON r.ref_id = rt.ref_id"
                " WHERE r.kind = %s AND r.retired_at IS NULL"
                " AND t.namespace = 'SPACE' AND t.value = ANY(%s)"
                " AND (rt.expires_at IS NULL OR rt.expires_at > now())",
                (self.kind, sorted(spaces)),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _domain_space_footer(
        self,
        resp: Response,
        *,
        domain: Any | None,
        q: str | None,
        exclude_ref_ids: list[int] | None,
        before: tuple[list[str] | None, list[int] | None],
        after: tuple[list[str] | None, list[int] | None],
        count: Callable[[list[str] | None, list[int] | None], int] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        include_speculative: bool = False,
    ) -> Response:
        """Append the gr572723 footer: name the door when the domain's
        default ``SPACE:`` filter dropped hits. ``before``/``after`` are
        the ``(tags, include_ref_ids)`` scope without and with the
        default. ``count`` sizes the view's corpus under one scope —
        each specialized view passes a counter carrying its own
        predicates (reads' min_chars/min_reads, rulings' implied ruling
        tag + status, smells' proposal-backed nodes) so a hit the view
        never had is never reported hidden. Fail-soft — a counting
        error never breaks the search."""
        if domain is None or not domain.spaces:
            return resp
        before_tags, before_ids = before
        after_tags, after_ids = after
        try:
            if count is not None:
                total = count(before_tags, before_ids)
                kept = count(after_tags, after_ids)
            elif (folded := fold_match_all_q(q)) and folded.strip():
                if id_min is not None or id_max is not None:
                    before_ids = self._include_ids_in_range(
                        before_ids, id_lo=id_min, id_hi=id_max
                    )
                    after_ids = self._include_ids_in_range(
                        after_ids, id_lo=id_min, id_hi=id_max
                    )
                total = self.store.chunks.count_chunks_lexical(
                    q=folded,
                    kind=self.kind,
                    tags=Tag.normalize_filter(before_tags, kind=self.kind),
                    include_ref_ids=before_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    distinct_refs=True,
                    include_speculative=include_speculative,
                )
                kept = self.store.chunks.count_chunks_lexical(
                    q=folded,
                    kind=self.kind,
                    tags=Tag.normalize_filter(after_tags, kind=self.kind),
                    include_ref_ids=after_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    distinct_refs=True,
                    include_speculative=include_speculative,
                )
            else:
                total = self.store.count_refs(
                    kind=self.kind,
                    tags=Tag.normalize_filter(before_tags, kind=self.kind),
                    id_min=id_min,
                    id_max=id_max,
                    created_after=created_after,
                    created_before=created_before,
                    include_ref_ids=before_ids,
                    exclude_ref_ids=exclude_ref_ids,
                )
                kept = self.store.count_refs(
                    kind=self.kind,
                    tags=Tag.normalize_filter(after_tags, kind=self.kind),
                    id_min=id_min,
                    id_max=id_max,
                    created_after=created_after,
                    created_before=created_before,
                    include_ref_ids=after_ids,
                    exclude_ref_ids=exclude_ref_ids,
                )
        except Exception:
            log.debug("domain space footer skipped", exc_info=True)
            return resp
        dropped = total - kept
        if dropped <= 0:
            return resp
        space_list = ", ".join(f"SPACE:{s}" for s in sorted(domain.spaces))
        return replace(
            resp,
            body=(
                resp.body.rstrip()
                + f"\n── domain={domain.name}: {dropped} {self._sense()} "
                f"entr{'y' if dropped == 1 else 'ies'} outside {space_list} "
                "hidden — the door: name a space (a caller SPACE: tag "
                "wins), e.g. tags=['SPACE:research'] ──"
            ),
        )

    def _rulings_view(
        self,
        *,
        q: str | None,
        tags: list[str] | None,
        page: int,
        mode: str | None,
        scope: str | None,
        status: str | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
    ) -> Response:
        """``search(view='rulings')``: refuse what it cannot apply (rule 6),
        then render. The ``ruling`` tag is implied; extra ``tags=`` narrow."""
        q = fold_match_all_q(q)
        unapplied = [
            name
            for name, val in (("q", q), ("mode", mode), ("scope", scope))
            if val not in (None, "")
        ]
        if unapplied or page != 1:
            raise BadInput(
                f"{'/'.join(unapplied or ['page'])}= is not applied by "
                "view='rulings' — it lists every matching ruling in one page",
                next=(
                    'search {"t": "memory", "tags": ["ruling"], "view": "rulings"} · '
                    "all statuses: args={'status': '*'} · find one by text: "
                    'search {"t": "memory", "q": "<words>", "tags": ["ruling"]}'
                ),
            )
        body, ruling_ids = render_rulings(
            self.store,
            status=status,
            tags=tags,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
        )
        return Response(body=body, result_count=len(ruling_ids), result_ids=ruling_ids)

    def _search_inner(
        self,
        *,
        q: str | None = None,
        tags: list[str] | None = None,
        page_size: int = 10,
        page: int = 1,
        mode: str | None = None,
        view: str | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        scope: str | None = None,
        under: str | int | None = None,
        depth: int | str | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        include_speculative: bool = False,
        **_kw: Any,
    ) -> Response:
        """Body-chunk search; ``view='index'`` renders hits as index bullets.

        ``scope=`` picks where ``q`` matches: ``'title'`` = only the header
        card (title + hook), ``'body'`` = only the body prose, omitted =
        both. Dispatch also accepts a memory handle (``scope='me<id>'``)
        as an alias for ``under=`` to search that memory's subtree.
        Other values are refused.

        ``view='index'`` returns one ``- <Title> (me<id>[, <filename>]) —
        <hook>`` line per best-ranked memory (the session-start index shape;
        ``<filename>`` is ``meta.file_mirror.filename`` when mirrored,
        ``<hook>`` is ``meta.hook`` else the body's first line). Ranked by
        :meth:`_rerank_fused`, so the page can carry one admitted gotcha
        past ``page_size``. Any other ``view`` is refused; ``None`` is the
        unchanged default render.

        Without ``q`` the index listing is a bounded enumeration, not a
        ranked set — ``args={'page': N}`` walks it, each page bounded by
        ``page_size`` rows AND the result cap, with a ``next:`` line
        naming the following page (gr538490). Ranked searches still do
        not paginate.
        """
        # ``q='*'`` is the match-all spelling (gr538071) — fold before
        # the index view's tag-filtered listing path runs; the
        # count/default path normalizes the same way inside
        # super().search.
        q = fold_match_all_q(q)
        chunk_scope = scope.strip().lower() if isinstance(scope, str) else None
        if chunk_scope == "":
            chunk_scope = None
        if chunk_scope not in (None, "title", "body"):
            raise BadInput(
                f'unknown scope {scope!r} for search {{"t": "memory"}}',
                options=["title", "body", "a memory handle (alias of under=)"],
                next='search {"t": "memory", "q": "<words>", "scope": "title"}',
            )
        if view is None or view == "count":
            return super().search(
                q=q,
                tags=tags,
                page_size=page_size,
                page=page,
                mode=mode,
                view=view,
                exclude_ref_ids=exclude_ref_ids,
                semantic_exclude_ref_ids=semantic_exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                chunk_scope=chunk_scope,
                id_min=id_min,
                id_max=id_max,
                include_speculative=include_speculative,
                **_kw,
            )
        if view != "index":
            raise BadInput(
                f'unknown view {view!r} for search {{"t": "memory"}}',
                options=[
                    "index",
                    "count",
                    "reads",
                    "rulings",
                    "shape",
                    "smells",
                    "toc",
                ],
                next=(
                    'search {"t": "memory", "q": "<task>", "tags": ["SPACE:repo-dev"], "view": "index"}'
                ),
            )
        if not (q and q.strip()):
            if under is not None and include_ref_ids is None:
                # under= arrives here resolved (the dispatcher re-hands
                # the spelling for hint echo); a bare under with no
                # include set means a direct caller skipped dispatch —
                # refuse rather than page an unfiltered set while naming
                # under= in the next call (gr538490).
                raise BadInput(
                    "under= reached the handler without a resolved member "
                    "set — it resolves on the dispatch surface",
                    next='search {"t": "memory", "view": "index", "under": "<handle>"}',
                )
            return self._index_listing(
                tags,
                page_size,
                page,
                exclude_ref_ids,
                include_ref_ids,
                under=under,
                depth=depth,
                id_min=id_min,
                id_max=id_max,
            )
        from precis.cli.memory import bullet_line

        normalized = Tag.normalize_filter(tags, kind=self.kind)
        # gr514956: the index view is the no-human-reads recall path
        # (session-start recall and the ``score_recall`` weekly scorer
        # both rank off this render) — the kind's fold distance applies
        # as a hard cut, with no hint line and no cursor tail.
        hits, _total, _fold_info = self._best_body_hits(
            q,
            normalized,
            page_size,
            page=page,
            mode=mode,
            exclude_ref_ids=exclude_ref_ids,
            semantic_exclude_ref_ids=semantic_exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            chunk_scope=chunk_scope,
            hard_cut=True,
            rerank=True,
            include_speculative=include_speculative,
        )
        search_trace.page(
            [search_trace.ref_handle(ref, block) for block, ref, _ in hits],
            rendered=True,
        )
        if not hits:
            tag_suffix = f" tagged {normalized}" if normalized else ""
            return Response(
                body=f"no {self._sense()} entries match {q!r}{tag_suffix}",
                result_count=0,
            )
        self.store.chunks.bump_salience(
            self.store.chunks.card_chunk_ids([ref.id for _, ref, _ in hits])
        )
        # gr634490: the session-start recall path carries the grounding
        # chip too — a bullet that hides coverage is the complaint.
        from precis.graph.garden.grounding import grounding_chip

        lines = []
        for _block, ref, _rank in hits:
            body_text = self._body_text(ref)
            first = next(
                (ln.strip() for ln in body_text.splitlines() if ln.strip()),
                "",
            )
            lines.append(
                bullet_line(
                    ref,
                    cut_hooks=False,
                    filename=True,
                    fallback_hook=first,
                    size=row_size_cell(len(body_text.encode("utf-8"))),
                )
                + grounding_chip(self.store, int(ref.id))
            )
        return Response(
            body="\n".join(lines),
            result_count=len(lines),
            result_ids=[int(ref.id) for _block, ref, _rank in hits],
        )

    def _body_search_hits(
        self,
        *,
        q: str,
        tags: list[str] | None,
        page_size: int,
        mode: str | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        query_vec: list[float] | None = None,
        row_tag_prefixes: tuple[str, ...] | None = None,
    ) -> list[SearchHit]:
        """Cross-kind stream: the same domain ``SPACE:`` default as
        ``search`` (gr572723) — a domain-bound connection's wildcard
        fan-out stays inside the domain's spaces. Machine path, no
        footer."""
        domain = self._domain_space_default(tags, None)
        if domain is not None and domain.spaces:
            space_ids = self._memory_ids_in_spaces(domain.spaces)
            include_ref_ids = (
                sorted(space_ids & set(include_ref_ids))
                if include_ref_ids is not None
                else sorted(space_ids)
            )
        return super()._body_search_hits(
            q=q,
            tags=tags,
            page_size=page_size,
            mode=mode,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            query_vec=query_vec,
            row_tag_prefixes=row_tag_prefixes,
        )

    def _rerank_fused(
        self,
        pool: list[tuple[Any, Ref, float]],
        fold_info: dict[int, tuple[float | None, bool]],
        *,
        k: int,
    ) -> tuple[list[tuple[Any, Ref, float]], int]:
        """Recall fusion over the fused pool (gr548265): semantic rank-1
        rescue, band recency prior, gotcha quota — each behind its own
        default-on env flag (:class:`~precis.utils.memory_fusion.FusionFlags`).
        The cut a rescued or admitted hit must clear is the pool's
        query-relative gap cut (``store._search_cut``, gr548264), the same
        bar the fold and the hard cut apply."""
        flags = FusionFlags.from_env()
        if not flags.any or not pool:
            return pool, 0
        ids = [int(ref.id) for _b, ref, _s in pool]
        factors = band_factors(self.store, ids) if flags.recency else {}
        gotchas: set[int] = set()
        if flags.quota:
            gotchas = {
                rid
                for rid, vals in self.store.ref_tags_bulk(ids).items()
                if GOTCHAS_TAG in {v for _ns, v in vals}
            }
        return rerank_fused(
            pool,
            fold_info,
            k=k,
            cut=semantic_fold_distance(self.kind, (d for d, _ in fold_info.values())),
            factors=factors,
            gotchas=gotchas,
            flags=flags,
        )

    def _index_listing(
        self,
        tags: list[str] | None,
        page_size: int,
        page: int,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        under: str | int | None = None,
        depth: int | str | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
    ) -> Response:
        """``view='index'`` without ``q=``: the tag-filtered memories as index
        bullets, most recently touched first (``GREATEST(last_viewed_at,
        last_recalled_at, updated_at)``).

        A page closes at ``page_size`` rows OR the context cap, whichever
        first — so ``args={'page': N}`` always resumes exactly where the
        previous page stopped, and each emitted page itself fits the cap
        (gr538490: a 50-row page used to be cut by the fitter with the
        rows between the cut and ``page_size`` silently unreachable).
        """

        from precis.cli.memory import bullet_line
        from precis.graph.garden.grounding import grounding_chip
        from precis.utils.memory_hubs import recency_stamps

        normalized = Tag.normalize_filter(tags, kind=self.kind)
        # Bounded sweeps page the complete SQL-filtered range in recency order.
        refs = self.store.list_refs(
            kind=self.kind,
            tags=normalized,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            id_min=id_min,
            id_max=id_max,
            limit=None if id_min is not None or id_max is not None else 5000,
        )
        if not refs:
            tag_suffix = f" tagged {normalized}" if normalized else ""
            return Response(
                body=f"no {self._sense()} entries{tag_suffix}", result_count=0
            )
        stamps = recency_stamps(self.store, [r.id for r in refs])
        oldest = datetime.min.replace(tzinfo=UTC)
        refs = sorted(
            refs, key=lambda r: (stamps.get(r.id) or oldest, r.id), reverse=True
        )
        try:
            page = max(int(page or 1), 1)
            page_size = max(int(page_size or 1), 1)
        except (TypeError, ValueError):
            raise BadInput(
                f"page=/page_size= must be integers, got page={page!r} "
                f"page_size={page_size!r}",
                next='search {"t": "memory", "view": "index", "page": 1}',
            ) from None
        budget = max(200, result_context_cap() - _PAGED_FOOTER_BYTES)
        pages: list[list[tuple[int, str]]] = []
        cur: list[tuple[int, str]] = []
        used = 0
        for ref in refs:
            if len(pages) == page:
                break
            body_text = self._body_text(ref)
            first = next(
                (ln.strip() for ln in body_text.splitlines() if ln.strip()),
                "",
            )
            line = bullet_line(
                ref,
                cut_hooks=False,
                filename=True,
                fallback_hook=first,
                size=row_size_cell(len(body_text.encode("utf-8"))),
            ) + grounding_chip(self.store, int(ref.id))
            cost = len(line.encode("utf-8")) + 1
            if cur and (len(cur) >= page_size or used + cost > budget):
                pages.append(cur)
                cur, used = [], 0
                if len(pages) == page:
                    break
            cur.append((int(ref.id), line))
            used += cost
        if cur and len(pages) < page:
            pages.append(cur)
        if len(pages) < page:
            return Response(
                body=f"no {self._sense()} entries on page {page}", result_count=0
            )
        page_rows = pages[page - 1]
        lines = [ln for _rid, ln in page_rows]
        body = "\n".join(lines)
        shown = sum(len(c) for c in pages)
        more = len(refs) - shown
        if more > 0:
            args_echo: dict[str, Any] = {"page": page + 1, "page_size": page_size}
            if id_min is not None:
                args_echo["id_min"] = id_min
            if id_max is not None:
                args_echo["id_max"] = id_max
            if under is not None:
                args_echo["under"] = under
                if depth is not None:
                    args_echo["depth"] = depth
            elif include_ref_ids is not None:
                # The filter came from a facet the handler can't re-spell
                # (cited=/raw include_ref_ids=) — echo the resolved ids so
                # the next call pages the same set.
                args_echo["include_ref_ids"] = sorted({int(i) for i in include_ref_ids})
            if exclude_ref_ids:
                args_echo["exclude_ref_ids"] = sorted({int(i) for i in exclude_ref_ids})
            # Echo the caller's tag spellings, not the normalized
            # filter — ``~``/``=OPEN:`` emissions don't parse back, so
            # replaying them changed the filter and dropped the rest
            # of the results (gr802627 review).
            body += (
                f"\n… {more} more — next: "
                f"{render_verb('search', 'memory', tags=tags or None, view='index', **args_echo)}"
            )
        return Response(
            body=body,
            result_count=len(lines),
            result_ids=[rid for rid, _ln in page_rows],
        )

    # ── supersede: the one guarded destructive verb (dreaming) ──────

    def supersede(
        self,
        *,
        merge_ids: list[Any] | None = None,
        new_text: str | None = None,
        new_title: str | None = None,
        new_tags: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        """Consolidate >=2 near-duplicate memories into one survivor.

        The single guarded compress-only merge a dream uses instead of raw
        ``delete`` (gr690614, §Consolidate). In one
        transaction: mint a new ``memory`` (title + ``memory_body`` chunk +
        merged tags), migrate every link off each original onto the survivor,
        add ``survivor --supersedes--> original`` edges, stamp
        ``meta.superseded_by`` and soft-delete the originals.

        Hard guards (enforced here, never the prompt):

        - ``merge_ids``: 2..10 *distinct* live ``memory`` ids. Papers (or any
          non-memory kind) are refused — papers are never merged or deleted.
        - ``new_text``: required, and **compress-only** — no longer than the
          combined original *bodies* (a merge may forget a nuance, never
          invent a claim).
        - ``new_title``: optional header; derived from ``new_text`` when
          omitted.

        A bad call raises a typed ``BadInput`` the agent can read and retry;
        it can never corrupt or hard-delete.
        """
        if not merge_ids or not isinstance(merge_ids, list):
            raise BadInput(
                "supersede requires merge_ids=[id, id, ...] (>= 2 memory ids)",
                next="supersede(merge_ids=[12, 47], new_text='merged wording')",
            )
        # Coerce + dedup preserving order; a repeated id is a mistake,
        # not a 2-way merge.
        seen_ids: set[int] = set()
        ids: list[int] = []
        for raw in merge_ids:
            mid = self._coerce_id(raw)
            if mid not in seen_ids:
                seen_ids.add(mid)
                ids.append(mid)
        if len(ids) < 2:
            raise BadInput(
                f"supersede needs >= 2 distinct memory ids, got {len(ids)}",
                next="pick two or more different memories to merge",
            )
        if len(ids) > _SUPERSEDE_MAX_MERGE:
            raise BadInput(
                f"supersede caps at {_SUPERSEDE_MAX_MERGE} memories per merge, "
                f"got {len(ids)}",
                next="split into smaller, reviewable merges",
            )
        if new_text is None or not new_text.strip():
            raise BadInput(
                "supersede requires new_text= (the consolidated memory)",
                next="supersede(merge_ids=[...], new_text='the merged wording')",
            )

        new_text, new_title = mask_secrets(new_text), mask_secrets(new_title)

        # Every id must resolve to a *live memory*. get_ref(kind='memory')
        # returns None for a wrong kind, a missing id, or a soft-deleted
        # row — all three are caller errors here.
        originals = []
        for mid in ids:
            ref = self.store.get_ref(kind="memory", id=mid)
            if ref is None:
                raise BadInput(
                    f"supersede: id={mid} is not a live memory "
                    "(wrong kind, missing, or already deleted)",
                    next=f"{render_verb('get', 'memory', id=mid)} to check",
                )
            originals.append(ref)

        # Compress-only: the survivor body may not be longer than the sum of
        # the originals' bodies it absorbs. Forgetting a nuance is the
        # accepted loss; inventing new claims is not, and length is the cheap
        # proxy the tool can enforce.
        combined_len = sum(len(self._body_text(r)) for r in originals)
        if len(new_text) > combined_len:
            raise BadInput(
                f"supersede is compress-only: new_text ({len(new_text)} chars) "
                f"exceeds the combined originals ({combined_len} chars)",
                next="shorten new_text — a merge compresses, it never expands",
            )

        # Resolve the tag set before touching the DB so a bad explicit tag
        # fails before any write. Default = union of the originals' OPEN tags
        # (control/closed tags like STATUS:/DREAM: are dropped); the survivor
        # always carries DREAM:consolidated.
        if new_tags is not None:
            _refuse_system_dream(new_tags, verb="supersede")
            _refuse_system_stale(new_tags, verb="supersede")
            tag_objs = [Tag.parse_strict(t, kind="memory") for t in new_tags]
        else:
            tag_objs = []
            seen_tags: set[str] = set()
            for r in originals:
                for t in self.store.tags_for(r.id):
                    if t.namespace != "open":
                        continue
                    key = str(t)
                    if key not in seen_tags:
                        seen_tags.add(key)
                        tag_objs.append(t)
        if not any(str(t) == str(_DREAM_CONSOLIDATED) for t in tag_objs):
            tag_objs.append(_DREAM_CONSOLIDATED)
        # SPACE: is closed, so the open-tag union above drops it. The
        # survivor keeps the originals' space; merging across spaces would
        # leak one partition into another, so it is refused.
        if not any(t.namespace == "closed" and t.prefix == "SPACE" for t in tag_objs):
            spaces = {
                str(t)
                for r in originals
                for t in self.store.tags_for(r.id)
                if t.namespace == "closed" and t.prefix == "SPACE"
            }
            if len(spaces) > 1:
                raise BadInput(
                    f"supersede across spaces {sorted(spaces)} — merge memories "
                    "of one SPACE: only",
                    next="pass new_tags=['SPACE:<one>', …] to choose explicitly",
                )
            space = spaces.pop() if spaces else self.default_tags_on_create[0]
            tag_objs.append(Tag.parse_strict(space, kind="memory"))

        title = (
            new_title.strip()
            if isinstance(new_title, str) and new_title.strip()
            else _derive_title(new_text)
        )
        misses = self._attribution_misses(new_text)
        with self.store.tx() as conn:
            survivor = self.store.insert_ref(
                kind="memory",
                slug=None,
                title=title,
                meta={"superseded": ids},
                conn=conn,
            )
            self.store.chunks.insert_chunks(
                survivor.id,
                [ChunkInsert(ord=0, text=new_text, meta={"chunk_kind": _BODY_KIND})],
                conn=conn,
            )
            self.store.chunks.sync_header_card(survivor.id, conn=conn)
            for tag in tag_objs:
                self.store.add_tag(
                    survivor.id,
                    tag,
                    set_by="agent",
                    replace_prefix=(tag.namespace == "closed"),
                    conn=conn,
                )
            if misses:
                self._apply_attribution_tag(survivor.id, misses, conn=conn)
            for mid in ids:
                self.store.migrate_links(mid, survivor.id, conn=conn)
                self.store.add_link(
                    src_ref_id=survivor.id,
                    dst_ref_id=mid,
                    relation="supersedes",
                    set_by="agent",
                    conn=conn,
                )
                self.store.stamp_ref_meta(
                    mid, {"superseded_by": survivor.id}, conn=conn
                )
                self.store.retire_ref(mid, conn=conn)
            # The survivor's fresh body + header card embed within seconds,
            # like any other memory write (gr563669).
            nudge_fresh_embed(self.store, conn=conn, reason="supersede memory")

        merged = ", ".join(str(m) for m in ids)
        resp = self._with_attribution_advisory(
            Response(
                body=(
                    f"superseded memories [{merged}] → new memory id={survivor.id} "
                    f"(originals soft-deleted, links migrated, tagged "
                    f"{_DREAM_CONSOLIDATED})"
                )
            ),
            misses,
        )
        return resp


def _roundtrip_hint(handler: Any, ref_id: int) -> list[tuple[str, str]]:
    """The create-ack recall check (gr520279): ``view='index'`` recall
    applies the shared gap/corpus cut, so a memory
    whose title/hook lacks the task words silently never comes back. One
    prefilled line telling the writer to verify — in every space, not
    just hub-shaped ones. Never raises, like ``link_hints``."""
    try:
        ref = handler.store.get_ref(kind="memory", id=ref_id)
        me = handle_registry.try_format("memory", ref_id) or f"me{ref_id}"
        return _roundtrip_rows(str(ref.title or "") if ref else "", me)
    except Exception:
        log.debug("memory round-trip hint skipped for %s", ref_id, exc_info=True)
        return []


def _roundtrip_rows(title: str, me: str) -> list[tuple[str, str]]:
    """The round-trip row for a memory titled ``title`` shown as ``me``."""
    title = " ".join(title.split())[:80]
    if not title:
        return []
    return [
        (
            f"{render_verb('search', 'memory', q=title, view='index')}",
            f"round-trip: if {me} is not listed, ranking or the recall "
            "gap/corpus cut may hide it — put the task words in title=/meta.hook",
        )
    ]


def _derive_title(body: str, *, max_len: int = _TITLE_MAX) -> str:
    """Derive a short header title from body prose.

    The first non-empty line (the existing first-line-is-summary
    discipline), capped at ``max_len`` chars with an ellipsis. The graceful
    default when a writer doesn't emit an explicit ``title=`` — matches the
    migration-0050 backfill so old and new memories read the same.
    """
    first = ""
    for line in (body or "").splitlines():
        if line.strip():
            first = line.strip()
            break
    if not first:
        first = (body or "").strip()
    if len(first) > max_len:
        return first[: max_len - 1].rstrip() + "…"
    return first
