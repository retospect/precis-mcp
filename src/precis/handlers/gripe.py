"""GripeHandler — the project's bug tracker.

Numeric-id ref kind, first-class as of migration 0005. File a
complaint, find existing ones, comment to add context, hand off
to a ``fix_gripe`` job for an agent to prepare a candidate branch,
retire via ``delete``.

Surface (see ``precis-gripe-help``):

- ``put(kind='gripe', text=...)`` creates a new gripe with a
  ``gripe_body`` chunk and ``STATUS:open`` tag. The create path also
  runs the recurring-theme registry (:mod:`._gripe_themes`): a filing
  matching exactly one theme can fold into a live ``theme:<slug>``
  keeper as a ``+1`` comment when project and cluster agree.
  A keeper outside that scope is suggested in the filing receipt
  because a recurring theme can span unrelated defects (gr735596).
  Minting and merging both need two pattern hits or a title hit; a
  ``thread:<slug>`` filing themes only within its own thread
  (gr599069). Only filings of at most 1500 characters without a
  ``spec:`` line merge. Filing tags stay in the comment so a repeat
  sighting cannot reclassify the keeper.
  ``args={'new': True}`` bypasses matching; several matches file
  normally (the ack lists them). ``args={'observation': True}`` files
  the gripe already closed (``STATUS:done`` + ``observation`` tag) via
  the ordinary resolved-comment + tag path.
  A ``project:memory`` filing carries the session's last ten memory
  reads in ``meta.route`` for replay; the masked ledger lookup is
  best-effort so unavailable diagnostics never block the complaint.
- ``put(kind='gripe', id=N, text=...)`` appends a ``gripe_comment``
  chunk to the existing gripe (id-present routes to append; same
  verb, no separate ``comment=`` field). ``link=``/``rel=`` and
  ``tags=``/``untags=`` ride along in the same transaction, so
  comment-then-close is one call.
- ``get(kind='gripe', id=N)`` is the title card plus the body
  (gr499040's card, gr514351's body): header + tags + ``title:`` +
  a comment-count line + the newest-comment gist + a ``refs in text:``
  line naming the universal handles the body quotes (gr514629 — an
  intake reader needs to know ``get(id='<handle>')`` reads a ``pc<N>``
  chunk's text or a ``jo<N>`` job's card, no kind= needed), then the
  body —
  head+tail-clipped at :data:`_BODY_HEAD_CHARS`, the marker naming
  ``view='body'`` for the uncapped read. The ruling's measured cost
  was the *timeline* (no pagination then), which stays behind
  ``view='comments'``; the selectors ``args={'comments': K}`` (the
  newest K), ``args={'comments': 'A-B'}`` (an ord window — gr515093)
  and ``args={'comment': K}`` (one comment uncapped) work inside
  ``view='comments'`` and ``view='full'``. Both views page whole
  comments — never a mid-text cut — under
  :data:`_comment_timeline.COMMENT_PAGE_CHARS`; what doesn't fit names
  the ``args={'comments': 'A-B'}`` call that reaches it in one fetch
  (gr514350: ``view='full'`` clips the body at :data:`_BODY_HEAD_CHARS`
  naming ``view='body'`` and elides the remaining comments by ord, all
  under :data:`_FULL_VIEW_CHARS`, so nothing needs a cursor to reach).
  ``log`` stays audit events. ``delete(id=N, args={'comment': K})`` hides one.
- ``search`` queries chunks (body + comments) and groups hits by
  gripe, so a search term that only appears in a comment surfaces
  the parent gripe — overriding ``NumericRefHandler.search`` which
  only indexes ``ref.title``. (Fix for the gap surfaced during the
  0005 e2e: the plan said comments would be searchable for free
  via the chunk substrate, but the verb itself never reached the
  chunk table.)
- Queryless browse (``get(id='/open')``, ``search(kind='gripe')``)
  sorts by the shared ``drain`` order (gr595573: the dispatch score
  first — a set PRIO multiplies it — then size s<m<l<unsized, then
  oldest first — :mod:`precis.utils.gripe_order`), under an
  ``N open · M older than 3d · oldest grX (D days)`` line
  (:func:`age_summary`, also the session-start digest line), plus a
  ``clusters:`` facet line when the list overflows its page. ``/open``
  and the ``status='open'`` shorthand both mean the live cohort —
  every non-terminal ``STATUS:`` (gr530682); a literal status cohort
  is ``search(kind='gripe', tags=['STATUS:open'])``. The ``/open`` and
  ``/wontfix`` listings take ``args={'sort': '<name>'}`` — the same
  ``drain``|``oldest``|``newest``|``prio``|``size``|``source``|``status``
  vocabulary ``search(sort=)`` takes, plus the legacy ``recency``
  spelling; the next-page call re-states it so the
  continuation can't silently revert to ``drain``.
- ``tag`` / ``link`` / ``delete`` behave like every other
  first-class numeric ref kind via :class:`NumericRefHandler`.
- The current-state summary (gr595551, :mod:`._gripe_summary`): the
  comment ledger stays append-only; one mutable ``meta.summary``
  block rides on top, rebuilt from the ledger by a small-model call.
  ``put(id=N, text=…, args={'stage': '<slug>'})`` appends a stage
  entry and rebuilds — the stage-entry contract is ``an<N>`` handles
  only, so a text still naming a raw ``path``/``path::qual`` refuses
  (mint the handle with ``put(kind='alias')`` first);
  ``edit(id=N, mode='summary')`` rebuilds on
  demand (``args={'summary': '<text>'}`` writes a vetted text — the
  hard gate admits only anchors and ``entry N`` pointers that exist
  in the ledger and no raw location at all); the card carries the
  block marked ``stale`` when
  the ledger moved on, ``view='summary'`` reads it uncapped, and
  ``get(id='/match', args={'trace': '<stack trace>'})`` ranks open
  gripes by which trace symbols/files their ledgers name once each
  ``an<N>``/``co<N>`` anchor resolves to its recorded location.
- The gripe-fix loop's working state lives on the gripe (gr519361,
  :mod:`._gripe_fix`): ``edit(id=N|[ids], mode='fix', args={...})`` sets
  the batch tag, host/session/tree/landed in ``meta.fix`` and appends
  brief / handoff / review chunks; the card shows a ``fix:`` line,
  ``view='fix'`` the texts, ``get(id='/queue')`` the derived queues
  (filter by queue/host/batch) and ``get(id='/batch')`` the census or
  one batch's dossier. A gripe nobody picked up for 14d (no ``meta.fix``,
  STATUS never past ``triaged``, no live job/todo link) is marked stale:
  a ``stale: unpicked Nd`` card line, an ``unpicked Nd`` column in lists
  and search hits, and an ``N unpicked ≥14d`` clause in the age summary
  (gr520909; derived per read, pickup clears it).
- ``hold:no-dispatch`` needs ``reason=`` carrying the why and a review
  date (``YYYY-MM-DD``) — a bare, dateless or deadline-only hold is
  refused with the fix named, also at ``put`` time; the reason, review
  date and setter ride a ``hold`` event. Holds older than 14d list
  oldest first on ``/open`` page one, the work view and the paged
  ``/holds`` view (``page`` / ``page_size`` / ``offset`` honored,
  ``sort`` and closure bounds refused); each page is fitted to the
  effective result budget, so its continuation names the first unshown
  row exactly and the runtime's byte cut never removes it (gr761331,
  td765975 review); the dispatcher's coordinator hold carries its
  review date as its own field.
"""

from __future__ import annotations

import contextlib
import difflib
import logging
import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

import psycopg.errors

from precis import principal
from precis._result_budget import result_context_cap
from precis.corrected_call import retry_call
from precis.errors import (
    BadInput,
    Denied,
    Gone,
    NotFound,
    Unsupported,
    Upstream,
    nearest_option,
)
from precis.handlers import _comment_timeline as tl
from precis.handlers import _gripe_fix as gf
from precis.handlers import _gripe_summary as gs
from precis.handlers._gripe_themes import (
    THEME_TAG_PREFIX,
    keeper_mint_match,
    match_themes,
)
from precis.handlers._interpret import interpreted
from precis.handlers._mode_help import require_mode
from precis.handlers._numeric_ref import (
    _BASE_VIEWS,
    _BROWSE_TERMINALS,
    _PUT_IDEM_KEY,
    NumericRefHandler,
    _export_offset,
    _parse_window_bound,
    plain_listing_view,
)
from precis.handlers._prio_tag import (
    alias_prio_tags,
    prio_display,
    prio_tag_int,
    split_prio,
    validate_prio,
)
from precis.handlers._request_state import RequestState
from precis.handlers._status_tag import alias_status_tags
from precis.protocol import ArgsSpec, KindSpec
from precis.response import Response
from precis.store import Store, Tag
from precis.store.types import ChunkInsert, Ref
from precis.todo.work_gripes import (
    HOLD_FIT_RESERVE,
    HOLD_PAGE,
    HOLD_PAGE_MAX,
    HOLD_TAG,
    hold_reason_has_why,
    hold_review_date,
    render_stale_holds,
    stale_holds,
)
from precis.utils import gripe_order, record_frame
from precis.utils.db_retry import retry_locked
from precis.utils.friction_reflect import RO_FRICTION_PREFIX
from precis.utils.idem import idem_lock_key, normalize_key, ref_id_for_key
from precis.utils.secret_scan import mask_secrets

# Chunk-kind slugs we own. Match the seed in 0005.
log = logging.getLogger(__name__)

_BODY_KIND = "gripe_body"
_RESOLVED_PREFIX = "resolved:"
#: land_notify's resolved comment (scripts/lib/land_notify.py), the one a
#: direct ``scripts/ship`` land puts: ``resolved: <sha9> (main, release
#: pending) — landed: <subject>`` — rewritten to the factory lander's
#: partial shape when the gripe's fix build is still in flight (gr686283).
_LAND_RESOLVED_RE = re.compile(
    r"^resolved: (\S+) \(main, release pending\) — landed: (.+)$", re.DOTALL
)
#: The ``project:<slug>`` open axis (gr543639): which repo/project the
#: gripe is against. Optional on ``put`` — the tag is written ONLY when
#: the filer passes ``args={'project': '<slug>'}``, so a gripe carrying
#: no ``project:`` tag reads as the ``precis`` default and one carrying
#: the tag counts as filer-set (the triage tick's never-override rule
#: keys on that presence, gripe_triage._write_verdict). Open, not a
#: closed axis: any slug normalises (unknown projects are allowed —
#: triage figures the specific one out).
_PROJECT_TAG_PREFIX = "project:"
_DEFAULT_PROJECT = "precis"
_PROJECT_SLUG_RE = re.compile(r"[^a-z0-9]+")
#: A comment opening "Reto 2026-11-11:" records the owner's ruling (gr633674).
_RETO_RULING_RE = re.compile(r"\s*Reto\s+\d{4}-\d{2}-\d{2}\s*:")
#: The gripe lifecycle's terminal STATUS tags — derived from
#: ``_BROWSE_TERMINALS`` so "still open" has one definition everywhere
#: (the /open view, the status='open' live default, theme matching and
#: the fix-queue prefilters all read this set).
_TERMINAL_STATUS_TAGS = frozenset(_BROWSE_TERMINALS["gripe"])
#: The verify cohort (gr543584, migration 0268): ``auto_verify`` — the
#: deploy-time validator checks the resolved sha and closes it;
#: ``user_verify`` — a human checks (one ask-user todo per deploy).
#: ``verify`` is the legacy spelling of ``auto_verify`` (pre-0268 rows,
#: still accepted; new writes use the split pair).
AUTO_VERIFY_STATUSES = frozenset({"verify", "auto_verify"})
USER_VERIFY_STATUS = "user_verify"
VERIFY_STATUSES = AUTO_VERIFY_STATUSES | frozenset({USER_VERIFY_STATUS})
#: STATUS adds that need a newest ``resolved:`` comment: the terminals
#: plus the verify states — on main with the sha noted, awaiting the
#: deploy check (gr541800/gr543584 ladder). These also release a
#: ``claimed-by:`` lease.
_RESOLVED_REQUIRED_TAGS = _TERMINAL_STATUS_TAGS | {
    f"STATUS:{s}" for s in VERIFY_STATUSES
}
#: The verify-state STATUS tags — the gr686283 guard's trigger set: a
#: ``resolved:`` comment plus one of these in the same put is a land
#: resolution, demoted to ``landed (partial)`` while a fix build is open.
_VERIFY_STATUS_TAGS = {f"STATUS:{s}" for s in VERIFY_STATUSES}
#: STATUS values a ``claimed-by:`` lease moves to ``fixing`` (gr541800).
_CLAIMABLE_STATUSES = frozenset({"open", "triaged", "ready_for_fix"})
_COMMENT_KIND = "gripe_comment"
#: Chunk-meta marker on a theme-merge '+1' comment — a keyed retry finds its
#: earlier merge by it, wherever the keeper has since gone (gr658432).
_MERGE_FILING_META = "merge_filing"
#: Chunk-meta marker on a close-cascade wake note (gr673558) — the
#: ``resolved:`` gate skips it, so the note may sit on a referrer's
#: ``resolved:`` without breaking that referrer's own close.
_CLOSE_NOTICE_META = "close_notice"
#: Chunk-meta marker on a parked-shelf wake note — ``utils.gripe_ops``'s
#: ``unpark_gripe`` stamps it through ``_PUT_COMMENT_META`` so the gate
#: reads the notice as system text however the wording drifts.
_UNPARK_NOTICE_META = "unpark_notice"
#: System wake lines the ``resolved:`` gate skips (gr673558) — the
#: exact generated shapes only, for rows written before the meta
#: markers: the close-cascade note ``gr<N> closed (…) — next: …`` and
#: the parked wake line ``unparked: <type> <value> met (<evidence>)``.
#: A comment borrowing the prefix ("unparked: reproduced; still
#: broken") is the referrer's own word and must still gate.
_SYSTEM_WAKE_RE = re.compile(
    r"^\s*(?:"
    r"gr\d+ closed \(.*\) — next: (?:unblocked|re-evaluate)\s*$"
    r"|unparked: (?:ref_done|sha_in_prod|spec_landed|date|text|until) "
    r".* met \(.+\)\s*$"
    r")"
)


def _is_system_wake(comment: Any) -> bool:
    """A generated system notice the ``resolved:`` gate skips — meta-
    marked going forward, text-matched for older rows; never the
    referrer's own word."""
    meta = comment.meta or {}
    return bool(
        meta.get(_CLOSE_NOTICE_META)
        or meta.get(_UNPARK_NOTICE_META)
        or _SYSTEM_WAKE_RE.match(comment.text)
    )


def _fix_open_roots(store: Store, gripe_ids: list[int]) -> dict[int, list[int]]:
    """``{gripe_id: [chain root ids]}`` for the named gripes whose fix
    build is still in flight — :func:`precis.workers.gripe_dispatch.
    open_build_roots`, the factory's own in-flight predicate (gr686283).
    Lazy import keeps the handler layer above workers in the import
    order (the cli/gripe.py pattern)."""
    from precis.workers.gripe_dispatch import open_build_roots

    return open_build_roots(store, gripe_ids)


#: ``STATUS:parked`` (gr543711): the gripe waits on a wake condition in
#: ``meta.until`` ({type, value, note}); the ``gripe_parked`` cadence
#: evaluates it and returns met gripes to ``open``. Non-terminal, but off
#: every open queue — /open, the live cohort, the open-count lines and
#: the fix-loop prefilters all subtract :data:`_OPEN_EXCLUDED_TAGS`.
PARKED_STATUS_TAG = "STATUS:parked"
#: ``STATUS:held`` (gr764123, migration 0368): the friction-gripe
#: holding lane. A friction filing — the ``PRECIS_FRICTION_REFLECT``
#: channel — lands here instead of ``open``: grouped and deduped by the
#: ``gripe_triage`` sweep, released to ``open`` on reports from 3
#: separate runs inside 30 days, else aged out to ``wontfix``. Off
#: every open queue like ``parked``, but machine-managed — a held gripe
#: carries no ``meta.until`` and the ``gripe_parked`` cadence never
#: wakes it.
HELD_STATUS_TAG = "STATUS:held"
#: The tag set "still open" subtracts: terminals plus parked plus held.
#: Search and browse reach the same set through
#: :func:`precis.handlers._numeric_ref._live_excluded_tags` — keep equal.
_OPEN_EXCLUDED_TAGS = _TERMINAL_STATUS_TAGS | {PARKED_STATUS_TAG, HELD_STATUS_TAG}
#: ``put`` ``args={'until': …}`` / ``tag`` ``meta={'until': …}`` carrier
#: for the parked wake condition — plumbed from the public verb into the
#: tag leg via request-scoped slots (the ``_PUT_PRIO`` pattern); a shared
#: handler instance serves concurrent calls, so nothing goes on ``self``.
_PUT_UNTIL: RequestState[Any] = RequestState("precis_gripe_put_until", None)
_PARK_UNTIL: RequestState[dict[str, Any] | None] = RequestState(
    "precis_gripe_park_until", None
)
#: The ``hold:no-dispatch`` ``reason=`` rides the tag call into
#: ``_after_tag_mutation`` — request-scoped like ``_PARK_UNTIL`` — so the
#: ``hold`` event commits inside the tag edit's own transaction.
_HOLD_REASON: RequestState[str | None] = RequestState("precis_gripe_hold_reason", None)
#: Chunk-meta a comment-append ``put`` stamps on the new comment —
#: request-scoped like ``_PUT_UNTIL`` (gr673558: ``unpark_gripe`` binds
#: ``_UNPARK_NOTICE_META`` so its wake line reads as a system notice).
_PUT_COMMENT_META: RequestState[dict[str, Any] | None] = RequestState(
    "precis_gripe_put_comment_meta", None
)


def _is_hold_tag(spelling: str) -> bool:
    """``hold:no-dispatch`` in any spelling ``Tag.parse_strict`` accepts:
    the ``OPEN:`` display sentinel strips there and open values lowercase
    on parse, so ``OPEN:hold:no-dispatch`` and ``hold:No-Dispatch`` land
    the same canonical tag — the reason gate judges that, not the raw
    string (gr761331 review, td765975)."""
    s = spelling.strip()
    if s.startswith("OPEN:"):
        s = s[len("OPEN:") :]
    return s.lower() == HOLD_TAG


#: The 0176 deferred trigger's refusal text. ``gripe_status_check()``
#: holds the *database's* STATUS vocabulary — a value this build's
#: ``_KIND_STATUS_VALUES`` accepts but the migrated-to function does
#: not (a STATUS migration landed, not yet deployed: gr544215's
#: ``STATUS:auto_verify`` on a pre-0268 database) passes every
#: app-level check and dies at COMMIT as a raw ``CheckViolation``.
_STATUS_CHECK_MSG = "must have exactly one STATUS tag"
_STATUS_CHECK_COUNTS_RE = re.compile(
    r"found (\d+) STATUS tag\(s\), (\d+) off-vocabulary"
)
_STATUS_CHECK_VOCAB_RE = re.compile(r"from \(([^)]*)\)")


def _status_check_refusal(exc: BaseException) -> BadInput | None:
    """An off-vocabulary ``gripe_status_check`` refusal → a typed error
    naming the database's own STATUS vocabulary; ``None`` otherwise.

    Only the off-vocabulary arm translates — that shape means the
    caller's value is legal on this build but unknown to the database's
    function (code ahead of migrations). A count breach instead means
    the exactly-one-STATUS invariant the handler itself maintains
    broke; that stays an Internal, a real server bug.
    """
    if not isinstance(exc, psycopg.errors.CheckViolation):
        return None
    message = exc.diag.message_primary or ""
    if _STATUS_CHECK_MSG not in message:
        return None
    counts = _STATUS_CHECK_COUNTS_RE.search(message)
    if counts is None or counts.group(2) == "0":
        return None
    m = _STATUS_CHECK_VOCAB_RE.search(message)
    options = [v.strip() for v in m.group(1).split(",")] if m else None
    return BadInput(
        f"the database refused the STATUS write — {message}",
        options=options,
        next=(
            "the database's STATUS vocabulary predates this build's — the "
            "migration that adds the value has not reached this database: "
            "retry after the deploy applies it, or retry the call with one "
            "of the database's values"
        ),
    )


@contextlib.contextmanager
def _translate_status_check() -> Iterator[None]:
    """Re-raise a commit-time ``gripe_status_check`` refusal typed.

    Wraps the verb's write phase: the 0176 trigger is DEFERRABLE
    INITIALLY DEFERRED, so it fires at the outermost COMMIT — inside
    ``store.tx()`` on a bare ``tag()``, at ``store.atomic()``'s edge on
    a ``put``'s comment+tag unit. Either way the ``CheckViolation``
    surfaces at the ``with`` exit, so wrapping the call covers both.
    """
    try:
        yield
    except psycopg.errors.CheckViolation as exc:
        refusal = _status_check_refusal(exc)
        if refusal is None:
            raise
        raise refusal from exc


#: ``get`` view spellings with one reading on this kind (gr494831 step 2;
#: prod 2026-10-15..17 sent view='full' x6, 'default' x1). ``'full'`` is a
#: first-class view since gr499040 (the complete read — body + every
#: comment); ``None`` is the default title-card read. ``'abstract'`` is
#: the paper/patent spelling generalised onto gripes (gr503549) — it
#: reads as ``'body'``; ``'tags'`` reads as the title card, which
#: already is that. ``'status'`` is the todo spelling (the card's
#: tags line already carries STATUS:) and ``'detail'`` the alert
#: spelling for the complete read — ``'full'`` (gr819219: prod kept
#: guessing view names and eating unknown-view refusals). Applied to
#: a single-id get without q= only; the reply names it.
_VIEW_ALIASES: dict[str, str | None] = {
    "default": None,
    "abstract": "body",
    "tags": None,
    "status": None,
    "detail": "full",
}

#: ``title:`` line cap on the bare get (gr499040's title card) so a
#: gripe filed with a long first line can't re-inflate the small read.
_TITLE_CARD_CHARS = 240

#: Bare-get body budget (gr514351): the body belongs to the default
#: read — a gripe's point is its text, and fetching it cost a second
#: call on every single get. Past the budget the head and tail render
#: around a cut marker naming ``view='body'`` (the uncapped read), so a
#: pasted-log body can't re-inflate the card either.
_BODY_HEAD_CHARS = 1500

#: ``view='full'`` total budget (gr514350): the complete read stays
#: inside the agent-context budget (~4 KB), so no continuation is needed —
#: the body clips at
#: :data:`_BODY_HEAD_CHARS` naming ``view='body'``, and the timeline
#: renders the whole comments that fit the remainder, then names the
#: ``args={'comments': 'A-B'}`` window holding the rest.
_FULL_VIEW_CHARS = 3500

#: The comments a spec writer needs (``args={'comments': 'rulings'}``,
#: gr676097): a ``Reto <date>:`` ruling and the needs-spec/spec/resolved
#: notes; triage boilerplate (dup-suggest, recommend, re-evaluate) drops.
_SPEC_COMMENT_RE = re.compile(
    r"(?:Ruling\b|needs-spec:|spec:|resolved:)", re.IGNORECASE
)

#: Below this much leftover inside :data:`_FULL_VIEW_CHARS`, a comments
#: section would squeeze in a fraction of one comment — 'full' lists
#: the windowed read for all of them instead (never a partial comment).
_MIN_COMMENT_PAGE = 400

#: Open-view age cut: a gripe filed before this is "older than 3d" in the
#: list summary (2026-10-18 audit: the newest-20 page hid the 44 oldest).
_STALE_AFTER = timedelta(days=3)

#: A create-time ``prio=`` plumbed from ``put`` into ``_create`` (which the
#: base class calls with a fixed arg set). Request-scoped, not an instance
#: attribute: one handler instance serves concurrent calls.
_PUT_PRIO: RequestState[int | None] = RequestState("precis_gripe_put_prio", None)

#: The ``agent:<name>`` label grammar ``file_gripe_readonly`` validates
#: (migration 0244) — the source derivation below stays inside it so a
#: weird env value can't turn a gripe filing into a refused call.
_SOURCE_LABEL = re.compile(r"[a-z0-9_.:-]{1,48}")

#: Per-process run label, minted once at import (``agent-<8 hex>`` —
#: inside the SQL label grammar by construction). The fallback when no
#: agentlog run id is in env. ``PRECIS_PROCESS`` is deliberately NOT the
#: fallback: it names the process *type*, shared by every run a
#: long-lived serve handles, which would collapse them into one 3/hour
#: ``agent:`` bucket (gr516603 review). A per-process mint keeps each
#: spawned-serve run in its own bucket — the spawned ``precis serve``
#: lives for one run — and the 20/hour ``source:agent_ro`` cap still
#: bounds the total however the labels slice themselves.
_PROCESS_RUN_LABEL = f"agent-{uuid.uuid4().hex[:8]}"


def _ro_gripe_source() -> str:
    """The ``agent:<name>`` label a read-only run's gripe is stamped with.

    The agentlog run id when present (``run-<id>`` — per-run unique,
    which is what makes the 3-per-run SQL cap actually per-run), else
    this process's minted :data:`_PROCESS_RUN_LABEL` (per-serve ≈
    per-run). An env value outside the label grammar is skipped rather
    than truncated into a lie; the minted label is grammar-safe by
    construction, so a fallback can't fail the SQL check.
    """
    import os

    from precis import agentlog

    run = os.environ.get(agentlog.ENV_VAR, "").strip()
    label = f"run-{run}" if run else ""
    if label and _SOURCE_LABEL.fullmatch(label):
        return label
    return _PROCESS_RUN_LABEL


def _filing_refusal(exc: BaseException) -> Denied | BadInput | None:
    """Map a ``file_gripe_readonly`` refusal to a typed error with a next
    step — the FRICTION-block fallback (gr516603, mcp-authoring rule 2).

    ``None`` for anything that isn't one of its documented refusals (the
    caller re-raises; a source-label rejection means our own derivation
    produced garbage — a server bug, not caller misuse)."""
    msg = str(exc)
    if "file_gripe_readonly:" not in msg:
        return None
    cause = msg.split("file_gripe_readonly: ", 1)[1].splitlines()[0]
    fallback = (
        "end the run's output with a FRICTION block instead "
        "(at most 3 — 'FRICTION' / 'title: <one line>' / "
        "'body: <what blocked you>' / 'END')"
    )
    if "exceeds the 4000-char limit" in cause:
        return BadInput(
            f"a read-only gripe is capped at 4000 chars ({cause})",
            next=f"shorten it and retry put(kind='gripe', text='...'), or {fallback}",
        )
    if "run cap" in cause or "hourly cap" in cause:
        return Denied(cause, next=fallback)
    return None


#: Universal-handle tokens (``pc5155615``, ``jo512227``) inside a gripe's
#: text — the ``refs in text:`` card line names them. Case-insensitive
#: (``PC5155615``); ``handle_registry.normalize`` folds the prefix.
_HANDLE_TOKEN_RE = re.compile(r"\b([a-z]{2}\d+)\b", re.IGNORECASE)

#: Cap on handles the card line lists — a log-paste gripe can quote dozens.
_REF_LINE_CAP = 12


def _project_slug(value: Any) -> str | None:
    """An ``args={'project': '<slug>'}`` value → its ``project:`` tag
    suffix (gr543639): case- and space-normalised kebab-case, capped.
    ``None`` on unusable input — the caller refuses rather than file a
    gripe under a slug that says nothing."""
    slug = _PROJECT_SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-")
    return slug[:48].strip("-") or None


def _referenced_handles(text: str) -> list[str]:
    """Universal handles a gripe's text quotes, first-appearance order.

    ``handle_registry.parse`` keeps only the decimal codes that decode
    to a row-backed ref or chunk — a ``pa5`` paper and a ``pc10`` chunk
    count, a file-backed ``sk``/``py`` token or a coincidence like
    ``ab123`` (no such code) does not. Chunk handles of the numeric
    kinds (``gc<N>``, ``jc<N>`` — :func:`._numeric_ref._no_chunk_handle_read_kinds`)
    are dropped: they have no ``get(id=…)`` read, so naming them under
    "each reads via get(id='<handle>')" would promise a dead path.
    """
    from precis.handlers._numeric_ref import _no_chunk_handle_read_kinds
    from precis.utils import handle_registry

    no_chunk = _no_chunk_handle_read_kinds()
    seen: dict[str, None] = {}
    for m in _HANDLE_TOKEN_RE.finditer(text):
        tok = m.group(1)
        parsed = handle_registry.parse(tok)
        if tok in seen or parsed is None:
            continue
        kind, is_chunk, _pk = parsed
        if is_chunk and kind in no_chunk:
            continue
        seen[tok] = None
    return list(seen)


class _CreatedGripe(NamedTuple):
    """A raw gripe insert, pre-ack. Create variants that take over the
    reply (theme-keeper tag line, observation close) need the ``ref_id``
    :meth:`_render_create_ack` alone would not hand back. ``status`` is
    the STATUS tag the insert actually filed — the ``STATUS:open``
    default, or the caller's ``STATUS:<v>`` that displaced it
    (gr648139: the ack must name the filed value, not the default)."""

    ref_id: int
    readings: list[str]
    has_thread: bool
    short_title: str | None
    title_src_len: int | None
    status: str = "STATUS:open"


class _Window(NamedTuple):
    """A validated comment selector: one comment, the newest K, or an
    ord range ``lo``-``hi`` (``args={'comments': 'A-B'}``)."""

    only: int | None = None
    last: int | None = None
    lo: int | None = None
    hi: int | None = None


def age_summary(
    store: Store,
    tags: list[str],
    *,
    exclude_tags: list[str] | None = None,
    total: int | None = None,
    id_min: int | None = None,
    id_max: int | None = None,
    include_ref_ids: list[int] | None = None,
    exclude_ref_ids: list[int] | None = None,
) -> str:
    """``N open · M older than 3d · K unpicked ≥14d · oldest grX (D days)``.

    Shared by the queryless list header and ``precis gripes --summary``
    (the session-start digest line). ``total`` skips the count when the
    caller already has it. The label is the single ``STATUS:`` value in
    ``tags``, else ``open`` when the exclusion is the terminal set
    (the live cohort — ``open`` on this kind means "still open",
    gr530682), else ``live`` under other exclusions, else ``listed``.
    The ``unpicked`` clause only appears when at least
    one old-enough gripe has no fix state, no live job/todo link and no
    STATUS past ``triaged`` (gr520909).
    """
    from precis.utils.handle_registry import format_handle

    filters: dict[str, Any] = {"exclude_tags": exclude_tags} if exclude_tags else {}
    if id_min is not None:
        filters["id_min"] = id_min
    if id_max is not None:
        filters["id_max"] = id_max
    if include_ref_ids is not None:
        filters["include_ref_ids"] = include_ref_ids
    if exclude_ref_ids:
        filters["exclude_ref_ids"] = exclude_ref_ids
    if total is None:
        total = store.count_refs(kind="gripe", tags=tags, **filters)
    statuses = [t.split(":", 1)[1] for t in tags if t.startswith("STATUS:")]
    label = (
        statuses[0]
        if len(statuses) == 1
        else (
            "open"
            if exclude_tags and set(exclude_tags) == _OPEN_EXCLUDED_TAGS
            else "live"
            if exclude_tags
            else "listed"
        )
    )
    now = datetime.now(UTC)
    stale = store.count_refs(
        kind="gripe", tags=tags, created_before=now - _STALE_AFTER, **filters
    )
    parts = [f"{total} {label}", f"{stale} older than {_STALE_AFTER.days}d"]
    # gr520909: age alone isn't "unpicked" — count only the old-enough
    # gripes with no fix state, no live job/todo edge and no STATUS past
    # triaged. Derived each read, so a pickup clears it on next render.
    unpicked = gf.stale_unpicked(
        store,
        store.list_refs(
            kind="gripe",
            tags=tags,
            created_before=now - gf.UNPICKED_AFTER,
            limit=5000,
            **filters,
        ),
        now=now,
    )
    if unpicked:
        parts.append(f"{len(unpicked)} unpicked ≥{gf.UNPICKED_AFTER.days}d")
    oldest = store.list_refs(
        kind="gripe", tags=tags, order_by="created_asc", limit=1, **filters
    )
    if oldest:
        days = (now - oldest[0].created_at).days
        handle = format_handle("gripe", oldest[0].id)
        parts.append(f"oldest {handle} ({days} day{'' if days == 1 else 's'})")
    return " · ".join(parts)


class GripeHandler(NumericRefHandler):
    #: Agent-authored assertions (graph-node-trust-state slice 1).
    trust_origin: ClassVar[str | None] = "generated"
    spec: ClassVar[KindSpec] = KindSpec(
        kind="gripe",
        title="Gripe",
        description=(
            "The project's bug tracker. Numeric id assigned on "
            "create. Body + append-only comment timeline live as "
            "chunks. Status tracked via the STATUS: tag (one of: open, "
            "triaged, fixing, ready_for_fix, in_review, verify, "
            "auto_verify, user_verify, needs_spec, parked, held, done, "
            "wontfix)."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        supports_edit=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
        # id-presence alone dispatches create-vs-comment; mode= is never
        # required. gr338441/gr292913: an explicit mode= is accepted only
        # as a redundant-but-unambiguous confirmation of what id= already
        # selected — 'create' with no id=, 'comment' with id=<n> — and
        # rejected otherwise (see put()'s mode validation).
        modes=("create", "comment"),
    )

    #: args= keys each verb reads out of ``args`` (gr475332).
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "delete": ArgsSpec(tl.DELETE_ARGS_KEYS),
    }
    #: ``put(id=N, text=...)`` appends a comment (the unknown-args= refusal
    #: points at it, gr478557).
    supports_comment: ClassVar[bool] = True

    kind: ClassVar[str] = "gripe"
    sense: ClassVar[str] = "gripe"
    #: get/tag/link take ``id=[...]`` (summary get, one-transaction tag/fan-in link).
    batch_ids: ClassVar[bool] = True
    #: ``link`` takes ``meta=``/``reason=`` on the edge (gr662070).
    link_meta: ClassVar[bool] = True
    #: ``edit(id=[...])`` runs the handler's own one-transaction batch.
    edit_id_list: ClassVar[str] = "native"
    default_tags_on_create: ClassVar[tuple[str, ...]] = ("STATUS:open",)

    # The everyday gripe search is "what's still open?" — so default the
    # STATUS filter to open. Overridable: pass an explicit status= (e.g.
    # status='wontfix'), pin a STATUS: tag, or status='*' for every
    # status regardless. Mirrors finding's status-axis default (there:
    # 'established'). The default surfaces a one-line hint in the header
    # so it's never a silent filter.
    default_search_status: ClassVar[str] = "open"
    # 'open' means the whole live cohort — every non-terminal STATUS,
    # not the literal STATUS:open tag (gr530682: triage moves filings to
    # triaged/ready_for_fix, so a literal pin emptied the queue while
    # ~175 gripes sat live). The literal status stays reachable via
    # tags=['STATUS:open'].
    live_status_spellings: ClassVar[frozenset[str]] = frozenset({"open"})
    # The closing-comment convention is "resolved: <sha>", so agents
    # reach for status='resolved' — read it as the canonical 'done'
    # (gr592737: the search refused the natural word).
    status_aliases: ClassVar[dict[str, str]] = {"resolved": "done"}

    # Queryless browse is the drain queue (gr595573 ruling): the
    # dispatch score first, then size s<m<l<unsized, then oldest first —
    # the same order /gripes shows; ``sort=`` takes the shared
    # vocabulary plus the legacy ``recency`` spelling, on
    # ``search`` and on the paged ``/open``/``/wontfix`` listings
    # (td596398 review: ``/open`` used to hardcode drain).
    browse_default_sort: ClassVar[str] = "drain"
    # ``sort='prio'`` resolves to the shared ``gripe_prio`` fragment —
    # the same order ``/gripes?sort=prio`` runs (gr604514), so the two
    # surfaces' ``prio`` can't drift.
    prio_order_by: ClassVar[str] = "gripe_prio"
    EXTRA_SORTS: ClassVar[frozenset[str]] = frozenset(gripe_order.SORT_VALUES)

    #: The ``/`` list ids whose ``_list_by_tags`` page takes
    #: ``args={'sort': …}``. ``/parked`` keeps its own parked-age order;
    #: the fix-loop views (``/queue``, ``/batch``) and single-id reads
    #: have no list order to apply one to.
    _SORTABLE_LIST_VIEWS: ClassVar[frozenset[str]] = frozenset({"open", "wontfix"})

    # gr572710: a gripe listing's tag cell shows only its ``cluster:``
    # chip — the tag that groups the queue. ``size:``, ``theme:``,
    # ``flood`` and the ``+N more`` tail were most of a 100-row page's
    # bytes and none of its grouping signal.
    list_row_tag_prefixes: ClassVar[tuple[str, ...]] = ("cluster:", "origin-class:")
    # An overflowing list also names its ``cluster:`` groups (base class).
    facet_axis: ClassVar[str | None] = "cluster"

    # gr572710: the bare get is the card + body, not the comments —
    # the batch footer's read-one hint names ``view='full'`` instead.
    complete_get_view: ClassVar[str | None] = "full"

    # Body + append-only comment timeline live in chunks, so search the
    # chunks grouped by ref (a term that only appears in a comment still
    # surfaces the parent gripe). Salience stays cold — bug reports must
    # not enter the dream frontier. Shared machinery in NumericRefHandler.
    search_body_chunks: ClassVar[bool] = True
    cohort_read: ClassVar[bool] = True

    # ── list-view filters (id='/<view>') ────────────────────────────

    def _supported_list_views(self) -> tuple[str, ...]:
        # /recent (base) + /open and /wontfix (status-shorthand). /open
        # is the live cohort — every non-terminal STATUS (gr530682), not
        # the literal STATUS:open tag; other single-status cohorts come
        # via the explicit tag filter:
        # search(kind='gripe', tags=['STATUS:in_review']).
        # /queue and /batch are the gripe-fix loop views (gr519361),
        # rendered in get() before the base list-view route. /parked is
        # the parked shelf (gr543711): each row's until condition and
        # parked age. /done is the closure listing (gr592737): STATUS:done
        # gripes, newest-closed first, with args={'closed_since'/
        # 'closed_until'} bounding the STATUS-tag set-time window.
        # /stats summarizes rolling fixed, verified and duplicate counts.
        # /held is the friction holding lane's shelf (gr764123): filings
        # awaiting the grouping sweep or folded into a held group.
        return (
            "recent",
            "open",
            "wontfix",
            "queue",
            "batch",
            "parked",
            "held",
            "holds",
            "done",
            "stats",
        )

    paged_list_views: ClassVar[frozenset[str]] = frozenset(
        {"open", "wontfix", "parked", "done", "held", "holds"}
    )

    def _search_view_names(self) -> frozenset[str]:
        # The dispatcher serves 'meta'/'tags'/'flow' as kind-level
        # introspection and 'count' is the search-side aggregate. 'meta'
        # has a per-ref read and 'tags' is a concrete-gripe alias, so
        # both are handled before this redirect; a get that still names
        # one of these redirects to search (gr48523's shape; gr819219).
        return frozenset({"count", "flow", "meta", "tags"})

    def _list_view(
        self,
        view: str,
        *,
        page: int = 1,
        page_size: int | None = None,
        sort: str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        offset: int | None = None,
    ) -> Response | None:
        size = 20 if page_size is None else page_size
        list_offset = (page - 1) * size
        closed_after = _parse_window_bound(closed_since, "closed_since")
        closed_before = _parse_window_bound(closed_until, "closed_until")
        closed_given = closed_after is not None or closed_before is not None
        if closed_given and view in ("open", "parked", "recent", "holds"):
            raise BadInput(
                f"args={{'closed_since'/'closed_until'}} bound a closure "
                f"window — '/{view}' is the live shelf, not a closed list",
                next="get(kind='gripe', id='/done', "
                "args={'closed_since': '<ISO>', 'closed_until': '<ISO>'})",
            )
        if view == "holds":
            # gr761331: the stale-hold list /open shows page one of, paged
            # oldest-first for the overflow. ``page_size`` is honored;
            # ``offset`` resumes the walk at an exact row (the
            # continuation a fitted page prints); ``sort`` is already
            # refused at the get door (not a sortable view) and closure
            # bounds are refused above with the other live shelves
            # (td765975 review).
            size = HOLD_PAGE if page_size is None else page_size
            if size > HOLD_PAGE_MAX:
                # Each page must fit the MCP byte cap whole, so the next
                # page's offset is exactly the rows delivered.
                raise BadInput(
                    f"page_size={size} exceeds the /holds cap of {HOLD_PAGE_MAX}",
                    next="get(kind='gripe', id='/holds', "
                    f"args={{'page_size': {HOLD_PAGE_MAX}}})",
                )
            off = (page - 1) * size if offset is None else offset
            block = stale_holds(self.store, per_page=size, offset=off)
            if not block.rows:
                if off > 0:
                    return Response(
                        body=f"no holds past offset {off} — "
                        "get(kind='gripe', id='/holds') starts the list"
                    )
                return Response(body="no holds past the review age")
            # Fit rows + continuation to the effective result budget
            # (td765975 review): the runtime's byte cut then never removes
            # the continuation, and the offset it names is exactly the
            # first unshown row — a cut page can no longer skip holds.
            lines = render_stale_holds(
                block,
                offset=off,
                budget=max(700, result_context_cap() - HOLD_FIT_RESERVE),
            )
            return Response(body="\n".join(lines).strip("\n"))
        if view == "parked":
            if sort is not None:
                raise BadInput(
                    "args={'sort': …} doesn't apply to the parked shelf "
                    "— it orders by wake condition and parked age",
                    next="get(kind='gripe', id='/parked')",
                )
            return self._parked_list_view(page=page, size=size)
        if view not in self.paged_list_views:
            return super()._list_view(view)
        # /open selects by exclusion, not by pinning STATUS:open — the
        # live cohort is every non-terminal status (gr530682), and parked
        # is off it too (gr543711). /done is the closure list (gr592737):
        # ``closed_values=['done']`` both pins STATUS:done semantics and
        # engages the newest-closed-first order in ``_list_by_tags``.
        tags = [] if view == "open" else [f"STATUS:{view}"]
        exclude = sorted(_OPEN_EXCLUDED_TAGS) if view == "open" else None
        # ``closed_values`` pins which STATUS tag's set-time the closure
        # clock reads and switches the order to newest-closed — /done's
        # whole point; on /wontfix only when a window was asked for, so
        # the plain view keeps its recency order.
        closed_values = (
            [view] if view == "done" or (view == "wontfix" and closed_given) else None
        )
        # The next-page call must repeat a non-default page_size or the
        # continuation silently shrinks back to 20 rows — and a caller's
        # sort= or closure window, or page 2 quietly reverts.
        more_args = "'page': {next}"
        if page_size is not None:
            more_args += f", 'page_size': {size}"
        if sort is not None:
            more_args += f", 'sort': {sort!r}"
        if closed_since is not None:
            more_args += f", 'closed_since': {closed_since!r}"
        if closed_until is not None:
            more_args += f", 'closed_until': {closed_until!r}"
        resp = self._list_by_tags(
            tags,
            page_size=size,
            page=page,
            offset=list_offset,
            sort=sort or ("drain" if view == "open" else "recency"),
            exclude_tags=exclude,
            more_call=f"get(kind='gripe', id='/{view}', args={{{{{more_args}}}}})",
            closed_after=closed_after,
            closed_before=closed_before,
            closed_values=closed_values,
        )
        if "next page:" in resp.body:
            if closed_values is not None:
                # A closure listing: search() only reads the closure
                # clock when a bound is present, so a bare
                # status='done' search would silently drop the window
                # and revert to created-time recency. The same view at
                # a bigger page is the honest grab-more fallback —
                # it keeps both (gr592737 review).
                fb_args = "'page_size': 100"
                if closed_since is not None:
                    fb_args += f", 'closed_since': {closed_since!r}"
                if closed_until is not None:
                    fb_args += f", 'closed_until': {closed_until!r}"
                fallback = f"get(kind='gripe', id='/{view}', args={{{fb_args}}})"
            else:
                fallback = f"search(kind='gripe', status='{view}', page_size=100"
                if sort is not None:
                    fallback += f", sort={sort!r}"
                fallback += ")"
            resp = replace(resp, body=resp.body + f"\nfallback: {fallback}")
        trailer = (
            "\nbatch-read: get(kind='gripe', id=[<ids>], view='body'|'full') · "
            "cohort: search(kind='gripe', status='<status>', view='full')"
        )
        holds: list[str] = []
        if view == "open" and page == 1:
            # The appended holds section fits what the listing leaves of
            # the effective budget (td765975 review): a runtime byte cut
            # would otherwise decapitate the section, hiding its rows or
            # its continuation. ``min_rows=0`` — the section may shrink to
            # its header + the exact ``/holds`` offset continuation.
            room = (
                result_context_cap()
                - HOLD_FIT_RESERVE
                - len(resp.body.encode("utf-8"))
                - len(trailer.encode("utf-8"))
            )
            holds = render_stale_holds(
                stale_holds(self.store), offset=0, budget=room, min_rows=0
            )
        return replace(
            resp,
            body=resp.body + "\n".join(["", *holds]).rstrip("\n") + trailer,
        )

    def _list_summary(
        self,
        tags: list[str],
        *,
        exclude_tags: list[str] | None,
        total: int,
        past_page: int,
        id_min: int | None = None,
        id_max: int | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
    ) -> str:
        """``N open · M older than 3d · oldest grX (D days) · K more past this page``."""
        line = age_summary(
            self.store,
            tags,
            exclude_tags=exclude_tags,
            total=total,
            id_min=id_min,
            id_max=id_max,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
        )
        if past_page > 0:
            line += f" · {past_page} more past this page"
        return line

    def _list_row_marks(self, refs: list[Ref]) -> dict[int, str]:
        """gr520909: an old unpicked gripe's row shows ``unpicked Nd``."""
        return {
            rid: f"unpicked {d}d"
            for rid, d in gf.stale_unpicked(self.store, refs).items()
        }

    def _parked_list_view(self, *, page: int, size: int) -> Response:
        """``id='/parked'``: parked gripes with their wake condition and
        how long they've been parked (gr543711)."""
        from precis.utils.handle_registry import try_format
        from precis.utils.parked import describe_until

        total = self.store.count_refs(kind=self.kind, tags=[PARKED_STATUS_TAG])
        refs = self.store.list_refs(
            kind=self.kind,
            tags=[PARKED_STATUS_TAG],
            order_by="updated_asc",
            limit=size,
            offset=(page - 1) * size,
        )
        now = datetime.now(UTC)
        lines = [
            f"# {total} parked {self._sense()} entr"
            f"{'y' if total == 1 else 'ies'} (until + parked age)"
        ]
        for r in refs:
            until = (r.meta or {}).get("until") or {}
            days: int | None = None
            raw_at = until.get("parked_at")
            if isinstance(raw_at, str):
                try:
                    days = (now - datetime.fromisoformat(raw_at)).days
                except ValueError:
                    days = None
            handle = try_format(self.kind, r.id) or str(r.id)
            first = (r.title or "").split("\n", 1)[0].strip()[:80]
            age = f"{days}d" if days is not None else "?"
            lines.append(
                f"{handle} · parked {age} · until {describe_until(until)}"
                + (f" · {first}" if first else "")
            )
        if not refs:
            lines.append("no parked gripes")
        if total > page * size:
            lines.append(
                f"next page: get(kind='gripe', id='/parked', "
                f"args={{'page': {page + 1}, 'page_size': {size}}})"
            )
        lines.append(
            "unpark: tag(kind='gripe', id=<id>, add=['STATUS:open']) — "
            "the gripe_parked cadence flips met conditions on its own"
        )
        return Response(body="\n".join(lines), result_count=len(refs))

    def _fold_project_arg(
        self,
        project: str,
        tags: list[str] | None,
        excluded: list[str],
    ) -> tuple[list[str] | None, list[str]]:
        """``args={'project': '<slug>'}`` (gr543639): a non-default
        value pins its ``project:<slug>`` tag; the ``precis`` default
        excludes every *other* ``project:<slug>`` in use — an untagged
        gripe reads as the default, so a tag pin would miss it."""
        slug = _project_slug(project)
        if slug is None:
            raise BadInput(
                f"args={{'project': {project!r}}} normalises to no slug",
                next=f"search(kind={self.kind!r}, args={{'project': 'catpath'}})",
            )
        if slug != _DEFAULT_PROJECT:
            return [*(tags or []), f"{_PROJECT_TAG_PREFIX}{slug}"], excluded
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT t.value FROM tags t "
                "WHERE t.namespace = 'OPEN' AND t.value LIKE %s "
                "AND t.value <> %s",
                (f"{_PROJECT_TAG_PREFIX}%", f"{_PROJECT_TAG_PREFIX}{slug}"),
            ).fetchall()
        return tags, [*excluded, *(str(r[0]) for r in rows)]

    # ── put: create or append-comment ───────────────────────────────

    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        # ``body=`` shares the prose slot with ``text=`` the same way
        # todo put documents the split (gr515699): ``text=`` is the
        # title / first line, ``body=`` the details — joined below so
        # the todo shape files identically here. ``body=`` alone is the
        # whole prose (the old body→text alias behaviour).
        body: str | None = None,
        title: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        prio: int | None = None,
        # ``args={'new': True}`` bypasses theme merging; ``args=
        # {'observation': True}`` files the gripe already closed. Both are
        # create-only keys — the dispatcher flattens args= into kwargs.
        new: bool | None = None,
        observation: bool | None = None,
        # ``args={'project': '<slug>'}`` — which repo/project the gripe
        # is against (gr543639). Written as the open ``project:<slug>``
        # tag only when given; omitted reads as the ``precis`` default,
        # which triage may correct (a carried tag is filer-set and
        # never overridden).
        project: str | None = None,
        # ``args={'until': …}`` (dict or shorthand) — the STATUS:parked
        # wake condition (gr543711); carried to the tag leg / create via
        # ``_PUT_UNTIL``.
        until: dict[str, Any] | str | None = None,
        # ``args={'stage': '<slug>'}`` — comment-path only: the comment
        # is a pipeline-stage ledger entry (gr595551), stamped
        # ``meta.stage``; the put then rebuilds the mutable
        # current-state summary (``meta.summary``).
        stage: str | None = None,
        # Blind-retry dedupe (gr658432): on a filing the key stamps
        # ``meta.idem_key`` on the minted ref (a same-key retry returns
        # the first gripe); on ``id=N + text`` it dedupes the appended
        # comment instead.
        idem_key: str | None = None,
        **_kw: Any,
    ) -> Response:
        # ``text=`` + ``body=`` join as first line + details (the todo
        # split, gr515699); ``body=`` alone is the whole prose.
        if isinstance(body, str) and body.strip():
            body = body.strip()
            head = (text or "").strip()
            text = f"{head}\n\n{body}" if head else body
        # A gripe's title is the first line of its body, so ``title=`` is
        # sugar for prepending it (skipped when text already leads with it).
        # An over-limit title= files like text=-only: the stored title is
        # the same ellipsis-marked derived cut, never a refusal (gr528151).
        if title is not None and id is None and title.strip():
            title = title.strip()
            existing = (text or "").strip()
            if not existing.startswith(title):
                text = f"{title}\n\n{existing}" if existing else title
        # automated writers cannot rephrase: mask here; agent verb calls are
        # refused at the dispatch boundary (runtime/dispatch.py)
        text = mask_secrets(text)
        # Near-miss PRIO spellings (PRIO:medium) are read as canonical and
        # named on the reply's first line (gr494831 step 2); same for
        # near-miss STATUS values ('STATUS:closed' → 'STATUS:done',
        # gr508686). Runs here so create and comment paths share it —
        # the comment path's tag leg re-aliases harmlessly on the
        # already-canonical list.
        if id is None:
            from precis.filing_origin import current_filed_by
            from precis.utils.gripe_origin_class import classify_origin

            origin_class = classify_origin(
                tags or (), text or "", current_filed_by(self.store.pool)
            )
            if origin_class and not any(
                t.startswith("origin-class:") for t in (tags or ())
            ):
                tags = [*(tags or []), f"origin-class:{origin_class}"]
        tags, readings = alias_prio_tags(tags)
        tags, status_readings = alias_status_tags(tags, kind=self.kind)
        readings += status_readings
        # args={'project': '<slug>'} → the open ``project:<slug>`` tag.
        # Any slug normalises (an unknown project is allowed — triage
        # sorts out a wrong guess); unusable input refuses rather than
        # filing bare.
        project_tag: str | None = None
        if project is not None and str(project).strip():
            slug = _project_slug(project)
            if slug is None:
                raise BadInput(
                    f"args={{'project': {project!r}}} normalises to no slug",
                    next=(
                        f"put(kind={self.kind!r}, text='...', "
                        "args={'project': '<repo-slug>'})"
                    ),
                )
            project_tag = f"{_PROJECT_TAG_PREFIX}{slug}"
        if until is not None and PARKED_STATUS_TAG not in {
            t.strip() for t in (tags or ())
        }:
            raise BadInput(
                "args={'until': …} pairs only with tags=['STATUS:parked'] — "
                "it is the parked wake condition, stored as meta.until",
                next=(
                    f"put(kind={self.kind!r}, id=<id>, tags=['STATUS:parked'], "
                    "args={'until': <condition>})"
                ),
            )
        # id-presence is what actually dispatches create-vs-comment; an
        # explicit mode= is accepted only as a redundant-but-unambiguous
        # confirmation of that ('create' <-> no id=, 'comment' <-> id=<n>)
        # and rejected as a mismatch otherwise (gr338441). Validated once,
        # up front, so both branches below can treat mode= as already
        # settled and never forward it past this point.
        if mode is not None:
            self._validate_put_mode(id=id, mode=mode)
        # ``args={'stage': '<slug>'}`` marks a comment as a pipeline-stage
        # ledger entry — a create is a body, not an entry, so it refuses
        # (gr595551).
        stage_slug: str | None = None
        if stage is not None:
            if id is None:
                raise BadInput(
                    "args={'stage': …} marks a stage entry on an existing "
                    f"{self._sense()} — a new filing has no ledger to append to",
                    next=(
                        f"put(kind={self.kind!r}, id=<id>, text='<entry>', "
                        "args={'stage': 'triage'})"
                    ),
                )
            cand = str(stage).strip()
            if not gs.STAGE_SLUG_RE.match(cand):
                raise BadInput(
                    f"args['stage'] {stage!r} is not a slug (lowercase "
                    "letters, digits, '.', '_', '-')",
                    next=(
                        f"put(kind={self.kind!r}, id={id}, text='<entry>', "
                        "args={'stage': 'triage'})"
                    ),
                )
            stage_slug = cand
        if stage_slug is not None and (text is None or not text.strip()):
            raise BadInput(
                "args={'stage': …} marks a stage entry — the entry's text "
                "is required (the ledger row IS the text)",
                next=(
                    f"put(kind={self.kind!r}, id={id}, text='<entry>', "
                    f"args={{'stage': {stage_slug!r}}})"
                ),
            )
        # The stage-entry contract is anchor handles only (gr595551) —
        # a ``path``/``path::qual`` still in the text refuses rather
        # than landing raw; the pipeline's own writers mint before
        # they append, the agent mints the same pairs through
        # ``put(kind='alias')``.
        if stage_slug is not None and (locs := gs.extract_locations(text or "")):
            raise BadInput(
                "a stage entry carries an<N> handles only — "
                f"{', '.join(locs[:4])}{' …' if len(locs) > 4 else ''} "
                "would land raw",
                next=(
                    "mint each location's handle first — put(kind='alias', "
                    "args={'a': 'an<N>', 'b': '<path[::qual]>', 'rel': "
                    "'short-for'}) — then write the entry naming the "
                    "handles"
                ),
            )
        # ``put(id=N, text='...')`` appends a gripe_comment chunk —
        # the comment-append idiom for this kind. The base
        # NumericRefHandler.put rejects id-presence unconditionally
        # so we intercept before delegating.
        if id is not None:
            if self._is_ro():
                # The dispatch carve-out is create-only; a direct call
                # under agent_ro would die as Internal on the chunk
                # INSERT — name the one thing a ro run may do (gr516603).
                raise Denied(
                    "a read-only run can't comment on or tag an existing "
                    f"{self._sense()} — its gripe channel is create-only",
                    next=f"put(kind={self.kind!r}, text='your friction report')",
                )
            if new or observation:
                raise BadInput(
                    "args={'new': …}/{'observation': …} only apply when filing "
                    f"a new {self._sense()}, not commenting on id={id}",
                    next=f"put(kind={self.kind!r}, id={id}, text='your comment')",
                )
            if prio is not None:
                # Reject rather than silently drop — priority mutation on
                # an existing gripe goes through tag().
                raise BadInput(
                    f"prio= is not accepted when appending a {self._sense()} comment",
                    next=f"use tag(kind={self.kind!r}, id={id}, prio={prio})",
                )
            if project_tag is not None:
                # Same for the project axis — re-tagging an existing
                # gripe is a tag() call, not a comment-put arg.
                raise BadInput(
                    "project= is not accepted when appending a "
                    f"{self._sense()} comment",
                    next=f"tag(kind={self.kind!r}, id={id}, add=[{project_tag!r}])",
                )
            no_text = text is None or not text.strip()
            edges = (link, unlink, tags, untags)
            if no_text and mode is None and any(e is not None for e in edges):
                # put(id=N, link=…/tags=…) with no text= has one reading:
                # the edge/tag edit alone (prod 2026-10-15..16: three
                # link-only comment puts refused). Run exactly that, named.
                readings.append(
                    self._edges_only_reading(
                        id, link=link, unlink=unlink, rel=rel, tags=tags, untags=untags
                    )
                )
                with _PUT_UNTIL.bind(until), _translate_status_check():
                    resp = self._append_then_link(
                        None,
                        id=id,
                        link=link,
                        unlink=unlink,
                        rel=rel,
                        tags=tags,
                        untags=untags,
                        what="link/tag edit",
                    )
                return interpreted(resp, readings)
            if text is None or not text.strip():
                raise BadInput(
                    f"appending a comment to {self._sense()} id={id!r} requires text=",
                    next=(f"put(kind={self.kind!r}, id={id}, text='your comment')"),
                )
            # gr686283: a land resolution (``resolved:`` + a verify STATUS,
            # land_notify's one-call shape) on a gripe whose fix build is
            # still in flight files as ``landed (partial)``, STATUS
            # untouched — the factory lander demotes before writing, this
            # backstops the direct scripts/ship land and every other client.
            text, tags, open_build_reading = self._demote_open_build_resolution(
                id=id, text=text, tags=tags
            )
            if open_build_reading:
                readings.append(open_build_reading)
            untags = self._drop_answered_ask(
                id, text=text, tags=tags, untags=untags, readings=readings
            )
            # link=/unlink=/rel= and tags=/untags= ride along: comment +
            # edge/tag edit in one transaction (comment-then-close is one
            # put, not reject + re-put + tag(); gr484232). The tag edit is
            # this kind's own tag() — the same STATUS guards apply.
            entry_meta = (
                {gs.STAGE_META_KEY: stage_slug} if stage_slug is not None else None
            )
            if comment_meta := _PUT_COMMENT_META.get():
                entry_meta = {**(entry_meta or {}), **comment_meta}
            with _PUT_UNTIL.bind(until), _translate_status_check():
                resp = self._append_then_link(
                    lambda: self._append_comment(
                        id=id, text=text, meta=entry_meta, idem_key=idem_key
                    ),
                    id=id,
                    link=link,
                    unlink=unlink,
                    rel=rel,
                    tags=tags,
                    untags=untags,
                    what=f"{self._sense()} comment",
                )
            if stage_slug is not None:
                resp = self._summary_rebuild_reply(resp, id=id)
            return interpreted(resp, readings)
        # Read-scoped create (write:none, --read-only, agent_ro — the
        # dispatch carve-out is what let this put reach the handler): the
        # channel is text-only. Refuse — don't strip — every
        # write-shaping arg: the run should learn the one call shape it
        # can make, and "filed" must never mean "filed with different
        # tags than you asked" (gr516603 review; since gr512233 every
        # read scope gets this channel, not only the env deny — and
        # ``_is_ro`` adds the per-call grants probe, so an
        # ``agent_ro`` run that never recorded a boot verdict is refused
        # here too instead of failing downstream).
        if self._is_ro():
            non_text = [
                name
                for name, val in (
                    ("tags", tags),
                    ("untags", untags),
                    ("link", link),
                    ("unlink", unlink),
                    ("rel", rel),
                    ("prio", prio),
                    ("new", new),
                    ("observation", observation),
                    ("project", project_tag),
                )
                if val
            ]
            if non_text:
                raise Denied(
                    "a read-only run's gripe channel takes text= only — "
                    f"{', '.join(non_text)} needs a write-capable run",
                    next=f"put(kind={self.kind!r}, text='your friction report')",
                )
        if project_tag is not None:
            tags = [*(tags or []), project_tag]
        # Observation (gr514477 batch): file already closed. The auto-close
        # goes through the same resolved-comment + tag path as a manual
        # close, so the close gate applies unchanged.
        if observation:
            self._reject_mutating_put(
                id=None, mode=None, untags=untags, unlink=unlink, rel=rel, link=link
            )
            with (
                _PUT_PRIO.bind(validate_prio(prio)),
                _PUT_UNTIL.bind(until),
                _translate_status_check(),
            ):
                if idem_key is not None:
                    resp = self._run_idempotent(
                        idem_key,
                        lambda: self._create_observation(
                            text=text, tags=tags, link=link, rel=rel
                        ),
                    )
                else:
                    resp = self._create_observation(
                        text=text, tags=tags, link=link, rel=rel
                    )
            return interpreted(resp, readings)
        # Recurring-theme merge (gripe-ux batch, Reto 2026-10-24): a filing
        # hitting exactly one registered theme can join a scope-matched live
        # ``theme:<slug>`` keeper as a '+1' comment instead of minting a
        # duplicate ref; with no live keeper the new gripe takes the tag
        # and becomes it. Filers never search first — matching lives here.
        # A read-only filing skips the merge entirely: the '+1' would be a
        # comment INSERT on someone else's ref — exactly the write
        # ``agent_ro`` lacks (gr516603; filers file, triage dedups).
        # gr599069 guards: both operations require ``keeper_mint_match``,
        # and a ``thread:<slug>`` filing
        # only ever joins a keeper inside that same thread — a weak or
        # cross-thread match files standalone, untagged.
        # A keyed filing holds its (kind, key) advisory lock across the
        # replay lookup, theme routing AND the write (td659660 review of
        # gr658432): released early, a concurrent same-key call could mint
        # the keeper in the gap — the retry then routed into
        # ``_merge_into_keeper``, whose prio= refusal fires before the key
        # recheck — or merged into a keeper that then closed, sending the
        # retry down the create path where ``_run_idempotent``'s ref-only
        # lookup misses the merge comment and double-files. Held for the
        # whole scope, the second caller blocks on the lock until the
        # first filing commits, then ``_keyed_filing`` answers it.
        if idem_key is not None and not self._is_ro():
            key = normalize_key(idem_key, kind=self.kind)
            # ``_translate_status_check`` outermost: the deferred STATUS
            # trigger fires at THIS transaction's commit, past the inner
            # scopes inside ``_routed_filing``.
            with _translate_status_check(), self.store.atomic() as conn:
                conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (idem_lock_key(f"{self.kind}:{key}"),),
                )
                replay = self._keyed_filing(conn, key)
                if replay is not None:
                    return interpreted(replay, readings)
                resp = self._routed_filing(
                    text=text,
                    tags=tags,
                    untags=untags,
                    link=link,
                    unlink=unlink,
                    rel=rel,
                    prio=prio,
                    new=new,
                    until=until,
                    idem_key=key,
                )
            return interpreted(resp, readings)
        resp = self._routed_filing(
            text=text,
            tags=tags,
            untags=untags,
            link=link,
            unlink=unlink,
            rel=rel,
            prio=prio,
            new=new,
            until=until,
            # A keyed read-only filing reaches create with its key — it
            # never merges, so ``_run_idempotent``'s own lock+lookup is
            # the whole dedupe it needs.
            idem_key=idem_key,
        )
        return interpreted(resp, readings)

    def _routed_filing(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        untags: list[str] | None,
        link: str | None,
        unlink: str | None,
        rel: str | None,
        prio: int | None,
        new: bool | None,
        until: dict[str, Any] | str | None,
        idem_key: str | None,
    ) -> Response:
        """Theme-route a new filing: merge into the live keeper, else mint.

        A keyed put runs this inside its (kind, key) advisory-lock
        ``atomic()`` scope — the nested ``atomic()``/``tx()`` checkouts
        here join it as savepoints, so routing and the write commit or
        roll back as one unit under the lock.
        """
        matched: list[str] = [] if (new or self._is_ro()) else match_themes(text or "")
        note = ""
        if len(matched) == 1:
            slug = matched[0]
            from precis.utils.thread_files import THREAD_TAG_PREFIX

            threads = sorted(
                t for t in tags or () if t.lower().startswith(THREAD_TAG_PREFIX)
            )
            keeper, suggestion = self._theme_keepers(slug, tags or [], threads)
            strong_match = keeper_mint_match(text or "", slug)
            merge_eligible = (
                strong_match
                and len(text or "") <= 1500
                and not re.search(
                    r"^\s*spec:", text or "", re.IGNORECASE | re.MULTILINE
                )
            )
            if keeper is not None and merge_eligible:
                with _PUT_UNTIL.bind(until), _translate_status_check():
                    return self._merge_into_keeper(
                        keeper,
                        slug,
                        text=text,
                        prio=prio,
                        link=link,
                        unlink=unlink,
                        rel=rel,
                        tags=tags,
                        untags=untags,
                        idem_key=idem_key,
                    )
            if threads and keeper is None:
                # The theme never took root in this thread — neither
                # merge nor mint (gr599069).
                note = (
                    f"matched theme {slug} but it has no live keeper in "
                    f"{', '.join(threads)} — filed separately (no theme tag)"
                )
                if suggestion is not None:
                    note = (
                        f"matched theme {slug} but the thread keeper has a different "
                        "project or cluster — filed separately (no theme tag)"
                    )
            elif keeper is None and strong_match:
                tags = [*(tags or []), f"{THEME_TAG_PREFIX}{slug}"]
                note = (
                    f"tagged {THEME_TAG_PREFIX}{slug} — no live keeper in this scope, "
                    "so this gripe is now the theme keeper; later matching "
                    "filings in its project and cluster can merge as '+1' comments"
                )
            else:
                note = (
                    f"matched theme {slug} — filed separately (no theme tag): "
                    "weak match or standalone filing does not merge or mint a keeper"
                )
            if keeper is None and suggestion is not None and merge_eligible:
                from precis.utils.handle_registry import format_handle

                handle = format_handle(self.kind, suggestion)
                note += (
                    f"\nPossible duplicate: {handle} (theme {slug}; "
                    "project or cluster differs). Review before merging."
                )
        elif len(matched) > 1:
            note = f"matched themes: {', '.join(matched)} — filed separately (no merge)"
        # Create path: plumb a create-time ``prio=`` into ``_create`` via a
        # request-scoped slot (``_PUT_PRIO``, as todo does — the base put's
        # signature stays untouched). The ``PRIO:`` tag alias keeps working;
        # the explicit kwarg wins.
        with (
            _PUT_PRIO.bind(validate_prio(prio)),
            _PUT_UNTIL.bind(until),
            _translate_status_check(),
        ):
            resp = super().put(
                # Already validated above (mode='create' or None here — a
                # mismatch raised before we got this far); the base put()
                # rejects any non-None mode= outright, so don't forward it.
                mode=None,
                text=text,
                tags=tags,
                untags=untags,
                link=link,
                unlink=unlink,
                rel=rel,
                idem_key=idem_key,
            )
        if note:
            resp = replace(resp, body=f"{resp.body}\n{note}")
        return resp

    @staticmethod
    def _theme_scope(tags: Iterable[str]) -> tuple[set[str], set[str]]:
        projects = set()
        clusters = set()
        for tag in tags:
            axis, _, value = tag.strip().removeprefix("OPEN:").lower().partition(":")
            if axis == "project":
                projects.add(value)
            elif axis == "cluster":
                clusters.add(value)
        return projects or {_DEFAULT_PROJECT}, clusters

    def _theme_keepers(
        self,
        slug: str,
        filing_tags: list[str],
        threads: list[str],
    ) -> tuple[int | None, int | None]:
        """Find the oldest compatible live keeper and a fallback suggestion.

        Thread-tagged filings consider only keepers in those threads
        (gr599069). Untagged projects use the gripe queue's precis default.
        """
        theme_tag = f"{THEME_TAG_PREFIX}{slug}"
        exclude_tags = sorted(_OPEN_EXCLUDED_TAGS)
        candidates: set[int] = set()
        scopes: list[str | None] = [*threads] if threads else [None]
        for scope in scopes:
            want = [theme_tag] if scope is None else [theme_tag, scope]
            refs = self.store.list_refs(
                kind=self.kind,
                tags=want,
                exclude_tags=exclude_tags,
                limit=None,
            )
            candidates.update(r.id for r in refs)
        ordered = sorted(candidates)
        tags_by_ref = self.store.ref_tags_bulk(ordered)
        filing_scope = self._theme_scope(filing_tags)
        for ref_id in ordered:
            candidate_scope = self._theme_scope(
                value
                for namespace, value in tags_by_ref.get(ref_id, ())
                if namespace == "OPEN"
            )
            if candidate_scope == filing_scope:
                return ref_id, None
        return None, ordered[0] if ordered else None

    def _keyed_filing(self, conn: Any, key: str) -> Response | None:
        """What ``key`` already filed: a minted ref, or a '+1' merge comment.

        A merge stores the key only on its comment chunk (the keeper is not
        the filing's own ref), so the lookup spans every live ref of the
        kind — the keeper may have closed since.
        """
        from precis.utils.handle_registry import format_handle

        existing = ref_id_for_key(conn, self.kind, key)
        if existing is not None:
            return Response(
                body=(
                    f"existing {self._sense()} "
                    f"{format_handle(self.kind, existing)} for "
                    f"idem_key={key!r} (returning that id instead "
                    "of creating a duplicate)"
                ),
                ref_id=existing,
                reused=True,
            )
        row = conn.execute(
            "SELECT c.ref_id FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
            "WHERE r.kind = %s AND r.retired_at IS NULL AND c.chunk_kind = %s "
            "AND c.meta->>'idem_key' = %s AND c.meta->>%s = 'true' "
            "ORDER BY c.chunk_id DESC LIMIT 1",
            (self.kind, _COMMENT_KIND, key, _MERGE_FILING_META),
        ).fetchone()
        if row is None:
            return None
        return Response(
            body=(
                f"existing +1 comment on {format_handle(self.kind, int(row[0]))} "
                f"for idem_key={key!r} (returning it instead of appending "
                "a duplicate)"
            ),
            ref_id=int(row[0]),
            reused=True,
        )

    @staticmethod
    def _merge_comment(text: str | None) -> str:
        """``+1 (<first line>): <filed text>`` — the merge comment shape.

        The parenthetical is the gist for a multi-line filing; on a
        single-line filing it would repeat the whole text verbatim, so
        it is dropped (gr515447).
        """
        from precis.handlers._gripe_title import first_line

        body = (text or "").strip()
        src = first_line(body)
        if src == body:
            return f"+1: {body}"
        if len(src) > 100:
            src = src[:99].rstrip() + "…"
        return f"+1 ({src}): {body}"

    def _merge_into_keeper(
        self,
        keeper: int,
        slug: str,
        *,
        text: str | None,
        prio: int | None,
        link: str | None,
        unlink: str | None,
        rel: str | None,
        tags: list[str] | None,
        untags: list[str] | None,
        idem_key: str | None = None,
    ) -> Response:
        """Fold a theme-matched filing into its keeper as a ``+1`` comment.

        Caller links ride onto the keeper in one transaction. Tags and
        untags are recorded only in the comment: a repeat sighting must
        not change the keeper's classification. ``prio=`` has no comment
        carrier — refuse it naming the direct ``tag()`` door. ``idem_key`` dedupes the appended
        comment, and short-circuits to the ref when the key's first call
        minted the keeper itself.
        """
        if prio is not None:
            raise BadInput(
                f"this filing merges into {self._sense()} id={keeper}; prio= "
                "is not accepted on a +1 comment",
                next=f"tag(kind={self.kind!r}, id={keeper}, prio={prio})",
            )
        from precis.utils.handle_registry import format_handle

        route: list[dict[str, Any]] | None = None
        if self.kind == "gripe" and "project:memory" in (tags or ()):
            from precis.tool_ledger import memory_route

            route = memory_route(self.store)
        key = normalize_key(idem_key, kind=self.kind) if idem_key is not None else None
        with self.store.atomic() as conn:
            if key is not None:
                # Lost the race to a concurrent same-key filing: take the
                # create path's (kind, key) lock, then re-check.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (idem_lock_key(f"{self.kind}:{key}"),),
                )
                replay = self._keyed_filing(conn, key)
                if replay is not None:
                    return replay
            resp = self._append_then_link(
                lambda: self._append_comment(
                    id=keeper,
                    text=(
                        self._merge_comment(text)
                        + (f"\nFiling tags: {tags!r}" if tags else "")
                        + (f"\nFiling untags: {untags!r}" if untags else "")
                    ),
                    meta={_MERGE_FILING_META: "true"} if key is not None else None,
                    idem_key=key,
                ),
                id=keeper,
                link=link,
                unlink=unlink,
                rel=rel,
                tags=None,
                untags=None,
                what=f"{self._sense()} comment",
            )
            if route is not None:
                # A keeper's single route describes its newest filing.
                with self.store.tx() as tx_conn:
                    self.store.update_ref(
                        keeper, meta_patch={"route": route}, conn=tx_conn
                    )
        number = re.search(r"comment (\d+)", resp.body)
        assert number is not None, resp.body
        retry = retry_call(
            "put",
            kind=self.kind,
            text=text,
            tags=tags,
            untags=untags,
            link=link,
            unlink=unlink,
            rel=rel,
            new=True,
        )
        return replace(
            resp,
            body=(
                f"NOT filed as a new gripe: merged into {format_handle(self.kind, keeper)} "
                f"(theme {slug}) as comment {number[1]}.\n"
                f"next: {retry}\n{resp.body}"
            ),
        )

    def _create_observation(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None,
    ) -> Response:
        """File a gripe already closed: ``observation`` tag + ``STATUS:done``.

        The close is *not* a gate bypass: after the insert a real
        ``resolved:`` comment is appended and ``STATUS:done`` goes through
        this kind's own ``tag()`` — ``_require_resolved_comment`` sees its
        comment exactly as it would on a manual close.
        """
        if self._is_ro():
            raise BadInput(
                "a read-only run can't file an already-closed gripe — the "
                "resolved comment + STATUS:done writes need a write-capable role",
                next=(
                    f"put(kind={self.kind!r}, text='...') — it files open; "
                    "triage closes it"
                ),
            )
        created = self._insert_gripe(
            text=text, tags=[*(tags or []), "observation"], link=link, rel=rel
        )
        resp = self._append_then_link(
            lambda: self._append_comment(
                id=created.ref_id,
                text="resolved: observation, auto-closed at filing",
            ),
            id=created.ref_id,
            link=None,
            unlink=None,
            rel=None,
            tags=["STATUS:done"],
            untags=None,
            what=f"{self._sense()} comment",
        )
        return interpreted(
            Response(
                body=(
                    f"created {self.kind} id={created.ref_id} (STATUS:done, "
                    "observation) — auto-closed at filing.\n"
                    f"{resp.body}\n"
                    f"list: search(kind={self.kind!r}, tags=['observation'], "
                    "status='*'); reopen: "
                    f"tag(kind={self.kind!r}, id={created.ref_id}, "
                    "add=['STATUS:open'], remove=['STATUS:done'])"
                ),
                ref_id=created.ref_id,
            ),
            created.readings,
        )

    def _edges_only_reading(
        self,
        id: str | int,
        *,
        link: str | None,
        unlink: str | None,
        rel: str | None,
        tags: list[str] | None,
        untags: list[str] | None,
    ) -> str:
        """``put(kind='gripe', id=N) with no text= read as link(…) + tag(…)``."""
        calls: list[str] = []
        target = link if link is not None else unlink
        if target is not None:
            remove = ", mode='remove'" if link is None else ""
            rel_part = f", rel={rel!r}" if rel is not None else ""
            calls.append(
                f"link(kind={self.kind!r}, id={id!r}, target={target!r}{remove}{rel_part})"
            )
        if tags is not None or untags is not None:
            ops = [f"add={tags!r}"] if tags is not None else []
            ops += [f"remove={untags!r}"] if untags is not None else []
            calls.append(f"tag(kind={self.kind!r}, id={id!r}, {', '.join(ops)})")
        return (
            f"put(kind={self.kind!r}, id={id!r}) with no text= read as "
            + " + ".join(calls)
        )

    def _drop_answered_ask(
        self,
        id: str | int,
        *,
        text: str,
        tags: list[str] | None,
        untags: list[str] | None,
        readings: list[str],
    ) -> list[str] | None:
        """The write answers the pending ask → shed ``reto:ask`` in the
        same write (gr633674, widened gr633601): a ``Reto <date>:``
        ruling comment lands (the ruling holds wherever the gripe sits,
        not only on ``needs_spec``), or STATUS tags move a
        ``needs_spec`` gripe anywhere else — its spec-wait is over and
        the ask leaves the owner's decision queue with it."""
        ruling = _RETO_RULING_RE.match(text) is not None
        new = [t.strip() for t in tags or () if t.strip().startswith("STATUS:")]
        if not ruling and (not new or "STATUS:needs_spec" in new):
            return untags
        ref_id = self._coerce_id(id)
        held = {str(t) for t in self.store.tags_for(ref_id)}
        if "reto:ask" not in held or "reto:ask" in (untags or ()):
            return untags
        if not ruling and "STATUS:needs_spec" not in held:
            return untags
        readings.append(
            "Reto ruling: also removed reto:ask"
            if ruling
            else "off needs_spec: also removed reto:ask"
        )
        return [*(untags or []), "reto:ask"]

    def _validate_put_mode(self, *, id: str | int | None, mode: str) -> None:
        """Check an explicit ``put`` ``mode=`` against reality.

        ``mode=`` is never required — id-presence alone dispatches
        create-vs-comment. When a caller passes it anyway, it must agree
        with what id= already selected: ``'create'`` pairs with no id=,
        ``'comment'`` pairs with id=<n>. Anything else (an unknown value,
        or a value that names the wrong branch) is ``BadInput`` naming
        both accepted forms and the real dispatch rule.
        """
        require_mode(spec=self.spec, verb="put", mode=mode)
        expected = "create" if id is None else "comment"
        if mode != expected:
            raise BadInput(
                f"put(kind={self.kind!r}, mode={mode!r}) does not match "
                f"id={id!r} — id-presence selects the branch, not mode=: "
                "mode='create' pairs with no id= (files a new gripe), "
                "mode='comment' pairs with id=<n> (appends a comment to it)",
                next=(
                    f"put(kind={self.kind!r}, text='...')"
                    if id is None
                    else f"put(kind={self.kind!r}, id={id}, text='...')"
                ),
            )

    # ── tag: sync a PRIO: alias into the canonical prio column ───────

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        add: list[str] | None = None,
        remove: list[str] | None = None,
        prio: int | None = None,
        reason: str | None = None,
        # ``meta={'until': …}`` / ``until=`` — the STATUS:parked wake
        # condition (gr543711); refused on every other add.
        meta: dict[str, Any] | None = None,
        until: dict[str, Any] | str | None = None,
        **_kw: Any,
    ) -> Response:
        # Near-miss PRIO spellings are read as canonical, named in the reply.
        add, readings = alias_prio_tags(add)
        # Same for near-miss STATUS values — 'STATUS:closed'/'resolved'
        # read as 'STATUS:done' (gr508686's top caller-error family), so
        # the refusal that still fires is the real protocol one (the
        # ``resolved:``-comment guard).
        add, status_readings = alias_status_tags(add, kind=self.kind)
        readings += status_readings
        readings = [*readings, *self._check_thread_tags(add, id=id)]
        holding = any(_is_hold_tag(t) for t in add or ())
        if holding and not (reason or "").strip():
            raise BadInput(
                "hold:no-dispatch needs a reason: who holds the gripe, why, "
                "and until when — a bare hold outlives its cause",
                next=(
                    f"tag(kind={self.kind!r}, id={id}, add=['hold:no-dispatch'], "
                    "reason='<why held, by whom, review by YYYY-MM-DD>')"
                ),
            )
        if holding and hold_review_date(reason or "") is None:
            # td765975 review: a nonblank reason with no review date still
            # lets a hold outlive its cause silently — the date is when the
            # hold comes back up for review (lifting stays a manual tag
            # remove), and the stale-hold listing displays it as its own
            # field.
            raise BadInput(
                "hold:no-dispatch needs a review date (YYYY-MM-DD) in "
                "reason= — the date is when the hold comes back up for "
                "review; lifting it stays a manual tag remove",
                next=(
                    f"tag(kind={self.kind!r}, id={id}, add=['hold:no-dispatch'], "
                    "reason='<why held, by whom, review by YYYY-MM-DD>')"
                ),
            )
        if holding and not hold_reason_has_why(reason or ""):
            # td765975 review: a deadline alone ('until 2026-12-01') says
            # when, not why — the reason must still explain the hold once
            # the date expression is removed.
            raise BadInput(
                "hold:no-dispatch needs the why as well as the until-when "
                "— reason= naming only a review date never says why the "
                "gripe is held",
                next=(
                    f"tag(kind={self.kind!r}, id={id}, add=['hold:no-dispatch'], "
                    "reason='<why held, by whom, review by YYYY-MM-DD>')"
                ),
            )
        park_until = self._resolve_parked_until(id, add, until=until, meta=meta)
        if isinstance(id, list):
            with _translate_status_check():
                resp = self._tag_batch(
                    id,
                    add=add,
                    remove=remove,
                    prio=prio,
                    reason=reason,
                    meta=meta,
                    until=until,
                    **_kw,
                )
            return interpreted(resp, readings)
        # ``PRIO:`` → the canonical prio column (which the backlog groomer
        # inherits onto the minted fix_gripe todo, so a human tagging a gripe
        # PRIO:high actually hastens its fix), stripped from the tag set like
        # quest/todo. A bare ``PRIO:*`` in remove clears the column back to
        # the sort-time default. An explicit ``prio=`` kwarg (declared at the
        # verb level alongside todo's) wins over the tag alias. Mirrors
        # QuestHandler.tag.
        prio = validate_prio(prio)
        # Every gripe carries exactly one STATUS (migration 0176's commit-time
        # trigger), so a bare STATUS remove would fail at commit as a raw
        # check_violation. Refuse it here with the replacement idiom instead.
        if any(t.startswith("STATUS:") for t in remove or ()) and not any(
            t.startswith("STATUS:") for t in add or ()
        ):
            raise BadInput(
                f"a {self._sense()} always has one STATUS; it cannot be removed",
                next=(
                    f"replace it: tag(kind={self.kind!r}, id={id}, "
                    "add=['STATUS:wontfix']) — a STATUS add displaces the old value"
                ),
            )
        add, claim_reading = self._claim_status(id, add, remove)
        if claim_reading:
            readings = [*readings, claim_reading]
        self._require_resolved_comment(id, add)
        add, prio_from_tag = split_prio(add)
        clear_prio = False
        if remove:
            kept = [t for t in remove if prio_tag_int(t) is None]
            clear_prio = len(kept) != len(remove)
            remove = kept or None
        if prio is None:
            prio = prio_from_tag
        if prio is not None or clear_prio:
            ref_id = self._coerce_id(id)
            self._resolve_live_ref(ref_id)
            self.store.set_prio(ref_id, prio)
            if not add and not remove:
                # Only a prio write happened — the base tag() would reject an
                # otherwise-empty call.
                shown = (
                    f"prio={prio_display(prio)}" if prio is not None else "prio=cleared"
                )
                # The prio write above committed on its own connection; the
                # gr504803 audit row lands right after it.
                self._record_tag_reason(ref_id, reason)
                return interpreted(
                    Response(body=f"set {shown} on {self._sense()} id={ref_id}"),
                    readings,
                )
        # gr633601: leaving ``needs_spec`` sheds ``reto:ask`` in the same
        # write — the spec-wait is over, so the pending ask leaves the
        # owner's decision queue with it. The tag-verb twin of the put
        # path's :meth:`_drop_answered_ask`; batch ids skip the read (the
        # same remove would apply to non-qualifying refs too).
        adds = {t.strip() for t in add or ()}
        if (
            any(t.startswith("STATUS:") for t in adds)
            and "STATUS:needs_spec" not in adds
            and "reto:ask" not in adds
            and "reto:ask" not in {t.strip() for t in remove or ()}
        ):
            held = {str(t) for t in self.store.tags_for(self._coerce_id(id))}
            if {"STATUS:needs_spec", "reto:ask"} <= held:
                remove = [*(remove or []), "reto:ask"]
        # ``_HOLD_REASON`` lets ``_after_tag_mutation`` write the ``hold``
        # event inside the tag edit's own transaction — a batch re-entry
        # through ``_tag_batch`` writes it once per id, and a refusal
        # deeper in the edit never leaves a reason row orphaned (td765975).
        with (
            _PARK_UNTIL.bind(park_until),
            _HOLD_REASON.bind(reason),
            _translate_status_check(),
        ):
            return interpreted(
                super().tag(id=id, add=add, remove=remove, reason=reason, **_kw),
                readings,
            )

    def _check_thread_tags(
        self, tags: list[str] | None, *, id: object = "<id>", create: bool = False
    ) -> list[str]:
        """Refuse a ``thread:<slug>`` tag naming no thread file. The closed
        list is :func:`precis.utils.thread_files.thread_slugs`; a process
        without the thread files passes the tag unchecked and says so (the
        returned reading). ``create=True`` (the ``put`` create path) makes
        the refusal's ``next=`` a corrected put — ``tag()`` on an id the
        refused put never minted is a dead end (gr503548)."""
        from precis.utils.thread_files import (
            THREAD_TAG_PREFIX,
            thread_slugs,
            threads_dir,
        )

        named = sorted(
            {
                t.lower()[len(THREAD_TAG_PREFIX) :]
                for t in tags or ()
                if t.lower().startswith(THREAD_TAG_PREFIX)
            }
        )
        if not named:
            return []
        slugs = thread_slugs()
        if slugs is None:
            return ["thread tag not checked: no docs/backlog/threads in this checkout"]
        unknown = [s for s in named if s not in slugs]
        if unknown:
            slug = unknown[0]
            sorted_slugs = sorted(slugs)
            close = difflib.get_close_matches(slug, sorted_slugs, n=3, cutoff=0.6)
            if not close:
                # Nothing near at the usual cutoff — still name the top
                # candidates so the refusal always lists live slugs
                # (gr506766: 'graph-gardener' had no >=0.6 neighbour and the
                # agent saw only the bare "unknown thread" text).
                close = difflib.get_close_matches(slug, sorted_slugs, n=3, cutoff=0.0)
            cause = (
                f"unknown thread {slug!r}: a thread tag names a "
                "docs/backlog/threads/<slug>.md file"
            )
            if close:
                cause += f"; nearest: {', '.join(close)}"
            backlog_dir = threads_dir().parent
            item = slug if (backlog_dir / f"{slug}.md").is_file() else None
            if item is None and backlog_dir.is_dir():
                # Same door, fuzzier match — agents tag docs/backlog/<slug>.md
                # *item* names, often clipped ('graph-gardener' for
                # 'graph-gardener-value', gr506766).
                near_item = difflib.get_close_matches(
                    slug,
                    [p.stem for p in backlog_dir.glob("*.md")],
                    n=1,
                    cutoff=0.6,
                )
                if near_item:
                    item = near_item[0]
            if item is not None:
                # docs/backlog/<slug>.md is a planned-work item, not a
                # thread — agents tag item slugs (gr503548: graph-gardener,
                # memory-graph, gardener-value). Name the link door with a
                # target that resolves (gr516697): the old
                # 'md:main/docs/backlog/<item>.md' hint could never — md is
                # a DB-free index kind, its ids are get/search-only.
                cause += (
                    f"; {item!r} is a backlog item, not a thread — "
                    "threads are docs/backlog/threads/*.md; "
                    f"{self._backlog_item_link_hint(backlog_dir, item)} "
                    "and pick a thread from options"
                )
            fix = close[0] if close else "<slug>"
            if create:
                next_call = (
                    f"put(kind={self.kind!r}, title='<title>', text='...', "
                    f"tags=['{THREAD_TAG_PREFIX}{fix}'])"
                )
            else:
                shown = id if not isinstance(id, list) else "<id>"
                next_call = (
                    f"tag(kind={self.kind!r}, id={shown}, "
                    f"add=['{THREAD_TAG_PREFIX}{fix}'])"
                )
            raise BadInput(cause, options=sorted(slugs), next=next_call)
        return []

    def _backlog_item_link_hint(self, backlog_dir: Path, item: str) -> str:
        """The ``link=`` target that resolves for a backlog item file.

        ``docs/backlog/<item>.md`` is reachable through the DB-free
        ``md`` index kind for get/search — never for link (that kind
        carries no refs rows). The linkable form is the store-backed
        ``markdown`` kind's file slug: ``docs--backlog--<item>`` under
        the workspace root, ``<alias>/<slug>`` under a ``PRECIS_ROOTS``
        mirror. :func:`precis.utils.link_target.mint_lazy_link_target`
        mints the file's ref on first link, so the named call works in
        one step. Falls back to naming the rule when no live markdown
        handler can see the file (kind not mounted, or the file outside
        every configured root).
        """
        from precis.utils.md_parse import file_slug_from_path

        path = (backlog_dir / f"{item}.md").resolve()
        hub = getattr(self, "hub", None)
        md = hub.handler_for("markdown") if hub is not None else None
        if md is not None:
            roots: list[tuple[str | None, Any]] = [(None, md.root)]
            roots += [(alias, m.path) for alias, m in md.mirrors.items()]
            for alias, root in roots:
                try:
                    rel = path.relative_to(root.resolve())
                except ValueError:
                    continue
                try:
                    slug = file_slug_from_path(str(rel))
                except ValueError:
                    break
                target = f"markdown:{f'{alias}/' if alias else ''}{slug}"
                return f"link the item with link={target!r}"
        return (
            f"the item file docs/backlog/{item}.md is a file, not a "
            "corpus ref — where the markdown file kind is mounted its "
            "ref links as link='markdown:<file-slug>'"
        )

    def _comments(self, ref_id: int, ref: Ref | None = None) -> list[Any]:
        """Visible comments (hidden ones, per ``refs.meta``, are skipped)."""
        if ref is None:
            ref = self.store.get_ref(kind=self.kind, id=ref_id, include_deleted=True)
        hidden = tl.hidden_comments(ref) if ref is not None else set()
        return [
            c
            for c in self.store.chunks.list_chunks_for_ref(ref_id)
            if c.chunk_kind == _COMMENT_KIND and c.ord not in hidden
        ]

    def _newest_is_resolved(self, ref_id: int) -> bool:
        comments = self._comments(ref_id)
        for c in sorted(comments, key=lambda c: c.ord, reverse=True):
            # gr673558: a system wake line can land on top of
            # ``resolved:`` (a parent's close cascades to its parked
            # dependants); the gate reads the newest human/agent
            # comment, not the notice.
            if _is_system_wake(c):
                continue
            return c.text.lstrip().startswith(_RESOLVED_PREFIX)
        return False

    def _claim_status(
        self, id: str | int, add: list[str] | None, remove: list[str] | None
    ) -> tuple[list[str] | None, str | None]:
        """The ``claimed-by:`` lease drives STATUS (gr541800 ladder).

        Claiming takes the todo lease's CAS guard (``check_claim_takeover``)
        and moves a not-yet-claimed gripe (open / triaged / ready_for_fix)
        to ``fixing``; dropping the lease from a ``fixing`` gripe whose
        newest comment is not a ``resolved:`` returns it to ``triaged``.
        An explicit STATUS in ``add`` wins over both. Returns the (maybe
        extended) add list and the reading that names the rewrite.
        """
        from precis.todo import guards

        claims = [t for t in add or () if t.startswith(guards.CLAIM_PREFIX)]
        drops = [t for t in remove or () if t.startswith(guards.CLAIM_PREFIX)]
        if not claims and not drops:
            return add, None
        ref_id = self._coerce_id(id)
        self._resolve_live_ref(ref_id)
        if claims:
            guards.check_claim_takeover(
                self.store,
                ref_id,
                add,
                kind=self.kind,
                elsewhere=(
                    "pick another gripe from search(kind='gripe', status='triaged')"
                ),
            )
        if any(t.startswith("STATUS:") for t in add or ()):
            return add, None
        status = next(
            (
                str(t).split(":", 1)[1]
                for t in self.store.tags_for(ref_id)
                if str(t).startswith("STATUS:")
            ),
            "open",
        )
        if claims and status in _CLAIMABLE_STATUSES:
            return [*(add or []), "STATUS:fixing"], (
                f"claim: STATUS:{status} → STATUS:fixing (lease "
                f"{guards.CLAIM_TTL_HOURS}h)"
            )
        if (
            drops
            and not claims
            and status == "fixing"
            and not self._newest_is_resolved(ref_id)
        ):
            return [*(add or []), "STATUS:triaged"], (
                "lease dropped without a resolved: comment: "
                "STATUS:fixing → STATUS:triaged"
            )
        return add, None

    def _demote_open_build_resolution(
        self, *, id: str | int, text: str, tags: list[str] | None
    ) -> tuple[str, list[str] | None, str | None]:
        """gr686283, enforced server side: a land resolution — a
        ``resolved:`` comment plus a verify STATUS in the same put, the
        exact shape ``scripts/lib/land_notify.py`` posts for a
        ``scripts/ship`` land — files as ``landed (partial)`` with the
        STATUS dropped while the gripe's fix build is still in flight.

        The factory lander demotes before writing
        (``land_slice._deferred_notify``); this guard backstops every
        other client of the write surface, so a partial hand-landed part
        of a spec can no longer move a gripe to ``auto_verify`` while the
        factory build is running. A read fault demotes too — a false
        ``resolved:`` is the worse failure (the factory side's policy).
        Terminal closes (done/wontfix) are a deliberate act and stay
        unguarded. Returns ``(text, tags, reading)``; the reading names
        the demotion on the ack's ``interpreted:`` line.
        """
        verify_adds = [str(t) for t in (tags or ()) if str(t) in _VERIFY_STATUS_TAGS]
        if not verify_adds or not text.lstrip().startswith(_RESOLVED_PREFIX):
            return text, tags, None
        ref_id = self._coerce_id(id)
        try:
            roots = _fix_open_roots(self.store, [ref_id])
        except Exception:
            log.warning("gripe: open-build read failed (gr686283 guard)", exc_info=True)
            roots = {ref_id: []}
        if ref_id not in roots:
            return text, tags, None
        stripped = text.strip()
        m = _LAND_RESOLVED_RE.match(stripped)
        if m:
            text = f"landed (partial): {m.group(1)} — {m.group(2)}"
        else:
            text = re.sub(r"^\s*resolved:", "landed (partial):", text, count=1)
        kept = [t for t in (tags or ()) if str(t) not in verify_adds]
        why = ", ".join(f"td{r}" for r in roots[ref_id]) or "build state unreadable"
        return (
            text,
            kept or None,
            (
                f"fix build still in flight ({why}) — filed as landed (partial), "
                f"{verify_adds} not written (gr686283)"
            ),
        )

    def _require_resolved_comment(self, id: str | int, add: list[str] | None) -> None:
        """A terminal STATUS — and a verify state (on main, sha noted,
        gr541800/gr543584) — needs a newest comment starting ``resolved:``."""
        if not any(t in _RESOLVED_REQUIRED_TAGS for t in add or ()):
            return
        ref_id = self._coerce_id(id)
        self._resolve_live_ref(ref_id)
        if self._newest_is_resolved(ref_id):
            return
        wontfix = "STATUS:wontfix" in (add or ())
        if wontfix:
            example = "resolved: wontfix — <reason>"
        elif any(f"STATUS:{s}" in (add or ()) for s in VERIFY_STATUSES):
            example = "resolved: <sha> (main, release pending) — <how verified>"
        else:
            example = "resolved: <sha> (r<N>) — <how verified>"
        raise BadInput(
            f"closing a {self._sense()} needs a newest comment starting "
            f"{_RESOLVED_PREFIX!r} (a same-call put's text= counts, so it "
            f"must start with it too)",
            next=(
                f"put(kind={self.kind!r}, id={ref_id}, text={example!r}) then "
                f"tag(kind={self.kind!r}, id={ref_id}, add={list(add or ())!r})"
            ),
        )

    def _resolve_parked_until(
        self,
        id: str | int | list[str | int],
        add: list[str] | None,
        *,
        until: dict[str, Any] | str | None,
        meta: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """``STATUS:parked`` needs its wake condition (gr543711).

        Sources, in order: the ``until=`` kwarg (``args={'until': …}``
        flattened), ``meta={'until': …}``, and the ``put`` ``args=
        {'until': …}`` slot (``_PUT_UNTIL``, bound while the comment/tag
        leg runs). A shorthand string ('gr<N>', 'td<N>', a 9-40-hex sha,
        an ISO date, else free text) expands via
        :func:`precis.utils.parked.until_shorthand`. Without one the add
        is refused naming the call; ``until``/``meta`` on any *other*
        add is refused too — never a silent drop.
        """
        from precis.utils.parked import normalize_until

        m_until = None
        if meta is not None:
            if not isinstance(meta, dict) or set(meta) - {"until"}:
                raise BadInput(
                    "tag's meta= carries only {'until': <condition>} — the "
                    "STATUS:parked wake condition",
                    next=(
                        f"tag(kind={self.kind!r}, id={id}, "
                        "add=['STATUS:parked'], meta={'until': "
                        "{'type': 'date', 'value': '<ISO-date>'}})"
                    ),
                )
            m_until = meta.get("until")
        given = until if until is not None else m_until
        if given is None:
            given = _PUT_UNTIL.get()
        parking = any(str(t).strip() == PARKED_STATUS_TAG for t in add or ())
        if given is not None and not parking:
            raise BadInput(
                "until= / meta={'until': …} pairs only with STATUS:parked",
                next=(
                    f"tag(kind={self.kind!r}, id={id}, "
                    "add=['STATUS:parked'], until={'type': 'date', "
                    "'value': '<ISO-date>'})"
                ),
            )
        if not parking:
            return None
        if given is None:
            raise BadInput(
                f"parking a {self._sense()} needs its wake condition — "
                "until {type, value, note}: 'ref_done' gr<N>/td<N>, "
                "'sha_in_prod' <sha>, 'spec_landed' me<N> (spec root) or "
                "td<N> (its plan todo), "
                "'date' <ISO-8601>, or 'text' '<condition>'",
                next=(
                    f"tag(kind={self.kind!r}, id={id}, "
                    "add=['STATUS:parked'], meta={'until': "
                    "{'type': 'ref_done', 'value': 'gr123'}})"
                ),
            )
        return normalize_until(given, store=self.store)

    def _after_tag_mutation(
        self,
        ref_id: int,
        added: list[Tag],
        removed: list[Tag],
        *,
        conn: Any,
    ) -> None:
        """gr520237: a terminal STATUS cascades to everything that
        referenced or waited on this gripe — before this hook nothing
        heard about the close, and ``wontfix`` gripes kept blocking
        todos forever.

        gr541800/gr543584: a ``claimed-by:`` add gets the todo lease stamp
        (single holder, ``expires_at``); a verify state or a terminal
        STATUS releases every claim — the builder's work is on main.

        gr543711: ``STATUS:parked`` stamps ``meta.until`` (validated by
        ``_resolve_parked_until``, carried here via ``_PARK_UNTIL``); any
        other STATUS add — the wake flip back to ``open`` included —
        clears the key."""
        from psycopg.types.json import Jsonb

        from precis.todo import guards

        status_adds = {str(t) for t in added if str(t).startswith("STATUS:")}
        if PARKED_STATUS_TAG in status_adds:
            if (park := _PARK_UNTIL.get()) is not None:
                payload = {**park, "parked_at": datetime.now(UTC).isoformat()}
                conn.execute(
                    "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) "
                    "|| %s::jsonb WHERE ref_id = %s",
                    (Jsonb({"until": payload}), ref_id),
                )
        elif status_adds:
            conn.execute(
                "UPDATE refs SET meta = meta - 'until' WHERE ref_id = %s",
                (ref_id,),
            )
        guards.stamp_claim_lease(conn, ref_id, added)
        if any(str(t) in _RESOLVED_REQUIRED_TAGS for t in added):
            guards.release_claims(conn, ref_id)
        if any(t.namespace == "open" and t.value == HOLD_TAG for t in added):
            # gr761331: the ``reason=`` the tag door required lands here,
            # in the tag edit's own transaction — the stale-hold listing
            # reads the newest ``hold`` event at/after the tag row's
            # ``created_at``.
            self.store.append_event(
                ref_id,
                source="agent",
                event="hold",
                payload={
                    "reason": (_HOLD_REASON.get() or "").strip()[:400],
                    # The review date is its own field so the listing
                    # never loses it to the reason's display-width cut
                    # (td765975 review).
                    "review_by": hold_review_date(_HOLD_REASON.get() or ""),
                    # The setter rides the same event as the reason, so the
                    # listing never pairs one write's reason with another's
                    # setter after concurrent hold writes (td765975).
                    "set_by": principal.current(),
                    "tag": HOLD_TAG,
                },
                conn=conn,
            )
        terminal = next(
            (str(t).split(":", 1)[1] for t in added if str(t) in _TERMINAL_STATUS_TAGS),
            None,
        )
        if terminal is not None:
            gripe_close_cascade(self.store, ref_id, terminal, conn=conn)

    def _render_tombstone(self, ref_id: int) -> Response:
        """Read-only view of a soft-deleted gripe: title, last STATUS, last comment."""
        ref = self.store.get_ref(kind=self.kind, id=ref_id, include_deleted=True)
        if ref is None:
            raise NotFound(
                f"{self._sense()} id={ref_id} not found",
                next=f"search(kind='{self.kind}', q='<keywords>') for the live id",
            )
        statuses = [
            str(t) for t in self.store.tags_for(ref_id) if str(t).startswith("STATUS:")
        ]
        comments = self._comments(ref_id)
        last = max(comments, key=lambda c: c.ord) if comments else None
        lines = [
            f"{self._sense()} id={ref_id} [soft-deleted, read-only]",
            f"title: {ref.title}",
            f"last status: {', '.join(statuses) or '(none)'}",
            f"last comment: {record_frame.neutralize(last.text) if last else '(none)'}",
        ]
        return self._frame_response(ref, Response(body="\n".join(lines)))

    # ── create: ref + body chunk + default tags + (optional) link ──

    def _is_ro(self) -> bool:
        """Whether this filing must take the read-only channel —
        ``runtime.scope.current_scope() == 'read'`` (gr512233): the
        envelope deny naming ``put`` (``PRECIS_MCP_DENY_VERBS``; the
        dispatch carve-out is what let the call reach here), ``serve
        --read-only``, ``PRECIS_MCP_READ_ONLY``, or the boot probe's
        ``agent_ro``/read-only-DSN verdict.

        The env half matters because tier-2 is dark by default
        (``pool._db_role_enforced``): a ``write:none`` run usually holds
        an *rw* connection, so the grants probe alone would take the
        uncapped writer path — the deny env is the signal, not the
        grants (gr516603 review).

        The per-call grants probe is the second check for the scope's
        holes (gr512233 round-2 review): a process that never ran
        ``dispatch.boot``, booted ``boot_writes=False``, or whose boot
        probe wobbled would scope ``write`` on a genuinely read-only
        store and take the uncapped writer path. One cheap query per
        filing recovers the per-call probe the boot cache replaced;
        detection still fails *open* (scope says write when unknown —
        the DB grants are the enforcement), this just catches the case
        where we know better.
        """
        from precis.dispatch import _probe_read_only
        from precis.runtime.scope import current_scope

        if current_scope() == "read":
            return True
        store = getattr(self, "store", None)
        return store is not None and _probe_read_only(store)

    def _create(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None = None,
        # ``auto_refresh_days`` is propagated by NumericRefHandler.put
        # for cache-backed kinds (Model A relevance decay, migration
        # 0011). Gripe has no refresh policy, but accepting the kwarg
        # here keeps the override in lock-step with the base class so
        # any ``put(kind='gripe', ...)`` call doesn't raise TypeError.
        # (Broad-pass R3#14.)
        auto_refresh_days: int | None = None,
        **_kw: Any,
    ) -> Response:
        created = self._insert_gripe(text=text, tags=tags, link=link, rel=rel)
        return interpreted(
            self._render_create_ack(
                created.ref_id,
                has_thread=created.has_thread,
                status=created.status,
            ),
            created.readings,
        )

    @staticmethod
    def _check_write_friction_cap(conn: Any) -> None:
        """Serialize the rolling-hour count and insert across workers."""
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('gripe_write_friction'))")
        row = conn.execute(
            """SELECT count(*)
                 FROM refs r
                WHERE r.kind = 'gripe'
                  AND r.created_at > statement_timestamp() - interval '1 hour'
                  AND (
                      r.meta->>'write_friction' = 'true'
                      OR (
                          EXISTS (
                              SELECT 1 FROM ref_tags rt
                              JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = r.ref_id
                                AND t.namespace = 'OPEN' AND t.value = 'friction'
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM ref_tags rt
                              JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = r.ref_id
                                AND t.namespace = 'OPEN'
                                AND t.value = 'source:agent_ro'
                          )
                      )
                  )"""
        ).fetchone()
        assert row is not None
        if row[0] >= 20:
            raise Denied(
                "write-capable friction gripe hourly cap reached (20 per hour)",
                next="finish your run without retrying the friction report",
            )

    def _insert_gripe(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None = None,
    ) -> _CreatedGripe:
        """Validate + insert a gripe (ref, body chunk, tags, link).

        The ack wording stays with the caller so create variants (theme
        keeper, observation close) answer in their own words — every
        guard (empty text, terminal-STATUS refusal, thread-tag check,
        prio sync) stays in this one place.
        """
        # The base insert (ref + gripe_body chunk + the STATUS:open
        # default tag) routes through ``file_gripe_readonly()``
        # (migration 0079) rather than hand-rolled insert_ref/
        # insert_chunks/add_tag calls. That SQL function is SECURITY
        # DEFINER — it runs with its owner's privileges regardless of
        # the calling role — so filing a gripe keeps working even from
        # an ``agent_ro`` connection (``write:none`` envelope,
        # ``envelope.py::db_role``), which Postgres would otherwise
        # refuse outright. Using it unconditionally (not just as an
        # agent_ro fallback) keeps one code path for both roles and
        # means the function is exercised on every gripe, not just the
        # rare read-only one. Any caller-supplied ``tags=``/``link=``
        # beyond the default are still applied in the same transaction,
        # same as before.
        import psycopg.errors

        from precis.handlers._gripe_title import first_line
        from precis.utils.link_tag_ops import resolve_add_link, validate_relation

        if text is None or not text.strip():
            raise BadInput(
                f"creating a {self._sense()} requires text=",
                next=f"put(kind={self.kind!r}, text='your content')",
            )
        if any(t in _TERMINAL_STATUS_TAGS for t in tags or ()):
            raise BadInput(
                f"a new {self._sense()} cannot be filed already closed",
                next=(
                    f"file it, then put(kind={self.kind!r}, id=<new id>, "
                    "text='resolved: …', tags=['STATUS:done'])"
                ),
            )
        # Read-only filing (gr516603/gr512233): ``put``'s text-only gate
        # refused every write-shaping arg under ``_is_ro`` already, so
        # ``ro`` here means a bare ``text=`` create — the definer stamps
        # it ``source:agent_ro`` + ``friction`` + ``agent:<run>`` and the
        # reading says so. (Caller ``tags=``/``link=``/``prio=`` can no
        # longer reach this point under ro; they get Denied upstream.)
        ro = self._is_ro()
        ro_friction = ro and text.startswith(RO_FRICTION_PREFIX)
        # A keyed put's normalized idem_key (bound by ``_run_idempotent``
        # around this create) rides into the definer as ``p_idem_key`` —
        # stamped on ``meta.idem_key`` inside the owner's privileges at
        # INSERT, so a read-scoped filing whose role refuses UPDATE refs
        # (``agent_ro``) still lands its dedupe stamp (migration 0319,
        # td659660 review of gr658432). ``_run_idempotent`` then skips
        # its post-hoc ``update_ref``.
        idem = _PUT_IDEM_KEY.get()
        relation = validate_relation(rel)
        # Taxon hierarchy rules (me693578) and the relation's constraint
        # row: this create path writes its own link, so it calls the
        # shared resolver (gr753894).
        target = (
            resolve_add_link(
                self.store, None, link, relation, src_kind=self.kind, hub=self.hub
            )
            if link is not None
            else None
        )
        # A create-time ``PRIO:`` alias syncs to the canonical prio column
        # (which the backlog groomer inherits onto the fix todo), not a
        # decorative tag row. Strip it before strict tag parsing. An
        # explicit ``put(prio=)`` (plumbed via ``_PUT_PRIO``) wins.
        tags, prio_from_tag = split_prio(tags)
        readings = self._check_thread_tags(tags, create=True)
        if (put_prio := _PUT_PRIO.get()) is not None:
            prio_from_tag = put_prio
        if ro:
            readings.append(
                "read-only run: stamped source:agent_ro + friction + "
                "agent:<run> by file_gripe_readonly"
            )
        if ro_friction:
            readings.append(
                "friction report filed STATUS:held for the friction grouping lane"
            )
        parsed_extra_tags = [Tag.parse_strict(t, kind=self.kind) for t in (tags or [])]
        if any(
            t.namespace == "open" and t.value == HOLD_TAG for t in parsed_extra_tags
        ):
            # gr761331: a hold needs its reason — ``put`` carries no
            # ``reason=``, so a filed-held gripe is refused with the
            # follow-up tag call that takes one.
            raise BadInput(
                f"hold:no-dispatch needs a reason — file the {self._sense()} "
                "first, then hold it (a bare hold outlives its cause)",
                next=(
                    f"tag(kind={self.kind!r}, id=<new id>, add=['hold:no-dispatch'], "
                    "reason='<why held, by whom, review by YYYY-MM-DD>')"
                ),
            )
        # Capture the reader's replay evidence before opening the write
        # transaction, so a ledger outage cannot abort gripe creation.
        route: list[dict[str, Any]] | None = None
        if self.kind == "gripe" and "project:memory" in (tags or ()):
            from precis.tool_ledger import memory_route

            route = memory_route(self.store)
        park_until = None
        if any(str(t) == PARKED_STATUS_TAG for t in parsed_extra_tags):
            from precis.utils.parked import normalize_until

            if (given := _PUT_UNTIL.get()) is None:
                raise BadInput(
                    "parking a new gripe needs its wake condition — "
                    "args={'until': <condition>}",
                    next=(
                        f"put(kind={self.kind!r}, text='...', "
                        "tags=['STATUS:parked'], args={'until': "
                        "{'type': 'ref_done', 'value': 'gr123'}})"
                    ),
                )
            park_until = {
                **normalize_until(given, store=self.store),
                "parked_at": datetime.now(UTC).isoformat(),
            }

        write_friction = not ro and any(
            tag == Tag.open("friction") for tag in parsed_extra_tags
        )
        if write_friction:
            readings.append(
                "friction report filed STATUS:held — the gripe_triage "
                "sweep groups it with matching reports; it reaches the "
                "open list only when 3 separate runs hit the same "
                "friction within 30 days"
            )

        def _write() -> tuple[int, str | None]:
            # One fresh transaction per attempt — the retry_locked contract
            # (an aborted transaction can never be continued).
            with self.store.tx() as conn:
                if write_friction:
                    self._check_write_friction_cap(conn)
                try:
                    if idem is not None:
                        # 0319's three-arg overload: stamps the key at
                        # mint, inside the definer — the only write an
                        # ro role can reach.
                        row = conn.execute(
                            "SELECT public.file_gripe_readonly(%s, %s, %s)",
                            (text, _ro_gripe_source() if ro else None, idem),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT public.file_gripe_readonly(%s, %s)",
                            (text, _ro_gripe_source() if ro else None),
                        ).fetchone()
                except psycopg.errors.RaiseException as exc:
                    refusal = _filing_refusal(exc)
                    if refusal is not None:
                        raise refusal from exc
                    raise
                assert row is not None
                ref_id = int(row[0])
                if not ro:
                    from psycopg.types.json import Jsonb

                    from precis.filing_origin import current_filed_by

                    origin = current_filed_by(self.store.pool, conn=conn)
                    filing_meta: dict[str, Any] = {"filed_by": origin} if origin else {}
                    # Keep counting the filing after triage changes its tags.
                    if write_friction:
                        filing_meta["write_friction"] = True
                    if filing_meta:
                        conn.execute(
                            "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) "
                            "|| %s::jsonb WHERE ref_id = %s",
                            (Jsonb(filing_meta), ref_id),
                        )
                short = self._shorten_title(conn, ref_id, text)
                if not ro and prio_from_tag is not None:
                    self.store.set_prio(ref_id, prio_from_tag, conn=conn)
                for tag in parsed_extra_tags:
                    self.store.add_tag(
                        ref_id,
                        tag,
                        set_by="agent",
                        replace_prefix=(tag.namespace == "closed"),
                        conn=conn,
                    )
                if write_friction:
                    # gr764123: a friction filing does not reach the
                    # open list — it files HELD for the gripe_triage
                    # sweep's grouping lane, released on 3 separate
                    # runs in 30 days else aged out. Written last so a
                    # caller-passed STATUS: can never undo the hold.
                    # (The ro path's held tag is the definer's job —
                    # this role holds the ref_tags grant it lacks.)
                    self.store.add_tag(
                        ref_id,
                        Tag.closed("STATUS", "held"),
                        set_by="system",
                        replace_prefix=True,
                        conn=conn,
                    )
                if park_until is not None:
                    from psycopg.types.json import Jsonb

                    conn.execute(
                        "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) "
                        "|| %s::jsonb WHERE ref_id = %s",
                        (Jsonb({"until": park_until}), ref_id),
                    )
                if route is not None:
                    self.store.update_ref(
                        ref_id, meta_patch={"route": route}, conn=conn
                    )
                if target is not None:
                    self.store.add_link(
                        src_ref_id=ref_id,
                        dst_ref_id=target.ref_id,
                        dst_pos=target.pos,
                        relation=relation,
                        conn=conn,
                    )
            return ref_id, short

        # Prod roles run lock_timeout=5s; a filing that waited on a sibling
        # writer surfaced as a bare Upstream LockNotAvailable and the gripe
        # text was lost (gr537784). Gripe filing is the error escape hatch,
        # so it retries in-process like memory writes (gr504486).
        try:
            ref_id, short = retry_locked(_write, label="gripe create")
        except (
            psycopg.errors.LockNotAvailable,
            psycopg.errors.DeadlockDetected,
        ) as exc:
            raise Upstream(
                "gripe filing is still blocked by another writer "
                "(lock-retry budget exhausted); nothing was filed",
                next=(
                    "resubmit the same text in a few seconds — your draft "
                    f"was: {text[:500]!r}"
                ),
            ) from exc
        return _CreatedGripe(
            ref_id=ref_id,
            readings=readings,
            has_thread=not ro
            and any(t.lower().startswith("thread:") for t in tags or ()),
            short_title=short,
            title_src_len=len(first_line(text)) if short is not None else None,
            # The ack names the STATUS actually filed: ``STATUS:held``
            # for a friction filing (marked ro or ``friction``-tagged, the
            # gr764123 holding lane); else the definer's ``STATUS:open``
            # default unless a caller ``STATUS:<v>`` displaced it (the
            # last one wins — the add loop applies them in order under
            # replace_prefix).
            status=(
                "STATUS:held"
                if ro_friction or write_friction
                else next(
                    (
                        str(t)
                        for t in reversed(parsed_extra_tags)
                        if t.prefix == "STATUS"
                    ),
                    "STATUS:open",
                )
            ),
        )

    @staticmethod
    def _shorten_title(conn: Any, ref_id: int, text: str) -> str | None:
        """Store the derived short title (:mod:`._gripe_title`) on a new
        gripe whose first line is long; the body keeps the full text.

        ``file_gripe_readonly`` stores the full text as the title. The
        rewrite runs in a savepoint: an ``agent_ro`` connection cannot
        UPDATE refs, and its gripe must still file, so a refused rewrite
        rolls back alone and the full-text title stays. Returns the stored
        short title, or ``None``.

        Uses the lenient :func:`._gripe_title.short_title` (gr524014
        supersedes gr520270's refusal): a first clause that fits no
        boundary inside ``TITLE_MAX`` stores its mid-phrase cut with an
        ellipsis (gr528151), inside the cap — take the gripe anyway,
        triage can fix the title."""
        import psycopg

        from precis.handlers._gripe_title import short_title

        title = short_title(text, mark_truncation=True)
        if title is None:
            return None
        try:
            with conn.transaction():
                conn.execute(
                    "UPDATE refs SET title = %s WHERE ref_id = %s", (title, ref_id)
                )
        except psycopg.Error:
            log.info("gripe: title not shortened for id=%d (write refused)", ref_id)
            return None
        return title

    def edit(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        title: str | None = None,
        text: str | None = None,
        body: str | None = None,
        dry_run: bool | str | None = None,
        # ``mode='find-replace'`` keys (gr823452) — named so the
        # dispatcher's kwargs gate admits them; read only to be refused
        # here with the append-comment idiom named, not at the gate as a
        # bare "does not accept ['find']" dead end (the callerr:45f8c213
        # cluster retried that refusal five times in two sessions).
        find: str | None = None,
        where: str | None = None,
        before: str | None = None,
        after: str | None = None,
        match: str | None = None,
        nth: int | str | None = None,
        # ``mode='fix'`` keys (gr519361, :mod:`._gripe_fix`) — named here
        # so the dispatcher's args= gate admits them; read only under that
        # mode, refused with the title door otherwise.
        batch: str | None = None,
        host: str | None = None,
        session: str | None = None,
        tree: str | None = None,
        brief: str | None = None,
        handoff: str | None = None,
        review: str | None = None,
        findings: str | None = None,
        landed: str | None = None,
        # ``mode='summary'`` keys (gr595551) — named so the dispatcher's
        # args= gate admits them; read only under that mode, refused
        # with the title door otherwise. ``summary`` the vetted text
        # ('' clears), ``through`` the coverage point it records.
        summary: str | None = None,
        through: int | str | None = None,
        **kw: Any,
    ) -> Response:
        """Rewrite a gripe's title (``refs.title``), or — ``mode='fix'`` —
        record gripe-fix loop state (:func:`._gripe_fix.apply_patch`). The
        body and the comment timeline are append-only: add context with
        ``put(id=N, text=...)``. ``text=``/``body=`` are declared only so
        they are refused here, with that recovery named. ``id=[...]``
        (``batch_ids``) applies the same edit to every id in one
        transaction — :meth:`_edit_batch` (gr514482)."""
        fix_kw = {
            "batch": batch,
            "host": host,
            "session": session,
            "tree": tree,
            "brief": brief,
            "handoff": handoff,
            "review": review,
            "findings": findings,
            "landed": landed,
        }
        selector_kw = {
            "find": find,
            "where": where,
            "before": before,
            "after": after,
            "match": match,
            "nth": nth,
        }
        if isinstance(id, list):
            return self._edit_batch(
                id,
                title=title,
                text=text,
                body=body,
                dry_run=dry_run,
                summary=summary,
                through=through,
                **selector_kw,
                **fix_kw,
                **kw,
            )
        # The edit verb injects ``verdict='approved'`` on every call
        # (``_WRAPPER_DEFAULTED_KWARGS``); drop that default so the
        # refusal below doesn't fire on a kwarg the caller never sent
        # (gr500645). A caller-supplied verdict still lists as unaccepted.
        if kw.get("verdict") == "approved":
            kw.pop("verdict")
        if kw.get("mode") == "fix":
            return self._edit_fix(
                id=id,
                dry_run=dry_run,
                title=title,
                text=text,
                body=body,
                **selector_kw,
                **fix_kw,
            )
        if kw.get("mode") == "summary":
            return self._edit_summary(
                id=id,
                dry_run=dry_run,
                title=title,
                text=text,
                body=body,
                summary=summary,
                through=through,
                **{**selector_kw, **fix_kw, **kw},
            )
        fix_given = sorted(k for k, v in fix_kw.items() if v is not None)
        sum_given = [
            k for k, v in (("summary", summary), ("through", through)) if v is not None
        ]
        if sum_given:
            raise BadInput(
                f"{', '.join(sum_given)} are gripe summary keys — they need "
                "mode='summary'",
                next=(
                    f"edit(kind={self.kind!r}, id={id or '<id>'}, "
                    f"mode='summary', args={{{', '.join(f'{k!r}: ...' for k in sum_given)}}})"
                ),
            )
        if fix_given:
            raise BadInput(
                f"{', '.join(fix_given)} are gripe-fix loop keys — they need "
                "mode='fix'",
                next=(
                    f"edit(kind={self.kind!r}, id={id or '<id>'}, mode='fix', "
                    f"args={{{', '.join(f'{k!r}: ...' for k in fix_given)}}})"
                ),
            )
        extra = sorted(
            [k for k, v in kw.items() if v is not None and k != "mode"]
            + [
                k
                for k, v in (
                    ("text", text),
                    ("body", body),
                    *selector_kw.items(),
                )
                if v is not None
            ]
        )
        if id is None or title is None or extra:
            next_hint = (
                f"edit(kind={self.kind!r}, id={id or '<id>'}, "
                "args={'title': 'Area: what is wrong'}) — add context with "
                f"put(kind={self.kind!r}, id=N, text='...')"
            )
            if {"verdict", "review"} & set(extra):
                # gr501173: ``verdict=``/``review=`` are the draft
                # chunk sign-off params (edit(kind='draft',
                # review='human')); an agent generalising them onto a
                # gripe is trying to record its ruling — name the
                # resolution recipe, not the title door.
                next_hint = (
                    f"{self.kind} takes no verdict — that sign-off "
                    "shape is draft-only. Record a resolution with "
                    f"put(kind={self.kind!r}, id={id or '<id>'}, "
                    "text='resolved: <sha> — <how verified>', "
                    "tags=['STATUS:done'])"
                )
            raise BadInput(
                f"edit(kind={self.kind!r}) rewrites the title only"
                + (f"; {', '.join(extra)} not accepted" if extra else ""),
                next=next_hint,
            )
        new = " ".join(title.split())
        if not new:
            raise BadInput(
                "title= is empty",
                next=(
                    f"edit(kind={self.kind!r}, id={id}, "
                    "args={'title': 'Area: what is wrong'})"
                ),
            )
        ref = self._resolve_live_ref(self._coerce_id(id))
        if dry_run:
            return Response(
                body=f"dry run: {self._sense()} id={ref.id} title "
                f"{ref.title!r} → {new!r} (nothing written)"
            )
        self.store.update_ref(ref.id, title=new)
        return Response(
            body=f"{self._sense()} id={ref.id} title {ref.title!r} → {new!r}"
        )

    def _edit_fix(
        self,
        *,
        id: str | int | None,
        dry_run: bool | str | None,
        title: str | None,
        text: str | None,
        body: str | None,
        **raw: Any,
    ) -> Response:
        """``edit(mode='fix')``: validate the whole patch, then write it in
        one transaction (:func:`._gripe_fix.apply_patch`). The ack's first
        line lists every change and the derived queue before → after, so
        :meth:`_edit_batch`'s per-id line carries the effect."""
        if id is None:
            raise BadInput(
                "edit(kind='gripe', mode='fix') requires id=",
                next="get(kind='gripe', id='/queue') lists the loop; then "
                "edit(kind='gripe', id=<id>, mode='fix', args={...})",
            )
        prose = [k for k, v in (("title", title), ("text", text), ("body", body)) if v]
        if prose:
            raise BadInput(
                f"mode='fix' takes no {', '.join(prose)}= — the brief, handoff and "
                "review texts are args keys",
                next=f"edit(kind='gripe', id={id}, mode='fix', args={{'brief': '...'}})",
            )
        patch = gf.validate_patch(id, raw)
        ref = self._resolve_live_ref(self._coerce_id(id))
        tags = self.store.tags_for(ref.id)
        return Response(
            body=gf.apply_patch(self.store, ref, tags, patch, dry_run=bool(dry_run))
        )

    _SUMMARY_EDIT_KEYS = ("summary", "through")

    def _edit_summary(
        self,
        *,
        id: str | int | None,
        dry_run: bool | str | None,
        title: str | None,
        text: str | None,
        body: str | None,
        summary: str | None,
        through: int | str | None,
        **raw: Any,
    ) -> Response:
        """``edit(mode='summary')`` (gr595551): rebuild the current-state
        summary from the comment ledger — the small-model fold — or write
        a vetted text directly with ``args={'summary': '<text>'}``
        (``args={'through': N}`` pins the coverage point, ``''`` clears).
        Either way :func:`._gripe_summary.gate_summary` runs: anchors and
        ``entry N`` pointers must exist in the ledger, and a raw
        ``path``/``path::qual`` refuses — the summary carries ``an<N>``
        handles only (mint via ``put(kind='alias')``)."""
        if id is None:
            raise BadInput(
                "edit(kind='gripe', mode='summary') requires id=",
                next="get(kind='gripe', id=<id>, view='summary') reads the "
                "current block; then "
                "edit(kind='gripe', id=<id>, mode='summary')",
            )
        prose = [k for k, v in (("title", title), ("text", text), ("body", body)) if v]
        if prose:
            raise BadInput(
                f"mode='summary' takes no {', '.join(prose)}= — the ledger is "
                "append-only; the summary text is args={'summary': …} or "
                "the model's rebuild",
                next=f"edit(kind='gripe', id={id}, mode='summary', "
                "args={'summary': '<text>'})",
            )
        unknown = sorted(
            k
            for k, v in raw.items()
            if k not in (*self._SUMMARY_EDIT_KEYS, "mode") and v is not None
        )
        if unknown:
            raise BadInput(
                f"mode='summary' does not take {unknown}",
                options=list(self._SUMMARY_EDIT_KEYS),
                next=f"edit(kind='gripe', id={id}, mode='summary')",
            )
        ref = self._resolve_live_ref(self._coerce_id(id))
        if summary is not None:
            n_through: int | None = None
            if through is not None:
                try:
                    n_through = int(through)
                except (TypeError, ValueError):
                    raise BadInput(
                        f"args['through'] must be a comment number, got {through!r}",
                        next=f"get(kind='gripe', id={id}, view='comments')",
                    ) from None
            out = gs.write_summary_text(
                self.store, ref, summary, through=n_through, dry_run=bool(dry_run)
            )
        else:
            if through is not None:
                raise BadInput(
                    "args['through'] rides with args['summary'] — the model's "
                    "rebuild sets its own coverage point",
                    next=f"edit(kind='gripe', id={id}, mode='summary', "
                    "args={'summary': '<text>', 'through': <N>})",
                )
            if dry_run:
                out = self._summary_dry_run(ref)
            else:
                out = gs.rebuild_summary(self.store, ref)
        return Response(body=out)

    def _summary_dry_run(self, ref: Ref) -> str:
        """``mode='summary' --dry-run``: name what the rebuild would fold,
        without the model call."""
        comments = gs.ledger(self.store.chunks.list_chunks_for_ref(ref.id))
        old = gs.summary_of(ref.meta)
        # Same -1 "nothing folded yet" floor as rebuild_summary — a
        # chunkless gripe's first worker-written entry is ord 0.
        through = old.through if old else -1
        new = [c for c in comments if c.ord > through]
        if not comments:
            return f"dry run: gripe id={ref.id} has no ledger entries to fold"
        if not new:
            return (
                f"dry run: gripe id={ref.id} summary already current "
                f"(through comment {through})"
            )
        return (
            f"dry run: gripe id={ref.id} would fold {len(new)} entr"
            f"{'y' if len(new) == 1 else 'ies'} "
            f"({new[0].ord}-{new[-1].ord}) via the small model, through "
            f"comment {new[-1].ord} (nothing written)"
        )

    def _append_comment(
        self,
        *,
        id: str | int,
        text: str,
        meta: dict[str, Any] | None = None,
        idem_key: str | None = None,
    ) -> Response:
        ref = self._resolve_live_ref(self._coerce_id(id))
        return tl.append_comment(
            self.store,
            ref,
            kind=self.kind,
            comment_kind=_COMMENT_KIND,
            text=text,
            meta=meta,
            idem_key=idem_key,
        )

    def _summary_rebuild_reply(self, resp: Response, *, id: str | int) -> Response:
        """``put(args={'stage'})``'s second half (gr595551): rebuild the
        summary AFTER the entry committed — a rebuild fault reports on
        the ack, it never eats the ledger write."""
        try:
            ref = self._resolve_live_ref(self._coerce_id(id))
            note = gs.rebuild_summary(self.store, ref)
        except Exception as exc:
            log.warning("gripe summary rebuild failed for id=%s: %s", id, exc)
            note = (
                f"summary not rebuilt ({exc}) — retry: "
                f"edit(kind='gripe', id={id}, mode='summary')"
            )
        return Response(body=f"{resp.body}\n{note}")

    # ── delete: soft-delete the gripe, or hide one comment ──────────

    def delete(
        self,
        *,
        id: str | int | None = None,
        args: dict[str, Any] | None = None,
        dry_run: bool = False,
        **_kw: Any,
    ) -> Response:
        if id is None:
            raise BadInput(
                f"delete(kind={self.kind!r}) requires id=",
                next=(
                    f"search(kind='{self.kind}', q='<keywords>') for the id, then "
                    f"delete(kind={self.kind!r}, id=<N>)"
                ),
            )
        if args and "comment" in args:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return tl.delete_comment(
                self.store,
                ref,
                kind=self.kind,
                comment_kind=_COMMENT_KIND,
                args=args,
                dry_run=dry_run,
            )
        if args:
            raise BadInput(
                f"unknown delete args {sorted(args)!r}",
                next=f"delete(kind={self.kind!r}, id={id}, args={{'comment': <K>}})",
            )
        return super().delete(id=id, dry_run=dry_run, **_kw)

    # ── search: chunk (body + comment) search grouped by ref lives in
    # NumericRefHandler via the search_body_chunks opt-in above. We only
    # override the per-hit renderer to surface comment context. ───────

    def _render_body_search_hit(
        self,
        ref: Ref,
        block: Any,
        rank: float,
        dist: float | None = None,
        chips: str = "",
        size: str = "",
    ) -> str:
        """One result line: header + chunk-kind context + matched text.

        ``dist`` rides along for signature compatibility with the base
        query-relative fold render; lexical-only hits retain the rank label.
        ``chips`` is the ref's pre-rendered tag chips (gr520321).
        """
        kind = block.chunk_kind
        if kind == _BODY_KIND:
            label = f"{self._sense()} {ref.id}"
        elif kind == _COMMENT_KIND:
            label = f"{self._sense()} {ref.id} (comment {block.ord})"
        else:
            label = f"{self._sense()} {ref.id} ({kind})"
        metric = f"({dist:.2f})" if dist is not None else f"(rank={rank:.2f})"
        suffix = f"  {chips}" if chips else ""
        if size:
            suffix = f"{suffix} · {size}"
        return f"\n## {label}  {metric}{suffix}\n{self._snippet(block.text)}"

    # ── rendering: body + comment timeline ──────────────────────────

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        page: int | None = None,
        # ``args={'page_size': N}`` — the list views' canonical row cap
        # (gr514469), same extras channel as ``page``.
        page_size: int | None = None,
        # ``args={'sort': '<name>'}`` — the ``/open``/``/wontfix``
        # listings' order (the gr595573 queue vocabulary, the same names
        # ``search(sort=)`` takes plus legacy ``prio``/``recency``); the
        # next-page call re-states it.
        sort: str | None = None,
        # ``args={'comment': K}`` / ``{'comments': K}`` — the timeline
        # selectors inside ``view='comments'``/``view='full'`` (gr499040,
        # gr503545; flattened to kwargs by the dispatcher's extras
        # handling).
        comment: int | str | None = None,
        comments: int | str | None = None,
        # ``get(id='/queue', args={'queue', 'host', 'batch'})`` filters and
        # ``get(id='/batch', args={'batch': slug})`` (gr519361).
        queue: str | None = None,
        host: str | None = None,
        batch: str | None = None,
        # ``args={'trace': '<stack trace>'}`` — the ``/match`` view's
        # payload (gr595551): rank open gripes by which trace
        # symbols/files their comment ledgers already name.
        trace: str | None = None,
        # ``args={'closed_since'/'closed_until': ISO}`` — the ``/done``
        # closure window (gr592737); forwarded to the base's list-view
        # route like ``page``/``sort``.
        closed_since: str | None = None,
        closed_until: str | None = None,
        # ``args={'tag_prefixes': 'thread,fix'}`` — the batch summary rows'
        # tag-prefix selector (td702062); declared here so the dispatcher's
        # own-signature args= gate admits it, then forwarded to the base.
        tag_prefixes: Any = ...,
        block_offset: int | str | None = None,
        # ``args={'offset': N}`` resumes the ``/holds`` stale-hold walk at
        # an exact row — the continuation a budget-fitted page prints
        # (gr761331, td765975 review).
        offset: int | str | None = None,
        # ``args={'max_bytes': N}`` — the caller's stated read bound on a
        # batch of ids (gr676312); forwarded to the per-id view render
        # (``_get_batch_view``) so its blocks page at the stated size.
        # Declared so the args= extras gate passes it.
        max_bytes: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        export_start = None
        if block_offset is not None:
            if not isinstance(id, list) or len(id) != 1 or view not in ("full", "body"):
                raise BadInput(
                    "block_offset continues a single oversized gripe export block",
                    next="copy the get call from the gripe block truncation note",
                )
            export_start = _export_offset(block_offset, "block_offset")
        cohort_views = (*self._supported_list_views(), "match")
        if view in cohort_views and (id is None or id == f"/{view}"):
            # ``view='open'`` & friends — the caller spelled a cohort
            # list in view= (alone, or beside the same ``id='/<view>'``);
            # ``id='/<view>'`` is the one reading (mcp-authoring rule 9;
            # gr819219 — prod kept eating the unknown-view refusal on
            # this guess). Recurse so every /<x> intercept and arg gate
            # runs unchanged, and name the reading.
            reading = (
                f"view={view!r} repeats id='/{view}'"
                if id is not None
                else f"view={view!r} read as id='/{view}'"
            )
            return interpreted(
                self.get(
                    id=f"/{view}",
                    q=q,
                    page=page,
                    page_size=page_size,
                    sort=sort,
                    comment=comment,
                    comments=comments,
                    queue=queue,
                    host=host,
                    batch=batch,
                    trace=trace,
                    closed_since=closed_since,
                    closed_until=closed_until,
                    tag_prefixes=tag_prefixes,
                    offset=offset,
                    **_kw,
                ),
                [reading],
            )
        # ``args={'page': N}`` pages the id='/open' / '/wontfix' lists; the
        # base reads it back out of the forwarded kwargs (gr497175).
        if id == "/stats":
            self._check_list_id_view(id, view)
            if q is not None:
                raise BadInput(
                    "id='/stats' takes no q=; progress counts cover all gripes",
                    next="get(kind='gripe', id='/stats')",
                )
            # One whole table on one page — every list-shaping kwarg the
            # dispatcher admits would be silently dropped here
            # (mcp-authoring rule 6), so refuse them the way the '/queue'
            # and '/batch' intercept does. ``page=1`` is a tolerated no-op.
            dropped = [
                name
                for name, val in (
                    ("page", page if page not in (None, 1) else None),
                    ("page_size", page_size),
                    ("sort", sort),
                    ("closed_since", closed_since),
                    ("closed_until", closed_until),
                    ("queue", queue),
                    ("host", host),
                    ("batch", batch),
                    ("trace", trace),
                    ("comment", comment),
                    ("comments", comments),
                    ("tag_prefixes", None if tag_prefixes is ... else tag_prefixes),
                )
                if val is not None
            ]
            if dropped:
                raise BadInput(
                    f"id='/stats' renders the whole progress table on one "
                    f"page; it takes no {', '.join(dropped)}",
                    next="get(kind='gripe', id='/stats')",
                )
            from precis.utils.gripe_stats import render_stats, rolling_stats
            from precis.workers.gripe_triage import friction_stats

            # The one-query measure surface (gr764123 §Measure): the
            # friction lane's filed / released / aged out counts ride
            # the same response as the rolling progress table.
            return Response(
                body=render_stats(
                    rolling_stats(self.store), friction=friction_stats(self.store)
                )
            )
        if tag_prefixes is not ...:
            _kw["tag_prefixes"] = tag_prefixes
        if page is not None:
            _kw["page"] = page
        if page_size is not None:
            _kw["page_size"] = page_size
        if closed_since is not None:
            _kw["closed_since"] = closed_since
        if closed_until is not None:
            _kw["closed_until"] = closed_until
        if sort is not None:
            sort = str(sort).strip().lower()
            browse_sorts = {"prio", "recency"} | self.EXTRA_SORTS
            if sort not in browse_sorts:
                raise BadInput(
                    f"unknown sort {sort!r} for kind='gripe'",
                    options=sorted(browse_sorts),
                    next=(
                        "get(kind='gripe', id='/open', "
                        f"args={{'sort': {gripe_order.DEFAULT_SORT!r}}})"
                    ),
                )
            listed = id[1:] if isinstance(id, str) and id.startswith("/") else ""
            if listed not in self._SORTABLE_LIST_VIEWS:
                raise BadInput(
                    "args={'sort': …} re-orders the '/open' and '/wontfix' "
                    "listings only — a single gripe and the fix-loop views "
                    "have no list order to apply it to",
                    next=(f"get(kind='gripe', id='/open', args={{'sort': {sort!r}}})"),
                )
            _kw["sort"] = sort
        if offset is not None:
            # The ``/holds`` walk's exact resume row — page= can't express
            # it once a budget-fitted page has shown fewer rows than it
            # fetched (td765975 review: the page-2 link used to skip them).
            if id != "/holds":
                raise BadInput(
                    "args={'offset': N} resumes the '/holds' stale-hold "
                    f"walk only, not id={id!r}",
                    next="get(kind='gripe', id='/holds', args={'offset': 0})",
                )
            self._check_list_id_view(id, view)
            if page not in (None, 1):
                raise BadInput(
                    "args={'offset': N} already names the row to resume "
                    "at — it takes no page=",
                    next="get(kind='gripe', id='/holds', args={'offset': N})",
                )
            if q is not None:
                raise BadInput(
                    "args={'offset': N} resumes the '/holds' walk — it takes no q=",
                    next="get(kind='gripe', id='/holds', args={'offset': N})",
                )
            try:
                off = int(str(offset))
            except (TypeError, ValueError):
                off = -1
            if off < 0:
                raise BadInput(
                    f"offset= must be a non-negative integer, got {offset!r}",
                    next="get(kind='gripe', id='/holds', args={'offset': 0})",
                )
            # td765975 review: this intercept answers ahead of the base's
            # paged route, so page/page_size never met the selectors gate
            # — a string or non-integral page_size reached ``_list_view``
            # raw (a TypeError at the cap compare) and page_size<=0
            # silently clamped to 1. Parse and refuse exactly as the paged
            # ``/holds`` route does.
            _, ps = self._check_list_selectors("holds", page, page_size)
            holds_resp = self._list_view(
                "holds",
                page_size=ps,
                closed_since=closed_since,
                closed_until=closed_until,
                offset=off,
            )
            assert holds_resp is not None, "the /holds branch always answers"
            return holds_resp
        raw_view = view
        view = plain_listing_view(view, ())
        if (r := self._route_find(id=id, view=view, q=q)) is not None:
            return r
        if id == "/match":
            if view is not None:
                raise BadInput(
                    f"id='/match' takes no view= (got {view!r})",
                    next="get(kind='gripe', id='/match', args={'trace': '<text>'})",
                )
            if (
                _kw.get("closed_since") is not None
                or _kw.get("closed_until") is not None
            ):
                raise BadInput(
                    "id='/match' ranks open gripes by trace — it takes no "
                    "closure bounds",
                    next="get(kind='gripe', id='/done', "
                    "args={'closed_since': '<ISO>', 'closed_until': '<ISO>'})",
                )
            return self._match_view(trace)
        if trace is not None:
            raise BadInput(
                "args={'trace': '<stack trace>'} belongs to the '/match' "
                "view — it ranks open gripes whose ledgers name the trace's "
                "symbols/files",
                next="get(kind='gripe', id='/match', args={'trace': '<text>'})",
            )
        if id in ("/queue", "/batch"):
            if (
                _kw.get("page") not in (None, 1)
                or _kw.get("page_size") is not None
                or _kw.get("closed_since") is not None
                or _kw.get("closed_until") is not None
            ):
                raise BadInput(
                    f"id={id!r} renders the whole loop on one page; it takes no "
                    "page/page_size or closure bounds",
                    next=f"get(kind='gripe', id={id!r}, args={{'queue': 'in-build'}})"
                    if id == "/queue"
                    else f"get(kind='gripe', id={id!r}, args={{'batch': '<slug>'}})",
                )
            return self._fix_list_view(
                str(id), view=view, queue=queue, host=host, batch=batch
            )
        if queue is not None or host is not None or batch is not None:
            raise BadInput(
                "args={'queue'|'host'|'batch'} filter the gripe-fix list views only",
                next=[
                    "get(kind='gripe', id='/queue', args={'queue': 'in-build', "
                    "'host': '<host>'})",
                    "get(kind='gripe', id='/batch', args={'batch': '<slug>'})",
                ],
            )
        if raw_view is not None and isinstance(id, str) and id.startswith("/"):
            # Validate the list ID before the view guard offers a retry
            # or the single-ref handling redirects it to search.
            if id[1:] not in cohort_views:
                view_list = ", ".join(f"/{name}" for name in cohort_views)
                raise Unsupported(
                    f"unknown list view {id!r} for kind={self.kind!r}",
                    options=list(cohort_views),
                    next=f"list views available for {self.kind!r}: {view_list}",
                )
            self._check_list_id_view(id, view)
        if view == "fix" and id is not None and not isinstance(id, list):
            ref = self._resolve_live_ref(self._coerce_id(id))
            tags = self.store.tags_for(ref.id)
            state = gf.fix_state(self.store, ref, tags)
            head = "\n".join(self._header_lines(ref, tags))
            return self._frame_response(
                ref, Response(body=gf.render_fix_view(ref, state, head))
            )
        if isinstance(id, list):
            if raw_view in {"list", "ids", "titles"}:
                # Shared batch views: use the pre-fold view because
                # plain_listing_view can fold compact views to None.
                return super().get(
                    id=id, view=raw_view, q=q, max_bytes=max_bytes, **_kw
                )
            # Batch form: one summary block per id by default, or the
            # single-id view mapped over each (gr552235). The comment
            # selectors forward per id — on a bare get they mean
            # view='comments', the same reading a singleton takes
            # (gr523120).
            if (comment is not None or comments is not None) and view is None:
                return interpreted(
                    self._get_batch_view(
                        self._coerce_ids(id),
                        view="comments",
                        max_bytes=max_bytes,
                        comment=comment,
                        comments=comments,
                    ),
                    [
                        "args={'comment': K} / {'comments': K} on a bare get "
                        "read as view='comments'"
                    ],
                )
            if view is not None:
                resume = (
                    {"block_offset": export_start} if export_start is not None else {}
                )
                return self._get_batch_view(
                    self._coerce_ids(id),
                    view=view,
                    max_bytes=max_bytes,
                    comment=comment,
                    comments=comments,
                    **resume,
                )
            return super().get(id=id, view=view, q=q, max_bytes=max_bytes, **_kw)
        readings: list[str] = []
        single = id is not None and not (isinstance(id, str) and id.startswith("/"))
        if view in _VIEW_ALIASES and single and q is None:
            canon = _VIEW_ALIASES[view]
            shown = f"view={canon!r}" if canon is not None else "the default view"
            readings.append(f"view={view!r} read as {shown}")
            view = canon
        if comment is not None or comments is not None:
            # The selectors only mean something inside the timeline
            # reads — anywhere else they would be a silent drop
            # (mcp-authoring rule 6). On a *bare* get they have exactly
            # one reading — view='comments' — so run it and name the
            # reading (gr523120, the interpreted convention gr494831);
            # prod kept re-issuing the refused call. view='full' is
            # legal since gr503545: "body + the newest K" is a sensible
            # ask, so the full renderer windows its timeline the same
            # way the comments view does. An explicit other view still
            # refuses.
            if view is None:
                view = "comments"
                readings.append(
                    "args={'comment': K} / {'comments': K} on a bare get "
                    "read as view='comments'"
                )
            elif view not in ("comments", "full"):
                raise BadInput(
                    "args={'comment': K} / args={'comments': K} select inside "
                    "view='comments' or view='full'",
                    next=[
                        f"get(kind='gripe', id={id}, view='comments', "
                        "args={'comments': 5})",
                        f"get(kind='gripe', id={id}, view='full', "
                        "args={'comments': 5})",
                    ],
                )
        if view == "summary" and id is not None:
            ref = self._resolve_live_ref(self._coerce_id(id))
            ledger_rows = gs.ledger(self.store.chunks.list_chunks_for_ref(ref.id))
            head = "\n".join(self._header_lines(ref, self.store.tags_for(ref.id)))
            return interpreted(
                self._frame_response(
                    ref,
                    Response(body=gs.render_summary_view(ref, head, ledger_rows)),
                ),
                readings,
            )
        if view in ("comments", "body", "full"):
            ref = self._resolve_live_ref(self._coerce_id(id))
            return interpreted(
                self._frame_response(
                    ref,
                    Response(
                        body=self._render_ref_view(
                            ref,
                            self.store.tags_for(ref.id),
                            view=view,
                            comment=comment,
                            comments=comments,
                        ),
                        # When the transport fold still cuts (one comment or
                        # the body alone over the budget), name the windowed
                        # reads that reach the rest without a cursor.
                        result_budget_hint=(
                            f"get(kind='gripe', id={ref.id}, view='comments', "
                            "args={'comments': '<A>-<B>'}) reads the timeline "
                            "in windows; view='body' reads the body uncapped"
                        ),
                    ),
                ),
                readings,
            )
        if view is not None and view not in _BASE_VIEWS:
            from precis.utils import handle_registry

            views = [*_BASE_VIEWS, "body", "comments", "fix", "summary"]
            if view in self._search_view_names():
                # A search-side view name — the verb that owns it is
                # search (gr48523's get→search redirect shape).
                raise BadInput(
                    f"{view!r} is a search view for kind='gripe', not a get view",
                    next=f"search(kind='gripe', view={view!r})",
                )
            nexts: list[str] = []
            if view in (*self._supported_list_views(), "match"):
                # A cohort-list name in view= on a concrete id — the
                # list lives at id='/<view>' and can't ride a ref.
                nexts.append(
                    "get(kind='gripe', id='/match', args={'trace': '<trace>'})"
                    if view == "match"
                    else f"get(kind='gripe', id='/{view}')"
                )
            elif handle_registry.is_known_kind(view):
                # A kind name in view= — kind= picks the kind, but this
                # id is a gripe's, so the call needs that kind's own id.
                # The search-first hint requires a REGISTERED search:
                # the handle registry knows a kind even when boot gated
                # it out (missing optional dep) or its plugin failed to
                # load, and a search hint against such a dark kind
                # dead-ends on the dispatch refusal (review td819547).
                # Get-only kinds name their own get; a dark kind is
                # reported unavailable, with its boot reason when the
                # hub recorded one.
                other = self.hub.handler_for(view) if self.hub is not None else None
                if other is not None and other.spec.supports_search:
                    nexts.append(
                        f"search(kind={view!r}, q=<words>) to find the "
                        f"{view}'s own id, then get(kind={view!r}, "
                        f"id=<{view} id>)"
                    )
                elif other is not None:
                    nexts.append(
                        f"get(kind={view!r}, id=<{view} id>) — {view!r} has "
                        "no search; see its skill for the id it takes"
                    )
                else:
                    verdict = (
                        getattr(self.hub, "loadabilities", {}).get(view)
                        if self.hub is not None
                        else None
                    )
                    reason = (
                        verdict.reason
                        if verdict is not None and not verdict.loaded
                        else None
                    )
                    nexts.append(
                        f"kind={view!r} is not available in this build"
                        + (f" ({reason})" if reason else "")
                        + " — no get or search reaches it here"
                    )
            else:
                near = nearest_option(view, views)
                # gr613469: lead with the corrected call — the caller's
                # own get (every arg preserved, review td680653) with
                # the nearest valid view swapped in.
                corrected = (
                    retry_call(
                        "get",
                        kind="gripe",
                        id=id if id is not None else "<id>",
                        view=near,
                    )
                    if near
                    else None
                )
                if corrected:
                    nexts.append(corrected)
            nexts.append(
                "get(kind='gripe', id=<id>, view='comments') — every "
                "comment, paged whole (args={'comments': K} newest K, "
                "{'comments': 'A-B'} a window, {'comment': K} one); "
                "view='body' the body; 'full'/'summary'/'fix' the "
                "complete-, summary- and wave-reads; the plain get is "
                "title + tags + count. The cohort lists ride id= — "
                "'/open', '/wontfix', '/done', '/parked', '/held', "
                "'/holds', '/queue', '/batch', '/stats', '/match', "
                "'/recent'"
            )
            raise Unsupported(
                f"unknown view {view!r} for kind='gripe'",
                options=views,
                next=nexts,
            )
        try:
            resp = super().get(id=id, view=view, q=q, **_kw)
        except Gone:
            # Soft-deleted: keep past closures readable instead of a bare Gone.
            if view is not None or id is None:
                raise
            resp = self._render_tombstone(self._coerce_id(id))
        return interpreted(resp, readings)

    def _batch_block(self, rid: int, *, view: str, **kw: Any) -> str:
        """One batch/cohort block: ``view='full'`` renders whole (no body
        clip, no comment elision — gr676097) and ``args={'comments':
        'rulings'}`` keeps only the ruling/spec comments."""
        comments = kw.get("comments")
        rulings = isinstance(comments, str) and comments.strip().lower() == "rulings"
        if view == "body" and rulings and kw.get("comment") is None:
            return super()._batch_block(rid, view=view)
        if view != "full":
            return super()._batch_block(rid, view=view, **kw)
        ref = self._resolve_live_ref(rid)
        return self._render_ref_view(
            ref,
            self.store.tags_for(ref.id),
            view=view,
            comment=kw.get("comment"),
            comments=None if rulings else comments,
            uncapped=True,
            rulings=rulings,
        )

    def _render_one(self, ref: Ref, tags: list[Tag]) -> str:
        """The bare get: title card plus the body (gr514351).

        Card = header + tags + ``title:`` + comment count + newest gist;
        the body follows, head+tail-clipped at :data:`_BODY_HEAD_CHARS`
        (the marker names ``view='body'``, the uncapped read). The
        comment timeline stays behind ``view='comments'`` — the
        unbounded timeline was gr499040's measured cost, not the body.
        """
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        comments = [b for b in blocks if b.chunk_kind == _COMMENT_KIND]
        body = next((b.text for b in blocks if b.chunk_kind == _BODY_KIND), ref.title)
        # ``refs.title`` is the whole body text when the first line already
        # fits (:mod:`._gripe_title` only derives a short title for a long
        # one) — the card shows the first line, never the stored blob.
        from precis.handlers._gripe_title import first_line

        title = first_line(ref.title or "")
        if len(title) > _TITLE_CARD_CHARS:
            title = title[: _TITLE_CARD_CHARS - 1].rstrip() + "…"
        # gr572710: 'full' is the one-call complete read — it leads the
        # footer when it really is complete (a short gripe renders
        # whole); a longer one's footer still names it, last, after the
        # focused reads it subsumes.
        reads = "body: view='body' · timeline: view='comments'"
        if self._full_view_complete(ref, tags, body, comments):
            reads = f"all: view='full' · {reads}"
        else:
            reads = f"{reads} · all: view='full'"
        lines = [
            *self._header_lines(ref, tags),
            f"title: {record_frame.neutralize(title)}",
            *self._dup_lines(ref),
            # gr595551: the mutable current-state summary rides on top
            # of the ledger, marked stale when comments moved past it.
            *gs.card_lines(ref, comments),
            f"comments: {len(comments)} · {reads}",
        ]
        # gr519361: a gripe in the fix loop shows its batch, derived queue,
        # who (session@host), tree, the newest brief/handoff/review ords
        # and the landed sha — view='fix' reads the texts.
        fix_line = gf.card_line(gf.build_state(ref, tags, blocks))
        if fix_line:
            lines.append(fix_line)
        elif (d := gf.stale_unpicked(self.store, [ref]).get(ref.id)) is not None:
            # gr520909: a gripe nobody picked up for UNPICKED_AFTER shows
            # why and how to clear it (a fix edit or a job/todo link).
            lines.append(
                f"stale: unpicked {d}d — no fix state, "
                f"STATUS:{gf.status_of(tags) or 'none'}, no live job/todo "
                "link (gr520909); pick up: edit(kind='gripe', "
                "mode='fix', args={'tree': '<tree>'}) or link a job/todo"
            )
        # One-line gist of the newest visible comment (~80 B): a closer
        # verifying a close (or a skimmer checking state) shouldn't have
        # to open the timeline for the latest word.
        newest = next(
            (
                c
                for c in sorted(comments, key=lambda c: c.ord, reverse=True)
                if c.ord not in tl.hidden_comments(ref)
            ),
            None,
        )
        if newest is not None:
            gist = " ".join(newest.text.split())[:60]
            lines.append(f"newest: comment {newest.ord} · {tl._stamp(newest)} · {gist}")
        # gr514629: a gripe's text routinely quotes universal handles —
        # a ``pc<N>`` chunk, a ``jo<N>`` job, a ``pa<N>`` paper. Name
        # the read path up front (``get(id='<handle>')`` resolves each,
        # no kind= needed) so an intake reader doesn't hunt for a
        # chunk-text verb that isn't there.
        handles = _referenced_handles(body or "")
        if handles:
            shown = ", ".join(handles[:_REF_LINE_CAP])
            more = (
                f", +{len(handles) - _REF_LINE_CAP} more"
                if len(handles) > _REF_LINE_CAP
                else ""
            )
            lines.append(
                f"refs in text: {shown}{more} — each reads via "
                "get(id='<handle>'): pc<N> is the chunk's text, "
                "jo<N> the job card (status + summary stats)"
            )
        lines += [
            "",
            record_frame.fence_body(
                tl.clip_middle(
                    body,
                    _BODY_HEAD_CHARS,
                    f"get(kind='gripe', id={ref.id}, view='body')",
                )
            ),
        ]
        return "\n".join(lines)

    def _full_view_complete(
        self, ref: Ref, tags: list[Tag], body: str | None, comments: list[Any]
    ) -> bool:
        """``view='full'`` renders this gripe with nothing cut — the body
        unclipped and every comment whole on the page — so the card's
        footer can lead with it as the one-call complete read
        (gr572710). The check mirrors :meth:`_render_ref_view`'s own
        budgeting: same clip slack on the body, same whole-comment
        pieces against :data:`_FULL_VIEW_CHARS`."""
        if len(body or "") > _BODY_HEAD_CHARS * tl.CUT_SLACK:
            return False
        head = "\n".join(self._header_lines(ref, tags))
        summary = "\n".join(gs.card_lines(ref, comments))
        budget = _FULL_VIEW_CHARS - len(head) - len(summary) - len(body or "")
        if comments and budget < _MIN_COMMENT_PAGE:
            return False
        hidden = tl.hidden_comments(ref)
        used = sum(len(tl._comment_piece(c, hidden, c.ord)) for c in comments)
        return used <= budget

    def _match_view(self, trace: str | None) -> Response:
        """``get(id='/match', args={'trace': '<stack trace>'})`` —
        gr595551's integration-failure ticket: the trace's file/symbol
        tokens scored against each open gripe's comment ledger; the
        newest touched-files entry says which files belong to which
        gripe."""
        if trace is None or not str(trace).strip():
            raise BadInput(
                "id='/match' needs args={'trace': '<the stack trace>'}",
                next="get(kind='gripe', id='/match', args={'trace': '<paste>'})",
            )
        refs = self.store.list_refs(
            kind=self.kind,
            exclude_tags=sorted(_OPEN_EXCLUDED_TAGS),
            order_by="updated_desc",
            limit=2000,
        )
        tag_rows = self.store.ref_tags_bulk([r.id for r in refs])
        statuses = {
            r.id: next((v for ns, v in tag_rows.get(r.id, []) if ns == "STATUS"), None)
            for r in refs
        }
        text = str(trace).strip()
        rows = gs.match_rows(self.store, refs, statuses, text)
        return Response(
            body=gs.render_match(rows, n_open=len(refs), trace_chars=len(text))
        )

    def _fix_list_view(
        self,
        which: str,
        *,
        view: str | None,
        queue: str | None,
        host: str | None,
        batch: str | None,
    ) -> Response:
        """``/queue`` (derived queues, filterable) and ``/batch`` (census,
        or one batch's dossier with ``args={'batch': slug}``) — gr519361.

        The loop's population is every live gripe with a ``meta.fix``
        key (``list_refs(meta_has='fix')``); terminal gripes drop out of
        the queues by derivation, so nothing has to be un-tagged on close.
        """
        if view is not None:
            raise BadInput(
                f"id={which!r} takes no view= (got {view!r})",
                next=f"get(kind='gripe', id={which!r})",
            )
        if queue is not None and queue not in gf.QUEUES:
            raise BadInput(
                f"unknown queue {queue!r}",
                options=list(gf.QUEUES),
                next="get(kind='gripe', id='/queue', args={'queue': 'in-build'})",
            )
        refs = self.store.list_refs(
            kind=self.kind,
            meta_has=gf.META_KEY,
            exclude_tags=sorted(_OPEN_EXCLUDED_TAGS),
            order_by="updated_desc",
            limit=2000,
        )
        states = gf.bulk_states(self.store, refs)
        if which == "/queue":
            titles = {r.id: r.title for r in refs}
            return Response(
                body=gf.render_queue(
                    states, titles, queue=queue, host=host, batch=batch
                )
            )
        if queue is not None or host is not None:
            raise BadInput(
                "id='/batch' takes args={'batch': '<slug>'} only; queue/host "
                "filters belong to '/queue'",
                next="get(kind='gripe', id='/queue', args={'queue': ..., 'host': ...})",
            )
        if batch is None:
            return Response(body=gf.render_batches(states))
        members = [s for s in states if s.batch == batch]
        bodies: dict[int, str] = {}
        comments: dict[int, list[tuple[int, str]]] = {}
        by_id = {r.id: r for r in refs}
        for s in members:
            ref = by_id[s.ref_id]
            blocks = self.store.chunks.list_chunks_for_ref(ref.id)
            bodies[ref.id] = next(
                (b.text for b in blocks if b.chunk_kind == _BODY_KIND), ref.title
            )
            hidden = tl.hidden_comments(ref)
            comments[ref.id] = [
                (b.ord, b.text)
                for b in blocks
                if b.chunk_kind == _COMMENT_KIND and b.ord not in hidden
            ]
        return Response(body=gf.render_batch(batch, states, bodies, comments))

    def _dup_lines(self, ref: Ref) -> list[str]:
        """Pipeline v2 slice 2 card lines (``me691700`` §Data model): ``duplicates: x N`` =
        OUTBOUND ``supersedes`` links — this keeper supersedes N parked
        duplicates (the repo convention is source supersedes target) —
        and ``potential duplicate parents: gr<id>(<sim>)`` off
        ``meta.dup_parents`` (written by ``workers/gripe_parents``;
        absent/empty/malformed shows nothing — a bad entry never takes
        the card down)."""
        out: list[str] = []
        n = len(self.store.links_for(ref.id, direction="out", relation="supersedes"))
        if n:
            out.append(f"duplicates: x {n}")
        parents = (ref.meta or {}).get("dup_parents")
        if isinstance(parents, list) and parents:
            from precis.utils.handle_registry import try_format

            shown: list[str] = []
            for p in parents:
                try:
                    handle = try_format("gripe", int(p["id"])) or str(p["id"])
                    shown.append(f"{handle}({float(p['sim']):.2f})")
                except (KeyError, TypeError, ValueError):
                    continue
            if shown:
                out.append(f"potential duplicate parents: {' '.join(shown)}")
        return out

    def _header_lines(self, ref: Ref, tags: list[Tag]) -> list[str]:
        lines = [f"# {self._sense()} {ref.id}"]
        if ref.set_by:
            lines.append(f"filed by: {ref.set_by}")
        if tags:
            lines.append("tags: " + " ".join(str(t) for t in tags))
        return lines

    def _render_ref_view(
        self,
        ref: Ref,
        tags: list[Tag],
        *,
        view: str,
        comment: int | str | None,
        comments: int | str | None,
        uncapped: bool = False,
        rulings: bool = False,
    ) -> str:
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        body = next((b.text for b in blocks if b.chunk_kind == _BODY_KIND), ref.title)
        cblocks = [b for b in blocks if b.chunk_kind == _COMMENT_KIND]
        head = "\n".join(self._header_lines(ref, tags))
        dropped = 0
        if uncapped:
            hidden = tl.hidden_comments(ref)
            cblocks = [c for c in cblocks if c.ord not in hidden]
        if rulings:
            kept = [
                c
                for c in cblocks
                if _RETO_RULING_RE.match(c.text)
                or _SPEC_COMMENT_RE.match(c.text.lstrip())
            ]
            dropped = len(cblocks) - len(kept)
            cblocks = kept
        if view == "body":
            return f"{head}\n\n{record_frame.fence_body(body)}"
        if uncapped and view == "full":
            # The batch/cohort block (gr676097): whole body, every comment
            # whole — no clip, no elision; the packer pages whole blocks.
            w = self._comment_window(ref, cblocks, comment, comments)
            section = tl.render_comment_view(
                ref,
                cblocks,
                kind=self.kind,
                last=w.last,
                only=w.only,
                lo=w.lo,
                hi=w.hi,
                budget=None,
            )
            if rulings:
                note = f"{dropped} comments hidden (rulings filter)"
                section = f"{section}\n\n{note}" if section else note
            top = f"{head}\n\n{record_frame.fence_body(body)}"
            return top + (f"\n\n{section}" if section else "")
        if view == "full":
            # The bounded complete read (gr514350): the body clips
            # naming view='body'; the timeline fills the rest of
            # _FULL_VIEW_CHARS with whole comments and names the
            # args={'comments': 'A-B'} window holding what didn't fit.
            body_shown = tl.clip_middle(
                body,
                _BODY_HEAD_CHARS,
                f"get(kind='gripe', id={ref.id}, view='body')",
            )
            budget = _FULL_VIEW_CHARS - len(head) - len(body_shown)
            w = self._comment_window(ref, cblocks, comment, comments)
            if w.only is not None:
                section = tl.render_comment_view(
                    ref, cblocks, kind=self.kind, only=w.only
                )
            elif budget >= _MIN_COMMENT_PAGE:
                section = tl.render_comment_view(
                    ref,
                    cblocks,
                    kind=self.kind,
                    last=w.last,
                    lo=w.lo,
                    hi=w.hi,
                    budget=budget,
                )
            else:
                section = self._comments_elided_line(ref, cblocks, w)
            if (comment is not None or comments is not None) and not section:
                section = (
                    f"no comments — put(kind='gripe', id={ref.id}, text='...') adds one"
                )
            summary = "\n".join(gs.card_lines(ref, cblocks)).strip("\n")
            top = (
                f"{head}\n\n{summary}\n\n{record_frame.fence_body(body_shown)}"
                if summary
                else f"{head}\n\n{record_frame.fence_body(body_shown)}"
            )
            return top + (f"\n\n{section}" if section else "")
        # view == "comments"
        w = self._comment_window(ref, cblocks, comment, comments)
        section = tl.render_comment_view(
            ref, cblocks, kind=self.kind, last=w.last, only=w.only, lo=w.lo, hi=w.hi
        )
        if not section:
            section = (
                f"no comments — put(kind='gripe', id={ref.id}, text='...') adds one"
            )
        return f"{head}\n\n{section}"

    @staticmethod
    def _comments_elided_line(ref: Ref, cblocks: list[Any], w: _Window) -> str:
        """The 'full'-page-overflow line: which comments, which call."""
        ords = sorted(
            c.ord
            for c in cblocks
            if (w.lo is None or c.ord >= w.lo) and (w.hi is None or c.ord <= w.hi)
        )
        if w.last is not None:
            ords = ords[-w.last :]
        if not ords:
            return ""
        span = f"{ords[0]}-{ords[-1]}"
        return (
            f"comments {span} elided — the body used the page; one call "
            f"reads them: get(kind='gripe', id={ref.id}, view='comments', "
            f"args={{'comments': '{span}'}})"
        )

    def _comment_window(
        self,
        ref: Ref,
        cblocks: list[Any],
        comment: int | str | None,
        comments: int | str | None,
    ) -> _Window:
        """Validate the ``comment``/``comments`` selectors into a window."""
        if comment is not None and comments is not None:
            raise BadInput(
                "pass args={'comment': K} or args={'comments': K}, not both",
                next=(
                    f"get(kind='gripe', id={ref.id}, view='comments', "
                    "args={'comments': 5})"
                ),
            )
        ords = sorted(c.ord for c in cblocks)
        # gr573039: a bare ord list is not a callable ``next=`` (rule 2) —
        # the session re-issued the failing range get. The next is the
        # call that works: the full valid window, or the full read when
        # there are no comments (gr551839's single-comment twin).
        span_next = (
            f"get(kind={self.kind!r}, id={ref.id}, view='comments', "
            f"args={{'comments': '{ords[0]}-{ords[-1]}'}})"
            if ords
            else f"get(kind={self.kind!r}, id={ref.id}, view='full')"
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
                # With no comments, the full read gives callers a way
                # to recover without selecting a comment.
                if not ords:
                    raise BadInput(
                        f"{self._sense()} {ref.id} has no comments (0 comments); "
                        "stop requesting comment numbers",
                        next=f"get(kind={self.kind!r}, id={ref.id}, view='full')",
                    )
                raise BadInput(
                    f"{self._sense()} {ref.id} has no comment {number}"
                    + tl.valid_numbers_note(ords),
                    next=(
                        # gr819216: for gaps, list existing numbers and
                        # open the paged timeline. For contiguous numbers,
                        # open the highest numbered comment.
                        f"get(kind={self.kind!r}, id={ref.id}, view='comments')"
                        if ords[-1] - ords[0] + 1 != len(ords)
                        else (
                            f"get(kind={self.kind!r}, id={ref.id}, view='comments', "
                            f"args={{'comment': {ords[-1]}}})"
                        )
                    ),
                )
            return _Window(only=number)
        if comments is not None:
            text = str(comments).strip()
            lo_s, sep, hi_s = text.partition("-")
            # 'A-B' / 'A-' is an ord window (gr515093): the middle
            # comments a folded page hid, reachable in one call.
            if sep and lo_s.isdigit() and (hi_s.isdigit() or hi_s == ""):
                lo, hi = int(lo_s), int(hi_s) if hi_s else None
                if lo < 1 or (hi is not None and hi < lo):
                    raise BadInput(
                        "args['comments'] range must be 'A-B' with "
                        f"1 <= A <= B, got {comments!r}",
                        next=span_next,
                    )
                if not any(
                    c.ord >= lo and (hi is None or c.ord <= hi) for c in cblocks
                ):
                    raise BadInput(
                        f"{self._sense()} {ref.id} has no comments in range "
                        f"{text!r}" + tl.valid_numbers_note(ords),
                        next=span_next,
                    )
                return _Window(lo=lo, hi=hi)
            try:
                count = int(text)
            except (TypeError, ValueError):
                raise BadInput(
                    f"args['comments'] must be a count or 'A-B' range, "
                    f"got {comments!r}",
                    next=(
                        f"get(kind='gripe', id={ref.id}, view='comments', "
                        "args={'comments': 5})"
                    ),
                ) from None
            if count < 1:
                raise BadInput(
                    f"args['comments'] must be >= 1, got {count}",
                    next=(
                        f"get(kind='gripe', id={ref.id}, view='comments', "
                        "args={'comments': 5})"
                    ),
                )
            return _Window(last=count)
        return _Window()

    def _render_create_ack(
        self,
        ref_id: int,
        *,
        has_thread: bool = False,
        status: str = "STATUS:open",
    ) -> Response:
        # Unified shape (broad-pass finding #9): kwarg spelling +
        # uppercase STATUS axis + TOON Next: trailer. Previous inline-
        # prose breadcrumb was harder to paste and bunched two
        # very different actions onto one line.
        # ``status`` is the filed STATUS tag (gr648139): a caller
        # ``STATUS:<v>`` on put displaces the open default, and the ack
        # must say so — claiming STATUS:open either way reads as the
        # requested status having been silently dropped.
        from precis.utils.next_block import render_next_section

        body = f"created {self.kind} id={ref_id} ({status})."
        thread_hint: list[tuple[str, str]] = (
            []
            if has_thread
            else [
                (
                    f"tag(kind={self.kind!r}, id={ref_id}, add=['thread:<slug>'])",
                    "name its owning thread (docs/backlog/threads/<slug>.md); "
                    "a wrong slug is refused with the list",
                )
            ]
        )
        body += render_next_section(
            [
                *thread_hint,
                (
                    f"put(kind={self.kind!r}, id={ref_id}, text='more details')",
                    "append a comment",
                ),
                *self._fix_gripe_offer(ref_id),
                (
                    f"link(kind={self.kind!r}, id={ref_id}, "
                    "target='<gripe-handle>', rel='supersedes')",
                    "mark this as superseding/refining another (the other gripe's id)",
                ),
            ]
        )
        return Response(body=body, ref_id=ref_id)

    def _fix_gripe_offer(self, ref_id: int) -> list[tuple[str, str]]:
        """The ``fix_gripe`` hand-off hint — only where it can run.

        Advertised only when the job type is registered AND the lane is
        nominally armed — ``PRECIS_FIX_WORK_DIR`` set. The probe is
        deliberately light (:func:`is_registered_job_type` +
        :func:`fix_gripe_lane_on`, never ``get_job_type``): loading the
        spec imports the fix_gripe module, which pulls
        ``utils.llm.router``/``claude_agent`` into the process — every
        CLI that merely built a GripeHandler then reached the router
        unbound (r185 ``test_cli_binds_store``). The authoritative gate
        stays ``fix_gripe.validate_submit`` on the real put; a refusal
        there carries the ``next=`` naming the route that works (the
        gripe-fix loop, gr549582). On a session-MCP process the env is
        unwired and the hint still stays out.
        """
        from precis.workers.job_types import (
            fix_gripe_lane_on,
            is_registered_job_type,
        )

        if not is_registered_job_type("fix_gripe") or not fix_gripe_lane_on():
            return []
        return [
            (
                f"put(kind='job', job_type='fix_gripe', "
                f"link='{self.kind}:{ref_id}', rel='fixes')",
                "hand off to an agent",
            )
        ]


#: Comment chunk_kind per referrer kind — only kinds with a comment
#: timeline get the close notice; others are evaluated (unblock)
#: without a comment write.
_CLOSE_COMMENT_KIND: dict[str, str] = {
    "todo": "todo_comment",
    "gripe": "gripe_comment",
}

#: Inbound relations the close cascades to (gr520237 ask 2).
_CLOSE_CASCADE_RELS = ("blocked-by", "related-to", "supersedes", "fixes")


def gripe_close_cascade(
    store: Store, gripe_id: int, status_value: str, *, conn: Any
) -> None:
    """Notify everything that referenced or waited on a gripe that just
    closed (gr520237).

    Runs inside the closing ``tag`` transaction so the notes land
    atomically with the close. For each referrer — an inbound
    ``blocked-by``/``related-to``/``supersedes``/``fixes`` link, or an
    OPEN ``waiting-for:gr<id>`` tag — append a comment naming the close
    and the next step; a todo whose last live blocked-by edge cleared
    flips ``STATUS:blocked`` → ``STATUS:open`` (doable picks it up).
    Quest need-gripes need nothing here: ``open_tool_gripes`` filters
    live statuses, so they drop out on the next tick automatically.
    Idempotent per referrer: a referrer with ANY comment already
    carrying this close note is skipped, so a ``done`` → ``wontfix``
    re-close doesn't double-post even after an intervening comment.
    A referrer already at a terminal STATUS (per
    ``BLOCKER_TERMINAL_STATUSES`` — done/won't-do todo, closed gripe,
    abandoned quest) is settled and gets no note; neither does one
    whose newest comment already carries its own ``resolved:`` — a
    wake line on top would fail that referrer's own close gate
    (gr673558).
    """
    row = conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = 'gripe_comment' ORDER BY c.ord DESC LIMIT 1",
        (gripe_id,),
    ).fetchone()
    gist = " ".join((row[0] if row else "").split())[:120]
    close_note = f"gr{gripe_id} closed ({gist or status_value})"

    referrers = conn.execute(
        "SELECT l.src_ref_id, l.relation, r.kind FROM links l "
        "JOIN refs r ON r.ref_id = l.src_ref_id "
        "WHERE l.dst_ref_id = %s AND l.relation = ANY(%s) "
        "AND r.retired_at IS NULL",
        (gripe_id, list(_CLOSE_CASCADE_RELS)),
    ).fetchall()
    waiters = conn.execute(
        "SELECT rt.ref_id, 'waiting-for', r.kind FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "JOIN refs r ON r.ref_id = rt.ref_id "
        "WHERE t.namespace = 'OPEN' AND t.value = %s "
        "AND r.retired_at IS NULL",
        (f"waiting-for:gr{gripe_id}",),
    ).fetchall()

    from precis.todo import BLOCKER_TERMINAL_STATUSES, blocker_terminal_sql

    for src_id, relation, kind in {tuple(r) for r in referrers + waiters}:
        cur = conn.execute(
            "SELECT (SELECT t.value FROM ref_tags rt JOIN tags t "
            "ON t.tag_id = rt.tag_id WHERE rt.ref_id = r.ref_id "
            "AND t.namespace = 'STATUS' LIMIT 1), "
            "COALESCE(r.meta->'hidden_comments', '[]'::jsonb) "
            "FROM refs r WHERE r.ref_id = %s",
            (src_id,),
        ).fetchone()
        referrer_status = (
            str(cur[0]) if cur is not None and cur[0] is not None else None
        )
        hidden_ords = {int(o) for o in (cur[1] or [])} if cur else set()
        if referrer_status in BLOCKER_TERMINAL_STATUSES:
            continue
        # Next step: a blocked-by referrer with no live blockers left is
        # unblocked; everything else is a re-evaluation note.
        unblocked = False
        if relation == "blocked-by":
            live = conn.execute(
                "SELECT count(*) FROM links l JOIN refs b "
                " ON b.ref_id = l.dst_ref_id "
                "WHERE l.src_ref_id = %s AND l.relation = 'blocked-by' "
                " AND b.retired_at IS NULL "
                " AND COALESCE((SELECT t.value FROM ref_tags rt "
                "   JOIN tags t ON t.tag_id = rt.tag_id "
                "   WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS' "
                "   LIMIT 1), 'open') NOT IN " + blocker_terminal_sql(),
                (src_id,),
            ).fetchone()
            unblocked = live is not None and int(live[0]) == 0
        comment_kind = _CLOSE_COMMENT_KIND.get(kind)
        if comment_kind is not None:
            already = conn.execute(
                "SELECT 1 FROM chunks c WHERE c.ref_id = %s "
                "AND c.chunk_kind = %s AND c.text LIKE %s LIMIT 1",
                (src_id, comment_kind, f"gr{gripe_id} closed%"),
            ).fetchone()
            newest = conn.execute(
                "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
                "AND c.chunk_kind = %s AND NOT (c.ord = ANY(%s::int[])) "
                "ORDER BY c.ord DESC LIMIT 1",
                (src_id, comment_kind, sorted(hidden_ords)),
            ).fetchone()
            # gr673558: a referrer whose newest comment already carries
            # its own ``resolved:`` is closing on its own — a wake note
            # on top would fail its close gate (and roll a batch close
            # over both refs back with it).
            settled = newest is not None and newest[0].lstrip().startswith(
                _RESOLVED_PREFIX
            )
            if already is None and not settled:
                nxt = "unblocked" if unblocked else "re-evaluate"
                (ord_,) = conn.execute(
                    "SELECT coalesce(max(ord), 0) + 1 FROM chunks WHERE ref_id = %s",
                    (src_id,),
                ).fetchone()
                store.chunks.insert_chunks(
                    src_id,
                    [
                        ChunkInsert(
                            ord=int(ord_),
                            text=f"{close_note} — next: {nxt}",
                            meta={
                                "chunk_kind": comment_kind,
                                _CLOSE_NOTICE_META: gripe_id,
                            },
                        )
                    ],
                    conn=conn,
                )
        if unblocked and kind == "todo" and referrer_status == "blocked":
            store.add_tag(
                src_id,
                Tag.parse_strict("STATUS:open"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )


def todo_wontdo_work_note(store: Store, todo_id: int, *, conn: Any) -> None:
    """Post a ``work:`` line on each fixing gripe a won't-do todo fixes.

    Runs inside the todo's ``tag`` transaction (from
    ``TodoHandler._after_tag_mutation``, which gates on
    ``STATUS:won't-do``) so the note lands atomically with the close.
    Only a ``fixes`` edge onto a gripe still at ``STATUS:fixing``
    qualifies — the gripe took the todo as its claim's answer; an
    open/triaged gripe has no claim in flight and a closed one is
    settled. Other relations (``blocked-by``, ``related-to``, …) never
    reach here. The gist is the todo's newest visible ``todo_comment``
    (``meta.hidden_comments`` ords skipped), falling back to
    ``won't-do``.

    Idempotent: a tag call's ``added`` lists the requested tags, not
    only the new ones, so re-tagging ``STATUS:won't-do`` reaches here
    again — a gripe already carrying ``work: td<N> dropped`` gets no
    second line.
    """
    targets = {
        r[0]
        for r in conn.execute(
            "SELECT l.dst_ref_id FROM links l "
            "JOIN refs r ON r.ref_id = l.dst_ref_id "
            "WHERE l.src_ref_id = %s AND l.relation = 'fixes' "
            "AND r.kind = 'gripe' AND r.retired_at IS NULL",
            (todo_id,),
        ).fetchall()
    }
    if not targets:
        return
    row = conn.execute(
        "SELECT COALESCE(r.meta->'hidden_comments', '[]'::jsonb) "
        "FROM refs r WHERE r.ref_id = %s",
        (todo_id,),
    ).fetchone()
    hidden_ords = {int(o) for o in (row[0] or [])} if row else set()
    newest = conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = 'todo_comment' "
        "AND NOT (c.ord = ANY(%s::int[])) "
        "ORDER BY c.ord DESC LIMIT 1",
        (todo_id, sorted(hidden_ords)),
    ).fetchone()
    gist = (
        " ".join(newest[0].split())[:120] if newest is not None else ""
    ) or "won't-do"
    for gid in targets:
        cur = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t "
            "ON t.tag_id = rt.tag_id WHERE rt.ref_id = %s "
            "AND t.namespace = 'STATUS' LIMIT 1",
            (gid,),
        ).fetchone()
        if cur is None or str(cur[0]) != "fixing":
            continue
        already = conn.execute(
            "SELECT 1 FROM chunks c WHERE c.ref_id = %s "
            "AND c.chunk_kind = 'gripe_comment' AND c.text LIKE %s LIMIT 1",
            (gid, f"work: td{todo_id} dropped%"),
        ).fetchone()
        if already is not None:
            continue
        (ord_,) = conn.execute(
            "SELECT coalesce(max(ord), 0) + 1 FROM chunks WHERE ref_id = %s",
            (gid,),
        ).fetchone()
        store.chunks.insert_chunks(
            gid,
            [
                ChunkInsert(
                    ord=int(ord_),
                    text=f"work: td{todo_id} dropped ({gist})",
                    meta={
                        "chunk_kind": "gripe_comment",
                        "work_notice": todo_id,
                    },
                )
            ],
            conn=conn,
        )
