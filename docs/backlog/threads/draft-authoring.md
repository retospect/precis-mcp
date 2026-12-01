---
roster: active
pillar: memory-graph
effort: medium
---
# draft authoring — drafts, export and the tex layer

## Resume

- **Next:** Support Reto's citation pass on the October preprint (target 2026-10-24, Reto) once release r46 deploys the export fix; then re-triage Horizon. Do next has no open local item.
- **Blocked by:** The r46 deploy of the export fix; the citation pass is owned by [nanobuds-paper](nanobuds-paper.md#resume).
- **Unblocks:** Reliable authoring and export for the monthly paper.
- **Acceptance:** Follow the linked specs and verification steps in [Do next](#do-next); check current deployment and worktree state before acting.
- **Worktree:** `draft-authoring`
- **Builds:** Not estimated here; use the owning item's current slice estimate.
- **Detail:** [Ranked work](#do-next) · [Horizon](#horizon) · [Coordination map](INDEX.md).

## Thread context

Current declared activity: the `roster:` front matter above; dated allocation decisions below are historical.

**Status:** ends when a draft can be written, linted and exported to every
format without a human working around the tool. Do-next is ordered by what
the month's preprint hits (quest qu459585; October = td459586, the nanobud
paper dr173020); triaged against it 2026-10-02.
**Last reviewed:** 2026-10-05
**Worktree:** `draft-authoring`
**Allocation decision (historical):** yes — Reto 2026-10-01: "draft authoring must work".

Created 2026-10-01 from the memory-graph pillar review.

**Resume (2026-10-03, prod 929107f32):** no code in round 3 (marked
`none`), so nothing to dogfood; the write-latency fix is live and
verified. Do-next is empty; the next session re-triages Horizon against
the October paper once nanobuds-paper clears the figure gate. td462081's
24 h spend read was $0 (parked on `ask-user`), recorded in the review
file.

## Do next

Triaged 2026-10-02 against the October paper (dr173020, td459586), in the
order its path reaches each item: Reto's findings check and hub rewording
(many edits) → pre-submission polish → export against the RSC template.
Evidence: jo461157, the placeholder-figure export, compiled 34 pages and 121
citations with no warnings beyond the ten placeholders and 160 unsigned hubs;
`view='hygiene'` reports only "all 8 cited papers have a validated DOI".

(none open; the write-latency fix shipped and was verified on prod
2026-10-03: text edits p50 24 s → 0.27 s (n=39), finding mints p50 129 s →
23 s (n=11), 0 errored dedup judges in 106; round 2's pre-gate full sync,
run by export jo464073 on 63301c5c, left all 217 `cites` edges of dr173020
byte-identical, so the chunk-scoped writes had kept them correct.)

Blocking the October export, owned by `nanobuds-paper`: jo464073 failed the
figure clearance gate, 9 of 11 figures not cleared (5 third-party figures
with permission requested, 4 with no image yet).

Hit, owned by another thread: `draft-authoring-graph-affordances`
(graph-memory-consumers) — (b) chunk history and (c) "did my edit land" are
the reads the findings check needs; its evidence came from this paper.

## Horizon

All `backlog/<slug>.md`. Not hit by the October paper (reason in brackets).

- **Authoring correctness** — `draft-hygiene-lints` remaining sections
  (notation drift: dr173020's only hits are the legitimate "NanoBud"
  trademark) · `authoring-tex-lint` (slice 2 is corpus chunks, not drafts) ·
  `degree-spacing-canon-vs-draft-lint-collision` (dr173020 has no tight °C) ·
  `draft-text-route-dc-handle-wrap` (fixed by gr693825 — the route hands the
  posted ``dc<id>`` straight to the verb instead of wrapping it ``¶dc<id>``) · `draft-doi-completeness-check`
  (dr173020's DOIs all validate) · `draft-cite-groundwork-prepass` (hold) ·
  `dossier-paper-handles-emitted-bare-not-bracketed`
  (quest tick prompt, not drafts; still a small live bug).
- **Export** — `draft-export-panel-per-format-tabs` (the gate fix is
  deployed; the submission export can pass `doi_links`/`library_links` as job
  params) · `endnote-export-validation` (hits only if submission goes docx +
  EndNote) · `export-glyph-allowlist` (jo461157 compiled with no glyph
  failures) · poster genre (shipped 2026-10-15, spec closed 2026-10-21;
  left: Reto's manual eyeball of one exported poster after deploy) ·
  `draft-section-styles`.
- **Prose framework** — terse-prose-framework (me652550)
  (idea, Reto 2026-10-14: tag-driven prose lint + story graph + card; not
  hit by the October paper).
- **Content model** — spreadsheet-tables (graph spec me685600, plan
  td685665: ids, TOON patch and formulas built; pulls, vendors, cited
  values, units and standalone tables open) · bom-tables (graph spec
  me685771, plan td685784; waits on the pull slice td685673) ·
  `draft-table-structured-enrichment` ·
  `draft-footnotes-annotations` ·
  `diagram-editing-and-chunk-binding` · `draft-refresh` ·
  `draft-inline-editor`.

## Parked

- **dr42995-boxel-draft** — retired into graph memory 2026-11-11 (gr629117):
  campaign state me474326 with children me630172–me630177. Still a one-draft
  content chore, not tooling; unpark with Reto's word on that draft. (`dft-hbond-draft-27-paywalled-dois` shipped:
  all 27 sources fetched, the one genuine over-attribution cite fixed.)
- **Patents** — `patent-authoring-loop` (status draft; absorbed
  patent-drafting-merge's expansions) · `fto-defensive-publication`: dormant on Reto's word (2026-10-01);
  unparks when he names patent work.
- **Source-backfill follow-ups** — a HyDE query lens, a Tier-1 relevance cull for
  candidate lists, and an `integrate` planner coroutine that walks accepted
  candidates into the draft; owner `src/precis/backfill/candidates.py`, each
  independently shippable, needs design per piece. Was
  `source-backfill-followups`.

## No action needed

- `canon.JUDGE_MAX_WORKERS` = 4 since round 2 (round 1 ran 8 at p50 23 s per
  mint). Revisit if prod `put(kind='finding', supporters=)` p50 climbs past
  ~45 s, or if `taproot:dedup` rows start erroring (an error reads
  as "different").

## Seam

- `knowledge-mesh (me693314)` Horizon holds draft-linearization (the draft as a graph
  view); this thread holds authoring and export of the draft itself. Neither
  reorders the other.
- `claims-and-evidence.md` owns the claim side of cite-time attach.
