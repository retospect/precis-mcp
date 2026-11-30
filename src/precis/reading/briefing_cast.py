"""briefing_cast — the *morning reading-brief* producer (store + LLM → a draft).

The daytime sibling of :func:`precis.reading.meditation.build_meditation`. Composes
a ~20-minute situational-awareness cast as a ``draft`` (voice ``bm_george``) by
unioning several **lanes** of the human's current state, then narrated onto the
podcast feed by the ``cast_audio`` pass. This module owns only the *content*; it is
store + LLM only (no TTS, no audio deps) so it unit-tests with a fake client.

The lanes, each a contributor that **degrades to empty** when its subsystem isn't
live yet (so the brief ships today and gets richer as the reading-prep + quest
layers land):

- **System activity** (LIVE) — what moved overnight: papers acquired (the top few
  carrying their abstracts so the brief can go deep on claim/method/significance),
  drafts advanced, findings + open alerts, and "needs-you" / failed-job items.
- **Recall** (PARTIAL) — Anki leeches (carrying the card body + note so the brief
  can *teach* the idea, not just restate it) + concepts newly seen; degrades where
  the intake loop is unbuilt.
- **Reading** (LIVE) — papers the human has actually opened in the reader
  recently (``chunks.last_seen`` past the ingest default), named so they can
  pick the thread back up; distinct from the "acquired overnight" system-
  activity lane above.
- **Cluster status** (LIVE) — the machine's own health: the composed
  health read's amber lines (warn-severity, non-ok checks — including the
  live-re-probed rows), never the green and never the open alerts (the
  system-activity lane already names those). Silent until a snapshot
  exists.
- **Quest** (LIVE) — per **active** quest: its momentum + latest deed; the brief's
  closing "on to the quests" report. When nothing is active, a *decaying* nudge
  about the dormant strivings takes its place (doubling cadence, so it fades
  rather than nags); silent when there are no quests at all.

As it renders, each lane also records the source refs it surfaced; the finished
draft is then linked back to them (papers/findings ``cites``, drafts/quests
``related-to``) — the durable graph edges that reopen a source from the
Connections panel.

Finding handles stay in the paragraphs that discuss them and gain chunk-level
``cites`` edges. Unsupplied finding markers are removed before storage: skipping
only their edges is insufficient because the reader resolves prose citations
directly. Reading casts display these citations in the Claims rail, while the
stored/editor text retains them and narration strips them.

The *paper* lane additionally hands the model a bracketed ``[[pa<id>]]``
citation token per named paper and asks it to drop that marker inline after any
claim it draws from that paper. The marker renders as a compact ``§`` citation
link in the ``/drafts`` reader and is stripped entirely from the spoken/audio
path (``narrate.speakable`` drops the ``[[…]]`` form), so the cast reads clean
aloud while the page carries in-text citations back to the paper.

See me690334 (§The briefing, Slice 5) and
``quest-layer`` (git-only).

**Length calibration** (gr690199 A1). The old single ~3000-word compose
ask landed the brief at ~13 minutes against a 20-minute target: one
completion drifts short no matter what the contract says. So a budget
past :data:`~precis.reading.cast_common.SINGLE_CALL_WORD_CEILING`
composes per-lane **sections** — the same segmented-budget pattern the
nidra walk uses to hit its 45-minute mark — with the budget split across
the live lanes proportional to their material, a floor per lane, and ONE
re-prompt for any section that lands under 80% of its budget. Estimated
minutes are logged per compose and per render so drift stays visible.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from precis.reading.cast_common import (
    CAST_PROFILES,
    SINGLE_CALL_WORD_CEILING,
    CastProfile,
    CitedRef,
    compose_max_tokens,
    create_cast_draft,
    find_cast_draft,
    link_sources,
    voice_skill_preamble,
)
from precis.store.protocols import SettingsStore
from precis.utils import handle_registry
from precis.utils.llm.router import DispatchClient, Tier
from precis.utils.text import excerpt
from precis.workers.briefing import _complete_with_retry
from precis.workers.memory_recall import memory_recall_summary
from precis.workers.quest_traps import quest_traps_summary

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.workers.doctor_report import DoctorReport

log = logging.getLogger(__name__)

#: Overnight window for the "what moved" lanes (24h + 2h overlap, like the news
#: briefing's lookback).
_LOOKBACK_HOURS = 26
#: Cap how many headline titles a lane names, keeping the compose context tight.
_LANE_ITEM_CAP = 12

#: How stale an ``info``-severity open alert may be (by its ``updated_at`` —
#: bumped on every sighting, so it tracks "still actively occurring", not just
#: "first ever raised") before the "open alerts" lane stops narrating it as
#: fresh news. ``critical``/``warn`` severities always get named regardless of
#: age (actionable-now by design — see ``workers/nursery.py``'s ``_SEVERITY``);
#: only routine ``info`` hygiene nudges (``stuck-doable``/``orphan``/
#: ``long-wait``) are gated on recency. Confirmed incident: a batch of
#: ``stuck-doable`` alerts raised 2026-06-26 got re-narrated as if fresh in the
#: 2026-07-22 cast, a full month stale.
_ALERT_STALE_HOURS_ENV = "PRECIS_BRIEF_ALERT_STALE_HOURS"
_ALERT_STALE_HOURS_DEFAULT = 24.0


def _alert_stale_hours() -> float:
    """The configured info-alert staleness window, in hours (env override)."""
    raw = os.environ.get(_ALERT_STALE_HOURS_ENV)
    if not raw:
        return _ALERT_STALE_HOURS_DEFAULT
    try:
        return float(raw)
    except ValueError:
        log.warning(
            "reading brief: bad %s=%r, using default", _ALERT_STALE_HOURS_ENV, raw
        )
        return _ALERT_STALE_HOURS_DEFAULT


def _alert_is_fresh(alert: dict[str, Any], cutoff: datetime) -> bool:
    """``True`` iff ``alert["updated_at"]`` is at/after ``cutoff``."""
    ts = alert.get("updated_at")
    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts >= cutoff


# ``CitedRef`` (a ``(ref_id, relation)`` a lane surfaced) + ``link_sources`` live in
# cast_common — shared with the nidra producer. Lanes collect the sources they
# render; the composed draft is then linked back to them. Finding citations also
# link their own paragraphs; narration strips the stored citation markers.

#: The whole-brief opening instruction (the ``{opening}`` slot).
_WHOLE_OPENING = (
    "Open by orienting to the day in a sentence or two, then get straight "
    "into the material."
)

_MORNING_CONTRACT = (
    "You are composing a spoken MORNING BRIEFING — a roughly {minutes}-minute "
    "situational-awareness cast for one person, read aloud in a calm, crisp, "
    "British register (the voice is 'bm_george'). Aim for about {words} words. "
    "\n\n"
    "This is NOT the world news wire — it is THIS person's own state: what the "
    "system did overnight, what they are reading, and what they should recall "
    "today. You are given labelled lanes of raw material below. Weave the "
    "non-empty ones into a substantive, well-organised brief of several "
    "paragraphs. {opening}\n\n"
    "GO DEEP, NOT WIDE — this person is a working scientist, so treat them as "
    "one and give real substance rather than a breezy tour:\n"
    "- PAPERS: introduce each one before you dig in — give the listener a handle "
    "('Here is a paper on …', or by its title / where it comes from) so they know "
    "which paper you mean. Then say what it actually claims (the core result), "
    "HOW the work supports that claim (the method, system, or experimental "
    "approach), and WHY it matters (the gap it fills, what it changes, or the "
    "open question it bears on). Pull a concrete specific from the abstract — a "
    "number, a system, a named result — rather than staying general. Cover a few "
    "papers with real depth rather than listing many by title, and ground every "
    "statement in the abstract you are given — never invent a finding that isn't "
    "there. CITE AS YOU GO: each paper is given with a bracketed citation marker "
    "like '[[pa1234]]'. When you state a claim, method, or number that comes from "
    "a paper, place that paper's marker inline immediately after the sentence it "
    "supports, copied verbatim (brackets and all). These markers are SILENT — "
    "they become a citation link on the page and are removed entirely from the "
    "audio — so cite freely; they never disrupt what is read aloud. A paper "
    "may also carry a 'cluster: [name](/clusters?…)' link — the thread it sits "
    "in on the corpus cluster map (e.g. the azobenzene/photoswitch work). When "
    "the cluster is worth naming — several listed papers sharing one thread, "
    "or the thread itself being the story — write the cluster's name and keep "
    "its markdown link on it, copied verbatim. The anchor text is what the "
    "ear hears; the URL is silent (it becomes the link on the page).\n"
    "- FINDINGS: each new finding is given with a bracketed handle like "
    "'[fi1234]'. When a sentence draws on a finding, put that handle (single "
    "brackets, copied verbatim) at the end of the sentence, inside the SAME "
    "paragraph that discusses it. Never cite a handle you were not given.\n"
    "- ON YOUR READING LIST: these are papers the person has actually been reading "
    "(opened them in the reader), as distinct from what was auto-acquired overnight "
    "above. Reconnect them briefly — name the paper and, in a sentence, what it is "
    "about and why they may have picked it up — so they can take the thread back up. "
    "Keep this lighter than the PAPERS section above: a 'where you left off' nudge, "
    "not a fresh deep-dive. If a paper here already appeared under the overnight "
    "papers, don't repeat it.\n"
    "- RECALL AND FLASHCARDS: for the cards that keep slipping, actually TEACH "
    "the underlying idea — explain the reasoning behind the answer, connect it "
    "to adjacent concepts, and where it helps, name the mistake that is easy to "
    "make. Do not merely restate the card.\n"
    "- ACTIVITY AND ATTENTION: be concrete about what moved overnight and what "
    "now needs a decision from the person.\n"
    "- CLUSTER STATUS: the machine's own health, amber lines only — say plainly "
    "what is degraded and what it means for the person; never narrate what is "
    "green.\n"
    "- QUESTS: CLOSE the brief here — 'on to the quests'. If active quests are "
    "given, write exactly ONE paragraph per active quest (every one given, "
    "none skipped), each covering in order its momentum, newest finding and "
    "open need; report each honestly: whether work is flowing toward it (its "
    "momentum), the latest deed or that it has gone quiet, the newest finding "
    "it produced, and any open need it is waiting on. Report, don't "
    "cheerlead; a stalled quest is named as stalled. If instead you are handed "
    "a DORMANT STRIVINGS nudge (nothing active), deliver it as ONE short, "
    "low-key prompt to revive or rest one — a single sentence or two, not a "
    "full report.\n\n"
    "Structure the brief roughly as: a brief orientation, then the papers, "
    "then what you have been reading, then what moved and what needs you, "
    "then the cluster's health, then recall, and finish on the quests.\n\n"
    "TONE: grounded, specific, and technical-but-plain. NOT inspirational, "
    "vague, or 'newagey' — no affirmations, no motivational filler. Trust the "
    "material to carry the brief.\n\n"
    "Write for the EAR: describe relationships in plain words, expand "
    "abbreviations and symbols, never read a URL, a slash, a path, a list "
    "marker, or a formula aloud. The ONE exception is the '[[pa…]]' and '[fi…]' citation "
    "markers described above — those are invisible to the ear (stripped from the "
    "audio), so keep them exactly as given. If a lane is empty, simply don't "
    "mention it. Return plain paragraphs separated by blank lines — no headings, "
    "no markup, no bullet points (the '[[pa…]]' citation markers and the "
    "'[name](/clusters?…)' cluster links are allowed inline)."
)

#: How many overnight papers get the full claim/method/significance treatment
#: (each carrying its abstract into the compose context); the rest are named.
_PAPER_DEPTH_CAP = 6
#: Trim each carried abstract to keep the compose context bounded.
_PAPER_ABSTRACT_CHARS = 700
#: How many active quests the closing "on to the quests" report covers.
_QUEST_DEPTH_CAP = 5
#: Read ceiling for active quests — far above any real count, so the
#: lane covers every active quest (one paragraph each) rather than five.
_ACTIVE_QUEST_LIMIT = 100
#: How far back the "reading" lane looks for a human-opened paper (7 days —
#: wider than the overnight window, since "picked it back up mid-week" is
#: still worth reconnecting).
_READING_LOOKBACK_HOURS = 168
#: How many recently-opened papers the "reading" lane names.
_READING_CAP = 8
#: ``app_state`` key holding the decaying-nudge cursor (JSON: last-fired date +
#: fire count) for the "you have dormant strivings" reminder.
_DORMANT_NUDGE_KEY = "reading_brief:dormant_nudge"
#: The nudge fires on a doubling cadence: base × 2**(fires-1) days between
#: reminders — 1, 2, 4, 8 … — so it fades rather than nags. Capped so it never
#: goes fully silent.
_DORMANT_NUDGE_BASE_DAYS = 1
_DORMANT_NUDGE_MAX_DAYS = 32


def _safe_lane(
    name: str, fn: Callable[[], str], sources: list[CitedRef] | None = None
) -> str:
    """Run a lane contributor, swallowing any error to ``""``.

    A single lane's data source misbehaving (a schema drift, an unbuilt view)
    must never lose the whole morning brief — that lane just goes quiet. If the
    lane appends to ``sources`` and then raises, we roll those partial appends
    back so the linked set never claims a source whose text never made the
    prompt (text and links stay in lock-step per lane).
    """
    mark = len(sources) if sources is not None else 0
    try:
        return (fn() or "").strip()
    except Exception:  # pragma: no cover - defensive per-lane isolation
        if sources is not None:
            del sources[mark:]
        log.warning("reading brief: lane %s failed", name, exc_info=True)
        return ""


def _collect(sources: list[CitedRef] | None, refs: list[Any], relation: str) -> None:
    """Record each titled ref in ``refs`` as a ``relation`` source (best-effort).

    Skips refs with no id or no title — a titleless ref is one the brief never
    names, so there is nothing to point back to. Mirrors the ``title``-skip in
    :func:`_render_papers` / :func:`_titles`, keeping the linked set aligned
    with what the prompt actually mentioned.
    """
    if sources is None:
        return
    for r in refs:
        rid = getattr(r, "id", None)
        title = (getattr(r, "title", "") or "").strip()
        if rid is not None and title:
            sources.append((int(rid), relation))


def _news_brief_text(store: Store, ref_id: int) -> str:
    """Reconstruct a news ref's body (``ord >= 0``) — the composed brief text."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT text FROM chunks "
            "WHERE ref_id = %s AND retired_at IS NULL AND ord >= 0 ORDER BY ord",
            (ref_id,),
        ).fetchall()
    return "\n\n".join((r[0] or "").strip() for r in rows if (r[0] or "").strip())


def _titles(refs: list[Any], cap: int = _LANE_ITEM_CAP) -> list[str]:
    out = []
    for r in refs[:cap]:
        t = (getattr(r, "title", "") or "").strip()
        if t:
            out.append(t)
    return out


def _handled_titles(refs: list[Any], cap: int = _LANE_ITEM_CAP) -> list[str]:
    """Titles of finding refs, each prefixed with its ``[fi<id>]`` handle."""
    out = []
    for r in refs[:cap]:
        t = (getattr(r, "title", "") or "").strip()
        rid = getattr(r, "id", None)
        if not t or rid is None:
            continue
        handle = handle_registry.try_format("finding", int(rid))
        out.append(f"[{handle}] {t}" if handle else t)
    return out


#: A single-bracket finding handle as the composer carries it into prose.
_FINDING_CITE_RE = re.compile(r"\[(fi\d+)\]")


def _filter_finding_cites(script: str, lanes: dict[str, str]) -> str:
    """Keep only finding markers supplied to the composer, before persistence.

    Include handles from every lane (for example a quest's latest deed), not
    just the new-findings lane. Never guess which source an uncited claim uses.
    """
    supplied = set(_FINDING_CITE_RE.findall("\n".join(lanes.values())))

    def keep_supplied(match: re.Match[str]) -> str:
        handle = match.group(1)
        if handle in supplied:
            return match.group(0)
        log.warning("reading brief: dropping unsupplied finding handle [%s]", handle)
        return ""

    # Consume preceding horizontal whitespace with a dropped marker without
    # joining paragraphs or stripping spaces around markers that survive.
    return re.sub(r"[ \t]*\[(fi\d+)\]", keep_supplied, script).strip()


def _link_finding_cites(
    store: Store,
    draft_id: int,
    chunks: list[Any],
    lanes: dict[str, str],
    *,
    date_tag: str,
) -> int:
    """Write chunk-level ``cites`` edges for each ``[fi<id>]`` in a paragraph.

    Only handles the lanes actually supplied count; anything else the model
    emitted is dropped (and logged) rather than linked. Best-effort per edge.
    """
    supplied = set(_FINDING_CITE_RE.findall("\n".join(lanes.values())))
    ord_map = store.drafts.chunk_ord_map(draft_id)
    written = 0
    for chunk in chunks:
        for handle in dict.fromkeys(_FINDING_CITE_RE.findall(chunk.text or "")):
            if handle not in supplied:
                log.warning(
                    "reading brief: dropping unsupplied finding handle [%s]", handle
                )
                continue
            try:
                store.add_link(
                    src_ref_id=draft_id,
                    src_pos=ord_map.get(chunk.chunk_id),
                    dst_ref_id=int(handle[2:]),
                    relation="cites",
                    set_by="agent",
                    meta={"via": "reading_brief", "date": date_tag},
                )
                written += 1
            except Exception:  # pragma: no cover - per-edge isolation
                log.warning(
                    "reading brief: could not link chunk %s -> [%s]",
                    chunk.chunk_id,
                    handle,
                    exc_info=True,
                )
    return written


def _abstract_snippet(meta: Any, *, limit: int = _PAPER_ABSTRACT_CHARS) -> str:
    """A JATS-stripped, length-bounded abstract for a paper ref, or ``""``.

    This is the *substance* the depth-first contract needs: the model can only
    speak to a paper's claim / method / significance if it is handed the
    abstract, not just the title.
    """
    abstract = (meta or {}).get("abstract") if isinstance(meta, dict) else None
    if not isinstance(abstract, str) or not abstract.strip():
        return ""
    try:
        from precis.handlers._paper_format import _strip_jats

        text = _strip_jats(abstract).strip()
    except Exception:  # pragma: no cover - formatter import is best-effort
        text = abstract.strip()
    return excerpt(text, limit=limit, collapse_whitespace=False)


def _cite_token(ref: Any) -> str:
    """The ``[[pa<id>]]`` citation marker for a paper ref, or ``""``.

    Handed to the model beside a paper so it can drop the marker inline after
    a claim; :func:`precis.utils.handle_registry.try_format` gives the record
    handle (``pa<ref_id>``), which the ``/drafts`` reader renders as a compact
    ``§`` citation link and ``narrate.speakable`` strips from the audio.
    """
    rid = getattr(ref, "id", None)
    if rid is None:
        return ""
    handle = handle_registry.try_format("paper", int(rid))
    return f"[[{handle}]]" if handle else ""


#: Words a cluster-cell label takes from the leaf's c-TF-IDF cloud — enough to
#: name the thread ("azobenzene photoswitch") without reading the whole cloud.
_CLUSTER_LABEL_WORDS = 2


def _cluster_link_marker(path: str, words: Any) -> str:
    """The ``[label](/clusters?scope=paper&path=…)`` display link for one leaf.

    The grammar's display-link form — the same ``[text](target)`` every other
    surface resolves: the draft reader anchors it to the SOM tile (the
    ``/clusters`` grid's canonical ``scope=…&path=…`` address), and
    :func:`precis.draft.narrate.speakable` keeps only the anchor for the ear.
    Label = the leaf's top c-TF-IDF words, so it reads as a thread name.
    """
    tops = [
        str(w.get("w") or "").strip()
        for w in (words or [])[:_CLUSTER_LABEL_WORDS]
        if isinstance(w, dict) and str(w.get("w") or "").strip()
    ]
    label = " ".join(tops) or f"cluster {path}"
    return f"[{label}](/clusters?scope=paper&path={path})"


def _paper_cluster_links(store: Any, ref_ids: list[int]) -> dict[int, str]:
    """``{ref_id: cluster display link}`` off the newest ok paper-scope run.

    A paper's chunks can split across leaves — the link names the leaf holding
    the plurality (the tile a listener would call *that paper's cluster*).
    Degrades to ``{}`` on any read problem or absent ``cluster_*`` tables —
    the paper lane renders without links rather than lose the brief.
    """
    if not ref_ids:
        return {}
    try:
        with store.pool.connection() as conn:
            run = conn.execute(
                "SELECT run_id FROM cluster_runs "
                "WHERE scope='paper' AND status='ok' "
                "ORDER BY finished_at DESC LIMIT 1"
            ).fetchone()
            if run is None:
                return {}
            run_id = int(run[0])
            rows = conn.execute(
                "SELECT ref_id, leaf_path, count(*) AS n "
                "FROM cluster_assignments "
                "WHERE run_id = %s AND ref_id = ANY(%s) "
                "GROUP BY ref_id, leaf_path "
                "ORDER BY ref_id, n DESC, leaf_path",
                (run_id, ref_ids),
            ).fetchall()
            leaf_of: dict[int, str] = {}
            for ref_id, leaf_path, _n in rows:
                leaf_of.setdefault(int(ref_id), str(leaf_path))
            cells = conn.execute(
                "SELECT path, words FROM cluster_cells "
                "WHERE run_id = %s AND path = ANY(%s)",
                (run_id, sorted(set(leaf_of.values()))),
            ).fetchall()
            words_of = {str(p): w for p, w in cells}
        return {
            rid: _cluster_link_marker(leaf, words_of.get(leaf))
            for rid, leaf in leaf_of.items()
        }
    except Exception:  # pragma: no cover - cluster tables optional
        log.debug("reading brief: cluster link lookup unavailable", exc_info=True)
        return {}


def _render_papers(
    papers: list[Any],
    *,
    total: int | None = None,
    new: int | None = None,
    clusters: dict[int, str] | None = None,
) -> str:
    """The overnight papers, rendered claim-first: the top few carry their
    abstracts (so the model can go deep), any tail is named for context.

    Each named paper carries its ``[[pa<id>]]`` citation marker so the model
    can cite it inline, and — when ``clusters`` has one — a ``[label](/clusters…)``
    display link naming the SOM thread the paper sits in (gr415941: the
    azobenzene/photoswitch-style cluster link in the report body). ``total``
    is the true overnight count (which may exceed the naming cap): the header
    reports it, and any un-named remainder is noted so the brief never
    under-counts the night's reading. ``new`` is how many of ``total`` were
    created since the cutoff; the rest are older papers a background job
    re-processed (enrichment, ranking, ...), so the header says so rather
    than presenting the whole count as acquisitions or human reads
    (gr434185)."""
    if not papers:
        return ""

    def _cluster_of(r: Any) -> str:
        rid = getattr(r, "id", None)
        if rid is None or not clusters:
            return ""
        return clusters.get(int(rid), "")

    lines: list[str] = []
    for r in papers[:_PAPER_DEPTH_CAP]:
        title = (getattr(r, "title", "") or "").strip()
        if not title:
            continue
        cite = _cite_token(r)
        head = f"  * {title}" + (f" — cite as {cite}" if cite else "")
        if cluster := _cluster_of(r):
            head += f" — cluster: {cluster}"
        snippet = _abstract_snippet(getattr(r, "meta", None))
        lines.append(head + (f"\n    abstract: {snippet}" if snippet else ""))
    tail = [
        f"{title} {cite} {cluster}".strip()
        for r in papers[_PAPER_DEPTH_CAP:]
        if (title := (getattr(r, "title", "") or "").strip())
        for cite in (_cite_token(r),)
        for cluster in (_cluster_of(r),)
    ]
    if tail:
        lines.append("  * also acquired (title + cite marker): " + "; ".join(tail))
    if not lines:
        return ""
    shown = len(papers)
    count = total if total is not None else shown
    extra = (
        f" — and {count - shown} more not listed here"
        if total is not None and count > shown
        else ""
    )
    if new is not None and total is not None:
        bg = max(count - new, 0)
        head = (
            f"Papers newly acquired ({new}); {bg} older papers were updated by "
            f"background jobs (automated, not reads by you)"
        )
    else:
        head = f"Papers acquired or updated by background jobs ({count})"
    return f"{head}{extra}:\n" + "\n".join(lines)


def _count_new_papers_since(store: Store, cutoff: datetime) -> int | None:
    """Papers *created* since ``cutoff`` (acquisitions only); ``None`` on error."""
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM refs "
                "WHERE kind = 'paper' AND retired_at IS NULL AND created_at > %s",
                (cutoff,),
            ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:  # pragma: no cover - falls back to the unsplit header
        log.debug("reading brief: new-paper count unavailable", exc_info=True)
        return None


def _count_papers_since(store: Store, cutoff: datetime) -> int:
    """The true count of papers acquired/updated since ``cutoff``.

    :func:`_render_papers` only *names* up to :data:`_LANE_ITEM_CAP`, so the
    naming cap is not the night's real total — counting off the capped list
    under-reported (the ``"12 papers"`` bug). Mirrors the ``list_refs`` filter
    (``kind='paper'`` · ``updated_at > cutoff`` · not deleted). Best-effort: any
    read error returns ``0`` so the caller falls back to the named count."""
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM refs "
                "WHERE kind = 'paper' AND retired_at IS NULL AND updated_at > %s",
                (cutoff,),
            ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:  # pragma: no cover - a count failure just falls back
        log.debug("reading brief: paper count unavailable", exc_info=True)
        return 0


#: Cap the doctor-report health line so one loud tick can't blow the
#: brief's word budget the way an unbounded diagnosis section would.
_DOCTOR_LINE_MAX_CHARS = 240


def _doctor_report_line(report: DoctorReport) -> str:
    """One display line for the health lane: the report's lead content
    (its first body paragraph that is not just a heading, prefixed with
    the section it sits under), falling back to the draft's headline when
    the body has nothing readable yet. Empty when there is truly nothing
    to say, so the caller's degrade-to-empty stays a single ``if line:``
    check.

    Headings are skipped, not taken: since the 2026-09-18 preamble strip
    a doctor report opens with ``## Classification`` as its own
    paragraph, and the naive first-paragraph read handed the brief the
    bare word "Classification" (the model then dropped the line). When
    the first content paragraph is a bullet list, only its first bullet
    is taken — the top classification IS the lead.
    """
    heading = ""
    first = ""
    for para in report.body.split("\n\n"):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        heads = [ln.lstrip("#").strip() for ln in lines if ln.startswith("#")]
        content = [ln for ln in lines if not ln.startswith("#")]
        if heads:
            heading = heads[-1]
        if not content:
            continue
        if content[0][:2] in ("- ", "* "):
            first = content[0][2:].strip()
        else:
            first = " ".join(content)
        break
    if first:
        text = f"{heading}: {first}" if heading else first
    else:
        text = (report.headline or "").lstrip("#").strip()
    # The lane renders each part as a single `- ` bullet; an embedded
    # newline would leak an un-bulleted continuation line into the brief.
    text = " ".join(text.split())
    if not text:
        return ""
    if len(text) > _DOCTOR_LINE_MAX_CHARS:
        text = text[:_DOCTOR_LINE_MAX_CHARS].rstrip() + "…"
    return text


def _lane_system_activity(
    store: Any,
    *,
    cutoff: datetime,
    now: datetime,
    sources: list[CitedRef] | None = None,
) -> str:
    """What the untiring collaborator did overnight (LIVE).

    ``store`` stays ``Any``: tests exercise this lane directly with narrow
    fakes (``_AlertLaneStore`` here, ``_NudgeStore`` on the quest lane below)
    that satisfy only the calls this lane makes, but the lane also forwards
    ``store`` into ``Store``-typed callees (``_count_papers_since``,
    ``precis.alerts.list_open_alerts``, ``_todo_views._attention_*``) — no
    honest narrow protocol covers that mixed surface yet.
    """
    parts: list[str] = []

    papers = store.list_refs(kind="paper", updated_after=cutoff, limit=_LANE_ITEM_CAP)
    total_papers = _count_papers_since(store, cutoff)
    rendered_papers = _render_papers(
        papers,
        total=total_papers,
        new=_count_new_papers_since(store, cutoff) if total_papers else None,
        clusters=_paper_cluster_links(
            store, [int(r.id) for r in papers if getattr(r, "id", None) is not None]
        ),
    )
    if rendered_papers:
        parts.append(rendered_papers)
        _collect(sources, papers, "cites")  # open the paper later

    drafts = [
        r
        for r in store.list_refs(kind="draft", updated_after=cutoff, limit=40)
        if not (r.meta or {}).get("cast")  # exclude the cast drafts themselves
    ]
    if drafts:
        parts.append(f"Drafts advanced ({len(drafts)}): " + "; ".join(_titles(drafts)))
        _collect(sources, drafts, "related-to")

    findings = store.list_refs(
        kind="finding", updated_after=cutoff, limit=_LANE_ITEM_CAP
    )
    if findings:
        parts.append(
            f"New findings ({len(findings)}; cite as the bracketed handle): "
            + "; ".join(_handled_titles(findings))
        )
        _collect(sources, findings, "cites")

    # Open alerts (health/ops conditions) — machine-raised, best-effort.
    # ``critical``/``warn`` always narrate (actionable-now); an ``info``
    # hygiene nudge only narrates if it's still fresh (see
    # ``_ALERT_STALE_HOURS_ENV``) — otherwise it's an old nudge, not news.
    try:
        from precis.alerts import list_open_alerts

        alerts = list_open_alerts(store, limit=_LANE_ITEM_CAP)
    except Exception:  # pragma: no cover - alert surface optional
        alerts = []
    if alerts:
        stale_cutoff = now - timedelta(hours=_alert_stale_hours())
        fresh = [
            a
            for a in alerts
            if a.get("severity") in ("critical", "warn")
            or _alert_is_fresh(a, stale_cutoff)
        ]
        titles = [t for a in fresh if (t := (a.get("title") or "").strip())]
        if titles:
            parts.append(f"Open alerts ({len(titles)}): " + "; ".join(titles))

    # Doctor report headline (self-healing spine Layer 3,
    # docs/backlog/doctor-tick-report.md item 4) — best-effort, same
    # degrade-to-empty posture as the open-alerts block above: any read
    # failure or absence of a fresh report leaves this lane's output
    # byte-wise unchanged from before this line existed.
    try:
        from precis.workers import doctor_report as _doctor_report_mod

        report = _doctor_report_mod.latest_report(
            store, max_age=_doctor_report_mod.FRESH_WINDOW
        )
    except Exception:  # pragma: no cover - doctor report surface optional
        report = None
    if report is not None:
        line = _doctor_report_line(report)
        if line:
            parts.append(f"Doctor report: {line}")

    if recall_summary := memory_recall_summary(store):
        parts.append(recall_summary)

    if traps_summary := quest_traps_summary(store):
        parts.append(traps_summary)

    # "Needs you" / failed-job attention — count only, the detail is a tap away.
    try:
        from precis.todo import views as _todo_views

        ask = _todo_views._attention_ask_user(store)
        failed = _todo_views._attention_child_failed(store)
        if ask:
            parts.append(f"{len(ask)} task(s) are waiting on your input.")
        if failed:
            parts.append(f"{len(failed)} task(s) hit a failure and need a decision.")
    except Exception:  # pragma: no cover - attention view optional
        log.debug("reading brief: attention lane unavailable", exc_info=True)

    if not parts:
        return ""
    return "SYSTEM ACTIVITY OVERNIGHT:\n" + "\n".join(f"- {p}" for p in parts)


def _lane_recall(store: Store, *, cutoff: datetime) -> str:
    """Today's recall surface — Anki leeches + newly-seen concepts (PARTIAL)."""
    parts: list[str] = []

    # Anki leeches: bad-recall cards (high lapses / collapsed ease). Carry the
    # card body + any back-extra note so the brief can TEACH the idea (the
    # depth-first contract), not merely restate the title.
    #
    # Scoped to the Precis deck + its `Precis::<topic>` sub-decks — foreign
    # imports carry their real deck in ``meta.deck`` (anki/project.py), and the
    # human parks retired cards in other decks (e.g. ``z(Re-activate)``); those
    # aren't recall work the brief should nag about.
    try:
        with store.pool.connection() as conn:
            leeches = conn.execute(
                "SELECT title, meta->'fields'->>'Text', "
                "       meta->'fields'->>'Back Extra' FROM refs "
                "WHERE kind='anki' AND retired_at IS NULL "
                # ``%%`` — psycopg parses ``%`` in the query text as a
                # placeholder marker; the literal LIKE wildcard must be doubled.
                "AND (meta->>'deck' = 'Precis' OR meta->>'deck' LIKE 'Precis::%%') "
                "AND ( (meta->'anki_stats'->>'lapses_total')::int >= 4 "
                "   OR (meta->'anki_stats'->>'ease_min')::float <= 2.0 ) "
                "ORDER BY (meta->'anki_stats'->>'lapses_total')::int DESC NULLS LAST "
                "LIMIT %s",
                (_LANE_ITEM_CAP,),
            ).fetchall()
        cards: list[str] = []
        for title, text, extra in leeches:
            label = (title or "").strip()
            body = (text or "").strip()
            note = (extra or "").strip()
            if not label and not body:
                continue
            entry = f"  * {label or body[:80]}"
            if body:
                entry += f"\n    card: {body}"
            if note:
                entry += f"\n    note: {note}"
            cards.append(entry)
        if cards:
            parts.append(
                f"{len(cards)} card(s) keep slipping (leeches) — teach the idea, "
                "don't just restate:\n" + "\n".join(cards)
            )
    except Exception:  # pragma: no cover - anki_stats may be absent
        log.debug("reading brief: anki leech lane unavailable", exc_info=True)

    # This morning's card work (the card_forge pass runs at 01:30, before us):
    # fresh cards to expect on the phone + concepts escalated to the human.
    try:
        with store.pool.connection() as conn:
            minted = conn.execute(
                "SELECT COUNT(*) FROM refs "
                "WHERE kind='anki' AND retired_at IS NULL "
                "AND meta->>'authored_by' = 'card_forge' AND created_at >= %s",
                (cutoff,),
            ).fetchone()
            escalated = conn.execute(
                "SELECT meta->>'name' FROM refs "
                "WHERE kind='concept' AND retired_at IS NULL "
                "AND (meta->>'escalated_at')::timestamptz >= %s "
                "ORDER BY meta->>'escalated_at' DESC LIMIT %s",
                (cutoff, _LANE_ITEM_CAP),
            ).fetchall()
        n_minted = int(minted[0] or 0) if minted else 0
        if n_minted:
            parts.append(f"{n_minted} fresh card(s) were forged for you this morning")
        stuck = [r[0] for r in escalated if r[0]]
        if stuck:
            parts.append(
                "These concepts need you, not another card: " + "; ".join(stuck)
            )
        # Asked-but-never-carded terms (gr548277): the user asked about a
        # term at least twice (meta.asked_count >= 2, stamped by the asa
        # "what is X?" capture / the /anki queue) and the forge still hasn't
        # rendered a card for it — the name the brief should nag about.
        asked = conn.execute(
            "SELECT meta->>'name' FROM refs c "
            "WHERE c.kind='concept' AND c.retired_at IS NULL "
            "AND COALESCE((c.meta->>'asked_count')::int, 0) >= 2 "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM links l "
            "  JOIN refs a ON a.kind='anki' AND a.retired_at IS NULL "
            "             AND a.ref_id = CASE WHEN l.src_ref_id = c.ref_id "
            "                                 THEN l.dst_ref_id ELSE l.src_ref_id END "
            "  WHERE (l.src_ref_id = c.ref_id AND l.relation='represents') "
            "     OR (l.dst_ref_id = c.ref_id AND l.relation='represented-by')) "
            "ORDER BY (c.meta->>'asked_count')::int DESC LIMIT %s",
            (_LANE_ITEM_CAP,),
        ).fetchall()
        asked_terms = [r[0] for r in asked if r[0]]
        if asked_terms:
            parts.append("asked twice, no card yet: " + "; ".join(asked_terms))
    except Exception:  # pragma: no cover - card_forge may not have run yet
        log.debug("reading brief: card_forge lane unavailable", exc_info=True)

    # Concepts newly promoted since the cutoff.
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT meta->>'name' FROM refs "
                "WHERE kind='concept' AND retired_at IS NULL AND created_at >= %s "
                "ORDER BY created_at DESC LIMIT %s",
                (cutoff, _LANE_ITEM_CAP),
            ).fetchall()
        new_concepts = [r[0] for r in rows if r[0]]
        if new_concepts:
            parts.append("New concepts entered your graph: " + "; ".join(new_concepts))
    except Exception:  # pragma: no cover - concept graph optional
        log.debug("reading brief: concept lane unavailable", exc_info=True)

    if not parts:
        return ""
    return "RECALL TODAY:\n" + "\n".join(f"- {p}" for p in parts)


def _lane_reading(
    store: Store, *, now: datetime, sources: list[CitedRef] | None = None
) -> str:
    """Papers the human has actually opened recently — "where you left off".

    ``chunks.last_seen`` is bumped whenever a human opens a paper in the web
    reader (``store.bump_salience_for_ref``, guarded against background-actor
    reads) — the "actively reading" stamp. It defaults to the chunk's ingest
    time, so a paper that was merely acquired overnight (and never opened)
    would otherwise look "recently seen" too; the ``created_at + 1 hour``
    predicate below separates a real open from that default. This is a
    lighter-weight nudge than :func:`_lane_system_activity`'s overnight
    PAPERS section (title only, no abstract) — LIVE today; a future clean
    signal (``refs.last_viewed_at`` via :meth:`store.touch_viewed`) can
    replace the join once enough history accumulates (see
    ``routes/papers.py``).
    """
    cutoff = now - timedelta(hours=_READING_LOOKBACK_HOURS)
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id, r.title, MAX(c.last_seen) AS opened "
                "FROM refs r JOIN chunks c ON c.ref_id = r.ref_id "
                "  AND c.ord >= 0 AND c.retired_at IS NULL "
                "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
                "  AND c.last_seen > %s "
                "  AND c.last_seen > r.created_at + interval '1 hour' "
                "GROUP BY r.ref_id, r.title "
                "ORDER BY opened DESC "
                "LIMIT %s",
                (cutoff, _READING_CAP),
            ).fetchall()
    except Exception:  # pragma: no cover - defensive, mirrors _lane_recall
        log.debug("reading brief: reading lane unavailable", exc_info=True)
        return ""

    lines = []
    surfaced: list[tuple[int, str]] = []
    for ref_id, title, _opened in rows:
        label = (title or "").strip()
        if not label:
            continue
        lines.append(f"  * {label}")
        surfaced.append((int(ref_id), "related-to"))
    if not lines:
        return ""
    if sources is not None:
        sources.extend(surfaced)
    return (
        "READING (papers you've opened recently — where you left off):\n"
        + "\n".join(lines)
    )


def _quest_report(store: Store, quest: Any, *, status: str) -> str:
    """One quest → its striving, lifecycle, momentum, and latest deed (or quiet)."""
    from precis.quest.gaps import quest_momentum
    from precis.quest.logbook import LOG_KIND

    statement = ((getattr(quest, "title", "") or "").splitlines() or [""])[0].strip()
    if not statement:
        return ""
    lines = [f"  * [{status}] {statement}"]

    try:
        m = quest_momentum(store, int(quest.id), window_days=7)
        lines.append(
            f"    momentum this past week: {m.label} — {m.recent_entries} deeds, "
            f"{m.recent_server_events} server events, "
            f"{m.open_todo_servers} currently open task(s)"
        )
    except Exception:  # pragma: no cover - momentum read is best-effort
        log.debug("reading brief: quest momentum unavailable", exc_info=True)

    # Latest deed (a milestone) if there is one, else the most recent log line.
    try:
        entries = [
            b
            for b in store.chunks.list_chunks_for_ref(int(quest.id))
            if b.chunk_kind == LOG_KIND
        ]
        deed = next(
            (
                b
                for b in reversed(entries)
                if (b.meta or {}).get("entry_type") == "milestone"
            ),
            None,
        )
        latest = deed or (entries[-1] if entries else None)
        if latest is not None:
            etype = (latest.meta or {}).get("entry_type", "note")
            stamp = latest.created_at.date().isoformat() if latest.created_at else "?"
            first = ((latest.text or "").splitlines() or [""])[0][:200]
            label = "latest deed" if etype == "milestone" else "latest log"
            lines.append(f"    {label} [{etype} · {stamp}]: {first}")
        else:
            lines.append("    (no logbook entries yet — quiet so far)")
    except Exception:  # pragma: no cover - logbook read is best-effort
        log.debug("reading brief: quest logbook unavailable", exc_info=True)

    # Newest finding the quest's serves-graph carries — cited by handle so the
    # composer can point the sentence at it (gr690199 A2).
    try:
        from precis.quest.gaps import _live_servers

        findings = [
            r
            for r in _live_servers(store, int(quest.id))
            if getattr(r, "kind", None) == "finding"
        ]
        if findings:
            epoch = datetime.min.replace(tzinfo=UTC)
            newest = max(findings, key=lambda r: r.created_at or epoch)
            title = (getattr(newest, "title", "") or "").strip()
            if title:
                handle = handle_registry.try_format("finding", int(newest.id))
                head = f"[{handle}] " if handle else ""
                lines.append(f"    newest finding: {head}{title}")
    except Exception:  # pragma: no cover - serves-graph read is best-effort
        log.debug("reading brief: quest newest-finding unavailable", exc_info=True)

    # Any open need the quest is waiting on (a declared tool gap whose gripe
    # is still live — the ask the human can actually unblock).
    try:
        from precis.quest.needs import open_tool_gripes

        needs = [key for _gid, key in open_tool_gripes(store, int(quest.id)) if key]
        if needs:
            lines.append("    open need: " + "; ".join(needs[:3]))
    except Exception:  # pragma: no cover - needs read is best-effort
        log.debug("reading brief: quest open-need read unavailable", exc_info=True)

    return "\n".join(lines)


def _read_nudge_cursor(store: SettingsStore) -> tuple[str | None, int]:
    """The dormant-nudge cursor from ``app_state`` → ``(last_fired_iso, fires)``.

    Degrades to ``(None, 0)`` (fire-now) on any read/parse problem.
    """
    try:
        raw = store.get_setting(_DORMANT_NUDGE_KEY)
        if not raw:
            return None, 0
        state = json.loads(raw)
        return state.get("last"), int(state.get("fires", 0))
    except Exception:  # pragma: no cover - malformed marker → fire fresh
        log.debug("reading brief: dormant-nudge cursor unreadable", exc_info=True)
        return None, 0


def _clear_nudge_cursor(store: SettingsStore) -> None:
    """Reset the decay so the *next* dormancy nudges from scratch. Called the
    moment a quest is active again (the human re-engaged)."""
    try:
        if store.get_setting(_DORMANT_NUDGE_KEY):
            store.set_setting(
                _DORMANT_NUDGE_KEY, json.dumps({"last": None, "fires": 0})
            )
    except Exception:  # pragma: no cover - best-effort
        log.debug("reading brief: could not clear dormant-nudge cursor", exc_info=True)


def _dormant_nudge(
    store: SettingsStore,
    dormant: list[Any],
    *,
    now: datetime,
    sources: list[CitedRef] | None = None,
) -> str:
    """A **decaying** reminder that strivings sit dormant with nothing active.

    Fires on a doubling cadence (1, 2, 4, 8 … days, capped at
    :data:`_DORMANT_NUDGE_MAX_DAYS`) so it fades instead of nagging every
    morning. Advances the ``app_state`` cursor only on the mornings it actually
    fires; returns ``""`` on the quiet mornings in between.
    """
    if not dormant:
        return ""
    last_iso, fires = _read_nudge_cursor(store)
    today = now.date()
    if last_iso:
        try:
            last = date.fromisoformat(last_iso)
        except ValueError:  # pragma: no cover - malformed date → fire now
            last = None
        if last is not None:
            interval = min(
                _DORMANT_NUDGE_MAX_DAYS,
                _DORMANT_NUDGE_BASE_DAYS * (2 ** max(0, fires - 1)),
            )
            if today < last + timedelta(days=interval):
                return ""  # still inside the quiet window — stay silent
    # Fire, and widen the next window.
    try:
        store.set_setting(
            _DORMANT_NUDGE_KEY,
            json.dumps({"last": today.isoformat(), "fires": fires + 1}),
        )
    except Exception:  # pragma: no cover - a failed write just re-nudges tomorrow
        log.debug(
            "reading brief: could not advance dormant-nudge cursor", exc_info=True
        )
    reported = dormant[:_QUEST_DEPTH_CAP]
    # Link the nudged strivings back from the draft (the same graph edge the
    # active-quest branch writes) so "the palladium catalyst" et al. are one
    # click from the report, not just named in prose. Collected only on a
    # firing morning (a quiet morning returned "" above and wrote nothing).
    _collect(sources, reported, "related-to")
    names = _titles(reported)
    return (
        f"DORMANT STRIVINGS ({len(dormant)}) — a fading nudge (this reminder "
        "spaces itself out the longer it's left): no quest is active right now, "
        "and these are set aside. Worth a beat to decide: revive one, or let it "
        "rest?\n" + "\n".join(f"  * {t}" for t in names)
    )


def _lane_quest(
    store: Any, *, now: datetime, sources: list[CitedRef] | None = None
) -> str:
    """The brief's closing "on to the quests" report. **Active quests only** get
    the full momentum + latest-deed treatment; when none is active, a *decaying*
    nudge about the dormant strivings takes its place (and goes quiet again on the
    off-cadence mornings). ``abandoned`` quests are never mentioned. LIVE once
    quests exist; degrades to empty otherwise. See ``quest-layer`` (git-only).

    ``store`` stays ``Any``: tests drive this lane with the narrow ``_NudgeStore``
    fake (``list_refs`` + the ``SettingsStore`` get/set pair only), but the lane
    also forwards ``store`` into ``Store``-typed callees (``_quest_report``,
    ``_dormant_nudge``) — no honest narrow protocol covers that mixed surface yet.
    """
    try:
        active = store.list_refs(
            kind="quest", tags=["STATUS:active"], limit=_ACTIVE_QUEST_LIMIT
        )
    except Exception:  # pragma: no cover - quest kind may be unregistered
        log.debug("reading brief: quest lane unavailable", exc_info=True)
        return ""

    if active:
        # The human is engaged — reset the decay so a future dormancy nudges fresh.
        _clear_nudge_cursor(store)
        reported = active  # every active quest gets its paragraph
        blocks = [
            r for q in reported if (r := _quest_report(store, q, status="active"))
        ]
        if not blocks:
            return ""
        _collect(sources, reported, "related-to")  # jump to the quest later
        return (
            "QUESTS IN FLIGHT (the standing strivings above the day's work):\n"
            + "\n".join(blocks)
        )

    # Nothing active → the fading dormant-strivings nudge (empty most mornings).
    try:
        dormant = store.list_refs(
            kind="quest", tags=["STATUS:dormant"], limit=_LANE_ITEM_CAP
        )
    except Exception:  # pragma: no cover - quest kind may be unregistered
        log.debug("reading brief: dormant quest read unavailable", exc_info=True)
        return ""
    return _dormant_nudge(store, dormant, now=now, sources=sources)


def _lane_cluster_status(store: Store) -> str:
    """Narrate only the shared health briefing's amber lines."""
    from precis.workers.health_digest import health_briefing

    try:
        sections = health_briefing(store, cap=_LANE_ITEM_CAP)
    except Exception:
        log.debug("reading brief: cluster-status lane unavailable", exc_info=True)
        return ""
    blocks = [
        f"  {title}:\n" + "\n".join(f"    * {ln}" for ln in lines[:_LANE_ITEM_CAP])
        for title, lines in sections.items()
        if lines
    ]
    if not blocks:
        return ""
    return (
        "CLUSTER STATUS (the machine's own health briefing — attention, "
        "utilisation, flow, waits; amber lines only, do not narrate what is "
        "green):\n" + "\n".join(blocks)
    )


def _gather_lanes(
    store: Store, *, date_tag: str, cutoff: datetime, now: datetime
) -> tuple[dict[str, str], list[CitedRef]]:
    """All lanes, each degrading to ``""``. Keys preserve reading order.

    Also returns the ``(ref_id, relation)`` sources the lanes surfaced, deduped,
    so the composed draft can be linked back to the papers / findings / quests it
    drew on — the durable "for later" pointer the spoken brief can't carry.
    """
    src: list[CitedRef] = []
    lanes = {
        "system": _safe_lane(
            "system",
            lambda: _lane_system_activity(store, cutoff=cutoff, now=now, sources=src),
            src,
        ),
        "cluster": _safe_lane("cluster", lambda: _lane_cluster_status(store)),
        "reading": _safe_lane(
            "reading", lambda: _lane_reading(store, now=now, sources=src), src
        ),
        "recall": _safe_lane("recall", lambda: _lane_recall(store, cutoff=cutoff)),
        "quest": _safe_lane(
            "quest", lambda: _lane_quest(store, now=now, sources=src), src
        ),
    }
    # Dedup on (ref_id, relation), keeping first-seen order (a ref could surface
    # in two lanes — link it once per relation).
    seen: set[CitedRef] = set()
    deduped: list[CitedRef] = []
    for s in src:
        if s not in seen:
            seen.add(s)
            deduped.append(s)
    return lanes, deduped


#: Every live lane keeps at least this many words of the budget — a thin
#: lane still narrates a real section rather than a fragment.
_LANE_MIN_WORDS = 150
#: A lane section under this fraction of its budget earns ONE re-prompt —
#: the model under-writes an open-ended ask, so the floor is enforced with
#: a "go deeper" retry rather than trusted to the word-count line alone.
_LANE_FLOOR_FRACTION = 0.8
#: A section over this fraction of its budget is tightened once, then
#: trimmed at a sentence boundary — with the per-lane floor this bounds the
#: whole brief inside the 17–23 minute window of a 20-minute target.
_LANE_CEIL_FRACTION = 1.1
#: The assembled brief under this fraction of the total budget gets a
#: second deepen pass over its thinnest sections (the per-lane 80% floor
#: alone can leave the aggregate at 80%, ~16 min of a 20-min target).
_TOTAL_FLOOR_FRACTION = 0.9

#: Display label per lane for the segmented compose's "write only this
#: section" instruction (unknown lanes fall back to their key).
_LANE_LABELS = {
    "system": "system activity overnight",
    "cluster": "cluster status",
    "reading": "reading — where the person left off",
    "recall": "recall today",
    "quest": "quests",
}


def _word_count(text: str) -> int:
    """Whitespace-token count — the spoken-length proxy the budget uses."""
    return len(text.split())


def _lane_budgets(lanes: dict[str, str], total_words: int) -> dict[str, int]:
    """Split the word budget across the non-empty lanes, ∝ material size.

    Reserve each floor inside the budget, then distribute the remainder
    by material size. Cumulative rounding preserves the exact total.
    """
    live = {k: len(v) for k, v in lanes.items() if v.strip()}
    if not live:
        return {}
    floor = min(_LANE_MIN_WORDS, total_words // len(live))
    remaining = total_words - floor * len(live)
    total_chars = sum(live.values())
    budgets = {}
    cumulative = allocated = 0
    for key, weight in live.items():
        cumulative += weight
        share = round(remaining * cumulative / total_chars)
        budgets[key] = floor + share - allocated
        allocated = share
    return budgets


def _section_system(
    preamble: str, *, profile: CastProfile, label: str, budget: int, first: bool
) -> str:
    """The system prompt for ONE lane section — consistent with its user ask.

    The whole-episode contract is formatted with the SECTION's word budget
    (never the episode's) and its opening slot set per position, then a
    closing directive scopes the call to this one section, overriding the
    whole-brief structure outline.
    """
    opening = (
        "This section OPENS the brief: orient to the day in a sentence or "
        "two, then get straight into the material."
        if first
        else "This is a middle section of the brief: no greeting and no "
        "re-orientation — go straight into the material."
    )
    contract = _MORNING_CONTRACT.format(
        minutes=profile.target_minutes, words=budget, opening=opening
    )
    scope = (
        f"\n\nSECTION MODE: you are writing ONLY the {label} section of the "
        f"brief, about {budget} words — that figure is for THIS section "
        "alone (the brief's other sections are written separately). Ignore "
        "the whole-brief structure outline above; do not cover other lanes "
        "and do not wrap up the brief unless this is the quests section."
    )
    body = contract + scope
    return f"{preamble}\n\n{body}".strip() if preamble else body


def _render_lane_section(
    llm: Any,
    *,
    system: str,
    date_tag: str,
    key: str,
    material: str,
    budget: int,
    first: bool,
) -> str:
    """One lane's section of the brief — composed to its own word budget.

    Returns the section text (``""`` when the model gives nothing). A
    section under 80% of its budget earns exactly one re-prompt asking for
    the full length; the longer of the two drafts wins.
    """
    label = _LANE_LABELS.get(key, key)
    lead = (
        "This section opens the brief — orient to the day in a sentence or "
        "two, then get straight into the material."
        if first
        else "This is one middle section of the same brief — go straight "
        "into the material (no greeting, no re-orientation)."
    )

    def _call(user: str) -> str:
        out = _complete_with_retry(
            llm,
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return (getattr(out, "text", "") or "").strip()

    user = (
        f"Today is {date_tag}. Write ONLY the {label} section of the "
        f"morning brief now, roughly {budget} words (do not go shorter). "
        f"{lead}\n\nLane material:\n\n{material}"
    )
    text = _call(user)
    words = _word_count(text)
    floor = int(_LANE_FLOOR_FRACTION * budget)
    if words < floor:
        # Re-prompt on ANY under-floor section — including an empty
        # completion (the model returning nothing at all is the extreme
        # under-write; skipping it would let a dead completion through
        # while a thin-but-nonempty one gets its retry).
        retry = _call(
            f"Your {label} section ran about {words} words against a "
            f"roughly {budget}-word budget — too thin. Write it again, "
            f"fuller: go deeper into the material, cover more of what it "
            f"gives you, roughly {budget} words (do not go shorter). "
            f"{lead}\n\nLane material:\n\n{material}"
        )
        if _word_count(retry) > words:
            text, words = retry, _word_count(retry)
        else:
            log.info(
                "reading brief: %s section re-prompt did not lengthen "
                "(%d words vs budget %d) — keeping the first draft",
                key,
                words,
                budget,
            )
    ceiling = int(_LANE_CEIL_FRACTION * budget)
    if words > ceiling:
        tight = _call(
            f"Your {label} section ran about {words} words against a "
            f"roughly {budget}-word budget — too long. Tighten it to "
            f"about {budget} words, keeping the strongest material. "
            f"{lead}\n\nLane material:\n\n{material}"
        )
        if 0 < _word_count(tight) < words:
            text = tight
        text = _trim_to_words(text, ceiling)
        words = _word_count(text)
    log.info("reading brief: %s section → %d words (budget %d)", key, words, budget)
    return text


def _trim_to_words(text: str, limit: int) -> str:
    """Cut ``text`` at the last sentence end within ``limit`` words."""
    if _word_count(text) <= limit:
        return text
    tokens = re.split(r"(\s+)", text)
    out: list[str] = []
    count = 0
    for tok in tokens:
        if tok.strip():
            count += 1
            if count > limit:
                break
        out.append(tok)
    cut = "".join(out).rstrip()
    ends = [m.end() for m in re.finditer(r"[.!?][\"')\]]*(?=\s|$)", cut)]
    if ends and ends[-1] > len(cut) // 2:
        cut = cut[: ends[-1]]
    return cut


def _compose_segmented(
    llm: Any,
    lanes: dict[str, str],
    *,
    date_tag: str,
    profile: CastProfile,
    budget: int,
) -> str:
    """Section-by-section compose → the spoken script (plain paragraphs).

    The length-calibration path (gr690199 A1): a budget past the
    single-completion ceiling is split across the live lanes proportional
    to their material — the nidra walk's per-segment budget, which is what
    lets a long cast actually reach its target minutes. Lane order is the
    lanes dict's insertion order, so the first live lane opens the brief.
    """
    preamble = voice_skill_preamble()
    budgets = _lane_budgets(lanes, budget)
    live = [k for k in lanes if k in budgets]
    parts: list[str] = []
    kept: list[tuple[str, int]] = []  # (key, index in parts)
    systems: dict[str, str] = {}
    for i, key in enumerate(live):
        systems[key] = _section_system(
            preamble,
            profile=profile,
            label=_LANE_LABELS.get(key, key),
            budget=budgets[key],
            first=(i == 0),
        )
        section = _render_lane_section(
            llm,
            system=systems[key],
            date_tag=date_tag,
            key=key,
            material=lanes[key],
            budget=budgets[key],
            first=(i == 0),
        )
        if section:
            kept.append((key, len(parts)))
            parts.append(section)
    _deepen_thin_sections(
        llm,
        parts,
        kept,
        lanes=lanes,
        systems=systems,
        budgets=budgets,
        total=budget,
        date_tag=date_tag,
    )
    script = "\n\n".join(parts).strip()
    words = _word_count(script)
    log.info(
        "reading brief: composed %d section(s), %d words ≈ %.1f min at "
        "%d wpm (target %d min)",
        len(parts),
        words,
        words / profile.wpm,
        profile.wpm,
        profile.target_minutes,
    )
    return script


def _deepen_thin_sections(
    llm: Any,
    parts: list[str],
    kept: list[tuple[str, int]],
    *,
    lanes: dict[str, str],
    systems: dict[str, str],
    budgets: dict[str, int],
    total: int,
    date_tag: str,
) -> None:
    """Aggregate floor: when the assembled brief is under
    ``_TOTAL_FLOOR_FRACTION`` of the budget, rewrite the sections furthest
    under their own budget (one call each, longer draft wins, never past
    the lane ceiling) until the total clears the floor or none are left."""
    need = int(_TOTAL_FLOOR_FRACTION * total)
    order = sorted(
        kept,
        key=lambda kv: _word_count(parts[kv[1]]) - budgets[kv[0]],
    )
    for key, idx in order:
        have = sum(_word_count(p) for p in parts)
        if have >= need:
            return
        budget = budgets[key]
        cur = _word_count(parts[idx])
        if cur >= budget:
            continue
        label = _LANE_LABELS.get(key, key)
        out = _complete_with_retry(
            llm,
            [
                {"role": "system", "content": systems[key]},
                {
                    "role": "user",
                    "content": (
                        f"Today is {date_tag}. The {label} section of the "
                        f"brief ran {cur} words against a {budget}-word "
                        "budget and the whole brief is running short. "
                        f"Rewrite it fuller, about {budget} words (do not "
                        "go shorter), going deeper into the material.\n\n"
                        f"Lane material:\n\n{lanes[key]}"
                    ),
                },
            ],
        )
        text = (getattr(out, "text", "") or "").strip()
        text = _trim_to_words(text, int(_LANE_CEIL_FRACTION * budget))
        if _word_count(text) > cur:
            parts[idx] = text


def _compose(
    llm: Any, lanes: dict[str, str], *, date_tag: str, profile: CastProfile
) -> str:
    """Compose the spoken morning-brief script (plain paragraphs).

    One call when the budget fits a single completion; the per-lane
    segmented compose (:func:`_compose_segmented`) past it — the path the
    default 20-minute profile always takes (3000 words > 2500).
    """
    from precis.reading.cast_common import word_budget

    budget = word_budget(profile)
    if budget > SINGLE_CALL_WORD_CEILING:
        return _compose_segmented(
            llm, lanes, date_tag=date_tag, profile=profile, budget=budget
        )

    body = "\n\n".join(v for v in lanes.values() if v)
    contract = _MORNING_CONTRACT.format(
        minutes=profile.target_minutes, words=budget, opening=_WHOLE_OPENING
    )
    preamble = voice_skill_preamble()
    system = f"{preamble}\n\n{contract}".strip() if preamble else contract
    user = f"Today is {date_tag}. Here are the lanes:\n\n{body}"
    out = _complete_with_retry(
        llm,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    return (getattr(out, "text", "") or "").strip()


def build_reading_briefing(
    store: Store,
    *,
    client: Any = None,  # any object with .complete(messages); tests inject a fake
    now: datetime | None = None,
    date_tag: str | None = None,
) -> int | None:
    """Compose today's morning reading-brief and store it as a ``draft``.

    Returns the draft ref id, ``None`` when there is nothing in any lane or the
    model returned nothing. Idempotent per day: a second call once today's cast
    exists returns the existing draft id without re-composing.
    """
    now = now or datetime.now(UTC)
    date_tag = date_tag or now.date().isoformat()
    profile = CAST_PROFILES["reading"]

    existing = find_cast_draft(store, profile, date_tag)
    if existing is not None:
        log.info("reading brief: %s already composed (ref %s)", date_tag, existing.id)
        return int(existing.id)

    cutoff = now - timedelta(hours=_LOOKBACK_HOURS)
    lanes, sources = _gather_lanes(store, date_tag=date_tag, cutoff=cutoff, now=now)
    if not any(lanes.values()):
        log.info("reading brief: no material in any lane — nothing to compose")
        return None

    # Fold through the router instead of holding a raw litellm
    # client — so this cloud-tier call gets the budget breaker + the route-log
    # (llm_call_log starts capturing real data on this pass). tools_needed=True
    # lands on claude_agent (free-text final answer + system prompt honored,
    # no tools advertised since mcp_config is left unset) rather than the
    # tool-less claude_p judge shape, which would drop the system prompt and
    # demand a parseable JSON block this pass's prose brief never has.
    #
    # Model default (Sonnet 5, not Opus 4.8, the FRONTIER default) + the
    # PRECIS_READING_BRIEF_MODEL env hatch now live in the operation registry
    # (utils/llm/operations.py, source "reading_brief") — dispatch() resolves
    # them via req.source, and an operator can retune live with no redeploy
    # via `llm.op.reading_brief` (the per-operation routing registry).
    # The rationale: Sonnet 5 is amply capable for this prose composition, and
    # pinning an explicit claude id both cuts consumption ~⅕ (so the *unified*
    # subscription quota lasts far longer under a crunch — the 07-24→30
    # outage's original trigger). The model pin supplies the default transport.
    #
    # The tier below is the *request* tier; `resolve_op("reading_brief")` remaps
    # it from the registry before dispatch reads it, so the registry is what
    # actually decides. It is spelled BIG here anyway so the two layers agree —
    # left at FRONTIER, de-registering the op would silently drop this cast back
    # onto the OAuth quota lane, which is the failure this moved off of.
    # max_tokens restores the pre-migration litellm cap (compose_max_tokens, the
    # profile's word budget in token terms) — best-effort post-hoc truncation on
    # claude_agent (no native completion-length flag there), not a real
    # generation-time stop, but it keeps the cast bounded to its target length.
    llm = client or DispatchClient(
        tier=Tier.BIG,
        tools_needed=True,
        max_tokens=compose_max_tokens(profile),
        source="reading_brief",
        log_call=True,
    )
    script = _compose(llm, lanes, date_tag=date_tag, profile=profile)
    script = _filter_finding_cites(script, lanes)
    if not script:
        log.warning("reading brief: model returned no script")
        return None

    ref, _created = create_cast_draft(
        store, profile=profile, date_tag=date_tag, meta={"cite_render": "rail"}
    )
    # ``no_index`` on every chunk (gr690199 A4): a daily cast is an
    # ephemeral listen-once artifact — its prose must not lodge in the
    # embedding/keyword indexes a search would keep resurfacing.
    chunks = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text=script,
        split=True,
        meta={"no_index": "true"},
    )
    n_cites = _link_finding_cites(store, int(ref.id), chunks, lanes, date_tag=date_tag)
    # Retain document-level source navigation alongside paragraph citations.
    n_links = link_sources(
        store, int(ref.id), sources, via="reading_brief", date_tag=date_tag
    )
    log.info(
        "reading brief: composed %s → draft ref %s (%d source link(s), "
        "%d paragraph finding cite(s))",
        date_tag,
        ref.id,
        n_links,
        n_cites,
    )
    return int(ref.id)


__all__ = ["build_reading_briefing"]
