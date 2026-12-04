---
id: precis-proposal-help
family: work
title: precis — write a proposal against a call-for-proposal
summary: ingest a call-for-proposal (the cfp kind), seed a proposal project with the idea + personnel, link the cfp, and let the planner write the draft section-by-section, checking each section's word count against the cfp's limits
answers:
  - how do I start a proposal project against a call-for-proposal (cfp)?
  - what does the planner do automatically on each proposal tick?
  - why is a cfp its own kind instead of just a paper?
  - how do I add a call that is a web page, with no PDF to ingest?
  - which calls for proposals are still open, and when are their deadlines?
applies-to: cfp/get, cfp/search, cfp/put, draft/put, draft/edit, draft/get (view='wordcount'), todo/put (meta.llm_tier project), link rel='has-requirement'
tags: workflow, drafting
kinds: cfp, draft, todo
status: active
---

# precis-proposal-help — write a proposal, driven by the call

Writing a proposal in precis joins three pieces you already have:

1. **The call-for-proposal** — the requirements PDF, ingested as a
   `cfp` document (the *spec*). It is read-only and **never
   cited as evidence** — it tells you what to write, it is not a source
   to quote.
2. **A proposal project** — a strategic `todo` whose
   `meta.workspace.brief` holds your **idea + personnel** (free text),
   with `meta.llm_tier='opus'` (model tier) so the planner drives it.
3. **The proposal draft** — a `draft` (one per project), the
   editable, chunk-native deliverable. You write **into** it.

The planner reads the call, creates one draft section per required
part, writes the prose, and self-checks each section's length against
the call's word limits.

## Intake — how a human starts one

```
# 1. Ingest the call-for-proposal (same pipeline as a paper, spec kind)
$ precis add --as cfp ./nsf-25-501.pdf      # → cfp slug, e.g. nsf-25-501
#    (or drop it in the watch inbox under  inbox/cfp/)
#    read it at  /cfp/<slug>  (the paper-style two-pane reader)
#    A call that is a web page with no PDF: mint it from its URL instead.
#    This creates a cfp (never a paper) with no body; the URL is stored
#    as meta.source_url and nothing is fetched.
create {"path": "cfp/put", "url": "https://example.org/call", "title": "NSF 25-501 call"}

# 2. Create the proposal project (strategic todo) carrying the idea +
#    personnel as the workspace brief, with meta.llm_tier='opus' so it ticks.
create {"path": "todo/put", "text": "Write the NSF-25-501 proposal", "meta": {"rotation_root": true, "llm_tier": "opus", "workspace": {"path": "projects/nsf_25_501", "format": "tex", "brief": "IDEA: <one-paragraph thesis of the proposal>.\nPERSONNEL: <PI name, role, relevant track record>; <co-PI …>; <key staff …>.\nCONSTRAINTS: <budget cap, duration, any eligibility notes>."}}}

# 3. Link the call to the project so the planner consults it.
create {"path": "todo/link", "id": "<project ref_id>", "target": "cfp:nsf-25-501", "rel": "has-requirement"}

# 4. Create the draft, owned by the project (auto draft-of linked). Its
#    sections are created by the planner to match the call (below) — there
#    is no fixed proposal template; the call dictates the structure.
create {"path": "draft/put", "project": "<project ref_id>", "text": "NSF-25-501 — <working title>"}
```

That is all. The `dispatch` worker ticks the `llm_tier='opus'` project; each
tick is a planner coroutine that sees a **`## Proposal requirements`**
block (the linked call's title + section headings) and the **`##
Project context`** block (your idea + personnel brief), and proceeds.

## What the planner does each tick

1. **Read the call.** `get {"path": "cfp/get", "id": "<slug>", "view": "toc"}` for the
   required sections; `get {"path": "cfp/get", "id": "<slug>"}` / `search {"t": "cfp", "q": "word limit", "scope": "<slug>"}` for limits, eligibility, evaluation
   criteria. Do **not** `create {"path": "citation/put"}` against the cfp — it is
   the spec, not evidence.
2. **Lay down the sections.** For each required part of the call, add a
   draft heading:
   `create {"path": "draft/put", "id": "<draft>", "chunk_kind": "heading", "text": "<section>", "at": {"last": true}}`. Stamp the section's section-style (ADR 0037) when
   the genre has one, and its **word limit** from the call:
   `create {"path": "draft/edit", "id": "dc<heading>", "word_target": {"min": "<min>", "max": "<max>"}}`.
3. **Write the prose.** Add paragraphs under each heading:
   `create {"path": "draft/put", "id": "<draft>", "chunk_kind": "paragraph", "text": "…", "at": {"into": "dc<heading>", "last": true}}`. Cite *evidence* (papers)
   with a finding-hub handle `[fi<id>]` inline (a hub grounded on the
   paper chunk — `precis-citation-help`) — never the cfp, never a bare
   paper chunk, never a bare number.
4. **Check length.** `get {"path": "draft/get", "id": "<draft>", "view": "wordcount"}`
   returns each section's word count, its target, and an over/under/ok
   verdict, plus the whole-draft total. Revise sections flagged `over`
   (trim) or `under` (expand) until every section reads `ok`. Scope to one
   section with `get {"path": "draft/get", "id": "dc<heading>", "view": "wordcount"}`.
5. **Decompose** large sections into child todos, each told to write its
   section **into the same draft** under the relevant `dc<heading>`.

## Word counts

`view='wordcount'` counts **visible prose** — paragraphs and asides —
and excludes headings, equations, figures, tables, code, and glossary
terms. Inline reference markers (`[dc…]`, `[pc…]`, `[surface](§term)`)
are stripped before counting, so a citation-dense paragraph is not
inflated by its handles. A section's count includes its subsections.
Set a target with `create {"path": "draft/edit", "id": "dc<heading>", "word_target": {"min": 200, "max": 400}}`;
clear it with `word_target={}`. The web reader shows the same total and
an amber badge when any section is off target. For character-capped
boxes set `create {"path": "draft/edit", "id": "dc<heading>", "char_target": {"max": 350}}`;
`view='wordcount'` then shows chars and an over/under/ok verdict too
(all characters count, spaces included; see precis-draft-help).

## Call dates

Set the call's dates as typed fields, not tags:
`create {"path": "cfp/edit", "id": "<slug>", "deadline": "2026-11-15", "opens_on": "2026-08-01"}` — ISO `YYYY-MM-DD`, a bad value is refused,
an empty string clears. They show on `get {"path": "cfp/get", "id": "<slug>"}`.

Use `search {"t": "cfp", "page_size": 25}` to see one row per call, with
its handle, title, deadline and status. The listing sorts by deadline
with undated calls last. Status uses the current UTC date. A past
deadline is **closed**. A future opening date is **upcoming**. A call
with a deadline today or later and no future opening date is **open**.
With no valid deadline or future opening date, its status is **unknown**.
These statuses reflect the saved dates. Open a row with `get {"path": "cfp/get", "id": "cf3"}`.

Use `"sort": "opens_on"` or `"sort": "recency"` to change
the browse order. Use `q=` to search passages within calls by relevance.

## Watching a call for changes

Tag a cfp `WATCH:weekly` (any `WATCH:<interval>`) and its source page is
re-fetched weekly (scheduler cadence `cfp_watch`) and whenever
`/whatneedsdoing` runs (`precis maintenance cfp-watch`). The page's
text hash and any dates on deadline/submission/opens lines are compared
with the last snapshot in `meta.cfp_watch`; a change raises an open
`cfp_watch` alert (`search {"t": "alert"}`, subject = the cfp) and keeps
the last 5 changes in `meta.cfp_watch.history`. The first check only
records a baseline. A cfp minted with
`create {"path": "cfp/put", "url": "https://…"}` already has its page;
add `tags=['WATCH:weekly']` to that put to watch it from the start. A
second put of the same URL returns the existing cfp. On an ingested PDF
call, set or change the page with
`create {"path": "cfp/edit", "id": "<slug>", "source_url": "https://…"}` (http or
https); a tagged cfp without one is skipped. At most 25
fetches per run.

## Why a CFP is its own kind (not a paper)

A `cfp` is ingested and read exactly like a `paper` — but it carries
`corpus_role='spec'`, so it stays out of `search {"t": "paper"}` and
cannot be a citation source (the citation verb resolves only
`paper`). That keeps the requirements document from ever being
quoted *as if it were evidence* in your own proposal — a category error
the separate kind makes impossible. See `precis-draft-help` (writing),
`precis-decomposition-help` (section subtasks), and `precis-todo-tree-help`
(projects).
