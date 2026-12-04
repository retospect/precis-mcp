"""Shared helpers for the skill ingest path.

The frontmatter parser here replaces the hand-rolled YAML scanner at
``skill.py:_parse_frontmatter`` (predating the docs+skills redesign).
That older parser returned a flat ``dict[str, str]`` — fine when the
only fields were scalars (``status``, ``title``, ``applies-to``).
The redesign adds list fields (``invokes_personas:``) and adds
validation on ``flavor:``, so the parser graduates into a typed
:class:`SkillFrontmatter` dataclass.

See `gr690464` decision 7 (flavour
discriminator), decision 9 (runbook orchestration), decision 13
(availability gating).
"""

from __future__ import annotations

import importlib
import logging
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Final

from precis.utils.handle_registry import code_for_kind, is_known_kind, parse

log = logging.getLogger(__name__)

#: Defined flavours, per decision 7. The frontmatter field
#: ``flavor: <value>`` is emitted as a ``FLAVOR:<value>`` tag (uppercase
#: prefix → replaces within prefix, so a skill carries exactly one
#: flavour at a time).
VALID_FLAVORS: Final[tuple[str, ...]] = (
    "reference",
    "persona",
    "runbook",
    "concept",
)

#: Seed vocabulary for the ``tags:`` axis (docs/backlog/skill-graph.md
#: slice 1). A skill's ``tags:`` list is checked against this tuple at
#: ingest — see :func:`unknown_tags`. This is a lateral topic axis,
#: distinct from ``kinds:`` (the kind(s) a skill's recipes operate on)
#: and from ``flavor:`` (the single discriminator above): a skill can
#: carry any number of tags, from any number of these buckets.
#:
#: ``verbs`` is a valid *tag value* here (a skill about get/put/search
#: etc. can be tagged ``verbs``) — that's unrelated to the deferred
#: ``verbs:`` frontmatter *axis* (docs/backlog/skill-graph.md "Explicitly
#: NOT in scope"), which would name the specific verb(s) a skill covers.
VALID_TAGS: Final[tuple[str, ...]] = (
    "orientation",
    "verbs",
    "addressing",
    "drafting",
    "workflow",
    "external-sources",
    "troubleshooting",
    "design",
)

#: Closed vocabulary for the ``governs:`` axis (gr657064, interim
#: definition until the parent campaign's slice 3 settles it):
#: ``factory`` marks a skill that steers agent or factory behaviour —
#: the repo-dev workflow material migrated out of agent-local folders
#: (``.claude/skills/``, ``.claude/commands/``, ``.devin/workflows/``).
#: At ingest each entry is emitted as a ``governs:<value>`` tag, and the
#: served skill graph folds the axis onto the same ``governs:<value>``
#: tag spelling (``skill_index/graph.py``), so the steering set
#: enumerates without a filename scan:
#: ``search(kind='skill', tags=['governs:factory'])``,
#: ``search(kind='skill', q='…', tag='governs:factory')`` and
#: ``get(kind='skill', id='toc', tag='governs:factory')``.
VALID_GOVERNS: Final[tuple[str, ...]] = ("factory",)

#: ``[[slug]]`` wikilink pattern — a lateral skill-to-skill cross
#: reference inside a skill body (docs/backlog/skill-graph.md; documented
#: for agents in ``precis-addressing-help``). Mirrors the slug grammar
#: at ``handlers/skill.py:_SLUG_RE`` — kept as a private copy here
#: rather than imported, since ``skill.py`` imports from this module
#: (importing back would cycle) and the two must never drift because
#: both are anchored to the same "lowercase ascii + hyphens" filename
#: convention skill slugs already follow.
WIKILINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[([a-z0-9][a-z0-9-]*)\]\]")

#: Slugs synthesised at runtime rather than served from a markdown file
#: (``handlers/skill.py::SkillHandler._SYNTHESIZED_SKILLS`` is the
#: authoritative content; kept as a private copy here — same rationale as
#: :data:`WIKILINK_RE` above — since ``skill.py`` imports from this module
#: and importing back would cycle). A ``[[slug]]`` targeting one of these
#: is a valid wikilink, not a dangling link: the ingest gate
#: (``ingest/skill_ingest.py``) and the graph resolve against file stems
#: **union** this set. ``tests/test_skill_common.py`` pins parity against
#: ``skill.py`` so the two can't drift.
SYNTH_SKILL_SLUGS: Final[frozenset[str]] = frozenset(
    {"precis-help", "precis-status", "precis-toc", "toc"}
)


class FrontmatterError(ValueError):
    """Raised on a hard-fail static gate (decision 7 / 9 / 13)."""


@dataclass(frozen=True)
class SkillFrontmatter:
    """Parsed frontmatter from a shipped skill markdown file.

    Field names are Python ``snake_case``; YAML keys may use the
    canonical kebab-case (``last-updated``, ``applies-to``,
    ``available-when``, ``invokes-personas``) or already-snake_case
    forms — both map to the same field.
    """

    #: Skill slug (``id:`` in YAML). Matches the filename stem in
    #: ``src/precis/data/skills/`` by convention.
    id: str | None = None

    #: Human-readable title for the skill.
    title: str | None = None

    #: Lifecycle status (e.g. ``active``, ``draft``, ``phase-10``).
    status: str | None = None

    #: Cold-start budgeting tier (legacy; carried for compatibility
    #: with existing files until the migration sweeps them).
    tier: str | None = None

    #: Cold-start budgeting floor (legacy; same as ``tier``).
    floor: str | None = None

    #: Free-text scope statement, e.g. ``"put (every kind that
    #: supports it)"``. Used by the availability gate to derive the
    #: kind(s) the skill applies to.
    applies_to: str | None = None

    #: One-line summary used in the planner's skill index. Hand-
    #: written; describes what topic / discipline the skill covers
    #: in concrete terms an LLM planner can grep against. The
    #: precis-mcp boot scanner aggregates these into a single block
    #: cached into the planner's system prompt — see
    #: :mod:`precis.workers.planner_prompt`.
    summary: str | None = None

    #: The how-do-I questions this skill answers, hand-authored in
    #: task language ("how do I check whether my nanopub published?"),
    #: not capability language. Feeds the ``question_only`` embedding
    #: variant (:mod:`precis.skill_index.chunker`) alongside
    #: ``summary`` — embedded standalone so an agent's intent query
    #: matches question-to-question instead of question-to-prose. See
    #: `me691324` §1.
    answers: tuple[str, ...] = ()

    #: ISO-ish date the skill was last edited. Authored manually.
    last_updated: str | None = None

    #: Flavour discriminator, one of :data:`VALID_FLAVORS`. ``None``
    #: when the skill predates the redesign and hasn't been migrated.
    flavor: str | None = None

    #: For ``flavor='runbook'`` skills: slugs of persona skills that
    #: this runbook orchestrates. Each entry must resolve to an
    #: existing persona file at ingest time (validated downstream,
    #: not here — this parser is pure text).
    invokes_personas: tuple[str, ...] = ()

    #: Env-var name gating availability (e.g. ``"PRECIS_EPO_KEY"``).
    #: Mirrored at ingest as a tag the search-time filter respects.
    available_when: str | None = None

    #: Non-kind dependencies the skill's recipes need, each ``env=NAME``
    #: (env var set and non-empty) or ``module=NAME`` (importable Python
    #: module). Evaluated by ``skill.py::_availability_gap``; an unmet
    #: item marks the skill ``[not configured: ...]`` in skill search.
    requires: tuple[str, ...] = ()

    #: Lateral topic tags, checked against :data:`VALID_TAGS` at ingest
    #: (see :func:`unknown_tags`). A tag equal to a registered kind name
    #: is also invalid — ``kinds:`` is a separate axis. Empty tuple when
    #: absent (most existing skills predate this axis).
    tags: tuple[str, ...] = ()

    #: Kind(s) this skill's recipes operate on, validated against the
    #: kind registry (``utils/handle_registry.py``) at ingest — see
    #: :func:`unknown_kinds`. Drives availability gating in
    #: ``skill.py`` (replacing the ``applies-to:`` regex inference).
    #: ``None`` — distinct from ``()`` — means the frontmatter key is
    #: *absent*: the skill predates the migration and availability
    #: gating falls back to the legacy ``applies-to:`` inference. A
    #: present-but-empty ``kinds:`` (``()``) is itself a gate finding
    #: (docs/backlog/skill-graph.md slice 1).
    kinds: tuple[str, ...] | None = None

    #: What the skill governs, checked against :data:`VALID_GOVERNS`
    #: at ingest (gr657064): ``factory`` = a skill that steers agent or
    #: factory behaviour rather than documenting a product surface.
    #: Emitted as ``governs:<value>`` tags so the steering set is
    #: queryable. Empty tuple when absent (the common case).
    governs: tuple[str, ...] = ()

    #: Hidden provenance handles; visible sections state rules without history.
    rulings: tuple[str, ...] = ()

    #: Subject family (``family: se``) - the grouping axis behind
    #: ``family=`` on skill search/toc. ``None`` = absent: the family
    #: defaults to the slug's name-prefix stem (:func:`skill_family`).
    family: str | None = None

    #: Parent skill in the skill tree (`me693606`):
    #: the mirror-links pass makes this skill ``part-of`` it. Optional;
    #: absent, ``precis.cli.mirror_links.skill_parents`` applies the
    #: default rule.
    parent: str | None = None

    #: Whole-skill write fence (`me691026`,
    #: gr512233): ``write`` marks a skill that only teaches mutation — a
    #: read-scope connection is served a stub instead of the body.
    #: ``None``/``read`` is the default: every existing skill serves as
    #: today. Section/line fences live in the body
    #: (``utils/skill_scope.render``), not here.
    scope: str | None = None

    #: Any frontmatter keys we don't model explicitly. Preserved so a
    #: skill can carry experimental metadata without the parser
    #: rejecting it; the ingest pipeline can decide what to do with
    #: each entry.
    extra: dict[str, str] = field(default_factory=dict)


# Map canonical kebab-case YAML keys → dataclass field names.
# Forward map (kebab → snake) and reverse identity (snake passes through).
_KEY_ALIASES: Final[dict[str, str]] = {
    "applies-to": "applies_to",
    "last-updated": "last_updated",
    "available-when": "available_when",
    "invokes-personas": "invokes_personas",
}

# The fields a SkillFrontmatter actually carries (excluding ``extra``).
# Computed once at import time; used to route parsed key/value pairs
# into known fields vs the ``extra`` bucket.
_KNOWN_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "title",
        "status",
        "tier",
        "floor",
        "applies_to",
        "summary",
        "answers",
        "last_updated",
        "flavor",
        "invokes_personas",
        "available_when",
        "requires",
        "tags",
        "kinds",
        "governs",
        "rulings",
        "family",
        "parent",
        "scope",
    }
)


#: The CLOSED set of skill subject families (``family:`` frontmatter). Small
#: on purpose: a family of one is not a group. Every shipped skill is in one
#: (tests/test_skill_refs.py pins membership and >= 3 members each).
SKILL_FAMILIES: Final[tuple[str, ...]] = (
    "core",  # verbs, addressing, orientation, status
    "files",  # markdown/plaintext/tex/python/folder
    "tools",  # web, wikipedia, youtube, calc, time ... external lookups
    "memory",  # memory, anki, conv, self-consolidation
    "work",  # todo, quest, jobs, gripes, fleet, alerts
    "drafting",  # drafts, sci-* sections, figures, voice
    "mermaid",
    "paper",  # literature: papers, DOIs, research workflows
    "evidence",  # citations, provenance, findings, taproot
    "review",  # reviewer personas and review recipes
    "patent",
    "se",  # structural engineering / hexfold
    "science",  # cad, structures, materials, reactions, lab
    "pcb",
)


def default_family(slug: str) -> str:
    """Family implied by the name-prefix stem (``precis-se-x-help`` -> ``se``)
    when that stem is in :data:`SKILL_FAMILIES`; else ``other`` — the skill
    must then declare ``family:`` (a test enforces it for shipped skills)."""
    stem = slug.removeprefix("precis-").split("-", 1)[0]
    return stem if stem in SKILL_FAMILIES else "other"


def skill_family(slug: str, fm: SkillFrontmatter) -> str:
    """Declared ``family:`` or, absent that, the name-prefix stem."""
    return (fm.family or "").strip().lower() or default_family(slug)


def parse_frontmatter(text: str) -> SkillFrontmatter:
    """Parse YAML-ish frontmatter from a skill markdown file.

    Supports scalar ``key: value`` pairs and two list shapes for
    ``invokes-personas:`` —

    Block:
    ```
    invokes-personas:
      - precis-adversarial-reviewer
      - precis-citation-reviewer
    ```

    Or inline comma-separated:
    ```
    invokes-personas: precis-adversarial-reviewer, precis-citation-reviewer
    ```

    Or inline YAML flow-sequence, including a single-item list:
    ```
    invokes-personas: [precis-adversarial-reviewer, precis-citation-reviewer]
    tags: [orientation]
    ```

    ``tags:``, ``kinds:``, ``requires:``, ``answers:`` and ``governs:``
    accept the same three list shapes. Raises
    :class:`FrontmatterError` when ``flavor:`` is set to a value
    outside :data:`VALID_FLAVORS` (the only *hard-fail* validation
    that happens here). ``tags:``/``kinds:`` membership validation
    (:func:`unknown_tags` / :func:`unknown_kinds`) and cross-skill
    resolution like ``invokes_personas`` membership are downstream,
    static-gate concerns (``ingest/skill_ingest.py``) — this parser
    stays pure text-in, typed-data-out.

    Files without leading ``---`` frontmatter return an empty
    :class:`SkillFrontmatter`.
    """
    if not text.startswith("---"):
        return SkillFrontmatter()

    end = text.find("\n---", 3)
    if end == -1:
        return SkillFrontmatter()

    body = text[3:end].lstrip("\n")
    raw: dict[str, object] = {}

    # State for capturing a YAML block list: when a key appears with
    # an empty value, subsequent indented ``- item`` lines feed it.
    current_list_key: str | None = None
    current_list: list[str] = []

    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            # Blank line ends any list-in-progress (no further items).
            if current_list_key is not None:
                raw[current_list_key] = tuple(current_list)
                current_list_key = None
                current_list = []
            continue

        # Indented ``- item`` → append to the list-in-progress.
        if current_list_key is not None and line.lstrip().startswith("- "):
            item = line.lstrip()[2:].strip().strip("\"'")
            if item:
                current_list.append(item)
            continue

        # Otherwise this line is a key (closes any list-in-progress).
        if current_list_key is not None:
            raw[current_list_key] = tuple(current_list)
            current_list_key = None
            current_list = []

        if ":" not in line:
            continue

        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()

        if not val:
            # Empty value → next indented lines are list items.
            current_list_key = key
            continue

        # Inline list, only for keys we know take lists. Two inline
        # shapes: bare comma-separated (``a, b``) and YAML flow-sequence
        # (``[a, b]``, incl. single-item ``[x]``) — the bracket form is
        # stripped before splitting so both parse identically.
        list_keys = {
            "invokes-personas",
            "invokes_personas",
            "answers",
            "tags",
            "kinds",
            "requires",
            "governs",
            "rulings",
        }
        if key in list_keys and val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            items = [v.strip().strip("\"'") for v in inner.split(",")] if inner else []
            raw[key] = tuple(v for v in items if v)
        elif key in list_keys and "," in val:
            items = [v.strip().strip("\"'") for v in val.split(",")]
            raw[key] = tuple(v for v in items if v)
        else:
            raw[key] = val.strip("\"'")

    # Flush any trailing list.
    if current_list_key is not None:
        raw[current_list_key] = tuple(current_list)

    # Map kebab → snake, sort into known vs extra.
    fields_in: dict[str, object] = {}
    extra: dict[str, str] = {}
    for raw_key, raw_val in raw.items():
        canon = _KEY_ALIASES.get(raw_key, raw_key.replace("-", "_"))
        if canon in _KNOWN_FIELDS:
            fields_in[canon] = raw_val
        else:
            # Only scalars land in extra; lists for unknown keys are
            # too unusual to model generically. Coerce to string.
            extra[raw_key] = (
                str(raw_val) if not isinstance(raw_val, tuple) else ",".join(raw_val)
            )

    # Validate flavor early — hard-fail per decision 7.
    flavor_val = fields_in.get("flavor")
    if flavor_val is not None and flavor_val not in VALID_FLAVORS:
        raise FrontmatterError(f"flavor={flavor_val!r} is not one of {VALID_FLAVORS}")

    # scope: the gr512233 write fence — closed vocabulary, hard-fail like
    # flavor so a typo can't silently un-fence a write-only skill.
    scope_val = fields_in.get("scope")
    if scope_val is not None and scope_val not in ("read", "write"):
        raise FrontmatterError(f"scope={scope_val!r} is not 'read' or 'write'")

    # invokes_personas: always tuple[str, ...] regardless of input shape.
    ip = fields_in.get("invokes_personas")
    if ip is None:
        fields_in["invokes_personas"] = ()
    elif isinstance(ip, str):
        # A bare scalar (no commas, no block) — single-item list.
        fields_in["invokes_personas"] = (ip,) if ip else ()
    # else already tuple from the parser

    # answers: always tuple[str, ...] regardless of input shape — same
    # normalisation as invokes_personas above.
    ans = fields_in.get("answers")
    if ans is None:
        fields_in["answers"] = ()
    elif isinstance(ans, str):
        fields_in["answers"] = (ans,) if ans else ()
    # else already tuple from the parser

    # tags: always tuple[str, ...] regardless of input shape — same
    # normalisation as invokes_personas/answers above.
    tg = fields_in.get("tags")
    if tg is None:
        fields_in["tags"] = ()
    elif isinstance(tg, str):
        fields_in["tags"] = (tg,) if tg else ()
    # else already tuple from the parser

    # requires: always tuple[str, ...], same normalisation as tags.
    rq = fields_in.get("requires")
    if rq is None:
        fields_in["requires"] = ()
    elif isinstance(rq, str):
        fields_in["requires"] = (rq,) if rq else ()

    # kinds: unlike tags/answers/invokes_personas, absence is meaningful
    # here (see SkillFrontmatter.kinds) — a missing key must stay
    # ``None``, not normalise to ``()``. Only coerce a bare scalar.
    kd = fields_in.get("kinds")
    if isinstance(kd, str):
        fields_in["kinds"] = (kd,) if kd else ()
    # else: None (absent) or already tuple from the parser — untouched.

    # governs: always tuple[str, ...], same normalisation as tags.
    gv = fields_in.get("governs")
    if gv is None:
        fields_in["governs"] = ()
    elif isinstance(gv, str):
        fields_in["governs"] = (gv,) if gv else ()

    rulings = fields_in.get("rulings") or ()
    if isinstance(rulings, str):
        rulings = (rulings,)
    assert isinstance(rulings, tuple)
    for handle in rulings:
        parsed = parse(handle)
        if parsed is None or parsed[0] not in {"memory", "gripe", "todo"} or parsed[1]:
            raise FrontmatterError(
                f"rulings: {handle!r} must be a memory/gripe/todo handle"
            )
    fields_in["rulings"] = rulings

    # fields_in is dict[str, object] (frontmatter is parsed dynamically);
    # unpacking it into SkillFrontmatter's typed fields can't be checked
    # statically. Each value is coerced/validated above before landing here.
    return SkillFrontmatter(extra=extra, **fields_in)  # type: ignore[arg-type]


def flavor_tag(fm: SkillFrontmatter) -> str | None:
    """Return the ``FLAVOR:<value>`` tag string for a frontmatter,
    or ``None`` if no flavour is declared.

    Centralised so the ingest path can't drift from the convention.
    Decision 7: uppercase prefix → replaces within prefix.
    """
    if fm.flavor is None:
        return None
    return f"FLAVOR:{fm.flavor}"


def unknown_tags(tags: tuple[str, ...]) -> tuple[str, ...]:
    """Return the subset of ``tags`` that fail the ``tags:`` axis gate.

    A tag is invalid when it isn't in :data:`VALID_TAGS`, or when it
    equals a registered kind name — ``kinds:`` is a separate axis, so
    e.g. ``tags: [paper]`` is rejected in favour of ``kinds: [paper]``.
    Order-preserving, may contain duplicates if the author repeated one.
    """
    return tuple(t for t in tags if is_known_kind(t) or t not in VALID_TAGS)


def unknown_governs(governs: tuple[str, ...]) -> tuple[str, ...]:
    """Return the subset of ``governs`` outside :data:`VALID_GOVERNS`.

    Same closed-vocabulary discipline as ``tags:`` — a typo'd value
    (``governs: facotry``) must not silently tag a steering skill as
    ordinary. Order-preserving."""
    return tuple(g for g in governs if g not in VALID_GOVERNS)


def unknown_kinds(kinds: tuple[str, ...]) -> tuple[str, ...]:
    """Return the subset of ``kinds`` not present in the kind registry
    (``utils/handle_registry.py``, built-ins + plugin kinds).
    Order-preserving."""
    return tuple(k for k in kinds if not is_known_kind(k))


def kind_label(kind: str) -> str:
    """Render ``kind`` with its short handle code, e.g. ``"paper (pa)"``.

    Falls back to the bare kind name when it has no registered code
    (defensive — every :data:`KIND_CODES` entry has one by construction,
    but a caller may pass an unvalidated string).
    """
    try:
        return f"{kind} ({code_for_kind(kind)})"
    except KeyError:
        return kind


def extract_wikilinks(text: str) -> tuple[str, ...]:
    """Extract every ``[[slug]]`` wikilink target from a skill body.

    Order-preserving, deduplicated (a skill linking the same slug twice
    counts once for graph-edge purposes). Matches anywhere in ``text``,
    including inside the front-matter block — in practice front matter
    never contains one, but scanning the whole file avoids a second
    front-matter-stripping pass just for this.
    """
    seen: dict[str, None] = {}
    for m in WIKILINK_RE.finditer(text):
        seen.setdefault(m.group(1), None)
    return tuple(seen)


# ---------------------------------------------------------------------------
# The shipped corpus — ``{slug → raw markdown}`` for every skill
# ---------------------------------------------------------------------------
#
# The corpus map lives here, not in ``precis.handlers.skill``, because
# layers below handlers need the same corpus the server serves: the
# import-linter contract "workers import store and utils, never handlers"
# bars ``precis.workers`` from reaching the handler module, and the
# ``skill_garden`` job (gr658419) is the first worker-side reader.
# ``handlers/skill.py`` re-exports these names, so pre-move imports such
# as ``from precis.handlers.skill import skill_corpus_texts`` still work.

#: Slugs are conservative: lowercase ASCII alphanumerics + hyphens.
SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9\-]*$")

#: The entry-point group third-party packages use to contribute a skill
#: root — each entry point's value is an importlib-resources package
#: anchor walked like the packaged root.
SKILL_PLUGIN_GROUP: Final = "precis.skills"

#: The precis-static plugins whose how-to guides precis serves as skills,
#: ``package name -> "module:Class"``. Mirrors the names ``precis.mcpd``
#: registers (``static_host.STATIC_PLUGINS``: calc and time as precis-static
#: ships them; ``_inventory.STATIC_BASES``: the precis-static base classes
#: of the chem and random wrappers). A private copy for the reason
#: :data:`WIKILINK_RE` is one: ``precis.mcpd`` imports the handler tree
#: and, through precis-static, sympy and pint, so this low-level module
#: cannot import it. ``tests/test_skill_static_guides.py`` pins parity.
#: A plugin precis does not serve (``words``) is not listed, so its guides
#: stay out of the corpus.
STATIC_GUIDE_PLUGINS: Final[dict[str, str]] = {
    "calc": "precis_static.calc:Calc",
    "time": "precis_static.time:Time",
    "chem": "precis_static.chem:Chem",
    "random": "precis_static.random:Random",
}

#: Subject family the precis-static guides join (they are external
#: lookups, like the other ``tools`` skills).
STATIC_GUIDE_FAMILY: Final = "tools"

#: Process-wide cache of ``{slug → raw markdown body}``. First call
#: to :func:`load_skills_map` populates it; subsequent calls reuse
#: it. Tests that mutate the on-disk skill corpus must call
#: :func:`skills_map_cache_clear` to force a re-scan (handlers'
#: ``_load_skills_map_cache_clear`` wraps it).
_SKILLS_MAP_CACHE: dict[str, str] | None = None


def walk_skill_root(node: Any, out: dict[str, str]) -> None:
    """Add every ``*.md`` skill under ``node`` to ``out`` (first writer
    wins, so built-ins beat plugins on a slug clash)."""
    for entry in node.iterdir():
        name = entry.name
        if name.startswith("__"):
            continue  # skip __pycache__, __init__.py, etc.
        if entry.is_dir():
            walk_skill_root(entry, out)
            continue
        if not name.endswith(".md"):
            continue
        stem = name[:-3]
        if not SLUG_RE.match(stem) or stem in out:
            continue
        try:
            out[stem] = entry.read_text(encoding="utf-8")
        except (OSError, FileNotFoundError) as exc:
            log.warning("could not read skill %s: %s", stem, exc)


def plugin_skill_roots() -> list[Any]:
    """Resolve skill roots contributed via the ``precis.skills``
    entry-point group. Failures are logged, never raised — one broken
    plugin must not brick the skill surface (mirrors ``_load_plugins``)."""
    roots: list[Any] = []
    try:
        from importlib.metadata import entry_points

        eps = entry_points(group=SKILL_PLUGIN_GROUP)
    except Exception as exc:  # defensive — importlib surface is stable
        log.warning("precis.skills discovery failed: %s", exc)
        return roots
    for ep in eps:
        try:
            roots.append(resources.files(ep.value))
        except Exception as exc:
            log.warning(
                "precis.skills plugin %r (%s) failed: %s", ep.name, ep.value, exc
            )
    return roots


def static_guide_texts() -> dict[str, str]:
    """``{slug -> text}`` of the guides precis-static ships for the plugins
    precis serves (:data:`STATIC_GUIDE_PLUGINS`), each with the precis
    frontmatter added to the guide's own header.

    A plugin's guides are the files in its class's ``skills_dir()``. The
    header gains what a precis skill needs and the guide cannot say:
    ``id`` (the slug), ``family: tools``, ``kinds`` (the plugin's name),
    ``applies-to`` (the paths the guide's example calls name,
    ``mcp_dispatch``'s ``Skill.uses``), ``tags: [workflow]`` and
    ``status: active``. A key the guide's own header declares is kept as
    the guide has it. The body is the guide's, byte for byte. precis-static
    is imported here, on first use, because importing it costs seconds.
    """
    from mcp_dispatch import skills as dispatch_skills

    out: dict[str, str] = {}
    for package, target in STATIC_GUIDE_PLUGINS.items():
        module_name, _, class_name = target.partition(":")
        try:
            plugin = getattr(importlib.import_module(module_name), class_name)
        except (ImportError, AttributeError) as exc:
            log.warning(
                "precis-static plugin %r (%s) not loaded: %s", package, target, exc
            )
            continue
        directory = plugin.skills_dir()
        if directory is None:
            continue
        found, problems = dispatch_skills.scan(
            package, directory, dispatch_skills.STANDARD_NAMES
        )
        for problem in problems:
            log.warning("precis-static guide left out: %s", problem)
        for skill in found:
            if not SLUG_RE.match(skill.name) or skill.name in out:
                continue
            try:
                raw = skill.file.read_text(encoding="utf-8")
            except OSError as exc:
                log.warning("could not read guide %s: %s", skill.name, exc)
                continue
            derived = {
                "id": skill.name,
                "family": STATIC_GUIDE_FAMILY,
                "applies-to": ", ".join(u for u in skill.uses if "/" in u),
                "kinds": f"[{package}]",
                "tags": "[workflow]",
                "status": "active",
            }
            out[skill.name] = _add_header_keys(raw, derived)
    return out


def _add_header_keys(text: str, derived: dict[str, str]) -> str:
    """``text`` with ``key: value`` lines for each ``derived`` key its own
    header lacks, added at the end of the header; the body is untouched."""
    from mcp_dispatch import skills as dispatch_skills

    declared, _ = dispatch_skills.split(text)
    lines = text.lstrip("\ufeff").lstrip().split("\n")
    end = next(n for n in range(1, len(lines)) if lines[n].strip() == "---")
    added = [f"{k}: {v}" for k, v in derived.items() if k not in declared and v]
    return "\n".join([*lines[:end], *added, *lines[end:]])


def load_skills_map() -> dict[str, str]:
    """Return ``{slug → raw markdown body}`` for every shipped skill.

    Walks ``src/precis/data/skills/`` recursively so subdirectory
    organisation (``personas/``, ``refs/``, …) is invisible to callers
    — every ``*.md`` whose stem matches :data:`SLUG_RE` is reachable
    via the handler's ``_load_skill`` regardless of its directory. Then
    adds the how-to guides of the precis-static plugins precis serves,
    read from the installed wheel (:func:`static_guide_texts`), then walks
    any skill roots contributed by third-party packages via the
    ``precis.skills`` entry-point group (built-ins win slug collisions).

    Cached on first call. Process-wide; restart the server to pick
    up new files on disk in production. Tests that mutate the corpus
    call :func:`skills_map_cache_clear`.
    """
    global _SKILLS_MAP_CACHE
    if _SKILLS_MAP_CACHE is not None:
        return _SKILLS_MAP_CACHE

    out: dict[str, str] = {}
    try:
        root = resources.files("precis.data.skills")
    except (ModuleNotFoundError, FileNotFoundError):
        log.warning("precis.data.skills package missing")
    else:
        walk_skill_root(root, out)

    for slug, text in static_guide_texts().items():
        out.setdefault(slug, text)  # built-ins win a slug clash

    for proot in plugin_skill_roots():
        walk_skill_root(proot, out)

    _SKILLS_MAP_CACHE = out
    return out


def skills_map_cache_clear() -> None:
    """Drop the cached ``{slug → raw}`` map (tests after corpus edits).
    The derived skill-graph cache stays a handler concern —
    ``handlers.skill._load_skills_map_cache_clear`` clears both."""
    global _SKILLS_MAP_CACHE
    _SKILLS_MAP_CACHE = None


def skill_exists(slug: str) -> bool:
    """Whether ``slug`` names a shipped (or plugin-contributed) skill.

    Cheap: one dict-membership probe against the process-wide skills map
    (gr332020 item 2 — the auto-generated ``precis-<kind>-help`` error
    breadcrumb must not point at a skill that doesn't exist)."""
    return slug in load_skills_map()


def skill_corpus_texts() -> dict[str, str]:
    """Public accessor: ``{slug: raw markdown body}`` for every shipped
    (or plugin-contributed) skill.

    Thin wrapper over :func:`load_skills_map` so a caller outside this
    module — the server seam's graph build
    (:func:`precis.skill_index.build_skill_graph`), slice 4's kind-help
    injection — doesn't reach through a leading-underscore private to
    get the corpus (docs/backlog/skill-graph.md slice 1, item 3).
    Returns a fresh copy each call so a caller can't mutate the
    process-wide cache.
    """
    return dict(load_skills_map())
