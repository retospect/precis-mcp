# LLM-facing prose — repo-dev docs

**Audience**: anyone writing/editing docs an agent reads to *develop this
repo* — `CLAUDE.md`, `docs/codebase.md`, package `__init__.py` docstrings, the vocabulary taxa,
`AGENTS.md`, the repo-dev memory graph (spec roots, sections, rulings and
gotchas under `me568215` — `precis-spec-help`), `docs/backlog/threads/`,
and files under `.claude/{agents,skills,commands}/`.

**These arch/design docs are LLM-guidance-first, human-second.** Written to
be *acted on* by an agent, not read for narrative. So: no filler, no
executive summary, no motivational preamble — the internals are the payload.

**Sibling, opposite cut-list**: `docs/conventions/skill-authoring-style.md`
governs the **product** surface (`src/precis/data/skills/`) — docs read by a
cluster agent that can only call the four tools (`get`, `search`,
`create`, `destroy`). This is a deliberate
**fork**, not a shared kernel: the tone rules match, but the cut-list
**inverts**. There, internal names are noise (cut them). Here, **internals
are the payload** — name `chunks`, worker names, ADR numbers, migration
files precisely, with a pointer to the code. Don't apply the product
cut-list to a dev doc; it deletes the point.

That product surface lives at `src/precis/data/skills/precis-*-help.md`,
served via `get {"path": "skill/get"}`. Entry points: `precis-toolpath-help`
(canonical call sequences per scenario) and `precis-overview` (master kinds
table + skill index — it, plus the synthesised `precis-help`, is the
authoritative kind catalogue; the README lists only a sample).

## The rule

> **Write for the LLM. Terse, precise, no warm-up.**
> **Name the invariant + point to the code; don't restate the code.**

- One sentence per concept. Two is suspicious. Three needs cutting.
- No transitions, no soft framing, no reassurance ("by design", "note that").
- Tables and inline `# comments` beat prose paragraphs.
- If a pointer carries the meaning, drop the prose and just point.
- **Don't justify tool/design choices.** The choice is made — state what the
  thing *does*, not why it beat the alternative. Naming a rejected or legacy
  tool ("plain git, not `git town`"; "instead of the old X") just burns
  tokens; cut it. Rationale worth keeping lives once, in an ADR.

## Point, don't copy

Every fact lives at exactly **one** altitude; elsewhere you link to it.
Duplication is N rot sites for one fact.

| Altitude | File | Holds |
|---|---|---|
| **Router** | `CLAUDE.md` | what-before-first-tool-call + where everything is |
| **Orientation** | `docs/codebase.md` | invariants, lifecycle, subsystem map, seams |
| **Reference** | package docstrings, product skills | present-state per subsystem |
| **Rationale** | the owning package docstring's "why" lines | why a decision, what was rejected |
| **Vocabulary** | taxa under `tn559460` (`search {"t": "taxon", "q": "<term>", "under": "tn559460"}`) | coined term → best entry-point file |

Put a fact in the wrong altitude and it rots: status in the orientation doc,
rationale in the router, etc.

## Present-tense, invariant-biased

Describe what **survives a refactor** (seams, contracts, the append-only
chunk rule) — not current status (belongs in the owning package docstring) and not the
dated story (that's `git log`; there is no CHANGELOG). A doc pinned to
invariants rots slowly; one pinned to status rots on the next commit.

Keep current version numbers and dependency constraints out of prose. Point
to `pyproject.toml` or the relevant requirements file for what is required,
`uv.lock` for the resolved versions and `importlib.metadata.version(name)` for
what is installed. Generate any display of those values from the same sources.
Tests should check the metadata itself.

## Freshness contract

- **Update in the same commit** that changes what the doc describes.
  Freshness is `git log <doc>` — no verified-at stamps; a sha embedded in
  a doc is a churn line that conflicts across concurrent worktrees.
- `/land` and `/go` re-check touched-subsystem docs before shipping;
  the `map-staleness-reminder` hook nudges on the paths that usually drift.
- **Terse is a freshness mechanism**: a short doc gets re-read and
  re-verified; a long one rots unread. Cut before you add.
