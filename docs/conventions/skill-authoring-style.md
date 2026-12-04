# Skill authoring style — prose discipline for LLM-facing docs

**Audience**: anyone writing or rewriting a file under
`src/precis/data/skills/`.
**Companion**: `docs-and-skills-redesign.md` (gr690464)
covers the ingest substrate (chunker, alias groups, `FLAVOR:` tags,
boot-time scan). This file covers the *prose* that goes inside.
**Scope**: the cut-list, the "describe consequences, not algorithms"
table, the front-matter discipline, and the tone notes apply to
**every flavor** (`reference`, `persona`, `runbook`, `concept`).
The default skeleton at the bottom is `reference`-specific; persona
and runbook structural requirements (the `## Adopt this persona`
H2; `invokes_personas:` front-matter) come from the redesign doc,
decisions 8–9 — not restated here.

## The rule

> **A skill describes the contract, not the implementation.**
> **Write for the LLM. Terse, precise, no warm-up.**

Skills are read by an LLM that is about to make a call. Anything that
doesn't help the LLM *call*, *interpret* the response, or
*pick the next move* is noise.

The LLM cannot query our database, run our workers, file ADRs, or
read CHANGELOG. It can call the four tools (`get`, `search`, `create`, `destroy`) with
`<kind>/<verb>` paths. Write to that audience.

Humans rarely read these. Optimise for the LLM:

- One sentence per concept. Two is suspicious. Three needs cutting.
- Inline `# comments` inside code blocks beat a prose paragraph after.
- No transitions ("To do X, …"), no soft framing ("When the paper
  has X, …" — show it via comment), no reassurance.
- If the example carries the meaning, drop the prose entirely.

## What to cut

Categories below come from a grep pass over the existing skill
corpus. Real strings, real files. Five of them are gated:
`tests/test_skill_prose.py` ratchets ADR references, `docs/backlog/`
paths in prose, operator affordances (env vars, `precis jobs|worker`
lines, SQL), unfenced verb calls and H2 alias runs over four, against
a per-file allowlist that only shrinks.

### 1. Internal storage names

- `ref_segments`, `ref_segment_sentences`, `chunks.numerics`,
  `chunk_embeddings`, `pg_try_advisory_xact_lock`.
- Migration filenames (`0005`, `0007`, `0018`).
- The LLM cannot read these tables. It can call `get` / `search`.

### 2. Worker, job, and pipeline names

- `segment_toc` worker, `precis worker --only segments`,
  `FileCorpusIndex`, `boot-time scan-and-ingest`, `derived queue`.
- Exception: if the user must run a command to recover from a real
  error condition the LLM will see ("segments not yet computed —
  ask the user to run X"), keep the command. Otherwise cut.

### 3. Algorithm and model names

- `bge-m3`, `RRF`, `tsvector`, `pgvector cosine`, `KeyBERT`,
  `DP-uniform-cost`, `matryoshka-ordered`, `pysbd`, `marker`.
- The consequence stays; the name goes. "Hybrid lexical + semantic,
  rank-fused — there is no honest numeric score, order is the
  signal." Don't say RRF. Don't say bge-m3.

### 4. Implementation-as-marketing

- "served from the persistent discovery layer"
- "pre-computed at ingest, not recomputed on request"
- "the headline feature of the discovery-layer decision"
- "that's by design" / "by design"

The LLM is not shopping for a skill. It is calling a verb. Reassurance
of architectural correctness is for human reviewers.

### 4b. Universal-contract restatement

Don't restate behavior that's universal across a verb:

- `get` raises `NotFound` for missing refs. The LLM knows this from
  the first miss; don't write "raises NotFound if missing" on every
  kind's get-section.
- A `<kind>/tag` call with `remove` is a no-op for tags that aren't present. Same.
- `search` with no hits returns "no X matches" with a `Next:` block.
  Universal.

If a kind has *non-default* error behavior (e.g., put-paper rejects
because bodies are import-only, and the error explains why), that's
worth a sentence — but it lives in the working section it relates
to, not in a universal-error appendix.

### 5. Migration trivia and historical commentary

- "the legacy `request_doi.md` queue still works but is being phased
  out — prefer the structured finding path"
- "we don't surface a misleading numeric — list position is the
  only honest relevance signal"

Tell the LLM what to do now. If there are two ways, name the one
that works; drop the history of the other.

### 5b. Primitives that work in tests but mislead at scale

Some verbs exist and return content but produce useless output on a
real corpus — `get {"path": "paper/get"}` returns a page of 50 against a
5k-paper store. The LLM follows the lead and gets a slice that looks
like "all of them" but isn't.

Don't advertise these as discovery paths. The LLM can still discover
the verb exists from the tool schema; if they try it, they get
content (just not useful content). The skill leads with the path
that works at production scale.

### 6. UX-rendered affordances described in prose

- A prose section titled "## Cluster context in the trailer"
  explaining the `Next:` block the runtime already prints into every
  response. The LLM sees the trailer directly in tool output.
- Same for error pointers, copy-pasteable continuation lines,
  inline kind-tags on cross-kind search hits.

**Show, don't describe.** When a response block earns its place (it
demonstrates a rendering feature, a non-obvious shape, or a sub-line
structure that prose would labour to explain), include it verbatim.
The LLM gets the contract from the example.

**Don't show what the runtime will obviously emit.** A response block
that's just "here's the natural output of this verb" is redundant —
the LLM will see it the first time they call the verb. Default to a
one-sentence prose contract; add the response block only when the
sentence can't carry the meaning. The TOC table is one sentence
("rows are drillable; paste a handle as `id=`"); the cross-kind
fan-out's per-hit `kind` tag might warrant an example.

### 7. Format name-drops

- `TOON`: there is one skill (`precis-toon`) that documents the
  format itself. Other skills should *show the shape* in example
  outputs, not name-drop the format.
- Same for any internal data-shape label.

### 8. Decorative front-matter

The loader (`utils/skill_common.py:parse_frontmatter`) reads a
fixed field set — `id`, `title`, `applies-to`, `status`, `summary`,
`answers`, `flavor`, `invokes-personas`, `available-when`, `tags`,
`kinds` — see [Cross-reference and classification
axes](#cross-reference-and-classification-axes-tags-kinds-wikilink)
below for the last two.

Drop these — nothing reads them:

- `tier:`, `floor:`, `last-updated:`
- `status: phase-N` (the loader only checks `planned` /
  `aspirational` / `active`; `phase-N` is treated as "active" but
  appears nowhere in output). Use `status: active` or omit.

## What to keep

- **The paths and arg shapes.** What `<kind>/get`, `/search`, `/put`,
  `/edit`, `/delete`, `/tag` and `/link` take and return for this kind.
- **Address grammar.** `slug`, `slug~N`, `slug~A..B`, `view='toc'`,
  bare DOI for papers. Show, don't theorize.
- **Realistic examples.** Real call + real response, copy-pasteable.
  One worked example per concept beats two paragraphs about it.
- **Failure modes + the recovery path.** "If you don't know the
  slug, list with `get {"path": "paper/get"}` first." "If a DOI lookup misses,
  register a finding." A failure-mode line earns its place by
  pointing at the *next call*. A bare "X doesn't work" line does not.
- **Decision aids.** "Use `kind='paper'` for ingested papers; use
  `kind='web'` for ad-hoc URLs." When-to-use, side-by-side.
- **Cross-references to sibling skills.** `precis-citation-help`,
  `precis-finding-help`, etc. The LLM follows these.
- **User-facing concept names** keep their names: TOC, abstract,
  DOI, BibTeX, slug, chunk, segment.

## Describe consequences, not algorithms

| Don't write | Do write |
|---|---|
| matryoshka-ordered keywords | keywords, most-distinctive first |
| RRF-fused hybrid (tsvector + pgvector) | hybrid lexical + semantic search; order is the relevance signal |
| DP-uniform-cost on bge-m3 chunk vectors with a distinctiveness penalty | when the paper has no headings, segments are clustered by content |
| served from `ref_segments`, pre-computed by `segment_toc` worker | (just delete — implementation detail) |
| pgvector cosine rerank against the query embedding | the excerpt shown is the segment's most-on-topic sentence for your query |
| TOON table with `{handle\tkeywords}` header | (show the table; let the shape speak) |

## Worked before/after

**Before** (`precis-paper-help.md`, lines 134–143):

> The `view='toc'` output is a **TOON table** (one row per segment)
> with **matryoshka-ordered keywords** (most-distinctive first) and
> an **indented query-aligned excerpt sub-line** per segment, served
> from the persistent discovery layer (`ref_segments` +
> `ref_segment_sentences`) — pre-computed at ingest by the
> `segment_toc` worker, not recomputed on request. When the paper has
> explicit H1/H2 headings the segmentation uses them; otherwise the
> TOC falls back to embedding-sequence clustering (DP-uniform-cost on
> bge-m3 chunk vectors with a distinctiveness penalty against sibling
> centroids).

~110 words. Five things the LLM can't act on.

**After**:

> `view='toc'` returns one row per segment: a handle, keywords
> (most-distinctive first), and a representative excerpt aligned to
> your query when there is one. Drill into a segment with
> `get {"path": "paper/get", "id": "<handle>"}`. Segmentation follows H1/H2
> headings when the paper has them; otherwise segments are clustered
> by content.

~55 words. Everything actionable preserved. Followed in the source
file by a real example block — that's where the shape lives.

## Concrete examples vs placeholders

When showing a call where the slug / id / handle is the *point* of
the example (the LLM needs to see what a real slug looks like, what
a DOI looks like), use a concrete value:

```python
get {"path": "paper/get", "id": "abazari2024design"}
get {"path": "paper/get", "id": "10.1038/nature10352"}
```

When the slug is incidental and the code is varying the view, the
selector, or the argument shape, use `<slug>` to make the slug
visually disappear:

```python
get {"path": "paper/get", "id": "<slug>", "view": "toc"}
get {"path": "paper/get", "id": "<slug>~63..89"}
get {"path": "paper/get", "id": "<slug>~38..42"}
```

LLMs handle the `<...>` convention fine (it's standard in tech
docs). Eight uses of the same concrete slug in one block is visual
noise that buries the actual lesson (which view / selector to use).

## Fences and language tags

The triple-backtick fence is load-bearing: it signals literal,
reproduce-exactly content. Without it the LLM may paraphrase a call
and break the syntax. The language tag inside is a weaker signal but
useful for distinguishing role:

- ` ```python ` — tool calls. The content *is* valid Python (function
  calls); editors get free syntax highlighting; the LLM reads it as
  "issue this verbatim."
- ` ```text ` — example response output (TOC tables, search results,
  citation strings). Not code, don't pretend it is.

Don't mix the two inside one block. The role split is more useful
to the LLM than highlighting fidelity.

## Default skeleton (`flavor:reference`)

```markdown
---
id: precis-<kind>-help
title: precis — <short imperative summary>
applies-to: <verb>(kind='<kind>', …)
kinds: [<kind>]
tags: [<topic-bucket>]
status: active
---

# precis-<kind>-help — <one-line positioning>

<One sentence. What this kind is for, in user terms.>

## <Goal-voice H2: "Find a paper by topic when I don't know the slug">

```python
<call>
<call>  # inline comment carries the variation
```

<One or two sentences. Contract-level facts only.>

## <next H2>

...

## See also

- [[precis-<sibling>]] — <why you'd hop there>
```

The See also list is `[[slug]]` wikilink bullets — a dangling target reddens the ingest gate, so every
entry must resolve to a real file stem or a synthesised meta-skill
(`precis-help`/`precis-status`/`precis-toc`/`toc`).

### No "Not yet" / negative-laundry sections

A list of things the LLM should not try is anti-pattern. The LLM has
to mentally suppress a list it shouldn't be reading, and the list
rots silently as the API grows.

- If the runtime returns a clear, actionable error when the LLM
  tries the unsupported thing, the skill mention is redundant —
  drop it.
- If the runtime error is confusing or unhelpful, **fix the error**
  (point at the alternative in the error string). The skill is the
  wrong place to paper over a bad error message.
- If something is genuinely close to a real API (`get {"path": "paper/get", "id": "arxiv:…"}`
  pattern-matching the bare-DOI form) and the LLM will predictably
  mis-attempt it, fold one line into the relevant working section —
  not into a separate negative list.

### H2 voice

Per the redesign doc (decision 3), H2s read naturally after "I want
to …". Goal-statement, not nominalisation:

- Good: `## Drill into a section of a paper I'm reading`
- Bad: `## Drilling into sections` / `## Block-range views` / bare-verb
  H2s (`## Search`, `## Get`, …). No static gate enforces this — it's
  on the author.

### Alias-group H2s (multi-angle headings on one body)

The chunker (`src/precis/skill_index/chunker.py`, version 2) supports
**alias groups**: consecutive H2 headings with no body between them
share the body that follows. Each heading produces its own chunk
with its own embedding; an alias group with N headings = N chunks
× same body.

```markdown
## See more results
## Get additional papers after a search
## Page through search hits beyond the first batch

```python
search {"t": "paper", "q": "...", "page": 2}
```

`page=1` is the default. Bump `page=` to walk results.
```

Three angles, one body, three embeddings. Queries phrased as
"how do I page", "more results", and "what's after the first page"
each land on their respective alias.

**When to use alias groups:**

- Sections that take multiple natural-language phrasings and where
  retrieval matters (the high-traffic verbs and discovery operations).
- Sections that real-world misses have hit (capture missed queries
  from the gripe stream as alias candidates).

**When to stay singleton:**

- Meta sections (`## See also`, header chunks).
- Sections whose only natural phrasing is the H2 you already wrote.
- When you can't think of two genuinely-different framings, don't
  pad with synonyms. Two synonym H2s = two redundant chunks; the
  retrieval lift is zero and the storage cost is real.

### Picking H2 aliases that span embedding space

Synonyms don't help (`"See more results"` vs `"Get more results"`
embed near-identical). To spread aliases wide:

1. **Vary the frame** — action / goal / problem.
   - Action: `## Page through search results`
   - Goal: `## See more papers than fit on one page`
   - Problem: `## What if there are more hits than I see?`

2. **Vary the vocabulary register** — jargon / plain / beginner.
   - Jargon: `## Paginate the search response`
   - Plain: `## Get the next page of results`
   - Beginner: `## How do I see more than the first batch?`

3. **Vary the intent vector** — browse / fetch / locate.
   - Browse: `## Walk through everything that matched`
   - Fetch: `## Grab page 2 of results`
   - Locate: `## Find a specific paper deeper in the result list`

4. **Quantitative diversification** (when authoring at scale):
   LLM-generate 10-15 candidates per section; embed each with the
   runtime model (bge-m3); use **greedy farthest-point sampling** —
   start with one anchor, iteratively pick the candidate maximising
   the *minimum* cosine distance to already-selected H2s. Stop at
   K=3 or 4. Guarantees the chosen aliases span the candidate cloud
   instead of clustering.

5. **Source from real misses** — when an LLM query lands on the
   wrong section, capture it as an alias candidate. The gripe stream
   (redesign doc decision 4 — "Gripe feedback flows by adding more
   H2s to the group") is the channel.

The retrieval bench (`scripts/_h2_experiment.py`, referenced in the
redesign doc) is the measurement harness — generate candidates,
evaluate which K-set maximises P@1 against a held-out query set.

**Default size**: 2–3 aliases per high-traffic section. More than 3
hits diminishing returns; the storage cost grows linearly.

### Body length per H2

Per decision 5, one H2 = one chunk = one embedding. If a section's
body overruns the embedder's chunk budget, ingest hard-fails — split
into multiple H2s. Cut prose before splitting; usually the prose
needed cutting anyway. Keep each H2 section at or under 4000 characters: a
skill is served chunked by H2 and an oversize section breaks the chunk
budget.

### File size vs the transport cap

A whole-skill serve is bounded by `DEFAULT_MAX_BODY_BYTES` (24 KiB,
`src/precis/_result_budget.py`), measured on the **served** body — not
the file. Serve prepends a `family:`/`tags:` header and appends a graph
footer, the misled-by line and a `skill rev <sha8>` trailer: ~0.6–1.3 KB
of overhead on a reference skill, plus `[[wikilink]]` expansion (~40 B
per link) and a concern banner when open gripes link the skill. A
rendered response over the cap *refuses* with a targeted-read hint —
there is no `more` to fall back on (removed 04ef78736), so a file that
size is only reachable via `id='<slug>/toc'` + `id='<slug>~N'`.

The file-size gate sits under the cap: `tests/test_skill_size.py` fails
a file over `FAIL_BYTES` (= `DEFAULT_MAX_BODY_BYTES − 2 KiB`, the
serve-overhead margin) unless the slug is on the shrink-only
grandfather list, and warns past `WARN_BYTES` (= `FAIL_BYTES // 2`).
Past the warn line a skill should already be splitting into topic
skills — the fix is restructuring for `/toc` + `~N` section access, not
raising the cap (gr515088).

### Block rules

Each `## ` block is a `slug~N`-addressable chunk, linted by
`tests/test_skill_blocks.py` on the same `chunk_by_h2` split the
handler serves: target 500–2000 tokens, hard cap ~4k tokens (chars/4
estimate; over-cap needs a slot on the shrink-only list). One H1 (or
`title:` front matter on flat skills), no skipped heading levels, no
empty sections — stacked `##` alias groups are the sanctioned
exception. Every `get {"path": "skill/get", "id": "<id>"}`, `[[wikilink]]`, `skill:slug`
handle and `slug~N`/`slug~A..B` mention must resolve — dead xrefs fail
the gate.

## Cross-reference and classification axes (tags:, kinds:, [[wikilink]])

Three frontmatter/body axes, all gated at ingest (hard-fail):

- **`tags:`** — lateral topic bucket(s), checked against `VALID_TAGS`
  in `utils/skill_common.py` (the vocabulary; don't invent a new
  value without adding it there first). A tag equal to a registered
  kind name is rejected — that's `kinds:`'s job.
  ```yaml
  tags: [workflow, troubleshooting]
  ```
- **`kinds:`** — the kind(s) this skill's recipes operate on,
  validated against the kind registry (`utils/handle_registry.py`);
  drives availability gating (hidden when none of a skill's kinds are
  wired). Omit the key entirely for a kind-agnostic skill (e.g.
  `precis-overview`) — never `kinds: []` (present-but-empty is itself
  a gate finding).
  ```yaml
  kinds: [paper, web]
  ```
- **`family:`** — the subject family used by `family=` on skill search/toc
  and `by=family` grouping. Optional: absent, it defaults to the skill id's
  name-prefix stem (`precis-se-overview-help` -> `se`, `sci-methods` ->
  `sci`). Set it only where the prefix is wrong (e.g. `precis-doi-resolution`
  -> `family: paper`).
  ```yaml
  family: paper
  ```
- **`[[slug]]`** — a lateral cross-reference in the body (the `## See
  also` list above, or inline). Resolves against every file stem in
  the corpus plus the synthesised meta-skills; a dangling target is a
  hard gate failure, so don't invent a slug you haven't confirmed
  exists.
  ```markdown
  [[precis-search-help]] — search mechanics
  ```

## Tone notes

- No "by design," "that's by design," "explicit by design."
- No reassurance paragraphs that explain why a choice was made.
  (If the choice surprises the LLM in a way that affects how it
  calls the verb, fold the surprise into the contract description;
  otherwise drop.)
- No `## Status` sections inside the body. Status is the
  front-matter field.
- No "Note:", "Important:", "Tip:" callouts. If it matters, put it
  in line. If it doesn't, cut it.

## When in doubt

Read your draft aloud as if the audience is an LLM about to call
the verb. For every sentence ask: "Can the model do anything
different *because of this sentence*?" If no, cut it.

## See also

- `docs-and-skills-redesign.md` (gr690464) —
  ingest, chunking, alias groups, `FLAVOR:` tags, static gates.
- `src/precis/utils/skill_common.py:parse_frontmatter` — the only
  authoritative list of front-matter fields the loader honors.
