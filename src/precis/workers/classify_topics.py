"""classify_topics — paper→topic dossier cascade classifier.

Self-contained ref-pass (shaped like ``classify`` / ``paper_glossary`` — DB
reads + an outbound LLM call, not a pure ``WorkerHandler``). For each claimed
``paper`` or ``patent`` it runs a two-tier cascade against the curated topic taxonomy in
``src/precis/data/topics/*.yaml`` (one file per top-level topic — a topic-dossier
`quest`'s identity):

  1. **tier-0** — free keyword/substring screen over title+abstract per topic.
     A paper matching no topic's keywords skips the LLM call entirely (the
     large majority of an arbitrary corpus won't touch any of these topics).
  2. **tier-1** — the keyword hits become *candidates*; a cheap local model
     confirms/expands them against the full topic list and returns the
     confirmed subset. **Multi-label**: a paper may be tagged into zero, one,
     or several topics (cross-cutting papers are expected — e.g. a catalysis
     paper that is also a health-biomarker paper).

Tier-2 escalation (a stronger model re-judging low-confidence tier-1 calls) is
deliberately not implemented yet's open questions.

Writes one open tag ``topic:<slug>`` per confirmed topic, stamps
``refs.meta['classify_topics'] = {slug: confidence}`` (the tier-1 scores the
cite-gap audit ranks by, gr690331 — absent confidence defaults to 1.0 there),
plus a closed marker
tag ``TOPICCASCADE:<version>-<hash(sorted enabled slugs)>``
(:func:`topic_marker_value`; written regardless of outcome, including zero
matches) so a processed paper is not re-claimed. Bumping
``CLASSIFY_TOPICS_VERSION`` or changing a worker's enabled-topic set changes
its marker and lazily re-claims subset-marked papers. The current version's
full-taxonomy marker covers every enabled subset, so the worker leaves refs
classified by the full-sweep CLI alone. A newly added topic still backfills
refs carrying an older subset marker (topic dossiers: "and retroactively,
for all the others").

The top-level topic list is **closed** — new ``data/topics/*.yaml`` entries
are added by the operator, never auto-minted (controlled chunk tagging's measured
folksonomy-drift lesson).

No lease table: like ``paper_glossary``, existence of a current-version marker
tag is the 'done' check (no separate claims table — the paper corpus is small
enough, and the LLM call short enough, that a lease isn't needed here).

Per-topic gating: each topic is its own ``service_config`` service
``topic:<slug>`` (independently flippable from ``/categorizers``), consulted
*inside* this one pass to filter ``_load_topics()`` to the enabled subset —
topics don't register their own passes (one pass, one LLM call per paper).
``classify_topics`` itself remains the global kill-switch: its gate defaults
on when any ``topic:<slug>`` is enabled; an explicit row overrides.
``PRECIS_CLASSIFY_TOPICS_ENABLED`` / ``PRECIS_TOPICS_ENABLED`` only seed the
deploy-time rows; ``--only classify_topics`` forces a run. See
docs/decisions/0060-topic-dossiers.md.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from psycopg.types.json import Jsonb

from precis.store.types import Tag
from precis.utils.llm.json_reply import extract_json_object
from precis.workers import ref_lease
from precis.workers._claim import (
    NOT_REVIEW_NOTE_SQL,
    claim_batch,
    effective_kinds,
    finding_text,
)

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

# v3 (2026-07-25): topic set changed — llm-improvements → llm (rescope),
# + ml-general, bayesian-statistics, co2-conversion, catalyst-stability,
# nh3-synthesis; nanobuds narrowed, noxrr split from nh3-synthesis. Bumping
# lazily re-classifies the corpus against the new set (also the retroactive-
# backfill path for the added topics). Harmless while the pass is default-OFF.
CLASSIFY_TOPICS_VERSION = "3"
MARKER_NAMESPACE = "TOPICCASCADE"
_TOPICS_DIR = Path(__file__).resolve().parent.parent / "data" / "topics"
_CONTEXT_CHARS = 3000
# Below this many stripped chars, the abstract is considered too thin to
# classify off alone — fall back to (or supplement with) body text.
_THIN_ABSTRACT_CHARS = 400
_BODY_FALLBACK_CHUNKS = 5

_SYS = (
    "You are a precise multi-label classifier for standing research topics. "
    "Reply with ONLY the requested JSON object, no prose."
)


def _load_topics() -> list[dict[str, Any]]:
    return [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(_TOPICS_DIR.glob("*.yaml"))
    ]


def all_topic_slugs() -> list[str]:
    """Every topic slug in ``data/topics/*.yaml`` — for the worker-CLI gate +
    the ``classify_topics`` closure to enumerate without duplicating the
    glob."""
    return [
        str(t["slug"]) for t in _load_topics() if isinstance(t, dict) and t.get("slug")
    ]


def topic_marker_value(enabled_slugs: Iterable[str]) -> str:
    """Done-marker value encoding the enabled-topic SET (backfill).

    Order-independent, set-sensitive: a change to the enabled set changes the
    value, so ``_claim`` re-claims the corpus lazily against the new set.
    """
    slugs = sorted({str(s) for s in enabled_slugs})
    # "\x1f" (unit separator) can't appear in a slug, so two distinct
    # slug-sets can't collide onto the same joined string (unlike ",").
    digest = hashlib.blake2b(
        "\x1f".join(slugs).encode("utf-8"), digest_size=4
    ).hexdigest()
    return f"{CLASSIFY_TOPICS_VERSION}-{digest}"


#: Kept as a module-level alias (not just an inline call) — a direct-import
#: test (``tests/test_classify_topics.py``) exercises the tolerant-parse
#: contract by name.
_extract_json = extract_json_object


def _tier0_candidates(topics: list[dict[str, Any]], haystack: str) -> list[str]:
    """Cheap keyword screen. Returns candidate topic slugs (order = topic file order)."""
    lowered = haystack.lower()
    hits = []
    for topic in topics:
        for kw in topic.get("keywords") or []:
            if kw.lower() in lowered:
                hits.append(topic["slug"])
                break
    return hits


def _build_prompt(
    topics: list[dict[str, Any]], candidates: list[str], title: str, context: str
) -> str:
    lines = [
        f"Paper title: {title}",
        "",
        f"Abstract / opening text:\n{context[:_CONTEXT_CHARS]}",
        "",
    ]
    lines.append(
        "Candidate standing research topics (a paper may genuinely belong to "
        "zero, one, or several — don't force a single pick):"
    )
    for topic in topics:
        lines.append(f"- {topic['slug']}: {topic['description'].strip()}")
    lines.append("")
    lines.append(
        "A cheap keyword screen flagged these as possible matches — verify "
        "each against the abstract, don't rubber-stamp: "
        f"{', '.join(candidates) if candidates else '(none)'}."
    )
    lines.append("")
    lines.append(
        'Return JSON: {"topics": [{"slug": "<slug>", "confidence": <0.0–1.0>}, '
        "...]} using only slugs from the list above — confidence is your "
        "calibrated certainty the paper genuinely belongs (1.0 = certain; "
        "downstream cite-gap ranking uses it). Empty list if none genuinely "
        "apply."
    )
    return "\n".join(lines)


def prompt_preview(enabled_slugs: list[str] | None = None) -> dict[str, str]:
    """The actual (system, user) multi-label prompt ``classify_topics`` sends,
    built over the enabled topic subset (or the full taxonomy when
    ``enabled_slugs`` is ``None``), with placeholder paper content — for the
    ``/categorizers`` hover popover. Reuses :func:`_build_prompt` + ``_SYS`` so
    it tracks the real pass. The topics prompt lists the whole enabled
    taxonomy in one call, so this preview is shared across topic rows."""
    topics = _load_topics()
    if enabled_slugs is not None:
        wanted = {str(s) for s in enabled_slugs}
        topics = [
            t for t in topics if isinstance(t, dict) and str(t.get("slug")) in wanted
        ]
    sample_candidates = [str(topics[0]["slug"])] if topics else []
    user = _build_prompt(
        topics, sample_candidates, "‹paper title›", "‹paper abstract / opening text›"
    )
    return {"system": _SYS, "user": user}


def _classify_one(
    client: Any,
    topics: list[dict[str, Any]],
    candidates: list[str],
    title: str,
    context: str,
) -> dict[str, float] | None:
    """Returns ``{slug: confidence}`` for the confirmed topics, or ``None``
    on a call/parse failure. The bare string-list reply form (the older
    prompt contract) still parses — its entries score 1.0; a dict entry's
    ``confidence`` is clamped to [0, 1] and defaults to 1.0 when absent or
    unparseable (gr690331: the score persists to
    ``meta['classify_topics']`` for cite-gap ranking)."""
    try:
        out = client.complete(
            [
                {"role": "system", "content": _SYS},
                {
                    "role": "user",
                    "content": _build_prompt(topics, candidates, title, context),
                },
            ]
        )
    except Exception as exc:
        # A dispatch/provider failure (breaker refusal, admission block, a dead
        # or mis-configured endpoint, a transport error) never reaches
        # llm_call_log — the router only records a call once a provider actually
        # ran (router.py:1500-1503). Swallowing it silently turns a
        # broken-endpoint window into a bare `failed` count with no forensic
        # trail (gripe #172740 / the "5570 failed, no rows" of #173317). Surface
        # it at WARNING (transient/refused, not a crash) so the window is
        # greppable rather than invisible.
        log.warning("classify_topics dispatch failed for %r: %r", title[:80], exc)
        return None
    parsed = extract_json_object(out.text)
    if parsed is None:
        return None
    raw = parsed.get("topics")
    if not isinstance(raw, list):
        return None
    valid = {topic["slug"] for topic in topics}
    confirmed: dict[str, float] = {}
    for item in raw:
        if isinstance(item, str):
            if item in valid:
                confirmed[item] = 1.0
            continue
        if not isinstance(item, dict):
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or slug not in valid:
            continue
        try:
            conf = float(item.get("confidence", 1.0))
        except (TypeError, ValueError):
            conf = 1.0
        confirmed[slug] = min(1.0, max(0.0, conf))
    return confirmed


# ── DB: claim + context + write ────────────────────────────────────────


def _claim(
    conn: Any,
    *,
    limit: int,
    marker_values: list[str],
    ref_ids: list[int] | None = None,
    opt_in_kinds: Iterable[str] = (),
) -> list[tuple[int, str]]:
    """Papers or patents (plus opted-in ``finding`` claim hubs, never
    ``TAPROOT:review`` notes; default-OFF, gr182078) with body content lacking a current-marker tag.
    A fresh ``TOPICCASCADE`` tag matching either the enabled-set marker or
    the current full-taxonomy marker means done. The latter covers every
    enabled subset because the full sweep has already classified against all
    topics. Other marker changes (version bumps or subset growth) re-claim
    subset-marked refs lazily; the shared claim helper retains lease and
    filter behavior.
    Also excludes a ref currently under an unexpired claim-time attempt
    lease (:mod:`precis.workers.ref_lease`, gr172740/173317 — a
    persistently-failing ref must not be re-fetched and re-LLM'd every
    sweep). ``ref_ids`` optionally restricts the sweep to specific refs
    (targeted backfill / tests)."""
    return claim_batch(
        conn,
        kinds=effective_kinds(["paper", "patent"], enabled=opt_in_kinds),
        not_done_sql=f"""
            NOT EXISTS (
              SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
              WHERE rt.ref_id = r.ref_id AND t.namespace = %(ns)s
                AND t.value = ANY(%(marker_values)s)
            )
            AND (r.kind <> 'finding' OR {NOT_REVIEW_NOTE_SQL})
        """,
        params={"ns": MARKER_NAMESPACE, "marker_values": marker_values},
        limit=limit,
        ref_ids=ref_ids,
        lease_ns=ref_lease.attempt_ns(MARKER_NAMESPACE),
        banded=True,
    )


def _context_text(conn: Any, ref_id: int) -> str:
    """Classification context: the abstract when it's substantial, else the
    abstract (if any) topped up with the first few body chunks — a thin or
    missing abstract otherwise starves tier-0/tier-1 of signal even though
    the paper has a rich body (the claim SQL already requires body chunks).
    A ``finding`` / claim hub has neither: its text is the claim sentence
    plus ``meta.scope`` (:func:`finding_text`)."""
    ref = conn.execute(
        "SELECT kind, title, meta FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()
    if ref and ref[0] == "finding":
        return finding_text(ref[1], ref[2])[:_CONTEXT_CHARS]
    row = conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'card_abstract' "
        "AND retired_at IS NULL LIMIT 1",
        (ref_id,),
    ).fetchone()
    abstract = ((row[0] if row else "") or "").strip()
    if len(abstract) >= _THIN_ABSTRACT_CHARS:
        return abstract

    rows = conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s AND ord >= 0 "
        "AND retired_at IS NULL ORDER BY ord LIMIT %s",
        (ref_id, _BODY_FALLBACK_CHUNKS),
    ).fetchall()
    body = "\n\n".join((r[0] or "") for r in rows).strip()

    text = f"{abstract}\n\n{body}" if abstract else body
    return text[:_CONTEXT_CHARS]


# ── the pass ───────────────────────────────────────────────────────────


def run_classify_topics_pass(
    store: Store,
    *,
    client: Any,
    batch_size: int = 16,
    enabled_slugs: list[str] | None = None,
    ref_ids: list[int] | None = None,
    opt_in_kinds: Iterable[str] = (),
) -> dict[str, Any]:
    """One claim → tier0 → tier1 → write cycle. Returns
    ``{claimed, ok, failed, dist}``. ``enabled_slugs`` restricts classification
    to that topic subset (per-topic gating) — ``None`` classifies
    against the full taxonomy (back-compat for CLI/tests); an empty list
    short-circuits to a no-op. ``ref_ids`` optionally restricts the sweep to
    specific papers (targeted backfill / tests); ``None`` sweeps the whole
    corpus. ``opt_in_kinds`` (default none) adds opt-in ref kinds such as
    ``finding`` (see :data:`precis.workers._claim.OPT_IN_KINDS`)."""
    topics = _load_topics()
    if enabled_slugs is None:
        effective = topics
    else:
        wanted = {str(s) for s in enabled_slugs}
        effective = [
            t for t in topics if isinstance(t, dict) and str(t.get("slug")) in wanted
        ]
    if not effective:
        return {"claimed": 0, "ok": 0, "failed": 0}
    effective_slugs = [str(t["slug"]) for t in effective]
    marker_value = topic_marker_value(effective_slugs)
    full_marker_value = topic_marker_value(str(t["slug"]) for t in topics)
    marker_values = list(dict.fromkeys((marker_value, full_marker_value)))

    with store.pool.connection() as conn:
        rows = _claim(
            conn,
            limit=batch_size,
            marker_values=marker_values,
            ref_ids=ref_ids,
            opt_in_kinds=opt_in_kinds,
        )
        conn.commit()
    if not rows:
        return {"claimed": 0, "ok": 0, "failed": 0}

    ok = failed = 0
    dist: Counter[str] = Counter()
    for ref_id, title in rows:
        with store.pool.connection() as conn:
            context = _context_text(conn, ref_id)

        candidates = _tier0_candidates(effective, f"{title} {context}")
        if not candidates:
            confirmed: dict[str, float] = {}
        else:
            # Claim-time attempt lease, committed BEFORE the LLM call — a
            # dispatch failure or unparseable reply leaves it in place,
            # braking this ref from re-claim for a cooldown window instead
            # of every sweep (OPEN-ITEMS "Unbraked LLM-pass cluster",
            # gr172740/173317).
            with store.pool.connection() as lease_conn:
                ref_lease.stamp_attempt(
                    store, ref_id, MARKER_NAMESPACE, conn=lease_conn
                )
                lease_conn.commit()
            classified = _classify_one(client, effective, candidates, title, context)
            if classified is None:
                failed += 1
                continue
            confirmed = classified

        with store.pool.connection() as conn:
            for slug in confirmed:
                store.add_tag(
                    ref_id, Tag.open(f"topic:{slug}"), set_by="agent", conn=conn
                )
                dist[slug] += 1
            store.add_tag(
                ref_id,
                Tag.closed(MARKER_NAMESPACE, marker_value),
                set_by="agent",
                replace_prefix=True,
                conn=conn,
            )
            # Persist the tier-1 scores alongside the tags (gr690331 —
            # the cite-gap audit ranks gap candidates by this confidence
            # × recency × corpus support). Empty dict on a zero-match
            # ref clears any stale scores from an earlier taxonomy.
            conn.execute(
                "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                (Jsonb({"classify_topics": dict(confirmed)}), ref_id),
            )
            # Success — clear the attempt lease so an unrelated re-trigger
            # (a version bump, a toggled enabled-topic set) is never
            # blocked by a stale lease from an earlier successful run.
            ref_lease.clear_attempt(store, ref_id, MARKER_NAMESPACE, conn=conn)
            conn.commit()
        ok += 1
    if ok:
        # Refresh draft cite-gap notes against this batch's fresh tags
        # (gr690331 §3 — the unified worker stash that would own this
        # pull hasn't landed, td730698). Guarded: a cite-gap failure
        # must not lose the result of a batch whose tags are already
        # committed, and a batch that classified nothing new leaves
        # every draft's gap unchanged, so it skips the recompute.
        from precis.workers.cite_gap import run_cite_gap_pass

        try:
            run_cite_gap_pass(store)
        except Exception:
            log.exception("classify_topics: cite-gap refresh failed")
    return {"claimed": len(rows), "ok": ok, "failed": failed, "dist": dict(dist)}
