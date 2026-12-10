"""SkillHandler — markdown skill docs served from the data directory.

Slug-addressed, file-backed (not DB-backed). Each ``.md`` file under
``src/precis/data/skills/`` is one skill; the file's stem (without
the ``.md`` suffix) is the slug.

This is the agent's manual: ``get(kind='skill', id='precis-overview')``
returns the overview, ``get(kind='skill', id='precis-paper-help')``
returns the paper-handler docs, etc.

A default whole-skill read is **index-first** (gr568475): over
:data:`_SKILL_INDEX_FIRST_BYTES` (~6 kB) the serve is one row per H2
section — ``~N`` handle, size, heading and the ``answers:`` questions
targeting it — with the body behind ``extent='verbatim'`` (the one
size dial; ``full=true`` is the deprecated spelling that still routes,
gr568808); under the threshold the body serves verbatim, one call beats
two. The old shape (a body that truncates at the transport cap with the
section map at the bottom, the long-first read) is gone.
``view='full'`` is an announced alias for ``full=True`` (gr680237):
callers asking for the complete body bypass both the index and rev
stub. A batch id resolves the alias per element (``_get_batch`` keeps
the singleton's spellings), and reads where ``full`` is inert — the
no-id index, ``slug/toc``, ``slug~N``, rulings — drop ``view=`` like
any other view rather than claim a full read they did not perform.
Other views still validate normally; ``extent='verbatim'`` is canonical.

Search has a fused multi-question form (gr568491):
``search(kind='skill', args={'queries': ['store a new memory',
'search memories', 'tag a thought']})`` takes up to 5 goal phrasings
in the caller's own words, retrieves section-level rows per phrasing,
and reciprocal-rank-fuses them — a section several phrasings agree on
rises, one only an odd phrasing hit sinks. Rows carry per-query
attribution (``q1,q4``) so the vocabulary is learnable before
anything is read, every phrasing keeps its own top-1 row, and the
fisheye caps (≤3 rows per skill, ~20 total — an explicit ``page_size=``
only tightens that total, a ``page=2`` is refused with the narrowing
door) never paginate. Each leg
is floored at an absolute relevance minimum before fusion — the
relative gap cut (gr496170) can't tell a leg's top row is junk; the
floor can. This is deliberately *not* memory's ``batch=``: that is a
transport knob (independent subjects, labelled envelope), this is a
ranking knob (one intent, several phrasings, fused).

A bare ``get(kind='skill')`` lists every **available** skill — i.e.
every skill whose ``status:`` front-matter is ``active`` (or absent)
*and* whose subject kind is registered in the live runtime. Skills
documenting unregistered kinds (``precis-markdown-help`` when the
markdown handler isn't wired) and skills tagged ``status: planned``
or ``status: aspirational`` are filtered out — they remain
retrievable by exact slug, but with a banner warning the agent that
the recipes inside don't all execute on this build.

This filtering closes the MCP critic's CRITICAL #3 finding
("tools/list advertises skills for kinds the registry rejects")
and MAJOR #6 ("``precis-density`` documents three views that don't
exist") — the index now agrees with the runtime.

Front-matter ``title:`` is surfaced in the index; a one-line
description (the first non-front-matter line) acts as a synopsis.

Read-only. Skills ship with the package; agents can't write them at
runtime — that's by design (skills are versioned with code).
"""

from __future__ import annotations

import difflib
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlparse

from precis._result_budget import body_bytes
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.format import render_agent_table
from precis.handlers._python_worktrees import WorktreeRegistry
from precis.mcpd.verbcall import render_verb
from precis.protocol import _ALL_VERBS, Handler, KindSpec
from precis.response import Response
from precis.runtime.scope import current_domain, current_scope
from precis.skill_index import (
    Chunk,
    FileCorpusIndex,
    SearchHit,
    SkillGraph,
    build_skill_graph,
    chunk_by_h2,
)
from precis.store import SEMANTIC_DISTANCE_FLOOR, _refs_ops
from precis.taproot.notation import set_skill_slug_probe
from precis.utils.match_all import fold_match_all_q
from precis.utils.search_merge import SearchHit as _MergeSearchHit
from precis.utils.skill_common import (
    SLUG_RE as _SLUG_RE,
)
from precis.utils.skill_common import (
    VALID_GOVERNS,
    VALID_TAGS,
    WIKILINK_RE,
    SkillFrontmatter,
    kind_label,
    parse_frontmatter,
    skill_corpus_texts,
    skill_exists,
    skill_family,
    skills_map_cache_clear,
)
from precis.utils.skill_common import (
    load_skills_map as _load_skills_map,
)
from precis.utils.skill_common import (
    walk_skill_root as _walk_skill_root,
)
from precis.utils.skill_scope import render as scope_render
from precis.utils.skill_scope import strip_heading_mark

if TYPE_CHECKING:
    from precis.store.store import Store
from precis.utils.handle_registry import is_known_kind, kind_for_code
from precis.utils.next_block import render_next_section
from precis.utils.rake import keyword_summary
from precis.utils.rank_fusion import reciprocal_rank_fusion
from precis.utils.search_header import format_search_headline

log = logging.getLogger(__name__)


# Slugs are conservative: lowercase ASCII alphanumerics + hyphens —
# the ``_SLUG_RE`` import above is ``skill_common.SLUG_RE`` aliased so
# the corpus walk and this module share one grammar.

# ``slug~N`` / ``slug~A..B`` / ``slug/toc`` parse pattern. Mirrors
# the paper handler's ``_parse_paper_id`` shape so the address
# grammar is identical across kinds. Phase B integration 2026-05-31.
_SKILL_ID_RE = re.compile(
    r"^(?P<slug>[a-z0-9][a-z0-9\-]*)"
    r"(?:~(?:(?P<lo>\d+)(?:\.\.(?P<hi>\d+))?|(?P<heading>[^\d~].*)))?"
    r"(?:/(?P<view>[a-z]+))?$"
)

#: ``slug~N`` / ``slug~A..B`` handles mentioned in served chunk text —
#: the block lint's ``_CHUNK_REF_RE`` twin (tests/test_skill_blocks.py).
#: A mention is a promise to the reader, so a chunk serve lifts its
#: referenced sections into the ``Next:`` trailer (gr626104).
_SKILL_CHUNK_MENTION_RE = re.compile(
    r"(?<![\w-])([a-z0-9][a-z0-9-]*)~(\d+)(?:\.\.(\d+))?"
)

#: Cap on referenced-section rows a chunk trailer lifts — enough for a
#: "see ~6 / ~7" pair without crowding the toc/card rows.
_CHUNK_MENTION_NEXT_CAP = 3

#: Whole-skill reads over this many bytes serve the INDEX by default
#: (gr568475): one row per H2 section — ``~N`` handle, size, heading and
#: the ``answers:`` questions targeting it — instead of a body that
#: truncates at 24 kB with the map at the bottom (the long-first read the
#: gripe measured: ~1 skill in 5 truncated on its default read). Sized at
#: ~6 kB: well under the 24 kB transport cap so the threshold gate, not
#: the fitter, decides; small enough that a whole read of a small skill
#: stays one call (under the threshold the body serves verbatim, one call
#: beats two). ``extent='verbatim'`` keeps the body reachable on demand
#: (``full=true`` is the deprecated spelling — gr568808).
_SKILL_INDEX_FIRST_BYTES = 6 * 1024


def _parse_skill_id(
    raw: str,
) -> tuple[str, tuple[int, int] | str | None, str | None]:
    """Split ``raw`` into ``(slug, chunk_spec, path_view)``.

    Returns:
        slug: lowercase slug (always present; ``BadInput`` if missing).
        chunk_spec: ``(lo, hi)`` inclusive for ``~N`` (lo==hi) or
            ``~A..B``, or a heading string. ``None`` without a selector.
        path_view: trailing ``/view`` suffix as a string (today only
            ``"toc"`` is meaningful). ``None`` when absent.
    """
    m = _SKILL_ID_RE.match(raw)
    if m is None:
        hint = "use slug~<heading>, slug~2, slug~1..3, or slug/toc"
        raise BadInput(f"unparseable skill id: {raw!r}", next=hint)
    slug = m.group("slug")
    lo = m.group("lo")
    hi = m.group("hi")
    chunk_spec: tuple[int, int] | str | None = m.group("heading")
    if lo is not None:
        lo_i = int(lo)
        hi_i = int(hi) if hi is not None else lo_i
        if hi_i < lo_i:
            raise BadInput(
                f"inverted skill chunk range: ~{lo_i}..{hi_i}",
                next=(f"use the smaller bound first: ~{hi_i}..{lo_i}"),
            )
        chunk_spec = (lo_i, hi_i)
    path_view = m.group("view")
    if path_view is not None and path_view not in _SKILL_PATH_VIEWS:
        raise BadInput(
            f"unknown skill view {path_view!r}",
            options=sorted(_SKILL_PATH_VIEWS),
            next=f"supported path views: {sorted(_SKILL_PATH_VIEWS)}",
        )
    return slug, chunk_spec, path_view


def _resolve_skill_heading(display: str, text: str, selector: str) -> tuple[int, int]:
    """Resolve names to numeric sections so both addresses serve identical bodies."""

    def fold(value: str) -> str:
        return " ".join(strip_heading_mark(value).casefold().split())

    chunks = chunk_by_h2(text)
    names = {
        i: {fold(n) for n in (c.heading, *c.aliases, *c.heading.split(" / "))}
        for i, c in enumerate(chunks)
        if c.heading
    }
    needle = fold(selector)
    exact = [i for i, variants in names.items() if needle in variants]
    matches = exact or [
        i
        for i, variants in names.items()
        if any(n.startswith(needle) for n in variants)
    ]
    if len(matches) == 1:
        return matches[0], matches[0]
    if matches:
        message = f"ambiguous skill heading {selector!r}"
        candidates = matches
    else:
        message = f"unknown skill heading {selector!r}"
        candidates = sorted(
            names,
            key=lambda i: max(
                difflib.SequenceMatcher(None, needle, n).ratio() for n in names[i]
            ),
            reverse=True,
        )[:3]
    raise BadInput(
        message,
        options=[f"{display}~{i} {chunks[i].heading}" for i in candidates],
        next=f"{render_verb('get', 'skill', id=f'{display}/toc')} lists headings",
    )


#: Path-view suffixes accepted on skill ids (``slug/toc``). Mirrors
#: the paper handler's path-view set; today only ``toc`` is wired.
_SKILL_PATH_VIEWS: frozenset[str] = frozenset({"toc"})


# Skill catalogue grouped by purpose. Order matters — the categories
# render top-to-bottom in this order so the "start here" buckets are
# what an agent sees first. Slugs not listed below land in the
# "Other" trailing bucket so we never silently drop a new skill from
# the index. Updated 2026-05-30 per maintainer's top-layer sketch:
# Orientation → Core verbs → Content types → Research & validation →
# Workflow tools.
#
# Notes
# -----
# * ``toc`` is a synth alias of ``precis-toc`` and is omitted here
#   (folded into ``precis-toc``'s row with an "(alias: toc)" suffix
#   so the index doesn't list it twice).
# * Skills documenting unwired kinds still get filtered into the
#   "Hidden" section via ``_availability_gap``; the category they
#   belong to only matters for the active listing.
_SKILL_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Orientation",
        (
            "precis-overview",
            "precis-help",
            "precis-toc",
            "precis-toc-help",
            "precis-fisheye-help",
            "precis-status",
            "precis-status-help",
            "precis-startup-skills-help",
            "precis-session-context-help",
            "precis-kinds-disabled-help",
        ),
    ),
    (
        "Core verbs",
        (
            "precis-get-help",
            "precis-put-help",
            "precis-edit-help",
            "precis-search-help",
            "precis-delete-help",
            "precis-tag-help",
            "precis-tags",
            "precis-link-help",
            "precis-relations",
        ),
    ),
    (
        "Content types",
        (
            "precis-files-help",
            "precis-markdown-help",
            "precis-plaintext-help",
            "precis-tex-help",
            "precis-python-help",
            "precis-md-help",
            "precis-paper-help",
            "precis-paper-tag-axes",
            "precis-patent-help",
            "precis-patent-search-help",
            "precis-patent-power",
            "precis-web-help",
            "precis-youtube-help",
            "precis-conv-help",
        ),
    ),
    (
        "Research & validation",
        (
            "precis-cite-paper-help",
            "precis-citation-help",
            "precis-check-source-help",
            "precis-finding-help",
            "precis-provenance-help",
            "precis-preflight",
            "precis-doi-resolution",
            "precis-orcid-help",
            "precis-author-discovery-help",
            "precis-math-help",
            "precis-perplexity-help",
            "precis-oracle-help",
        ),
    ),
    (
        "Workflow tools",
        (
            "precis-memory-help",
            "precis-todo-help",
            "precis-anki-help",
            "precis-cache",
            "precis-random-help",
            "precis-gripe-help",
            "precis-llm-help",
            "precis-toon",
        ),
    ),
)


#: Second layer of the catalogue, derived from each skill's ``tags:``
#: frontmatter for everything :data:`_SKILL_CATEGORIES` doesn't name
#: (gr334773: the hand-curated list covered ~50 of 169 skills and the
#: rest sat in one undifferentiated "Other" bucket). First matching tag
#: in this order wins; a group named like a curated category appends to
#: it, the others render after the curated ones in this order. Only a
#: skill with no recognised tag lands in "Other".
_TAG_GROUPS: tuple[tuple[str, str], ...] = (
    ("design", "Design & engineering"),
    ("drafting", "Drafting & figures"),
    ("external-sources", "External sources"),
    ("troubleshooting", "Troubleshooting"),
    ("orientation", "Orientation"),
    ("verbs", "Core verbs"),
    ("addressing", "Core verbs"),
    ("workflow", "Workflow tools"),
)


# Inline aliases shown next to the canonical slug — keeps the index
# from listing two rows for the same skill. Served aliases
# (:data:`_SKILL_SLUG_ALIASES`) plus the synth ``toc``; new aliases
# land here.
_SKILL_ALIASES_INLINE: dict[str, tuple[str, ...]] = {
    "precis-toc": ("toc",),
    "precis-part-select-help": ("precis-part-help",),
    "precis-differentiation-help": ("differentiation",),
    "flow-stages": ("flow",),
}


#: Served-slug aliases — an id with no file of its own that resolves to
#: one (alias → canonical, gr524267). ``part`` is the known exception
#: to the ``precis-<kind>-help`` convention every other kind follows:
#: its skill is task-named (``precis-part-select-help``), so the
#: guessed ``precis-part-help`` was a silent NotFound. Renaming the
#: file would break every shipped reference; the alias keeps both
#: spellings working, selectors (``~N``, ``/toc``) included — unlike
#: the gr338442 one-hop below, which only rescues bare kind/verb words
#: on the whole-skill path. A real file with the alias's name always
#: wins (delete the map entry the day one ships).
_SKILL_SLUG_ALIASES: dict[str, str] = {
    "precis-part-help": "precis-part-select-help",
    # gr657064: the repo-dev ``differentiation`` skill was a stub that
    # deferred to ``precis-differentiation-help``; the migration folds
    # it into the product skill and this alias keeps the short name
    # agents already ask for.
    "differentiation": "precis-differentiation-help",
    # gr657064: ``flow`` shipped as ``flow-stages`` — a single-word file
    # slug can't pin its own query (it ranked below precis-se-flow-help
    # and dead-ended the neighbour door) — the alias keeps the local
    # name working.
    "flow": "flow-stages",
}


#: td657071: the pre-migration ``_REPO_DEV_SKILLS`` constant is gone —
#: the steering set is derived at call time from the served
#: ``governs: factory`` tag axis (``_repo_dev_skill_names``), so a new
#: factory skill needs no code-side pin. The worktree dir-scan stays
#: as the fallback for a checkout whose local skills were never
#: migrated (gr563570).


def _slug_with_aliases(slug: str) -> str:
    """Return ``slug`` with any registered aliases noted inline."""
    aliases = _SKILL_ALIASES_INLINE.get(slug)
    if not aliases:
        return slug
    return f"{slug} (alias: {', '.join(aliases)})"


def _result_budget_hint(slug: str) -> str:
    """Targeted recovery for an oversized whole-skill read."""
    return (
        f"{render_verb('get', 'skill', id=f'{slug}/toc')} lists this skill's sections; "
        f"{render_verb('get', 'skill', id=f'{slug}~N')} fetches only section N "
        f"(a range ~A..B fetches several)"
    )


def _question_chunk_index(question: str, chunks: list[Chunk]) -> int | None:
    """Find the section whose heading or aliases share most question terms."""
    qtokens = set(_content_tokens(question))
    best_idx: int | None = None
    best_overlap = 0
    for idx, chunk in enumerate(chunks):
        headings = " / ".join((chunk.heading, *chunk.aliases))
        overlap = len(qtokens & set(_content_tokens(headings)))
        if overlap > best_overlap:
            best_idx, best_overlap = idx, overlap
    return best_idx


def _skill_section_rows(
    display: str, text: str
) -> tuple[list[dict[str, str]], list[str]]:
    """Index rows for one skill's H2 sections (gr568475).

    Returns ``(rows, loose)``: one row per structural ``chunk_by_h2``
    section — ``section`` the copy-pasteable ``<display>~N`` handle,
    ``size`` the kB cell, ``heading`` the (marker-stripped) H2 text,
    ``answers`` the front-matter ``answers:`` questions targeting that
    section — plus ``loose``, the questions no section claims (they head
    the index/serve above the table instead of padding a wrong row).

    An ``answers:`` entry targets the section whose heading (or alias)
    tokens overlap it most; a tie at zero overlap means it targets no
    section. Alias H2s (two ``##`` lines over one body) stay one row: the
    first alias is the heading cell, the rest collapse into the answers
    column — an alias heading usually *is* the question the body answers.
    The explicit ``#h2-slug`` anchor syntax that replaces this heuristic
    is the follow-up slice (docs-and-skills-redesign v1 two-tier
    addressing), shared with the skill eye's section map.
    """
    from precis._result_budget import size_cell
    from precis.skill_index.chunker import (
        _extract_front_matter_questions,
        chunk_by_h2,
    )

    _summary, answers = _extract_front_matter_questions(text)
    chunks = chunk_by_h2(text)
    assigned: list[list[str]] = [[] for _ in chunks]
    loose: list[str] = []
    for question in answers:
        best_i = _question_chunk_index(question, chunks)
        if best_i is not None:
            assigned[best_i].append(question)
        else:
            loose.append(question)

    rows: list[dict[str, str]] = []
    for i, chunk in enumerate(chunks):
        heading = (
            strip_heading_mark(chunk.aliases[0])
            if chunk.aliases
            else strip_heading_mark(chunk.heading)
        )
        alias_questions = [strip_heading_mark(a) for a in chunk.aliases[1:]]
        rows.append(
            {
                "section": f"{display}~{i}",
                "size": size_cell(len(chunk.text.encode("utf-8"))),
                "heading": heading or "(intro)",
                "answers": " · ".join(assigned[i] + alias_questions),
            }
        )
    return rows, loose


def _skill_index_body(display: str, text: str) -> str:
    """The index-first whole-skill serve (gr568475): the section table —
    one row per H2 section with its ``~N`` handle, size, heading and
    targeting questions — plus the calls that reach the body and the
    sections. Rendered through the shared ``render_agent_table``
    chokepoint; the skill eye's section map consumes the same row
    computation, so both surfaces never drift apart."""
    rows, loose = _skill_section_rows(display, text)
    lines = [f"# {display} — {len(rows)} sections (index)", ""]
    if loose:
        lines.append("questions: " + " · ".join(loose))
        lines.append("")
    lines.append(
        render_agent_table(rows, schema=["section", "size", "heading", "answers"])
    )
    lines.append(
        render_next_section(
            [
                (
                    f"{render_verb('get', 'skill', id=f'{display}~0')}",
                    "read one section (any ~N handle above)",
                ),
                (
                    f"{render_verb('get', 'skill', id=f'{display}~0..2')}",
                    "read a range of sections",
                ),
                (
                    f"{render_verb('get', 'skill', id=display, extent='verbatim')}",
                    "the full body verbatim",
                ),
                (
                    f"{render_verb('get', 'skill', id=f'{display}/toc')}",
                    "the smart TOC",
                ),
            ]
        )
    )
    return "\n".join(lines)


def _budget_outline(slug: str, text: str) -> str:
    """``slug~N`` selector lines for the budget fitter's outline block.

    One line per structural chunk — the map a truncated whole-skill
    serve prints so the agent re-reads by section. ``\t<size>`` shows
    once a section tops 1 kB (same kB unit the caps report).
    """
    from precis._result_budget import size_cell
    from precis.skill_index.chunker import chunk_by_h2

    rows = [
        {
            "section": f"{slug}~{i}",
            "size": size_cell(len(chunk.text.encode("utf-8"))),
            "heading": chunk.heading or "",
        }
        for i, chunk in enumerate(chunk_by_h2(text))
    ]
    return render_agent_table(rows, schema=["section", "size", "heading"])


def _categorise_skills(
    slugs: list[str],
    *,
    tags_for: Callable[[str], list[str]] | None = None,
) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """Group ``slugs`` into the top-layer categories.

    Returns ``(groups, uncategorised)``:

    * ``groups`` — ``[(category_name, [slug, slug, ...]), ...]`` in
      the order defined by ``_SKILL_CATEGORIES``, then the tag-derived
      groups of :data:`_TAG_GROUPS` (a derived group whose name matches
      a curated category is folded into it, alphabetically after the
      curated members). Categories with zero matching slugs are dropped
      from the output entirely; they'd be visual noise.
    * ``uncategorised`` — slugs under no category and (when ``tags_for``
      is given) with no recognised tag, preserving input order. Render
      these into a trailing "Other" bucket so new skills don't silently
      disappear from the catalogue.

    ``slugs`` may contain any slugs — synth, file-backed, or aliases.
    Skills aliased via :data:`_SKILL_ALIASES_INLINE` are dropped from
    the input set on the assumption their canonical slug is rendered
    elsewhere with the alias noted inline (see ``_slug_with_aliases``).
    """
    aliases_to_drop: set[str] = {
        alias for aliases in _SKILL_ALIASES_INLINE.values() for alias in aliases
    }
    remaining: list[str] = [s for s in slugs if s not in aliases_to_drop]
    remaining_set: set[str] = set(remaining)

    groups: list[tuple[str, list[str]]] = []
    placed: set[str] = set()
    for category, members in _SKILL_CATEGORIES:
        in_category = [s for s in members if s in remaining_set]
        if in_category:
            groups.append((category, in_category))
            placed.update(in_category)

    if tags_for is not None:
        derived: dict[str, list[str]] = {}
        for slug in remaining:
            if slug in placed:
                continue
            tags = {t.strip().lower() for t in (tags_for(slug) or [])}
            for tag, group in _TAG_GROUPS:
                if tag in tags:
                    derived.setdefault(group, []).append(slug)
                    placed.add(slug)
                    break
        by_name = {name: members for name, members in groups}
        for _tag, group in _TAG_GROUPS:
            extra = derived.pop(group, None)
            if not extra:
                continue
            if group in by_name:
                by_name[group].extend(sorted(extra))
            else:
                groups.append((group, sorted(extra)))
                by_name[group] = groups[-1][1]

    uncategorised = [s for s in remaining if s not in placed]
    return groups, uncategorised


def _skill_tags(slug: str) -> list[str]:
    """A file-backed skill's ``tags:`` frontmatter (``[]`` for synth
    skills or no frontmatter) — the second-layer catalogue axis."""
    if slug in SkillHandler._SYNTHESIZED_SKILLS:
        return []
    text = _load_skill(slug)
    if text is None:
        return []
    return list(parse_frontmatter(text).tags or [])


#: Score pinned on a skill whose title / H1 contains the full query
#: phrase — above any cosine similarity so the obvious intent match
#: ("how do I cite a paper" → precis-cite-paper-help) leads the results.
_TITLE_MATCH_SCORE = 1.5

#: gr575142: the gr259665 DF==1 rare-identity bypass earns the full
#: ``_TITLE_MATCH_SCORE`` pin only on a short query — measured rank-1
#: precision is ~85% at ≤3 content tokens and falls under 60% on longer
#: ones, where one rare word is usually just a stray token among many
#: on-topic ones. Past this many tokens the bypassed row scores as
#: ordinary word overlap instead (see the title-boost block in
#: :meth:`SkillHandler.search`).
_RARE_PIN_MAX_QTOKENS = 4

#: gr496170 (rerank-after-top-k): on a default-page, non-verbatim search
#: the rendered menu stops at the first row scoring below this fraction
#: of the top score — a dominant top hit makes the tail menu bloat the
#: agent would only ``get()`` anyway. Conservative enough that an
#: equal-score tie cluster can never trip it.
_GAP_CUT_RATIO = 0.6

#: gr575145: a query token that *is* a served slug (``precis-status`` in
#: ``precis-status served_sha``) pins that skill above everything — the
#: caller literally typed its id, a stronger intent signal than any word
#: overlap. Comfortably above the title-boost ceiling
#: (``_TITLE_MATCH_SCORE`` + ~2 for all-compound identity) so the named
#: slug always leads; being ``>= _TITLE_MATCH_SCORE`` also keeps the
#: gr496170 gap cut off the page.
_SLUG_MATCH_SCORE = 3 * _TITLE_MATCH_SCORE


class _SkillSearchRow:
    """Per-slug merged hit for the search response.

    Pure presentation glue — the search method builds these from
    semantic + lexical streams, deduplicates by slug (keeping the
    higher-scoring source), then renders them in score order. Kept
    as a plain class instead of a dataclass to avoid pulling extra
    decorators in the hot path of a search call.

    The ``section`` and ``snippet`` columns surface separately so the
    TOON render lets an agent see which H2 a hit lives under and the
    matched text in independent columns — round-2 picky reviewer
    flagged the previous ``score · heading\\n  snippet`` blob as
    monolithic.
    """

    __slots__ = ("score", "section", "slug", "snippet", "source")

    def __init__(
        self,
        *,
        slug: str,
        score: float,
        source: str,
        section: str,
        snippet: str,
    ) -> None:
        self.slug = slug
        self.score = score
        self.source = source
        self.section = section
        self.snippet = snippet


def _addressable_chunk_idx(hit: SearchHit) -> int | None:
    """Resolve ``hit`` to a valid ``slug~N`` chunk index, or ``None``.

    ``hit.chunk_idx`` is the hit's position in the *embedded* chunk
    list, which — when the index was built ``with_body_aliases=True``
    (see :mod:`precis.skill_index.chunker`) — holds every structural
    section first, then non-structural twins (``body_only``,
    ``heading_only``, ``question_only``) appended after. That position
    is directly usable as ``~N`` only for a ``variant="structural"``
    hit: ``get(kind='skill', id='slug~N')`` addresses
    ``chunk_by_h2(text)`` (structural chunks only, no aliases — see
    :meth:`SkillHandler._render_skill_chunks`), so a twin's raw
    ``chunk_idx`` overruns that range and would 400.

    Twins share their heading text with a real structural chunk (see
    the chunker's alias-group docstring), so resolve them by heading
    match against the structural-only chunking instead. A
    ``question_only`` twin has no heading (``""``) — those match no
    single section, so they resolve to ``None`` (no address shown).
    gr259666: the caller previously discarded ``chunk_idx`` entirely,
    leaving the search table's section column with no copy-pasteable
    id — an agent that pasted the heading text into ``id='slug~Heading'``
    got a ``BadInput`` (``_SKILL_ID_RE`` requires ``~\\d+``).
    """
    if hit.variant == "structural":
        return hit.chunk_idx
    if not hit.heading:
        return None
    text = _load_skill(hit.slug)
    if text is None:
        return None
    # The index is built over the write-scope render (gr512233), so a
    # twin hit's heading is already marker-stripped — resolve it
    # against the same render or a ``{write}``-marked section would
    # never match. Chunk indices are render-invariant either way.
    text = scope_render(text, "write")[0]
    heading = strip_heading_mark(hit.heading)
    for i, chunk in enumerate(chunk_by_h2(text)):
        if chunk.heading == heading or heading in chunk.aliases:
            return i
    return None


def _semantic_row(hit: SearchHit) -> _SkillSearchRow:
    """Build a row from a semantic hit, normalising heading + snippet.

    Display anchor for the ``section`` column depends on the hit's
    chunk variant: a ``heading_only`` hit already carries the right
    heading text (it *is* the heading), so the plain ``hit.heading``
    path covers it. A ``question_only`` hit has no heading at all — it
    matched a front-matter question, not any one section — so its
    anchor is the skill's title instead of a blank cell, and the
    result reads as "this skill" rather than a weird empty section.

    When the hit resolves to a real structural chunk (see
    :func:`_addressable_chunk_idx`), the anchor is prefixed with
    ``~N`` so the column doubles as a copy-pasteable
    ``get(kind='skill', id='slug~N')`` address (gr259666).
    """
    # ``{write}`` is authoring markup, never output: strip it from the
    # row heading even if a stale raw-text index built it (gr512233).
    section = strip_heading_mark(hit.heading or "")
    if hit.variant == "question_only":
        section = _skill_title(hit.slug) or hit.slug
    idx = _addressable_chunk_idx(hit)
    if idx is not None:
        section = f"~{idx} — {section}" if section else f"~{idx}"
    return _SkillSearchRow(
        slug=hit.slug,
        score=hit.score,
        source="semantic",
        section=section,
        snippet=(hit.snippet or "").strip(),
    )


def _pin_section_idx(
    slug: str, qtokens: set[str], existing: _SkillSearchRow | None
) -> int | None:
    """Structural chunk index a title pin should point at, or ``None``.

    Same resolution :func:`_title_pin_section` performs, returned as the
    raw ``~N`` index so the fused ``queries=`` form (gr568491) can key
    the pin row by ``(slug, idx)`` and fuse it with semantic/lexical
    rows for the same section. ``None`` = "title match" (no section
    claims the pin) or an identity-only pin against a synth skill.
    """
    if existing is not None and existing.section.startswith("~"):
        m = re.match(r"~(\d+)", existing.section)
        return int(m.group(1)) if m is not None else None
    text = _load_skill(slug)
    if text is None:
        return None
    text = scope_render(text, "write")[0]
    best: tuple[int, int] | None = None
    for i, chunk in enumerate(chunk_by_h2(text)):
        overlap = len(qtokens & set(_content_tokens(chunk.text)))
        if best is None or overlap > best[0]:
            best = (overlap, i)
    if best is None or best[0] == 0:
        return None
    return best[1]


def _title_pin_section(
    slug: str, qtokens: set[str], existing: _SkillSearchRow | None
) -> str:
    """Section handle for a title-pinned row (gr520283).

    A bare "title match" label lands the agent on the whole folded
    card; the pin means the query names the skill, not which section
    of it answers the question. Reuse the merged semantic row's
    ``~N`` handle when one exists (it already carries the best
    section), else pick the structural chunk with the most query-
    token overlap — a lexical stand-in when the index is cold.
    ``"title match"`` is the fallback when no chunk overlaps at all
    (an identity-only pin, e.g. a DF==1 bypass).
    """
    if existing is not None and existing.section.startswith("~"):
        return existing.section
    idx = _pin_section_idx(slug, qtokens, None)
    if idx is None:
        return "title match"
    text = _load_skill(slug)
    text = scope_render(text, "write")[0] if text is not None else ""
    chunks = chunk_by_h2(text) if text else []
    heading = (
        strip_heading_mark(chunks[idx].heading)
        if idx < len(chunks) and chunks[idx].heading
        else ""
    )
    return f"~{idx} — {heading}" if heading else f"~{idx}"


def _line_section_idx(slug: str, preview: str) -> int | None:
    """Structural chunk index whose text contains ``preview``, or ``None``.

    Attributes a lexical hit to a section for the fused ``queries=``
    form (gr568491): ``_lexical_hits`` scores a whole skill body, and
    the row's preview line names where the match lives. Both sides are
    normalised the same way the substring leg matched them
    (:func:`_norm_for_substr`), and the lookup runs on the write-scope
    render, the same text the preview was cut from. ``None`` when the
    skill is synth (no file) or the preview can't be placed — the row
    then renders as a whole-skill hit.
    """
    if not preview:
        return None
    text = _load_skill(slug)
    if text is None:
        return None
    text = scope_render(text, "write")[0]
    needle = _norm_for_substr(preview)
    if not needle:
        return None
    for i, chunk in enumerate(chunk_by_h2(text)):
        if needle in _norm_for_substr(chunk.text):
            return i
    return None


def _fused_phrase_key(phrase: str) -> str:
    """Near-identity key for a phrasing — case/punctuation-insensitive."""
    return re.sub(r"[\W_]+", " ", phrase.casefold()).strip()


#: Identity of one fused section row: the skill slug plus the structural
#: chunk index (``slug~N`` target), or ``None`` for a whole-skill row (a
#: ``question_only`` twin, an unplaceable lexical hit, an identity pin).
_SectionKey = tuple[str, int | None]


_RankedSection = tuple[_SectionKey, _SkillSearchRow, str]


def _section_handle(key: _SectionKey) -> str:
    slug, idx = key
    return f"{slug}~{idx}" if idx is not None else slug


def _fence_fused_sections(
    legs: list[list[tuple[_SectionKey, _SkillSearchRow]]],
) -> tuple[list[list[tuple[_SectionKey, _SkillSearchRow]]], set[str]]:
    """Apply read scope to section identities and their preview evidence."""
    if current_scope() != "read":
        return legs, set()

    rendered: dict[str, tuple[str, frozenset[str], list[Chunk]]] = {}
    hidden: set[str] = set()
    filtered: list[list[tuple[_SectionKey, _SkillSearchRow]]] = []
    for leg in legs:
        kept: list[tuple[_SectionKey, _SkillSearchRow]] = []
        for key, row in leg:
            slug, idx = key
            if _skill_is_write_only(slug):
                hidden.add(slug)
                continue
            if slug not in rendered:
                text = _load_skill(slug) or ""
                body, _ = scope_render(text, "read")
                rendered[slug] = (
                    _norm_for_substr(body),
                    _dropped_section_headings(body),
                    chunk_by_h2(body),
                )
            body_norm, dropped, chunks = rendered[slug]
            if idx is not None and idx < len(chunks) and chunks[idx].heading in dropped:
                hidden.add(slug)
                continue
            snippet = _norm_for_substr(row.snippet.removesuffix("…"))
            if snippet and snippet not in body_norm:
                if row.source == "lexical":
                    hidden.add(slug)
                    continue
                row = _SkillSearchRow(
                    slug=slug,
                    score=row.score,
                    source=row.source,
                    section=row.section,
                    snippet="",
                )
            kept.append((key, row))
        filtered.append(kept)
    return filtered, hidden


def _rank_skill_sections(
    legs: list[list[tuple[_SectionKey, _SkillSearchRow]]],
    *,
    total_rows: int | None = None,
) -> tuple[list[_RankedSection], list[_RankedSection], int]:
    """Reserve each eligible leg winner before filling the fisheye.

    A fourth distinct winner in one skill remains a direct read link
    below the table, preserving the query winner and the three-row cap.
    ``total_rows`` bounds the table (the caller's explicit ``page_size``
    tightens ``_FUSED_TOTAL_ROWS``, gr817802); None means the default.
    """
    if total_rows is None:
        total_rows = _FUSED_TOTAL_ROWS
    totals, sources = reciprocal_rank_fusion(
        (f"q{i}", ((key, row.score) for key, row in rows))
        for i, rows in enumerate(legs, 1)
    )
    best: dict[_SectionKey, _SkillSearchRow] = {}
    for rows in legs:
        for key, row in rows:
            if key not in best or row.score > best[key].score:
                best[key] = row
    order = sorted(
        totals,
        key=lambda key: (
            -totals[key],
            -best[key].score,
            key[0],
            key[1] if key[1] is not None else -1,
        ),
    )
    winners = {rows[0][0] for rows in legs if rows}
    selected: set[_SectionKey] = set()
    per_skill: Counter[str] = Counter()
    for key in sorted(order, key=lambda key: key not in winners):
        if len(selected) == total_rows:
            break
        if per_skill[key[0]] < _FUSED_ROWS_PER_SKILL:
            selected.add(key)
            per_skill[key[0]] += 1
    ranked = [(key, best[key], ",".join(sources[key])) for key in order]
    final = [row for row in ranked if row[0] in selected]
    overflow = [row for row in ranked if row[0] in winners - selected]
    return final, overflow, len(order) - len(final) - len(overflow)


def _render_fused_table(
    sections: list[_RankedSection],
    n_queries: int,
    gaps: dict[str, str],
    overflow: list[_RankedSection],
) -> str:
    rows: list[dict[str, str]] = []
    for (slug, idx), row, attribution in sections:
        cell = _fused_section_cell(slug, idx, row)
        if slug in gaps:
            cell += f" [not configured: {gaps[slug]}]"
        rows.append(
            {
                "section": cell,
                "queries": attribution,
                "match": _fused_match_cell(row),
                "keywords": keyword_summary(row.snippet, top_k=5),
                "size": _skill_size_cell(slug),
            }
        )
    noun = "phrasing" if n_queries == 1 else "phrasings"
    body = (
        f"# {len(rows)} section matches across {n_queries} {noun}\n\n"
        + render_agent_table(
            rows, schema=["section", "queries", "match", "keywords", "size"]
        )
    )
    if overflow:
        body += "\n\nAdditional query winners within capped skills:\n" + "\n".join(
            f"- {attribution}: {render_verb('get', 'skill', id=_section_handle(key))}"
            for key, _row, attribution in overflow
        )
    return body


def _fused_section_cell(slug: str, idx: int | None, row: _SkillSearchRow) -> str:
    """The ``section`` table cell for one fused row — copy-pasteable.

    A resolved section renders as ``slug~N — heading`` (the ``slug~N``
    half pastes straight into ``get(kind='skill', id=...)``); a
    whole-skill row renders ``slug — <label>`` (the label is the skill
    title for a question-twin hit, clipped) or the bare slug.
    """
    label = row.section.strip()
    if idx is not None:
        heading = (
            label.split(" — ", 1)[1] if label.startswith("~") and " — " in label else ""
        )
        if not heading and (text := _load_skill(slug)):
            chunks = chunk_by_h2(scope_render(text, "write")[0])
            if idx < len(chunks):
                heading = chunks[idx].heading
        cell = f"{slug}~{idx}"
        return f"{cell} — {heading}" if heading else cell
    if row.source == "lexical" or not label or label == slug or label.startswith("~"):
        return slug
    tail = label if len(label) <= 60 else label[:57].rstrip() + "…"
    return f"{slug} — {tail}"


def _fused_match_cell(row: _SkillSearchRow) -> str:
    """The ``match`` table cell — the row's own evidence label.

    Semantic rows show ``.`` (cosine is the match, already ranked);
    lexical rows carry their honest label from :func:`_lexical_row`
    (``"5 word matches"`` / ``"2 substring hits"``); title/slug pin rows
    say what pinned them.
    """
    if row.source == "semantic":
        return "."
    if row.source == "slug":
        return "named slug"
    if row.source == "title":
        return "title match"
    return row.section


def _passes_fused_floor(row: _SkillSearchRow) -> bool:
    """Apply absolute floors in each evidence regime before fusion."""
    if row.source == "slug":
        return True
    if row.source in ("lexical", "title"):
        return row.score >= _FUSED_LEXICAL_FLOOR
    return row.score >= _SKILL_SEMANTIC_FLOOR


def _normalise_fused_queries(queries: Any, q: str | None) -> list[str] | None:
    """Validate + dedupe the ``queries=`` phrasings into the leg list.

    Returns ``None`` when ``queries=`` was absent — the caller takes the
    ordinary single-q path. Otherwise the legs in order: ``q`` first when
    it carries text, then each ``queries=`` entry that survives
    blank-filtering and near-duplicate folding (first occurrence wins;
    :func:`_fused_phrase_key` folding, so "Store a memory!" and
    "store a memory" are one leg). More than :data:`_FUSED_QUERIES_CAP`
    distinct phrasings is a ``BadInput`` — that many independent subjects
    is what memory's ``batch=`` is for, not one intent rephrased.

    A wholly vacuous ``queries=`` beside a real ``q`` returns ``None``
    (the phrasings add nothing; the plain q search runs); vacuous with no
    ``q`` is a ``BadInput`` — the call carried no question at all.
    """
    if queries is None:
        return None
    if isinstance(queries, str):
        raw: list[Any] = [queries]
    elif isinstance(queries, (list, tuple)):
        raw = list(queries)
    else:
        raise BadInput(
            f'search {{"t": "skill"}}: queries= takes a list of phrasing '
            f"strings, got {type(queries).__name__}",
            next='search {"t": "skill", "queries": ["<goal in your own words>", "<another phrasing>"]}',
        )
    legs: list[str] = []
    seen: set[str] = set()
    has_query_phrase = False
    if q is not None and (q_key := _fused_phrase_key(q)):
        legs.append(q.strip())
        seen.add(q_key)
    for pos, item in enumerate(raw):
        if not isinstance(item, str):
            raise BadInput(
                f'search {{"t": "skill"}}: queries=[{pos}] must be a string, '
                f"got {type(item).__name__}",
                next='search {"t": "skill", "queries": ["<goal in your own words>", "<another phrasing>"]}'
                " — every entry is one "
                "phrasing string",
            )
        phrase = item.strip()
        key = _fused_phrase_key(phrase)
        if not key:
            continue
        has_query_phrase = True
        if key in seen:
            continue
        seen.add(key)
        legs.append(phrase)
    if len(legs) > _FUSED_QUERIES_CAP:
        raise BadInput(
            f'search {{"t": "skill"}}: queries= takes at most '
            f"{_FUSED_QUERIES_CAP} phrasings, got {len(legs)} after "
            "dropping near-duplicates",
            next="queries= is ONE intent in several phrasings, not a batch "
            "— split independent subjects across separate search calls",
        )
    if not has_query_phrase:
        if not legs:
            raise BadInput(
                'search {"t": "skill"}: queries= carried no usable phrasings',
                next='search {"t": "skill", "queries": ["<goal in your own words>"]}',
            )
        return None
    return legs


#: ``search(kind='skill', mode=...)`` values — the cross-kind search
#: modes this kind can honour (``hybrid`` is the default).
_SKILL_SEARCH_MODES = ("hybrid", "semantic", "lexical", "verbatim")

#: Ceiling on a lexical row's score in ``_lexical_row`` — substring
#: counting can never reach a cosine score, so the gap cut normalises
#: by this cap instead of calling every lexical hit "dominated" by any
#: decent semantic top.
_LEXICAL_SCORE_CAP = 0.49

#: Relevance floor on a *semantic* skill hit, as a cosine similarity —
#: ``1 - SEMANTIC_DISTANCE_FLOOR`` (the corpus 0.65 distance cut every
#: chunk-level ``search_hits`` already applies, gr568412). The skill
#: index's ``score`` is a similarity in ``[-1, 1]``, so the same cut
#: reads "keep ``score >= 0.35``" here. Applied in
#: :meth:`SkillHandler._ranked_rows` *before* the per-slug merge — a
#: sub-floor row must drop before it can evict a valid lexical row for
#: the same slug. Lexical/title/slug-pin rows carry their own match
#: evidence and are never floored.
_SKILL_SEMANTIC_FLOOR = 1.0 - SEMANTIC_DISTANCE_FLOOR

# ── gr568491: the fused queries= form ─────────────────────────────────
#
# ``search(kind='skill', args={'queries': [...]})`` — several goal
# phrasings in the caller's own words, one ranked section-level index.
# Distinct from memory's ``batch=`` (independent subjects, labelled
# envelope, concatenated post-render): the phrasings here share one
# intent, so their rows fuse (RRF) before render.

#: Cap on ``queries=`` phrasings after near-duplicate folding. Tighter
#: than paper's ``_BROAD_LEG_CAP`` (8): skill rows are sections, not
#: blocks, and ≤5 phrasings already covers "one intent in the caller's
#: own words" — more smells like independent subjects, which is what
#: memory's ``batch=`` is for.
_FUSED_QUERIES_CAP = 5

#: Fisheye caps on the fused render: at most this many section rows per
#: skill and this many rows overall. "Never a page": a wider set narrows
#: by section (``id='slug~N'`` / ``id='slug/toc'``), not by page turn.
_FUSED_ROWS_PER_SKILL = 3
_FUSED_TOTAL_ROWS = 20

#: Four terms of overlap (counting compounds twice) or a verbatim match.
#: The skill-eval probes retain all 78 named lexical hits at this floor.
#: Two- and three-term overlaps occur on off-target skills in those probes.
_FUSED_LEXICAL_FLOOR = 0.18


def _lexical_row(
    slug: str, count: int, preview: str, *, verbatim: bool, compounds: int = 0
) -> _SkillSearchRow:
    """Build a row from a lexical hit — verbatim phrase or word overlap.

    ``count`` is the honest signal count for its kind: occurrences of the
    whole query for a ``verbatim`` hit, or number of matched query words
    for a word-overlap hit. The ``section`` column labels which, so the
    number never reads as "substring occurrences" when no substring
    matched. Both map to a ``[0.0, 0.5)`` score so lexical ranks below a
    genuine semantic hit, and a verbatim hit is floored above every
    word-overlap hit (a literal phrase match beats a bag-of-words one).

    ``compounds`` is how many of the matched words are unsplit compounds
    — hyphenated (``child-failed-parked``) or snake_case
    (``served_sha``) — each counts as an extra word for scoring, so the
    specific term outweighs its generic parts.
    """
    if verbatim:
        score = min(_LEXICAL_SCORE_CAP, 0.30 + count / 50.0)
        label = f"{count} substring {'hit' if count == 1 else 'hits'}"
    else:
        score = _word_overlap_score(count, compounds)
        label = f"{count} word {'match' if count == 1 else 'matches'}"
    short = (preview[:160] + "…") if len(preview) > 160 else preview
    return _SkillSearchRow(
        slug=slug,
        score=score,
        source="lexical",
        section=label,
        snippet=short.strip(),
    )


def _word_overlap_score(count: int, compounds: int = 0) -> float:
    """Score for a bag-of-words hit: matched query words + compounds.

    Shared by ``_lexical_row``'s word-overlap leg and the demoted
    long-query rare-identity pin in :meth:`SkillHandler.search`
    (gr575142) — one slope definition for "the query's words are here,
    but nowhere verbatim". Gentle slope so longer queries keep ranking
    headroom (more matched words → higher) instead of saturating the
    cap and tying; always floored below a verbatim hit's 0.30.
    """
    return min(0.29, 0.10 + 0.02 * (count + compounds))


def _norm_score(row: _SkillSearchRow) -> float:
    """Score as a fraction of its own retrieval regime's ceiling.

    Raw scores mix regimes: a semantic cosine can reach ~1.0 while a
    lexical row ceilings at ``_LEXICAL_SCORE_CAP``. Comparing raw
    values would read a 0.4 verbatim hit under a 0.8 semantic top as
    "dominated" when it's really at ~80 % of what lexical matching can
    express — a literal phrase match is a different signal, not a weak
    cosine. Normalising per regime is what makes "the tail clearly
    drops" honest.

    A ``title`` row below ``_TITLE_MATCH_SCORE`` is a demoted
    rare-identity pin (gr575142), scored by :func:`_word_overlap_score`
    on the lexical scale — it normalises by the same cap, else a plain
    word-overlap top reads its tail as "dominated" (gr830685). Full
    pins can't reach a cut page: the cut only runs when the top row
    scores under ``_TITLE_MATCH_SCORE``.
    """
    return row.score / (
        _LEXICAL_SCORE_CAP if row.source in ("lexical", "title") else 1.0
    )


def _gap_cut_index(rows: list[_SkillSearchRow]) -> int:
    """First index where the score tail clearly drops below the top hit.

    ``rows`` is the score-sorted page head (search passes the top 10);
    comparisons use ``_norm_score`` so a regime's own scale decides.
    Demoted ``title`` rows normalise on the lexical scale.
    Returns the keep-count for the rendered menu: ``len(rows)`` when
    nothing clearly dominates — an equal-score tie cluster can't satisfy
    the ratio, and a non-positive top score has no dominance to measure
    against. Never returns less than 1 (the top hit always renders).
    """
    if len(rows) < 2 or rows[0].score <= 0:
        return len(rows)
    floor = _GAP_CUT_RATIO * _norm_score(rows[0])
    return next(
        (i for i in range(1, len(rows)) if _norm_score(rows[i]) < floor),
        len(rows),
    )


def _intent_pin_rows(
    q: str, *, mode_norm: str, merged: dict[str, _SkillSearchRow]
) -> set[str]:
    """Title / family-root / named-slug intent pins, written into ``merged``.

    Returns the slugs this call pinned or promoted — the fused
    ``queries=`` form (gr568491) uses the set to know which rows need
    re-keying onto their resolved section.

    A query whose content words overlap a skill's stated purpose ("how to
    cite a paper, add a citation" → precis-cite-paper-help, whose H2s read
    "## How do I cite a paper?") is an almost-certain intent match — but
    the lexical leg caps such a hit below 0.5 and the per-slug merge drops
    it whenever any (possibly weak) semantic hit shares the slug, so the
    obvious doc sinks below the cut. Pin it to the top by *word overlap*
    against the slug + title + summary + H1 + every H2 header
    (``_skill_title_tokens``). This replaces the older whole-query-
    substring boost, which needed the entire query to appear verbatim in
    title+H1 and so missed reordered / extra-word / punctuated phrasings
    (gr: skill-search discoverability audit 2026-07). Guarded on ≥2
    matched content words and ≥70% coverage so a single common word
    can't promote the catalogue; score carries the overlap so
    higher-overlap titles lead.

    gr259665: the 70% bar defeats a query where a matched identity token
    names this skill and ONLY this skill (catalogue document frequency ==
    1) but the rest of a longer query dilutes coverage below the bar —
    e.g. "taproot help merge repoint demote claim" matches
    precis-taproot-mint-help's title on "merge" (DF==1 catalogue-wide)
    at only 50% coverage. A DF==1 identity token is unambiguous
    regardless of how many other (possibly off-topic) words the query
    carries, so it bypasses the coverage bar. A DF>1 identity word —
    even a moderately common one like "taproot" (shared by three
    sibling skills) — still needs the bar; this is deliberately narrow
    so a merely-uncommon word can't promote a skill the query isn't
    really about, and a ubiquitous word ("help", DF>100) never can.

    gr575142: …but "unambiguous name" is not "the query's subject".
    Transcript review (14-day window) showed a lone rare word
    hard-pinning the wrong skill at rank 1 — "consolidate overlapping
    memories supersede merge" pinned precis-taproot-hub-edit-help on
    "merge" while precis-memory-help sat at rank 5. Precision holds only
    for short queries, so past ``_RARE_PIN_MAX_QTOKENS`` a row that
    needed the bypass still enters (the rare word may be the only
    evidence) but scores as plain word overlap — below a strong section
    hit and below ``_TITLE_MATCH_SCORE``, so the gr496170 gap cut no
    longer treats the page as intent-declared either.

    Family-root pin (skill-search audit 2026-10): a query token that
    *is* a family's root slug word — ``cad`` for the ``precis-cad-*``
    group — names the root skill (``precis-cad-help``) even though the
    word is shared by sibling slugs (DF>1, so the gr259665 bypass can't
    fire) and a long query dilutes coverage below the bar. Only the
    root pins, not the siblings, and a word that heads a one-member
    group never qualifies — so a lone common word still can't promote
    an unrelated skill.

    gr575145: a query token that *is* a served slug — file-backed,
    synthesised (``precis-status`` has no file body, so no hit stream
    can ever surface it) or a registered served alias — names the skill
    verbatim. Pin it first; nothing is a stronger intent signal, and
    the pin lands even when the named skill carries none of the query's
    other words.

    Shared by :meth:`SkillHandler._ranked_rows` (single-q search) and
    the fused ``queries=`` form (gr568491), which runs one leg per
    phrasing. In the fused form these rows are the title/slug regime:
    strong pins pass the floor directly. Demoted pins must clear the
    same floor as other word-overlap hits.
    """
    qtokens = set(_content_tokens(q))
    pinned: set[str] = set()
    if not qtokens or mode_norm not in ("hybrid", "lexical"):
        return pinned
    single = len(qtokens) == 1
    all_slugs = _list_skills()
    # Per-skill identity/section token pools, computed once so this same
    # pass also builds the catalogue-wide identity document-frequency map
    # the rare-token bypass needs (gr259665) — one pass over ~150 skills,
    # not one per query token.
    title_tokens: dict[str, tuple[frozenset[str], frozenset[str]]] = {
        slug: _skill_title_tokens(slug) for slug in all_slugs
    }
    ident_df: Counter[str] = Counter()
    for ident, _sections in title_tokens.values():
        ident_df.update(ident)
    family_roots = _family_root_slugs(all_slugs)

    for slug in all_slugs:
        ident, sections = title_tokens[slug]
        matched = qtokens & (ident | sections)
        ident_matched = qtokens & ident
        coverage = len(matched) / len(qtokens)
        # Fire only when the query names this skill's subject (≥1
        # identity token) AND — for multi-word queries — ≥70% of its
        # content words land somewhere in title/headers. So "cite a
        # paper" pins precis-cite-paper-help, not every skill that
        # mentions a citation in some section; a lone "gripe" still
        # pins precis-gripe-help off its identity. Score by identity
        # coverage so the named skill leads; the tiny full-coverage
        # term only breaks ties among equal identity.
        if not ident_matched:
            continue
        rare_identity_hit = any(ident_df[t] == 1 for t in ident_matched)
        family_root_hit = any(family_roots.get(t) == slug for t in ident_matched)
        barred = len(matched) < 2 or coverage < 0.7
        if not single and not rare_identity_hit and not family_root_hit and barred:
            continue
        # An unsplit compound identity token — hyphenated
        # (``child-failed-parked``) or snake_case (``served_sha``) in a
        # title/H1 — counts double: the specific compound outweighs its
        # generic parts.
        ident_weight = len(ident_matched) + sum(
            1 for t in ident_matched if "-" in t or "_" in t
        )
        boost = _TITLE_MATCH_SCORE + ident_weight / len(qtokens) + 0.01 * coverage
        # A row that got in *only* on the rare-identity bypass — barred,
        # not family-root, long query — demotes to word overlap
        # (gr575142). ``matched`` counts title+header words, the same
        # evidence a lexical row would cite.
        if (
            rare_identity_hit
            and not family_root_hit
            and barred
            and len(qtokens) > _RARE_PIN_MAX_QTOKENS
        ):
            boost = _word_overlap_score(
                len(matched),
                sum(1 for t in matched if "-" in t or "_" in t),
            )
        existing_row = merged.get(slug)
        if existing_row is None or existing_row.score < boost:
            # New or promoted: the winning signal is now the
            # title/identity match, so overwrite the display
            # section/snippet too (not just the score) — else a promoted
            # row keeps a stale "N word matches" label.
            merged[slug] = _SkillSearchRow(
                slug=slug,
                score=boost,
                source="title",
                section=_title_pin_section(slug, qtokens, existing_row),
                snippet=_skill_title_text(slug).strip(),
            )
            pinned.add(slug)

    for slug in _slugs_named_in_query(qtokens, set(all_slugs)):
        existing_row = merged.get(slug)
        if existing_row is not None and existing_row.score >= _SLUG_MATCH_SCORE:
            continue
        merged[slug] = _SkillSearchRow(
            slug=slug,
            score=_SLUG_MATCH_SCORE,
            source="slug",
            section=_title_pin_section(slug, qtokens, existing_row),
            snippet=(
                SkillHandler._SYNTHESIZED_SKILLS.get(slug) or _skill_title_text(slug)
            ).strip(),
        )
        pinned.add(slug)
    return pinned


class SkillHandler(Handler):
    spec: ClassVar[KindSpec] = KindSpec(
        kind="skill",
        title="Skill",
        description=(
            "Agent skill - markdown documentation served from the "
            "package data dir. Read-only; ships with code."
        ),
        supports_get=True,
        supports_search=True,
        supports_put=False,
        supports_search_hits=True,
        is_numeric=False,
        id_required=False,
        placement="system",
        # Skills are package files. On a copied database the handler reads
        # no old content table: see ``_copied_database`` below.
        uses_legacy_content=False,
    )

    #: Written for the old route's arguments; on a copied database the
    #: content route takes them the same way (``Handler.legacy_arguments``).
    legacy_arguments: ClassVar[bool] = True

    #: A skill's own view (body, ``~N`` section, ``/toc``) stamps the lazily
    #: minted anchor ref's ``last_recalled_at`` (``Store._touch_skill_recalled``).
    #: Search hits never stamp.
    stamps_recall: ClassVar[bool] = True

    #: Special slugs synthesised at runtime rather than served from a
    #: markdown file.  Maps slug → one-line description used in the
    #: index view.  The actual rendering dispatches via ``_render_<slug
    #: stem>``: ``precis-help`` → ``_render_help``, ``precis-status``
    #: → ``_render_status``.
    #:
    #: Adding a synthesised skill is one entry here plus one render
    #: method.  All other gates (availability-gap, index, prompt
    #: enumeration) discover the slug through this dict.
    #: ``get(id='<slug>', q='…')`` is find-in-ref (gr486840): scans the
    #: served skill body line by line; ``id=None`` keeps its older
    #: meaning (delegate to ``search``).
    supports_find_in_ref = True

    _SYNTHESIZED_SKILLS: ClassVar[dict[str, str]] = {
        "precis-help": ("active kinds + verbs (auto-generated from this server)"),
        "precis-status": ("build + runtime + DB + optional-dependency probe"),
        "precis-toc": ("table of contents - every skill with a one-line summary"),
        "toc": ("alias for precis-toc"),
    }

    #: Synth slugs that map to the same renderer as another synth slug.
    #: Avoids duplicating ``_render_*`` methods for short aliases like
    #: ``toc`` → ``precis-toc``. Keys and values are slugs from
    #: :data:`_SYNTHESIZED_SKILLS`.
    _SYNTH_ALIASES: ClassVar[dict[str, str]] = {
        "toc": "precis-toc",
    }

    #: Backwards-compat alias for the original single-slug attribute.
    #: Tests and the old availability-gap path reference this name; the
    #: new code paths consult ``_SYNTHESIZED_SKILLS`` directly.
    _SYNTHESIZED_SLUG: ClassVar[str] = "precis-help"

    def __init__(self, *, hub: Hub, worktrees: WorktreeRegistry | None = None) -> None:
        # The skill handler is file-backed: markdown under
        # ``precis.data.skills`` plus synthesised meta-skills. The
        # hub itself is only needed for ``precis-help`` / ``precis-
        # status`` rendering, and that reference is planted on
        # ``self.hub`` by :meth:`Handler._register_with` immediately
        # after this ``__init__`` returns — so we intentionally do
        # no work here. Accepting ``hub=`` keeps the boot-loop
        # kw-args shape uniform across every handler.
        #
        # On a copied database the old content tables are frozen: the
        # skill anchors (usage, open concerns, the AUDIT:stale tag) read
        # as absent, and the features that only they answer refuse by
        # name (``_refuse_on_copy``). Read once, like the python kind.
        self._copied_database = getattr(hub, "copied_database", False) is True

        # Git-worktree roots for previewing unlanded skills
        # (gr541511): the same ``WorktreeRegistry`` discovery the
        # ``python``/``md`` kinds use (shared
        # ``PRECIS_PYTHON_WORKTREES`` spec). ``None`` when the spec is
        # unset — ``wt-<tree>`` ids then fail with a clear NotFound.
        self.worktrees = worktrees

        # TTL cache for the ``precis-status`` sections that cost DB
        # round-trips, subprocesses or imports on a cold process
        # (gr541005: the first get measured 82 s server-side).
        # ``_status_lock`` guards only ``_status_locks`` and
        # ``_status_warm_started`` — computes run under one lock per
        # section key, so a slow cold probe never blocks a section
        # that is already warm.
        self._status_cache: dict[str, tuple[float, Any]] = {}
        self._status_lock = threading.Lock()
        self._status_locks: dict[str, threading.Lock] = {}
        self._status_warm_started = False
        # Injectable for tests; cache expiry is measured against it.
        self._status_clock: Callable[[], float] = time.monotonic

        # Lazy-built embedded index over ``precis.data.skills/*.md``
        # — populated on the first ``search()`` call so cold start
        # stays cheap. Falls back to substring search when no
        # embedder is wired (see :meth:`_get_index`).
        self._index: FileCorpusIndex | None = None

        # Memoised view='toc' render per (slug, scope). Skill files
        # are static disk content for the life of the process, so
        # one DP+KeyBERT pass per (slug, scope) is enough — the
        # per-request renderer in ``utils/toc.py`` is expensive
        # (~hundreds of ms on a dozen-chunk skill) and was being
        # re-run on every ``get(kind='skill', id='X/toc')``. The
        # paper handler already cut over to the db-backed renderer
        # (F20, the discovery layer's successor) but the skill handler still
        # uses the on-demand path; caching avoids the worst-case
        # cost without a schema change for skills.
        # gr512233: the cache key gained the connection scope —
        # ``(slug, chunk_scope, 'read'|'write')``. Without it a toc
        # rendered under one scope would serve under the other.
        # gr541511: and the worktree root — a ``wt-x/`` corpus's toc
        # must not serve as the same slug's packaged toc.
        self._toc_cache: dict[
            tuple[str, tuple[int, int] | None, str, str | None], str
        ] = {}

    # ── get ────────────────────────────────────────────────────────

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(id='<slug>', q='…')`` — matching passages inside one skill.

        Scans the served body (includes expanded). A synthesized slug
        (``precis-toc`` …) scans its rendered body instead; ``id=None``
        keeps ``get``'s older delegation to ``search`` (gr486840).
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        # The dispatcher routes ``get``+``q`` here ahead of ``get``'s
        # own list door, so a batch find arrives as a list in this
        # shape — the same per-id fan-out ``_get_batch`` gives a view.
        if isinstance(id, (list, tuple)):
            return self._get_batch(list(id), view=view, q=q)
        if id is None:
            if view is not None:
                raise BadInput(
                    "view= doesn't combine with a bare-q get — the q is a "
                    "search query here",
                    next=f"{render_verb('search', 'skill', q=str(q).strip())}",
                )
            if q is None or not str(q).strip():
                return self._render_index()
            return self.search(q=str(q).strip())
        find_preflight(kind="skill", id=id, view=view, q=q)
        s = str(id).strip()
        head, sep, rest = s.partition("/")
        corpus: dict[str, str] | None = None
        if sep and self._worktree_alias_claimed(head):
            corpus = self._worktree_corpus(head)
            s = rest
        slug = s.split("~", 1)[0].split("/", 1)[0]
        if s != slug:
            raise BadInput(
                "find-in-ref covers the whole skill body — selectors and "
                "view paths don't combine with q=",
                next=f"{render_verb('get', 'skill', id=slug, q=str(q).strip())}",
            )
        if not _SLUG_RE.match(slug):
            raise BadInput(
                f"invalid skill slug: {slug!r}",
                next="skill slugs are lowercase letters/digits/hyphens",
            )
        text = _load_skill(slug, corpus=corpus)
        if text is None:
            alias_target = _serve_fallback(slug, corpus)
            if alias_target is not None:
                text = _load_skill(alias_target, corpus=corpus)
                slug = alias_target
        if text is None and slug in self._SYNTHESIZED_SKILLS:
            # Synthesized skills have no file body; scan what get renders.
            text = self.get(id=slug).body
        if text is None:
            next_lines: list[str] = []
            if (repo_dev := self._repo_dev_skill_next(slug)) is not None:
                next_lines.append(repo_dev)
            next_lines += [
                'search {"t": "skill", "q": "<what you want to do>"}',
                (
                    "skills ship with the server build — a slug merged "
                    "on main but not yet deployed raises this same "
                    'error; get {"path": "skill/get", "id": "precis-status"} shows '
                    "the running build"
                ),
            ]
            raise NotFound(
                f"skill {slug!r} not found",
                next=next_lines,
            )
        # Same filter the whole-skill serve applies (gr512233): a
        # read-scope find must not quote a fenced write recipe, and
        # markers strip under write scope too.
        conn_scope = current_scope()
        if conn_scope == "read" and parse_frontmatter(text).scope == "write":
            text = _write_only_stub(slug)
        else:
            text, _ = scope_render(text, conn_scope)
        display = f"{head}/{slug}" if corpus is not None else slug
        bodies = []
        cursor = 0
        starts = []
        for i, chunk in enumerate(chunk_by_h2(text)):
            first_line = chunk.text.splitlines()[0]
            start = max(cursor, text.find(first_line, cursor))
            starts.append(start)
            bodies.append(
                SimpleNamespace(
                    ord=i,
                    text=chunk.text,
                    heading=chunk.heading,
                    meta={"line_start": text.count("\n", 0, start) + 1},
                    chunk_kind="body",
                )
            )
            cursor = start + len(first_line)
        for i, body in enumerate(bodies):
            end = starts[i + 1] if i + 1 < len(starts) else len(text)
            body.text = text[starts[i] : end]
        return find_response(
            kind="skill",
            display=display,
            chunks=bodies,
            q=str(q).strip(),
            context=context,
            chunk_label=lambda c: f"{display}~{c.ord} {c.heading}".rstrip(),
        )

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """``get(kind='skill', id=…, extent=…)`` — the ladder, corpus-aware.

        Overrides :meth:`precis.protocol.Handler.eye`: the packaged-corpus
        default can't honour the two resolutions every other skill path
        takes (gr568808 review). A ``<wt-alias>/<slug>`` id renders that
        tree's corpus (gr541511 — the ``extent='verbatim'`` call every
        rooted index serve and serve stub advertises); a served alias
        resolves inside the renderer like on ``get`` (gr524267), as does
        the gr512233 read-scope write fence. ``render_eye`` never touches
        the store for ``sk:`` handles, so a store-less hub is fine.
        """
        from precis.handlers._eye import EYE_NEXT
        from precis.utils.eye_render import (
            _SKILL_HANDLE_PREFIX,
            RingFilter,
            parse_extent,
            render_eye,
        )

        s = str(id).strip() if id is not None else ""
        if not s:
            raise BadInput("the skill eye needs id=<slug>", next=EYE_NEXT)
        head, sep, rest = s.partition("/")
        synth = rest if sep and self._worktree_alias_claimed(head) else s
        if synth in self._SYNTHESIZED_SKILLS:
            # A synthesised skill has no file for the ladder to cut and
            # its body is one short live page: serve it whole, whatever
            # the rung, rather than refuse a call the tool texts advertise
            # (``extent: verbatim`` on ``precis-status``). The arguments
            # are still checked like any skill's: nothing is dropped
            # silently.
            try:
                parse_extent(extent)
                RingFilter.parse(ring)
            except ValueError as e:
                raise BadInput(str(e), next=EYE_NEXT) from e
            if q is not None and str(q).strip():
                raise BadInput(
                    f"synthesised skill {synth!r} has no link ring to expand with q=",
                    next=EYE_NEXT,
                )
            return self.get(id=synth)
        corpus: dict[str, str] | None = None
        if sep and self._worktree_alias_claimed(head):
            corpus = self._worktree_corpus(head)
        try:
            body = render_eye(
                self._anchor_store(),
                f"{_SKILL_HANDLE_PREFIX}{s}",
                extent,
                q=q,
                ring=ring,
                corpus=corpus,
            )
        except BadInput:
            raise
        except ValueError as e:
            raise BadInput(str(e), next=EYE_NEXT) from e
        return Response(body=body)

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        full: bool = False,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
        by: str | None = None,
        category: str | None = None,
        have: str | None = None,
        # ``args={'max_bytes': N}`` — the caller's stated read bound on a
        # batch of ids (gr676312); pages the per-id blocks in ``_get_batch``
        # at the stated size and rides the ``next:`` continuation.
        # Declared (not swallowed by ``**_kw``) so the args= extras gate
        # passes it.
        max_bytes: int | str | None = None,
        # Lines around each find-in-ref match (``id`` + ``q``). The old
        # route sends ``get`` + ``q`` to :meth:`find_in_ref` itself; the
        # content route of a copied database comes through here.
        context: Any = None,
        **_kw: Any,
    ) -> Response:
        # A literal ``args=`` dict can only arrive by bypassing dispatch:
        # the dispatcher flattens ``args={'k': v}`` into top-level kwargs
        # upstream (or forwards it whole to a handler that declares an
        # ``args`` param — this one doesn't). In ``**_kw`` it would drop
        # silently, which is how a handler-level test calling
        # ``skill.get(id='toc', args={'family': 'x'})`` exercised nothing
        # (gr514727).
        if "args" in _kw:
            raise BadInput(
                "skill.get takes no args= dict: dispatch flattens "
                '"k": "<v>" into kwargs before the handler runs',
                next='pass the key as a kwarg — get {"path": "skill/get", "id": "toc", '
                '"family": "x"} — or exercise the args= path through dispatch',
            )
        # find-in-ref (gr486840): ``q`` on a concrete id is the shared
        # find; ``id=None`` keeps its older meaning below (delegate to
        # ``search``). Eye views keep their own ``q`` (ring expansion).
        from precis.handlers._eye import is_eye_view

        if q is not None and not is_eye_view(view):
            return self.find_in_ref(id=id, view=view, q=q, context=context)
        # Round-2 picky 2026-05-30: ``get(kind='skill', q='reading a
        # paper')`` previously dropped ``q=`` and returned the grouped
        # index — agents searching by topic via ``get`` got a flat
        # category list when they wanted ranked matches. Delegate to
        # ``search`` so the verbs converge on the obvious intent.
        if view == "usage":
            return self._render_usage(family=family)
        # ``id=[...]`` is the batch form (gr665340 — before this door a
        # list fell into ``str(id)`` and its repr parsed as one
        # unparseable slug, so the refusal never named the real
        # problem). ``q`` rides along as a per-element find-in-ref.
        if isinstance(id, (list, tuple)):
            return self._get_batch(list(id), view=view, q=q, max_bytes=max_bytes)
        if id is None and q is not None and q.strip():
            return self.search(q=q)
        if id is None or (isinstance(id, str) and id.startswith("/")):
            return self._render_index(tag=tag, tags=tags, kinds=kinds, family=family)

        # gr680237: ``view='full'`` is the announced alias for
        # ``full=True``. Resolve it here, after the batch and no-id
        # doors above: a list id fans out through ``_get_batch`` and
        # each element re-enters this method with ``view='full'`` (the
        # batch's "same spellings as the singleton" contract, gr665340
        # — the first cut intercepted the alias at the top of the body
        # and the batch door then dropped ``full``), while a no-id
        # index read drops ``view=`` like any other view. ``full``
        # only changes the whole-body serve below (rev-stub bypass,
        # index-first bypass), so the ``interpreted:`` banner is added
        # on that path alone — on a ``/toc``, ``~N`` or rulings read
        # it would claim a full read the serve never performed.
        full_view_alias = view == "full"
        if full_view_alias:
            view = None
            full = True

        raw_id = str(id).strip()
        # Worktree root prefix (gr541511): ``<wt-alias>/<slug>`` serves
        # the skill corpus of a git worktree's checkout — the md kind's
        # ``<alias>/<file>`` grammar applied to skills, so an unlanded
        # skill's served render (body, ``~N`` blocks, ``/toc``) is
        # previewable before it ships. ``corpus`` below is ``None`` for
        # the packaged corpus and that tree's ``{slug: raw}`` map under
        # a root. A bare ``wt-<tree>`` id lists the tree's slugs.
        corpus: dict[str, str] | None = None
        root_alias: str | None = None
        head, sep, rest = raw_id.partition("/")
        if sep and self._worktree_alias_claimed(head):
            corpus = self._worktree_corpus(head)
            root_alias = head
            raw_id = rest
        elif not sep and self.worktrees is not None and self.worktrees.owns(raw_id):
            return self._render_worktree_index(raw_id)
        # Parse the id for skill-chunk selector syntax: ``slug~N``,
        # ``slug~A..B``, ``slug/toc``. Same shape as the paper
        # handler's address grammar so the agent's mental model
        # carries across kinds.
        slug, chunk_spec, path_view = _parse_skill_id(raw_id)

        if not _SLUG_RE.match(slug):
            raise BadInput(
                f"invalid skill slug: {slug!r}",
                next="skill slugs are lowercase letters/digits/hyphens",
            )

        # A registered served alias (gr524267) resolves before dispatch
        # so ``<alias>/toc`` and ``<alias>~N`` honour it too — unlike the
        # gr338442 one-hop below, which stays a whole-skill fallback.
        requested_slug = slug
        served_via_alias = _skill_alias_target(slug, corpus)
        if served_via_alias is not None:
            slug = served_via_alias

        # Path view (``slug/toc``) and explicit ``view='toc'`` both
        # render the TOC. Chunk specs ``slug~N`` / ``slug~A..B`` go
        # through the chunk-resolver below.
        effective_view = path_view or view
        # Phase F 2026-05-31: unknown views error with the per-kind
        # accepted list so the agent learns the enum from one
        # round-trip rather than guessing.
        if effective_view is not None:
            accepted = self.accepted_views(id=slug)
            if effective_view not in accepted:
                raise BadInput(
                    f"unknown skill view {effective_view!r}",
                    options=accepted,
                    next=(
                        f"view= for the skill kind accepts: {accepted}; "
                        f"omit view= for the markdown body"
                    ),
                )
        # gr512233 (read-scope-skill-fencing.md slice 1): the connection
        # scope filters what recipes a skill may show. A ``scope: write``
        # front-matter skill is write-only end to end — a read-scope
        # connection gets a stub (title + summary + pointer), on every
        # path (body, ``~N``, ``/toc``, find-in-ref covered below).
        conn_scope = current_scope()
        if conn_scope == "read" and _skill_is_write_only(slug, corpus=corpus):
            return Response(body=_write_only_stub(slug, corpus=corpus))
        if isinstance(chunk_spec, str):
            text = _load_skill(slug, corpus=corpus)
            if text is None:
                raise NotFound(
                    f"skill {slug!r} not found", next='get {"path": "skill/get"}'
                )
            text, _ = scope_render(text, conn_scope)
            display = f"{root_alias}/{slug}" if root_alias else slug
            chunk_spec = _resolve_skill_heading(display, text, chunk_spec)
        if effective_view == "toc":
            return self._render_skill_toc(
                slug, scope=chunk_spec, corpus=corpus, root=root_alias
            )
        if chunk_spec is not None:
            return self._render_skill_chunks(
                slug, chunk_spec, corpus=corpus, root=root_alias
            )

        # Synthesised meta-skills: enumerate active kinds, probe
        # optional deps, …  Each entry in ``_SYNTHESIZED_SKILLS``
        # dispatches to ``_render_<slug-stem>``.
        if slug in self._SYNTHESIZED_SKILLS:
            # Resolve aliases first so e.g. ``toc`` dispatches to the
            # same renderer as ``precis-toc``.
            target = self._SYNTH_ALIASES.get(slug, slug)
            # Strip the ``precis-`` prefix when present; bare slugs
            # (``toc``) dispatch via their whole name. The stem
            # produces ``_render_<stem>`` with hyphens folded to
            # underscores so multi-word stems work too.
            stem = target.split("-", 1)[1] if "-" in target else target
            method_name = "_render_" + stem.replace("-", "_")
            renderer = getattr(self, method_name, None)
            if renderer is None:  # pragma: no cover — registry typo
                raise NotFound(
                    f"synthesised skill {slug!r} has no renderer",
                    next="see SkillHandler._SYNTHESIZED_SKILLS",
                )
            # ``precis-toc`` is the only synth renderer that takes the
            # tag=/kinds= catalogue filter — the others (precis-help,
            # precis-status) render fixed content with no axis to filter.
            if target == "precis-toc":
                return Response(
                    body=renderer(
                        tag=tag,
                        tags=tags,
                        kinds=kinds,
                        family=family,
                        by=by,
                        category=category,
                    )
                )
            return Response(body=renderer())

        text = _load_skill(slug, corpus=corpus)
        if text is None:
            # gr338442: a caller often reasons "there's a `se` kind, so
            # there's a `precis-se-help`" and passes the bare kind/verb
            # name. Before giving up, check the one-hop alias — if it
            # exists, serve it (with a banner naming the redirect) rather
            # than making the caller retry with the fuller slug.
            # ``_serve_fallback`` also covers the registered alias map —
            # unreachable after the early resolution above (an alias that
            # resolved has a file), kept so this block reads complete.
            alias_target = _serve_fallback(slug, corpus)
            if alias_target is not None:
                text = _load_skill(alias_target, corpus=corpus)
                assert text is not None  # _corpus_has just confirmed it
                text = f"(aliased from {slug!r} → {alias_target})\n\n" + text
                slug = alias_target
        if text is None:
            if corpus is not None:
                available = sorted(corpus)
            else:
                available = sorted(_list_skills())
                available.extend(self._SYNTHESIZED_SKILLS)
            # A guessed slug is the common case here (an agent reasons
            # "there's an `se` kind, so there's a `precis-se-help`"), and
            # the useful reply is "did you mean X, else go search" — not
            # a dump of every skill on the build. The full list was the
            # old `options=`: ~160 entries of which one might be right,
            # which is a lot of tokens to say "no". Near-misses first,
            # then `search` as the door for a genuinely unknown topic —
            # search matches on summary/answers text, so it finds a
            # capability whose *slug* the caller could never have
            # guessed, which is exactly the failing case.
            close = difflib.get_close_matches(slug, sorted(available), n=5, cutoff=0.5)
            next_lines: list[str] = []
            if (repo_dev := self._repo_dev_skill_next(slug)) is not None:
                next_lines.append(repo_dev)
            next_lines += [
                (
                    'search {"t": "skill", "q": "<what you want to do>"} — '
                    "it ranks on each skill's summary and its 'answers' "
                    "list, so describe the goal rather than guessing a "
                    'slug; get {"path": "skill/get", "id": "toc"} lists every skill'
                ),
                (
                    "skills ship with the server build — a slug merged "
                    "on main but not yet deployed raises this same "
                    'error; get {"path": "skill/get", "id": "precis-status"} shows '
                    "the running build"
                ),
            ]
            raise NotFound(
                f"skill {slug!r} not found",
                options=close or None,
                next=next_lines,
            )
        if effective_view == "rulings":
            rulings = parse_frontmatter(text).rulings
            return Response(
                body="\n".join(rulings)
                if rulings
                else "No rulings stated; flag missing provenance to Reto."
            )
        if served_via_alias is not None:
            # gr524267: the requested id is a registered alias — name
            # the redirect with the same banner the one-hop uses.
            text = f"(aliased from {requested_slug!r} → {slug})\n\n" + text
        # Client-held rev tag (gr477798): every whole-skill serve ends
        # with ``skill rev <sha8>``; the stub is returned only when the
        # caller echoes the current sha8 via ``have=``. The sha is over
        # the scope-filtered (include-expanded, pre-banner/footer) body
        # — gr512233: a rev minted under ``read`` never stubs a ``write``
        # serve or vice versa, because the two scopes hash different
        # text. No server-side session state: subagents share the
        # parent's MCP session, so a session ledger would stub a
        # reader that never saw the body.
        # ``scope_render`` runs in BOTH scopes: read drops fenced
        # sections, write strips the markers so the serve is
        # byte-identical to the unmarked file.
        text, _dropped = scope_render(text, conn_scope)
        # ``display`` is the id prefix every minted handle in this serve
        # must carry — a worktree-rooted render points its ``~N`` /
        # ``/toc`` / have= lines back at the same root.
        display = f"{root_alias}/{slug}" if root_alias else slug
        body_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rev = body_sha[:8]
        have_s = have.strip() if isinstance(have, str) else ""
        if not have_s:
            outcome = "absent"
        elif have_s == rev:
            outcome = "matched"
        else:
            outcome = "stale"
        log.info("skill serve slug=%s rev=%s have=%s", slug, rev, outcome)
        if outcome == "matched" and not full:
            return self._render_serve_stub(display, text, rev)

        # gr568475: a default whole-skill read over
        # :data:`_SKILL_INDEX_FIRST_BYTES` serves the INDEX — one row per
        # H2 section with its ~N handle, size, heading and targeting
        # questions — instead of a body that truncates at the transport
        # cap with the map at the bottom (the long-first read). Under
        # the threshold the body serves verbatim: one call beats two.
        # ``extent='verbatim'`` (or the deprecated ``full=true``) keeps
        # the body reachable; the rev line below is still minted over the
        # scope-filtered body, so the ``have=`` contract (gr477798) is
        # unchanged.
        index_first = not full and body_bytes(text) > _SKILL_INDEX_FIRST_BYTES
        if index_first:
            # The alias banner (gr338442 / gr524267) prefixes the body —
            # keep it ahead of the index instead of dropping it with the
            # body it introduced.
            if text.startswith("(aliased from"):
                banner, _, body_text = text.partition("\n\n")
                text = banner + "\n\n" + _skill_index_body(display, body_text)
            else:
                text = _skill_index_body(display, text)

        # Banner if this skill is filtered from the index — the agent
        # asked for it explicitly, so we serve it, but we want them
        # to know the recipes inside may not all run on this build.
        # See CRITICAL #3 and MAJOR #6 in the MCP critique.
        gap = _availability_gap(slug, hub=self.hub, corpus=corpus)
        if gap is not None:
            text = f"> **Heads up:** {gap}\n\n" + text
        # ``[[slug]]`` wikilinks render as their full serve command in a
        # whole-skill serve (docs/backlog/skill-graph.md slice 1;
        # documented in precis-addressing-help). The index-first serve
        # skips expansion — its rows are handles and headings, and its
        # next: lines are already full serve commands.
        if not index_first:
            text = _expand_wikilinks(text)
        header = _family_header(slug, corpus=corpus)
        if header:
            text = header + "\n\n" + text
        banner = self._concern_banner(slug)
        if banner:
            text = banner + "\n\n" + text
        # gr499041: the "Active kinds on this build" registry footer is
        # gone — ~450 B of the same list on every serve, and the verb
        # table it pointed at lives on get(kind='skill', id='precis-help')
        # already. The graph footer below keeps per-skill navigation.
        graph_footer = self._graph_footer(slug, corpus=corpus)
        if graph_footer:
            text = text.rstrip() + "\n\n" + graph_footer
        # The misled promo asks once per session per skill — a repeat
        # serve carries the same line for no new information (gr499041;
        # sessionless callers always see it).
        from precis.utils.hint_ledger import was_shown

        # The misled promo's ``link=``/``rel=`` are refused by the
        # text-only gripe channel — a read scope gets the channel-legal
        # ``text=``-only variant (gr512233).
        misled = (
            _MISLED_LINE
            + render_verb(
                "put",
                "gripe",
                text="<what misled you, what is actually true, where you checked>",
                link=f"skill:{slug}",
                rel="raises-concern-about",
            )
            if conn_scope == "write"
            else _MISLED_LINE_READ
            + render_verb(
                "put",
                "gripe",
                text=f"skill {slug}: <what misled you, what is actually true, where you checked>",
            )
        )
        if slug != _GRIPE_GUIDE_SLUG:
            misled += _GRIPE_GUIDE_PTR
        if not was_shown(misled):
            text = text.rstrip() + "\n\n" + misled
        text += f"\n\nskill rev {rev}"
        if index_first:
            # The index IS the map — no fitted-body trailer or outline —
            # but the recovery hint still names the targeted reads a
            # caller can drill into.
            response: Response = Response(
                body=text,
                result_budget_hint=_result_budget_hint(display),
            )
        else:
            response = Response(
                body=text,
                result_budget_hint=_result_budget_hint(display),
                budget_outline=_budget_outline(display, text),
            )
        if full_view_alias:
            from precis.handlers._interpret import interpreted

            return interpreted(
                response,
                ["view='full' read as full=True; prefer extent='verbatim'"],
            )
        return response

    def _get_batch(
        self,
        ids: list[Any],
        *,
        view: str | None,
        q: str | None,
        max_bytes: int | str | None = None,
    ) -> Response:
        """``get(id=[...])``: the single-id read mapped over every id, in
        the order given (gr665340).

        The shared batch path (``_numeric_ref._get_batch``) covers the
        integer-id ref kinds; a skill id is a string, not a ``refs``
        row, so the batch lives here — the same shape ``md`` uses.
        Each element takes the same spellings the singleton form does
        (``slug``, ``slug~N``, ``slug~A..B``, ``slug/toc``,
        ``<wt-alias>/<slug>``); a miss is a one-line ``not found``
        block, never a dropped id or an error for the whole call.
        ``q=`` carries through to each element's find-in-ref. Whole
        blocks page under :func:`batch_view_page_cap` (the explicit-read
        cap, or the caller's stated ``max_bytes`` — gr676312), same as
        the numeric batch's view form — the unread tail is named as the
        ``next:`` call's id list.
        """
        # Lazy import: the store-free handler keeps ``_numeric_ref``
        # (and its psycopg/store chain) out of its module imports —
        # md.py's convention for the same helpers.
        from precis._result_budget import body_bytes, coerce_stated_cap
        from precis.handlers._numeric_ref import BATCH_ID_CAP, batch_view_page_cap

        if not ids:
            raise BadInput(
                "id=[] is empty",
                next='get {"path": "skill/get", "id": ["<slug>"]}',
            )
        # The split hints re-issue the call verbatim — ``view=`` and
        # ``q=`` ride along, same order the batch header prints them.
        if len(ids) > BATCH_ID_CAP:
            batches = []
            for pos in range(0, len(ids), BATCH_ID_CAP):
                params: dict[str, Any] = {"id": ids[pos : pos + BATCH_ID_CAP]}
                if view is not None:
                    params["view"] = view
                if q is not None:
                    params["q"] = str(q).strip()
                if max_bytes is not None:
                    # The cursor must keep the acknowledgement or the next page
                    # would cut back to the frame cap.
                    params["max_bytes"] = max_bytes
                batches.append(render_verb("get", "skill", **params))
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next="; ".join(batches),
            )
        addr: list[str] = []
        for pos, raw in enumerate(ids):
            if isinstance(raw, bool) or not isinstance(raw, (str, int)):
                raise BadInput(
                    f"id[{pos}] must be a skill id string, got {type(raw).__name__}",
                    next='get {"path": "skill/get", "id": ["<slug>"]}',
                )
            a = str(raw).strip()
            if a not in addr:
                addr.append(a)
        stated_cap = coerce_stated_cap(max_bytes) if max_bytes is not None else None
        page_cap = batch_view_page_cap(stated_cap)
        blocks: list[str] = []
        for a in addr:
            try:
                blocks.append(self.get(id=a, view=view, q=q).body)
            except NotFound:
                blocks.append(f"{a}  not found")
        shown: list[str] = []
        used = 0
        for block in blocks:
            if shown and used + body_bytes(block) > page_cap:
                break
            shown.append(block)
            used += body_bytes(block) + 2  # the "\n\n" join
        rest = addr[len(shown) :]
        body = f"# {len(addr)} skill ids (batch"
        if view is not None:
            body += f", view={view!r}"
        if q is not None:
            body += f", q={str(q).strip()!r}"
        body += ")\n\n" + "\n\n".join(shown)
        if rest:
            body += (
                f"\n\n{len(rest)} more — next: "
                f"{render_verb('get', 'skill', id=rest, view=view, q=str(q).strip() if q is not None else None, args={'max_bytes': max_bytes} if max_bytes is not None else None)}"
            )
        return Response(body=body, result_count=len(shown), stated_max_bytes=stated_cap)

    def _render_serve_stub(self, slug: str, text: str, rev: str) -> Response:
        """Stub for a ``have=<rev>`` get() of an unchanged skill (gr477798).

        A cheap section listing plus the one re-fetch line; the caller
        asserted it still holds the body, and ``extent='verbatim'`` is
        the escape hatch if that assertion was wrong (``full=true`` is
        the deprecated spelling — gr568808).
        """
        headings = [c.heading for c in chunk_by_h2(text) if c.heading]
        lines = [f"# {slug} (unchanged)", ""]
        if headings:
            lines.append("## Sections")
            lines.extend(
                f"- {ln}" for ln in _budget_outline(slug, text).split("\n") if "~" in ln
            )
            lines.append("")
        lines.append(
            f"you passed have={rev}: unchanged since you read it. "
            "If you cannot quote this skill now, call "
            f"{render_verb('get', 'skill', id=str(slug), extent='verbatim')}."
        )
        return Response(body="\n".join(lines))

    def _graph_footer(self, slug: str, *, corpus: dict[str, str] | None = None) -> str:
        """Four-line "Next:" footer over the skill graph (slice 1
        surfacing): linked skills, tags, kinds, tree siblings.

        Serve-time assembly only — built from the already-loaded
        corpus text on every call, never baked into a chunk (no
        ``CHUNKER_VERSION`` bump, no embedding pollution). ``""`` for a
        persona skill (docs/backlog/skill-graph.md slice 2: personas
        stay out of toc/footer surfacing — ``invokes_personas`` already
        covers their edge type) or a skill with nothing on any axis.
        """
        raw = _load_skill(slug, corpus=corpus)
        fm = parse_frontmatter(raw or "")
        if fm.flavor == "persona":
            return ""

        graph = _get_skill_graph()
        # gr512233 slice 3: on a read connection the footer must not
        # link a ``scope: write`` skill — following it only serves the
        # stub. One scope verdict per render.
        conn_scope = current_scope()
        rows: list[tuple[str, str]] = []

        neighbours = graph.linked(slug)
        if conn_scope == "read":
            neighbours = tuple(s for s in neighbours if not _skill_is_write_only(s))
        if neighbours:
            capped = neighbours[:_FOOTER_LINK_CAP]
            shown = ", ".join(capped)
            if len(neighbours) > len(capped):
                rows.append(
                    (
                        f"{render_verb('search', 'skill', q=slug)}",
                        f"linked: {shown} (+{len(neighbours) - len(capped)} more)",
                    )
                )
            else:
                rows.append(
                    (f"{render_verb('get', 'skill', id=capped[0])}", f"linked: {shown}")
                )

        if fm.tags:
            rows.append(
                (
                    f"{render_verb('get', 'skill', id='toc', tag=fm.tags[0])}",
                    f"tags: {', '.join(fm.tags)}",
                )
            )

        if fm.kinds:
            rows.append(
                (
                    f"{render_verb('get', 'skill', id='toc', kinds=fm.kinds[0])}",
                    f"kinds: {', '.join(kind_label(k) for k in fm.kinds)}",
                )
            )

        siblings = _tree_siblings(slug)
        if conn_scope == "read":
            siblings = [s for s in siblings if not _skill_is_write_only(s)]
        if siblings:
            shown_siblings = ", ".join(siblings)
            rows.append(
                (
                    f"{render_verb('get', 'skill', id=siblings[0])}",
                    f"see also: {shown_siblings}",
                )
            )

        return render_next_section(rows)

    # ── worktree roots (gr541511) ──────────────────────────────────

    def _worktree_alias_claimed(self, head: str) -> bool:
        """Whether ``head`` names a worktree root position in an id.

        The registry's own ``owns`` decides when one is wired (its
        configured prefix needn't be ``wt``); with no registry a
        ``wt-``-shaped head still claims the slot so the error names
        the missing wiring instead of "unknown skill view".
        """
        if self.worktrees is not None:
            return self.worktrees.owns(head)
        return head.startswith("wt-")

    def _worktree_corpus(self, alias: str) -> dict[str, str]:
        """``{slug: raw markdown}`` for ``alias``'s checkout skill dir.

        Built fresh per call — the point of the root is previewing
        edits in flight, so a cached map would serve the very staleness
        the caller is checking for. Resolution mirrors
        :meth:`MdHandler._resolve_alias`: live ``WorktreeRegistry``
        listing, NotFound naming the known aliases when the tree isn't
        registered, never part of any index or search fan-out.
        """
        wts = self.worktrees
        if wts is None:
            raise NotFound(
                f"skill root {alias!r} needs worktree aliases — "
                "PRECIS_PYTHON_WORKTREES is not configured on this server",
                next='get {"path": "skill/get"} reads the shipped corpus',
            )
        listing, _gone = wts.listing()
        wt = listing.get(alias)
        if wt is None:
            raise NotFound(
                f"worktree {alias!r} not configured: its directory does "
                "not exist (or is not a registered git worktree under "
                "the mapped prefix)",
                options=sorted(listing) or None,
                next='get {"path": "skill/get"} reads the shipped corpus',
            )
        skills_dir = wt.path / "src" / "precis" / "data" / "skills"
        if not skills_dir.is_dir():
            raise NotFound(
                f"worktree {alias!r} has no skill corpus at {skills_dir}",
                next='get {"path": "skill/get"} reads the shipped corpus',
            )
        corpus: dict[str, str] = {}
        try:
            _walk_skill_root(skills_dir, corpus)
        except OSError as exc:
            raise NotFound(
                f"worktree {alias!r} skill corpus unreadable: "
                f"{skills_dir} ({type(exc).__name__})",
                next='get {"path": "skill/get"} reads the shipped corpus',
            ) from exc
        return corpus

    def _repo_dev_skill_names(self) -> frozenset[str]:
        """Factory-steering skill names — the served ``governs: factory``
        tag set (td657071: post-trim the axis is authoritative), unioned
        with the ``.claude/skills`` dirs of the checkouts this server
        can see so a never-migrated checkout still hints (gr563570)."""
        names = set(_get_skill_graph().by_tag("governs:factory"))
        wts = self.worktrees
        if wts is not None:
            listing, _gone = wts.listing()
            checkouts = [wts.main, *(wt.path for wt in listing.values())]
            for checkout in checkouts:
                skills_dir = checkout / ".claude" / "skills"
                try:
                    names.update(
                        entry.name
                        for entry in skills_dir.iterdir()
                        if entry.is_dir() and (entry / "SKILL.md").is_file()
                    )
                except OSError:
                    continue
        return frozenset(names)

    def _repo_dev_skill_file(self, slug: str) -> str:
        """The checkout-relative local file for ``slug`` — the first of
        the three agent-local spellings (``.claude/skills``,
        ``.claude/commands``, ``.devin/workflows``) present in a
        visible checkout, defaulting to the ``.claude/skills`` path
        the hint always printed (gr563570)."""
        candidates = (
            f".claude/skills/{slug}/SKILL.md",
            f".claude/commands/{slug}.md",
            f".devin/workflows/{slug}.md",
        )
        wts = self.worktrees
        if wts is not None:
            listing, _gone = wts.listing()
            checkouts = [wts.main, *(wt.path for wt in listing.values())]
            for checkout in checkouts:
                for rel in candidates:
                    if (checkout / rel).is_file():
                        return rel
        return candidates[0]

    def _repo_dev_skill_next(self, slug: str) -> str | None:
        """A `next` line naming the repo-dev skill's file, or None.

        Post-td657071 the names come from the served ``governs: factory``
        set plus the checkout dir-scan (``_repo_dev_skill_names``); the
        hinted file is post-trim a bootstrap stub pointing at the served
        skill (gr563570's hint, kept for the never-migrated straggler)."""
        if slug not in self._repo_dev_skill_names():
            return None
        return (
            f"'{slug}' is a repo-dev skill, not a product skill — "
            f"read {self._repo_dev_skill_file(slug)} in the repo "
            "checkout (a stub pointing at the served skill)"
        )

    def _render_worktree_index(self, alias: str) -> Response:
        """A bare ``wt-<tree>`` id: the tree's skill slugs, sorted."""
        from precis._result_budget import size_cell

        corpus = self._worktree_corpus(alias)
        lines = [f"# skill — worktree {alias} ({len(corpus)} skills)", ""]
        lines.append(
            render_agent_table(
                [
                    {
                        "slug": slug,
                        "size": size_cell(len(corpus[slug].encode("utf-8"))),
                        "title": _skill_title_in(corpus, slug) or "",
                    }
                    for slug in sorted(corpus)
                ],
                schema=["slug", "size", "title"],
            )
        )
        body = "\n".join(lines)
        if corpus:
            first = sorted(corpus)[0]
            body += render_next_section(
                [
                    (
                        f"{render_verb('get', 'skill', id=f'{alias}/{first}')}",
                        "preview a skill from this worktree",
                    ),
                    (
                        f"{render_verb('get', 'skill', id=f'{alias}/{first}/toc')}",
                        "or its TOC / ~N blocks",
                    ),
                ]
            )
        return Response(body=body)

    # ── search ─────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | None = None,
        view: str | None = None,
        page_size: int | None = None,
        page: int = 1,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
        configured_only: bool = False,
        mode: str | None = None,
        # gr568491: several goal phrasings in the caller's own words, fused
        # into one ranked section-level index. Paper's name and shape
        # (``queries=`` is the fused one; memory's ``batch=`` is the
        # labelled envelope and stays untouched). ``q`` rides as the
        # first leg when it carries text.
        queries: list[str] | str | None = None,
        **_kw: Any,
    ) -> Response:
        q = fold_match_all_q(q)
        # Validate the fused phrasings up front (a bad queries= is a
        # BadInput whatever else the call carries); the fused door
        # itself opens after the view=/mode= gates below.
        queries_legs = _normalise_fused_queries(queries, q)
        if queries_legs is not None and scope is not None:
            raise BadInput(
                'search {"t": "skill"}: scope= (find inside one skill) '
                "doesn't combine with queries= (fuse phrasings across the "
                "whole catalogue)",
                next=[
                    f"{render_verb('search', 'skill', q=str(q).strip(), scope=str(scope).strip())}",
                    'search {"t": "skill", "queries": ["<goal>", "<another phrasing>"]}',
                ],
            )
        # gr573037: the slim search schema advertises ``scope=`` on
        # every kind; on skill it reads as "search inside that one
        # skill" — the find-in-ref affordance (gr486840). Route it
        # there instead of dying at the kwargs gate. ``scope`` takes
        # the id spellings find_in_ref accepts (slug, served alias,
        # ``wt-<tree>/<slug>``); a selector (``slug~N``) or unknown
        # slug keeps find_in_ref's own refusal.
        if scope is not None:
            scope_s = str(scope).strip()
            if not scope_s:
                raise BadInput(
                    'search {"t": "skill"}: scope= is empty — name the '
                    "skill slug to search inside",
                    next='search {"t": "skill", "q": "<text>", "scope": "<slug>"}',
                )
            if q is None or not str(q).strip():
                raise BadInput(
                    'search {"t": "skill"}: scope= narrows the find to one '
                    "skill — it needs q= (the text to find inside it)",
                    next=f"{render_verb('search', 'skill', q='<text>', scope=scope_s)}",
                )
            # The axis filters narrow a scoped find too, never dropped: a
            # scope outside them finds nothing, and the AUDIT:stale filter
            # refuses by name on a copied database (``_stale_slugs_for``).
            wanted = _axis_filter_set(
                tag=tag,
                tags=tags,
                kinds=kinds,
                family=family,
                stale_slugs=self._stale_slugs_for(tag, tags),
            )
            if wanted is not None:
                head, sep, rest = scope_s.partition("/")
                base = rest if sep and self._worktree_alias_claimed(head) else scope_s
                base = _skill_alias_target(base, None) or base
                if base not in wanted:
                    return Response(
                        body=(
                            f"no matches: skill {scope_s!r} is outside the "
                            "tag=/tags=/kinds=/family= filter of this search"
                        ),
                        result_count=0,
                    )
            return self.find_in_ref(id=scope_s, q=str(q).strip())
        # ``view=`` is advertised the same way (11 refused calls on the
        # gripe). The search itself is the ranked/listing view —
        # ``'index'`` folds to the default (q-less → the catalogue via
        # the degrade below; q → the hits). Other values name get()
        # reads and are refused with the working call (the python
        # handler's convention, gr567275). ``'count'`` is refused too:
        # skills are file-backed, not store refs — the catalogue's own
        # headline already prints the live skill count.
        if view is not None:
            view_s = str(view).strip()
            if view_s == "index":
                view = None
            else:
                raise BadInput(
                    f'search {{"t": "skill"}} takes no view={view_s!r} — '
                    "the search itself is the listing view",
                    next=[
                        f"{render_verb('search', 'skill', q='your goal')}"
                        " — ranked skills",
                        f"{render_verb('search', 'skill', q='text', scope='<slug>')}"
                        " — find inside one skill",
                        f"{render_verb('get', 'skill')} — the grouped catalogue",
                        f"{render_verb('get', 'skill', id='toc')}"
                        " — the table of contents",
                        f"{render_verb('get', 'skill', id='<slug>', view='toc')}"
                        " — one skill's section map",
                    ],
                )
        # ``mode=`` (gr488917, silently ignored before): ``hybrid`` (the
        # default) merges both streams; ``semantic`` drops the lexical
        # ones; ``lexical`` drops the embedder; ``verbatim`` keeps only
        # whole-phrase substring hits — the literal-quote lookup.
        mode_norm = (mode or "hybrid").strip().lower()
        if mode_norm not in _SKILL_SEARCH_MODES:
            raise BadInput(
                f'search {{"t": "skill"}}: mode={mode!r} not recognized',
                options=list(_SKILL_SEARCH_MODES),
            )
        # ``page_size`` stays None until here so "caller asked for N" is
        # distinguishable from the default (dispatch strips None kwargs,
        # so an unset page_size arrives as this signature default) — the
        # gr496170 gap cut below runs only on the default page; an
        # explicit N is honoured verbatim. ``page`` follows the paper
        # convention: clamp a stray page<1 rather than error.
        page_size_explicit = page_size is not None
        if page_size is None:
            page_size = 10
        page = max(1, int(page))
        # gr568491: the fused multi-question form. It caps its own output
        # (≤3 rows per skill, ~20 total — a fisheye, never a page), so
        # caller paging is only ever a tightening hint, never a
        # continuation: an explicit page_size narrows the total-row cap
        # (gr817802 — MCP clients auto-send page=1/page_size=N alongside
        # queries=, and refusing it trained repeated identical failing
        # calls across sessions), while page>1 is refused with the
        # narrowing door since page 2 does not exist.
        if queries_legs is not None:
            if page > 1:
                raise BadInput(
                    'search {"t": "skill"}: the fused queries= form never '
                    "paginates — its fisheye caps are the whole page "
                    f"(page={page} has no continuation)",
                    next='narrow by section instead: get {"path": "skill/get", "id": "<slug>~N"}'
                    " reads one section, "
                    'get {"path": "skill/get", "id": "<slug>/toc"} maps the rest',
                )
            total_rows = (
                _FUSED_TOTAL_ROWS
                if not page_size_explicit
                else min(page_size, _FUSED_TOTAL_ROWS)
            )
            return self._fused_search(
                queries_legs,
                mode_norm=mode_norm,
                tag=tag,
                tags=tags,
                kinds=kinds,
                family=family,
                configured_only=configured_only,
                total_rows=total_rows,
            )
        # ``q=`` is optional — round-2 picky N4/F-6, 2026-05-30. The
        # rest of the surface (``search(kind='memory', tags=[...])``,
        # for instance) degrades on empty q to a list view; doing the
        # same here keeps the verb consistent across kinds and gives
        # the agent a runnable second-step option that mirrors
        # ``get(kind='skill')``'s index.
        if q is None or not q.strip():
            return self.get(tag=tag, tags=tags, kinds=kinds, family=family)

        all_rows, sem_hits_per_slug, hidden_slugs = self._ranked_rows(
            q, mode_norm=mode_norm, page_size=page_size
        )
        conn_scope = current_scope()

        # gr572721: a bound domain narrows the default serve set to its
        # skill families — post-rank, like the read fence inside
        # ``_ranked_rows`` (the embedding index stays one index).
        # ``family=`` is the door: an explicit family bypasses the
        # default, even one outside the domain. Hidden rows dedup by
        # slug for the footer.
        domain = current_domain() if family is None else None
        domain_name = domain.name if domain is not None else ""
        domain_families = domain.families if domain is not None else None
        domain_hidden: set[str] = set()
        if domain_families is not None:
            kept_rows = []
            for row in all_rows:
                if _skill_family_of(row.slug) in domain_families:
                    kept_rows.append(row)
                else:
                    domain_hidden.add(row.slug)
            all_rows = kept_rows

        if not all_rows:
            # Distinguish "genuinely no match" from "lexical drew blank
            # while semantic was unavailable" — the latter is recoverable
            # by retrying once the embedder warms (or by pointing the MCP
            # at the always-hot precis serve-embeddings via
            # PRECIS_EMBEDDER=remote). Broad-pass finding #1: the
            # previous unconditional "no skills mention" was over-
            # confident during the bge-m3 cold-start window.
            semantic_available = self._semantic_available()
            if semantic_available:
                headline = f"no skills mention {q!r}"
                tip = (
                    "This search ran and matched nothing. Reword once if the "
                    "phrasing was unusual; otherwise stop rewording and open "
                    "the index — the skill may be named differently, or this "
                    "isn't a skill:"
                )
            else:
                headline = (
                    f"no lexical matches for {q!r}; semantic search is "
                    "warming and didn't contribute this turn"
                )
                tip = (
                    "Retry in ~30s once the embedder warms, or fall back to the index:"
                )
            return Response(
                body=(
                    f"{headline}\n\n"
                    f"{tip}"
                    + render_next_section(
                        [
                            *_family_rows_for_query(q, family),
                            (
                                'get {"path": "skill/get"}',
                                "browse the grouped catalogue",
                            ),
                            (
                                'get {"path": "skill/get", "id": "toc"}',
                                "table of contents with synopses",
                            ),
                        ]
                    )
                    + (
                        f"\n\n({len(hidden_slugs)} write-scope "
                        f"{'hit' if len(hidden_slugs) == 1 else 'hits'} "
                        "hidden — read-only connection)"
                        if hidden_slugs
                        else ""
                    )
                    + (
                        f"\n\n({_domain_hidden_note(domain_hidden, domain_name)})"
                        if domain_hidden
                        else ""
                    )
                )
            )

        # tag=/tags=/kinds= axis filter (docs/backlog/skill-graph.md
        # slice 1) — applied before the availability partition below so
        # a narrowed search is actually narrowed, not just annotated.
        wanted = _axis_filter_set(
            tag=tag,
            tags=tags,
            kinds=kinds,
            family=family,
            stale_slugs=self._stale_slugs_for(tag, tags),
        )
        if wanted is not None:
            all_rows = [row for row in all_rows if row.slug in wanted]

        # Title-pinned rows bypass the hit filters above (the pin loop
        # writes straight into ``merged``) — a ``scope: write`` skill
        # pinned by identity still drops here.
        if conn_scope == "read":
            kept_rows = []
            for row in all_rows:
                if _skill_is_write_only(row.slug):
                    hidden_slugs.add(row.slug)
                else:
                    kept_rows.append(row)
            all_rows = kept_rows

        # gr51206: unconfigured skills stay in the ranked rows, marked
        # ``[not configured: <why>]`` so the agent learns the capability
        # exists but is off here; ``configured_only=True`` drops them for
        # task-specific search where only runnable recipes matter.
        gaps: dict[str, str] = {}
        for row in all_rows:
            parts = _availability_gap_parts(row.slug, hub=self.hub)
            if parts is not None:
                gaps[row.slug] = parts[0]
        wired_rows = (
            [r for r in all_rows if r.slug not in gaps] if configured_only else all_rows
        )

        total_wired = len(wired_rows)

        # gr496170 (rerank-after-top-k, slice 1): on a default-page,
        # non-verbatim search not led by a full-strength pin
        # (``_TITLE_MATCH_SCORE`` or better), trim the rendered menu at
        # the first decisive score drop — one dominant hit makes the
        # tail menu bloat the agent would only get() anyway. The pin
        # exempts its page because it already declared the intent match
        # and the skill-eval probe corpus (recall@cut bar) shows the
        # tail below a pin still carries the named answer — the cut
        # only runs where the score curve is the sole dominance signal.
        # A demoted pin (gr575142: a rare-identity admission scored as
        # plain word overlap) declares no such intent, so it
        # participates in the cutoff like any lexical row whether it
        # leads or sits in the tail (gr830685 — ``_norm_score`` reads it
        # on the lexical scale). The cut index also sets the
        # page-1/page-2 boundary so ``page=2`` returns exactly the rows
        # the cut hid (a plain (page-1)*page_size stride when nothing
        # was cut).
        first_len = page_size
        if (
            not page_size_explicit
            and mode_norm != "verbatim"
            and wired_rows
            and wired_rows[0].score < _TITLE_MATCH_SCORE
        ):
            first_len = _gap_cut_index(wired_rows[:10])
        if page <= 1:
            offset, limit = 0, first_len
        else:
            offset = first_len + (page - 2) * page_size
            limit = offset + page_size
        visible = wired_rows[offset:limit]

        # Round-2 picky 2026-05-31: dropped low-signal columns
        # (status/source/score) that the maintainer flagged as
        # uninformative for a top-K skill search. Replaced the raw
        # snippet with RAKE-extracted key phrases — agents scanning
        # results want the *topic* of the matched section, not its
        # first 140 characters of prose.
        #
        # 2026-06-06: added a ``more`` column counting additional
        # semantic H2 hits in the same skill (``+3`` / ``.``) —
        # mirrors the paper-mode ``more`` design. Informational
        # only: ``get(kind='skill', id=…)`` returns the whole file,
        # so unlike papers there's no per-section drill verb to
        # spend the signal on, but it still distinguishes "broadly
        # relevant skill" from "one paragraph happens to match."
        table_rows: list[dict[str, str]] = []
        for row in visible:
            extra = max(0, sem_hits_per_slug.get(row.slug, 0) - 1)
            more = f"+{extra}" if extra > 0 else "."
            table_rows.append(
                {
                    "slug": row.slug
                    + (
                        f" [not configured: {gaps[row.slug]}]"
                        if row.slug in gaps
                        else ""
                    ),
                    "section": row.section,
                    "more": more,
                    "keywords": keyword_summary(row.snippet, top_k=5),
                    "size": _skill_size_cell(row.slug),
                }
            )

        if visible:
            head = format_search_headline(
                n_returned=len(visible),
                total=total_wired,
                noun="skill match",
                query=q,
            )
            body = (
                head
                + "\n\n"
                + render_agent_table(
                    table_rows,
                    schema=["slug", "section", "more", "keywords", "size"],
                )
            )
        elif page > 1:
            body = f"# no more skill matches for {q!r} on page {page}"
        else:
            body = f"# no actionable skill matches for {q!r}"

        # ``related:`` line on the top hit (docs/backlog/skill-graph.md
        # slice 1 surfacing) — the top result's graph neighbours, so a
        # search doubles as a peek at what else is nearby before the
        # agent commits to a full ``get()``.
        if visible:
            # Land review: filter the fences BEFORE capping — capping
            # first can drop every servable neighbour behind a front-run
            # of ``scope: write`` or out-of-domain skills (gr572721).
            linked = _get_skill_graph().linked(visible[0].slug)
            related = tuple(
                s
                for s in linked
                if not (conn_scope == "read" and _skill_is_write_only(s))
                and (domain_families is None or _skill_family_of(s) in domain_families)
            )[:_FOOTER_LINK_CAP]
            if related:
                body += "\n\nrelated: " + ", ".join(related)

        # Drill-down: interpolate the top hit's real slug (mirrors
        # tag.py's ``_render_search_body`` pattern) rather than a
        # ``<slug-from-above>`` placeholder — nothing on an empty
        # results page to substitute it with anyway.
        nav: list[tuple[str, str]] = []
        fam_counts = Counter(_skill_family_of(r.slug) for r in visible)
        if family is None and len(fam_counts) >= 2:
            ranked = fam_counts.most_common()
            body += "\n\nfamilies in these hits: " + " · ".join(
                f"{f} {n}" for f, n in ranked
            )
            nav.append(
                (
                    f"{render_verb('search', 'skill', q=q, family=ranked[0][0])}",
                    "narrow to a family",
                )
            )
        # The gap cut only ever hides rows — it never drops them, so
        # ``page=2`` returns exactly what page 1 trimmed. Print the tail
        # whenever rows sit beyond this render AND the reader got here
        # through a cut or an explicit page turn; a full default page
        # keeps the historical shape (headline already says "N of M").
        remaining = max(0, total_wired - offset - len(visible))
        if remaining and (page > 1 or first_len < page_size):
            call_params: dict[str, Any] = {"q": q}
            if mode is not None:
                call_params["mode"] = mode_norm
            if page_size_explicit:
                call_params["page_size"] = page_size
            if tag is not None:
                call_params["tag"] = tag
            if tags is not None:
                call_params["tags"] = tags
            if kinds is not None:
                call_params["kinds"] = kinds
            if family is not None:
                call_params["family"] = family
            if configured_only:
                call_params["configured_only"] = True
            call_params["page"] = page + 1
            call = render_verb("search", "skill", **call_params)
            body += f"\n\n…and {remaining} more — {call}"
        if visible:
            nav.append(
                (
                    f"{render_verb('get', 'skill', id=visible[0].slug)}",
                    "read the full skill (top hit above)",
                )
            )
        nav.append(
            (
                f"{render_verb('search', 'skill', q=q, page_size=25)}",
                "widen to more hits",
            )
        )
        body += render_next_section(nav)
        if hidden_slugs:
            body += (
                f"\n\n({len(hidden_slugs)} write-scope "
                f"{'hit' if len(hidden_slugs) == 1 else 'hits'} hidden "
                "— read-only connection)"
            )
        if domain_hidden:
            body += f"\n\n({_domain_hidden_note(domain_hidden, domain_name)})"
        return Response(body=body)

    def _fused_search(
        self,
        legs: list[str],
        *,
        mode_norm: str,
        tag: str | None,
        tags: list[str] | str | None,
        kinds: str | None,
        family: str | None,
        configured_only: bool,
        total_rows: int,
    ) -> Response:
        """The fused ``queries=`` render (gr568491).

        Runs one section-level retrieval per phrasing
        (:meth:`_fused_leg_rows`), reciprocal-rank-fuses the legs by
        ``(slug, section_idx)`` so a section several phrasings agree on
        rises and a section only one odd phrasing hit sinks, then renders
        the fisheye page: per-query attribution (``q1,q4``), ≤3 rows per
        skill, ``total_rows`` rows overall (``_FUSED_TOTAL_ROWS`` by
        default, tightened by an explicit caller ``page_size`` — gr817802;
        a ``page>1`` never exists). Every phrasing keeps its top-1 row
        regardless of fusion — phrasings fuse, but distinct sub-tasks the
        caller bundled ("memory search" vs "tagging") must each stay
        represented.

        Read scope, domain, facets and availability filter the legs
        before fusion so each leg's winner is an eligible section.
        Winners beyond a skill's cap receive direct read links.
        """
        leg_rows = [self._fused_leg_rows(leg, mode_norm=mode_norm) for leg in legs]

        leg_rows, hidden_slugs = _fence_fused_sections(leg_rows)
        slugs = {key[0] for rows in leg_rows for key, _row in rows}
        domain = current_domain() if family is None else None
        domain_hidden: set[str] = set()
        domain_name = ""
        if domain is not None and domain.families is not None:
            domain_name = domain.name
            domain_hidden = {
                slug for slug in slugs if _skill_family_of(slug) not in domain.families
            }
            slugs -= domain_hidden
        wanted = _axis_filter_set(
            tag=tag,
            tags=tags,
            kinds=kinds,
            family=family,
            stale_slugs=self._stale_slugs_for(tag, tags),
        )
        if wanted is not None:
            slugs &= wanted
        gaps: dict[str, str] = {}
        for slug in slugs:
            parts = _availability_gap_parts(slug, hub=self.hub)
            if parts is not None:
                gaps[slug] = parts[0]
        if configured_only:
            slugs -= gaps.keys()

        eligible_legs = [
            [(key, row) for key, row in rows if key[0] in slugs] for rows in leg_rows
        ]
        final, overflow, n_more = _rank_skill_sections(
            eligible_legs, total_rows=total_rows
        )
        weak_legs = [f"q{i}" for i, rows in enumerate(eligible_legs, 1) if not rows]

        trailer = ""
        if hidden_slugs:
            trailer += (
                f"\n\n({len(hidden_slugs)} write-scope "
                f"{'hit' if len(hidden_slugs) == 1 else 'hits'} hidden "
                "— read-only connection)"
            )
        if domain_hidden:
            trailer += f"\n\n({_domain_hidden_note(domain_hidden, domain_name)})"
        if weak_legs:
            trailer += f"\n\n({', '.join(weak_legs)}: no confident match within the search filters)"

        if not final:
            tip = (
                "This search ran and matched nothing above the relevance "
                "floor. Reword once if the phrasings were unusual; "
                "otherwise stop rewording and open the index — the skill "
                "may be named differently, or this isn't a skill:"
            )
            if not self._semantic_available() and mode_norm not in (
                "lexical",
                "verbatim",
            ):
                tip = (
                    "No phrasing matched lexically and semantic search is "
                    "warming — retry in ~30s once the embedder warms, or "
                    "fall back to the index:"
                )
            body = (
                f"no skill sections match any of {len(legs)} "
                f"phrasing{'s' if len(legs) != 1 else ''}"
                + f"\n\n{tip}"
                + render_next_section(
                    [
                        ('get {"path": "skill/get"}', "browse the grouped catalogue"),
                        (
                            'get {"path": "skill/get", "id": "toc"}',
                            "table of contents with synopses",
                        ),
                    ]
                )
                + trailer
            )
            return Response(body=body)

        body = _render_fused_table(final, len(legs), gaps, overflow)
        if n_more:
            body += (
                f"\n\n…and {n_more} more section matches — narrow by "
                'section: get {"path": "skill/get", "id": "<slug>~N"} reads one, '
                'get {"path": "skill/get", "id": "<slug>/toc"} maps the rest '
                "(the fused form never paginates)"
            )
        top_key = final[0][0]
        top_handle = _section_handle(top_key)
        top_toc = f"{top_key[0]}/toc"
        body += render_next_section(
            [
                (
                    f"{render_verb('get', 'skill', id=top_handle)}",
                    "read the top match",
                ),
                (
                    f"{render_verb('get', 'skill', id=top_toc)}",
                    "map the top skill's sections",
                ),
                (
                    'get {"path": "skill/get", "id": "precis-search-help"}',
                    "the queries= mechanics: fusion, floors, caps",
                ),
            ]
        )
        body += trailer
        return Response(body=body, result_count=len(final))

    def search_hits(
        self,
        *,
        q: str | None = None,
        page_size: int = 10,
        mode: str | None = None,
        exclude: list[str] | None = None,
        query_vec: list[float] | None = None,
        **_kw: Any,
    ) -> list[_MergeSearchHit]:
        """Skill rows as ``SearchHit``\\ s for the cross-kind merge (gr568412).

        The same ranked merge :meth:`search` runs — floored semantic
        leg, word-overlap/verbatim lexical rows, title/slug identity
        pins — minus the TOON render and paging, one row per skill.
        ``exclude=`` drops named slugs. ``query_vec=`` is the
        dispatcher's shared query embedding (gr519679): the index
        would otherwise re-embed ``q`` inside the fan-out deadline,
        one remote call per kind. ``tags=`` stays with the
        dispatcher's post-filter; the ``*_ref_ids`` facets never reach
        this kind (no ref-id wiring — it sits in
        ``UNCITED_UNSUPPORTED_KINDS`` so a ``cited=``/``uncited=``
        call can't get silently unfiltered skill hits). Empty q →
        ``[]``, matching every other ``search_hits``.
        """
        q = fold_match_all_q(q)
        if q is None or not str(q).strip():
            return []
        q = str(q)
        mode_norm = (mode or "hybrid").strip().lower()
        if mode_norm not in _SKILL_SEARCH_MODES:
            raise BadInput(
                f"search_hits for the skill kind: mode={mode!r} not recognized",
                options=list(_SKILL_SEARCH_MODES),
            )
        rows, _per_slug, _hidden = self._ranked_rows(
            q, mode_norm=mode_norm, page_size=page_size, query_vec=query_vec
        )
        if current_scope() == "read":
            rows = [r for r in rows if not _skill_is_write_only(r.slug)]
        # gr572721: the cross-kind fan-out honours the same domain
        # default — a ``family=`` door doesn't exist on this feed.
        domain_families = current_domain().families
        if domain_families is not None:
            rows = [r for r in rows if _skill_family_of(r.slug) in domain_families]
        dropped = set(exclude or [])
        out: list[_MergeSearchHit] = []
        for row in rows:
            if row.slug in dropped or len(out) >= page_size:
                continue
            title = _skill_title(row.slug) or row.slug
            preview = (row.snippet or row.section).strip() or title
            out.append(
                _MergeSearchHit(
                    score=float(row.score),
                    kind="skill",
                    title=title,
                    preview=preview[:200],
                    slug=row.slug,
                    dedupe_key=f"skill:{row.slug}",
                )
            )
        return out

    def _ranked_rows(
        self,
        q: str,
        *,
        mode_norm: str,
        page_size: int,
        query_vec: list[float] | None = None,
    ) -> tuple[list[_SkillSearchRow], Counter[str], set[str]]:
        """Merged + score-sorted skill rows — the ranking core shared by
        :meth:`search` and :meth:`search_hits`.

        Runs the two retrieval streams — the semantic index (floored at
        ``_SKILL_SEMANTIC_FLOOR``) and the substring / word-overlap
        lexical leg — merges per slug, applies the title/slug identity
        pins, and sorts deterministically.
        Read-scope hit fencing runs here and its hidden-slug set comes
        back with the rows; the axis (``tag``/``kinds``/``family``) and
        write-only row filters stay with the caller. Returns
        ``(all_rows, sem_hits_per_slug, hidden_slugs)``.
        """
        # gr512233 slice 3: one scope verdict per call. On a read
        # connection, hits from a ``scope: write`` skill or a fully
        # dropped section are filtered after ranking (the embedding
        # index stays over the write render) and counted for the
        # footer; per-slug read renders memoise for the hit loop.
        conn_scope = current_scope()
        # Hidden counts dedup by slug — a hit-heavy skill reports once
        # (land review).
        hidden_slugs: set[str] = set()
        read_renders: dict[str, tuple[str, str, frozenset[str]]] = {}

        def _read_render(slug: str) -> tuple[str, str, frozenset[str]]:
            entry = read_renders.get(slug)
            if entry is None:
                text = _load_skill(slug) or ""
                body, _ = scope_render(text, "read")
                # Pointer lines are renderer output, not evidence — a
                # verbatim query must not match them and a preview must
                # never quote one, so probe/preview run on the body
                # with them stripped. The normalised form is computed
                # once per render, not per hit.
                search_body = "\n".join(
                    line
                    for line in body.splitlines()
                    if not line.strip().startswith("(write recipe omitted")
                )
                entry = (
                    search_body,
                    _norm_for_substr(search_body),
                    _dropped_section_headings(body),
                )
                read_renders[slug] = entry
            return entry

        # Two-stream search: cosine over chunk embeddings (best at
        # natural phrasing) merged with substring matches (best at
        # literal slugs / kind names / verbatim quotes). Each stream
        # contributes hits; per-slug we keep the better-scoring one
        # so ranking stays sharp. The index is silently unavailable
        # on builds without an embedder — substring carries on alone.
        #
        # 2026-06-06: over-fetch 5× page_size so that (a) after
        # dropping unwired skills there are still page_size wired
        # survivors to show, and (b) the per-slug semantic-hit count
        # used for the ``more`` column is a closer approximation of
        # "how many H2 sections of this skill matched."
        over_fetch = page_size * 5
        semantic_hits = (
            []
            if mode_norm in ("lexical", "verbatim")
            else self._semantic_hits(q, page_size=over_fetch, query_vec=query_vec)
        )
        # gr568412: floor the semantic leg BEFORE the per-slug merge —
        # the cut used to run downstream in ``search_hits``, where a
        # sub-floor row had already evicted a valid lexical row for the
        # same slug in ``merged``, so its drop lost the lexical match
        # entirely (review td610273). Flooring here also keeps weak
        # cosine noise out of ``sem_hits_per_slug`` and the read-scope
        # hidden count.
        semantic_hits = [h for h in semantic_hits if h.score >= _SKILL_SEMANTIC_FLOOR]
        lexical_hits = [] if mode_norm == "semantic" else self._lexical_hits(q)
        if mode_norm == "verbatim":
            lexical_hits = [h for h in lexical_hits if h[3]]
        if conn_scope == "read":
            semantic_hits, hidden_sem = _fence_semantic_hits(
                semantic_hits, read_render=_read_render
            )
            lexical_hits, hidden_lex = _fence_lexical_hits(
                q, lexical_hits, read_render=_read_render
            )
            hidden_slugs |= hidden_sem | hidden_lex

        # Count semantic chunk hits per slug BEFORE dedup so the
        # ``more`` column can reflect "this skill has N additional
        # matching sections" — same signal as the paper-mode
        # ``more`` design in backlog-search-unique-per-paper.md.
        # Exclude body-only twins (v3): they re-embed a section that
        # already has a structural chunk, so counting them would
        # inflate "additional matching sections."
        sem_hits_per_slug: Counter[str] = Counter(
            h.slug for h in semantic_hits if not h.body_only
        )

        merged: dict[str, _SkillSearchRow] = {}
        for hit in semantic_hits:
            row = _semantic_row(hit)
            existing = merged.get(hit.slug)
            if existing is None or row.score > existing.score:
                merged[hit.slug] = row
        for slug, count, preview, verbatim, compounds in lexical_hits:
            row = _lexical_row(
                slug, count, preview, verbatim=verbatim, compounds=compounds
            )
            existing = merged.get(slug)
            # Better signal wins per slug, as for semantic hits above — a
            # weak semantic row must not discard a verbatim hit (gr488917).
            if existing is None or row.score > existing.score:
                merged[slug] = row

        # Title / header / named-slug intent pins — shared with the fused
        # queries= form (gr568491), which pins per phrasing leg too.
        _intent_pin_rows(q, mode_norm=mode_norm, merged=merged)

        # Score ties must not fall back to corpus iteration order:
        # ``_load_skills_map`` walks the package dir in filesystem order,
        # which differs between the bind-mounted dev container and the
        # gate's ``git archive`` extract — the same query ranked
        # differently per environment (gr569532). Break ties by lexical
        # hit count (more body evidence first), then recency, then slug
        # so the order is fully determined by the query and corpus.
        lex_counts = {
            slug: count for slug, count, _preview, _verbatim, _compounds in lexical_hits
        }

        # Recent use is only a tie-break among near-equal scores (relevance
        # stays primary): scores bucket to 3 decimals, then most recently read.
        usage = self._usage_map() or {}

        def _recency(slug: str) -> float:
            last = usage.get(slug, (None, 0))[0]
            return last.timestamp() if last is not None else 0.0

        all_rows = sorted(
            merged.values(),
            key=lambda r: (
                -round(r.score, 3),
                -lex_counts.get(r.slug, 0),
                -_recency(r.slug),
                r.slug,
            ),
        )

        return all_rows, sem_hits_per_slug, hidden_slugs

    def _fused_leg_rows(
        self, q: str, *, mode_norm: str, semantic_hits: list[SearchHit] | None = None
    ) -> list[tuple[_SectionKey, _SkillSearchRow]]:
        """Section-level ranked rows for one phrasing leg of a fused call.

        gr568491: each phrasing of ``queries=`` retrieves independently
        — the semantic chunk stream and the lexical/word-overlap stream,
        plus the shared intent pins — and every row passes the absolute
        per-leg relevance floor (see :func:`_passes_fused_floor`) BEFORE
        fusion, so a leg whose top row is junk contributes nothing
        instead of poisoning the RRF totals. Rows key on
        ``(slug, section_idx)`` so a section several phrasings hit fuses
        into one row downstream. Sorted best-first, deterministically.
        """
        rows: dict[_SectionKey, _SkillSearchRow] = {}
        over_fetch = 50  # 5 × the default page, same as ``_ranked_rows``
        if mode_norm not in ("lexical", "verbatim"):
            hits = (
                self._semantic_hits(q, page_size=over_fetch)
                if semantic_hits is None
                else semantic_hits
            )
            for hit in hits:
                row = _semantic_row(hit)
                if not _passes_fused_floor(row):
                    continue
                idx = _addressable_chunk_idx(hit)
                if idx is None and hit.variant == "question_only":
                    text = _load_skill(hit.slug) or ""
                    chunks = chunk_by_h2(scope_render(text, "write")[0])
                    idx = _question_chunk_index(hit.snippet, chunks)
                key: _SectionKey = (hit.slug, idx)
                existing = rows.get(key)
                if existing is None or row.score > existing.score:
                    rows[key] = row
        if mode_norm != "semantic":
            for slug, count, preview, verbatim, compounds in self._lexical_hits(q):
                row = _lexical_row(
                    slug, count, preview, verbatim=verbatim, compounds=compounds
                )
                if (
                    mode_norm == "verbatim" and not verbatim
                ) or not _passes_fused_floor(row):
                    continue
                idx = (
                    _line_section_idx(slug, q)
                    if verbatim
                    else _pin_section_idx(slug, set(_content_tokens(q)), None)
                )
                if idx is None:
                    idx = _line_section_idx(slug, preview)
                key = (slug, idx)
                existing = rows.get(key)
                if existing is None or row.score > existing.score:
                    rows[key] = row
        # Exact slug and strong identity pins carry direct title evidence.
        # Demoted identity pins use the same floor as plain word overlap.
        slug_rows: dict[str, _SkillSearchRow] = {}
        for (slug, _idx), row in rows.items():
            existing = slug_rows.get(slug)
            if existing is None or row.score > existing.score:
                slug_rows[slug] = row
        pinned = _intent_pin_rows(q, mode_norm=mode_norm, merged=slug_rows)
        if pinned:
            qtokens = set(_content_tokens(q))
            for slug in pinned:
                row = slug_rows[slug]
                if not _passes_fused_floor(row):
                    continue
                key = (slug, _pin_section_idx(slug, qtokens, row))
                existing = rows.get(key)
                if existing is None or row.score > existing.score:
                    rows[key] = row
        return sorted(
            rows.items(),
            key=lambda kv: (
                -kv[1].score,
                kv[0][0],
                kv[0][1] is None,
                kv[0][1] if kv[0][1] is not None else -1,
            ),
        )

    # ── search helpers ─────────────────────────────────────────────

    def _semantic_hits(
        self, q: str, *, page_size: int, query_vec: list[float] | None = None
    ) -> list[SearchHit]:
        """Return cosine-ranked chunk hits, or ``[]`` when no embedder."""
        index = self._get_index()
        if index is None:
            return []
        return index.search(q, page_size=page_size, query_vec=query_vec)

    def _semantic_available(self) -> bool:
        """True when the semantic side of skill search can answer.

        Used by the empty-result path to distinguish "lexical empty AND
        semantic genuinely returned nothing" from "lexical empty AND
        semantic couldn't run because the embedder is cold." The latter
        deserves a "retry soon" hint instead of an overconfident "no
        skills mention." Broad-pass finding #1.
        """
        index = self._get_index()
        if index is None:
            return False
        embedder = getattr(index, "_embedder", None)
        if embedder is None:
            return False
        is_ready = getattr(embedder, "is_ready", None)
        if callable(is_ready):
            return bool(is_ready())
        # Backends without is_ready() (RemoteEmbedder, MockEmbedder)
        # are always-ready by construction.
        return True

    def _lexical_hits(self, q: str) -> list[tuple[str, int, str, bool, int]]:
        """Score every skill body against ``q`` (whole-phrase + word overlap).

        Yields ``(slug, count, preview, verbatim, compounds)``. Two signals:

        1. **Whole-query substring** (``verbatim=True``) — the query
           appears verbatim (hyphen/whitespace-normalised) somewhere in
           the body; ``count`` is the occurrence count. Best for literal
           slugs / kind names / verbatim quotes. (MCP critic MAJOR-C
           2026-05-02.)
        2. **Token overlap** (``verbatim=False``) — when the verbatim
           phrase misses, a multi-word query still scores a skill that
           contains a *majority* of its content words; ``count`` is the
           number of matched words and ``compounds`` how many of them are
           unsplit compounds, hyphenated or snake_case (weighted double
           downstream — a literal ``child-failed-parked`` or
           ``served_sha`` beats generic ``child`` / ``failed`` /
           ``served`` / ``sha`` scattered in prose). The fix for
           punctuated natural-language queries (``how to cite a paper,
           add a citation``) that never appear as one contiguous run but
           whose words all live in the target skill. Guarded to ≥2
           matched content words and ≥50% coverage so a single common
           word can't drag in half the catalogue.

        :func:`_lexical_row` turns ``(count, verbatim, compounds)`` into a
        score that floors verbatim hits above every word-overlap hit.
        """
        needle = _norm_for_substr(q)
        qtokens = set(_content_tokens(q))
        out: list[tuple[str, int, str, bool, int]] = []
        for slug in _list_skills():
            text = _load_skill(slug)
            if text is None:
                continue
            # gr512233: match and preview the write-scope render so
            # ``{write}`` suffixes and ``<!-- write -->`` marker lines
            # never surface in a search row (authoring markup, not
            # content).
            text = scope_render(text, "write")[0]
            body_norm = _norm_for_substr(text)
            verbatim = body_norm.count(needle)
            matched: set[str] = set()
            if not verbatim and len(qtokens) >= 2:
                body_tokens = set(_content_tokens(text))
                matched = qtokens & body_tokens
                # Majority of the query's content words must be present,
                # and at least two of them, before a partial hit counts.
                if len(matched) < 2 or len(matched) * 2 < len(qtokens):
                    continue
            elif not verbatim:
                continue
            compounds = 0
            if verbatim:
                count, probe = verbatim, needle
            else:
                count, probe = len(matched), next(iter(matched))
                compounds = sum(1 for t in matched if "-" in t or "_" in t)
            preview = ""
            for line in text.splitlines():
                if probe in _norm_for_substr(line):
                    preview = line.strip()
                    break
            out.append((slug, count, preview, bool(verbatim), compounds))
        return out

    def _get_index(self) -> FileCorpusIndex | None:
        """Lazily build and return the skill embedding index.

        Returns ``None`` when no embedder is wired. The instance is
        cached on the handler so subsequent searches reuse the
        in-memory chunk vectors.
        """
        if self._index is not None:
            return self._index if self._index.is_available() else None
        # Use ``is not None`` explicitly: ``Hub`` defines ``__len__``
        # (= number of live kinds), so a hub with no kinds registered
        # yet — like the one used in unit tests that bypass
        # ``_register_with`` — would be falsy under a bare truthy
        # check and we'd silently skip the embedder lookup.
        embedder = getattr(self.hub, "embedder", None) if self.hub is not None else None
        if embedder is None:
            return None
        files: dict[str, str] = {}
        for slug in _list_skills():
            text = _load_skill(slug)
            if text is not None:
                # gr512233: the index embeds the write-scope render —
                # the body minus authoring markers — so hit headings
                # and snippets never carry ``{write}``/``<!-- write -->``.
                files[slug] = scope_render(text, "write")[0]
        self._index = FileCorpusIndex(
            files=files,
            embedder=embedder,
            cache_namespace="skill_embeddings",
        )
        return self._index if self._index.is_available() else None

    def accepted_views(self, *, id: Any = None) -> list[str]:
        # Phase F 2026-05-31: per-kind view enum for the BadInput
        # envelope on unknown / empty ``view=`` values. List ``'full'``
        # (gr676930) alongside the other slug views because ``get``
        # accepts it as a spelling of ``full=True``.
        return ["toc", "usage", "rulings", "full"]

    # ── skill ref anchors: usage + open concerns (DB, fail-soft) ───

    def _anchor_store(self) -> Any:
        """The store holding the skill anchor refs, or ``None``.

        The anchors are rows of the old content tables, frozen on a copied
        database: there they read as absent, like a store-less hub.
        """
        if self._copied_database:
            return None
        return getattr(self, "store", None) or getattr(self.hub, "store", None)

    def _refuse_on_copy(self, feature: str, *, next: str) -> None:
        """Refuse a feature only the old anchor rows answer, on a copied
        database: a stale answer from the frozen tables is worse than none."""
        if self._copied_database:
            raise Unsupported(
                f"skill {feature} reads the old content tables, frozen on a "
                "copied database",
                next=next,
            )

    def _stale_slugs_for(
        self, tag: str | None, tags: list[str] | str | None
    ) -> frozenset[str] | None:
        """Slugs whose anchor ref carries ``AUDIT:stale`` (the skill_audit
        pass's mark, gr690436) — read only when the filter asks for it;
        ``None`` otherwise or when there is no DB. Refused on a copied
        database."""
        asked = [tag] if tag is not None else []
        if tags is not None:
            asked += [tags] if isinstance(tags, str) else list(tags)
        if "AUDIT:stale" not in asked:
            return None
        self._refuse_on_copy(
            "AUDIT:stale filter",
            next='drop the AUDIT:stale tag: get {"path": "skill/get", "id": "toc"}',
        )
        store = self._anchor_store()
        if store is None:
            return None
        try:
            with store.pool.connection() as conn:
                rows = conn.execute(
                    "SELECT ri.id_value FROM refs r "
                    "JOIN ref_identifiers ri ON ri.ref_id = r.ref_id "
                    "AND ri.id_kind = 'cite_key' "
                    "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
                    "JOIN tags t ON t.tag_id = rt.tag_id "
                    "WHERE r.kind = 'skill' AND r.retired_at IS NULL "
                    "AND t.namespace = 'AUDIT' AND t.value = 'stale'"
                ).fetchall()
        except Exception:
            logging.getLogger(__name__).debug("stale skills unavailable", exc_info=True)
            return None
        return frozenset(str(r[0]) for r in rows)

    def _usage_map(self) -> dict[str, tuple[Any, int]] | None:
        """``{skill id: (last read, open concerns)}`` from the anchor rows, or
        ``None`` when there is no DB. Skills must stay readable without it."""
        store = self._anchor_store()
        if store is None:
            return None
        try:
            return dict(store.skill_usage())
        except Exception:
            logging.getLogger(__name__).debug("skill usage unavailable", exc_info=True)
            return None

    def _concern_banner(self, slug: str) -> str:
        store = self._anchor_store()
        if store is None:
            return ""
        try:
            count, rows = store.skill_open_concerns(slug, limit=_CONCERN_LIST_CAP)
        except Exception:
            logging.getLogger(__name__).debug(
                "skill concerns unavailable", exc_info=True
            )
            return ""
        if not count:
            return ""
        from precis.utils import handle_registry

        listed = "; ".join(
            f"{handle_registry.try_format('gripe', rid) or rid} — "
            f"{(title.splitlines() or [''])[0][:80]}"
            for rid, title in rows
        )
        more = f" (+{count - len(rows)} more)" if count > len(rows) else ""
        return f"⚠ {count} open concern(s): {listed}{more}"

    def _render_usage(self, *, family: str | None = None) -> Response:
        """Maintenance view: every shipped skill, coldest first."""
        self._refuse_on_copy(
            "usage view",
            next='get {"path": "skill/get", "id": "toc"} lists every skill',
        )
        usage = self._usage_map()
        if usage is None:
            return Response(
                body="# skill usage\n\nusage needs the database (no store bound "
                "or unreachable); skills themselves are served from package data."
            )
        epoch = datetime.min.replace(tzinfo=UTC)
        rows = []
        wanted = _axis_filter_set(tag=None, kinds=None, family=family)
        for slug in _list_skills():
            if wanted is not None and slug not in wanted:
                continue
            last, concerns = usage.get(slug, (None, 0))
            rows.append((last or epoch, slug, last, concerns))
        rows.sort(key=lambda r: (r[0], r[1]))
        table = [
            {
                "slug": slug,
                "family": _skill_family_of(slug),
                "last_read": last.strftime("%Y-%m-%d") if last else "never",
                "open_concerns": str(concerns),
            }
            for _k, slug, last, concerns in rows
        ]
        never = sum(1 for r in rows if r[2] is None)
        return Response(
            body=f"# skill usage — {len(rows)} skills, {never} never read "
            "(coldest first)\n\n"
            + render_agent_table(
                table, schema=["slug", "family", "last_read", "open_concerns"]
            )
        )

    # ── smart-TOC + chunk rendering (Phase B integration) ─────────

    def _render_skill_toc(
        self,
        slug: str,
        *,
        scope: tuple[int, int] | None,
        corpus: dict[str, str] | None = None,
        root: str | None = None,
    ) -> Response:
        """Render the smart-TOC for a skill, optionally scoped."""
        # The connection scope is part of the key — read scope renders
        # over the write-fence-filtered body (gr512233), so a toc cached
        # under one scope must not serve under the other. It rides into
        # render_for_ref's own LRU too: that cache is module-level and
        # keyed without it would return this scope's sibling rendering.
        # ``root`` joins the key for the same reason (gr541511): a
        # worktree-corpus toc must not serve as the packaged slug's.
        conn_scope = current_scope()
        cache_key = (slug, scope, conn_scope, root)
        cached = self._toc_cache.get(cache_key)
        if cached is not None:
            return Response(body=cached)

        from precis.utils.toc import render_for_ref

        # The rendered ``~N`` handles carry the root prefix so they
        # resolve straight back through ``get`` (``wt-x/slug~2``).
        display = f"{root}/{slug}" if root else slug
        adapter = self.chunks_for_toc(slug, corpus=corpus)
        body = render_for_ref(
            ref_id=display,
            slug=display,
            kind="skill",
            adapter=adapter,
            scope=scope,
            conn_scope=conn_scope,
        )
        # ``~0`` was hardcoded and claimed "from above" even when the
        # scoped listing doesn't include chunk 0 — anchor on the
        # scope's own lower bound when one was given, since that's
        # the first position the rendered listing actually shows.
        first_pos = scope[0] if scope is not None else 0
        body += render_next_section(
            [
                (
                    f"{render_verb('get', 'skill', id=display)}",
                    "read the skill's card + chunk overview",
                ),
                (
                    f"{render_verb('get', 'skill', id=f'{display}~{first_pos}')}",
                    "read a specific chunk (use any handle from above)",
                ),
            ]
        )
        # Memoise the fully-rendered body. Skill files are static
        # for the life of the process; subsequent calls return the
        # cached body without re-running DP+KeyBERT.
        self._toc_cache[cache_key] = body
        return Response(body=body)

    def _render_skill_chunks(
        self,
        slug: str,
        chunk_spec: tuple[int, int],
        *,
        corpus: dict[str, str] | None = None,
        root: str | None = None,
    ) -> Response:
        """Render one or more H2 chunks of a skill (selector ``~N`` /
        ``~A..B``). Single-chunk requests show the H2 heading + the
        chunk body verbatim; range requests concatenate the body of
        every chunk in the range with H2 markers preserved."""
        from precis.skill_index.chunker import chunk_by_h2

        display = f"{root}/{slug}" if root else slug
        text = _load_skill(slug, corpus=corpus)
        if text is None:
            next_lines: list[str] = []
            if (repo_dev := self._repo_dev_skill_next(slug)) is not None:
                next_lines.append(repo_dev)
            next_lines.append('get {"path": "skill/get"} for the catalogue')
            raise NotFound(
                f"skill {display!r} not found",
                next=next_lines,
            )
        # gr512233: chunks run on the scope-filtered body — read keeps
        # a fenced section's heading and replaces its body with the
        # pointer, so ``~N`` addresses the same section in both scopes;
        # write just strips markers.
        text, _dropped = scope_render(text, current_scope())
        chunks = chunk_by_h2(text)
        lo, hi = chunk_spec
        if hi >= len(chunks) or lo < 0 or lo > hi:
            raise BadInput(
                f"skill {display!r} has {len(chunks)} chunks; "
                f"range ~{lo}..{hi} is out of bounds",
                next=(
                    f"{render_verb('get', 'skill', id=f'{display}/toc')} for valid handles"
                ),
            )

        trailer = render_next_section(
            [
                *(
                    (
                        f"{render_verb('get', 'skill', id=str(handle))}",
                        "section referenced above",
                    )
                    for handle in _mentioned_chunk_handles(
                        slug, chunks, (lo, hi), display=display, corpus=corpus
                    )
                ),
                (
                    f"{render_verb('get', 'skill', id=f'{display}/toc')}",
                    "table of contents for this skill",
                ),
                (
                    f"{render_verb('get', 'skill', id=display)}",
                    "skill card + chunk overview",
                ),
            ]
        )

        # Single chunk: heading + body. Range: concatenate. ``[[slug]]``
        # wikilinks expand to their full serve command here too — same
        # convention as the whole-skill serve (docs/backlog/skill-graph
        # .md slice 1).
        if lo == hi:
            chunk = chunks[lo]
            header = f"# {display}~{lo}"
            if chunk.heading:
                header += f" — {chunk.heading}"
            body = f"{header}\n\n{_expand_wikilinks(chunk.text)}"
        else:
            parts = [f"# {display}~{lo}..{hi}\n"]
            for i in range(lo, hi + 1):
                parts.append(_expand_wikilinks(chunks[i].text))
            body = "\n\n".join(parts)
            # Transport-cap fit: an explicit range gets everything it
            # asked for unless PRECIS_MAX_BODY_BYTES itself binds —
            # then the leading whole chunks plus the remaining range's
            # own address (an address, not a cursor). The trailer is
            # priced into the cut so the chokepoint never truncates a
            # second time and doubles the rest: line.
            from precis._result_budget import _env_cap, body_bytes

            frame_cap = _env_cap("PRECIS_MAX_BODY_BYTES", 24576)
            budget = frame_cap - len(trailer.encode("utf-8"))
            if body_bytes(body) > budget:
                kept = parts[:1]
                used = body_bytes(kept[0])
                last = lo - 1
                for i in range(lo, hi + 1):
                    cost = body_bytes(chunks[i].text) + 2
                    if used + cost + 120 > budget:
                        break
                    kept.append(_expand_wikilinks(chunks[i].text))
                    used += cost
                    last = i
                if last < lo:
                    kept = parts[:1]
                    last = lo - 1
                nxt = last + 1
                kept.append(
                    f"… cut at PRECIS_MAX_BODY_BYTES — rest: "
                    f"{render_verb('get', 'skill', id=f'{slug}~{nxt}..{hi}')}"
                )
                body = "\n\n".join(kept)
        body += trailer
        return Response(body=body)

    # ── chunks_for_toc adapter ─────────────────────────────────────

    def chunks_for_toc(self, ref: Any, *, corpus: dict[str, str] | None = None) -> Any:
        """Adapter for the generic TOC renderer.

        ``ref`` here is the skill slug (string) rather than a Ref
        object — skills are file-backed, not store-backed. Returns
        a :class:`ChunksForToc` whose chunks/H2 boundaries come
        from :func:`chunk_by_h2`; embeddings come from the embedded
        index when available, else ``None`` (the renderer falls
        back to H2 boundaries alone in that case).
        """
        from precis.skill_index.chunker import (
            CHUNKER_VERSION,
            _extract_front_matter_questions,
            chunk_by_h2,
        )
        from precis.utils.toc import ChunksForToc

        slug = str(ref)
        text = _load_skill(slug, corpus=corpus)
        if text is None:
            next_lines: list[str] = []
            if (repo_dev := self._repo_dev_skill_next(slug)) is not None:
                next_lines.append(repo_dev)
            next_lines.append(
                'get {"path": "skill/get", "id": "toc"} lists every skill slug'
            )
            raise NotFound(
                f"skill {slug!r} not found",
                next=next_lines,
            )
        # gr512233: the toc lists the scope-filtered body. Under read
        # the embedding alignment below then mismatches (the index is
        # over the write-scope body) and falls back to H2 boundaries —
        # the per-chunk write flag that lets it keep embeddings is a
        # later slice.
        text, _dropped = scope_render(text, current_scope())

        chunks = chunk_by_h2(text)
        chunks_text = tuple(c.text for c in chunks)
        # Every chunk is its own H2 section; boundaries are 1:1
        # with chunk indices. Empty heading marks the head chunk
        # (content before the first H2) — we skip those entries
        # since the renderer's H2-coverage threshold would gate
        # them out anyway.
        h2_boundaries = tuple(
            (i, i, c.heading) for i, c in enumerate(chunks) if c.heading
        )

        # Try the embedded index for per-chunk vectors. When the
        # embedder isn't wired, fall through with ``embeddings=None``
        # and the renderer handles H2 fallback.
        embeddings: tuple[tuple[float, ...], ...] | None = None
        embedder_name = "none"
        index = self._get_index()
        if index is not None:
            try:
                index._build()
                entry = index._entries.get(slug) if index._entries else None
                if entry is not None:
                    # The index embeds non-structural twins (body_only, and
                    # v4 heading_only/question_only) after the structural
                    # chunks; drop them so what remains aligns
                    # 1:1 with the structural-only ``chunk_by_h2`` above.
                    structural = [c for c in entry.chunks if not c.body_only]
                    if len(structural) == len(chunks):
                        embeddings = tuple(tuple(c.embedding) for c in structural)
                        embedder_name = entry.embedder_model
            except Exception:  # pragma: no cover — defensive
                embeddings = None

        # The whole-paper row's keyword cell also carries the
        # ``summary:``/``answers:`` front-matter questions — the
        # lexical hook ``/toc`` was missing (gr520283).
        _summary, _answers = _extract_front_matter_questions(text)
        return ChunksForToc(
            chunks_text=chunks_text,
            embeddings=embeddings,
            h2_boundaries=h2_boundaries,
            paper_keywords_extra=tuple(_answers),
            chunker_version=str(CHUNKER_VERSION),
            embedder_name=embedder_name,
            embedder=getattr(self.hub, "embedder", None) if self.hub else None,
        )

    # ── helpers ────────────────────────────────────────────────────

    def _render_index(
        self,
        *,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
    ) -> Response:
        # Build the candidate set: synth meta-skills + every file-
        # backed skill that's currently available (i.e. its subject
        # kind is wired in this build). Filtered-out skills accumulate
        # into the trailing "Hidden" section.
        synth = list(self._SYNTHESIZED_SKILLS.keys())
        file_slugs = sorted(_list_skills())
        # tag=/kinds= toc filter (docs/backlog/skill-graph.md slice 1) —
        # synth skills carry no tags:/kinds: frontmatter, so a filtered
        # index shows only real, axis-matching skills.
        wanted = _axis_filter_set(
            tag=tag,
            tags=tags,
            kinds=kinds,
            family=family,
            stale_slugs=self._stale_slugs_for(tag, tags),
        )
        if wanted is not None:
            synth = []
            file_slugs = [s for s in file_slugs if s in wanted]
        # gr572721: a bound domain narrows the default listing to its
        # skill families (``family=`` is the explicit door past it);
        # the always-in five ride inside ``Domain.families`` already.
        domain = current_domain() if family is None else None
        domain_hidden: list[str] = []
        if domain is not None and domain.families is not None:
            served: list[str] = []
            for s in file_slugs:
                if _skill_family_of(s) in domain.families:
                    served.append(s)
                else:
                    domain_hidden.append(s)
            file_slugs = served
        # gr512233 slice 3: a read connection can't run a ``scope:
        # write`` recipe — omit those rows and count them for the
        # footer. One scope verdict per call (round-1 review).
        write_hidden = 0
        if current_scope() == "read":
            kept = [s for s in file_slugs if not _skill_is_write_only(s)]
            write_hidden = len(file_slugs) - len(kept)
            file_slugs = kept
        active: list[str] = list(synth)
        hidden_slugs: list[str] = []
        for slug in file_slugs:
            if _availability_gap(slug, hub=self.hub) is not None:
                hidden_slugs.append(slug)
                continue
            active.append(slug)

        groups, uncategorised = _categorise_skills(active, tags_for=_skill_tags)

        # Grammatical pluralisation in the headline — the MCP critic
        # flagged ``# 9 oracle(s)`` and ``# 22 skill(s)`` as
        # ungrammatical 2026-05-02; resolve here so the headline
        # reads naturally at any cardinality.
        total_active = sum(len(members) for _, members in groups) + len(uncategorised)
        skill_word = "skill" if total_active == 1 else "skills"
        lines = [f"# {total_active} {skill_word} (grouped by purpose)"]
        if wanted is not None:
            parts = [
                p
                for p in (
                    f"tag={tag!r}" if tag else "",
                    f"tags={tags!r}" if tags else "",
                    f"kinds={kinds!r}" if kinds else "",
                    f"family={family!r}" if family else "",
                )
                if p
            ]
            lines.append(f"_Filtered by {', '.join(parts)}._")

        for category, slugs in groups:
            lines.append("")
            lines.append(f"## {category}")
            lines.append(
                render_agent_table(
                    [
                        {
                            "slug": _slug_with_aliases(slug),
                            "title": self._index_title_for(slug),
                            "size": _skill_size_cell(slug),
                        }
                        for slug in slugs
                    ],
                    schema=["slug", "title", "size"],
                )
            )

        if uncategorised:
            lines.append("")
            lines.append(f"## Other ({len(uncategorised)})")
            lines.append(
                render_agent_table(
                    [
                        {
                            "slug": _slug_with_aliases(slug),
                            "title": self._index_title_for(slug),
                            "size": _skill_size_cell(slug),
                        }
                        for slug in uncategorised
                    ],
                    schema=["slug", "title", "size"],
                )
            )

        # F17: the "Hidden" section (skills whose subject kind isn't
        # wired in this build) was useful as a developer / operator
        # audit but pure noise for the agent — those skills are
        # unreachable until configuration changes, which is not the
        # agent's concern. Dropped here; ``hidden_slugs`` stays
        # computed in case a future operator view wants to expose
        # it under a separate path.
        del hidden_slugs

        # Suggested starting commands — explicitly labelled as
        # examples rather than reusing the generic "Next:" trailer.
        # The picky reviewer (round 2) flagged the old phrasing as
        # ambiguous (the agent couldn't tell if these were new skills
        # or recipe shortcuts). Now they're named for what they are.
        lines.append("")
        lines.append("## Suggested starting commands")
        lines.append("")
        lines.append(
            "These are example invocations — paste verbatim to land somewhere useful."
        )
        lines.append("")
        lines.append(
            render_agent_table(
                [
                    {
                        "command": 'get {"path": "skill/get", "id": "precis-overview"}',
                        "purpose": "orientation: four tools, one address scheme",
                    },
                    {
                        "command": 'get {"path": "skill/get", "id": "precis-help"}',
                        "purpose": "active kinds + verbs on this server",
                    },
                    {
                        "command": 'get {"path": "skill/get", "id": "toc"}',
                        "purpose": "table of contents with synopses",
                    },
                    {
                        "command": 'search {"t": "skill", "q": "your goal in plain language"}',
                        "purpose": "fuzzy lookup by topic",
                    },
                ],
                schema=["command", "purpose"],
            )
        )
        if write_hidden:
            lines.extend(
                [
                    "",
                    f"{write_hidden} write-only "
                    f"{'skill' if write_hidden == 1 else 'skills'} "
                    "hidden (read-only connection)",
                ]
            )
        if domain_hidden and domain is not None:
            lines.extend(["", _domain_hidden_note(domain_hidden, domain.name)])
        return Response(body="\n".join(lines))

    def _index_title_for(self, slug: str) -> str:
        """Title to render next to ``slug`` in the index.

        Prefers the synth-skill description when ``slug`` is a synth;
        falls back to the markdown front-matter ``title:`` for file
        skills. Empty string when both miss so the TOON column stays
        well-formed.
        """
        synth_desc = self._SYNTHESIZED_SKILLS.get(slug)
        if synth_desc is not None:
            return synth_desc
        return _skill_title(slug) or ""

    def _render_toc(
        self,
        *,
        tag: str | None = None,
        tags: list[str] | str | None = None,
        kinds: str | None = None,
        family: str | None = None,
        by: str | None = None,
        category: str | None = None,
    ) -> str:
        """Render the synthesised ``precis-toc`` (alias: ``toc``) skill.

        Lists every available skill with its title and a one-line
        synopsis pulled from the first paragraph after front-matter.
        Filtered the same way the index is — skills whose subject
        kind isn't wired or whose status is ``planned`` are listed
        in a separate "Hidden" section so an agent scanning the TOC
        sees the live set first. ``tag=``/``kinds=`` further narrow the
        listing to one ``tags:``/``kinds:`` frontmatter axis value
        (docs/backlog/skill-graph.md slice 1) — HONORED here, not
        swallowed. ``category=`` (gr514221) drills to a single group's
        table; the unfiltered render opens with the Categories menu
        advertising it so the first page is the whole decision
        surface.

        This is the embedding-search-poor-cousin: substring match
        on titles + summaries gets close enough for a 25-skill
        corpus, and the user can always
        ``search(kind='skill', q=...)`` for fuzzier lookup.
        """
        # Same category-driven layout as the index, but with the
        # synopsis column added so a skim-reading agent can decide
        # which slug to fetch in full.
        import textwrap

        from precis._result_budget import result_context_cap

        # Only the bare entry-point call may fall back to the compact
        # slug-only render; any narrowing keeps the full rows.
        filtered = any(v is not None for v in (tag, tags, kinds, family, by, category))
        synth = list(self._SYNTHESIZED_SKILLS.keys())
        file_slugs = sorted(_list_skills())
        if by is not None and by != "family":
            raise BadInput(
                f"unknown toc grouping by={by!r}",
                options=["family"],
                next='get {"path": "skill/get", "id": "toc", "by": "family"}',
            )
        wanted = _axis_filter_set(
            tag=tag,
            tags=tags,
            kinds=kinds,
            family=family,
            stale_slugs=self._stale_slugs_for(tag, tags),
        )
        if wanted is not None:
            synth = []
            file_slugs = [s for s in file_slugs if s in wanted]
        # gr572721: same domain fence as the index — a bound domain
        # narrows the default listing to its skill families;
        # ``family=`` is the explicit door past it.
        domain = current_domain() if family is None else None
        domain_hidden: list[str] = []
        if domain is not None and domain.families is not None:
            served: list[str] = []
            for s in file_slugs:
                if _skill_family_of(s) in domain.families:
                    served.append(s)
                else:
                    domain_hidden.append(s)
            file_slugs = served
        # gr512233 slice 3: same write-fence omission as the index —
        # a read connection gets no ``scope: write`` rows plus a
        # footer saying how many went.
        write_hidden = 0
        if current_scope() == "read":
            kept = [s for s in file_slugs if not _skill_is_write_only(s)]
            write_hidden = len(file_slugs) - len(kept)
            file_slugs = kept
        active: list[str] = list(synth)
        hidden: list[tuple[str, str]] = []
        for slug in file_slugs:
            if _availability_gap(slug, hub=self.hub) is not None:
                hidden.append((slug, _skill_title(slug) or slug))
            else:
                active.append(slug)

        groups: list[tuple[str, list[str]]]
        uncategorised: list[str]
        if by == "family":
            fam_map: dict[str, list[str]] = {}
            for slug in active:
                fam_map.setdefault(_skill_family_of(slug), []).append(slug)
            groups = sorted(fam_map.items())
            uncategorised = []
        else:
            groups, uncategorised = _categorise_skills(active, tags_for=_skill_tags)

        # gr514221: ``args={'category': '<name>'}`` drills to one group's
        # table — the unfiltered toc is ~34 KB, so its first page (or a
        # folded head) never reached the rows an agent was after. The
        # unfiltered render below opens with a compact Categories menu
        # naming this arg per group, so the decision surface lands
        # inside the first page. Match is case-insensitive substring
        # and must resolve to exactly one rendered group.
        if category is not None:
            names = [name for name, _ in groups]
            if uncategorised:
                names.append("Other")
            needle = category.strip().lower()
            hits = [n for n in names if needle in n.lower()]
            if len(hits) != 1:
                raise BadInput(
                    f"unknown toc category {category!r}",
                    options=names,
                    next=f"{render_verb('get', 'skill', id='toc', category=names[0] if names else 'orientation')}",
                )
            chosen = hits[0]
            if chosen == "Other":
                groups, uncategorised = [], uncategorised
            else:
                groups = [(n, s) for n, s in groups if n == chosen]
                uncategorised = []

        total_active = sum(len(members) for _, members in groups) + len(uncategorised)

        if category is not None:
            lines = [
                f"# precis-toc — {chosen} ({total_active} "
                f"{'skill' if total_active == 1 else 'skills'})",
                "",
                'all categories: get {"path": "skill/get", "id": "toc"}',
                "",
            ]
        else:
            lines = [
                f"# precis-toc — {total_active} skills grouped by purpose",
                "",
            ]
        if wanted is not None:
            parts = [
                p
                for p in (
                    f"tag={tag!r}" if tag else "",
                    f"kinds={kinds!r}" if kinds else "",
                    f"family={family!r}" if family else "",
                )
                if p
            ]
            lines[-1] = f"_Filtered by {', '.join(parts)}._"
            lines.append("")

        usage = self._usage_map()
        now = datetime.now(UTC)
        toc_schema = ["slug", "title", "synopsis", "size"] + (
            ["read"] if usage is not None else []
        )

        if category is None:
            # The compact menu first — the per-category tables below
            # overflow the first page, so this is the part that must
            # land inside it (gr514221). Each row's ``open`` value is a
            # paste-ready drill that re-serves only that group's table.
            menu_rows = [
                {
                    "category": name,
                    "skills": str(len(slugs)),
                    "open": f'"category": {json.dumps(name.split(" ", 1)[0].lower(), ensure_ascii=False, default=str)}',
                }
                for name, slugs in groups
            ]
            if uncategorised:
                menu_rows.append(
                    {
                        "category": "Other",
                        "skills": str(len(uncategorised)),
                        "open": '"category": "other"',
                    }
                )
            lines.append("## Categories")
            lines.append("")
            lines.append(
                render_agent_table(menu_rows, schema=["category", "skills", "open"])
            )
            lines.append("")

        fam_n = Counter(_skill_family_of(s) for s in active)
        big = [f"{f} {n}" for f, n in fam_n.most_common() if n >= 2]
        if big and by != "family":
            lines.append(
                "families: " + " · ".join(big) + " — narrow with "
                '"family": "<f>" / "tag": "<t>", or group with '
                '"by": "family"'
            )
            lines.append("")

        def _row_for(slug: str) -> dict[str, str]:
            synth_desc = self._SYNTHESIZED_SKILLS.get(slug)
            if synth_desc is not None:
                title = synth_desc
                synopsis = ""
            else:
                title = _skill_title(slug) or slug
                synopsis = _skill_synopsis(slug)
            row = {
                "slug": _slug_with_aliases(slug),
                "title": title,
                "synopsis": synopsis,
                "size": _skill_size_cell(slug),
            }
            if usage is not None:
                row["read"] = (
                    ""
                    if synth_desc is not None
                    else _age_label(usage.get(slug, (None, 0))[0], now)
                )
            return row

        head_lines = list(lines)
        for group_name, slugs in groups:
            lines.append(f"## {group_name} ({len(slugs)})")
            lines.append("")
            lines.append(
                render_agent_table(
                    [_row_for(s) for s in slugs],
                    schema=toc_schema,
                )
            )
            lines.append("")

        if uncategorised:
            lines.append(f"## Other ({len(uncategorised)})")
            lines.append("")
            lines.append(
                render_agent_table(
                    [_row_for(s) for s in uncategorised],
                    schema=toc_schema,
                )
            )
            lines.append("")
        full_sections = lines[len(head_lines) :]

        # F17: hidden skills (subject kind not wired in this build)
        # dropped from the agent-facing list — unreachable from the
        # current configuration, so showing them just adds noise.
        del hidden

        # Same explicit "these are examples" framing as the index —
        # avoids the picky reviewer's complaint that the Next: trailer
        # blurred the line between commands and skills.
        lines.append("## Suggested starting commands")
        lines.append("")
        lines.append(
            "These are example invocations — paste verbatim to land somewhere useful."
        )
        lines.append("")
        lines.append(
            render_agent_table(
                [
                    {
                        "command": 'search {"t": "skill", "q": "your goal in plain language"}',
                        "purpose": "fuzzy lookup by topic",
                    },
                    {
                        # "paste verbatim" is promised above — a
                        # ``<slug>`` template contradicts that (it 400s
                        # unless substituted; ``_SKILL_ID_RE`` rejects
                        # ``<``/``>``). Use a real, always-valid slug
                        # instead, same as the index's suggestion table.
                        "command": 'get {"path": "skill/get", "id": "toc"}',
                        "purpose": "fetch a skill by slug (any row above works too)",
                    },
                ],
                schema=["command", "purpose"],
            )
        )
        if write_hidden:
            lines.extend(
                [
                    "",
                    f"{write_hidden} write-only "
                    f"{'skill' if write_hidden == 1 else 'skills'} "
                    "hidden (read-only connection)",
                ]
            )
        if domain_hidden and domain is not None:
            lines.extend(["", _domain_hidden_note(domain_hidden, domain.name)])
        full = "\n".join(lines)
        if filtered or len(full.encode("utf-8")) <= result_context_cap():
            return full

        # Unfiltered entry-point call over the response budget: swap the
        # per-category row tables for slug-only lists so every skill's
        # existence lands in the first page; titles and synopses come
        # from the category drill. The header, Categories menu, families
        # line and the footer sections are the same lines as above.
        compact: list[str] = []
        for group_name, slugs in [*groups, ("Other", uncategorised)]:
            if not slugs:
                continue
            compact.append(f"## {group_name} ({len(slugs)})")
            compact.append("")
            # break_on_hyphens=False is load-bearing: every slug is
            # hyphenated, and the default would wrap inside one.
            compact.append(
                textwrap.fill(
                    ", ".join(slugs),
                    width=88,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
            compact.append("")
        compact.append(
            "Slugs only (the full listing exceeds the response budget). "
            "Titles and synopses: open a category with "
            'get {"path": "skill/get", "id": "toc", "category": "<c>"} from the '
            'Categories table, or search {"t": "skill", "q": "<goal>"}.'
        )
        compact.append("")
        footer = lines[len(head_lines) + len(full_sections) :]
        return "\n".join([*head_lines, *compact, *footer])

    def _render_help(self) -> str:
        """Render the synthesized ``precis-help`` skill.

        Lists every kind currently active in this server's registry,
        grouped by class (state / cache / file / paid), with the verbs
        each supports. When the registry isn't wired (e.g. unit tests
        that build a SkillHandler directly), falls back to a static
        introduction.
        """
        lines = [
            "# precis-help",
            "",
            "What this server can do **right now** - active kinds",
            "and supported verbs, generated from the live hub.",
            "",
        ]
        if self.hub is None:
            lines.append(
                "_(hub not wired; see precis-overview for the canonical list.)_"
            )
            return "\n".join(lines)

        # Pull the canonical verb order from the protocol so this
        # renderer never goes stale when a new verb is added — every
        # kind's row reflects exactly what the live dispatch table
        # advertises via ``Hub.verbs_for(kind)``.
        rows: list[tuple[str, str, str]] = []  # (kind, verbs, desc)
        for kind in sorted(self.hub.kinds):
            handler = self.hub.handler_for(kind)
            spec = handler.spec
            live_verbs = self.hub.verbs_for(kind)
            ordered = [v for v in _ALL_VERBS if v in live_verbs]
            verb_str = " / ".join(ordered)
            desc = (spec.description or "").splitlines()[0] if spec.description else ""
            if len(desc) > 90:
                desc = desc[:87] + "…"
            rows.append((kind, verb_str, desc))

        if not rows:
            lines.append("_(no kinds available)_")
            return "\n".join(lines)

        lines.append(
            render_agent_table(
                [
                    {"kind": kind, "verbs": verbs, "description": desc}
                    for kind, verbs, desc in rows
                ],
                schema=["kind", "verbs", "description"],
            )
        )
        lines.append("")
        lines.append(
            f"**{len(rows)} kinds active.** "
            "For deeper docs on any kind, try "
            '`get {"path": "skill/get", "id": "precis-<kind>-help"}`.'
        )
        return "\n".join(lines)

    def _render_layout(self) -> list[str]:
        """The **Layout** lines of ``precis-status`` on a copied database:
        the copy verdict read at boot and the core kinds served from it."""
        from precis.content import core_kinds

        hub = self.hub
        served = sorted(
            k for k in core_kinds() if hub is not None and hub.handler_for(k)
        )
        return [
            "copied: content is read from schema `core`; the old content "
            "tables are frozen",
            f"served core kinds: {', '.join(served) or '(none)'}",
        ]

    def _render_status(self) -> str:
        """Render the synthesised ``precis-status`` skill.

        Four sections:

        1. **Build** — ``served_sha``/``served_from`` (the commit this
           process executes), ``image_sha`` and the baked build
           metadata, ``source_drift`` and ``build_age``, then one
           ``⚠ WARN`` line per staleness finding (drift unknown, tree
           moved, build older than :data:`_BUILD_AGE_WARN_DAYS`) or per
           degraded prepare-step marker (a failed runtime dep sync —
           gr529877). Any WARN makes the overall verdict ``WARN``
           rather than ``OK``.
           Surfaces ``"unknown"`` when the image was built without the
           build-args (so the response still answers "what is this
           build" honestly).
        2. **Runtime** — live process facts: container hostname, OS
           platform, python version, pid, uptime.
        3. **Database** — connected DB host/port/name/user, server
           version, and the highest applied migration. Renders an
           ``unreachable`` line instead of crashing when the DB is
           down — this is the surface you hit *because* something is
           wrong.
        4. **Optional dependencies** — original import probe table.

        Pure introspection. The DB read is a single round-trip;
        everything else is in-process.
        """
        lines = [
            "# precis-status",
            "",
            "Build + runtime + DB + optional-dependency health probe.",
            "",
        ]
        last_exit = _render_last_exit_note()
        if last_exit is not None:
            lines.append(f"**{last_exit}**")
            lines.append("")
        staleness = self._status_cached("staleness", _staleness_for_status)
        stale_warnings = staleness.warnings()
        prepare_warnings = _prepare_status_warnings()
        lines += [
            "**Build**",
            "",
            render_agent_table(
                [
                    {"field": field, "value": value}
                    for field, value in _collect_build_info(staleness)
                ],
                schema=["field", "value"],
            ),
        ]
        # gr458061: a stale process whose status page read "Overall: OK"
        # cost two false root-cause analyses. Anything that cannot be shown
        # fresh is said out loud here, next to the fields it qualifies.
        for warning in stale_warnings + prepare_warnings:
            lines.extend(["", f"**⚠ {warning}**"])
        lines += [
            "",
            "**Runtime**",
            "",
            render_agent_table(
                [
                    {"field": field, "value": value}
                    for field, value in _collect_runtime_info()
                ],
                schema=["field", "value"],
            ),
            "",
            "**Database**",
            "",
        ]
        store = getattr(self.hub, "store", None) if self.hub is not None else None
        db_info = self._status_block(
            "db_info", lambda: _collect_database_info(store), as_lines=False
        )
        if isinstance(db_info, str):
            lines.append(f"_{db_info}_")
        else:
            lines.append(
                render_agent_table(
                    [{"field": field, "value": value} for field, value in db_info],
                    schema=["field", "value"],
                )
            )
        # Which layout the content is read from. On a copied database the
        # old-table index counts below would describe frozen tables, so the
        # copy verdict and the served core kinds replace them. An uncopied
        # database renders as before.
        if self._copied_database:
            lines.extend(["", "**Layout**", ""])
            lines.extend(self._render_layout())
        # gr484241 / gr486840: agents read refs.meta, ref_tags and chunk
        # text through prod-psql because nothing here named the MCP reads.
        lines.extend(["", "**Introspection (no SQL needed)**", ""])
        lines.extend(_INTROSPECTION_POINTERS)
        lines.extend(["", "**Dark switches**", ""])
        lines.extend(
            self._status_block("dark_switches", lambda: _render_dark_switches(store))
        )
        lines.extend(["", "**Fleet utilisation (last hour)**", ""])
        copied = self._copied_database
        lines.extend(
            self._status_block(
                "fleet_utilisation",
                lambda: _render_fleet_utilisation(store, copied=copied),
            )
        )
        lines.extend(["", "**Tool-call latency (last hour, all processes)**", ""])
        lines.extend(
            self._status_block("tool_latency", lambda: _render_tool_latency(store))
        )
        if not copied:
            lines.extend(["", "**Indexes**", ""])
            lines.extend(
                self._status_block("ann_indexes", lambda: _render_ann_indexes(store))
            )
        lines.extend(["", "**Embedder**", ""])
        embedder = getattr(self.hub, "embedder", None) if self.hub is not None else None
        if embedder is None:
            lines.append(
                "_no embedder wired — semantic search is unavailable "
                "(every search runs lexical-only)_"
            )
        else:
            embedder_rows = self._status_cached(
                "embedder_info", lambda: _collect_embedder_info(embedder)
            )
            lines.append(
                render_agent_table(
                    [{"field": f, "value": v} for f, v in embedder_rows],
                    schema=["field", "value"],
                )
            )
            # gr249198: the "mock" backend never raises, so a session
            # that boots with it produces zero semantic hits on every
            # real corpus, silently and forever — the existing
            # degrade-to-lexical paths (which key off a caught
            # ``Upstream``) never fire because mock never raises.
            # Reading the LIVE embedder object (not env) here is the
            # point: env can look correct while the wired backend
            # isn't.
            if not getattr(embedder, "is_production", True):
                lines.append("")
                lines.append(
                    "**⚠ semantic search is non-functional.** The active "
                    "embedder is `mock` (deterministic hash vectors, not a "
                    "trained model) — every semantic/hybrid search will "
                    "silently return zero real matches. Do not read that "
                    "as 'nothing in the corpus'. Fix by wiring a real "
                    "backend (`PRECIS_EMBEDDER=bge-m3` or `remote`) and "
                    "restarting."
                )

        lines.extend(
            [
                "",
                "**Optional dependencies**",
                "",
                "Each row tags the Python module that backs a precis "
                "kind or affordance, and reports whether it imports "
                "cleanly in this venv.",
                "",
            ]
        )

        # The import probes are themselves cold cost (gr541005: a cold
        # ``sentence_transformers`` import alone is seconds) — cached
        # like the DB sections; dep availability is process-stable.
        rows = self._status_cached("dep_probes", lambda: _optional_dep_rows(embedder))
        worst = (
            "DEGRADED"
            if any(
                not (status.startswith("OK") or status.startswith("n/a"))
                for _l, status, _b, _h in rows
            )
            else "OK"
        )

        lines.append(
            render_agent_table(
                [
                    {
                        "module": label,
                        "status": status,
                        "backs": backs,
                        "install_hint": hint if not status.startswith("OK") else "",
                    }
                    for label, status, backs, hint in rows
                ],
                schema=["module", "status", "backs", "install_hint"],
            )
        )
        if worst == "OK" and (stale_warnings or prepare_warnings):
            worst = "WARN"
        lines.append("")
        lines.append(f"**Overall: {worst}**")
        if worst == "DEGRADED":
            lines.append(
                "\nMissing entries above mean the listed kinds will "
                "raise at runtime even though `tools/list` advertises "
                "them.  Install the missing extra and restart the MCP."
            )
        if stale_warnings:
            lines.append(
                f"\n{len(stale_warnings)} staleness warning"
                f"{'s' if len(stale_warnings) != 1 else ''} under **Build** "
                "above: the code this process serves may not be the code you "
                "expect. Verify there before trusting a negative result."
            )

        # Embedder + store are deeper than a bare import probe, but
        # cheap to surface from the bound hub when wired.
        if self.hub is not None:
            try:
                kinds = sorted(self.hub.kinds)
            except Exception:  # pragma: no cover
                kinds = []
            if kinds:
                lines.append("")
                lines.append(
                    f"**Registered kinds ({len(kinds)}):** " + ", ".join(kinds)
                )
            # The same verdicts the MCP instructions banner carries. A kind
            # that failed its gate (a plugin that would not import, a missing
            # env var) is otherwise invisible here: it is simply absent from
            # the list above, and the CLI path never shows the banner.
            from precis.kind_gate import format_unavailable

            unavailable = format_unavailable(
                getattr(self.hub, "loadabilities", None) or {}
            )
            if unavailable:
                lines.append("")
                lines.append(f"**{unavailable}**")
        return "\n".join(lines)

    def _status_block(
        self, key: str, compute: Callable[[], Any], *, as_lines: bool = True
    ) -> Any:
        """A database block of ``precis-status`` that cannot raise.

        The status read is what an operator opens when something is wrong:
        a block whose source fails for any reason (an unreadable migration
        ledger, a table that is not on this layout) renders one stated
        line instead of failing the whole read. Not cached, like a
        :class:`_ProbeUnavailable` fallback. The cause goes to the server
        log only: an exception can carry connection or driver details that
        do not belong in a reply."""
        try:
            return self._status_cached(key, compute)
        except Exception:
            log.warning("precis-status block %s failed", key, exc_info=True)
            line = (
                f"unavailable: the {_STATUS_BLOCK_NAMES.get(key, key)} could not "
                "be read; retry in a minute (the server log has the cause)"
            )
            return [f"_{line}_"] if as_lines else line

    def _status_cached(self, key: str, compute: Callable[[], Any]) -> Any:
        """One ``precis-status`` section behind the TTL cache (gr541005).

        A cold render serialises several DB round-trips, a second
        migrator connection, git probes and dep imports — measured 82 s
        server-side on the first get after a restart. Caching each
        section for :data:`_STATUS_CACHE_TTL_S` keeps a repeat render
        sub-second while every fact still ages within a minute.

        Only a successful compute is stored: a probe that reports its
        failure by raising :class:`_ProbeUnavailable` has its rendered
        fallback returned to the caller but never cached — a boot warm
        that ran before the DB was up would otherwise pin
        "unreachable" for the whole TTL past recovery. Concurrent cold
        renders of the same key single-flight behind one per-key lock;
        a warm key pays only a dict read, so a slow probe never blocks
        a section that is already warm.
        """
        ttl = _status_cache_ttl_s()
        hit = self._status_cache.get(key)
        if hit is not None and self._status_clock() - hit[0] < ttl:
            return hit[1]
        with self._status_lock:
            lock = self._status_locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._status_cache.get(key)
            if hit is not None and self._status_clock() - hit[0] < ttl:
                return hit[1]
            try:
                value = compute()
            except _ProbeUnavailable as exc:
                return exc.rendered
            self._status_cache[key] = (self._status_clock(), value)
            return value

    def warm_status(self) -> None:
        """Fill the status cache on a daemon thread — gr541005.

        Called by ``server._warm_skill_status_background`` right before
        the transport takes over so the first request-path
        ``precis-status`` reads sections a boot-time pass already paid
        for, rather than paying them inside a tool call. Runs once;
        the TTL keeps the sections fresh afterwards.
        """
        with self._status_lock:
            if self._status_warm_started:
                return
            self._status_warm_started = True

        def _warm() -> None:
            try:
                self._render_status()
            except Exception:  # pragma: no cover — a warm must not break boot
                log.exception("precis-status background warm failed")

        threading.Thread(target=_warm, name="precis-status-warmup", daemon=True).start()


# ---------------------------------------------------------------------------
# Build / runtime / DB collectors — used by ``precis-status``
# ---------------------------------------------------------------------------


#: Seconds a ``precis-status`` section may serve from the handler's TTL
#: cache (gr541005). Long enough that a status call is sub-second under
#: polling, short enough that the facts (drift, fleet busy share,
#: latency percentiles — all "last hour" aggregates anyway) stay honest.
#: ``PRECIS_STATUS_CACHE_TTL_S`` overrides; ``0`` disables caching.
_STATUS_CACHE_TTL_S = 60.0

#: The reader's name of each guarded ``precis-status`` block
#: (``SkillHandler._status_block``), for its unavailable line.
_STATUS_BLOCK_NAMES: dict[str, str] = {
    "db_info": "database facts",
    "dark_switches": "dark-switch table",
    "fleet_utilisation": "fleet utilisation",
    "tool_latency": "tool-call latency",
    "ann_indexes": "index table",
}


def _status_cache_ttl_s() -> float:
    raw = (os.environ.get("PRECIS_STATUS_CACHE_TTL_S") or "").strip()
    try:
        return float(raw) if raw else _STATUS_CACHE_TTL_S
    except ValueError:
        return _STATUS_CACHE_TTL_S


class _ProbeUnavailable(Exception):
    """A status probe's transient-failure signal (gr541005).

    Probes raise it carrying the rendered fallback (``unreachable: …``,
    a ``_Staleness`` whose tree read failed) so ``_status_cached``
    hands the caller exactly what a success would have produced — but
    stores nothing. A cached failure would pin "down" for the whole
    TTL: the boot warm that ran before the DB came up reported it
    unreachable for a minute after it recovered.
    """

    def __init__(self, rendered: Any) -> None:
        super().__init__()
        self.rendered = rendered


#: Process start time. Captured at module import so ``uptime_seconds``
#: in ``precis-status`` reflects how long the server has been live.
_STARTED_AT: datetime = datetime.now(UTC)


def _live_git_info() -> dict[str, str]:
    """Read the git state of the *source tree the running code loaded from*.

    Shells ``git`` against the directory holding ``precis/__init__.py``
    (``Path(precis.__file__).parent``). When ``git`` cannot answer, falls
    back to :func:`_dotgit_info`, which parses ``.git`` directly. Returns
    ``{}`` when that dir is not inside a git checkout at all — an installed
    wheel in ``site-packages`` — so a baked Docker image (which answers via
    :data:`_BUILD_ENV_KEYS` env vars instead) is unaffected.

    Complements the build-time env vars: those describe the *image*, this
    describes a *live checkout* (local dev, an editable install, or the
    cluster's ``uv``/``pip``-from-git checkout — none of which run
    ``scripts/build-image``). Keys match the :data:`_BUILD_ENV_KEYS`
    labels so :func:`_collect_build_info` can fall back field-by-field.

    Every ``git`` call is wrapped: this must never raise at import time.
    """
    import precis

    src = Path(precis.__file__).resolve().parent
    return _git_cli_info(src) or _dotgit_info(src)


def _git_cli_info(src: Path) -> dict[str, str]:
    """The ``git``-binary half of :func:`_live_git_info`; ``{}`` if git can't answer."""

    def _git(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(src), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    top = _git("rev-parse", "--show-toplevel")
    if top is None:
        # Not a git checkout (installed wheel), no git binary, or git
        # refusing the tree — the ``.git`` parser gets the next look.
        return {}

    info: dict[str, str] = {"source_path": top}
    if (sha := _git("rev-parse", "HEAD")) is not None:
        info["git_sha"] = sha
        info["git_sha_short"] = sha[:12]
    if (branch := _git("rev-parse", "--abbrev-ref", "HEAD")) is not None:
        info["git_branch"] = branch
    if (describe := _git("describe", "--tags", "--always", "--dirty")) is not None:
        info["git_describe"] = describe
    if (last_tag := _git("describe", "--tags", "--abbrev=0")) is not None:
        info["git_last_tag"] = last_tag
    # ``rev-parse --show-toplevel`` already succeeded, so git works here:
    # an empty ``status --porcelain`` means a genuinely clean tree.
    info["git_dirty"] = "true" if _git("status", "--porcelain") else "false"
    return info


def _dotgit_info(src: Path) -> dict[str, str]:
    """Checkout identity of ``src``'s tree read from ``.git`` without git.

    The lane gr458061's per-session container needed and did not have:
    ``/app`` there is a read-only bind mount of the live main checkout,
    ``.git`` included, owned by another uid — where ``git`` refuses to
    operate ("dubious ownership") and :func:`_git_cli_info` returns ``{}``.
    With nothing else under the import path to say which commit the
    served files are, the image's baked ``PRECIS_GIT_SHA`` won and
    ``precis-status`` reported a three-week-old image sha for a tree that
    was current to the minute. Walking up from the import path to the
    nearest ``.git`` and parsing it with the watchdog's reader (the same
    three files, no subprocess) makes the mounted tree visible.

    Same partiality as the watched lane: a sha and a branch, no
    ``git_dirty``/``git_describe``/``git_last_tag`` — those need real git.
    ``site-packages`` is excluded so a venv living inside a checkout does
    not pass the checkout's HEAD off as the identity of an installed wheel.
    """
    if "site-packages" in src.parts:
        return {}
    for root in (src, *src.parents):
        if (root / ".git").exists():
            break
    else:
        return {}
    try:
        from precis.install_watchdog import checkout_fingerprint

        sha = checkout_fingerprint(root)
    except Exception:  # pragma: no cover — must never raise at import
        return {}
    info = {"source_path": str(root)}
    if sha is None:
        return info
    info.update({"git_sha": sha, "git_sha_short": sha[:12]})
    if (branch := _head_ref_branch(root)) is not None:
        info["git_branch"] = branch
    return info


def _dist_git_info() -> dict[str, str]:
    """Git identity recovered from installed distribution metadata (PEP 610).

    A ``pip``/``uv`` install straight from a git URL — the cluster's
    ``… @ git+https://…@main`` install, or a Docker image whose install
    step pulls from git — records the *resolved* commit in the wheel's
    ``direct_url.json``. That file survives into ``site-packages`` with
    **no ``.git`` and no build-args**, so it is the only self-identifying
    signal such an install has: without it both the from-git venv on the
    cluster and a git-sourced image report a bare ``unknown``. Returns the
    subset of ``git_sha`` / ``git_sha_short`` / ``git_branch`` it can fill;
    ``{}`` when the package was not installed from a VCS URL (a local
    ``pip install .`` records a ``dir_info`` instead, with no commit).

    Wrapped end-to-end: metadata access must never raise at import time.
    """
    try:
        import json
        from importlib.metadata import distribution

        raw = distribution("precis-mcp").read_text("direct_url.json")
        if not raw:
            return {}
        vcs = json.loads(raw).get("vcs_info") or {}
    except Exception:  # pragma: no cover — defensive around the metadata surface
        return {}
    commit = vcs.get("commit_id")
    if not commit:
        return {}
    info: dict[str, str] = {"git_sha": commit, "git_sha_short": commit[:12]}
    # ``requested_revision`` is the ref the user asked for (branch/tag) — the
    # closest thing an installed-from-git wheel has to a branch name.
    if req := vcs.get("requested_revision"):
        info["git_branch"] = req
    return info


#: Git identity from the installed distribution's ``direct_url.json``, frozen
#: at process start for the same reason as :data:`_SOURCE_GIT_INFO`. The
#: fallback that lets a wheel-in-``site-packages`` install (cluster venv,
#: git-sourced image) still name its commit.
_DIST_GIT_INFO: dict[str, str] = _dist_git_info()


def _watched_checkout_git_info() -> dict[str, str]:
    """Git identity of the checkout the *executing* code was taken from.

    The lane that exists because the other three cannot answer for the
    shared session server (gr457361). There, the entrypoint snapshot-copies
    the bind-mounted ``/src`` into ``/app`` *without* ``.git`` and the
    process imports from ``/app``, so :func:`_live_git_info` returns ``{}``
    and the only remaining non-empty source is the image's baked
    ``PRECIS_GIT_SHA`` — which describes the venv built weeks earlier, not
    the code being served. Measured: a reported sha from 2026-09-08 beside
    ``/app`` carrying a change landed 2026-09-30.

    ``/app`` is copied from the watched tree at container start, so that
    tree's HEAD *at import* is the identity of what runs. Frozen here for
    the same reason :data:`_SOURCE_GIT_INFO` is frozen, and read via
    :func:`~precis.install_watchdog.checkout_fingerprint`, which parses
    ``.git`` directly rather than shelling out — the watched tree is
    typically a read-only mount owned by another uid, where ``git`` refuses
    to operate at all.

    Deliberately partial: a HEAD sha and the branch its ref names are all
    ``.git`` yields without git. ``git_dirty``, ``git_describe`` and
    ``git_last_tag`` are left absent rather than borrowed from the baked
    env — a ``git_dirty: false`` next to a foreign sha reads as "clean and
    verified" and made the stale sha look corroborated, which is the half
    of this defect that survived the first read.
    """
    try:
        from precis.install_watchdog import checkout_fingerprint, watched_checkout_root

        root = watched_checkout_root()
        if root is None:
            return {}
        sha = checkout_fingerprint(root)
        if sha is None:
            return {}
        info = {
            "git_sha": sha,
            "git_sha_short": sha[:12],
            "source_path": str(root),
        }
        if (branch := _head_ref_branch(root)) is not None:
            info["git_branch"] = branch
        return info
    except Exception:  # pragma: no cover — must never raise at import
        return {}


def _head_ref_branch(root: Path) -> str | None:
    """Branch name from ``<root>/.git/HEAD``, or ``None`` if detached.

    Only the symbolic-ref case is handled: a detached HEAD holds a sha and
    has no branch to report, which is the honest answer there.
    """
    try:
        from precis.install_watchdog import resolve_git_dir

        git_dir = resolve_git_dir(root)
        if git_dir is None:
            return None
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return None
        ref = head.split(":", 1)[1].strip()
        return ref.rpartition("/")[2] or None
    except (OSError, ValueError, IndexError):
        return None


#: Live git state of the running source tree, **frozen at process start**
#: (module import). Freezing is deliberate: ``precis-status`` answers "which
#: commit is *this process* running", not "what does the checkout say now".
#: If the checkout is later moved ahead (``git pull`` / a ship reset) without
#: restarting, this stays at the loaded sha — so the drift is *visible* and
#: the reader knows to restart, rather than a fresh on-demand read falsely
#: reporting "current". Mirrors how the baked env vars freeze at build time.
#: Assigned here, after :func:`_head_ref_branch`, because the ``.git``
#: fallback runs at import and needs it defined.
_SOURCE_GIT_INFO: dict[str, str] = _live_git_info()

#: Git identity of the watched checkout, **frozen at process start** — the
#: sha this process booted from, not whatever the tree says now. The drift
#: between the two is reported separately by :func:`_source_drift`.
_WATCHED_GIT_INFO: dict[str, str] = _watched_checkout_git_info()


def _real_baked(env_name: str) -> str | None:
    """The value of a build-arg env var, but only if it is a *real* one.

    ``docker/Dockerfile`` defaults every ``PRECIS_GIT_*`` / ``PRECIS_BUILD_*``
    ARG to the literal string ``"unknown"`` and bakes it as an ``ENV`` — so a
    bare ``docker build`` (no ``--build-arg``, i.e. not run through
    ``scripts/build-image``) still yields a well-formed image, but with every
    field set to ``"unknown"``. That truthy-but-empty value must **not** be
    mistaken for a genuine image identity, or the status call reports
    ``git_source: image-build`` with an all-``unknown`` body and the fallback
    chain never runs. Treat ``unknown``/blank as absent.
    """
    val = os.environ.get(env_name)
    if val is None:
        return None
    val = val.strip()
    return val if val and val.lower() != "unknown" else None


#: Build-metadata env vars baked into the image by ``scripts/build-image``.
#: Each entry is ``(env name, display label)``. Order is the render order.
#: Unset vars fall through to the literal string ``"unknown"`` — the
#: status response surfaces the gap honestly rather than pretending.
_BUILD_ENV_KEYS: tuple[tuple[str, str], ...] = (
    ("PRECIS_GIT_LAST_TAG", "git_last_tag"),
    ("PRECIS_GIT_SHA", "git_sha"),
    ("PRECIS_GIT_SHA_SHORT", "git_sha_short"),
    ("PRECIS_GIT_DIRTY", "git_dirty"),
    ("PRECIS_GIT_DESCRIBE", "git_describe"),
    ("PRECIS_GIT_BRANCH", "git_branch"),
    ("PRECIS_BUILD_TIME", "build_time"),
    ("PRECIS_BUILD_HOST", "build_host"),
    ("PRECIS_BUILD_USER", "build_user"),
)


def _render_last_exit_note() -> str | None:
    """One-line "why did the previous server end" note (gr341515).

    ``None`` in the common case: no previous server on this host, or this
    session already saw the breadcrumb on an earlier ``precis-status``
    call.

    Reads via
    :func:`precis.install_watchdog.consume_last_exit_breadcrumb`, which
    takes the breadcrumb off disk once per boot and then serves it once
    per MCP session — the age-out gr341515 item 3 asks for, chosen over a
    TTL/staleness check for the simpler invariant it gives, with "once"
    scoped per session so a shared server doesn't tell one caller why it
    bounced and leave the other eleven with nothing.
    """
    from precis.install_watchdog import consume_last_exit_breadcrumb

    crumb = consume_last_exit_breadcrumb()
    if crumb is None:
        return None
    written_at = crumb.get("written_at") or "unknown time"
    reason = crumb.get("reason")
    if reason == "install-swapped":
        old = crumb.get("old_fingerprint") or "unknown"
        new = crumb.get("new_fingerprint") or "unknown"
        what = f"install swapped {old}→{new}"
    elif reason == "checkout-changed":
        what = f"source checkout moved ({crumb.get('detail') or 'no detail'})"
    elif reason == "restart-requested":
        what = f"restarted on request ({crumb.get('detail') or 'no detail'})"
    elif reason == "crash":
        what = f"crashed ({crumb.get('detail') or 'no detail'})"
    elif reason == "wedged":
        # Written by the supervisor via precis.mcp_liveness.
        what = f"killed as wedged ({crumb.get('detail') or 'no detail'})"
    elif reason == "exit":
        what = "exited normally"
    else:  # pragma: no cover — forward-compat with an unrecognised reason
        what = str(reason)
    return f"previous server exited {written_at} — {what}"


#: Labels in :data:`_BUILD_ENV_KEYS` that describe a *git identity* — which
#: commit the code is. These come from **one** lane, never mixed: a sha from
#: one source beside a ``git_dirty`` from another is how the wrong sha got
#: read as corroborated (gr457361). The remaining labels
#: (``build_time``/``build_host``/``build_user``) describe the image build
#: and stay env-only, where they are unambiguous.
_GIT_IDENTITY_LABELS: frozenset[str] = frozenset(
    {
        "git_last_tag",
        "git_sha",
        "git_sha_short",
        "git_dirty",
        "git_describe",
        "git_branch",
    }
)


def _baked_git_info() -> dict[str, str]:
    """The baked-image lane as a dict, so every lane has the same shape."""
    info: dict[str, str] = {}
    for env_name, label in _BUILD_ENV_KEYS:
        if label in _GIT_IDENTITY_LABELS and (val := _real_baked(env_name)):
            info[label] = val
    return info


def _git_identity_lane() -> tuple[str, dict[str, str]]:
    """Pick the one lane that answers "which commit is this process".

    A lane qualifies only when it carries a ``git_sha``. Without one it is
    not an identity, and letting it win would blank the sha while claiming
    a source for it — which is how the test image (real
    ``PRECIS_GIT_DIRTY``, ``PRECIS_GIT_SHA=unknown``) first read as
    ``image-build`` with no sha at all.

    Order, most authoritative first:

    1. ``watched-checkout`` — :data:`_WATCHED_GIT_INFO`. Ranked top because
       it is the only lane that can be right when a process imports from a
       copy of a tree: the baked env describes the venv, not the copy.
    2. ``working-tree`` / ``image+mount`` — :data:`_SOURCE_GIT_INFO`, the
       checkout ``precis.__file__`` sits in. Named ``image+mount`` when a
       real baked ``PRECIS_GIT_SHA`` is also present: that is a live
       checkout mounted over an image's source, and the files being served
       are the mount's, not the image's (gr458061: the baked sha used to
       win here and reported a three-week-old image for a tree that was
       current). The image's own sha stays visible as ``image_sha``.
    3. ``image-build`` — the ``PRECIS_GIT_*`` build args. Correct and
       authoritative for a genuine runtime/worker image, where the baked
       sha *is* the code and there is no checkout anywhere.
    4. ``vcs-install`` — :data:`_DIST_GIT_INFO`, the commit in the wheel's
       ``direct_url.json``. The cluster's ``… @main`` venv.
    5. ``unknown`` — no git anywhere; say so rather than guess.
    """
    baked = _baked_git_info()
    source_lane = "image+mount" if baked.get("git_sha") else "working-tree"
    candidates = (
        ("watched-checkout", _WATCHED_GIT_INFO),
        (source_lane, _SOURCE_GIT_INFO),
        ("image-build", baked),
        ("vcs-install", _DIST_GIT_INFO),
    )
    for name, info in candidates:
        if info.get("git_sha"):
            return name, info
    return "unknown", {}


#: ``build_time`` older than this many days is a WARN on ``precis-status``.
#: Three days is longer than any intended gap between a build and its
#: redeploy; the 22-day-old image in gr458061 comment 6 was the only signal
#: that discriminated, and it had to be date-subtracted by hand.
#: ``PRECIS_BUILD_AGE_WARN_DAYS`` overrides.
_BUILD_AGE_WARN_DAYS = 3


def _build_age_warn_days() -> float:
    raw = (os.environ.get("PRECIS_BUILD_AGE_WARN_DAYS") or "").strip()
    try:
        return float(raw) if raw else float(_BUILD_AGE_WARN_DAYS)
    except ValueError:
        return float(_BUILD_AGE_WARN_DAYS)


def _format_age(age: timedelta) -> str:
    """``22d 4h`` / ``3h 12m`` / ``<1m`` — an age a reader need not subtract."""
    total = int(age.total_seconds())
    if total < 0:
        return "in the future"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else "<1m"


def _parse_build_time(raw: str | None) -> datetime | None:
    """``scripts/build-image``'s ``%Y-%m-%dT%H:%M:%SZ`` as an aware UTC datetime."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _commits_behind(root: Path, old: str, new: str) -> int | None:
    """``git rev-list --count old..new`` on ``root``; ``None`` when git can't."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-list", "--count", f"{old}..{new}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


@dataclass(frozen=True)
class _Staleness:
    """Everything ``precis-status`` says about whether this process is stale.

    One live computation feeds both the Build rows (``source_drift``,
    ``build_age``) and the WARN lines under them, so the two cannot
    disagree. ``drift`` is one of ``none`` / ``moved`` / ``unknown``;
    ``why_unknown`` names what could not be compared when it is
    ``unknown``. ``probe_failed`` marks an ``unknown`` that came from a
    failed read rather than from there being nothing to compare — a
    transient result the status cache must not store.
    """

    served_from: str
    drift: str
    booted: str | None = None
    now: str | None = None
    behind: int | None = None
    why_unknown: str | None = None
    build_time: str | None = None
    build_age: timedelta | None = None
    probe_failed: bool = False

    @property
    def drift_row(self) -> str:
        if self.drift == "moved" and self.booted and self.now:
            return f"moved {self.booted[:12]}→{self.now[:12]}"
        return self.drift

    @property
    def build_age_row(self) -> str:
        if self.build_age is not None:
            return f"{_format_age(self.build_age)} (built {self.build_time})"
        return "unparseable" if self.build_time else "unknown"

    def warnings(self) -> list[str]:
        """WARN lines, each one sentence a reader can act on. Empty when fresh."""
        out: list[str] = []
        if self.drift == "unknown":
            out.append(
                "WARN staleness unknown — "
                f"{self.why_unknown or 'nothing to compare the served sha against'}. "
                "Nothing here can tell whether this process is behind the code "
                "it should be serving; go by build_age and started_at, and "
                "reconnect or restart if in doubt."
            )
        elif self.drift == "moved":
            old = (self.booted or "?")[:12]
            new = (self.now or "?")[:12]
            if self.behind is not None:
                n = self.behind
                head = f"served tree is {n} commit{'s' if n != 1 else ''} behind"
            else:
                head = "served tree is behind"
            out.append(
                f"WARN {head} the mounted checkout ({old}→{new}): this process "
                f"still runs {old}; restart it to serve {new}."
            )
        if self.build_age is not None:
            limit = _build_age_warn_days()
            if self.build_age > timedelta(days=limit):
                out.append(
                    f"WARN build is {_format_age(self.build_age)} old "
                    f"(build_time {self.build_time}; WARN above "
                    f"{limit:g}d) — rebuild and redeploy, or confirm this "
                    "image is the one meant to be running."
                )
        return out


def _served_tree() -> tuple[str, Path] | None:
    """``(sha at import, root)`` of the tree the served code came from."""
    if booted := _WATCHED_GIT_INFO.get("git_sha"):
        from precis.install_watchdog import watched_checkout_root

        root = watched_checkout_root()
        return (booted, root) if root is not None else None
    booted = _SOURCE_GIT_INFO.get("git_sha")
    path = _SOURCE_GIT_INFO.get("source_path")
    return (booted, Path(path)) if booted and path else None


def _staleness() -> _Staleness:
    """Compare the sha frozen at import against the served tree's HEAD now.

    The check that answers "is my MCP stale?" — repeatedly, from the
    surface built to answer it, rather than once per bounce from the
    watchdog's exit breadcrumb. It is the one check that would have caught
    gr458061's incident: in that container ``stat``, ``grep`` and a fresh
    ``python -c`` import all reported the *new* code, because they read the
    files while the process served 16-hour-old modules out of memory. All
    three agreed and all three were wrong. Comparing a sha frozen at import
    against the tree's HEAD read now cannot agree by construction.

    * ``none`` — the served tree is still at the sha this process imported.
    * ``moved`` — it has advanced; this process serves code that is no
      longer what the tree says. ``behind`` counts the commits when git
      can read the tree. Restarting is the fix.
    * ``unknown`` — no tree to compare (a baked image, a from-git wheel,
      no identity at all), or the tree's ``.git`` is unreadable now. Not
      "clean": nothing was checked, and the render says so as a WARN.

    The tree is the watched checkout when ``PRECIS_CHECKOUT_WATCHDOG``
    names one (the shared server imports from a ``.git``-less copy of it),
    else the checkout ``precis.__file__`` sits in — which covers the local
    run, the editable install and the bind-mounted dev container.
    """
    served_from, _ = _git_identity_lane()
    build_time = _real_baked("PRECIS_BUILD_TIME")
    built = _parse_build_time(build_time)
    age = (datetime.now(UTC) - built) if built is not None else None

    def mk(**kw: Any) -> _Staleness:
        return _Staleness(
            served_from=served_from, build_time=build_time, build_age=age, **kw
        )

    tree = _served_tree()
    if tree is None:
        why = {
            "image-build": ("baked image with no mounted checkout to compare against"),
            "vcs-install": "installed from a git URL; no checkout to compare against",
            "unknown": "no git identity for the served code at all",
        }.get(served_from, "the served tree's checkout root is not known")
        return mk(drift="unknown", why_unknown=why)
    booted, root = tree
    try:
        from precis.install_watchdog import checkout_fingerprint

        now = checkout_fingerprint(root)
    except Exception:  # pragma: no cover — a status field must not raise
        now = None
    if now is None:
        return mk(
            drift="unknown",
            booted=booted,
            why_unknown=f"the served tree's .git at {root} could not be read",
            probe_failed=True,
        )
    if now == booted:
        return mk(drift="none", booted=booted, now=now)
    return mk(
        drift="moved", booted=booted, now=now, behind=_commits_behind(root, booted, now)
    )


def _staleness_for_status() -> _Staleness:
    """``_staleness`` adapted for the status TTL cache (gr541005).

    ``drift="unknown"`` from an unreadable ``.git`` is a failed probe,
    not a verdict: raised as :class:`_ProbeUnavailable` it renders the
    same WARN but is never stored, so a mount that is briefly absent
    does not pin "unknown" for the TTL after it comes back.
    """
    st = _staleness()
    if st.probe_failed:
        raise _ProbeUnavailable(st)
    return st


def _source_drift() -> str:
    """The ``source_drift`` row: ``none`` / ``moved <old>→<new>`` / ``unknown``."""
    return _staleness().drift_row


def _dep_sync_state() -> str:
    """The ``dep_sync`` row: ``ok`` / ``degraded`` / ``none reported``.

    The container prepare step's last verdict
    (:func:`precis.install_watchdog.read_prepare_status`). ``none
    reported`` on installs that have no prepare step at all — local dev,
    a baked image, the cluster venv — where the question does not apply.
    """
    from precis.install_watchdog import read_prepare_status

    try:
        marker = read_prepare_status()
    except Exception:  # pragma: no cover — a status field must not raise
        return "unknown"
    if marker is None:
        return "none reported"
    return str(marker.get("state") or "unknown")


def _prepare_status_warnings() -> list[str]:
    """WARN line when the container's prepare step left a degraded marker.

    ``precis-status`` is the surface an agent hits *because* something is
    wrong; a failed runtime dep sync that lived only in ``docker logs``
    let the shared server crash-loop on a missing ``simpleeval`` with the
    status page reading clean (gr529877).
    """
    from precis.install_watchdog import read_prepare_status

    try:
        marker = read_prepare_status()
    except Exception:  # pragma: no cover — a status page must not raise
        return []
    if marker is None or marker.get("state") != "degraded":
        return []
    detail = marker.get("detail") or "no detail"
    when = marker.get("written_at") or "unknown time"
    return [
        f"WARN dep sync degraded — {detail} (prepare reported at {when}). "
        "The venv may be missing dependencies the served checkout needs; "
        "rebuild the image with scripts/mcp-image-refresh."
    ]


def _collect_build_info(staleness: _Staleness | None = None) -> list[tuple[str, str]]:
    """Return ``(field, value)`` rows for the **Build** section.

    Leads with ``served_sha`` / ``served_from`` — the commit this process
    executes and where it came from — and ``image_sha``, the commit the
    image was built from, as separate rows. They differ exactly when a
    checkout is mounted over an image (``served_from: image+mount``), and
    showing one where the other belongs was gr458061's masking defect.

    Every git-identity field comes from a single lane, chosen by
    :func:`_git_identity_lane` and named in ``served_from`` (``git_source``
    is the same value, kept for readers that know it by that name); a field
    that lane does not carry renders ``"unknown"`` rather than borrowing
    from the next one. Mixing was the defect: the shared server reported a
    three-week-old baked sha beside a working-tree ``source_path`` and a
    ``git_dirty`` that described neither (gr457361).

    ``build_time`` / ``build_host`` / ``build_user`` stay env-only — they
    describe the image build, which is a different question from which
    commit runs, and answering both separately is the point. ``build_age``
    renders that time as an age so staleness is read, not computed.

    Also emits ``source_path`` (the tree the running code came from, when
    known) and ``source_drift`` (see :func:`_staleness`) so a reader can
    tell "this sha is current" from "nothing was checked".
    """
    from precis import __version__

    git_source, lane = _git_identity_lane()
    st = staleness if staleness is not None else _staleness()
    rows: list[tuple[str, str]] = [
        ("version", __version__),
        ("served_sha", lane.get("git_sha") or "unknown"),
        ("served_from", git_source),
        ("image_sha", _real_baked("PRECIS_GIT_SHA") or "none"),
    ]
    for env_name, label in _BUILD_ENV_KEYS:
        if label in _GIT_IDENTITY_LABELS:
            rows.append((label, lane.get(label) or "unknown"))
        else:
            rows.append((label, _real_baked(env_name) or "unknown"))
        if label == "build_time":
            rows.append(("build_age", st.build_age_row))

    rows.append(("git_source", git_source))
    # ``source_path`` is a location, not an identity claim, so an
    # sha-less live checkout (an unborn branch) may still name itself.
    source_path = lane.get("source_path") or _SOURCE_GIT_INFO.get("source_path")
    rows.append(("source_path", source_path or "unknown"))
    rows.append(("source_drift", st.drift_row))
    # The container prepare step's last dep-sync verdict (gr529877): a
    # failed runtime sync leaves the venv short of the checkout's deps
    # while every git row above still reads current.
    rows.append(("dep_sync", _dep_sync_state()))
    # The host paths the container mounts at /src and /main (gr515239): a
    # backend recreated from a stale second repo copy names that copy here
    # instead of hiding it. Container envs, not baked build args.
    rows.append(("src_host", os.environ.get("PRECIS_MCP_SRC_HOST") or "unknown"))
    rows.append(("main_host", os.environ.get("PRECIS_MCP_MAIN_HOST") or "unknown"))
    return rows


_CODE_STAMP: str | None = None


def code_stamp() -> str:
    """``<version>@<sha_short>`` of the code THIS process runs — the one
    line a job row / an enqueue reply needs to say which build did the
    work (gr346951: four ewod re-routes were read as "fix ineffective"
    when every one ran the pre-fix router on the cluster while the
    session's MCP container ran the fixed one). Same collector as
    ``precis-status`` and the boot banner, so the three can't disagree.
    Cached after the first call — the git facts are frozen at process
    start anyway. Never raises."""
    global _CODE_STAMP
    if _CODE_STAMP is None:
        try:
            fields = dict(_collect_build_info())
            _CODE_STAMP = (
                f"{fields.get('version', '?')}@{fields.get('git_sha_short', 'unknown')}"
            )
        except Exception:  # pragma: no cover — a stamp must never fail a claim
            _CODE_STAMP = "unknown@unknown"
    return _CODE_STAMP


def _collect_runtime_info() -> list[tuple[str, str]]:
    """Return ``(field, value)`` rows for the **Runtime** section.

    Pure introspection of the live process — hostname, platform,
    python version, pid, and uptime since :data:`_STARTED_AT`.

    Also ``md_vector_warmup`` when the boot warm pass has run: a cold
    md vector cache silently downgrades md search to lexical for the
    whole process lifetime, and on the shared session server that is
    every session on the machine (gr457326). Omitted entirely rather
    than rendered ``unknown`` when the pass never ran — the ``md`` kind
    is opt-in, and a row saying nothing about a feature that is off is
    noise on every other deployment.
    """
    uptime = int((datetime.now(UTC) - _STARTED_AT).total_seconds())
    rows = [
        ("hostname", socket.gethostname()),
        ("platform", platform.platform()),
        ("python", sys.version.split()[0]),
        ("pid", str(os.getpid())),
        ("cwd", os.getcwd()),
        ("started_at", _STARTED_AT.isoformat(timespec="seconds")),
        ("uptime_seconds", str(uptime)),
    ]
    try:
        from precis.md_index.vectors import warmup_state

        if (warmup := warmup_state()) is not None:
            rows.append(("md_vector_warmup", warmup))
    except Exception:  # pragma: no cover — a status row must not raise
        pass
    try:
        from precis.handlers._python_semantic import warmup_state as _py_warmup

        if (py_warmup := _py_warmup()) is not None:
            rows.append(("python_vector_warmup", py_warmup))
    except Exception:  # pragma: no cover — a status row must not raise
        pass
    try:
        from precis import calllat

        rows.extend(calllat.status_rows())
    except Exception:  # pragma: no cover — a status row must not raise
        pass
    return rows


def _render_dark_switches(store: Store | None) -> list[str]:
    """Lit/dark table for the dark-switched services (gr477799).

    ``dark`` = no ``service_config`` row (not broken: the operator has not
    set a priority); ``lit`` = a row with prio >= 1; ``off`` = prio 0.
    """
    if store is None:
        return ["_stateless build — no service_config to read_"]
    from precis.workers.service_config import dark_switch_states

    try:
        rows = dark_switch_states(store)
    except Exception as exc:
        raise _ProbeUnavailable(
            [f"_unreachable: {type(exc).__name__}: {exc}_"]
        ) from exc
    return [
        "`dark` = no priority set (not broken); `lit` = priority >= 1; "
        "`off` = priority 0. Ask a human operator to set a priority.",
        "",
        render_agent_table(rows, schema=["service", "state", "setting"]),
    ]


def _render_fleet_utilisation(
    store: Store | None, *, copied: bool = False
) -> list[str]:
    """Per-loop busy/poll share of the last hour plus idle-lane callout.

    Reads the shared ``precis.health_checks`` queries (the same ones the
    ``lanes_idle_beside_queue`` digest check uses). On a copied database
    only the ``worker_logs`` share is read: the idle-lane query walks the
    job refs of the old content tables, which are frozen there.
    """
    if store is None:
        return ["_stateless build — no worker_logs to read_"]
    from precis import health_checks

    try:
        with store.pool.connection() as conn:
            util = health_checks.loop_utilisation(conn)
            lanes = None if copied else health_checks.idle_lanes(conn)
    except Exception as exc:
        raise _ProbeUnavailable(
            [f"_unreachable: {type(exc).__name__}: {exc}_"]
        ) from exc
    out: list[str] = []
    if util:
        out.append(
            render_agent_table(
                [
                    {
                        "host": u.host,
                        "process": u.process,
                        "busy": f"{u.busy_frac:.0%}",
                        "polling": f"{u.poll_frac:.0%}",
                        "passes": u.passes,
                    }
                    for u in util
                ],
                schema=["host", "process", "busy", "polling", "passes"],
            )
        )
    else:
        out.append(
            "_no pass-duration rows in the last hour "
            "(needs a worker build that logs duration_ms)_"
        )
    out.append("")
    if lanes is None:
        out.append(
            "Lanes idle beside queued work: not read — that query reads the "
            "old content tables, frozen on a copied database"
        )
    elif lanes:
        idle = [lane for lane in lanes if not lane.all_paused]
        paused = [lane for lane in lanes if lane.all_paused]
        if idle:
            listed = "; ".join(
                f"{lane.executor} ({lane.queued} queued, "
                f"oldest {lane.oldest_queued_minutes}m"
                + (
                    f", {lane.behind_paused_parent} behind a paused parent"
                    if lane.behind_paused_parent
                    else ""
                )
                + ")"
                for lane in idle
            )
            out.append(f"Lanes idle beside queued work: {listed}")
        else:
            out.append("Lanes idle beside queued work: none")
        if paused:
            listed = "; ".join(
                f"{lane.executor} ({lane.queued} queued, "
                f"oldest {lane.oldest_queued_minutes}m)"
                for lane in paused
            )
            out.append(
                "Queued behind paused parent (child-failed / halt / ask-user "
                f"on the parent todo; the lane cannot claim them): {listed}"
            )
    else:
        out.append("Lanes idle beside queued work: none")
    out.append("")
    out.append(
        "busy = time in passes that claimed work; idle beside an empty queue "
        "is healthy."
    )
    return out


#: Slowest verb/kind pairs the status table lists.
_TOOL_LATENCY_TOP = 8


def _render_tool_latency(store: Store | None) -> list[str]:
    """p50/p95 per verb/kind from the durable ``tool_calls`` ledger
    (gr479849) — survives a restart, unlike the per-process
    ``tool_latency_1h`` Runtime rows. Reads the same
    :func:`precis.health_checks.tool_latency` the ``tool_latency`` digest
    check alerts on, with its budget.
    """
    if store is None:
        return ["_stateless build — no tool_calls ledger to read_"]
    from precis import health_checks

    try:
        with store.pool.connection() as conn:
            rows = health_checks.tool_latency(conn)
    except Exception as exc:
        raise _ProbeUnavailable(
            [f"_unreachable: {type(exc).__name__}: {exc}_"]
        ) from exc
    if not rows:
        return ["_no tool calls in the last hour_"]
    total = sum(t.calls for t in rows)
    errors = sum(t.errors for t in rows)
    return [
        f"{total} calls, {errors} errors, {len(rows)} verb/kind pair(s); "
        f"slowest {min(len(rows), _TOOL_LATENCY_TOP)}:",
        "",
        render_agent_table(
            [
                {
                    "verb/kind": f"{t.verb}/{t.kind}",
                    "n": t.calls,
                    "p50_ms": t.p50_ms,
                    "p95_ms": t.p95_ms,
                    "budget_ms": t.budget_ms,
                    "errors": t.errors,
                }
                for t in rows[:_TOOL_LATENCY_TOP]
            ],
            schema=["verb/kind", "n", "p50_ms", "p95_ms", "budget_ms", "errors"],
        ),
    ]


def _render_ann_indexes(store: Store | None) -> list[str]:
    """Per-kind HNSW index state on ``chunk_embeddings`` (gr503028) —
    the global index plus every valid per-kind partial index, each with
    its ``pg_class.reltuples`` row estimate. Read-only: ``pg_index`` +
    ``pg_class`` only, the same tables the ANN router reads
    (:func:`precis.store._chunks_ops._ann_kind_state`). A kind whose
    index is missing/invalid silently falls back to the global index —
    this table is where that shows."""
    if store is None:
        return ["_stateless build — no index catalog to read_"]
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ic.relname, ic.reltuples::bigint "
                "FROM pg_index i "
                "JOIN pg_class ic ON ic.oid = i.indexrelid "
                "JOIN pg_am am ON am.oid = ic.relam "
                "WHERE i.indrelid = 'chunk_embeddings'::regclass "
                "  AND am.amname = 'hnsw' AND i.indisvalid "
                "ORDER BY ic.relname"
            ).fetchall()
    except Exception as exc:
        raise _ProbeUnavailable(
            [f"_unreachable: {type(exc).__name__}: {exc}_"]
        ) from exc
    if not rows:
        return ["_no hnsw indexes on chunk_embeddings_"]
    return [
        render_agent_table(
            [{"index": str(name), "rows_est": int(est)} for name, est in rows],
            schema=["index", "rows_est"],
        ),
        "_per-kind index `chunk_embeddings_vec_hnsw_<kind>_idx` = fast "
        "path for that kind's semantic search; everything else shares "
        "the global `chunk_embeddings_vec_hnsw_idx` (see "
        'search {"view": "plan"})_',
    ]


def _collect_database_info(store: Store | None) -> list[tuple[str, str]] | str:
    """Return DB facts as rows, or a one-line error string.

    On stateless builds (``store is None``) returns a sentinel string.
    On reachable DBs returns rows: ``dsn_host`` / ``dsn_port`` (parsed
    from ``store.dsn`` — password component is never read), then
    ``current_database()``, ``current_user``, ``version()``, and the
    last applied migration version + count from ``public._migrations``,
    plus a ``schema_state`` row when the ledger and the packaged
    migrations disagree (``N pending`` under ``PRECIS_SCHEMA_GATE=warn``
    means this process booted onto a DB a migration behind).

    Wraps the DB roundtrip in a broad ``except`` — this is the *first*
    surface called when something is wrong, so it must not die when the
    DB is the thing wrong. Signals ``"unreachable: <type>: <msg>"`` via
    :class:`_ProbeUnavailable` so the operator sees the failure mode
    without a traceback and the status TTL cache renders it but never
    stores it (a down DB must not read down for the TTL after it is
    back, gr541005).
    """
    if store is None:
        return "stateless build — no DB configured"

    rows: list[tuple[str, str]] = []
    if store.dsn:
        try:
            parsed = urlparse(store.dsn)
            if parsed.hostname:
                rows.append(("dsn_host", parsed.hostname))
            if parsed.port:
                rows.append(("dsn_port", str(parsed.port)))
        except ValueError:
            # Malformed DSN — skip the parsed fields; the live SQL
            # round-trip below still works because psycopg parses
            # independently.
            pass

    try:
        with store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT current_database(), current_user, version(),"
                " (SELECT max(version) FROM public._migrations),"
                " (SELECT count(*) FROM public._migrations)"
            )
            row = cur.fetchone()
    except Exception as exc:
        # Broad except is intentional: this is the *first* surface
        # called when something is wrong. A traceback here masks the
        # real signal; render the failure mode in-band instead — via
        # the probe-failure signal so the status cache never stores a
        # transient outage.
        from precis.store.pool_health import UNREACHABLE_NEXT, diagnose_pool

        # gr663490: a PoolTimeout is "cannot connect" or "pool full"; say which.
        state = diagnose_pool(store.pool)
        if state == "unreachable":
            raise _ProbeUnavailable(
                f"unreachable: cannot connect to the database "
                f"({type(exc).__name__}) — {UNREACHABLE_NEXT}"
            ) from exc
        if state == "saturated":
            raise _ProbeUnavailable(
                f"pool saturated: all connections are checked out "
                f"({type(exc).__name__}); wait a minute, then retry"
            ) from exc
        raise _ProbeUnavailable(f"unreachable: {type(exc).__name__}: {exc}") from exc

    if row is None:
        return "DB returned no rows"
    db_name, db_user, server_version, migration, mig_count = row
    rows.append(("name", str(db_name)))
    rows.append(("user", str(db_user)))
    # ``SELECT version()`` returns a multi-comma string ("PostgreSQL
    # 16.4 on x86_64-pc-linux-gnu, compiled by gcc …"); keep the
    # leading clause for readability.
    rows.append(("server_version", str(server_version).split(",", 1)[0]))
    rows.append(("migration", str(migration) if migration is not None else "(none)"))
    rows.append(("migration_count", str(mig_count)))
    if store.dsn:
        try:
            from precis.store.migrate import packaged_migrator

            status = packaged_migrator(store.dsn).schema_status()
        except Exception:
            status = None
        if status is not None:
            if status.pending:
                plugin, version = status.pending[0]
                rows.append(
                    (
                        "schema_state",
                        f"⚠ {len(status.pending)} migration(s) pending "
                        f"(first: {plugin}/{version}) — run `precis migrate`",
                    )
                )
            elif status.ahead:
                plugin, version = status.ahead[0]
                rows.append(
                    (
                        "schema_state",
                        f"{len(status.ahead)} migration(s) ahead of this "
                        f"package (first: {plugin}/{version}) — rolling deploy",
                    )
                )
            else:
                rows.append(("schema_state", "current"))
    return rows


def _optional_dep_rows(embedder: Any) -> list[tuple[str, str, str, str]]:
    """``(label, status, backs, hint)`` rows for the **Optional dependencies** table.

    gr519660: ``sentence_transformers`` backs ONLY the in-process
    ``bge-m3`` embedder — every kind's semantic search runs on
    whatever backend is live, and a ``remote`` backend (prod)
    embeds via the service, so the local module is unneeded.
    Probing it unconditionally flagged prod DEGRADED for a dep
    nothing here imports. Probe it only when the live backend is
    the local bge-m3 one; otherwise report it n/a.
    """
    _inner = getattr(embedder, "inner", embedder)
    needs_local_st = getattr(_inner, "backend", None) == "bge-m3"
    rows: list[tuple[str, str, str, str]] = []
    for module, label, backs, hint in _OPTIONAL_DEP_PROBES:
        if module == "sentence_transformers" and not needs_local_st:
            backend = getattr(_inner, "backend", "none")
            rows.append(
                (
                    label,
                    f"n/a (embedder backend is {backend}, not local bge-m3)",
                    backs,
                    "",
                )
            )
            continue
        try:
            mod = importlib.import_module(module)
        except ImportError:
            rows.append((label, "MISSING", backs, hint))
            continue
        except Exception as exc:  # pragma: no cover — import-side bug
            rows.append((label, f"ERROR: {exc}", backs, hint))
            continue
        version = getattr(mod, "__version__", None) or "(unknown)"
        rows.append((label, f"OK {version}", backs, ""))
    return rows


def _collect_embedder_info(embedder: Any) -> list[tuple[str, str]]:
    """Return ``(field, value)`` rows for the **Embedder** section.

    Reads the LIVE embedder object bound to the hub — not
    ``PrecisConfig`` / env — so a session that booted with a wrong or
    stale wiring is caught even when the env looks correct (gr249198:
    a session once ran with the default ``embedder="mock"`` and every
    semantic search silently returned zero, forever, because
    ``MockEmbedder`` never raises the ``Upstream`` the degrade-to-
    lexical paths key off).

    Unwraps :class:`~precis.embedder.BoundedConcurrencyEmbedder` via
    ``.inner`` — the documented convention
    (``runtime/factory.py::build_runtime``) for introspecting the
    concrete backend under the request-path concurrency wrapper.

    ``model`` costs a network round-trip for a cold ``RemoteEmbedder``
    (fetches ``/model``); guarded so an unreachable remote reports
    inline rather than crashing the whole status probe.
    """
    inner = getattr(embedder, "inner", embedder)
    backend = getattr(inner, "backend", type(inner).__name__)
    try:
        model = str(inner.model)
    except Exception as exc:  # pragma: no cover — defensive, mirrors DB probe
        model = f"(unreachable: {type(exc).__name__}: {exc})"
        probe_failed = True
    else:
        probe_failed = False
    rows: list[tuple[str, str]] = [
        ("backend", str(backend)),
        ("model", model),
        ("production", "yes" if getattr(inner, "is_production", True) else "no"),
    ]
    url = getattr(inner, "url", None)
    if url:
        rows.append(("url", str(url)))
    # A failed ``/model`` fetch is a transient outage, not a verdict:
    # render the rows but keep them out of the TTL cache (gr541005).
    if probe_failed:
        raise _ProbeUnavailable(rows)
    return rows


# ---------------------------------------------------------------------------
# Optional-dep probe table — used by ``precis-status``
# ---------------------------------------------------------------------------

#: The MCP reads that answer what agents used to ask prod-psql for.
_INTROSPECTION_POINTERS: tuple[str, ...] = (
    '- meta keys a kind carries: `search {"t": "<kind>", "view": "meta"}` '
    '(`"key": "<K2>"` drills one level)',
    '- tag axes and values in use: `search {"t": "<kind>", "view": "tags"}`; '
    'the refs carrying one: `search {"t": "<kind>", "tags": ["<value>"]}`',
    '- passages inside one ref: `get {"path": "<kind>/get", "id": "<id>", '
    '"q": "<text>"}` or `get {"path": "<kind>/get", "id": "<id>", '
    '"q": "re:<regex>"}`',
    '- totals and facets: `search {"t": "<kind>", "view": "count"}` '
    "(every kind — block-search kinds count live refs)",
    "- opens/closes per bucket + time-to-close percentiles: "
    '`search {"t": "<kind>", "view": "flow", "since": "<since>"}` '
    "(STATUS tag set-times; `args={'bucket','closed'}`)",
    '- corpus storage facts: `get {"path": "job/get", "id": "/facts"}` '
    "(refs per kind, chunk coverage, PDF bytes, DB size)",
    "- live database tables, columns, foreign keys and aggregate profiles "
    '(no rows): `get {"path": "schema/get"}`, then `get {"path": "schema/get", "id": "<table>"}`',
)

#: ``(import name, display label, kinds it backs, pip install hint)``.
#:
#: Adding a new probe is one row.  Keep the import name precise
#: (the exact ``importlib.import_module`` argument) and the install
#: hint copy-pasteable.
_OPTIONAL_DEP_PROBES: tuple[tuple[str, str, str, str], ...] = (
    # NOTE: most probed deps are CORE since the extras promotions
    # (2026-08-12 pure-code tools, 2026-08-16 light network clients) —
    # a miss means a broken venv, so their hint is a reinstall, not a
    # named extra. Only ``sentence_transformers`` still lives in a real
    # extra ([embed], ADR 0021). Never hint an extra that no longer
    # exists in pyproject.
    (
        "sentence_transformers",
        "sentence-transformers",
        "local bge-m3 embedder (probed only when that backend is live)",
        "pip install 'precis-mcp[embed]'",
    ),
    (
        "fitz",
        "pymupdf",
        "paper ingest (pdf_sidecar DOI/metadata extraction)",
        "pip install 'precis-mcp[paper]'",
    ),
    (
        "sympy",
        "sympy",
        "calc/eval",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "wolframalpha",
        "wolframalpha",
        "math",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "youtube_transcript_api",
        "youtube-transcript-api",
        "youtube",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "httpx",
        "httpx",
        "web / perplexity (websearch / perplexity-reasoning / perplexity-research)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "trafilatura",
        "trafilatura",
        "web (page → markdown extraction)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "docx",
        "python-docx",
        "docx file kind",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "lxml",
        "lxml",
        "tex / patent / docx XML parsing",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "epo_ops",
        "python-epo-ops-client",
        "patent (EPO OPS biblio + claims)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "matplotlib",
        "matplotlib",
        "plot kind (declarative renderer)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "semanticscholar",
        "semanticscholar",
        "paper acquire / stub enrich (Semantic Scholar lookups)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
    (
        "habanero",
        "habanero",
        "provenance / paper citation resolution (Crossref client)",
        "pip install --force-reinstall 'precis-mcp'",
    ),
)


# ---------------------------------------------------------------------------
# Substring normalisation (hyphen ↔ space fold)
# ---------------------------------------------------------------------------


# Pre-compiled regex for collapsing runs of whitespace + hyphens into a
# single space, so the substring match treats ``spaced repetition``,
# ``spaced-repetition``, ``spaced - repetition`` and ``spaced  repetition``
# as the same query target. Compiling at module level keeps the per-call
# allocation cost off the hot path. (MCP critic MAJOR-C 2026-05-02.)
_NORM_HYPHEN_WS_RE = re.compile(r"[\s\-]+")


def _norm_for_substr(s: str) -> str:
    """Lower-case and collapse hyphen / whitespace runs to one space.

    Used by the skill substring search so a 7B caller's natural
    phrasing finds the hyphenated form a corpus author wrote (and
    vice versa). Keeps no allocation cost when the input has no
    hyphens or runs of whitespace — the regex is a no-op then.
    """
    return _NORM_HYPHEN_WS_RE.sub(" ", s.lower()).strip()


#: Function words dropped from a query before token-overlap matching.
#: Kept deliberately small — interrogatives, articles, prepositions and
#: pronouns that break the old whole-query substring match (``how to
#: cite a paper``) without carrying topic signal. Content words like
#: "add", "create", "list" are NOT here — they discriminate skills.
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "to",
        "of",
        "in",
        "on",
        "for",
        "and",
        "or",
        "is",
        "are",
        "be",
        "been",
        "being",
        "with",
        "as",
        "by",
        "at",
        "from",
        "how",
        "do",
        "does",
        "did",
        "i",
        "me",
        "my",
        "we",
        "our",
        "you",
        "your",
        "it",
        "its",
        "that",
        "this",
        "these",
        "those",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "want",
        "wants",
        "into",
        "about",
        "via",
        "not",
        "no",
    ]
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: Contiguous hyphenated runs (``child-failed-parked``) are *also* indexed
#: unsplit, alongside their parts: a compound names one specific concept and
#: a match on it is a much stronger signal than a match on its parts
#: scattered through prose (skill-search audit 2026-10 — the compound query
#: ``child-failed-parked`` lost to generic ``child``/``failed``/``parked``
#: matches when only the parts were tokens). Replication over cleverness:
#: both forms index, the compound simply weights higher downstream.
_COMPOUND_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")

#: Snake_case runs (``served_sha``) are *also* indexed unsplit, alongside
#: their parts — same replication shape as the hyphenated compounds
#: above: the identifier names one specific thing, so a literal hit on it
#: is a much stronger signal than its parts scattered through prose
#: (gr575145: ~18% of fleet skill queries carry snake_case identifiers
#: whose exact form previously contributed no discriminating token —
#: ``served_sha`` tokenised to generic ``served`` + ``sha``).
_SNAKE_TOKEN_RE = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)+")


def _content_tokens(s: str) -> list[str]:
    """Lower-case topic tokens of ``s``: alnum runs minus stopwords / <3 char.

    The tokenised counterpart to :func:`_norm_for_substr`. Where the
    substring norm needs the whole query to appear verbatim, this lets
    the matcher score *word overlap* — so a punctuated natural-language
    query (``how to cite a paper, add a citation``) still credits a skill
    whose headers read ``## How do I cite a paper?`` even though the two
    never line up as one contiguous run.

    Hyphenated compounds emit *two* forms: each bare part (``child``,
    ``failed``, ``parked`` — the usual stopword/length rules apply) and the
    whole unsplit run (``child-failed-parked``). The unsplit form is the
    discriminating token — a body or header that literally carries it
    matches where a parts-only bag-of-words hit would drown in noise.
    Snake_case identifiers (``served_sha``) replicate the same way: ``_``
    is a token boundary for the parts and part of the unsplit run
    (gr575145).
    """
    low = s.lower()
    return (
        [t for t in _TOKEN_RE.findall(low) if len(t) >= 3 and t not in _STOPWORDS]
        + [t for t in _COMPOUND_TOKEN_RE.findall(low) if len(t) >= 3]
        + [t for t in _SNAKE_TOKEN_RE.findall(low) if len(t) >= 3]
    )


_FM_TITLE_RE = re.compile(r"^title:\s*(.+?)\s*$", re.MULTILINE)
_FM_SUMMARY_RE = re.compile(r"^summary:\s*(.+?)\s*$", re.MULTILINE)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


def _skill_size_cell(slug: str) -> str:
    """``<n>kB`` for a file-backed skill's stored body, ``""`` below 1 kB
    or for a synthesized slug (no stored text). The corpus text is the
    process-wide ``_load_skills_map`` cache — already loaded, so no
    render just to measure."""
    from precis._result_budget import size_cell

    text = _load_skill(slug)
    return size_cell(len(text.encode("utf-8"))) if text is not None else ""


def _skill_title_text(slug: str) -> str:
    """The skill's front-matter ``title:`` + its first ``# H1`` line.

    These carry the skill's stated purpose in near-natural phrasing
    (``precis — how do I cite a paper?``). A query that *is* a substring
    of this text is an almost-certain intent match, so the search boosts
    it (see :meth:`SkillHandler.search`). Returns ``""`` for an unknown
    slug or a skill with neither field.
    """
    text = _load_skill(slug)
    if text is None:
        return ""
    parts: list[str] = []
    fm = _FM_TITLE_RE.search(text)
    if fm:
        parts.append(fm.group(1))
    h1 = _H1_RE.search(text)
    if h1:
        parts.append(h1.group(1))
    return " ".join(parts)


def _skill_title_tokens(slug: str) -> tuple[frozenset[str], frozenset[str]]:
    """Two content-token pools describing a skill's stated purpose.

    Returns ``(identity, sections)``:

    * **identity** — the skill's *name*: slug words + front-matter
      ``title:`` + first ``# H1``. A query word here means the query is
      about *this skill's subject*, not merely mentioned in passing.
    * **sections** — front-matter ``summary:`` + **every ``## H2``
      header**. Topics the skill covers. A query word here is a weaker
      signal (many skills mention "citation" in some section).

    The title boost fires on overlap against ``identity | sections`` but
    *scores* by identity overlap, so the obvious doc (whose slug/title
    the query names) leads a pack of skills that merely mention the same
    words. Seeing H2 headers is the fix the old title+H1-only substring
    boost lacked (``## How do I cite a paper?``). Re-derived per call —
    only the raw skill text is cached (``_load_skills_map``); the
    regex/tokenise pass is cheap at corpus size (~140 skills).
    """
    text = _load_skill(slug)
    if text is None:
        return frozenset(), frozenset()
    ident: list[str] = [slug.replace("-", " ")]
    for rx in (_FM_TITLE_RE, _H1_RE):
        m = rx.search(text)
        if m:
            ident.append(m.group(1))
    sections: list[str] = [m.group(1) for m in _H2_RE.finditer(text)]
    sm = _FM_SUMMARY_RE.search(text)
    if sm:
        sections.append(sm.group(1))
    return (
        frozenset(_content_tokens(" ".join(ident))),
        frozenset(_content_tokens(" ".join(sections))),
    )


def _family_root_slugs(slugs: list[str]) -> dict[str, str]:
    """Map each skill-family root word to its root skill's slug.

    A word is a *family root* when at least two skills' slugs share the
    ``precis-<word>-`` shape (or equal ``precis-<word>``) — ``cad`` for
    ``precis-cad-help`` / ``precis-cad-build-help`` /
    ``precis-cad-assembly-help``. The pin lands only on a canonical root
    slug — ``precis-<word>-help``, else the bare ``precis-<word>`` — so a
    group with no explicitly-named root (``claim`` → claim-adversary /
    claim-fidelity-help) pins nothing rather than guessing.

    A word heading a one-member group (``job`` → ``precis-job-help``
    alone) is an ordinary identity token, not a family root: the
    catalogue-DF path already handles it (gr259665) and requiring ≥2
    members is what keeps a single common word from promoting a skill
    the query isn't about. Used by the title boost in
    :meth:`SkillHandler.search`.
    """
    groups: dict[str, int] = {}
    for slug in slugs:
        parts = slug.split("-")
        if len(parts) >= 2 and parts[0] == "precis":
            groups[parts[1]] = groups.get(parts[1], 0) + 1
    roots: dict[str, str] = {}
    slug_set = set(slugs)
    for word, n in groups.items():
        if n < 2:
            continue
        for candidate in (f"precis-{word}-help", f"precis-{word}"):
            if candidate in slug_set:
                roots[word] = candidate
                break
    return roots


def _slugs_named_in_query(qtokens: set[str], slug_set: set[str]) -> list[str]:
    """Canonical slugs a query token names verbatim (gr575145).

    A token that *is* a served slug — file-backed (in ``slug_set``),
    synthesised (:data:`SkillHandler._SYNTHESIZED_SKILLS`; the synth
    meta-skills like ``precis-status`` have no file body, so no lexical
    or semantic hit can ever surface them) or a registered served alias
    (:data:`_SKILL_SLUG_ALIASES`, resolved to its canonical slug, and
    the synth aliases in :data:`SkillHandler._SYNTH_ALIASES`) — is the
    strongest intent signal a query carries.

    Only slug-shaped tokens qualify: a file-backed slug must be
    hyphenated, so a bare word that happens to be a one-word file slug
    (``components``) can't hard-pin off a mid-query mention — the
    title boost's guards already cover the single-word-query case.
    Order is query-iteration order; callers don't rely on it.
    """
    out: list[str] = []
    for token in qtokens:
        slug = SkillHandler._SYNTH_ALIASES.get(token, token)
        if slug not in SkillHandler._SYNTHESIZED_SKILLS:
            if slug in slug_set and "-" in slug:
                pass
            else:
                target = _SKILL_SLUG_ALIASES.get(slug)
                if target is None or target not in slug_set:
                    continue
                slug = target
        if slug not in out:
            out.append(slug)
    return out


# ---------------------------------------------------------------------------
# File access (importlib.resources keeps this working from a wheel)
# ---------------------------------------------------------------------------


#: Process-wide cache of the derived :class:`SkillGraph` (docs/backlog/
#: skill-graph.md slice 1). Built once from :func:`skill_corpus_texts`
#: — same static-for-the-life-of-the-process assumption as the corpus
#: map — and dropped alongside it by :func:`_load_skills_map_cache_clear`.
_SKILL_GRAPH_CACHE: SkillGraph | None = None


def _load_skills_map_cache_clear() -> None:
    """Drop the cached ``{slug → raw}`` map + derived graph.

    Use in tests after edits. The map itself lives in
    :mod:`precis.utils.skill_common` (see the corpus block below).
    """
    global _SKILL_GRAPH_CACHE
    skills_map_cache_clear()
    _SKILL_GRAPH_CACHE = None


def _get_skill_graph() -> SkillGraph:
    """Lazily build + cache the process-wide skill graph (slice 1).

    Skills are static disk content for the life of the process (same
    assumption the corpus-map cache makes), so one wikilink/tag/kind
    pass covers every caller — the served-skill footer, the search
    ``related:`` line, and the ``toc``'s ``tag=``/``kinds=`` filter all
    share this one instance.
    """
    global _SKILL_GRAPH_CACHE
    if _SKILL_GRAPH_CACHE is None:
        _SKILL_GRAPH_CACHE = build_skill_graph(skill_corpus_texts())
    return _SKILL_GRAPH_CACHE


#: Cap on the footer/related-line "linked" listing before it points at
#: search instead of naming every neighbour — a heavily-linked hub
#: skill's inbound edges would otherwise dwarf the footer (docs/backlog/
#: skill-graph.md slice 1: "inbound CAPPED with a search pointer for
#: hub skills").
_FOOTER_LINK_CAP = 6


#: Open concerns listed in a skill's banner before "+N more".
_CONCERN_LIST_CAP = 3

#: Last line of every whole-skill render: the feedback loop into gripes.
_MISLED_LINE = "misled by this skill? "

#: The read-scope variant (gr512233): ``link=``/``rel=`` are refused by
#: the write:none channel's text-only gripe path, so the read line
#: drops them and carries the slug inside ``text=`` instead — the
#: per-skill dedupe (``was_shown``) and the filed gripe both need it.
_MISLED_LINE_READ = "misled by this skill? "

#: Appended to the misled line so the existing footer also says where the
#: filing guide lives; dropped when serving that guide itself.
_GRIPE_GUIDE_PTR = ' — guide: get {"path": "skill/get", "id": "precis-gripe-help"}'
_GRIPE_GUIDE_SLUG = "precis-gripe-help"


def _age_label(last: Any, now: datetime) -> str:
    """Compact "last read" age for the toc: ``never`` / ``<1h`` / ``5h`` / ``12d``."""
    if last is None:
        return "never"
    secs = max(0, int((now - last).total_seconds()))
    if secs < 3600:
        return "<1h"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _expand_wikilinks(text: str) -> str:
    """Render every ``[[slug]]`` wikilink as its full serve command.

    docs/backlog/skill-graph.md slice 1: a full-skill or ``~N``/``~A..B``
    section serve expands the lateral cross-reference syntax into a
    directly pasteable call, rather than leaving the raw authoring
    markup in the rendered body. A search snippet keeps the raw
    ``[[slug]]`` form — documented once in ``precis-addressing-help``,
    which covers both conventions.
    """
    return WIKILINK_RE.sub(
        lambda m: f"`{render_verb('get', 'skill', id=str(m.group(1)))}`", text
    )


def _mentioned_chunk_handles(
    slug: str,
    chunks: list[Any],
    served: tuple[int, int],
    *,
    display: str,
    corpus: dict[str, str] | None = None,
) -> list[str]:
    """``slug~N`` handles the served chunks name, in mention order.

    A section fetched on its own has no "below" — when its prose points
    at another block, the ``Next:`` trailer carries the handle so the
    reader can follow the pointer without rebuilding the parent document
    (gr626104). A mention keeps only slugs resolvable in the serving
    corpus; a same-skill handle already inside the served range (or out
    of bounds) drops — the reader has it or it can't resolve. Same-slug
    handles render under ``display`` so a worktree-rooted serve keeps
    pointing at that tree.
    """
    lo, hi = served
    out: list[str] = []
    seen: set[str] = set()
    for i in range(lo, hi + 1):
        for m in _SKILL_CHUNK_MENTION_RE.finditer(chunks[i].text):
            mslug, mlo = m.group(1), int(m.group(2))
            mhi = int(m.group(3) or m.group(2))
            if mhi < mlo or not _corpus_has(corpus, mslug):
                continue
            if mslug == slug:
                if (lo <= mlo and mhi <= hi) or mhi >= len(chunks):
                    continue
                handle = f"{display}~{mlo}" + (f"..{mhi}" if mhi != mlo else "")
            else:
                handle = m.group(0)
            if handle in seen:
                continue
            seen.add(handle)
            out.append(handle)
            if len(out) >= _CHUNK_MENTION_NEXT_CAP:
                return out
    return out


def _dropped_section_headings(read_body: str) -> frozenset[str]:
    """Headings of chunks the read render reduced to the pointer only
    (gr512233 slice 3 — the "dropped chunks" search must not quote).

    A ``{write}``-marked section keeps its heading lines under read
    scope (``~N`` stability) but its body is one ``(write recipe
    omitted …)`` line — a search hit on it leaks nothing but would
    point at a slot holding no recipe, so it drops. An inline-fenced
    section survives (heading + read lines + pointer) and is not in
    this set.
    """
    out: set[str] = set()
    for chunk in chunk_by_h2(read_body):
        if not chunk.heading:
            continue
        rest = [
            line
            for line in chunk.text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if rest and all(line.startswith("(write recipe omitted") for line in rest):
            out.add(chunk.heading)
            out.update(chunk.aliases)
    return frozenset(out)


def _fence_semantic_hits(
    hits: list[SearchHit],
    *,
    read_render: Callable[[str], tuple[str, str, frozenset[str]]],
) -> tuple[list[SearchHit], set[str]]:
    """Drop semantic hits a read connection must not quote (gr512233).

    A hit drops when its skill is ``scope: write`` or its section is a
    fully dropped chunk (``_dropped_section_headings``). ``hit.heading``
    covers structural, ``body_only`` and ``heading_only`` twins — they
    share the dropped section's heading; ``question_only`` twins carry
    ``""`` (front-matter questions are never fenceable) and stay.
    Returns ``(kept, hidden_slugs)`` — slugs, not hit counts, so a
    hit-heavy skill reports once.
    """
    kept: list[SearchHit] = []
    hidden: set[str] = set()
    for hit in hits:
        if _skill_is_write_only(hit.slug):
            hidden.add(hit.slug)
            continue
        heading = strip_heading_mark(hit.heading)
        if heading and heading in read_render(hit.slug)[2]:
            hidden.add(hit.slug)
            continue
        kept.append(hit)
    return kept, hidden


def _fence_lexical_hits(
    q: str,
    hits: list[tuple[str, int, str, bool, int]],
    *,
    read_render: Callable[[str], tuple[str, str, frozenset[str]]],
) -> tuple[list[tuple[str, int, str, bool, int]], set[str]]:
    """Drop lexical hits whose evidence lives behind the write fence.

    The hits were scored on the write render; a read connection keeps
    one only when its evidence survives the pointer-stripped read
    render (``read_render`` memoises ``(search_body, norm, drops)`` —
    the verbatim needle for phrase hits, the preview line for
    word-overlap hits (a dropped-section line no longer exists). A
    kept verbatim hit's preview is re-derived on the search body so
    it never quotes a dropped or pointer line. Returns ``(kept,
    hidden_slugs)`` — slugs, not hit counts.
    """
    needle = _norm_for_substr(q)
    kept: list[tuple[str, int, str, bool, int]] = []
    hidden: set[str] = set()
    for slug, count, preview, verbatim, compounds in hits:
        if _skill_is_write_only(slug):
            hidden.add(slug)
            continue
        search_body, body_norm, _dropped = read_render(slug)
        probe = needle if verbatim else _norm_for_substr(preview)
        if probe not in body_norm:
            hidden.add(slug)
            continue
        if verbatim:
            for line in search_body.splitlines():
                if needle in _norm_for_substr(line):
                    preview = line.strip()
                    break
        kept.append((slug, count, preview, verbatim, compounds))
    return kept, hidden


def _skill_is_write_only(slug: str, *, corpus: dict[str, str] | None = None) -> bool:
    """Whether ``slug``'s front matter declares ``scope: write``
    (gr512233 — the whole-skill write fence).

    Mirrors the whole-skill path's alias fallback so ``get(id='put')``
    resolves to a ``scope: write`` ``precis-put-help`` the same way the
    body serve would. ``False`` for an unknown slug — the NotFound path
    handles those downstream.
    """
    text = _load_skill(slug, corpus=corpus)
    if text is None:
        alias_target = _serve_fallback(slug, corpus)
        if alias_target is not None:
            text = _load_skill(alias_target, corpus=corpus)
    if text is None:
        return False
    return parse_frontmatter(text).scope == "write"


def _write_only_stub(slug: str, *, corpus: dict[str, str] | None = None) -> str:
    """The read-scope stub for a ``scope: write`` skill — title +
    ``summary:`` + the omitted-recipes pointer, never a NotFound
    (the skill exists; this connection just can't use it)."""
    text = _load_skill(slug, corpus=corpus)
    if text is None:
        alias_target = _serve_fallback(slug, corpus)
        if alias_target is not None:
            slug = alias_target
            text = _load_skill(slug, corpus=corpus)
    fm = parse_frontmatter(text or "")
    lines = [f"# {fm.title or slug}", ""]
    if fm.summary:
        lines += [f"summary: {fm.summary}", ""]
    lines.append(
        "(write recipes omitted: this connection is read-only. "
        f'"{slug}" is a write-only skill; to report a problem: '
        'create {"path": "gripe/put", "text": "..."})'
    )
    return "\n".join(lines)


def _tree_siblings(slug: str) -> list[str]:
    """Other slugs sharing ``slug``'s :data:`_SKILL_CATEGORIES` bucket.

    ``[]`` when ``slug`` isn't categorised (an uncategorised or synth
    skill) or has no siblings.
    """
    for _category, members in _SKILL_CATEGORIES:
        if slug in members:
            return [s for s in members if s != slug]
    return []


def _family_header(slug: str, *, corpus: dict[str, str] | None = None) -> str:
    """``family: f · tags: a, b`` (+ a sibling-list call when the family has
    other members) prepended to a whole-skill render."""
    fm = parse_frontmatter(_load_skill(slug, corpus=corpus) or "")
    if fm.flavor == "persona":  # personas stay out of toc/footer surfacing
        return ""
    fam = skill_family(slug, fm)
    line = f"family: {fam}"
    if fm.tags:
        line += f" · tags: {', '.join(fm.tags)}"
    if len(_get_skill_graph().by_family(fam)) > 1:
        line += f"\nsiblings: {render_verb('get', 'skill', id='toc', family=fam)}"
    return line


def _family_rows_for_query(q: str, family: str | None) -> list[tuple[str, str]]:
    """Next: rows for an empty skill search: the families whose skill ids
    share words with the query, else the toc grouped by family."""
    if family is not None:
        return []
    # gr572721: offers stay inside the bound domain — a row naming a
    # fenced family would advertise a door the default just hid.
    domain_families = current_domain().families
    qtokens = set(_content_tokens(q))
    scores: Counter[str] = Counter()
    for slug in _list_skills():
        fam = _skill_family_of(slug)
        if domain_families is not None and fam not in domain_families:
            continue
        if qtokens & set(slug.split("-")):
            scores[fam] += 1
    rows = [
        (f"{render_verb('search', 'skill', q=q, family=f)}", "try this family")
        for f, _n in scores.most_common(2)
    ]
    return rows or [
        (
            'get {"path": "skill/get", "id": "toc", "by": "family"}',
            "browse skills grouped by family",
        )
    ]


def _skill_family_of(slug: str) -> str:
    """Subject family of ``slug`` (declared ``family:`` or name-prefix stem)."""
    if slug in SkillHandler._SYNTHESIZED_SKILLS:
        return "core"
    return skill_family(slug, parse_frontmatter(_load_skill(slug) or ""))


def _domain_hidden_note(hidden: set[str] | list[str], domain_name: str) -> str:
    """The "N skills hidden" footer for the domain fence (gr572721).

    Same shape as the read-scope ``N write-only skills hidden
    (read-only connection)`` line: the count, the reason (the bound
    domain's name) and the door — an explicit ``family=`` reaches a
    hidden family even though the default serve set drops it. One
    hidden family names the literal call; several fall back to the
    ``<family>`` template.
    """
    fams = sorted({_skill_family_of(s) for s in hidden})
    door = (
        f'"family": {json.dumps(fams[0], ensure_ascii=False, default=str)}'
        if len(fams) == 1
        else '"family": "<family>"'
    )
    n = len(hidden)
    return (
        f"{n} {'skill' if n == 1 else 'skills'} hidden — "
        f"domain {domain_name!r} ({door} shows a hidden family)"
    )


def _axis_filter_set(
    *,
    tag: str | None,
    tags: list[str] | str | None = None,
    kinds: str | None,
    family: str | None = None,
    stale_slugs: frozenset[str] | None = None,
) -> frozenset[str] | None:
    """Slugs matching the requested ``tag=``/``tags=``/``kinds=`` filter.

    ``None`` when no filter is given — "no restriction", distinct
    from an empty result set. ``tag=`` is the single-value spelling;
    ``tags=[...]`` (the plural other kinds use) takes a list — every
    value must match (intersection), and a bare string reads as one
    value. When several axes are given, intersects: a skill must
    carry all of them to match. docs/backlog/skill-graph.md slice 1:
    "``tag=``/``kind=`` filters on the toc — HONORED, never swallowed."
    """
    tag_values: list[str] = []
    if tag is not None:
        tag_values.append(str(tag))
    if tags is not None:
        tag_list = [tags] if isinstance(tags, str) else list(tags)
        tag_values.extend(str(v) for v in tag_list)
    if not tag_values and kinds is None and family is None:
        return None
    # Unknown filter values are rejected, not swallowed (gr338978): a
    # typo'd tag/kind returning "0 skills" reads as "nothing matches",
    # which is indistinguishable from a valid-but-empty slice. A *known*
    # value with no skills still returns the honest empty set below.
    # One exception: ``tag=`` carrying a kind name or handle code is a
    # predictable slip (gr504487 — agents write ``tag='se'`` for "the se
    # skills") — the kind belongs on the other axis, so it is routed to
    # ``kinds=`` rather than refused. A real tag still wins the check
    # above; a value that is neither tag nor kind stays a BadInput.
    kind_axes: list[str] = []
    tag_axes: list[str] = []
    stale_only = False
    for tag_value in tag_values:
        # ``AUDIT:stale`` is the skill_audit pass's closed-axis mark on
        # the skill anchor ref (gr690436), not a frontmatter tag — it
        # filters to the slugs whose anchor carries it (``stale_slugs``,
        # read by the caller; ``None`` = no DB, so nothing matches).
        if tag_value == "AUDIT:stale":
            stale_only = True
            continue
        if tag_value in VALID_TAGS:
            tag_axes.append(tag_value)
            continue
        # gr657064: ``governs:<value>`` is a tag-axis spelling (the
        # graph folds ``governs:`` frontmatter onto it); the value is
        # closed-vocabulary like ``tags:`` itself, so an unknown one
        # refuses rather than remapping.
        if tag_value.startswith("governs:"):
            if tag_value.removeprefix("governs:") in VALID_GOVERNS:
                tag_axes.append(tag_value)
                continue
            raise BadInput(
                f"unknown tag {tag_value!r} — valid governs values: "
                + ", ".join(f"governs:{v}" for v in VALID_GOVERNS),
                next='get {"path": "skill/get", "id": "toc", "tag": "governs:factory"}',
            )
        remapped = tag_value if is_known_kind(tag_value) else None
        if remapped is None:
            try:
                remapped, _is_chunk = kind_for_code(tag_value)
            except KeyError:
                remapped = None
        if remapped is None:
            raise BadInput(
                f"unknown tag {tag_value!r} — valid tags: {', '.join(VALID_TAGS)}",
                next=(
                    'get {"path": "skill/get", "id": "toc", "tag": "workflow"} — or, to '
                    "filter by the kind a skill is about: "
                    'get {"path": "skill/get", "id": "toc", "kinds": "<kind>"}'
                ),
            )
        kind_axes.append(remapped)
    if kinds is not None and not is_known_kind(kinds):
        try:
            long_kind, _is_chunk = kind_for_code(kinds)
        except KeyError:
            raise BadInput(
                f"unknown kind {kinds!r} for kinds=",
                next='get {"path": "skill/get", "id": "toc"} — each row\'s kinds are'
                " listed in the skill itself",
            ) from None
        raise BadInput(
            f"kinds= takes the long kind name, not the short handle code"
            f" — {kinds!r} is the code for {long_kind!r}",
            next=f"{render_verb('get', 'skill', id='toc', kinds=str(long_kind))}",
        )
    graph = _get_skill_graph()
    if family is not None and family.strip().lower() not in graph.families:
        raise BadInput(
            f"unknown family {family!r}",
            options=sorted(graph.families),
            next='get {"path": "skill/get", "id": "toc", "by": "family"} groups skills by family',
        )
    sets: list[frozenset[str]] = []
    if family is not None:
        sets.append(frozenset(graph.by_family(family.strip().lower())))
    for tag_axis in tag_axes:
        sets.append(frozenset(graph.by_tag(tag_axis)))
    for kind_axis in kind_axes:
        sets.append(frozenset(graph.by_kind(kind_axis)))
    if kinds is not None:
        sets.append(frozenset(graph.by_kind(kinds)))
    if stale_only:
        sets.append(stale_slugs or frozenset())
    if not sets:
        # Only ``AUDIT:stale`` was given and ``stale_slugs`` handled it
        # above — unreachable, but an empty set beats an IndexError.
        return frozenset()
    result = sets[0]
    for s in sets[1:]:
        result &= s
    return result


# The shipped corpus — the ``{slug → raw}`` map, its walk/plugin-root
# machinery and the ``skill_exists``/``skill_corpus_texts`` probes —
# lives in :mod:`precis.utils.skill_common` so layers below handlers
# read the same map (import-linter: "workers import store and utils,
# never handlers"; ``skill_garden``, gr658419, is the first worker-side
# reader). The import aliases above keep this module's pre-move names —
# ``_load_skills_map``, ``_walk_skill_root`` — valid for existing
# callers and tests.

# The store stamps skill reads without importing handlers (import-linter:
# "store is the bottom layer"); it takes the existence probe by registration.
_refs_ops.set_skill_probe(skill_exists)

# The notation lint's `~N` section-selector carve-out asks the same "is
# this a served skill?" question through its own probe seam (gr674776);
# the probe also covers plugin-contributed slugs.
set_skill_slug_probe(skill_exists)


def _list_skills() -> list[str]:
    """Return all available skill slugs (without the ``.md`` suffix).

    Includes slugs from any subdirectory under
    ``src/precis/data/skills/`` (personas/, refs/, etc.).
    """
    return list(_load_skills_map().keys())


def _corpus_has(corpus: dict[str, str] | None, slug: str) -> bool:
    """``slug`` exists in ``corpus`` (a worktree map) or the packaged corpus."""
    return slug in corpus if corpus is not None else skill_exists(slug)


def _skill_alias_target(slug: str, corpus: dict[str, str] | None = None) -> str | None:
    """Canonical slug when ``slug`` is a registered served alias whose
    target exists in ``corpus`` (:data:`_SKILL_SLUG_ALIASES`, gr524267).

    A real file always wins — an alias shadows nothing, it only rescues
    a slug that would otherwise NotFound."""
    if _corpus_has(corpus, slug):
        return None
    target = _SKILL_SLUG_ALIASES.get(slug)
    if target is not None and _corpus_has(corpus, target):
        return target
    return None


def _serve_fallback(slug: str, corpus: dict[str, str] | None = None) -> str | None:
    """Slug to serve when ``slug`` has no file of its own.

    Order: a registered served alias (:data:`_SKILL_SLUG_ALIASES`,
    gr524267), then the gr338442 one-hop ``precis-<slug>-help`` for a
    bare kind/verb word. ``None`` when neither resolves."""
    target = _skill_alias_target(slug, corpus)
    if target is not None:
        return target
    candidate = f"precis-{slug}-help"
    return candidate if _corpus_has(corpus, candidate) else None


def _load_skill(slug: str, *, corpus: dict[str, str] | None = None) -> str | None:
    """Return the skill body with ``{{include doc:…}}`` directives resolved.

    Returns ``None`` if the slug is unknown. Frontmatter is preserved
    through expansion (includes only live in body content), so
    callers that parse frontmatter on the result continue to work.

    ``corpus`` substitutes for the packaged map — a worktree root's
    ``{slug: raw}`` from :meth:`SkillHandler._worktree_corpus`
    (gr541511). Include expansion resolves against the same corpus:
    a worktree render sees that tree's includes, exactly what the
    file will serve once landed.

    Includes that fail to resolve are **logged and the raw content
    is returned** so the skill stays viewable rather than disappearing
    on a directive typo. The strict "fail ingest on broken include"
    gate (per docs-and-skills-redesign.md decision 10) lives in the
    boot-time scanner (``precis.ingest.skill_ingest``); SkillHandler
    is the lenient runtime path.
    """
    skills = _load_skills_map() if corpus is None else corpus
    text = skills.get(slug)
    if text is None:
        return None
    # Fast path — most skills don't carry include directives.
    if "{{include" not in text:
        return text
    # Lazy import to avoid pulling the ingest module on every
    # ``import skill`` (and to keep the import graph acyclic if the
    # ingest layer ever wants to import from handlers).
    from precis.ingest.skill_template import DocResolver, IncludeError, Includer

    includer = Includer(resolvers={"doc": DocResolver(docs=skills)})
    try:
        return includer.expand(text)
    except IncludeError as exc:
        log.warning("skill %r: include expansion failed: %s; serving raw", slug, exc)
        return text


#: Match ``kind='X'`` (or ``kind="X"``) inside the front-matter
#: ``applies-to:`` line. Power-user skills like ``precis-patent-power``
#: don't follow the ``precis-<kind>-help`` naming pattern but their
#: front-matter still names the kind via ``applies-to: search
#: (kind='patent', q=<CQL>)``. Parsing this lets the gate hide the
#: skill alongside its ``-help`` sibling when the kind is missing.
_APPLIES_TO_KIND_RE = re.compile(r"""kind\s*=\s*['"]([a-z][a-z0-9_-]*)['"]""")

# Slug stems that look like ``precis-<X>-help`` but X is *not* a kind.
# Without this set, ``precis-get-help`` derives ``'get'`` from its slug,
# the availability gate finds no kind ``'get'`` in the hub, and every
# verb-help skill gets a misleading "kind='get' not wired" banner —
# the same banner cascades into the TOC's Hidden section. We treat the
# seven path verbs as non-kinds explicitly so the slug-derived fallback
# only fires for genuine kind-help skills (``precis-markdown-help``,
# ``precis-paper-help``, etc.) where the gate is actually meaningful.
# Broad-pass usability finding 2026-05-30 (#1 + #2).
_NON_KIND_SLUG_STEMS = frozenset(
    {"get", "search", "put", "edit", "delete", "tag", "link"}
)


def _kinds_referenced_by_skill(slug: str, fm: SkillFrontmatter) -> list[str]:
    """Return every kind the skill claims to apply to.

    docs/backlog/skill-graph.md slice 1: ``kinds:`` frontmatter is now
    authoritative when present — ``fm.kinds is not None`` — since it's
    validated against the kind registry at ingest and drives the tag/
    toc-filter graph surfacing too; a legacy skill without it (``fm.kinds
    is None``, the migration hasn't reached it yet) falls back to the
    older text-derived sources, in priority order:
      1. Front-matter ``applies-to:`` — extract every ``kind='X'``.
      2. Slug suffix ``precis-<kind>-help`` — derived as a fallback
         so existing ``-help`` skills without explicit front-matter
         still gate correctly. Slugs whose stem names a *verb*
         (``precis-get-help`` etc.) are not treated as kind-targeted
         — see ``_NON_KIND_SLUG_STEMS``.

    A present-but-empty ``kinds: []`` means "no kind gate" (the file's
    own gate finding for that is a separate, ingest-time concern) —
    it does NOT fall through to the legacy sources.

    Returns an empty list for cross-cutting skills (``precis-overview``,
    ``precis-tags``, …) that don't reference any specific kind.
    """
    if fm.kinds is not None:
        return list(fm.kinds)
    kinds: list[str] = []
    applies = fm.applies_to or ""
    if applies:
        kinds.extend(_APPLIES_TO_KIND_RE.findall(applies))
    # Slug-derived fallback, only when front-matter didn't name any
    # kinds.  When the slug names an umbrella concept
    # (``precis-perplexity-help``) while the front-matter pins the
    # concrete kinds (``websearch`` / ``think`` / ``research``),
    # treating the slug-derived string as authoritative produces a
    # false "kind=perplexity not wired" banner on a valid skill.
    # (MCP critic MINOR-C — skill-availability gate false-positive.)
    if not kinds and slug.startswith("precis-") and slug.endswith("-help"):
        derived = slug[len("precis-") : -len("-help")]
        if derived and derived not in _NON_KIND_SLUG_STEMS:
            kinds.append(derived)
    return kinds


def _availability_gap(
    slug: str, *, hub: Any, corpus: dict[str, str] | None = None
) -> str | None:
    """Return a human-readable reason why this skill is filtered, or None.

    Long form for banners; :func:`_availability_gap_parts` also yields the
    short label rendered as ``[not configured: <label>]`` in search.

    Two gates:

    1. Subject-kind gate. The skill names a kind via the slug
       (``precis-<kind>-help``) or the ``applies-to:`` front-matter
       (``kind='X'``). When *any* referenced kind is missing from the
       hub, the skill is filtered — the recipes don't all run.
       Power-user companions like ``precis-patent-power`` flow through
       the front-matter side of this gate.

       **Verb-help skills are exempt from this gate** (slug stem in
       ``_NON_KIND_SLUG_STEMS``). They document a verb that applies
       to every kind that supports it; their ``applies-to:``
       frontmatter often lists file kinds for examples, and those
       being unwired in the current build is *exactly* the situation
       the skill is meant to teach you about — flagging it as "kind
       not wired" misclassifies the skill and hides it from the
       index. Round-2 picky F-5, 2026-05-30.

    2. Status gate. Front-matter ``status:`` of ``planned`` or
       ``aspirational`` flags the skill as "describes a future API,
       don't follow recipes blind". Filtered.

    Cross-cutting skills (``precis-overview``, ``precis-tags``, …)
    reference no kind and pass gate 1 automatically. They're still
    subject to gate 2.

    3. Requires gate. Front-matter ``requires:`` items (``env=NAME``,
       ``module=NAME``) and the legacy ``available-when:`` env var must
       all be satisfied (:func:`_unmet_requirements`).

    Returns ``None`` if the skill is fully available.
    """
    parts = _availability_gap_parts(slug, hub=hub, corpus=corpus)
    return None if parts is None else parts[1]


def _unmet_requirements(fm: SkillFrontmatter) -> list[str]:
    """Items of ``requires:`` / ``available-when:`` not satisfied here.

    ``env=NAME`` is met when the env var is set and non-empty;
    ``module=NAME`` when the module is importable. An unrecognised item
    shape is reported unmet (an authoring typo should be visible).
    """
    items = list(fm.requires)
    if fm.available_when:
        items.append(f"env={fm.available_when}")
    unmet: list[str] = []
    for item in items:
        scheme, _, name = item.partition("=")
        name = name.strip()
        if scheme.strip() == "env" and name:
            ok = bool(os.environ.get(name))
        elif scheme.strip() == "module" and name:
            try:
                ok = importlib.util.find_spec(name) is not None
            except (ImportError, ValueError):
                ok = False
        else:
            ok = False
        if not ok:
            unmet.append(item)
    return unmet


def _availability_gap_parts(
    slug: str, *, hub: Any, corpus: dict[str, str] | None = None
) -> tuple[str, str] | None:
    """``(short_label, long_reason)`` for an unavailable skill, else None."""
    if slug in SkillHandler._SYNTHESIZED_SKILLS:
        return None

    text = _load_skill(slug, corpus=corpus)
    if text is None:
        return None  # caller handles 'not found'

    fm = parse_frontmatter(text)
    status = (fm.status or "active").lower()
    if status in ("planned", "aspirational"):
        return (
            f"status: {status}",
            f"this skill is marked status: {status} - its examples "
            "describe a planned API, not the live runtime. Treat as "
            "design notes, not as recipes.",
        )

    unmet = _unmet_requirements(fm)
    if unmet:
        return (
            "missing " + ", ".join(unmet),
            f"this skill requires {', '.join(unmet)} which is **not "
            "available** in this deployment - its recipes will fail at "
            "that dependency.",
        )

    # Verb-help exemption from the subject-kind gate.
    if _is_verb_help_slug(slug):
        return None

    if hub is not None:
        for kind in _kinds_referenced_by_skill(slug, fm):
            # Only fire the banner if ``kind`` is a name the registry
            # *recognises* (currently active, or known-but-disabled in
            # ``loadabilities``). Slug-derived strings that don't map
            # to any kind — like ``precis-files-help`` whose stem
            # ``files`` is an umbrella concept for markdown/plaintext/
            # tex/python rather than a real kind — would otherwise
            # produce a misleading "kind='files' not wired" banner
            # pointing at a NotFound an agent can't recover from
            # (round-2 picky R2-3, 2026-05-30).
            if not _kind_is_known(hub, kind):
                continue
            if not _hub_has_kind(hub, kind):
                why = _loadability_reason(hub, kind)
                return (
                    f"kind={kind} {why or 'not wired'}",
                    f"this skill documents kind={kind!r} which is **not "
                    "wired** in this build"
                    + (f" ({why})" if why else "")
                    + " - its examples will return "
                    "[error:Unsupported] for missing env vars or "
                    "[error:NotFound] for genuinely unknown kinds.",
                )

    return None


def _loadability_reason(hub: Any, kind: str) -> str | None:
    """The boot-time reason ``kind`` is not loaded (``missing X``), if known."""
    try:
        return getattr(hub.loadabilities[kind], "reason", None)
    except (AttributeError, KeyError, TypeError):
        return None


def _kind_is_known(hub: Any, kind: str) -> bool:
    """True if ``kind`` is a name the registry recognises in any state.

    A name is "known" if it's currently loaded (in ``hub.kinds``) or
    appears in the loadability map (registered-but-disabled). Names
    that fall in neither bucket — umbrella concepts like ``files``,
    typos, third-party plugin slugs — are unknown to the gate and
    must not trigger a kind-not-wired banner.
    """
    if _hub_has_kind(hub, kind):
        return True
    try:
        loadabilities = hub.loadabilities
    except (AttributeError, KeyError):
        return False
    return kind in loadabilities


def _is_verb_help_slug(slug: str) -> bool:
    """True if ``slug`` is ``precis-<verb>-help`` for a known verb."""
    if not (slug.startswith("precis-") and slug.endswith("-help")):
        return False
    stem = slug[len("precis-") : -len("-help")]
    return stem in _NON_KIND_SLUG_STEMS


def _hub_has_kind(hub: Any, kind: str) -> bool:
    """Best-effort hub membership check.

    We access the hub through duck-typing because the SkillHandler
    may be wired up against a fake hub in tests. Treat any
    AttributeError or KeyError as "kind not registered" so the
    filter stays conservative rather than crashing the index.
    """
    try:
        kinds = hub.kinds
        # ``dispatch.Hub`` exposes ``kinds`` as a set property;
        # older / fake shapes may use a method. Accept both.
        if callable(kinds):
            kinds = kinds()
    except (AttributeError, KeyError):
        return False
    return kind in kinds


def _skill_synopsis(slug: str) -> str:
    """Pull a one-line synopsis from a skill's body.

    Strategy:
      1. First non-blank line after the front-matter that isn't an
         H1/H2 header, blockquote, or HTML comment.
      2. Trim to ~140 chars.
      3. Strip surrounding whitespace and trailing punctuation.

    Empty string if nothing usable. Used by the ``precis-toc``
    renderer so each TOC entry carries a sentence's worth of context
    without committing to the full skill body.
    """
    text = _load_skill(slug)
    if text is None:
        return ""
    body = text
    # Skip front-matter.
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            body = body[end + 4 :]
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("#", ">", "<!--", "---", "|")):
            continue
        if len(line) > 140:
            line = line[:137].rstrip() + "…"
        return line
    return ""


def _title_of_text(text: str) -> str:
    """YAML front-matter ``title:`` or first ``# H1`` in ``text`` (``""`` if none)."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].splitlines():
                line = line.strip()
                if line.lower().startswith("title:"):
                    return line.split(":", 1)[1].strip().strip("\"'")
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _skill_title_in(corpus: dict[str, str], slug: str) -> str:
    """Title of ``slug`` inside an explicit corpus map (a worktree root's)."""
    return _title_of_text(corpus.get(slug) or "")


def _skill_title(slug: str) -> str:
    """Pull the YAML front-matter ``title:`` field from a skill, if any.

    Falls back to the first ``# H1`` line, then to an empty string.
    """
    text = _load_skill(slug)
    if text is None:
        return ""
    return _title_of_text(text)
