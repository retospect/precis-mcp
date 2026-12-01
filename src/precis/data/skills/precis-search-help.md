---
id: precis-search-help
family: core
title: precis — the search verb (bounded results, filters)
summary: hybrid lexical and semantic search — top-N results, tag filters, scope, exclude, cross-kind fan-out
answers:
  - how do I search for exact text instead of a fuzzy match?
  - how do I filter search results by tag?
  - how do I search inside just one ref instead of the whole corpus?
  - how do I run a broad, high-recall search across many papers?
  - how do I refine a search that returns too many results?
  - why doesn't my query find a claim I know exists?
  - do I have to type kΩ / µ / Å, or will ASCII work?
  - how do I exclude everything a draft already cites from a search?
  - how do I search for sources a draft hasn't cited yet?
  - how do I run several independent memory searches in one call?
applies-to: search (every kind that supports it)
status: active
tags: orientation, verbs, troubleshooting
---

# precis-search-help — search across kinds

Kind-specific options go inside args={...}; an unknown key fails the call, returning the kind's accepted args= keys.

Hybrid lexical + semantic search. Returns ranked handles (`pc<chunk_id>`,
e.g. `pc40`) you paste straight into `get(id=…)` to drill in — the handle's
prefix infers the kind. Order is the relevance signal — a fused
result has no honest numeric score to sort by. `kind='conv'` is the one exception: it's lexical-only (no
semantic leg yet), so its hits carry a real `(score=0.1234)` — a raw
lexical rank, comparable within one response only.

## What does each column in a result row mean?
## Read a cross-kind or list-view row

Cross-kind pages and per-kind list views render one table row per ref:

| Column | Meaning |
|---|---|
| `id` | The universal handle (`fi176423`) — paste into `get(id=…)`; the prefix infers the kind. Hits with no handle fall back to `kind:slug`. |
| `summary` | The ref's first line (else first sentence within budget; a hard cut shows `…`). Prefixes can ride here: `⚠ …` retraction notices (below) and `◆ …` claim-hub postures (below). |
| `remaining_words` | Words of body past the summary — how much more the ref holds: a dive signal, not a quota. Small ≈ the summary is nearly the whole ref; large ≈ `get(id=…)` has much more. |
| `links` | Cross-kind: total typed links plus the salient relation — `4 · part-of` outbound, `17 · <-part-of` inbound (that many refs are part of this one), `4 · cited` = four refs cite it. Per-kind list views show the bare count. |
| `tags` | Only when some row on the page carries tags. Per-kind list views also add `status` (the `STATUS:` value) and `age` (whole days since last update). |

The paper default view is its own shape — one row per paper: best-chunk
handle, `+N` other hits, keywords (below). Claim-hub postures: `◆ 4✓
unopposed` (verified support, no live objection) / `◆ refuted` (all
judged edges negative) / `◆ disputed` (a live objection is on file) /
`◆ unverified` (nothing judged yet); a composite hub shows
`◆ atoms 2/3✓ unopposed`.

## What knobs does search have?
## Quick reference for search arguments
## How do I call search?

```python
search(q="photocatalysis")  # fan out across all kinds
search(kind="paper", q="photocatalysis")  # one kind
search(kind="paper,patent", q="photocatalysis")  # several kinds
search(kind="paper", q="X", page_size=20)  # bounded top-N results
search(kind="paper", q="X", tags=["topic:noxrr"])  # tag-filter
search(kind="paper", q="X", scope="pa1")  # search inside one ref, by handle
search(kind="paper", q="X", args={"exclude": ["pa1", "pa2"]})  # skip refs by handle
search(kind="paper", q="X", args={"uncited": "dr173020"})  # skip what that draft already cites
search(kind="patent", q="X", args={"reach": "remote"})  # patent/edgar-only knob
search(kind="paper", q="1.523 eV", mode="lexical")  # exact string, no embedding
search(kind="paper", q="X", args={"unique_per": "chunk"})  # one row per chunk hit
search(
    kind="paper",
    q="X",
    page_size=30,
    queries=["rephrase 1", "rephrase 2"],
    answers=["a passage an ideal source would contain"],
)  # broad / high-recall (see below)
```

A few more args, in brief: `args={'title': …}`/`args={'author': …}` run a
byline-record lookup (`precis-paper-help`). `args={'folder': …}` restricts
hits to one folder's live subtree — id, `folder:N`, `fo<N>` handle, or
name — and forces the cross-kind fan-out (`precis-folder-help`).
`under=` picks the tree by target: a taxon (`tn42`, `technique/afm`, or a
list) selects its `instance-of` members (next section); any other handle
(`args={'under': 'me5'}`) restricts hits to that ref's `part-of` subtree
(`'depth': 1` keeps direct members only). Combines with `q=`/`tags=`;
without `q=` memory hits list newest-first. Todo and taxon keep their
own `under=` meanings (todo subtree, concept descendants).
For a creation-time window on the default queryless memory listing, use
`search(kind='memory', tags=['project:x'], args={'since': '2026-11-17',
'until': '2026-11-18'})`. The lower bound is inclusive and the upper bound
is exclusive. Either bound may be omitted. Bounds accept ISO dates,
timestamps, or relative spans such as `'7d'`.
`angle=`/`like=`/`n=` run the diverse-cone salience spray seeded from a ref
handle or `q=` — `search(args={'angle': 0.5, 'like': 'quest:164903',
'n': 8})`. They are **verb-level params**, not a kind's `args=` keys —
nested in `args={…}` they hoist back out (a bare `args={'n': 5}` with no
spray trigger is still refused). Omit `kind=` for
the default target set (paper+memory+draft); a comma-list
(`'memory,draft'`) or single kind aims the spray. `view='dreamable'` /
`'chase-queue'` swap in a shape that ignores `q=` — a salience pick, or
the DOI-only fetch queue. `view='stubs'` lists the acquisition backlog:
`q=` narrows it by stub metadata (title/cite_key/identifier — stubs
have no body to rank), `args={'since'}`/`args={'until'}` bound the
request date, and `args={'uncited'/'cited'/'hubbed'}` apply
(`precis-stubs-help`). `view='count'` on a
numeric-ref kind returns the filtered total plus `group_by` facet counts
instead of hits (below). `status=` is shorthand for
`tags=['STATUS:<value>']` on kinds with that axis (per-kind defaults
below).

## Paper search returns one row per paper
## Drill into a paper's individual hits

`search(kind='paper', q=…)` defaults to `unique_per='paper'`: each row is
one paper — the best hit's `pc<chunk_id>` handle (paste into `get`), a
`more` column counting that paper's *other* hits in the retrieved pool
(`+3` = three further matching chunks), the paper's identity (`paper` =
`pa<id>` + cite key, `year`, `title` clipped span-safe at 70 chars),
and the best chunk's keywords. The headline can show both totals:
`# 12 of 87 papers for 'q' (240 chunk hits)`. The totals count lexical
matches and are lower bounds when the semantic leg also matched.
When the lexical count exceeds 5,000 matching chunks, the headline
shows only the returned paper count. Use the continuation hint to page.

`unique_per='chunk'` is the drill shape — one row per matching chunk —
and is implied by the doors that already ask for it: `scope='pa…'`
(search inside one paper) and `mode='verbatim'`. `per_paper=N` caps hits
per paper *there*; with paper rows it's redundant and `per_paper>1`
errors — the collapse already shows one row each.
Page size follows the shape: default 25 rows in paper mode, 20 in chunk
mode, capped by `page_size=` (max 100).

Refine before you widen. When the counter says `87 papers`, a bigger
`page_size=` is usually the wrong next call — tighten `q=` with a term
from a `more`-heavy row's keywords, `scope=` into the promising paper
(that flips to chunk rows inside it), or add `queries=`/`answers=` to
move the gold to the top instead of reading the tail. Widen when you
want the *breadth* — a survey sweep — not when you want the one right
hit. A question about one known paper takes `scope=<paper handle>`, which
searches only that paper's chunks.

## Ranking mode — hybrid (default), lexical, semantic, or verbatim

By default `search` is **hybrid**: a lexical pass fused with a semantic
pass into one ranked list — the right default for "find me things about
X". Hybrid isn't uniform: `citation`, `tag`, `calc`, `python`, `md`
don't join the merge;
`patent`/`edgar` are lexical-only whatever `mode=` says; `tags=` is
honoured per-handler (a runtime backstop covers the common cases).
Pin it with `mode=` when you know better:

| `mode` | What it does | Reach for it when |
|---|---|---|
| `'hybrid'` *(default)* | Lexical + semantic, fused into one order. | General recall — concepts *and* keywords. |
| `'lexical'` | Full-text match only; no embedding. | You know the **exact string** — an identifier, acronym, surname, code token, a numeric like `1.523 eV`, or an exact phrase. Embeddings blur these; lexical is precise and deterministic. Also the honest tool when the embedder is down (hybrid silently degrades to this anyway). |
| `'semantic'` | Embedding-similarity match only. | Pure conceptual / paraphrase recall where the wording won't match but the meaning does. No embedder wired → degrades to lexical; an embedding error in single-kind search triggers one hybrid retry. The response reports embedding recovery or labels the lexical-only fallback `semantic leg skipped`. Retry the semantic call for vector coverage before concluding a match is absent. A capacity failure can supply a retry window. |
| `'verbatim'` | Matches chunks containing **all** query words as extracted keywords, or the whole query as a contiguous, case-insensitive substring. The phrase check scans an explicit ref scope or the `memory` corpus directly. Otherwise it checks the newest 1,000 live TSV (full-text index) candidates. Embedder-independent, newest chunk first. | Find exact phrases that keyword extraction may have missed. Keyword matches can contain the terms apart. Use `literal` to confirm the phrase itself. Empty query returns nothing. |
| `'literal'` | Exact substring match over the chunk text itself (case-insensitive; `%`/`_` are data, not wildcards). Newest chunk first. | The "is this exact string still anywhere" hunt — a filename like `./src/app/config.py`, a flag spelling, a sha, a quoted phrase. `get(id=N, q='…')` is the same literal check scoped to one node. |

`kind='skill'` refuses `mode='literal'`. Use `mode='verbatim'` there
for a substring match.

```python
search(kind="paper", q="MoS2 monolayer", mode="lexical")  # exact term recall
search(q="ways to stop catalyst poisoning", mode="semantic")  # paraphrase recall
search(
    kind="paper", q="perovskite stability", mode="verbatim"
)  # both extracted keywords, or the contiguous phrase in the candidate pool
```

The unscoped verbatim phrase cap applies before kind and other result filters.
Keyword matches are outside the cap. A miss does not establish corpus absence:
full-text analysis can omit the phrase, and newer candidates can crowd out
older matches. Use `mode='literal'` for a substring check without the TSV
prefilter, or scope verbatim to a known paper.

`search(kind="skill", ...)` also takes `args={"family": "se"}` (subject family =
the skill id's name-prefix stem unless its frontmatter says otherwise) and
`args={"tag": "workflow"}`; both narrow the menu and combine. `tags=["…"]` is the
plural spelling — `search(kind="skill", tags=["governs:factory"])` lists the
steering set (same slice as `args={"tag": "governs:factory"}` and
`get(kind="skill", id="toc", args={"tag": "governs:factory"})`). Memory search
takes `args={"under": "me<hub>"}` to stay inside one hub's subtree.

`mode=` works on a single kind and across the cross-kind fan-out.
Scores are never comparable *across* modes — within one result list,
more-relevant is always first. There is no `mode='regex'` on this verb
(only `kind='draft'` has it — `precis-draft-help`); for a literal or
pattern hunt elsewhere use `'literal'` (exact substring) or `'lexical'`
(stemmed full-text).

## Find an exact hub cite in a draft

Scoped `mode='verbatim'` matches substrings: `fi34984` also finds
`fi349841`. Include the citation brackets to find the exact hub cite:

```python
search(kind='draft', scope='norr-her-survey', q='[fi34984]', mode='verbatim')
```

## The corpus stores one spelling per quantity

ASCII queries are auto-canonicalized — `40 kOhm` finds a claim written
`40 kΩ`, so you don't have to type µ/Å/± by hand. Full canon rules:
`precis-notation-canon`.

## Broad retrieval — when the gold hides behind the wording
## Find more, better, more-diverse chunks for one question
## High-recall paper search (multi-query + HyDE)

A single phrasing is fragile — the best chunk often loses just because
it words the idea differently than you did. Hand `search` **several
angles at once** and let it fuse them; a chunk that surfaces across
phrasings rises to the top.

Paper search fuses two top-level params with `q` into one ranked list:

- `queries=[…]` — **rephrasings of the question** (synonyms, broader /
  narrower framings, sub-questions hiding inside it). Up to 8. On its
  own (no `q=`) the first phrasing becomes the query leg — `queries=`
  alone is a valid broad search on the single-paper call
  (`kind='paper'` or `'pa'`; an omitted `kind=` doesn't count); any
  other kind set — mixed kinds, a wildcard — still wants `q=` or
  `tags=`. A `'*'` entry folds to no-query and carries no leg; an
  all-`'*'` list is refused.
- `answers=[…]` — **hypothetical answer passages** (HyDE): 1–3 short
  paragraphs written the way you'd expect an *ideal source chunk* to
  read. Often the single biggest lever for technical queries — the
  fake answer lives in "chunk space", not "question space". Up to 8.
  An `answers=`-only call is refused — a passage is not a question.

```python
search(
    kind="paper",
    q="does single-atom Cu help nitrate-to-ammonia selectivity?",
    page_size=30,  # widen the net so the fused set surfaces
    queries=[
        "single-atom copper catalyst NO3RR selectivity",
        "Cu coordination environment ammonia faradaic efficiency",
        "isolated Cu sites suppress hydrogen evolution nitrate",
    ],
    answers=[
        "Isolating Cu as single atoms on an N-doped carbon support "
        "raises NH3 faradaic efficiency to ~90% by weakening *NO "
        "binding and suppressing the competing hydrogen-evolution "
        "reaction, shifting selectivity toward ammonia.",
    ],
)
```

Then verify before trusting a hit: read the full chunk
(`get(id='pc…')`); cite only after confirming context, never off
the keyword row.

## Combine broad retrieval with search modes and filters

- Research / triage questions, not exact-string lookups (`mode='lexical'`
  for those).
- 3–5 `queries` + 1–2 `answers` is plenty; more legs ≠ better.
- `args={'per_paper': N}` is the chunk-view's breadth cap — the default
  paper view already collapses to one row per paper, so it only applies
  alongside `unique_per='chunk'`.
- Honors `mode=`, `tags=`, `scope=`, `args={'exclude': …}`, and year filters like
  any search (a `'lexical'` broad search fuses only the text legs).
- `queries=`/`answers=`/`exclude=`/`page=` also compose with the
  source-search primitive — `sort=`/`queries=`/`answers=` top-level,
  `since=`/`until=`/`exclude=`/`page=` inside `args=` (gr608576): a dated
  search keeps the broad legs and exclusion filter, and
  `args={'page': 2}` walks the fused per-ref list — repeat the same
  knobs on every page.
- The bare-`queries=` promotion only applies where the search fuses
  legs in `hybrid`, `lexical`, or `semantic` mode. This includes ranked
  paper search with a taxon `under=` filter, keyword navigation, and
  dated source search. For `folder=`, supply `q=` or `tags=` without
  `queries=`. For diagnostics (`view='status'` or `'ingest'`) and fixed
  listings (`'stubs'`, `'count'`, `'chase-queue'`, or `'dreamable'`),
  drop `queries=`. Supply `q=` for a `good=True` campaign. For
  `mode='literal'` or `'verbatim'`, supply the single query as `q=`.
- **Refine rather than continuing** — when the set exceeds one page, use
  `search(kind='paper', q='…', view='toc')` for keyword navigation. Or
  re-issue more specifically (distinctive term, `scope=`, `exclude`) or
  less specifically (drop a term, widen `queries=`).
- The headline shows a returned count with no "of K" total — there's
  no honest lexical total for a fused set.

## args={'good': True} — deep search (async campaign)
## Hand the hit-judging to a background campaign

When even the fused list is too much to read yourself, hand the
judging off: `search(kind='paper', q='…', args={'good': True})` doesn't return
hits — it queues a background *campaign* that runs the broad fusion,
fans the candidate pool out to cheap LLM triage children, and merges
their keep/relevance verdicts into one ranked list:

```python
search(
    kind="paper",
    q="oxygen evolution overpotential on NiFe",
    queries=["NiFe oxyhydroxide OER overpotential"],  # optional seeds
    args={"good": True},
)
# → deep search queued: job=8123 status=queued
#   poll: get(kind='job', id=8123)
```

Poll `get(kind='job', id=8123)` until `STATUS:succeeded` — the merged
verdict lands in the job summary and `meta.result` (`{want, chunks:
[{handle, paper, relevance, why, best_quote}], considered, kept,
children, partial, …}`). Then read the winners via their handles.

- **Reuse:** an identical `q`/`queries`/`answers` re-submit attaches to
  the in-flight campaign instead of duplicating it.
- **Bounds:** a few campaigns run concurrently (default cap 3); over
  the cap you get a BadInput — retry later or poll a running one.
- **When:** a big question you'd otherwise triage across 50+ raw hits.
  For interactive lookups, plain broad search is faster; for an
  identifier, `mode='lexical'`.

## Search the whole corpus
## Find something but I don't know which kind
## Cross-kind search — let the runtime pick
## Papers and claim hubs together — kind='source'

```python
search(q="Z-scheme photocatalysis")  # all kinds
search(kind="*", q="topic:x")  # explicit wildcard
search(kind="paper,patent", q="Z-scheme")  # subset via comma-list
search(kind="source", q="Z-scheme photocatalysis")  # papers + live claim hubs only
```

When `kind=` is omitted (or `'*'` / `'all'` / `'any'` / `''`), search
fans out across every kind whose handler supports it. Each hit is
tagged with its source kind. Streams merge by rank, so a strong hit in
`memory` can out-rank a weaker hit in `paper`. This is also where a
settled claim surfaces: a live claim hub rides the same merge, its
summary cell carrying the `◆ …` posture prefix (legend above). A
refuted hub sinks in the ranking, a verified-unopposed one rises
modestly — the chase-tree finding underneath a hub never appears on
its own, only the hub itself.

The fan-out runs in two tiers: `finding`, `memory`, `todo`, `gripe`,
`quest` and `paper` are priority kinds with a 5 s window and reserved
workers. Other wildcard kinds can wait for a slot until the 12 s call
deadline. Once admitted, each attempt gets up to 2 s within the time
remaining. Both tiers share a per-database-pool admission limit.
Skill search needs no slot. Per-kind counts cover completed searches. Omissions are
never silent — the result header names each one: `dropped at deadline,
omitted from this merge:` a kind that missed its budget, `⚠ errored,
omitted from this merge:` a kind that failed, `semantic leg skipped for
…` a kind that answered lexical-only. Search the named kind explicitly
for the set its line says you missed.

`kind='source'` is a fixed two-kind fan-out — `paper` plus live claim
hubs, nothing else — the same merge and the same posture prefix as the
unscoped wildcard above, just narrowed to "is there a settled claim
about this, or only raw passages?" `uncited`/`cited` (in `args=`) compose with it
exactly as with any other cross-kind call; `hubbed` does not — it's a
paper-ref-only restriction, so it still needs `kind='paper'` on its own.

## Search only what is classified under a taxon node
## Find all findings about X under the AFM node

`under=<taxon>` restricts any kind to refs that carry an `instance-of` link
into that node or any node beneath it (the node itself counts).

```python
search(kind="finding", q="tip radius", args={"under": "technique/afm"})       # ranked
search(kind="paper", args={"under": "tn12"})                                   # newest first
search(kind="finding", q="tip", args={"under": ["technique/afm", "method/dft"]})  # intersection
search(kind="finding", args={"under": "tn12", "axis": "object", "depth": 2})   # shape the walk
```

With `q=` the kind's normal ranking runs inside that set; without it the set is
listed newest first with its total. A list intersects. `axis=`/`depth=` limit
which `specialises` edges below the node are walked (as in
`search(kind='taxon', under=)`) and need `under=`. A non-taxon handle walks
the `part-of` tree instead (above); `axis=` is refused there, and a list
entry that is not a taxon is refused naming what it is.
`search(kind='taxon', under=)` keeps its own meaning: the concept
descendants, one node only.

## Find a term by its abbreviation or alias
## My query uses TOF but the text says turnover frequency

```python
search(kind="memory", q="TOF", args={"canon": True})
search(kind="memory", q="PEMFC durability", args={"canon": True})  # 4+ chars inside a longer q
```

`canon=True` (off by default) looks each query word and adjacent word pair up
as a taxon name, slug or alias, and as a `same-as`/`short-for` alias row that
points at a taxon. A **unique** taxon hit ORs the node's name and aliases into
the lexical leg (the other query words stay ANDed in every branch) and gives
refs classified under the node, or beneath it, a small rank bonus — a nudge,
never a filter. The result starts with the rewrite: `canon: TOF → tn12
turnover frequency`. Two taxa for one word is ambiguous: nothing expands and
the line says so. Skipped: words inside `"quoted phrases"`, `-negated` words,
and words under 4 characters unless they are the whole query. The semantic leg
sees your original `q`. `mode='lexical'`/`'verbatim'`/`'literal'` refuse
`canon=True` (they match your typed words exactly).

## Refine a broad result set
## What if there are more hits than I see?

```python
search(kind="paper", q="photocatalysis water splitting", page_size=20)
```

`page_size=` is the result-size spelling (default 10; on paper
kind 25 for the one-row-per-paper view and 20 for chunk rows, max 100) — *not* a quality cutoff
despite the name. Search returns a bounded top-N set, not continuation
pages. When a paper result set exceeds one page, navigate its keyword TOC:
`search(kind='paper', q='photocatalysis water splitting', view='toc')`.
The TOC clusters matched chunks in the retrieved pool; facet counts overlap.
Follow its stateless `args={'kw': 'keyword'}` calls; a list of keywords
combines with AND, and `(none)` selects unlabelled papers. A drill over a
page returns smaller facets; a short set returns paper rows. If no shrinking
facet exists, refine the query. Keyword navigation refuses under `no-kwd`.
Alternatively re-issue more specifically (add a distinctive term, `scope=`,
`exclude`) or less specifically (drop a term, widen `queries=`).
A page over 24 kB returns the top rows that fit plus a
`N more matches not shown` line — narrow `q` or lower `page_size`. Add
distinctive terms, narrow `scope=`, or use
`args={'exclude': …}` to remove known-irrelevant refs. `k=`/`limit=`
still read as `page_size=` on an `interpreted:` line; `offset=0` is a
no-op, `offset>0` and `page=` refuse with a canonical next call.

The source search (`sort=` top-level,
`since=`/`until=` inside `args=`):
its pages continue via `args={'page': N}` — a page that fits but has
more hits names `args={'page': 2}` in its Next: block, and a truncated
page's own `next:` call spells the exact resume
(`args={'offset': M}`).

Queryless gripe exports (`view='full'` or `view='body'`) also continue
through the printed `args={'offset': N}` call. See [[precis-gripe-help]].

`skill` searches trim the default menu when one hit clearly outscores the
tail. An explicit `page_size=` shows the full bounded set; `mode='verbatim'`
is never trimmed.

## Rank memory reads and body size (view='reads')

```python
search(kind='memory', view='reads')
search(kind='memory', view='reads', args={'sort': 'score', 'space': 'repo-dev', 'min_reads': 10, 'min_chars': 4000, 'page': 1, 'page_size': 25})
search(kind='memory', view='reads', args={'sort': 'size', 'space': 'untagged'})
```

This inventory includes every live memory across all spaces, untagged memories
included. Rows show handle, title, SPACE tag or `untagged`, `n_agent`, `n_human`,
`first_read_at`, `last_read_at` (UTC), and `body_chars`. Counters are lifetime
totals, not a time window; neither the listing nor its row rendering counts
as a read. Unread rows show zeros and `-` timestamps.

Sort descending by `reads` (agent + human, default), `size` (live body
characters), or `score` (reads × body characters); equal values sort by
ascending ref id. `space` accepts `repo-dev` or `SPACE:repo-dev`, or `untagged`
for no active SPACE tag. Omit it for all spaces; `tags=` also narrows.
`min_chars`/`min_reads` are inclusive nonnegative integers. Unlike ranked
text search, this view paginates: `args={'page': 2, 'page_size': 25}` or the
printed next call. Page numbering starts at 1; page size defaults to 10 and
is at most 100. Omit `q=` (blank and `'*'` also work); text queries,
`mode=`, `scope=`, `status=` and date windows are refused.
Oversized pages refuse with a smaller-page restart call, preserving filters;
one oversized row requires a larger result byte budget.

## Why are some memory hits omitted?
## Weak memory matches leave the default result
## The `weak match(es) omitted` line

`search(kind='memory', ...)` omits a hit that sits well behind the best
candidate on embedding distance *and* that no lexical leg corroborated.
Shown hits print that distance (`(0.21)`) in place of the opaque rank. The
result ends with a count and a targeted alternative:

```text
── N weak match(es) omitted (distance > 0.25, gap cut); refine q= or use view='ids' for the complete top-N handle list ──
```

All-weak results say `no strong match` ahead of the same line. A
partial-term (OR) lexical match counts as corroboration, so a long query is
never judged on distance alone. Numeric body-search renderers show the omission
line; paper, patent and web retain their own single-kind rendering.

`search(kind='memory', view='index')` (the session-start recall shape)
applies the same boundary as a hard cut with no hint. The omission applies to the
default hybrid mode only: `mode='semantic'` and `mode='lexical'` never
omit.

Cross-kind search (`kind='*'` or a kind list) drops weak semantic matches
before the merge, so a kind with no real match contributes nothing — the
per-kind count line is real matches, not `min(k, page_size)`; the weak-hit
omission additionally trims uncorroborated hits on kinds that apply it. The
single-kind `search(kind='paper'|'patent'|'web', ...)` does not omit.

## Filter search results by tag
## Find refs tagged with topic:X
## Combine search with a tag axis

```python
search(kind="paper", q="photocatalysis", tags=["topic:noxrr"])
search(kind="patent", tags=["cpc:B01J27/24", "country:ep"])
search(kind="memory", q="", tags=["pinned"])
```

```python
search(kind="gripe", tags=["STATUS:open"], args={"sort": "prio"})
```

AND semantics — `tags=['A', 'B']` matches refs carrying *both* tags.
Closed-vocab axes (`STATUS:`, `PRIO:`, `SRC:`, `CACHE:`) are kind-gated;
open tags (`topic:`, `project:`, `pinned`, ...) are universal. See
`precis-tags` for the axis matrix.

On todo, gripe and quest, a `PRIO:<value>` write sets the `prio` column.
A positive `PRIO:<value>` tag filter matches nothing. A negated priority
tag filter excludes nothing by priority. Use
`args={'sort': 'prio'}` to put the hottest items first (lower values are
hotter) — queryless on all three, or filtered by `q=` on todo and gripe
(matches must lexically match `q`, then order by prio with score breaking
ties). The `q=` form is lexical-only: any `mode=` but `'lexical'` is
refused — pass `mode='lexical'` (omitting it also works), or drop
`sort=` for relevance ranking. `quest`'s `sort=` stays queryless.

Prefix an entry with `!` to **exclude** refs carrying that tag —
`tags=['!card:experiment']` drops every ref tagged `card:experiment`.
Negations compose with the positive entries and `q=`: positives AND,
negations subtract (`tags=['topic:x', '!STATUS:done']` = `topic:x` refs
that aren't done). A bare `'!'` is refused with a next step.

### Enumerating a tag ≠ searching within it — a counting trap

`tags=` alone is a **bounded recency listing**: `search(kind='gripe',
tags=['STATUS:open'])` returns the top N untriaged gripes ("N of K"
header). Add a `q=` and it becomes a **ranked filter**: a ref must *also*
lexically match `q` to appear, so the result is often far fewer. The mode
switch is real and easy to miss.

A gripe listing that overflows its page also prints a `clusters:` line —
the `cluster:` groups of the *whole* filtered set with counts (biggest
first, until ~90% is covered or 20 groups; the rest fold into
`… +N groups (M)`), plus a pasteable `narrow: tags=[…, 'cluster:<name>']`
call. Other tag axes:
`view='count'` with `args={'group_by': 'tag:<axis>'}`.

Use the **no-`q`** form for counting / inventory / "is the backlog clear?"
questions. Reach for `q=` only when you mean "the tagged refs that mention
X". Numeric-ref kinds flag a `q=`-induced drop in the header (`⚠ N of M …
entries tagged […] also match q`) — but that only helps if you read it;
prefer no-`q` when you want the whole set. When chunk search retries with any
word (3+ words, or 2+ within a ref) and any title leg also has no strict
matches, the header marks `q ran as ANY` and suggests a shorter query or a
quoted phrase.
Unscoped `kind='memory'` search never retries with any word on the rendered
views: it returns the strict result plus "No lexical match contains all query
words. Try 1–2 distinctive words or quote a shorter phrase." Retry with a
shorter query. The machine recall paths (`view='index'`, the cross-kind
stream) keep the any-word retry — no human reads the hint there, and a
paraphrase must still recall.

Some kinds fold a **default status** into this: `gripe` defaults to
`status='open'` (live — every non-terminal STATUS; `tags=['STATUS:open']`
pins the literal set) and `finding` to `STATUS:established` when you pass
no `status=`/`STATUS:` tag. Pass `status='*'` to opt out. The default is
named in the response header, never silent. `status='!wontfix'` *excludes*
a status, untagged refs included; a list of negations (`'!done|!wontfix'`)
unions them. A positive list still refuses — `status=` takes one value;
exclusion is the multi-value form.

## Count and facet a filtered search (view='count')
## How many X are there? Group jobs/gripes/todos by status or tag

On numeric-ref kinds (job, gripe, todo, memory, quest, …) `view='count'`
returns the **total** matching the same filters — no hit rows — and
`args={'group_by': ...}` adds facet counts:

```python
search(kind="gripe", view="count")                    # how many open gripes
search(kind="gripe", view="count", status="*")        # every gripe
search(kind="job", view="count", args={"group_by": "meta.job_type,state"})
search(kind="gripe", view="count", args={"group_by": "tag:area"})
search(kind="job", view="count", args={"link": "gripe:472990"})
```

`group_by` terms: `state` (the `STATUS:` axis), `meta.<key>` (a
meta scalar like `meta.job_type`), `tag:<axis>` (closed axis
when uppercase — `tag:STATUS` — else the open `prefix:*` tag family),
`fulltext` (the ref's body state — `full-text` / `thin-text` /
`card-only` / `stub`; `thin-text` = ≤12 body chunks with a
`no_oa_version` newest fetcher verdict, an abstract or skeleton;
paper's count also trails a `passages:` line of live body chunks),
`touched` (last-touched recency buckets — `<=7d` / `<=30d` / `>30d`).
Comma-separate up to 3 for a cross facet (`a | b` rows). Refs missing
a tag facet land in `(untagged)`; other missing facet values land in
`(none)`. The totals are exact counts over the same
filter as the listing, so they match the "N of K" page headers;
`args={'folder'}` and `args={'under'}` fold in as ref-set filters, and
`args={'since'}`/`args={'until'}` bound on
creation date — an ISO bound or a span (`'30m'`, `'2h'`, `'3d'`,
`'1w'`, "now minus that long"). `since=` is inclusive and `until=` is
exclusive. `kind='job'` counts also tail a
bounded "error heads" section — the top normalized first-line errors per
failing job_type — so "what's failing, and how" is one call. One kind
per call — no cross-kind or `sort=` on this shape.

`args={'job_type': '<type>'}` filters listing and count alike — the
"how many `graph_garden` jobs failed" question is `view='count'` +
`group_by='state'`; listing knobs still narrow (`precis-job-help`).

## How fast is the backlog burning down? (view='flow')
## Opened vs closed per day — the burn-down and lane-health read

`view='count'` buckets by creation date — it answers "how many
jobs minted today", never "how many closed today". `view='flow'`
reads each `STATUS:` tag's *set-time* instead: per-bucket opens,
closes and net, plus median/p90 open-to-close time and a live
`open now` count — the pipeline questions:

```python
search(kind="gripe", view="flow")                     # last 7d by day (default window)
search(kind="gripe", view="flow", since="2026-11-01") # explicit window; until= exclusive
search(kind="job", view="flow",
       args={"job_type": "run_slice", "bucket": "hour"})
```

`args={'bucket': 'hour'|'day'|'week'|'month'}` picks the grain
(default `day`); `args={'closed': 'done,wontfix'}` (or a list)
overrides the per-kind terminal set — gripe `done,wontfix`, todo
`done,won't-do,auto-timeout`, job `succeeded,failed,cancelled,
timed-out`, every other kind falls back to `done,wontfix,won't-do`.
`since=`/`until=` take an ISO bound or a span (`'7d'`, `'30m'`;
`kind='job'` also a bare `'24'` = hours) and bound the *event* clock — a ref opened before
the window but closed inside it lands on the closed side, the
burn-down semantic you want. `tags=`/`status=`/`args={'job_type'}`/
`under=`/`folder=` filter the cohort on both sides. A close is the
set-time of a live ref's *latest* terminal STATUS — a
reopened-then-reclosed ref counts its newest close only.

## What keys/tags does a kind actually carry? (view='meta' / 'tags')
## Inventory a kind's meta fields or tag values

Before writing `meta.foo = X` filters or guessing a tag axis, ask what
is really in use:

```python
search(kind="job", view="meta")                    # meta keys, types, counts, examples
search(kind="job", view="meta", args={"key": "params"})   # drill one object level
search(kind="gripe", view="tags")                  # per axis/value ref counts
search(kind="gripe", view="tags", status="open")   # counts over live only
```

`view='plan'` answers "which route/index *would* this search take?" without
running it — mode, embedder, the vector index and *why*, the lexical leg,
the caps. Use it to tell a slow search (global fallback) from a wrong one:

```python
search(kind="memory", q="deploy", view="plan")   # one kind
search(view="plan")                              # every fanned-out kind
```

`view='meta'` is read-only and cached ~15min (shape changes slowly);
`view='tags'` groups live tags by namespace (STATUS / OPEN / FLAG
sections), expired rows excluded. Both are single-kind, like count.

## Search inside a specific paper or ref
## Where does this paper mention X?
## Scope a search to one ref's contents

`scope=<handle-or-slug>` restricts to one ref's blocks — the "where in
this paper does X come up?" read. Implied `unique_per='chunk'` rows
inside it. On `kind='skill'`, `scope='<slug>'` is the same read on one
skill's body (the find-in-ref passages `get(id='<slug>', q=…)` returns,
term-wise fallback included — `precis-get-help`).

## Drop specific refs from results
## Hand-skip known-irrelevant papers
## Search but ignore these refs

```python
search(kind="paper", q="photocatalysis", args={"exclude": ["pa1", "pa2"]})  # handles from output
```

Ref-level — a handle (`pa<id>`), slug, chunk selector, or DOI all resolve to
the underlying ref. A stale/unknown **slug** is silently dropped; a
well-formed but dead **handle** (`pa<id>` naming no live ref) is instead
named in a `⚠ exclude=: …` line in the response — you copy-pasted a
specific id, so a silent drop would hide the mistake. `args={'exclude': …}` is the
skip-list for known-irrelevant refs — there is no paging mechanism to
replace it with; raise `page_size=` or refine `q=` for the tail.

## Best chunks, one per paper, about X, excluding what a draft already cites
## Skip papers a draft (or one section of it) already cites

`exclude` also accepts **containers** in the same list: a whole draft
(`dr…`) or a draft-chunk subtree (`dc…`) — resolved server-side to every
paper cited anywhere within (`[pa…]` direct, `[pc…]` via its owning
paper, `[fi…]` via a claim hub's grounding/supporter papers). You never
walk the draft's cites by hand:

```python
search(kind="paper", q="wang tile guided self assembly",
       args={"exclude": ["dr42995"]})  # the whole draft's cite closure
search(kind="paper", q="wang tile guided self assembly",
       args={"exclude": ["dc48213"]})  # just that section's closure
```

A `dr…`/`dc…` entry that doesn't resolve raises `BadInput` naming it
(unlike a stale bare slug, which is silently dropped — you named this
container explicitly). See `precis-stubs-help` for the twin
external-discovery form, which flags each hit `held:`/`stub:`/`NEW`
against the corpus.

## Find sources a draft hasn't cited yet — query-driven discovery
## uncited= — search for sources you missed, by keyword
## The query-driven twin of view='backfill'

```python
search(kind="paper", q="wang tile guided self assembly", args={"uncited": "dr173020"})
```

`args={'uncited': <draft>}` (a `dr<id>` handle, slug, or bare ref_id) drops every
source that draft already cites — the same closure `exclude=['dr…']`
computes (direct cites, plus a cited claim hub's evidence-**supporters**;
a paper that **contradicts** a cited claim keeps surfacing). The response
names how many refs it excluded:

```
_(uncited=dr173020: 4 already-cited sources excluded)_
```

This is the **query-driven** complement to `get(kind='draft', id=<scope>,
view='backfill')` (`precis-draft-help`): `view='backfill'` programs its own
recall from the draft's own section text; `uncited=` answers a question
*you* phrase. Reach for `view='backfill'` to sweep a whole section for
gaps, `uncited=` when you already have a specific angle.

An unresolvable handle, or one that resolves to a non-draft ref, raises
`BadInput` — `uncited=` never degrades to a no-op filter. Naming a kind
whose search has no exclude-by-ref_id wiring yet (`patent`, `edgar`)
explicitly raises `Unsupported`; the default unscoped fan-out instead
drops it from the merge and says so (`_(uncited=: skipped edgar — …)_`).

## Find sources a draft already cites — restrict instead of exclude
## cited= — the mirror of uncited=

```python
search(kind="paper", q="wang tile guided self assembly", args={"cited": "dr173020"})
```

`cited=<draft>` is the inclusion mirror of `uncited=`: same closure, same
non-draft/unresolvable rejection — but it restricts hits to the closure
instead of dropping it (useful for "what did this draft already lean
on?" or composing with `hubbed=` below). Response:

```
_(cited=dr173020: restricted to 4 already-cited sources)_
```

`cited=`/`uncited=` are mutually exclusive (both → `BadInput`); a
zero-source closure restricts to zero hits, never an unfiltered
fallback.

## Papers that already back a claim hub, or don't
## hubbed=true/false — paper-only

```python
search(kind="paper", q="nitrate reduction catalyst", args={"hubbed": False})
```

`hubbed: True` restricts to papers that are a supporter
(`establishes`/`corroborates` evidence edge) of at least one live claim
hub; `hubbed: False` excludes them — the well-trodden-path guard
(`precis-read-for-question`): once a paper's evidence is already in a
hub, a fresh reading pass wants the *rest* of the corpus. `kind='paper'`
only — any other kind raises `BadInput`. Composes with
`cited=`/`uncited=`/`exclude=` (both restrictions apply). Response:

```
_(hubbed=false: 12 hubbed papers excluded)_
_(hubbed=true: restricted to 12 hubbed papers)_
```

## What does the ⚠ on a paper hit mean?
## Why did a retracted paper rank so low?

A `⚠ RETRACTED` / `⚠ corrected` / `⚠ expression of concern` prefix on a
row means a retraction notice is on file for that paper. Retracted hits are
downranked hard, the softer notices mildly — but **never excluded**: a
retracted paper is often exactly what you were looking for.

No `⚠` means "no notice on file" — usually **"nobody has checked"** rather
than "clean"; checks are demand-driven. Don't read a bare row as an
integrity clearance. To actually check, use `get(kind="provenance",
q="<doi>")` → `precis-provenance-help`.

## What is the `Title match —` line above the table?
## I searched a paper's exact title and the rows look unrelated

Pasting a whole title into `q=` is a weak lexical query: full-text search
strips `attention is all you need` to its stemmed content words, so any
content-dense body that repeats those words outranks the paper's own
short card. Paper search compensates — on page 1 with no
`scope=`/`tags=`/`after=`/`before=`, a near-exact match on
the title is named in a record callout above the table:

```
Title match — the paper record:
  pa2928 [held] — Ashish Vaswani et al. (2017). Attention is All you Need
```

Read that callout for the title match. No table row is promoted: the
table keeps its ranked hits, and title records consume no page slots.
Chunk keywords can therefore look unlike the title query. `held` vs
`want` says whether the PDF is in the corpus. For every title match as a
record, use `search(kind='paper', args={'title': '…'})`.

## Find the right skill for a task
## Which skill explains how to do X?
## Discover a skill by topic

```python
search(kind="skill", args={"queries": [
    "store a new memory", "search memories", "tag a thought",
]})
```

Describe your goals in your own words. Use up to five related phrasings
after deduplication. An optional `q=` counts as the first phrasing.
Each phrasing drops matches below a minimum relevance score before
reciprocal rank fusion. Sections found by several phrasings rise in the
index. Attribution such as `q1,q3` identifies the matching phrasings in
deduplicated order, and each phrasing with a confident eligible match
keeps its top section. If that section exceeds the per-skill cap, the
response provides a direct read link below the table.

The table shows at most three sections per skill and 20 total; an
explicit `page_size=` only tightens that total cap. The fused form has no
page 2 — asking for one is refused with the narrowing door. Open a
section with `get(kind='skill', id='<slug>~N')` or map the rest with
`get(kind='skill', id='<slug>/toc')`. When the index reports more
matches, narrow the phrasings or filter by skill family or tag.

For a single ordinary search, use `q=` alone. Skill hits whose kind or
required tool is unavailable carry `[not configured: <why>]`. Pass
`configured_only=True` in `args` to drop them.

## Find patents not yet in the local store
## Search EPO directly via OPS
## How do I find a patent that isn't ingested yet?

```python
search(kind="patent", q="photocatalysis", args={"reach": "remote"})
```

`args={'reach': …}` is patent/EDGAR-only. `'both'` (default) merges local + remote;
`'local'` skips OPS/SEC; `'remote'` returns only hits *not* already in
the local store. CQL details in `precis-patent-search-help`.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-literature-search-help]] — the end-to-end lit-search procedure across kinds
- [[precis-paper-help]] — paper-specific search shape
- [[precis-patent-search-help]] — CQL + reach= matrix
- [[precis-tags]] — axis vocabulary
- [[precis-relations]] — link vocabulary
- [[precis-toc-help]] — drilling into hits via /toc

## Browse gripes, todos and quests by priority

Without a query or special view, `args={'sort': 'prio'}` lists lower priorities first
(unset priority sorts at 5; on gripes it then orders by size, oldest inside);
`args={'sort': 'recency'}` lists most recently updated first.
Gripes take the wider shared queue vocabulary — `drain` (the default: the machine
dispatch score first, then size s<m<l<unsized, then oldest), `prio` (the human
rungs first — unset reads as normal — then size, then oldest), `oldest`, `newest`,
`size`, `source` (human / agent / watchdog) and `status` — the same names `?sort=`
takes on the /gripes web view.
Status/tag filters and `page_size=` compose with either sort. On todo and
gripe `sort='prio'` also composes with `q=` — the lexical filter, then prio
order — covered under "Combine search with a tag axis" above.

```python
search(kind='gripe', status='open', page_size=20, args={'sort': 'drain'})
search(kind='todo', tags=['waiting-for:reto'], args={'sort': 'recency'})
```

Queryless lifecycle browse (`todo`, `gripe`, `quest`, `alert`) defaults
to live rows and reports the closed (and, for gripes, parked) entries
hidden by your scope — pass
`status='*'` or an explicit lifecycle tag to include history. Dormant
quests stay live, abandoned ones don't; alerts read history via
`alert-state:` (`status='resolved'`).

## Search several memory questions in one call

`batch=[...]` runs 1–8 independent memory searches. Results stay
labelled and ordered; rankings are never fused. Each item requires a unique
nonempty `key` and a nonempty string `q`. Omit the outer `q`.

```python
search(
    kind="memory",
    tags=["SPACE:repo-dev"],
    mode="lexical",
    batch=[
        {"key": "jane", "q": "Jane"},
        {"key": "bill", "q": "Bill", "page_size": 3},
    ],
)
```

An item may also set `scope`, `page_size`, `mode`, `view`, `tags`, `under`,
or `depth`, directly in that object. Other fields, nested `args`, and nested
batches are refused. These fields override shared defaults, except `tags`:
item tags are ANDed with shared tags, preserving the outer SPACE restriction.
Shared fields use the same list. Batch views are the default, `index`, `ids`,
or `count`; special browse/spray forms such as `dreamable`, `stubs`, `rulings`,
`angle` and `n` are refused before searching.
`scope` retains memory search's `title`/`body` meaning. `under` restricts a
claim search to the owner's `part-of` subtree when that structure exists.

Each effective `page_size` defaults to 5 and must be at most 10. All item
shapes are validated before any search runs. Items then run in order with
ordinary search semantics. The response is a JSON envelope with ordered `results` entries:
`{"key": "jane", "q": "Jane", "is_error": false, "body": "..."}`.
`body` contains that individual search's usual result text. A valid batch
envelope succeeds even when an item fails: inspect every `is_error` and
retain the successful items. Malformed envelopes fail the whole call with
a recovery instruction. Unknown shared options are refused before searching.
The complete labelled envelope must fit the response budget. If it is too
large, the call returns `ResultBudgetExceeded` with a smaller-batch recovery;
it never truncates JSON or silently drops labels. Child bodies retain ordinary
single-search response budgeting.
Use `page_size` for a batch: the deprecated `k`/`limit` aliases and `offset`
are refused at the tool boundary because their prose acknowledgments would
corrupt the labelled JSON envelope.

For value updates, search the subject/property ("Bill dog colour") so an
existing conflicting value can surface. Whole-sentence search for only the
proposed value can miss it. Reconciliation: `precis-make-memory`.
