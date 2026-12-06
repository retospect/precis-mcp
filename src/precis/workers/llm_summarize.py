"""LLM chunk-summarization worker pass.

Writes a two-part summary — brief gist + a sentence or two of detail —
into ``chunk_summaries`` under ``summarizer = 'llm-v1'``; distinct from the
lexical ``rake-lemma`` row (same table) and per-chunk KeyBERT keywords
(``chunks.keywords``). Registered by migration
``0025_register_llm_summarizer.sql``.

**Not a WorkerHandler**: ``WorkerHandler.process`` must be pure (no DB/I/O),
but this needs DB JOINs (header + section path + keywords + numerics) plus
an outbound LLM call — so it follows the ``chunk_keywords`` ref-pass shape
(own claim query, own writes, returns ``{claimed, ok, failed}``).

**Transport**: a tiny stdlib ``urllib`` OpenAI ``/v1/chat/completions``
client (shape of ``RemoteEmbedder``), pointed at the cluster's litellm
proxy (``summarizer`` alias → Qwen3-Next-80B-A3B on llama.cpp), via the
shared :class:`Transport` seam (``utils/llm/openai_tools.HttpTransport``)
— tests inject a fake for offline runs.

**Default-off**: only via ``precis worker --only llm_summarize`` or
``PRECIS_SUMMARIZE_LLM=1`` — a 1M-chunk backfill is a deliberate,
node-targeted batch, not a default system/agent-profile pass.

**Prefix-cache discipline**: llama.cpp reuses the KV cache of the longest
matching prompt *prefix*, so stable content (system instructions + the doc
header card) is the FIRST message, byte-identical across a document's
chunks; per-chunk specifics go LAST. Chunks are claimed ordered
``ref_id, ord`` with the doc card cached per ref, so consecutive chunks
reuse the prefix. Pin the litellm ``summarizer`` alias to a single
backend — least-busy routing across nodes destroys this locality.

**Fail-closed output contract** (gr338215, gist guard 2026-10-13): the
shared reasoning-capable backend occasionally bleeds chain-of-thought
about the *instructions* into ``content`` instead of the BRIEF/DETAIL
answer, or names a paper identifier (arXiv id, DOI, PMID) the passage
never mentioned. Every candidate is checked (:func:`_reject_reason`) for
instruction-echo, a leaked self-verification tally, quote-wrapping,
gross length overshoot, a verbatim prefix of its own chunk cut
mid-sentence (:func:`_is_truncated_copy`), mid-sentence scratchpad
("Let me draft:", "Wait — BRIEF mentions"), contract meta-talk about
BRIEF/DETAIL, and identifiers absent from both the chunk text and the
identifiers of refs it cites (:func:`_identifier_reason`) before it is
ever written. A rejected candidate is sent back to the model with the
*specific* reason for up to :data:`GIST_REPAIR_ATTEMPTS` repairs; still
failing, the write is refused — the chunk keeps its old gist (or none)
and the reason is recorded on the lease (``_mark_failed`` →
``last_error``) where ``scripts/gist-cleanup`` and the retry cap find
it. The same contract is enforced store-side in
:func:`write_chunk_summary`, so every writer — this pass or any future
import/edit path — gets the same :class:`~precis.errors.BadInput`
refusal. The pass reports the contract's own rate as ``rejected``
alongside ``ok``/``failed``, so a model drifting off contract is visible
as a rate rather than as a scatter of per-chunk warnings.

**Attempts ledger** (gr595543): when the client is a router
:class:`~precis.utils.llm.router.DispatchClient`, the same contract is
threaded *into* the dispatch as its hard gate (``req.accept``), so every
attempt's route-log row records ``features.gate_verdict``/``gate_reason``
— and one chunk's whole sequence (first candidate, repair turns,
escalation) runs inside :func:`~precis.utils.llm.router.run_scope` so
the rows share one ``run_id`` with ascending ``attempt`` ordinals.
``PRECIS_SUMMARIZE_ESCALATE_MODEL`` (wired in ``_worker_passes``) is a
distinct client bound to a bigger rung: when the small rung's repairs
exhaust the contract, the chunk escalates to it — attempt N+1 on a
bigger rung of the same run, not an invisible same-model retry
(gr576133) and not a fresh unrelated run. A dispatch fault on the
escalation itself stays this chunk's outcome (a paused one backs off,
a genuine one fails the chunk) — never an escape that aborts the batch
before its outcomes persist.

**Learning the overrun** (gr576133): a first candidate rejected as
``brief grossly over budget`` is a *capability* miss — the rung cannot
compress to the gist budget, so repair turns re-bill the same failure
(61% of the pass's WARNINGs on prod). With an ``escalate_client``
wired, that verdict skips the repair turns and escalates immediately,
and :class:`_RungHealth` keeps a rolling per-model record of
first-candidate verdicts: once a rung's length-reject rate clears the
threshold over ``min_samples`` outcomes, the pass sends chunks straight
to the bigger rung for ``cooldown_s``, then probes the primary again.
The per-chunk WARNINGs name ``model=`` so the overrunning backend is
identifiable in worker_logs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

import psycopg

from precis.errors import BadInput
from precis.identity import clean_doi
from precis.liveness import drain_requested
from precis.store.protocols import PoolStore
from precis.utils.llm.openai_tools import HttpTransport as Transport
from precis.utils.llm.openai_tools import _UrllibTransport
from precis.utils.llm.router import DispatchClient, DispatchError, run_scope
from precis.utils.prompt import (
    AssemblyContext,
    Layer,
    LiteLLMAdapter,
    Module,
    Profile,
    assemble,
)
from precis.workers._claim import (
    bulk_reserve,
    claim_frontier,
    note_claim_frontier,
)

log = logging.getLogger(__name__)

#: Summarizer name written to ``chunk_summaries.summarizer``. Bump to
#: ``llm-v2`` (and ship a new ``0026`` registry migration) to
#: re-summarize the corpus without destroying v1 rows.
SUMMARIZER_NAME = "llm-v1"

#: Chunk kinds whose text is non-prose — summarizing them yields noise.
#: Mirrors ``chunk_keywords.SKIP_KINDS`` plus the card front-matter
#: (cards are themselves derived headers, not body content).
SKIP_KINDS: frozenset[str] = frozenset(
    {
        "card_authors",
        "card_combined",
        "card_description",
        "card_title",
        "table",
        "equation",
        "figure",
        "references",
        # Paper notes (gr521094): ord<0 + meta.no_index already gate
        # them; listed so a kind scan reads as classified.
        "paper_note",
        # Coverage scan geometry (gr540872): extxyz in a blob.
        "scan_geometry",
    }
)

#: Below this length there is too little to summarize usefully.
MIN_CHUNK_CHARS = 200

#: Above this length a chunk is almost certainly a mis-chunked dump — the
#: 99th percentile of real passages is ~830 chars. Summarizing it wastes a
#: slot and can overflow the per-slot context (--ctx-size / --parallel), so
#: skip it; the reader falls back to keywords / a text peek.
MAX_CHUNK_CHARS = 16000

#: Fraction of digit characters above which a chunk is a data table or
#: coordinate dump, not prose. The model can only hallucinate meaning from
#: these (it grabs a random cell and calls it a "time"), so the pass tags them
#: with ``NUMERIC_DUMP_TAG`` instead of calling the LLM. Checked in Python
#: (``_is_numeric_dump``) after the claim — doing it as a ``regexp_replace`` in
#: the claim SQL made the claim ~74s/batch (a regexp over ~1M un-summarized
#: rows that can't be indexed).
MAX_DIGIT_FRACTION = 0.5

#: Gloss written for a numeric/coordinate dump (mirrors the prompt's non-prose
#: tag rule, but skips the LLM call entirely).
NUMERIC_DUMP_TAG = "(tabular data)"

#: Retry budget for a failing chunk, tracked on its ``chunk_claims`` lease.
#: Each failure bumps ``chunk_claims.attempts`` and keeps the lease (its
#: refreshed ``claimed_at`` is the retry backoff via the cooldown reaper) — so
#: transient failures (e.g. the 80B returning empty during a cold-load) get
#: retried. Once ``attempts`` reaches this cap the failure is terminal: a
#: ``status='failed'`` marker row is written to ``chunk_summaries`` and the
#: lease is deleted, so a poison chunk can't re-bill the backend every pass.
#: ``attempts`` starts at 0 on claim and increments per failure, so this
#: allows 3 attempts total.
MAX_SUMMARIZE_ATTEMPTS = 3

#: Immediate in-process retries when the backend hands back an EMPTY completion
#: (``EmptySummaryError``). The blank is a *transient* backend condition — the
#: shared 80B slot returns "" in bursts under contention / model-swap, and the
#: *same* chunk summarizes fine on replay (verified: 17/17 prod-failing chunks
#: replayed clean, real prompt + doc_card). A short in-process retry recovers
#: the chunk within the same pass instead of deferring it a whole 20-min
#: cooldown, so a momentary blip costs neither a scarce cross-pass attempt nor a
#: wasted claim. Only EMPTY misses retry here; a genuine exception falls
#: straight through to the failure path (no point re-billing a real error).
EMPTY_RETRY_ATTEMPTS = 3
EMPTY_RETRY_BACKOFF_S = 1.0

#: Cross-pass cap for EMPTY misses specifically — deliberately far above
#: ``MAX_SUMMARIZE_ATTEMPTS``. An empty completion is a transient backend
#: outage, not a poison chunk, so it must never *permanently strand* a
#: summarizable chunk after a few unlucky windows (the disease behind the ~92k
#: terminally-failed embeds). With the 20-min cooldown, 12 attempts spans ~4 h
#: of recurring bad windows before a genuinely-always-empty chunk (rare, e.g.
#: adversarial input) is finally retired. Real errors keep the tight cap of 3.
MAX_SUMMARIZE_EMPTY_ATTEMPTS = 12

#: Env var hard-capping the effective in-pass concurrency (``run_llm_summarize_pass``'s
#: ``concurrency=``) regardless of what a ``derived_drain``/``service_config``
#: caller asks for — mirrors ``classify.py``'s ``MAX_CONCURRENCY_ENV`` (same
#: rationale: guards a fat-fingered knob, or a wide ``derived_drain`` in-pass
#: ``concurrency``, from stampeding the cloud endpoint / tripping the budget
#: breaker post the 2026-08-15 SMALL-tier cloud cutover). Clamped inside
#: :func:`run_llm_summarize_pass` itself, not just whatever sets the knob.
MAX_CONCURRENCY_ENV = "PRECIS_SUMMARIZE_MAX_CONCURRENCY"
_DEFAULT_MAX_CONCURRENCY = 32


def _max_concurrency() -> int:
    raw = os.environ.get(MAX_CONCURRENCY_ENV)
    if not raw:
        return _DEFAULT_MAX_CONCURRENCY
    try:
        val = int(raw)
    except ValueError:
        return _DEFAULT_MAX_CONCURRENCY
    return val if val >= 1 else _DEFAULT_MAX_CONCURRENCY


def resolve_concurrency(resolver, env_default: int) -> int:
    """Effective in-pass concurrency: a live ``service_config.concurrency``
    row value wins; NULL / no row falls back to ``env_default``
    (``PRECIS_SUMMARIZE_CONCURRENCY``). Clamped to ``[1, _max_concurrency()]``.
    """
    live = resolver.concurrency("llm_summarize", default=env_default)
    return max(1, min(live, _max_concurrency()))


#: A ``chunk_claims`` row older than this many minutes is treated as abandoned
#: (the worker crashed or stalled) and re-claimed oldest-first; it is also the
#: retry backoff for failures (which keep their claim). A *live* worker
#: re-stamps ``claimed_at`` on its whole batch after every per-chunk LLM
#: completion (``_heartbeat_leases``), so this only needs to comfortably
#: exceed ONE per-chunk LLM call (the 120 s client timeout) — not the whole
#: batch, whose worst case (batch_size × timeout = 16 × 120 s = 32 min) would
#: otherwise outrun it. The occasional double-process is a no-op (idempotent
#: upsert on (chunk_id, summarizer)) and this reproducible background work
#: tolerates rework.
SUMMARY_LEASE_COOLDOWN_MIN = 20

#: GC horizon for orphaned leases: a claim row this many minutes old whose
#: chunk no longer *qualifies* (deleted / retired / filtered out by the
#: kind/length/no_index predicates) can never be selected by ``_RECLAIM_SQL``
#: (it inner-joins ``chunks`` re-applying those filters) and would otherwise
#: sit in ``chunk_claims`` forever. A generous multiple of the cooldown so a
#: merely-slow lease is never confused with an orphan; still-qualifying rows
#: are protected by the GC's ``NOT EXISTS`` regardless of age.
SUMMARY_LEASE_GC_MIN = SUMMARY_LEASE_COOLDOWN_MIN * 24  # 8 h

#: Per-pass cap on GC candidates — keeps the sweep a bounded index range scan
#: (``chunk_claims_reap_idx``) even after a mass chunk retirement.
_LEASE_GC_LIMIT = 100

#: How many words/sentences the two parts should target. Enforced by
#: the prompt, not the parser (the model occasionally overshoots; we
#: keep what it returns rather than truncating mid-sentence).
_BRIEF_MAX_WORDS = 15


# ---------------------------------------------------------------------------
# Transport seam + OpenAI chat client (RemoteEmbedder shape)
# ---------------------------------------------------------------------------
#
# ``Transport`` (the minimal HTTP-POST seam) and ``_UrllibTransport`` (its
# stdlib default, including the HTTPError body-folding so a 400's real
# rejection reason survives into ``llm_call_log.error`` instead of the
# generic "HTTP Error 400: Bad Request") used to be defined here AND, nearly
# identically, in ``utils/llm/openai_tools.py`` — the same client shape, two
# copies to keep in sync. They now live in ``openai_tools`` (imported above)
# as the one canonical seam; re-exported under this module's established
# names so every existing caller/test keeps working unchanged.


#: Completion cap the worker's router client pins for a summary call. The
#: ``LlmConfig`` default (220) is fine for a non-reasoning model but a
#: reasoning one (local glm) spends all of it thinking and returns empty
#: content with ``finish_reason=length`` (gr489474). The gist stays short;
#: this is headroom. A pinned cap wins over a chain rung's ``max_tokens``, so
#: keep it at or above the largest rung value in ``llm.op.llm_summarize``.
SUMMARIZE_DISPATCH_MAX_TOKENS = 1600


@dataclass(frozen=True)
class LlmConfig:
    """Connection + sampling config, resolved from the environment.

    Defaults target the loopback litellm proxy and its ``summarizer``
    alias. ``enabled`` gates the whole pass (the ``--only`` selector
    also enables it; see ``cli/worker.py``).
    """

    enabled: bool = False
    url: str = "http://127.0.0.1:4000/v1"
    model: str = "summarizer"
    api_key: str = "dummy"  # loopback litellm has no master_key
    max_tokens: int = 220
    #: Sampling temperature — ``0`` (deterministic) by default, matching the
    #: hardcoded value this replaces (:mod:`precis.utils.llm.router`'s
    #: gen-param passthrough is the only caller that overrides it: a
    #: caller-pinned tier default of ``None`` sent through
    #: :func:`LlmClient.complete`'s payload build means "omit the field,
    #: use the provider's own default" rather than a Python-level ``None``
    #: value). Direct construction (no router in front) keeps today's ``0``.
    temperature: float | None = 0
    timeout: float = 120.0
    #: How many chunks of a batch to summarize concurrently. The HTTP
    #: completion is the only slow part, so a thread pool of this width
    #: keeps that many llama-server slots busy from a single worker
    #: process. Set it to the backend's ``--parallel`` slot count — fewer
    #: underfills the slots, more just queues on the server (no gain).
    #: Default 1 = the original sequential behaviour.
    concurrency: int = 1

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> LlmConfig:
        e = env if env is not None else dict(os.environ)
        return cls(
            enabled=_truthy(e.get("PRECIS_SUMMARIZE_LLM")),
            url=e.get("PRECIS_SUMMARIZE_LLM_URL") or cls.url,
            model=e.get("PRECIS_SUMMARIZE_MODEL") or cls.model,
            api_key=e.get("PRECIS_SUMMARIZE_LLM_KEY") or cls.api_key,
            max_tokens=int(e.get("PRECIS_SUMMARIZE_MAX_TOKENS") or cls.max_tokens),
            timeout=float(e.get("PRECIS_SUMMARIZE_TIMEOUT") or cls.timeout),
            concurrency=max(
                1, int(e.get("PRECIS_SUMMARIZE_CONCURRENCY") or cls.concurrency)
            ),
        )


@dataclass
class LlmResult:
    """A completion plus its token accounting.

    ``prompt_tokens`` / ``completion_tokens`` carry the OpenAI ``usage`` split
    so the router can price an OSS/OpenRouter call (which reports tokens, not
    dollars) via :mod:`precis.budget.pricing`. ``None`` when the backend omits
    the field. ``cost_usd`` carries a provider-returned dollar cost when one is
    present (OpenRouter reports ``usage.cost``); the router prefers it over the
    token-table estimate.
    """

    text: str
    total_tokens: int | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    #: The choice's ``finish_reason``, whether the message carried
    #: ``tool_calls`` and whether it carried an explicit ``refusal`` — lets a
    #: caller tell an empty-but-fine reply from an empty completion with
    #: nothing usable (gr464672).
    finish_reason: str | None = None
    has_tool_calls: bool = False
    has_refusal: bool = False
    #: Wire-reported identity: the response body's ``model``/``provider``
    #: fields, when the backend returns them (OpenRouter stamps both; a
    #: plain local server may return neither). Read by the router into
    #: ``LlmResult.observed`` — the logged *observed* identity, kept apart
    #: from the requested/booked one. ``None`` when unreported.
    response_model: str | None = None
    response_provider: str | None = None


class LlmClient:
    """OpenAI ``/v1/chat/completions`` client for the summarizer alias."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        transport: Transport | None = None,
        limiter_row: str | None = None,
    ) -> None:
        self._config = config
        # ``limiter_row`` names the provider-entry limiter row
        # (``llm:<profile>:rate``) a profile-pinned dispatch parks and
        # counts refusals on, instead of the shared ``host:<netloc>``
        # row — one login route's 429 must not park its siblings
        # (gr595548).
        self._transport: Transport = transport or _UrllibTransport(
            limiter_row=limiter_row
        )

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        extra_body: dict[str, Any] | None = None,
    ) -> LlmResult:
        """POST ``messages`` and return the assistant text + usage.

        ``extra_body`` is merged into the request payload — the seam the router
        uses to pin an OpenRouter variant (``provider:{order,quantizations,…}`` +
        ``reasoning:{effort}``, gripe 162624) without this client knowing about
        booking. Absent on the loopback / summarizer path.

        Raises on transport error or a malformed response so the pass
        marks the chunk failed and moves on.
        """
        url = self._config.url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": messages,
            "max_tokens": self._config.max_tokens,
        }
        # `None` omits the field entirely (the provider's own default) — the
        # Capability tiers + placement chains gen-param passthrough's MEDIUM/BIG/FRONTIER-tier default.
        # The class default (0) reproduces this client's previous hardcoded
        # `"temperature": 0` for every caller that doesn't override it.
        if self._config.temperature is not None:
            payload["temperature"] = self._config.temperature
        if extra_body:
            payload.update(extra_body)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
        }
        body = self._transport.post_json(
            url, payload, headers=headers, timeout=self._config.timeout
        )
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:  # pragma: no cover - defensive
            raise RuntimeError(f"summarizer returned no completion: {body!r}") from exc
        # A reasoning model can return null / omitted `content` (its output lands
        # in a separate `reasoning` field, or the token budget was spent before
        # any content). Normalize to "" — NOT the old str(None) = "None", a
        # 4-char pseudo-answer that slipped past every empty-check (parse_summary
        # saw a non-blank string; classify's JSON extract choked on it) and
        # failed silently while the HTTP call looked clean. As "" it flows into
        # each caller's existing empty-handling: the summarize pass's
        # parse_summary raises EmptySummaryError (its transient in-place retry),
        # and classify's JSON extraction cleanly yields no value.
        content = message.get("content") if isinstance(message, dict) else None
        text = content if isinstance(content, str) else ""
        usage = body.get("usage") or {}
        total = usage.get("total_tokens")
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        # OpenRouter returns a real dollar cost in ``usage.cost`` (some
        # deployments at the top level); prefer it over the token-table
        # estimate. Absent on the loopback proxy / plain OpenAI wire.
        cost = usage.get("cost")
        if cost is None:
            cost = body.get("cost")
        # Wire-reported identity (observed, never the request's model pin).
        resp_model = body.get("model")
        resp_provider = body.get("provider")
        return LlmResult(
            text=str(text),
            total_tokens=int(total) if total is not None else None,
            prompt_tokens=int(prompt) if prompt is not None else None,
            completion_tokens=int(completion) if completion is not None else None,
            cost_usd=float(cost) if cost is not None else None,
            finish_reason=_finish_reason(body),
            has_tool_calls=isinstance(message, dict)
            and bool(message.get("tool_calls")),
            has_refusal=isinstance(message, dict) and bool(message.get("refusal")),
            response_model=resp_model if isinstance(resp_model, str) else None,
            response_provider=(
                resp_provider if isinstance(resp_provider, str) else None
            ),
        )


def _finish_reason(body: dict[str, Any]) -> str | None:
    fr = body["choices"][0].get("finish_reason")
    return fr if isinstance(fr, str) else None


# ---------------------------------------------------------------------------
# Claim
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Claimed:
    chunk_id: int
    ref_id: int
    ord: int
    chunk_kind: str
    text: str
    section_path: list[str]
    keywords: list[str] | None
    numerics: list[str]
    ref_kind: str
    title: str
    #: Normalised ``kind:value`` identifiers the gist may legitimately
    #: carry without appearing in the chunk text — the chunk's own ref's
    #: identifiers plus those of refs the chunk (or its ref) cites via
    #: ``links``. Populated in the claim phase by
    #: :func:`fetch_cited_identifiers`.
    cited_ids: frozenset[str] = frozenset()


# Lease claim via the shared ``chunk_claims`` table. Each pass selects eligible
# chunks with ``FOR UPDATE SKIP LOCKED`` *and* writes/refreshes the claim row in
# the same statement (data-modifying CTE). The caller commits immediately
# (releasing the lock) and does the LLM work with no open transaction — so the
# xmin horizon is never pinned across an LLM call (the old long-batch
# transaction is what starved autovacuum). A crashed worker leaves its claim
# row; once ``claimed_at`` ages past the cooldown it is re-claimed. The cooldown
# is the reaper.
#
# Two sources, claimed in order until the batch is full:
#   1. FRESH    — chunks with no *current* summary AND no claim (NOT EXISTS x2).
#                 "Current" = the summary's ``content_sha`` matches the chunk's:
#                 draft chunks (and titles) are edited IN PLACE (``edit_text``
#                 UPDATEs text + content_sha, id unchanged), so an edited chunk
#                 keeps its old summary row unless the sha is compared (gr478547;
#                 same rule as ``base._claim_fresh`` / the embed worker). Legacy
#                 ``failed`` markers with a NULL sha stay terminal. Written
#                 as NOT EXISTS so the planner index-walks chunks and stops at
#                 LIMIT instead of seq-scanning + sorting ~1.5M rows. Split
#                 priority (conv/draft) vs rest so the queue order needs no
#                 cross-join ``CASE`` (which would force the sort).
#   2. RECLAIM  — claim rows past the cooldown (crashed in-flight + retrying
#                 failures, which keep their claim), oldest-first via
#                 ``chunk_claims_reap_idx``. Tops up only when fresh runs dry.
#
# ``artifact`` is the chunk_claims discriminator and equals the summarizer name.
_FRESH_CLAIM_SQL = """
    WITH cand AS (
        SELECT c.chunk_id, c.ref_id, c.ord, c.chunk_kind, c.text,
               c.section_path, c.keywords, c.numerics,
               r.kind AS ref_kind, r.title
          FROM chunks c
          JOIN refs r ON r.ref_id = c.ref_id
         WHERE NOT EXISTS (
                   SELECT 1 FROM chunk_summaries cs
                    WHERE cs.chunk_id = c.chunk_id AND cs.summarizer = %(artifact)s
                      AND (cs.content_sha IS NOT DISTINCT FROM c.content_sha
                           OR (cs.status = 'failed' AND cs.content_sha IS NULL))
               )
           AND NOT EXISTS (
                   SELECT 1 FROM chunk_claims cl
                    WHERE cl.chunk_id = c.chunk_id AND cl.artifact = %(artifact)s
               )
           AND {kind_pred}
           AND {extra_pred}
           AND c.chunk_kind <> ALL(%(skip_kinds)s)
           AND length(c.text) >= %(min_chars)s
           AND length(c.text) <= %(max_chars)s
           AND (c.meta->>'no_index') IS DISTINCT FROM 'true'{floor_pred}
         ORDER BY {order_by}
         LIMIT %(limit)s
           FOR UPDATE OF c SKIP LOCKED
    ),
    claimed AS (
        INSERT INTO chunk_claims (chunk_id, artifact)
        SELECT chunk_id, %(artifact)s FROM cand
        ON CONFLICT (chunk_id, artifact) DO NOTHING
        RETURNING chunk_id
    )
    SELECT cand.chunk_id, cand.ref_id, cand.ord, cand.chunk_kind, cand.text,
           cand.section_path, cand.keywords, cand.numerics,
           cand.ref_kind, cand.title
      FROM cand JOIN claimed USING (chunk_id)
"""

_RECLAIM_SQL = """
    WITH cand AS (
        SELECT cl.chunk_id, c.ref_id, c.ord, c.chunk_kind, c.text,
               c.section_path, c.keywords, c.numerics,
               r.kind AS ref_kind, r.title
          FROM chunk_claims cl
          JOIN chunks c ON c.chunk_id = cl.chunk_id
          JOIN refs r ON r.ref_id = c.ref_id
         WHERE cl.artifact = %(artifact)s
           AND cl.claimed_at < now() - (%(cooldown_min)s * interval '1 minute')
           AND c.chunk_kind <> ALL(%(skip_kinds)s)
           AND length(c.text) >= %(min_chars)s
           AND length(c.text) <= %(max_chars)s
           AND (c.meta->>'no_index') IS DISTINCT FROM 'true'
         ORDER BY cl.claimed_at
         LIMIT %(limit)s
           FOR UPDATE OF cl SKIP LOCKED
    ),
    reclaimed AS (
        UPDATE chunk_claims cl SET claimed_at = now()
          FROM cand
         WHERE cl.chunk_id = cand.chunk_id AND cl.artifact = %(artifact)s
        RETURNING cl.chunk_id
    )
    SELECT cand.chunk_id, cand.ref_id, cand.ord, cand.chunk_kind, cand.text,
           cand.section_path, cand.keywords, cand.numerics,
           cand.ref_kind, cand.title
      FROM cand JOIN reclaimed USING (chunk_id)
"""

# Orphaned-lease GC. ``_RECLAIM_SQL`` inner-joins ``chunks`` re-applying the
# kind/length/no_index filters, so a lease whose chunk was deleted / retired /
# filtered out is never selected again — and, being terminal-less, never
# removed. Sweep such rows once they are far past the cooldown
# (``SUMMARY_LEASE_GC_MIN``). Bounded: the candidate subselect is an index
# range scan on ``chunk_claims_reap_idx`` capped at ``_LEASE_GC_LIMIT``;
# ``SKIP LOCKED`` keeps it from colliding with sibling nodes' reclaims. The
# ``NOT EXISTS`` mirrors ``_RECLAIM_SQL``'s chunk predicates exactly, so any
# lease reclaim could still pick survives regardless of age.
_LEASE_GC_SQL = """
    DELETE FROM chunk_claims cl
     USING (
         SELECT chunk_id
           FROM chunk_claims
          WHERE artifact = %(artifact)s
            AND claimed_at < now() - (%(gc_min)s * interval '1 minute')
          ORDER BY claimed_at
          LIMIT %(gc_limit)s
            FOR UPDATE SKIP LOCKED
     ) old
     WHERE cl.artifact = %(artifact)s
       AND cl.chunk_id = old.chunk_id
       AND NOT EXISTS (
               SELECT 1 FROM chunks c
                WHERE c.chunk_id = cl.chunk_id
                  AND c.chunk_kind <> ALL(%(skip_kinds)s)
                  AND length(c.text) >= %(min_chars)s
                  AND length(c.text) <= %(max_chars)s
                  AND (c.meta->>'no_index') IS DISTINCT FROM 'true'
           )
"""

#: Refs whose chunks jump the queue (see ``claim_chunks_without_summary``).
#: ``memory`` leads (gr563702): a fresh/edited memory is the enrichment an
#: agent or person needs ready first.
_PRIORITY_KINDS = ("memory", "conv", "draft")

#: Recency window for the "hot" fresh tier: an un-summarised chunk whose
#: ``last_seen`` is newer than this is a document a human recently opened
#: in the reader (``bump_salience_for_ref``), so it jumps ahead of the
#: cold backlog. Wide enough that a paper opened at the start of a reading
#: session is still hot when the trickle reaches it; env-overridable.
HOT_WINDOW_MIN = int(os.environ.get("PRECIS_SUMMARIZE_HOT_WINDOW_MIN", "1440"))

#: The non-priority kind predicate (everything that isn't
#: memory/conv/draft, NULL kind included) — shared by the hot + rest
#: tiers so they partition the same population the priority tiers leave
#: behind.
_REST_KIND_PRED = "(r.kind <> ALL(ARRAY['conv', 'draft', 'memory']) OR r.kind IS NULL)"

#: Fresh-claim tiers, in queue order: memory > draft > conv > hot > rest
#: (the reader-salience priority). Each is ``(kind_pred, extra_pred,
#: order_by)`` spliced into ``_FRESH_CLAIM_SQL``. The hot tier reorders
#: the rest by ``last_seen DESC`` inside a recency window; the others
#: keep the ``ref_id, ord`` contiguity that hits the llama.cpp prefix
#: cache.
_FRESH_TIERS: dict[str, tuple[str, str, str]] = {
    "memory": ("r.kind = 'memory'", "TRUE", "c.ref_id, c.ord"),
    "draft": ("r.kind = 'draft'", "TRUE", "c.ref_id, c.ord"),
    "conv": ("r.kind = 'conv'", "TRUE", "c.ref_id, c.ord"),
    "hot": (
        _REST_KIND_PRED,
        "c.last_seen > now() - (%(hot_window_min)s * interval '1 minute')",
        "c.last_seen DESC",
    ),
    "rest": (_REST_KIND_PRED, "TRUE", "c.ref_id, c.ord"),
}

#: The interactive lanes — fresh/edited writes that jump the queue. Their
#: combined claim per batch is capped at ``limit - bulk_reserve(limit)``
#: minus whatever the reclaim slice already took (gr563702): a burst
#: reorders the queue but cannot consume the bulk tiers' whole batch, and
#: the bulk floor survives independently of reclaimed work.
#: ``hot``/``rest`` are the bulk side (papers and every other kind).
_INTERACTIVE_TIERS = frozenset({"memory", "draft", "conv"})


def _rows_to_claims(rows: list[tuple[Any, ...]]) -> list[_Claimed]:
    return [
        _Claimed(
            chunk_id=int(r[0]),
            ref_id=int(r[1]),
            ord=int(r[2]),
            chunk_kind=str(r[3]),
            text=str(r[4]),
            section_path=list(r[5] or []),
            keywords=list(r[6]) if r[6] is not None else None,
            numerics=list(r[7] or []),
            ref_kind=str(r[8]),
            title=str(r[9]),
        )
        for r in rows
    ]


def _claim_fresh(
    conn: Any, *, summarizer: str, limit: int, tier: str, frontier: int | None = None
) -> list[_Claimed]:
    """Claim never-seen chunks (no summary, no claim) for one queue tier.

    ``tier`` is one of :data:`_FRESH_TIERS` (draft / conv / hot / rest) — its
    ``(kind_pred, extra_pred, order_by)`` is spliced into the claim. The four
    tiers partition (draft, conv) then re-order the remainder (hot before
    rest); a chunk claimed by an earlier tier is excluded from a later one by
    the fresh ``NOT EXISTS chunk_claims``. Writes the ``chunk_claims`` row in
    the same statement (the data-modifying CTE) — the digit-fraction
    numeric-dump filter is applied in Python after the claim, not here (a
    ``regexp_replace`` over ~1M rows made the claim ~74s/batch; cheap
    length/kind filters stay SQL).

    ``frontier`` is honored on the ``rest`` tier only: the
    :func:`precis.workers._claim.claim_frontier` floor, spliced as
    ``AND c.ref_id >= %(frontier)s`` so the ``ref_id, ord`` walk resumes
    where the last claim stopped rather than re-probing ~3.2M done
    chunks (gr573350). Every other tier emits byte-identical SQL.
    """
    kind_pred, extra_pred, order_by = _FRESH_TIERS[tier]
    floor_pred = ""
    if tier == "rest" and frontier is not None:
        floor_pred = "\n           AND c.ref_id >= %(frontier)s"
    rows = conn.execute(
        _FRESH_CLAIM_SQL.format(
            kind_pred=kind_pred,
            extra_pred=extra_pred,
            order_by=order_by,
            floor_pred=floor_pred,
        ),
        {
            "artifact": summarizer,
            "skip_kinds": list(SKIP_KINDS),
            "min_chars": MIN_CHUNK_CHARS,
            "max_chars": MAX_CHUNK_CHARS,
            "hot_window_min": HOT_WINDOW_MIN,
            "frontier": frontier,
            "limit": limit,
        },
    ).fetchall()
    return _rows_to_claims(rows)


def _gc_orphaned_leases(conn: Any, *, summarizer: str) -> None:
    """Drop leases whose chunk can no longer qualify (see ``_LEASE_GC_SQL``).

    Runs once per claim inside the same short transaction; with no orphans the
    candidate scan is empty and the statement is ~free.
    """
    conn.execute(
        _LEASE_GC_SQL,
        {
            "artifact": summarizer,
            "gc_min": SUMMARY_LEASE_GC_MIN,
            "gc_limit": _LEASE_GC_LIMIT,
            "skip_kinds": list(SKIP_KINDS),
            "min_chars": MIN_CHUNK_CHARS,
            "max_chars": MAX_CHUNK_CHARS,
        },
    )


def _claim_reclaim(conn: Any, *, summarizer: str, limit: int) -> list[_Claimed]:
    """Re-claim stale claim rows (crashed in-flight + backing-off failures)."""
    rows = conn.execute(
        _RECLAIM_SQL,
        {
            "artifact": summarizer,
            "cooldown_min": SUMMARY_LEASE_COOLDOWN_MIN,
            "skip_kinds": list(SKIP_KINDS),
            "min_chars": MIN_CHUNK_CHARS,
            "max_chars": MAX_CHUNK_CHARS,
            "limit": limit,
        },
    ).fetchall()
    return _rows_to_claims(rows)


def claim_chunks_without_summary(
    conn: Any, *, summarizer: str, limit: int
) -> list[_Claimed]:
    """Lease up to ``limit`` chunks needing the ``summarizer`` summary.

    Writes a ``chunk_claims`` row for each claimed chunk and returns its data;
    the caller must commit promptly (releasing the lock) and do the LLM work
    with no open transaction. Also GCs orphaned leases (``_LEASE_GC_SQL``)
    first, in the same short transaction. Sources, in order:

    1. **Reclaim (reserved slice)** — a small slice (``min(2, limit // 8)``)
       goes to claim rows past the cooldown (crashed in-flight + retrying
       failures + migration-seeded backfill), oldest-first. Reserving it keeps
       a deep fresh backlog (~1M chunks) from starving reclaims for months —
       previously reclaim ran only when fresh work ran dry.
    2. **Fresh, memory** then **3. draft** then **conv** — actively-edited
       writes with no summary and no claim. These jump the queue:
       memory/draft/conv refs have the highest ref_ids (most recent), so a
       plain ``ref_id, ord`` order would bury an open write-up or a
       just-minted memory (gr563702) behind the ~1M-chunk paper backlog and
       it would never summarise. The three share an interactive cap of
       ``limit - bulk_reserve(limit) - len(reclaimed)`` — the bulk tiers
       always keep a floor of each batch, and the reserved reclaim slice
       cannot spend it for them.
    4. **Fresh, hot** — every other never-seen chunk whose ``last_seen`` is
       inside :data:`HOT_WINDOW_MIN` (a document a human just opened in the
       reader, salience-heated via ``bump_salience_for_ref``), ``last_seen
       DESC``. Reuses the dreamer's heat signal so a just-viewed paper is
       summarised first — bounded naturally: a fully-summarised paper has no
       un-summarised chunks to claim, so it can't starve the rest.
    5. **Fresh, rest** — every remaining never-seen chunk, ``ref_id, ord``
       order (a document's chunks stay contiguous so the prompt's shared
       doc-header prefix keeps hitting the llama.cpp prefix cache). This
       tier carries the per-process frontier floor (gr573350,
       :func:`precis.workers._claim.claim_frontier`): the walk starts at
       the lowest ref_id the previous non-empty claim returned instead of
       re-probing the whole done prefix (~3.2M chunks, 12.5s mean per
       claim on prod). An empty rest claim raises the floor to the
       table's ``max(ref_id)`` — it never clears it; only the TTL does,
       so a ref re-pended below the floor waits at most one TTL.
    6. **Reclaim (top-up)** — remaining stale claim rows when fresh runs dry.
       (A row reclaimed in step 1 got ``claimed_at = now()`` so it cannot be
       double-claimed here; a fresh chunk with a claim row is excluded by the
       fresh ``NOT EXISTS``.)
    """
    from precis.content import stood_down

    if message := stood_down("memory", "claim chunks without summary"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0:
        raise ValueError("limit must be positive")
    _gc_orphaned_leases(conn, summarizer=summarizer)
    reserve = min(2, limit // 8)
    claimed: list[_Claimed] = []
    if reserve:
        claimed += _claim_reclaim(conn, summarizer=summarizer, limit=reserve)
    # Fresh tiers in queue order: memory > draft > conv > hot > rest.
    # ``memory`` leads the interactive lanes (gr563702); the hot tier
    # (a paper a human just opened, salience-heated) jumps ahead of the
    # cold backlog but sits behind the actively-edited writes. The
    # interactive tiers share a cap of ``limit - bulk_reserve(limit)``
    # MINUS the slots the reserved reclaim slice already took, so the
    # bulk floor survives independently of reclaimed work: a reclaimed
    # memory chunk plus a full interactive burst still leaves
    # ``bulk_reserve`` slots for the fresh bulk tiers.
    rest_pass = f"summarize:{summarizer}"
    interactive_cap = limit - bulk_reserve(limit) - len(claimed)
    interactive_claimed = 0
    for tier in ("memory", "draft", "conv", "hot", "rest"):
        if len(claimed) >= limit:
            break
        if tier != "rest":
            tier_limit = limit - len(claimed)
            if tier in _INTERACTIVE_TIERS:
                tier_limit = min(tier_limit, interactive_cap - interactive_claimed)
            if tier_limit <= 0:
                continue
            got = _claim_fresh(conn, summarizer=summarizer, limit=tier_limit, tier=tier)
            if tier in _INTERACTIVE_TIERS:
                interactive_claimed += len(got)
            claimed += got
            continue
        floor = claim_frontier(rest_pass, "rest")
        got = _claim_fresh(
            conn,
            summarizer=summarizer,
            limit=limit - len(claimed),
            tier=tier,
            frontier=floor,
        )
        claimed += got
        high_water = None
        if not got:
            row = conn.execute("SELECT max(ref_id) FROM chunks").fetchone()
            high_water = int(row[0]) if row and row[0] is not None else None
        note_claim_frontier(
            rest_pass,
            "rest",
            floor=floor,
            min_key=min((c.ref_id for c in got), default=None),
            high_water=high_water,
        )
    if len(claimed) < limit:
        claimed += _claim_reclaim(
            conn, summarizer=summarizer, limit=limit - len(claimed)
        )
    return claimed


def unsummarized_chunk_count(
    conn: Any, *, summarizer: str = SUMMARIZER_NAME, ref_id: int | None = None
) -> int:
    """Chunks still needing the ``summarizer`` summary — the backlog the
    ``materialize`` SMALL band gates on (``docs/backlog/
    small-llm-derived-drain-band.md``).

    The base eligibility predicate of :data:`_FRESH_CLAIM_SQL` (no current
    summary row + not a skip-kind + within the length window + not
    ``no_index``), WITHOUT the per-tier ``kind_pred``/``extra_pred`` — the four
    fresh tiers (draft/conv/hot/rest) *partition* eligibility, so their union is
    exactly this base predicate. Read-only and lease-blind (it does NOT consult
    ``chunk_claims``): an approximate *backlog* for a high-water threshold, not
    "claimable right now" — same contract as
    :func:`~precis.workers.embed.unembedded_chunk_count`.

    ``ref_id=`` (read-for-question loop, slice 4) scopes the count to one
    ref's body chunks (``ord >= 0``) for the toc readiness line. The
    default (``None``, unscoped) call is byte-identical to before
    ``ref_id=`` existed — ``chunk_summaries`` carries no ``status`` column,
    so unlike :func:`~precis.workers.embed.unembedded_chunk_count` there is
    no failed-state divergence between the scoped and unscoped predicate.
    """
    params: dict[str, Any] = {
        "artifact": summarizer,
        "skip_kinds": list(SKIP_KINDS),
        "min_chars": MIN_CHUNK_CHARS,
        "max_chars": MAX_CHUNK_CHARS,
    }
    scope_clause = ""
    if ref_id is not None:
        scope_clause = "AND c.ref_id = %(ref_id)s AND c.ord >= 0"
        params["ref_id"] = ref_id
    row = conn.execute(
        f"""
        SELECT count(*)
          FROM chunks c
         WHERE NOT EXISTS (
                   SELECT 1 FROM chunk_summaries cs
                    WHERE cs.chunk_id = c.chunk_id AND cs.summarizer = %(artifact)s
               )
           AND c.chunk_kind <> ALL(%(skip_kinds)s)
           AND length(c.text) >= %(min_chars)s
           AND length(c.text) <= %(max_chars)s
           AND (c.meta->>'no_index') IS DISTINCT FROM 'true'
           {scope_clause}
        """,
        params,
    ).fetchone()
    return int(row[0]) if row else 0


def eligible_chunk_count(conn: Any, *, ref_id: int) -> int:
    """Body chunks (``ord >= 0``) of ``ref_id`` eligible for summarization —
    the denominator the toc readiness line pairs with
    :func:`unsummarized_chunk_count`'s scoped count (``summarised
    N/<eligible>``). Same base eligibility predicate as that function's
    scoped form, minus the "no current summary" ``NOT EXISTS``: not a
    :data:`SKIP_KINDS` kind, within ``[MIN_CHUNK_CHARS, MAX_CHUNK_CHARS]``,
    not ``meta.no_index``.
    """
    row = conn.execute(
        """
        SELECT count(*)
          FROM chunks c
         WHERE c.ref_id = %(ref_id)s
           AND c.ord >= 0
           AND c.chunk_kind <> ALL(%(skip_kinds)s)
           AND length(c.text) >= %(min_chars)s
           AND length(c.text) <= %(max_chars)s
           AND (c.meta->>'no_index') IS DISTINCT FROM 'true'
        """,
        {
            "ref_id": ref_id,
            "skip_kinds": list(SKIP_KINDS),
            "min_chars": MIN_CHUNK_CHARS,
            "max_chars": MAX_CHUNK_CHARS,
        },
    ).fetchone()
    return int(row[0]) if row else 0


def fetch_doc_card(conn: Any, ref_id: int) -> str:
    """Return the document's header card text (title+authors+abstract+…).

    Reads the ``card_combined`` chunk (one per ref, ``ord < 0``). Empty
    string when the ref has none — the prompt then falls back to the
    bare title. Cache the result per ref in the pass loop; it is the
    shared, cache-hot prefix across all of a document's chunks.
    """
    row = conn.execute(
        """
        SELECT text FROM chunks
         WHERE ref_id = %s AND chunk_kind = 'card_combined'
         ORDER BY ord
         LIMIT 1
        """,
        (ref_id,),
    ).fetchone()
    return str(row[0]) if row and row[0] else ""


def fetch_cited_identifiers(
    conn: Any, chunk_ids: list[int]
) -> dict[int, frozenset[str]]:
    """``chunk_id`` → the normalized ``kind:value`` identifier set
    (:func:`_norm_id`) a gist on that chunk may legitimately name: the
    chunk's own ref's ``ref_identifiers`` — a masthead chunk glossing the
    paper's own DOI is faithful, not hallucinating — plus those of every
    ref linked from the chunk (``links.src_chunk_id``) or ref-level from
    its ref (``links.src_ref_id``, ``src_chunk_id IS NULL``). One round
    trip for the whole claimed batch; an identifier absent from both the
    chunk text and this set is what :func:`_identifier_reason` refuses.
    """
    if not chunk_ids:
        return {}
    rows = conn.execute(
        """
        SELECT c.chunk_id, ri.id_kind, ri.id_value
          FROM chunks c
          JOIN ref_identifiers ri ON ri.ref_id = c.ref_id
         WHERE c.chunk_id = ANY(%(ids)s)
         UNION
        SELECT c.chunk_id, ri.id_kind, ri.id_value
          FROM chunks c
          JOIN links l ON l.src_chunk_id = c.chunk_id
                       OR (l.src_ref_id = c.ref_id AND l.src_chunk_id IS NULL)
          JOIN ref_identifiers ri ON ri.ref_id = l.dst_ref_id
         WHERE c.chunk_id = ANY(%(ids)s)
        """,
        {"ids": chunk_ids},
    ).fetchall()
    out: dict[int, set[str]] = {}
    for chunk_id, kind, value in rows:
        out.setdefault(int(chunk_id), set()).add(_norm_id(str(kind), str(value)))
    return {k: frozenset(v) for k, v in out.items()}


# ---------------------------------------------------------------------------
# Prompt — stable content first (cache-hot), per-chunk specifics last
# ---------------------------------------------------------------------------


def _kind_noun(ref_kind: str) -> str:
    return {
        "paper": "scientific paper",
        "patent": "patent",
        "conv": "conversation",
    }.get(ref_kind, "document")


#: Layer 1 — the fixed instruction block. Byte-identical for *every* chunk
#: in the corpus (no per-doc/per-chunk interpolation beyond the compile-time
#: ``_BRIEF_MAX_WORDS``), so it stays KV-cache-hot on a llama.cpp slot even
#: across document switches. The document *kind* is deliberately NOT here (it
#: lives in the doc-header, layer 2) so this prefix never changes between a
#: paper, a patent and a conversation. A CACHED module (helper).
_INSTRUCTION_BLOCK = (
    "You summarize a single passage from a larger document, "
    "as a navigation gloss.\n"
    "Output EXACTLY two lines and nothing else: no reasoning, no drafts, "
    "no restating or verifying these instructions, no word count — just "
    "the two final lines.\n"
    f"BRIEF: <a self-contained gist in one clause, at most {_BRIEF_MAX_WORDS} words>\n"
    "DETAIL: <1-3 terse fragments adding specifics NOT already in BRIEF — "
    "quantities, named entities, method, caveats>\n"
    "DETAIL is always shown appended to BRIEF, never on its own, so it "
    "must read as a continuation and never repeat anything in BRIEF.\n"
    "Be faithful — never invent facts. Write both lines telegraphically: "
    "plain, no preamble, no markdown, and drop leading articles and "
    "pronouns. Spell out abbreviations when standard and unambiguous (keep "
    "unit/element symbols, DNA, pH); never reuse source-only labels. Put a "
    "space between a number and its unit and reproduce quantities verbatim.\n"
    "If the passage is not prose — a data table, coordinate dump, reference "
    "list, or copyright/masthead boilerplate — set BRIEF to a short "
    "parenthetical tag naming it (e.g. (tabular data), (atomic coordinates), "
    "(copyright notice), (publication metadata), (reference list)) and leave "
    "DETAIL empty.\n"
    "Never name an external paper identifier (arXiv id, DOI, PMID) unless "
    "it appears verbatim in the passage."
)

#: Layer 1 — the seven few-shot BRIEF/DETAIL pairs (style only). A CACHED
#: module; kept verbatim.
_EXAMPLES_BLOCK = (
    "Seven examples (style only — do NOT summarize these):\n"
    "PASSAGE: We synthesized a cobalt complex bearing pendant amine groups "
    "and tested it for proton reduction in acidic acetonitrile. Cyclic "
    "voltammetry and controlled-potential electrolysis gave a turnover "
    "frequency of 12,000 h⁻¹ at 80 °C, roughly threefold the Pd benchmark "
    "under identical conditions, with full activity retained over 200 cycles.\n"
    "BRIEF: cobalt catalyst triples proton-reduction turnover over palladium, "
    "stable to 200 cycles\n"
    "DETAIL: 12,000 h⁻¹ at 80 °C in acidic acetonitrile; rate credited to "
    "pendant-amine proton relays.\n\n"
    "PASSAGE: Reviewing the quarter, we argue the budget shortfall stems "
    "from the Q3 hiring freeze rather than weaker sales. Revenue held flat "
    "against forecast — the top line in Table 2 is essentially unchanged — "
    "so the gap must originate on the cost side.\n"
    "BRIEF: attributes the budget shortfall to the Q3 hiring freeze, not "
    "weaker sales\n"
    "DETAIL: flat revenue vs forecast (unchanged top line, Table 2); gap is "
    "cost-side.\n\n"
    "PASSAGE: Contrary to our hypothesis, daily supplementation produced no "
    "significant change in composite cognitive scores relative to placebo "
    "(p = 0.42). We caution that the trial was underpowered, enrolling only "
    "38 participants, and ran for just eight weeks.\n"
    "BRIEF: supplementation gave no cognitive benefit over placebo, against "
    "the hypothesis\n"
    "DETAIL: non-significant (p = 0.42); underpowered at 38 participants, "
    "eight-week trial.\n\n"
    "PASSAGE: Immediately after collection, samples were flash-frozen in "
    "liquid nitrogen within 30 s to halt metabolic activity, then moved to "
    "long-term storage at −80 °C. Aliquots were thawed on ice only once, "
    "just before analysis, to avoid freeze–thaw degradation.\n"
    "BRIEF: samples flash-frozen then cold-stored to preserve them until "
    "analysis\n"
    "DETAIL: liquid nitrogen within 30 s of collection; stored at −80 °C; "
    "thawed on ice once.\n\n"
    "PASSAGE: Throughout this paper we define resilience as the capacity of "
    "a system to absorb disturbance and reorganize while undergoing change, "
    "so as to still retain essentially the same function, structure, "
    "identity, and feedbacks — departing from engineering notions of return "
    "time to a single equilibrium.\n"
    "BRIEF: defines resilience as absorbing disturbance while keeping core "
    "function\n"
    "DETAIL: also reorganizes yet retains structure, identity, feedbacks; "
    "rejects single-equilibrium view.\n\n"
    "PASSAGE: 4822.296 273.86 10489.05 295511.5 [8,8] 54514 241665 491010 "
    "41.07 354.3621 4309522 6228.624 352.84 13601.7 384269.5 [9,9] 68598 "
    "304587 618714 51.14 443.5323 5437062\n"
    "BRIEF: (tabular data)\n"
    "DETAIL:\n\n"
    "PASSAGE: Nature Energy February 2022 Copyright 2022 The Author(s), "
    "under exclusive licence to Springer Nature Limited. All Rights "
    "Reserved. Section: Pg. 130-143; Vol. 7; No. 2; ISSN: 2058-7546\n"
    "BRIEF: (publication metadata)\n"
    "DETAIL:"
)


def _doc_header_block(ctx: AssemblyContext) -> str:
    """Layer 2 — the per-document header (kind noun + card).

    Constant within a ref, varies between refs. It rides the CACHED
    (``system``) group with the instruction/examples because it is stable
    across a document's chunk-ticks and forms the KV-cache prefix llama.cpp
    reuses; the kind lives *here* (not in layer 1) so layer 1 never
    changes between paper/patent/conv (Shot 2)."""
    claim: _Claimed = ctx.extras["claim"]
    doc_card: str = ctx.extras["doc_card"]
    noun = _kind_noun(claim.ref_kind)
    header = doc_card.strip() or f"Title: {claim.title}".strip()
    return (
        f"--- Document for context (a {noun}; do not summarize this header) ---\n"
        f"{header}"
    )


def _passage_block(ctx: AssemblyContext) -> str:
    """Layer 3 — the volatile per-chunk material (the ``user`` turn).

    Section path + keywords + quantities + the passage itself. A VARIABLE
    module — the only part that changes chunk-to-chunk within a document."""
    claim: _Claimed = ctx.extras["claim"]
    parts: list[str] = []
    if claim.section_path:
        parts.append("Section: " + " › ".join(claim.section_path))
    if claim.keywords:
        parts.append("Keywords: " + ", ".join(claim.keywords))
    if claim.numerics:
        parts.append("Quantities: " + ", ".join(claim.numerics[:20]))
    prefix = ("\n".join(parts) + "\n\n") if parts else ""
    return f"{prefix}Passage to summarize:\n{claim.text}"


#: The summarizer prompt as an ordered module list (Shot 2).
#: CACHED (→ ``system``): instruction + examples + doc-header, most-stable
#: first for llama.cpp longest-prefix reuse. VARIABLE (→ ``user``): the
#: per-chunk passage block. The :class:`LiteLLMAdapter` packages them.
_SUMMARIZER_MODULES: list[Module] = [
    Module(
        id="summarizer.instruction",
        layer=Layer.CACHED,
        build=lambda _ctx: _INSTRUCTION_BLOCK,
    ),
    Module(
        id="summarizer.examples",
        layer=Layer.CACHED,
        build=lambda _ctx: _EXAMPLES_BLOCK,
    ),
    Module(
        id="summarizer.doc_header",
        layer=Layer.CACHED,
        build=_doc_header_block,
    ),
    Module(
        id="summarizer.passage",
        layer=Layer.VARIABLE,
        build=_passage_block,
    ),
]


def build_messages(claim: _Claimed, *, doc_card: str) -> list[dict[str, str]]:
    """Assemble the chat messages for one chunk.

    Delegates to the shared prompt assembler + :class:`LiteLLMAdapter`:
    :data:`_SUMMARIZER_MODULES` is resolved into layer-tagged blocks and
    the adapter packages them into the ``[system, user]`` OpenAI shape the
    :class:`LlmClient` posts. This reproduces — byte-for-byte — the
    hand-rolled prompt it replaces:

    1. **instruction** (CACHED) — byte-identical for *every* chunk;
    2. **examples** (CACHED) — the seven few-shot pairs;
    3. **doc-header** (CACHED) — kind + card, constant within a ref;
    4. **passage** (VARIABLE) — the per-chunk ``user`` tail.

    The three CACHED blocks form the stable ``system`` prefix (llama.cpp
    KV-cache reuse across a document's chunks); only the VARIABLE passage
    changes between chunks. The document *kind* lives in the doc-header,
    not the instruction, so the layer-1 prefix never changes between a
    paper, a patent and a conversation.
    """
    ctx = AssemblyContext(
        store=None,
        ref_id=claim.ref_id,
        model="summarizer",
        profile=Profile.HELPER,
        extras={"claim": claim, "doc_card": doc_card},
    )
    return LiteLLMAdapter.render(assemble(_SUMMARIZER_MODULES, ctx))


def _sanitize_model_text(text: str) -> str:
    """Strip characters Postgres rejects from model output.

    psycopg refuses NUL (``\\x00``) in text parameters, and a lone UTF-16
    surrogate (a backend truncating mid-astral-char can emit one) fails UTF-8
    encoding at send time. Either used to abort the write — and, pre
    per-chunk transactions, roll back the whole batch. Cheap fast-path: a
    clean string costs one substring scan + one encode.
    """
    if "\x00" in text:
        text = text.replace("\x00", "")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


class EmptySummaryError(ValueError):
    """The model returned no parseable summary text.

    A *model miss*, not a code bug: the free local ``summarizer`` returns a
    blank/unparseable completion for a sizable fraction of chunks. Raised as a
    distinct type so the pass can record the miss (for the retry cap) without
    logging a per-chunk ERROR traceback — that floods the log surface (7k/day
    on the agent host) and reads as "on fire" on /status when the pass is in fact
    working (successes land alongside the misses).
    """


def parse_summary(text: str) -> str:
    """Normalize the model output to ``"<brief>\\n\\n<detail>"``.

    Tolerant of casing and of the model omitting one label. If neither
    label is present we keep the whole thing as the brief (better than
    dropping a faithful-but-unlabelled summary). Raises ``EmptySummaryError``
    on empty output so the pass marks it failed rather than storing a blank.
    Output is sanitized (``_sanitize_model_text``) so it is always safely
    writable.
    """
    raw = _sanitize_model_text(text or "").strip()
    if not raw:
        raise EmptySummaryError("empty summary")
    brief = ""
    detail = ""
    for line in raw.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("brief:"):
            brief = stripped[len("brief:") :].strip()
        elif low.startswith("detail:"):
            detail = stripped[len("detail:") :].strip()
        elif detail:
            detail = f"{detail} {stripped}".strip()
    if not brief and not detail:
        return raw
    if not brief:  # label drift — promote first sentence of detail
        brief = detail.split(". ", 1)[0]
    return f"{brief}\n\n{detail}".strip()


# ---------------------------------------------------------------------------
# Output-contract post-check (gr338215)
# ---------------------------------------------------------------------------
#
# gr338215: the shared reasoning-capable backend occasionally bleeds its
# chain-of-thought about the *instructions* into ``content`` instead of (or
# alongside) the actual BRIEF/DETAIL answer — e.g. a stored summary of "at
# most 15 words, self-contained gist in one clause. Something like: \"…\" -
# count words: boxel(1) platform(2)... Good, 11 words." No literal
# self-verification instruction was found in ``_INSTRUCTION_BLOCK`` (it never
# asks the model to count or double-check anything) — the leak reads as an
# infra-level reasoning/content split failure on the backend, not a specific
# prompt phrase, so ``_INSTRUCTION_BLOCK`` above was hardened with an
# explicit "no reasoning / no word count" line as a belt-and-braces measure.
# Since a fully reliable prompt-side fix can't be guaranteed against a
# reasoning model doing this, the contract is enforced fail-closed here: a
# candidate that reads like leaked reasoning is never stored, full stop.

#: Case-insensitive substrings that only ever appear in a candidate when the
#: model is talking ABOUT the instructions rather than answering them —
#: lifted verbatim from ``_INSTRUCTION_BLOCK``'s own wording (a leak that
#: echoes the contract back at us trips on the contract's own words).
_INSTRUCTION_ECHO_SUBSTRINGS: tuple[str, ...] = ("something like:",)

#: Contract phrases that are also ordinary prose ("at most 3 layers", "a
#: self-contained device"), so they only count next to the contract's own
#: nouns. The 2026-10-11 prod dry run of scripts/gist-cleanup showed the bare
#: substrings flagging thousands of clean scientific gists.
_INSTRUCTION_ECHO_RE = re.compile(
    r"at most \d+ words|self-contained (?:gist|clause|summary)|"
    # "miscount words" is content; the leak is the instruction itself.
    r"\bcount (?:the )?words\b|that's (?:about |around |roughly )?\d+ words|"
    # "words: 11" is a tally; "keywords:", "key words:" and "brainish
    # words: <p, t>" are content, so a number must follow.
    r"(?<!key)(?<!key )\bwords:\s*\d",
    re.IGNORECASE,
)

#: More prompt fragments (gr478547): the 'Keep BRIEF <= N words' style budget
#: reminder and the output labels, which :func:`parse_summary` strips from a
#: well-formed answer — so a surviving one is an echo of the prompt.
_PROMPT_FRAGMENT_SUBSTRINGS: tuple[str, ...] = ("keep brief",)

#: Budget reminders and surviving output labels. "≤"/"<=" alone is ordinary
#: maths ("x ≤ 5 nm"), so only a budget phrase counts; labels only at a line
#: start, where :func:`parse_summary` would have stripped a real one.
_PROMPT_FRAGMENT_RE = re.compile(
    r"(?:≤|<=)\s*\d+\s*words|^\s*(?:brief|detail)\s*:",
    re.IGNORECASE | re.MULTILINE,
)

#: Reasoning / chatty openers. A gist is telegraphic ("drop leading articles
#: and pronouns"), so it never starts like this. Anchored at the start of any
#: line of the candidate (reasoning often follows a clean-looking first line).
_REASONING_PREAMBLE_RE = re.compile(
    r"^\s*(?:"
    r"let me|let's|let us|i'll|i will|i need|i should|i can|i'm going|i think|"
    r"okay[,.! ]|ok[,.!]|sure[,.!]|alright[,.!]|hmm\b|wait[,.!]|"
    r"here is|here's|here are|the user|we need|we should|we have|"
    r"looking at"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

#: "First," opens reasoning only as the whole candidate's opener; on a DETAIL
#: line it is an enumeration ("first, X; second, Y") — 2026-10-11 dry run.
_REASONING_OPENER_RE = re.compile(r"\A\s*(?:first[,:]|firstly)", re.IGNORECASE)

#: Contract meta-talk observed in the 2026-10-13 prod audit: the model
#: narrates the BRIEF/DETAIL contract instead of answering it — "adds
#: specifics not in BRIEF: …", "Check BRIEF word count:", "Make sure
#: DETAIL doesn't repeat BRIEF", "(BRIEF: (tabular data) DETAIL:)". A bare
#: all-caps token stays legal (acronym lists: "2D, ARI, AUC, BRIEF,
#: CASIA"), so it only trips in a meta position: followed by a
#: colon/dash, or by a contract verb. Case-sensitive — a lowercased
#: "in brief:" or "the detail must" is ordinary prose.
_CONTRACT_META_CAPS_RE = re.compile(
    r"\b(?:BRIEF|DETAIL)\s*(?::|—|--)"
    r"|\b(?:BRIEF|DETAIL)\s+(?:must|should|cannot|can't|won't|doesn't|"
    r"does not|do not|mentions?|adds?|repeats?|gives|states?|needs?|has|"
    r"is|means|lists?|reads|word count|not)"
)

#: Case-insensitive contract talk: the DETAIL instruction paraphrased back
#: as content ("specifics not in BRIEF", "~1.6k stored gists 2026-10-13")
#: and its verbatim noun list echoed ("quantities, named entities,
#: method, caveats"). Neither phrasing is plausible gloss prose.
_CONTRACT_META_CI_RE = re.compile(
    r"\bspecifics?\s+not\s+in\s+(?:the\s+)?brief\b"
    r"|\bquantities,\s*named\s+entities,\s*method,\s*caveats\b",
    re.IGNORECASE,
)

#: Mid-sentence scratchpad. ``_REASONING_PREAMBLE_RE`` is line-anchored;
#: the same leaks also surface *inside* a gist after sentence-final
#: punctuation or an em-dash: "… repeats. Let me draft:", "… frontier.
#: Wait, DETAIL must…", "… BRIEF. Check: BRIEF ≤ 15". Case-sensitive on
#: purpose — the capital after a sentence break is the tic ("surfaces
#: wait," is a verb, "Let's Talk GenAI" is a course name inside a quote).
_MID_SENTENCE_SCRATCHPAD_RE = re.compile(
    r"(?:[.!?…]['\"’)\]]?\s+|—\s+)"
    r"(?:Let me\b|Let us\b|Wait[,.!—]|Okay[,.!]|Hmm[,.]|Check:|So:)"
)

#: A numbered list is reasoning, not a gist: two or more "1." / "2)" lines.
_NUMBERED_LINE_RE = re.compile(r"^\s*\d+[.)]\s+\S", re.MULTILINE)

#: Hard ceiling on the whole stored summary (BRIEF + DETAIL). The prompt asks
#: for ~15 words + 1-3 terse fragments; this is generous headroom, and past it
#: the text is reasoning run-on, not a gloss.
_SUMMARY_MAX_CHARS = 800

#: A leaked self-verification tally: "boxel(1) platform(2) ... 11 words.".
#: Lowercase word + 1-2 digit count, counting up by one three or more times:
#: one match alone is chemistry or citation notation ("RuO2(110)", "Co(101)",
#: "10(1):19") — 39,762 clean prod gists tripped the old single-match rule —
#: and a non-consecutive run is maths ("sqrt(2), sqrt(3), sqrt(5)").
_TALLY_RE = re.compile(r"\b[a-z][a-z-]*\((\d{1,2})\)")
_TALLY_MIN_MATCHES = 3


def _has_tally(candidate: str) -> bool:
    """Do three word(N) counts run consecutively upward (N, N+1, N+2)?"""
    run, prev = 0, None
    for m in _TALLY_RE.finditer(candidate):
        n = int(m.group(1))
        run = run + 1 if prev is not None and n == prev + 1 else 1
        if run >= _TALLY_MIN_MATCHES:
            return True
        prev = n
    return False


#: A candidate whose BRIEF clause is more than this many times the prompt's
#: own word budget is not a compression failure, it's a different kind of
#: text entirely (usually leaked reasoning running on past the actual gist).
_BRIEF_WORD_OVERSHOOT = 2


#: Sentence-final punctuation. A gist that stops on none of these, and is a
#: verbatim prefix of its own chunk, was cut rather than written.
_SENTENCE_END: tuple[str, ...] = (".", "!", "?", "…", '."', ".'", '?"', '!"')

#: Below this a "prefix" is not evidence of anything — a short chunk's
#: heading, or a gist that legitimately opens with the chunk's own words.
_TRUNCATED_COPY_MIN_CHARS = 20


def _is_truncated_copy(candidate: str, chunk_text: str) -> bool:
    """Is the gist a verbatim prefix of its chunk, stopped mid-sentence?

    Measured on prod 2026-09-18: 1,057 of 121,814 summaries written in a
    week were a verbatim prefix of their own chunk text, all recorded
    ``status='ok'`` — nothing retried them and nothing counted them. The
    reader gets "That said, the new theoretical work that came in overnight
    is directly on point for" and no more.

    A prefix ending on sentence punctuation is *not* this: promoting a short
    chunk's first sentence is a legitimate gist, and what
    :func:`parse_summary` does by design. Only the cut-off case is a failure.
    """
    brief = (candidate or "").split("\n\n", 1)[0].strip()
    source = (chunk_text or "").strip()
    if len(brief) < _TRUNCATED_COPY_MIN_CHARS or not source.startswith(brief):
        return False
    return not brief.endswith(_SENTENCE_END)


#: Paper identifiers a gist may carry only when verifiable (gist guard
#: 2026-10-13): an arXiv id (new ``YYMM.NNNNN`` or legacy
#: ``hep-th/9901001`` shape), a DOI, or a PubMed id. Anything matching
#: these shapes must appear verbatim in the chunk text or in
#: ``ref_identifiers`` of a ref the chunk cites — the prod audit found
#: ~530 stored gists naming ids the source never carried
#: ("doi:10.1126/science.abd1234").
_ARXIV_ID_RE = re.compile(
    r"\barxiv:?\s*(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?",
    re.IGNORECASE,
)
# Parens match only as a balanced, non-empty ``(…)`` group — the same
# bound pdf_sidecar's ``_DOI_SUFFIX`` takes (gr658687): a DOI suffix
# legitimately carries ``10.53469/jrse.2026.08(03).19``, but the audit
# runs on model prose where an *unmatched* closer is typesetting
# (``(10.1234/abc)—a result``). Admitting ``)`` wholesale glued that
# closer plus the trailing ``—a`` into the id, which :func:`_norm_id`'s
# *trailing*-closer strip cannot repair — the chunk text and cited_ids
# hold ``10.1234/abc``, so a real, verifiable DOI was refused.
_DOI_ID_RE = re.compile(
    r"\b(10\.\d{4,9}/(?:[^\s\"'()\[\]<>…]|\([^\s\"'()\[\]<>…]+\))+)"
)
_PUBMED_ID_RE = re.compile(r"\b(?:pmid|pubmed)\s*[:#]?\s*(\d{6,9})\b", re.IGNORECASE)


def _norm_id(kind: str, value: str) -> str:
    """Normalize a ``(kind, value)`` pair to the ``kind:value`` form held in
    ``cited_ids``: lowercased (``ref_identifiers`` stores DOIs lowercase),
    arXiv version suffix dropped so ``2301.12345`` and ``2301.12345v2``
    count as the same paper."""
    v = value.strip().lower()
    # DOIs keep a balanced terminal ``)`` (``…08(03)``, gr658687).
    v = clean_doi(v.rstrip("…")) if kind == "doi" else v.rstrip(".,;:)]…")
    if kind == "arxiv":
        v = re.sub(r"v\d+$", "", v)
    return f"{kind}:{v}"


def _identifier_reason(
    candidate: str, chunk_text: str, cited_ids: frozenset[str]
) -> str | None:
    """First paper identifier in ``candidate`` verifiable nowhere — it must
    appear verbatim in ``chunk_text`` or in ``cited_ids`` (the
    ``kind:value`` set from :func:`fetch_cited_identifiers`: the chunk's
    own ref plus refs linked from the chunk or its ref).

    A gist that names an identifier its source never carried is the model
    recalling an id from parameters — sometimes even a real one, but not
    checkable against this chunk, so it is refused either way.
    """
    hay = (chunk_text or "").lower()
    for kind, raw in (
        [("arxiv", m.group(1)) for m in _ARXIV_ID_RE.finditer(candidate)]
        + [("doi", m.group(1)) for m in _DOI_ID_RE.finditer(candidate)]
        + [("pubmed", m.group(1)) for m in _PUBMED_ID_RE.finditer(candidate)]
    ):
        norm = _norm_id(kind, raw)
        value = norm.split(":", 1)[1]
        if value in hay or norm in cited_ids:
            continue
        return f"identifier {kind}:{value!r} not in chunk text or cited refs"
    return None


def _reject_reason(
    candidate: str,
    chunk_text: str = "",
    cited_ids: frozenset[str] = frozenset(),
) -> str | None:
    """Cheap, deterministic check for leaked reasoning in a candidate summary.

    Runs on :func:`parse_summary`'s output — already normalized to
    ``"brief\\n\\ndetail"``, or an unlabeled blob when the model dropped the
    BRIEF:/DETAIL: labels entirely (exactly the shape gr338215's leak took:
    reasoning prose with no labels, which ``parse_summary`` keeps verbatim
    rather than discarding). Returns the trip reason, or ``None`` when the
    candidate is clean. Deliberately no LLM judge — string/regex checks only,
    so the check itself can never hallucinate or cost a call.

    ``chunk_text``, when given, additionally rejects a gist that is a
    verbatim prefix of its own chunk cut mid-sentence
    (:func:`_is_truncated_copy`) — a copy, not a summary. Together with
    ``cited_ids`` it also grounds the identifier check
    (:func:`_identifier_reason`): an arXiv id / DOI / PMID the chunk text
    never carried and no cited ref resolves is refused by name.
    """
    if not candidate:
        return None
    low = candidate.lower()
    for needle in _INSTRUCTION_ECHO_SUBSTRINGS:
        if needle in low:
            return f"instruction-echo substring {needle!r}"
    if m := _INSTRUCTION_ECHO_RE.search(candidate):
        return f"instruction-echo substring {m.group(0).lower()!r}"
    if _has_tally(candidate):
        return "digit-parenthesis tally pattern"
    for needle in _PROMPT_FRAGMENT_SUBSTRINGS:
        if needle in low:
            return f"prompt-fragment echo {needle!r}"
    if m := _PROMPT_FRAGMENT_RE.search(candidate):
        return f"prompt-fragment echo {m.group(0).strip().lower()!r}"
    if m := _CONTRACT_META_CAPS_RE.search(candidate):
        return f"contract meta-talk {m.group(0).strip()!r}"
    if m := _CONTRACT_META_CI_RE.search(candidate):
        return f"contract meta-talk {m.group(0).strip()!r}"
    if m := _MID_SENTENCE_SCRATCHPAD_RE.search(candidate):
        return f"mid-sentence scratchpad {m.group(0).strip()!r}"
    if _REASONING_PREAMBLE_RE.search(candidate) or _REASONING_OPENER_RE.search(
        candidate
    ):
        return "reasoning preamble"
    if len(_NUMBERED_LINE_RE.findall(candidate)) >= 2:
        return "numbered reasoning list"
    if len(candidate) > _SUMMARY_MAX_CHARS:
        return f"summary over {_SUMMARY_MAX_CHARS} chars ({len(candidate)})"
    brief = candidate.split("\n\n", 1)[0].strip()
    if len(brief) >= 2 and (
        (brief[0] == '"' and brief[-1] == '"')
        or (brief[0] == "'" and brief[-1] == "'")
        or (brief[0] in "“‘" and brief[-1] in "”’")
    ):
        return "quote-wrapped gist"
    brief_words = brief.split()
    if len(brief_words) > _BRIEF_MAX_WORDS * _BRIEF_WORD_OVERSHOOT:
        return f"brief grossly over budget ({len(brief_words)} words)"
    if chunk_text and _is_truncated_copy(candidate, chunk_text):
        return "verbatim prefix of the chunk, cut mid-sentence"
    return _identifier_reason(candidate, chunk_text, cited_ids)


#: Repair attempts after the first contract-violating candidate
#: (gist guard 2026-10-13). The specific trip reason is fed back verbatim
#: so the model can fix *that* problem — an invented identifier, a leaked
#: "Let me draft:" — rather than getting a generic scolding. After this
#: many repairs the chunk keeps its old gist (or none) and the refusal is
#: recorded on the lease (``_mark_failed``), where the retry cap and the
#: ``scripts/gist-cleanup`` repair sweep find it.
GIST_REPAIR_ATTEMPTS = 2

#: The length-overrun rejection :func:`_reject_reason` returns
#: (``f"brief grossly over budget ({n} words)"``). It means the rung
#: cannot compress to the gist budget — a capability miss, not a
#: wording slip — so re-prompting the same model re-bills the same
#: failure. With a bigger rung wired the first such verdict skips the
#: repair turns and escalates straight away (gr576133), and
#: :class:`_RungHealth` counts it toward the per-model cooldown.
_BRIEF_OVERRUN_PREFIX = "brief grossly over budget"


class GistRejectedError(ValueError):
    """Every repair attempt still failed the output contract.

    The write is refused (the chunk keeps its old gist, or none); the
    reason rides along in the message so ``_mark_failed``'s ``last_error``
    names what to fix on the next pass.
    """


def _repair_message(reason: str) -> dict[str, str]:
    """The user turn appended after a rejected candidate — the *specific*
    contract reason plus the two-line reminder."""
    return {
        "role": "user",
        "content": (
            f"That reply was rejected: {reason}. Output ONLY the two "
            "required lines, BRIEF: and DETAIL: — no reasoning, no "
            "commentary, no word tallies, and only identifiers that appear "
            "verbatim in the passage."
        ),
    }


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def write_chunk_summary(
    conn: Any,
    chunk_id: int,
    *,
    summarizer: str,
    text: str,
    prompt_hash: str,
    token_count: int | None,
) -> None:
    """Write the terminal ``ok`` summary and release the chunk's claim.

    Store-side enforcement of the output contract (gist guard 2026-10-13):
    the same :func:`_reject_reason` the generation pass applies runs here
    too — scratchpad and unverifiable identifiers are refused with the
    specific reason as :class:`~precis.errors.BadInput`, so every writer
    (this worker, an MCP put/edit, an import) gets the same answer and the
    existing gist is left in place. A chunk deleted mid-pass has no row
    to check; the INSERT's FK then raises as before.
    """
    row = conn.execute(
        "SELECT text FROM chunks WHERE chunk_id = %s", (chunk_id,)
    ).fetchone()
    if row is not None:
        cited = fetch_cited_identifiers(conn, [chunk_id]).get(chunk_id, frozenset())
        reason = _reject_reason(str(text), str(row[0]), cited_ids=cited)
        if reason is not None:
            raise BadInput(
                f"chunk {chunk_id} gist refused: {reason}",
                next="fix the gist text — identifiers must appear in the "
                "chunk or a cited ref, and no reasoning may leak",
            )
    conn.execute(
        """
        INSERT INTO chunk_summaries
            (chunk_id, summarizer, text, prompt_hash, token_count, status,
             content_sha)
        VALUES (%s, %s, %s, %s, %s, 'ok',
                (SELECT content_sha FROM chunks WHERE chunk_id = %s))
        ON CONFLICT (chunk_id, summarizer) DO UPDATE
           SET text = EXCLUDED.text,
               prompt_hash = EXCLUDED.prompt_hash,
               token_count = EXCLUDED.token_count,
               status = 'ok',
               last_error = NULL,
               content_sha = EXCLUDED.content_sha,
               attempts = chunk_summaries.attempts + 1
        """,
        (chunk_id, summarizer, text, prompt_hash, token_count, chunk_id),
    )
    conn.execute(
        "DELETE FROM chunk_claims WHERE chunk_id = %s AND artifact = %s",
        (chunk_id, summarizer),
    )


def _mark_failed(
    conn: Any, chunk_id: int, *, summarizer: str, error: str, transient: bool = False
) -> None:
    """Record one failure. Bumps the lease's ``attempts`` and keeps
    the claim row (``claimed_at = now()`` = backoff via the cooldown reaper) so
    a transient failure retries. Once ``attempts`` reaches the cap the failure
    is terminal: write a ``failed`` marker to chunk_summaries and DELETE the
    claim, so the poison chunk leaves the claims table and is never re-claimed.

    ``transient=True`` (an empty-completion backend miss) applies the far
    looser ``MAX_SUMMARIZE_EMPTY_ATTEMPTS`` cap instead of the tight
    ``MAX_SUMMARIZE_ATTEMPTS``: a transient backend outage must never drive a
    *summarizable* chunk to a terminal ``failed`` marker after a few unlucky
    windows — that silently drops corpus coverage (the 92k-embeds disease).

    A GONE lease means another worker reaped it (this worker outlived the
    cooldown) and already drove the chunk to a terminal state — usually a
    fresh ``status='ok'`` summary. Write **nothing** then: this used to upsert
    a terminal ``failed`` marker, clobbering that fresh ``ok`` row, and
    nothing ever repaired it (the fresh claim's ``NOT EXISTS`` excludes any
    existing chunk_summaries row regardless of status). Belt-and-braces, the
    terminal upsert below also refuses to overwrite an ``ok`` row."""
    err = _sanitize_model_text((error or "").strip()[:1000])
    row = conn.execute(
        """
        UPDATE chunk_claims SET attempts = attempts + 1, claimed_at = now()
         WHERE chunk_id = %s AND artifact = %s
        RETURNING attempts
        """,
        (chunk_id, summarizer),
    ).fetchone()
    if row is None:
        # Lease reaped by a sibling → the chunk reached a terminal state
        # elsewhere; a stale failure report must not clobber it.
        return
    attempts = int(row[0])
    cap = MAX_SUMMARIZE_EMPTY_ATTEMPTS if transient else MAX_SUMMARIZE_ATTEMPTS
    if attempts < cap:
        return
    conn.execute(
        """
        INSERT INTO chunk_summaries
            (chunk_id, summarizer, status, last_error, attempts, content_sha)
        VALUES (%s, %s, 'failed', %s, %s,
                (SELECT content_sha FROM chunks WHERE chunk_id = %s))
        ON CONFLICT (chunk_id, summarizer) DO UPDATE
           SET status = CASE WHEN chunk_summaries.status = 'ok'
                              AND chunk_summaries.content_sha IS NULL
                             THEN 'ok' ELSE 'failed' END,
               last_error = EXCLUDED.last_error,
               attempts = EXCLUDED.attempts,
               content_sha = EXCLUDED.content_sha
         WHERE chunk_summaries.status <> 'ok'
            OR chunk_summaries.content_sha IS DISTINCT FROM EXCLUDED.content_sha
        """,
        (chunk_id, summarizer, err, attempts, chunk_id),
    )
    conn.execute(
        "DELETE FROM chunk_claims WHERE chunk_id = %s AND artifact = %s",
        (chunk_id, summarizer),
    )


# ---------------------------------------------------------------------------
# Pass
# ---------------------------------------------------------------------------


@dataclass
class _Outcome:
    """Per-chunk result of the (parallelisable) completion phase."""

    claim: _Claimed
    prompt_hash: str
    summary: str | None
    token_count: int | None
    error: Exception | None
    #: Trip reason when the output contract caught the first candidate, even
    #: if a repair attempt then produced a usable gist — the pass's own rate
    #: signal for "the summarizer is misbehaving", which the per-chunk
    #: WARNING alone does not aggregate anywhere.
    rejected: str | None = None
    #: True when the chunk was never dispatched because the process started
    #: draining — the claim is left for the cooldown reaper (the same
    #: between-phases shape a crash leaves), never recorded as a failure.
    drained: bool = False


def _heartbeat_leases(
    store: PoolStore, chunk_ids: list[int], *, summarizer: str
) -> None:
    """Re-stamp ``claimed_at`` on the batch's still-held leases.

    Called from the *main* thread after each per-chunk LLM completion, in its
    own tiny autocommit-style transaction (no lock is ever held across an LLM
    call). This keeps ``SUMMARY_LEASE_COOLDOWN_MIN`` honest regardless of
    batch size: without it the LLM phase's worst case (batch_size × per-call
    timeout) outruns the cooldown and a sibling node reaps — and re-pays —
    chunks a live worker is still processing (and, pre fix, could then have
    its late failure report clobber the sibling's fresh summary). Best-effort:
    a missed heartbeat only risks a benign double-process, so failures are
    logged, never raised.
    """
    if not chunk_ids:
        return
    try:
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE chunk_claims SET claimed_at = now() "
                "WHERE artifact = %s AND chunk_id = ANY(%s)",
                (summarizer, chunk_ids),
            )
    except Exception:  # pragma: no cover - defensive
        log.warning("llm_summarize: lease heartbeat failed", exc_info=True)


def _is_numeric_dump(text: str) -> bool:
    """True if the chunk is mostly digits — a data table or coordinate dump.

    The claim filters cheaply (length/kind) in SQL; this catches the
    numeric/coordinate dumps that aren't worth an LLM call (they only invite
    hallucinated meaning). Cheap pure-Python char count, run on the ≤batch_size
    claimed rows — not on the whole table.
    """
    if not text:
        return False
    return sum(c.isdigit() for c in text) / len(text) > MAX_DIGIT_FRACTION


def _contract_gate(claim: _Claimed) -> Callable[[Any], bool | str]:
    """The output contract as the router's hard gate (an ``AcceptFn``).

    Threaded into ``LlmRequest.accept`` when the client is a
    :class:`DispatchClient`: a candidate that trips :func:`_reject_reason`
    is a *recorded* gate rejection — the attempt's route-log row carries
    ``features.gate_verdict='rejected'`` plus the trip reason — instead of
    an invisible caller-side retry (gr595543). An empty/unparseable reply
    rejects as ``"empty summary"``, the same verdict :func:`parse_summary`
    applies.
    """

    def _gate(result: Any) -> bool | str:
        try:
            candidate = parse_summary(result.text)
        except EmptySummaryError:
            return "empty summary"
        return _reject_reason(candidate, claim.text, cited_ids=claim.cited_ids) or True

    return _gate


def _complete_gated(
    client: Any,
    messages: list[dict[str, str]],
    *,
    gate: Callable[[Any], bool | str],
) -> Any:
    """``client.complete`` with the hard gate threaded in when the client
    routes: a :class:`DispatchClient` stamps ``features.gate_verdict`` on
    the attempt's row (and a multi-rung chain escalates the rejection);
    a bare ``LlmClient`` just completes, as it always has."""
    if isinstance(client, DispatchClient):
        return client.complete(messages, accept=gate)
    return client.complete(messages)


def _result_model(client: Any, result: Any) -> str | None:
    """The model name a completion result carries, for logs and health.

    Preference order: the router's ``LlmResult.model`` (the booked model
    of the rung that actually ran), the wire-observed ``response_model``
    / ``observed.model`` (what the backend says served it), then the
    client's own configured model. ``None`` when nothing reports one —
    the caller logs ``model=unreported`` rather than guessing.
    """
    for attr in ("model", "response_model"):
        m = getattr(result, attr, None)
        if isinstance(m, str) and m:
            return m
    observed = getattr(result, "observed", None)
    if isinstance(observed, dict):
        m = observed.get("model")
        if isinstance(m, str) and m:
            return m
    if isinstance(client, LlmClient):
        return client._config.model
    m = getattr(client, "model", None)
    return m if isinstance(m, str) and m else None


def _rung_key(client: Any) -> str:
    """A stable per-rung key for :class:`_RungHealth`: the client's
    pinned/configured model, else its dispatch ``source``, else its
    type. The health record also maps this key to the model name a
    result reports, so a ``model=None`` dispatch client still cools the
    model its chain actually served."""
    if isinstance(client, LlmClient):
        return client._config.model
    m = getattr(client, "model", None)
    if isinstance(m, str) and m:
        return m
    s = getattr(client, "source", None)
    if isinstance(s, str) and s:
        return s
    return type(client).__name__


class _RungHealth:
    """Rolling per-model first-candidate outcomes → a measured cooldown.

    Fed by each ``_gen`` first-candidate verdict (:meth:`record`): a
    clean candidate, or the contract's trip reason. Once a rung has at
    least ``min_samples`` outcomes in its rolling ``window`` and at
    least ``rate`` of them are length rejections
    (:data:`_BRIEF_OVERRUN_PREFIX` — the model cannot compress to the
    gist budget, so repairs and retries re-bill the same failure),
    :meth:`cooling` is true for ``cooldown_s``: the pass sends chunks
    straight to the bigger rung instead of paying the primary for a
    measured-bad sample (gr576133). The lapse clears the flag — the
    next chunk probes the primary again, and a still-overrunning rung
    re-arms on the recorded verdict.

    Thread-safe: the completion phase runs in a thread pool. Clock is
    injectable for tests.
    """

    def __init__(
        self,
        *,
        min_samples: int = 20,
        rate: float = 0.5,
        window: int = 40,
        cooldown_s: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_samples = min_samples
        self._rate = rate
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._samples: dict[str, deque[bool]] = defaultdict(
            lambda: deque(maxlen=window)
        )
        self._cooling_until: dict[str, float] = {}
        #: rung key → last model name its results reported, so a
        #: ``model=None`` dispatch client maps onto the model its chain
        #: actually served.
        self._rung_models: dict[str, str] = {}

    def record(self, rung: str, model: str | None, verdict: str | None) -> None:
        """One first-candidate verdict for ``rung``: ``verdict=None``
        is clean, a contract reason is a rejection — a
        :data:`_BRIEF_OVERRUN_PREFIX` reason counts toward the cooldown.
        ``model`` is the name the result reported, kept as the samples
        key so the learning follows the model, not the client."""
        key = model or rung
        with self._lock:
            if model:
                self._rung_models[rung] = model
            samples = self._samples[key]
            samples.append(
                verdict is not None and verdict.startswith(_BRIEF_OVERRUN_PREFIX)
            )
            if len(samples) >= self._min_samples and key not in self._cooling_until:
                overrun_rate = sum(samples) / len(samples)
                if overrun_rate >= self._rate:
                    self._cooling_until[key] = self._clock() + self._cooldown_s
                    log.warning(
                        "llm_summarize: model=%s length-reject rate %.0f%% over "
                        "%d samples; sending chunks straight to escalate for %ds",
                        key,
                        overrun_rate * 100,
                        len(samples),
                        int(self._cooldown_s),
                    )

    def cooling(self, rung: str) -> bool:
        """True while ``rung``'s model is inside its measured cooldown.
        A lapsed cooldown clears — the next call is the probe."""
        with self._lock:
            key = self._rung_models.get(rung, rung)
            until = self._cooling_until.get(key)
            if until is None:
                return False
            if self._clock() >= until:
                del self._cooling_until[key]
                return False
            return True


#: The pass-level default — learning persists across passes in the
#: worker process (a batch can be smaller than ``min_samples``). Tests
#: inject their own instance (and clock) via ``rung_health=``.
_RUNG_HEALTH = _RungHealth()


@dataclass
class _Gen:
    """One rung's gated generation sequence (first candidate + repair
    turns): the passing candidate, or the terminal rejection with its
    first + last trip reasons. ``drained`` marks a mid-sequence SIGTERM
    stop — the lease stays for the reaper. ``model`` is the name the
    FIRST result reported (``_result_model``) — the rung
    ``first_reason``'s verdict belongs to, so ``_RungHealth`` attributes
    the overrun to the model that produced it. ``last_model`` is the
    name the terminal-rejection result reported — a router can serve a
    different model on a repair turn mid-sequence, and the refusal log
    must name the model that actually failed, not the first."""

    summary: str | None = None
    total_tokens: int | None = None
    first_reason: str | None = None
    reason: str | None = None
    drained: bool = False
    model: str | None = None
    last_model: str | None = None


def _gen(
    client: Any,
    messages: list[dict[str, str]],
    *,
    claim: _Claimed,
    gate: Callable[[Any], bool | str],
    may_escalate: bool = False,
) -> _Gen:
    """One rung's generation sequence: the first candidate plus up to
    :data:`GIST_REPAIR_ATTEMPTS` repair turns, each dispatched under
    ``gate`` so its attempt's row records the verdict. Returns the
    passing candidate, ``drained``, or the terminal rejection reason.

    ``may_escalate`` says the caller has a bigger rung wired: a first
    candidate rejected as :data:`_BRIEF_OVERRUN_PREFIX` then skips the
    repair turns and returns the rejection — the rung cannot compress
    to the gist budget, so re-prompting it re-bills the same failure
    (gr576133) and the caller escalates instead. ``False`` keeps the
    repair loop exactly as before."""
    result = _complete_gated(client, messages, gate=gate)
    model = _result_model(client, result)
    # The model that produced the candidate under review — refreshed per
    # repair turn so each warning names its own attempt's model, while
    # ``model`` stays the first result's for ``_RungHealth`` attribution
    # (a router can switch rungs mid-sequence).
    attempt_model = model
    summary = parse_summary(result.text)
    reason = _reject_reason(summary, claim.text, cited_ids=claim.cited_ids)
    if reason is None:
        return _Gen(summary=summary, total_tokens=result.total_tokens, model=model)
    first_reason = reason
    log.warning(
        "llm_summarize: chunk_id=%s candidate rejected (%s) model=%s: %r",
        claim.chunk_id,
        reason,
        attempt_model or "unreported",
        summary[:80],
    )
    if may_escalate and reason.startswith(_BRIEF_OVERRUN_PREFIX):
        return _Gen(reason=reason, first_reason=first_reason, model=model)
    convo = list(messages)
    for _repair in range(GIST_REPAIR_ATTEMPTS):
        if _repair:
            log.warning(
                "llm_summarize: chunk_id=%s candidate rejected (%s) model=%s: %r",
                claim.chunk_id,
                reason,
                attempt_model or "unreported",
                summary[:80],
            )
        if drain_requested():
            return _Gen(drained=True, first_reason=first_reason, model=model)
        convo += [
            {"role": "assistant", "content": result.text},
            _repair_message(reason),
        ]
        result = _complete_gated(client, convo, gate=gate)
        attempt_model = _result_model(client, result)
        summary = parse_summary(result.text)
        reason = _reject_reason(summary, claim.text, cited_ids=claim.cited_ids)
        if reason is None:
            return _Gen(
                summary=summary,
                total_tokens=result.total_tokens,
                first_reason=first_reason,
                model=model,
            )
    return _Gen(
        reason=reason,
        first_reason=first_reason,
        model=model,
        last_model=attempt_model,
    )


def run_llm_summarize_pass(
    store: PoolStore,
    *,
    client: Any,
    escalate_client: Any | None = None,
    summarizer: str = SUMMARIZER_NAME,
    batch_size: int = 16,
    concurrency: int = 1,
    rung_health: _RungHealth | None = None,
) -> dict[str, int]:
    """One pass over the LLM-summary queue.

    Returns ``{"claimed": N, "ok": K, "failed": F}``. A poison-pill chunk is
    marked failed and the batch continues.

    Three phases, each with its own short transaction(s) so **no DB lock or
    xmin snapshot is held across an LLM call** — the long batch-spanning
    transaction was what starved autovacuum on the hot tables:

    1. **Claim** (short txn): lease the batch (``chunk_claims`` rows) and
       prefetch each distinct ref's doc card — the shared, cache-hot prompt
       prefix — then COMMIT, releasing the locks.
    2. **Complete** (no long txn): build prompts and run the LLM calls via a
       thread pool of width ``concurrency``. The worker threads never touch a
       DB connection (psycopg connections are not thread-safe); the main
       thread heartbeats the batch's leases after each completion
       (``_heartbeat_leases``, a tiny txn of its own) so the cooldown reaper
       measures worker *liveness*, not batch length. Width should match the
       backend's ``--parallel`` slot count.
    3. **Write** (one tiny txn *per chunk*): write outcomes in claim order; a
       success writes the summary and DELETEs the lease, a failure bumps the
       lease's attempts (``claimed_at`` is the retry-backoff clock) or goes
       terminal at the cap. Per-chunk transactions on purpose: one poison row
       (e.g. a NUL byte psycopg rejects) used to roll back the whole batch —
       siblings' summaries, failure markers, attempt bumps and lease deletes —
       so the poison chunk retried forever (its attempts never committed, the
       cap never engaged) and the good summaries were re-paid every cycle. A
       write that still fails goes through the normal ``_mark_failed`` path.
       A crashed worker between phases simply leaves leases that the cooldown
       re-claims.

    ``escalate_client`` (optional — ``PRECIS_SUMMARIZE_ESCALATE_MODEL``):
    a DISTINCT client bound to a bigger rung. A first ``brief grossly
    over budget`` verdict escalates immediately — the rung cannot
    compress to the gist budget, so repairs re-bill the same failure
    (gr576133); any other contract trip escalates once the repair turns
    exhaust, inside the same router run — attempt N+1 on a bigger rung
    (gr595543), mirroring classify's gate/escalate shape. While
    ``rung_health`` has the rung cooled for measured overrunning, chunks
    bypass it entirely. ``None`` keeps the terminal refusal.

    ``rung_health`` (optional — :data:`_RUNG_HEALTH`): the rolling
    per-model verdict record. A rung measured to keep overrunning the
    brief budget is skipped for its cooldown — chunks go straight to
    the bigger rung — then probed again. Meaningful only with an
    ``escalate_client`` wired; without one there is nowhere else to
    send the chunk and the primary is always billed.
    """
    # Clamp before anything else — mirrors classify.py's run_classify_pass
    # (see MAX_CONCURRENCY_ENV above).
    from precis.content import stood_down

    if message := stood_down("memory", "run llm summarize pass"):
        import logging

        logging.getLogger(__name__).info(message)
        return {"claimed": 0, "ok": 0, "failed": 0}

    concurrency = max(1, min(concurrency, _max_concurrency()))
    health = rung_health if rung_health is not None else _RUNG_HEALTH

    if drain_requested():
        # A draining worker takes no new work (gr575071): every dispatch a
        # claimed batch would make is refused by the router's drain arm
        # anyway, so claiming is a tight claim→refuse loop that floods
        # llm_call_log for the whole drain window.
        return {"claimed": 0, "ok": 0, "failed": 0}

    # Phase 1 — claim + prefetch cards and cited-identifier sets in one
    # short transaction, then commit.
    card_cache: dict[int, str] = {}
    with store.pool.connection() as conn:
        rows = claim_chunks_without_summary(
            conn, summarizer=summarizer, limit=batch_size
        )
        cited = fetch_cited_identifiers(conn, [r.chunk_id for r in rows])
        rows = [replace(r, cited_ids=cited.get(r.chunk_id, frozenset())) for r in rows]
        for claim in rows:
            if not _is_numeric_dump(claim.text) and claim.ref_id not in card_cache:
                card_cache[claim.ref_id] = fetch_doc_card(conn, claim.ref_id)
    if not rows:
        return {"claimed": 0, "ok": 0, "failed": 0}
    claimed = len(rows)
    ok = failed = 0

    # Phase 2 — build prompts + LLM completion. No DB transaction is held.
    # Numeric/coordinate dumps skip the LLM entirely (tagged in the write phase).
    numeric_dumps: list[_Claimed] = []
    prepared: list[tuple[_Claimed, list[dict[str, str]], str]] = []
    for claim in rows:
        if _is_numeric_dump(claim.text):
            numeric_dumps.append(claim)
            continue
        messages = build_messages(claim, doc_card=card_cache.get(claim.ref_id, ""))
        prompt_hash = hashlib.sha256(
            json.dumps(messages, sort_keys=True).encode("utf-8")
        ).hexdigest()
        prepared.append((claim, messages, prompt_hash))

    def _complete(item: tuple[_Claimed, list[dict[str, str]], str]) -> _Outcome:
        claim, messages, prompt_hash = item
        empty_exc: EmptySummaryError | None = None
        busy_exc: DispatchError | None = None
        gate = _contract_gate(claim)
        rkey = _rung_key(client)
        # One chunk's whole attempt *sequence* — first candidate, repair
        # turns, escalation — is one router run (gr595543): every dispatch
        # a routed client makes in here shares its run_id with ascending
        # attempt ordinals, so "small rung lost the gate, bigger rung
        # answered" is countable instead of invisible.
        with run_scope():
            for attempt in range(EMPTY_RETRY_ATTEMPTS + 1):
                if drain_requested():
                    # The drain flag flipped mid-pass (SIGTERM): no further
                    # dispatches — the router's drain arm would refuse them
                    # anyway (gr575071). A chunk never attempted keeps its
                    # lease for the cooldown reaper (drained, not failed);
                    # one that already missed keeps the transient it
                    # recorded.
                    return _Outcome(
                        claim,
                        prompt_hash,
                        None,
                        None,
                        empty_exc or busy_exc,
                        drained=empty_exc is None and busy_exc is None,
                    )
                # A rung measured to keep overrunning the brief budget is
                # skipped for its cooldown: the chunk goes straight to the
                # bigger rung instead of re-billing the primary for a
                # measured-bad sample (gr576133).
                cooled = escalate_client is not None and health.cooling(rkey)
                try:
                    if cooled:
                        gen = _gen(escalate_client, messages, claim=claim, gate=gate)
                        health.record(
                            _rung_key(escalate_client), gen.model, gen.first_reason
                        )
                    else:
                        gen = _gen(
                            client,
                            messages,
                            claim=claim,
                            gate=gate,
                            may_escalate=escalate_client is not None,
                        )
                        health.record(rkey, gen.model, gen.first_reason)
                    # Fail-closed output contract (gr338215, gist guard
                    # 2026-10-13): never store a candidate that reads like
                    # leaked reasoning or names an identifier the chunk
                    # does not carry. A rejection goes back to the model
                    # with the specific reason for up to
                    # GIST_REPAIR_ATTEMPTS repairs — except a first
                    # "brief grossly over budget" verdict, which skips
                    # repairs outright (the rung cannot compress to the
                    # gist budget, so re-prompting re-bills the same
                    # failure, gr576133). Still failing, the
                    # chunk escalates to the wired bigger rung
                    # (escalate_client — attempt N+1 on this same run),
                    # and only a rung-2 refusal refuses the write — the
                    # old gist (or none) stays and the reason lands on the
                    # lease's failure record via _mark_failed.
                    if gen.drained:
                        return _Outcome(
                            claim,
                            prompt_hash,
                            None,
                            None,
                            empty_exc or busy_exc,
                            gen.first_reason,
                            drained=empty_exc is None and busy_exc is None,
                        )
                    if gen.summary is not None:
                        return _Outcome(
                            claim,
                            prompt_hash,
                            gen.summary,
                            gen.total_tokens,
                            None,
                            gen.first_reason,
                        )
                    refused = gen.reason
                    # The refusal names the model that produced the LAST
                    # rejected candidate — a router may serve another
                    # model mid-sequence; ``gen.model`` stays the first
                    # candidate's for the health record above.
                    refused_model = gen.last_model or gen.model
                    if not cooled and escalate_client is not None:
                        if drain_requested():
                            return _Outcome(
                                claim,
                                prompt_hash,
                                None,
                                None,
                                empty_exc or busy_exc,
                                gen.first_reason,
                                drained=empty_exc is None and busy_exc is None,
                            )
                        # Escalation: the bigger rung's generation sequence
                        # continues the same run — attempt N+1 on a bigger
                        # rung, not a new run and not another same-model
                        # retry (gr576133).
                        esc = _gen(escalate_client, messages, claim=claim, gate=gate)
                        health.record(
                            _rung_key(escalate_client), esc.model, esc.first_reason
                        )
                        if esc.drained:
                            return _Outcome(
                                claim,
                                prompt_hash,
                                None,
                                None,
                                empty_exc or busy_exc,
                                gen.first_reason,
                                drained=empty_exc is None and busy_exc is None,
                            )
                        if esc.summary is not None:
                            return _Outcome(
                                claim,
                                prompt_hash,
                                esc.summary,
                                esc.total_tokens,
                                None,
                                gen.first_reason,
                            )
                        refused = esc.reason or refused
                        refused_model = esc.last_model or esc.model or refused_model
                    log.warning(
                        "llm_summarize: chunk_id=%s gist refused after %d repairs "
                        "(%s) model=%s; keeping existing summary",
                        claim.chunk_id,
                        GIST_REPAIR_ATTEMPTS,
                        refused,
                        refused_model or "unreported",
                    )
                    return _Outcome(
                        claim,
                        prompt_hash,
                        None,
                        None,
                        GistRejectedError(f"gist refused: {refused}"),
                        gen.first_reason,
                    )
                except EmptySummaryError as exc:
                    # A model/backend miss, not a bug — no per-chunk ERROR
                    # traceback (it floods the log surface). Recorded below
                    # only if *every* retry also comes back empty (a sustained
                    # window); the caller emits one aggregated WARNING per
                    # batch.
                    empty_exc = exc
                    # An empty candidate tripped the hard gate (its row
                    # recorded the rejection) — with a bigger rung wired,
                    # that rejection IS the escalation trigger (gr595543):
                    # attempt N+1 on the same run, not another invisible
                    # same-model retry that never reaches the escalation
                    # (gr576133). A ``cooled`` attempt already ran the
                    # bigger rung — its own miss stands, no second bill.
                    if (
                        escalate_client is not None
                        and not cooled
                        and not drain_requested()
                    ):
                        try:
                            esc = _gen(
                                escalate_client, messages, claim=claim, gate=gate
                            )
                            health.record(
                                _rung_key(escalate_client),
                                esc.model,
                                esc.first_reason,
                            )
                        except EmptySummaryError:
                            esc = None  # the bigger rung missed too
                        except DispatchError as exc:
                            # An escalation dispatch fault is still THIS
                            # chunk's outcome — escaping _complete would
                            # abort the batch before any outcome persisted
                            # (gr595543 review). A genuine failure fails the
                            # chunk; a paused one (all slots busy) joins the
                            # backoff below, exactly as the outer handler.
                            if not exc.paused:
                                log.exception(
                                    "llm_summarize: chunk_id=%s failed",
                                    claim.chunk_id,
                                )
                                return _Outcome(claim, prompt_hash, None, None, exc)
                            busy_exc = exc
                            esc = None
                        except Exception as exc:  # a genuine error — per chunk
                            log.exception(
                                "llm_summarize: chunk_id=%s failed", claim.chunk_id
                            )
                            return _Outcome(claim, prompt_hash, None, None, exc)
                        if esc is not None:
                            if esc.drained:
                                return _Outcome(
                                    claim,
                                    prompt_hash,
                                    None,
                                    None,
                                    empty_exc or busy_exc,
                                    "empty summary",
                                    drained=empty_exc is None and busy_exc is None,
                                )
                            if esc.summary is not None:
                                return _Outcome(
                                    claim,
                                    prompt_hash,
                                    esc.summary,
                                    esc.total_tokens,
                                    None,
                                    "empty summary",
                                )
                            if esc.reason is not None:
                                # The bigger rung ran but lost the contract —
                                # terminal, same verdict shape as the
                                # small-rung refusal below.
                                return _Outcome(
                                    claim,
                                    prompt_hash,
                                    None,
                                    None,
                                    GistRejectedError(f"gist refused: {esc.reason}"),
                                    "empty summary",
                                )
                            # reason-less, summary-less: fall through to the
                            # small-client retry loop below.
                    if attempt < EMPTY_RETRY_ATTEMPTS:
                        time.sleep(EMPTY_RETRY_BACKOFF_S * (attempt + 1))
                except DispatchError as exc:
                    if not exc.paused:
                        # A genuine dispatch/transport failure — no retry.
                        log.exception(
                            "llm_summarize: chunk_id=%s failed", claim.chunk_id
                        )
                        return _Outcome(claim, prompt_hash, None, None, exc)
                    # All local serving slots busy — router.DispatchError.paused
                    # is an expected, self-clearing backoff signal under
                    # contention, not a bug. Same "no per-chunk ERROR
                    # traceback" treatment as EmptySummaryError above (it
                    # floods the log surface and reads as an outage on
                    # /status even while summaries keep landing).
                    busy_exc = exc
                    if attempt < EMPTY_RETRY_ATTEMPTS:
                        time.sleep(EMPTY_RETRY_BACKOFF_S * (attempt + 1))
                except Exception as exc:  # a genuine error — recorded below
                    log.exception("llm_summarize: chunk_id=%s failed", claim.chunk_id)
                    return _Outcome(claim, prompt_hash, None, None, exc)
            return _Outcome(claim, prompt_hash, None, None, empty_exc or busy_exc)

    # The slow phase. ex.map preserves order, so writes stay deterministic.
    # After each completion the MAIN thread heartbeats the batch's leases so
    # the cooldown can stay far below batch_size × timeout. (ex.map yields in
    # submission order, so the gap between heartbeats is bounded by one
    # per-call timeout — well inside the cooldown.)
    batch_ids = [c.chunk_id for c in rows]
    outcomes: list[_Outcome] = []
    if concurrency <= 1:
        for item in prepared:
            outcome = _complete(item)
            outcomes.append(outcome)
            if outcome.drained:
                break  # draining: stop walking the batch now
            _heartbeat_leases(store, batch_ids, summarizer=summarizer)
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            for outcome in ex.map(_complete, prepared):
                outcomes.append(outcome)
                _heartbeat_leases(store, batch_ids, summarizer=summarizer)

    # Phase 3 — write outcomes back, one tiny transaction per chunk so a
    # poison row cannot discard its siblings' writes (see the docstring).
    def _record_failure(chunk_id: int, error: str, *, transient: bool = False) -> None:
        try:
            with store.pool.connection() as fconn:
                _mark_failed(
                    fconn,
                    chunk_id,
                    summarizer=summarizer,
                    error=error,
                    transient=transient,
                )
        except Exception:  # keep the batch going; the lease reaper retries it
            log.exception(
                "llm_summarize: failure-marker write failed chunk_id=%s", chunk_id
            )

    def _record_summary(
        chunk_id: int, *, text: str, prompt_hash: str, token_count: int | None
    ) -> bool | None:
        """True = written, False = failed, None = chunk retired mid-pass."""
        try:
            with store.pool.connection() as wconn:
                write_chunk_summary(
                    wconn,
                    chunk_id,
                    summarizer=summarizer,
                    text=text,
                    prompt_hash=prompt_hash,
                    token_count=token_count,
                )
            return True
        except psycopg.errors.ForeignKeyViolation:
            # Body chunks are DELETE+INSERT, so the claimed chunk can vanish
            # between pickup and this insert. Nothing to summarize; not an error.
            log.debug(
                "llm_summarize: chunk_id=%s retired mid-pass; skipping summary",
                chunk_id,
            )
            return None
        except Exception as exc:
            log.exception("llm_summarize: summary write failed chunk_id=%s", chunk_id)
            _record_failure(chunk_id, str(exc))
            return False

    for claim in numeric_dumps:
        wrote = _record_summary(
            claim.chunk_id,
            text=NUMERIC_DUMP_TAG,
            prompt_hash=hashlib.sha256(NUMERIC_DUMP_TAG.encode()).hexdigest(),
            token_count=None,
        )
        ok += 1 if wrote else 0
        failed += 1 if wrote is False else 0
    empty = 0
    busy = 0
    for o in outcomes:
        if o.drained:
            continue  # never dispatched — the lease stays for the reaper
        if o.error is not None or o.summary is None:
            is_empty = isinstance(o.error, EmptySummaryError)
            is_busy = isinstance(o.error, DispatchError) and o.error.paused
            _record_failure(
                o.claim.chunk_id, str(o.error), transient=is_empty or is_busy
            )
            failed += 1
            if is_empty:
                empty += 1
            elif is_busy:
                busy += 1
        else:
            wrote = _record_summary(
                o.claim.chunk_id,
                text=o.summary,
                prompt_hash=o.prompt_hash,
                token_count=o.token_count,
            )
            if wrote:
                ok += 1
            elif wrote is False:
                failed += 1
    if empty:
        # One aggregated line per batch instead of a per-chunk ERROR traceback
        # (the free local model misses on a sizable fraction; ~7k/day of ERROR
        # tracebacks on the agent host otherwise, which reads as an outage on /status
        # even though summaries are landing). Recorded per chunk above for the
        # retry cap; surfaced here only as a rate.
        log.warning(
            "llm_summarize: %d/%d chunks returned an empty summary "
            "(model miss; recorded for retry)",
            empty,
            len(outcomes),
        )
    rejected = sum(1 for o in outcomes if o.rejected)
    if rejected:
        # The output contract's own rate. Each one is logged per chunk with
        # its reason above; this is the line that says whether it is a
        # one-off or the model drifting off contract across the batch.
        log.warning(
            "llm_summarize: %d/%d candidates failed the output contract "
            "(retried or fell back to a deterministic gist)",
            rejected,
            len(outcomes),
        )
    if busy:
        # Same treatment for router.DispatchError.paused (all local serving
        # slots busy) — an expected contention backoff, not a bug; one
        # aggregated line instead of a per-chunk ERROR traceback.
        log.warning(
            "llm_summarize: %d/%d chunks backed off (all local serving "
            "slots busy; recorded for retry)",
            busy,
            len(outcomes),
        )
    return {"claimed": claimed, "ok": ok, "failed": failed, "rejected": rejected}


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


__all__ = [
    "GIST_REPAIR_ATTEMPTS",
    "SUMMARIZER_NAME",
    "SUMMARIZE_DISPATCH_MAX_TOKENS",
    "EmptySummaryError",
    "GistRejectedError",
    "LlmClient",
    "LlmConfig",
    "LlmResult",
    "Transport",
    "build_messages",
    "claim_chunks_without_summary",
    "eligible_chunk_count",
    "fetch_cited_identifiers",
    "fetch_doc_card",
    "parse_summary",
    "run_llm_summarize_pass",
    "unsummarized_chunk_count",
    "write_chunk_summary",
]
