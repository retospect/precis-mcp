---
id: precis-ai-contributions-help
family: drafting
title: precis — write the "AI contributions" statement for a paper or draft
summary: how to credit the LLMs that helped write a paper — heading, per-model lines, contribution-vs-acknowledgement placement, gathering the facts from agentlog / llm / link provenance
answers:
  - how do I write the AI acknowledgement or AI-use statement in a paper?
  - should the section be called "AI disclosure"?
  - where does a model's credit go — contribution statement or acknowledgements?
  - how do I find out which models touched a draft?
applies-to: draft/get, agentlog/get, llm/get, finding/get, search t="draft"|"agentlog"|"llm"|"finding", draft/edit
tags: [drafting]
kinds: [draft, agentlog, llm]
status: active
---

# precis-ai-contributions-help — credit the models like any other contributor

Stance from Max Lieblich, "On disclosure and shame", Proofs and Prompts
(blog post, no DOI),
https://proofsandprompts.com/2026/10/24/on-disclosure-and-shame/,
2026-10-24: "disclosure" frames model use as a conflict of interest and
pushes authors toward concealment. Say what each model did, the way an
author-contribution statement says what each author did.

## Name and tone the section

- Heading: **AI contributions**. Never "AI disclosure" or "AI use
  declaration", unless the venue template mandates that wording; then use
  the template's heading and keep the body in this style.
- Matter-of-fact. No apology, no hedging ("only", "merely", "we regret").
- One line per contribution: **model + version**, **role**, **what a human
  checked**.

```markdown
## AI contributions

- Claude Opus 5.5 (Anthropic): drafted the Methods text. A human author
  rewrote it and checked every number against the lab notebook.
- GPT-4 (OpenAI): second-pass consistency check of the reference list.
  A human author resolved each flagged item.
```

Version is the exact id the run used, not the vendor family. If a version
cannot be established, write the family and say the version is unrecorded.

## Place each contribution: statement or acknowledgements

Human-equivalence test: would the same work earn a human coauthorship?

| Work | Where |
|---|---|
| Would earn coauthorship (drafting sections, analysis code, study design) | the contribution statement, as an "AI contributions" entry describing what it did |
| Would earn an acknowledgement (copy-edit, reference formatting, literature leads) | Acknowledgements, stating what it contributed |

Default: **no model authorship** — models never appear in the author list.
Check the venue's AI policy before submitting; many journals forbid AI
authorship and the community disagrees on whether models should be listed
at all. Follow the venue.

## Fallback wording when version or provenance is unknown

Prefer the exact version from provenance. Use these only when it cannot be
established:

- Claude: "Claude (Anthropic; Opus and Sonnet models, <years>)"
- OpenAI: "OpenAI GPT-4-family model"
- Perplexity: "Perplexity AI"
- Code validation: "The human authors ran all simulations and checked
  outputs against the packages' test suites", with the test counts quoted
  from the paper's own appendix. Write "the human authors", never a
  person's name.

## One statement per document

The "AI contributions" section is the only place the document lists AI
tools. Delete duplicate AI lists elsewhere (an "AI Assistants" sub-list
under Tool Acknowledgments, a "Statement on AI Use" paragraph). Keep the
non-AI software credits.

## Credit precis (every paper produced with precis)

Name precis in the software acknowledgements and in the AI contributions
line for the models it runs (next section), citing precis-mcp as a
reference both times. The DOI is stable (Reto, 2026-10-24).

| Field | Value |
|---|---|
| title | precis-mcp |
| author | Stamm, Reto |
| publisher | Zenodo |
| doi | 10.5281/zenodo.22863181 |

In a draft a citation is a `[fi<id>]` finding hub, never a typed DOI
([[precis-draft-cite-help]]). Request the record, ground a hub on it, cite
the hub ([[precis-cite-paper-help]]):

```python
create {"path": "paper/put", "doi": "10.5281/zenodo.22863181"}  # idempotent request
# once ingested: create {"path": "finding/put", "title": "<claim>", "supporters": [{"paper": "pa<id>", "source_handle": "pc<id>"}]}
```

Copy `pa<id>` / `pc<id>` from search output. A software record has no
passage to ground a hub on: cite the record whole, `[pa<id>]`. The draft
answers with a whole-paper-citation warning, which is expected here.

## List the models precis itself runs

Reto, 2026-11-18: the statement also covers the models precis runs in
the background. No `agentlog` run names them, so add one line each:

| Model | Role | Where to read it |
|---|---|---|
| summariser | wrote the passage summaries that search displays | `get {"path": "llm/get", "id": "op:llm_summarize", "view": "stats"}` — the by-model split |
| embedder | computed the vectors behind semantic search; generates no text | the Embedder block of `get {"path": "skill/get", "id": "precis-status-help"}` |
| claim drafting | drafted the claim hubs the draft cites | the hub's `trust:` line; "unstamped" means unrecorded |

The per-op stats view maps a source to its models (gr725421 fixed it):
`id='op:<source>', view='stats'` prints a "by model:" split. A summary
does not record which model wrote it. Say so, and say that the authors
checked cited statements against the source passages, not against
summaries.

Every export (Word, PDF, poster) writes this section for you (gr725421): a
draft with no "AI contributions" heading gets a generated one — writing-model
roll-ups from chunk events and cited hubs, precis and its background
models, and a marked line for the authors' check. An author-written
section under that heading is used as written. `view='hygiene'` on the
draft says when the export will generate one.

## Gather the facts from precis provenance

Never write a model name from memory. Read it from the records.

```python
get {"path": "draft/get", "id": "<slug>", "view": "links", "rel": "touched", "of_kind": "agentlog"}  # just the agentlog edges
get {"path": "agentlog/get", "id": 42}                    # one run: meta.model, meta.source, prompt, owning todo/job
get {"path": "agentlog/get", "id": "/recent"}             # recent runs, newest first
get {"path": "llm/get", "id": "<model-slug>"}             # catalog card: exact model facts for the version string
get {"path": "draft/get", "id": "dc<id>", "extent": "fisheye+1hop"}  # one chunk with what it references
```

Always pass the `rel`/`of_kind` filters on a draft's links view — the
unfiltered graph on a hot draft runs to hundreds of KB (gr514335), and
`touched` edges are the ones that matter here anyway. (`args['kind']` is
rejected at the verb — `kind` is reserved; the endpoint-kind filter is
`of_kind`.)

**Roll up the models.** The filtered links view is the provenance helper:
each `agentlog:<id>` row is one run that touched the draft. Get each
listed run (`get {"path": "agentlog/get", "id": "<n>"}`), take `meta.model` (+ the
run's timestamp/source), and roll up **distinct models with a count of
runs and the first/last dates** — that map, not prose guesses, is the
per-model line list for the contributions statement. A run's
`meta.model` may be a tier name (`opus`); resolve the exact version
from the `llm` card before writing it.

- `agentlog` runs `touched`-link every chunk they wrote or moved: that
  gives model + role per section ([[precis-agentlog-help]]). `meta.model`
  may be a tier name (`opus`); resolve the exact version from the `llm`
  card ([[precis-llm-help]]) and the run's job.
- Edits made through an MCP session leave no `agentlog` run — the
  writer stamp sits on `chunk_events.source.writer` instead (gr725421;
  `"writer": {"model": "<model>"}` on put/edit, plus the client's
  declared model; an unnamed session gets a one-time nudge on draft
  writes). The generated export section rolls those up; to read
  them directly, query `chunk_events` on the draft's chunks.
- Machine-written links carry `meta.{model,prompt_version,run_id,why}`:
  that annotation names the model behind a machine-minted edge on a
  finding or chunk ([[precis-link-help]]).
- Findings and hubs a model minted ([[precis-finding-help]]) count as
  literature-search contributions.
- Provenance covers runs inside precis only. Ask the human authors about
  work done outside it (IDE assistants, chat tools, code generation) and
  about what they verified: only a human can attest to that.

## Worked example: draft `nano-computer`

Before (chunks `dc1516301`..`dc1516309`, "Statement on AI Use"): "This
proposal was written collaboratively between human authors and AI
assistants. AI tools were used for: literature search and synthesis; draft
text generation and editing; code generation for simulations and analysis;
citation discovery and formatting; error checking and consistency
verification. Human authors reviewed and edited AI-generated content,
verifying claims against primary literature. AI assistants boosted
productivity without replacing scientific judgment or domain expertise."
The models sit apart under Tool Acknowledgments (`dc1516253`) with no
version and no link to what each did.

After:

```markdown
## AI contributions

- Claude (Anthropic, <version>): drafted and edited the proposal text and
  wrote the simulation and analysis code. Human authors rewrote and
  reviewed all text, and verified every claim against the primary
  literature. <who ran and validated the code>
- Perplexity (<version>): literature discovery and citation finding. Human
  authors read each cited source.
- GPT-4 (OpenAI, <version>): supplementary analysis and consistency
  checks. Human authors reviewed each flagged item.
- Cascade/Windsurf (Codeium): IDE used for document editing and workflow
  automation.
```

Under the one-statement rule, also delete the Tool Acknowledgments AI
sub-list (`dc1516253`) and keep the non-AI software credits. Angle-bracket items come from the `agentlog` / `llm` records above or the
authors; leave none unresolved in the final text. Drop the sentence that
AI "boosted productivity without replacing judgment": it is
defensive, and the verification lines already say who was responsible.

## See also

- [[precis-draft-help]] — edit the section in the draft.
- [[precis-write-paper-help]] — prose craft and citation density.
- [[precis-draft-export-help]] — venue templates and export.
