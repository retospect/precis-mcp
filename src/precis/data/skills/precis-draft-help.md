---
id: precis-draft-help
family: drafting
title: precis — the editable document kind
summary: author a living document as chunks — create, search, edit text, reorder/reparent, soft-delete; markdown-ish prose with [dc…] links (any handle) and bare [pc…] paper-chunk citations; reading a draft (outline, windows, fisheye) is in precis-draft-reference-help
answers:
  - how do I create a new draft, or fork/scaffold one from an existing document?
  - how do I search inside a draft — lexical, semantic, or regex?
applies-to: draft/get, draft/put, draft/edit, draft/delete, search (t="draft")
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-help — author a living document

A `draft` is a project's **editable, chunk-native write-up**. Postgres is
canonical; export supports LaTeX/PDF/Word. Unlike frozen `paper`s, draft
chunks can be reordered, reparented and rewritten. **One draft per project.**
A write-up deliverable — a summary, digest or report — is a draft, never a
markdown file.

Five verbs, no new ones: `draft/put` (create / add a chunk), `draft/edit` (change text
**or** structure), `draft/get` (outline / verbatim), `draft/delete` (soft-retire),
`search` (lexical / semantic over prose). `draft/tag` raises
`Unsupported`. Use `draft/link` with `parent`, `serves` or `draft-of` for a
whole draft and `derived-from` for one chunk. Editing out a mention keeps
its edge. Drop it with
`create {"path": "draft/link", "id": "dc<id>", "target": "<handle>", "rel": "related-to", "mode": "remove"}`
or use the draft slug for an edge from the whole draft.

The autolinker grounds each cross-reference on its source chunk and target
(see `precis-draft-cite-help`). It creates `cites` for papers, patents and
findings, and `related-to` for other mentions. Export omits authoring links.
For exportable citations, cite a source-grounded finding hub or the paper,
patent or datasheet it grounds on.

Read a `/smartdraft/<id>` or `/smartdraft/<slug>` page with
`get {"path": "draft/get", "id": "dr<id>"}`.

## Quick reference — verbs, views, edit params, grammar

See [[precis-draft-reference-help]]. Reading a draft — outline, one chunk,
`~heading`, reading-order windows, fisheye — is covered there too.

## Search a draft — lexical, semantic, regex

```python
search {"t": "draft", "q": "direct air capture"}  # across ALL drafts
search {"t": "draft", "q": "direct air capture", "scope": "test01"}  # one draft
search {"t": "draft", "q": "capture", "scope": "dc8", "mode": "lexical"}  # subtree under a heading; keyword (default mode: hybrid)
search {"t": "draft", "q": "methods", "headings_only": true}  # jump to a section heading
```

`scope=` narrows to one draft (slug) or one section (`dc<id>` → that
chunk's subtree); omit it to search every draft. `search {"id": "dc<id>", "q": "<q>"}` is accepted too — the handle already names the scope. Each hit
shows `draft:<slug>` and `dc<id>`; read one with `get {"path": "draft/get", "id": "dc<id>"}`.

For regex search and scoped substitution examples, see
[[precis-draft-reference-help]].

## Create a draft — new, fork, or scaffold

A draft carries no `project:` tag — that lives on the project *todo*; the
draft is bound 1:1 by a `draft-of` link. `get {"path": "draft/get", "project": "<project>"}`
resolves the project todo and returns the bound draft's outline
(mutually exclusive with `id=`):

```python
get {"path": "draft/get"}  # list ALL drafts
get {"path": "draft/get", "project": 745644}  # → that project's draft outline
```

Unbind or rebind the owner with `create {"path": "draft/link", "id": "<slug>", "target": "todo:N", "rel": "draft-of", "mode": "remove"}` (`"mode": "add"` rebinds); add refuses while a
live owner exists. Readers skip a retired owner; `precis draft
audit-owners` counts them.

A draft is born with a title heading (never empty), bound 1:1 to its
project todo. The brief lives on the project's `meta.workspace.brief`;
the draft carries `path`/`format`.

```python
create {"path": "draft/put", "id": "nanotrans", "project": 745644, "title": "Nanoscale Transistors", "meta": {"workspace": {"path": "projects/nanotrans", "format": "tex"}}}  # bare int todo id (or "todo:N"); a td-handle is refused  # 1 — creates the draft + its title heading dc1
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "heading", "text": "Introduction", "at": {"after": "dc1"}}  # 2 — a section heading → returns dc12
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "paragraph", "text": "Nanoscale transistors …", "at": {"into": "dc12", "last": true}}  # 3 — a paragraph under it

create {"path": "draft/put", "id": "dc12", "chunk_kind": "item", "text": "a new item"}  # id=<chunk> writes into its draft, placed after that chunk (an explicit at= still wins; the anchor then names the draft)

create {"path": "draft/put", "copy_of": "nanotrans", "project": "Nanotrans review pass", "id": "nanotrans-r2"}
# → fork: forked draft 'nanotrans-r2' bound draft-of a freshly minted project; source untouched

create {"path": "draft/edit", "id": "nanotrans", "scaffold": "paper"}
# → scaffold: Abstract, Introduction, Related Work, Methods, Results, Discussion, Conclusion
```

`chunk_kind`, `at` and the other draft params are top-level arguments of `draft/put`:
`create {"path": "draft/put", "id": "<slug>", "text": "<text>", "chunk_kind": "paragraph", "at": {"after": "dc12"}}`.

**Fork** deep-copies every chunk (live and retired), hierarchy, and every
link touching it, into a NEW draft; source is never touched. `project=`
is required — an existing project todo *or* a title string that mints
one; refuses if that project already owns a draft. `id=` seeds the new
slug (deduped `-2`/`-3`… if omitted, default `<src>-copy`). The copy
starts fully unreviewed (review history not carried over).

**Scaffold** appends a document class's standard section skeleton after
whatever is already there. Classes: `paper`, `patent`, `report`,
`review` (survey), `manufacturing`, `book` (Preface, Introduction,
Background, Chapter 1-3, Conclusion, Bibliography), `summary` (short
digest — Summary, Key Points, Details, References). Unknown class →
`BadInput` listing valid ones; `id` may be the slug or any
`dc<id>` inside it. Never overwrites or reorders — only
appends; re-scaffolding an already-scaffolded draft adds a second copy,
so scaffold once, early.

Place a section at the FRONT with `"at": {"before": "dc<first-section-heading>"}`; an `after` anchor on the intro paragraph
makes the heading a sibling of that paragraph — at the document end when
it is the last root-level chunk.

## Length budgets & section styles (heading chunks)

```python
create {"path": "draft/edit", "id": "dc<heading>", "word_target": {"min": 200, "max": 400}}  # {} clears; "style": "<section-style skill>" sets the style
```

`word_target=` bounds are non-negative ints, `min <= max`, either
omittable; counts come from `view='wordcount'` (subsections included) and
the web reader badges off-target sections. `style=`
tells review personas and scaffolded genres what the section should look
like.

A scene break is a text-less heading: `create {"path": "draft/put", "id": "<slug>", "chunk_kind": "heading", "text": "", "meta": {"style": "scene-break"}}`; no ToC entry.

Forms capping a box in **characters** (grant portals) use `char_target`,
same shape:
`create {"path": "draft/edit", "id": "dc<heading>", "char_target": {"max": 350}}` (`{}`
clears). The count is the section's prose text with **every character
counted, spaces and punctuation included**; inline `[dc…]`/`[pc…]` refs
are stripped and markdown links count their visible text. `view='wordcount'`
then adds `chars` / `char_target` / `char_verdict` columns (over/under/ok)
and a `⚠ … off char target` line; the web smartdraft rollup lists the
same sections. Word and char targets are independent.

## Document metadata — rename & byline

```python
create {"path": "draft/edit", "id": "nanotrans", "title": "Nanoparticle transport in packed beds"}
create {"path": "draft/edit", "id": "nanotrans", "authors": [{"name": "Doe, Jane", "affiliation": "Massachusetts Institute of Technology", "ror": "https://ror.org/042nb2s44", "orcid": "0000-0002-1825-0097"}]}  # affiliation/ror/orcid optional
```

`title=` writes `refs.title` and the title heading atomically, repairing
drift while preserving anchors. `id` is the slug or any `dc<id>`
in it. Blank title → `BadInput`. Without a root heading, only the ref changes.

`create {"path": "draft/edit", "id": "<slug>", "language": "en-GB"}` sets the draft
language (`""` clears): the Word export writes it to `w:lang`/`dc:language`;
unset exports en-US.

`ror` is the institution's [ROR](https://ror.org) id — authors sharing
one collapse to a single numbered affiliation. Renders in the web reader
and both exports (PDF via `authblk`, .docx), org name linked to its ROR;
no affiliations → a plain name list. Web reader has the same
editor: an **authors ▾** dropdown, one author per line as `Name |
Affiliation | ROR`, posting to `/drafts/<slug>/authors`.

## Record a chunk's provenance

`create {"path": "draft/link", "id": "dc<N>", "target": "memory:me<N>", "rel": "derived-from"}`
starts the edge at that chunk; `mode='remove'` drops it. `id` must be a
live chunk handle (a slug is refused).

## Add prose — one paragraph per put

Write **one paragraph per `put`**. A longer `put` splits at block
boundaries (blank lines; code/tables stay whole, a bullet block becomes a
structured list — see below), returns one handle per chunk:

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "paragraph", "text": "First para.\n\nSecond para.", "at": {"after": "dc12"}}  # → returns [dc13, dc14]
```

**Every block carries prose** — a paragraph that's only a citation, a
formula, a list, or a bare claim with no explaining text is incomplete:
state the point, then support it. A genuine figure/equation/table gets
the matching `chunk_kind` + a one-line caption, not a bare "paragraph."

**Plain prose, no emphasis markup** — `**bold**` and single-`*` italic
both render but read as shouting; `_italic_` does NOT render and leaves
literal `_` (collides with `$x_1$` math subscripts). No em-dashes (`—`)
or `--`. Split the sentence first. Use a comma or parentheses only for
a short gloss such as a unit or a three-word definition. Use a colon
to introduce a list or explanation.
Math (`$P_5$`), backtick code, URLs and `[handles]` are exempt. A
violation trips a `⚠ house style` hint on write, and `view='hygiene'`
counts them per rule with example `dc` handles. Two `*` forms stay
literal: an adsorbate star touching an element symbol (`*NO`, `H*`) and
the `\*` escape.

**Keep the sentence structure simple.** Put the subject, verb and object
first. Give each sentence one main fact. Keep clauses out of the space
between the subject and its verb. Give an aside its own sentence or move
it to the end. Rewrite "X, which Y, does Z." as "X does Z. It Y."

- **Before** — Carbon nanobuds, reported in 2007, are hybrid nanostructures
  formed by covalently or non-covalently bonding fullerenes to the sidewalls
  of carbon nanotubes or to a plane of graphene.
- **After** — Carbon nanobuds are hybrid nanostructures in which fullerenes
  bond to the sidewalls of carbon nanotubes or to graphene. They were
  reported in 2007.
- **Before** — Chemical reactivity, field emission (on films only) and the
  local electronic spectrum (two peaks on a single bud, no gap extracted)
  have measurements on nanobud material.
- **After** — Three properties have been measured on nanobud material:
  chemical reactivity, field emission and the local electronic spectrum.
  Field emission was measured on films only. The spectrum shows two peaks
  on a single bud, and no gap was extracted.

**No sentence opens with a lowercase identifier** — `autocatpath`,
`precis`, a lowercase glossary short ("autocatpath, the reaction
engine, …") reads as a typo at line start, and the ban on emphasis
means no italic rescue. Open with "The <identifier> …" instead, or set
the identifier in `backticks` — inline code is the documented form for
identifiers in prose and renders `\texttt` in the PDF, Consolas in
docx. Write/edit hint the opener and `view='hygiene'` flags it.

**Units & temperatures: literal sign, spaced off the value.** `63 °C` —
space, then degree sign `°` (U+00B0), then `C`. Range `63–65 °C`;
tolerance `±1 °C` (`±` = U+00B1, not `+/-`). Not a superscript, not `℃`,
not `63oC`/`63ºC`, not LaTeX (`^\circ`), not tight (`63°C`), not
`63° C`, not spelt out. SI separates a value from a unit symbol and `°C`
is one; the degree of an **angle** is not, so angles stay tight: `85°`.
Same rule governs claim sentences (`precis-notation-canon`), so prose and
claims cannot disagree. A malformed temperature trips a
`⚠ temperature/unit formatting` hint on write.

## Write a list — markdown bullets, converted on write

Write the list as ordinary markdown. A paragraph `put` whose text is
wholly a list lands as a `ulist`/`olist` container with one `item` chunk
per bullet; indentation nests. The response says so and names the
container.

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "paragraph", "text": "- NO side: N-O scission [fi348958]\n    - Bader charge shows 0.39 e transferred\n- NH3 side: Faradaic efficiency"}
# → markdown bullets → structured list: dc91 [ulist] holding 3 items
```

Why it converts: only the web reader renders markdown bullets. The PDF
and docx exports build lists from the container/item shape — bullet text
inside a paragraph reaches them as one run-on line. Structured, each item
is its own `dc` handle: citable, editable, reviewable.

Implicit paragraph conversion needs two or more bullets, every line a
bullet or its continuation; a one-bullet or dash-opening paragraph stays
text. Explicit `chunk_kind='ulist'`/`'olist'` takes one or more bullets
and the named kind wins. A one-item nested list: that put with
`at` set to `{"after": "dc<N>"}` or `{"into": "dc<N>"}`; no placeholder.
Meant prose?
`create {"path": "draft/edit", "id": "dc<container>", "list_kind": "normal"}` dissolves it
back.

The outline shows a list as one row (`dc91 [ulist] 3 items: NO side · …`);
`get {"path": "draft/get", "id": "dc91"}` renders its items in full. The qualified form
`id='<slug>~dc91'` (or `dr<ref>~dc91`) is equivalent; the selector also
takes a heading's exact title (`id='<slug>~Statement on AI Use'`) — it
resolves to that heading's `dc<N>`, and several headings sharing the title
refuse with their handles. A chunk outside that draft is NotFound.

## Add a figure, code block, or data table

See [[precis-draft-rich-content-help]]. A **data table** is
`chunk_kind='table'` with its grid as `table={header, rows}` — or a
markdown table in `text=` (`**caption**` line optional, cells typed
Excel-style):

```python
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "table", "table": {"header": ["element", "gap_eV"], "rows": [["Si", 1.12]]}, "caption": "Band gaps"}
create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "table", "text": "| element | gap_eV |\n|---|---|\n| Si | 1.12 |"}  # same table, markdown form
```

## Edit, review & retire a chunk

See [[precis-draft-review-help]]. Three traps:

- `create {"path": "draft/edit", "id": "dc<id>", "move": {"into": "dc…"}}` reparents the whole
  chunk — a list container moves with its items, a heading with its
  subtree. `destroy {"path": "draft/delete", "id": "dc<id>", "mode": "cascade"}` retires it with its
  children (`'promote'` lifts them).
- `create {"path": "draft/edit", "id": "<id>", "find": "<find>", "text": ""}` deletes a span, but a strict client can strip
  the empty `text=''` before it reaches the server; the reliable door is
  a whole-chunk `mode='replace'` rewrite minus the span.
- An aborted call or "connection closed" does not mean the write failed —
  it usually landed. `get {"path": "draft/get", "id": "dc<id>"}` and read back before retrying; a
  blind retry can double-apply.

## Cite and cross-reference in prose

See [[precis-draft-cite-help]], including `view='cites'`.

For the `cite-gap` view, see [[precis-draft-citegap-help]].

## Define an abbreviation — hover-resolve, no inline spellout

**Write the short form; define it once via a term call.** Use the
abbreviation in prose (`TTA`, `PEI`, `FET`) — do **not** spell it out
inline as `Term To Abbrev (TTA)`: the reader shows the definition on
hover wherever the short form appears (plurals like `FETs` too),
so an inline expansion is redundant clutter. A hand-written `Long form
(SHORT)` of a defined term is **flagged**: export expands the first
use; write the short alone. After any `draft/put`/`draft/edit`, the
response **hints any undefined acronyms you just wrote**, with
copy-ready calls:

```python
create {"path": "draft/put", "id": "<slug>", "chunk_kind": "term", "text": "Kil Solvent Joule Warbler", "meta": {"short": "KSJW"}}  # define it — filed under an auto-created Glossary heading
create {"path": "draft/edit", "id": "<slug>", "not_abbrev": ["CO2"]}  # OR: not-an-abbreviation — silences the hint; "is_abbrev" un-silences a wrongly-ignored token
```

The term call **is** what "define an abbreviation" means here, not an
inline parenthetical. Want the label to stay the long form
(`short='stereolithography'`) but the acronym to also hover-resolve? Add
both: `meta={'short': 'stereolithography', 'abbrev': 'STL'}` — a
distinct resolvable surface, not a replacement for `short`. Defined or
silenced tokens stop being hinted; reference a term with
`[PEI](<dc-term-handle>)` (explicit terms win over auto-detected ones).

Batch terms with `create {"path": "draft/put", "id": "<slug>", "terms": [{"text": "<text>", "meta": {"short": "ABBR"}}]}`. Strings work too. Without `at`, terms file
under their registry heading.
For mixed kinds, pass `chunks=[{'text': '…', 'chunk_kind': 'paragraph',
'meta': {}, 'at': {'last': True}}]`. Table text is a markdown grid.
View figures use caption text and `meta.view`.
Verb-level kind, metadata and placement provide defaults. Anchors must
resolve in this draft. Each batch takes up to 50 entries and rolls back
on indexed errors.

## Audit the draft — hygiene checks & the gap-finder

See [[precis-draft-review-help]].

## Steer prose changes; correct unsupported claims directly

See [[precis-draft-review-help]] — steering prose edits, fixing
unsupported claims.

## Export the draft

See [[precis-draft-export-help]]. A **drifted cite** — a `[fi<id>]`
whose hub was reworded after the citing chunk was written — **blocks
export**; rewrite the passage to the hub's current sentence (a
whole-chunk `mode='replace'` re-pins even when the prose still stands).
Undefined-abbreviation warnings are advisory — define the token
(`chunk_kind='term'`) or silence it (`create {"path": "draft/edit", "id": "<id>", "not_abbrev": ["<not_abbrev>"]}`). A
`doc_type='poster'` draft is branded by a `profile`
(`meta.workspace.poster.profile`, else the owner's default) — see
[[precis-profile-help]].

## See also

- [[precis-citation-help]] — citation kind + verifier workflow.
- [[precis-paper-help]] — read, cite, search held papers.
- [[precis-stubs-help]] — request a paper we don't have (acquisition backlog).
- [[precis-finding-help]] — flag a claim / chase an un-ingested DOI.
- [[precis-fisheye-help]] — a chunk + its neighbourhood/reference ring.
- [[precis-auto-todo-help]] — wait-on-ingest (`paper_ingested`) leaf pattern.
- [[precis-taproot-help]] — cite a claim hub (living `[fi<id>]`).
- [[precis-taproot-mint-help]] — mint a claim hub.
- [[precis-taproot-backfill-help]] — backfill `[pc<id>]`/`[pa<id>]` cites to hub cites.
- [[precis-draft-reference-help]] — the verb/view/edit-param tables and move/table/authors grammar.
- [[precis-draft-review-help]] — edit/review/retire a chunk, hygiene + gap-finder, steering.
- [[precis-draft-cite-help]] — citations vs links in prose, never fabricate, request an unheld paper.
- [[precis-draft-rich-content-help]] — figures, images, code blocks, and data tables.
- [[precis-draft-export-help]] — LaTeX/PDF/Word/reMarkable export.
- [[precis-profile-help]] — owner-scoped branding profiles for poster drafts.
- [[precis-write-paper-help]] — prose craft: structure, diction, LLM tells to avoid.
- [[precis-ai-contributions-help]] — the "AI contributions" statement: per-model lines from provenance.
