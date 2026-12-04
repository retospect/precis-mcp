---
id: precis-draft-reference-help
family: drafting
title: precis — the draft kind's quick reference (verbs, views, edit params, move/table/authors grammar)
summary: the lookup tables for the draft paths — chunk addressing (dc<id>, windows), reading a draft (outline, verbatim, ~heading, windows, fisheye), every draft/get view, every draft/edit param family, the move=/table=/authors= grammars and what draft/put creates; the narrative and rulings stay in precis-draft-help
answers:
  - what views does get take on a draft, and what does each return?
  - how do I read a draft — outline, one chunk, a reading-order window, fisheye?
  - which edit param do I use — text, find, move, table, sub, review, authors, title, scaffold?
  - how do I regex-search or bulk-substitute in a draft?
  - what is the move= grammar for reordering or reparenting a draft chunk?
  - how do I edit one cell of a table chunk?
applies-to: draft/get, draft/put, draft/edit, search of draft
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-reference-help — the draft quick reference

Look up what `draft/get`, `draft/put`, `draft/edit` and `search` accept
on drafts, including reading a draft and regex find and bulk substitute. [[precis-draft-help]] covers the authoring workflow.

## Quick reference — verbs, views, edit params

**Addressing.** Every chunk has a stable handle `dc<id>` (e.g. `dc41`) —
globally unique, no draft name needed; the draft *record* is its slug or
`dr<id>`. Never guess/compute a handle — `draft/put`, `search` and `draft/get` return it.
Windows: `dc41-2..3` (signed offsets -2 through 3), `dc41+1`, `dc41^` (parent). No
positional `~N` ordinals (they rot on insert). A window is a read
address only: `view=` (kwd…fisheye+1hop) targets one chunk, so pair it
with a bare `dc<id>`, never a `-B..A` window.

Heading windows stop at the end of that heading’s subtree and omit before-context.
Large windows name the last complete chunk shown and the next range call. If
one chunk cannot fit, increase the named byte budgets and retry the exact call.

**`draft/get` — views**

| call | returns |
|---|---|
| `get {"path": "draft/get", "id": "<slug>"}` / `"view": "outline"` | handle \| §-path \| gist, whole doc |
| `get {"path": "draft/get", "id": "dc<id>"}` | one chunk, verbatim |
| `get {"path": "draft/get", "id": "dc<id>-B..A"}` | signed offsets -B through A in reading order; heading anchors stay inside their subtree |
| `get {"path": "draft/get", "id": "dc<id>", "extent": "fisheye"}` | verbatim center + graduated neighborhood |
| `get {"path": "draft/get", "id": "dc<id>", "extent": "fisheye+1hop"}` | fisheye + cited/cross-ref/note ring |
| `get {"path": "draft/get", "id": "<scope>", "view": "toc"}` | heading skeleton (whole draft, or one heading's subtree) |
| `get {"path": "draft/get", "id": "<scope>", "view": "hygiene"}` | full lists of abbreviation, citation and record gaps, plus house-style counts |
| `get {"path": "draft/get", "id": "<scope>", "view": "backfill"}` | uncited-but-relevant papers, gap-finder |
| `get {"path": "draft/get", "id": "<scope>", "view": "wordcount"}` | per-section word counts vs targets |
| `get {"path": "draft/get", "id": "<slug>", "view": "log"}` | the whole draft's stored event trail |
| `get {"path": "draft/get", "id": "dc<id>", "view": "history"}` | the chunk's edit events, newest first, with prior text (`"page_size": "<N>"`, ≤500) |
| `get {"path": "draft/get", "id": "dc<id>", "view": "proposals"}` | open anchored todos with `meta.proposed_text`, as diffs vs the current text |
| `get {"path": "draft/get", "id": "<slug>", "view": "links"}` | the draft's link graph (cites/cross-refs/notes); `"rel": "touched", "of_kind": "agentlog"` narrows it (a hot draft's unfiltered view runs to hundreds of KB) |
| `get {"path": "draft/get", "id": "<slug>", "view": "raw"}` | the stored record: every column plus the `meta` JSON (a value over 2000 chars elides; `"meta_key": "<key>"` serves it whole) |
| `get {"path": "draft/get", "project": "<todo-id>"}` | reverse lookup: that project's draft |

## Choose edit params

**`draft/edit` — params** (`text=` rewrite is the default; one param family per
call)

| param | does |
|---|---|
| `text=` | whole-chunk rewrite |
| `mode='replace-content'` (+`text=`) | rewrite a block's own content (heading text + direct body), child subsections keep their ids — `id` also takes `'<slug>~<heading>'`; `base_sha=` = the read view's `span-sha:` |
| `find=` (+`text=`) | find-replace within the chunk (implies `mode='find-replace'`) |
| `mode='insert'` + `find=` + `text=` + `where='before'\|'after'` | splice `text` next to the anchor inside the chunk; without `find=` it is refused (it never adds a chunk — use `create {"path": "draft/put", "at": {"before": "dc<id>"}}`) |
| `dry_run=True`/`'full'` | preview a `text=`/`find=` edit, write nothing |
| `move=` | reorder/reparent — grammar below |
| `table=` / `cell=` / `find=`+`text=` / `sub=` | table-chunk cell edits — grammar below |
| `sub=` | regex substitute over a draft/section, dry-run by default, `apply=True` commits |
| `review=` | record a checker's sign-off (`'human'` or a worker name) |
| `authoring=` | `'on'`/`'off'` — let review personas author fixes inline |
| `meta=` | ref-level meta patch — `{'draft_refresh': {'enabled': false}}` toggles the section-refresh scanner opt-in (merges; `None` clears the subdict); `pronunciation` is the audio lexicon ([[precis-audio-help]]) |
| `authors=` | replace the byline — grammar below |
| `title=` | rename (both `refs.title` and the heading, atomically) |
| `scaffold=` | append a document class's section skeleton |
| `word_target=` | a heading's word budget `{'min':…,'max':…}`; `{}` clears |
| `char_target=` | same shape, counted in characters (spaces included) |
| `style=` | stamp a heading with a section-style skill |
| `not_abbrev=` | silence the undefined-abbreviation hint + inline-pair detection for given tokens |
| `is_abbrev=` | inverse of `not_abbrev=` — take tokens off the ignore list (absent ones are a noted no-op) |
| `origin=` / `permission=` | a figure's provenance + clearance paper-trail |

Structural ops (`move`/`table`/`authors`) have no diff and reject
`dry_run`; `sub=` previews by default and commits on `apply=True`.

## Quick reference — move/table/authors grammar, put

**`move=` grammar**

| form | effect |
|---|---|
| `{'before'\|'after': 'dc<id>'}` | place next to the anchor, under its parent (reparents if the anchor is elsewhere) |
| `{'into': 'dc<id>'}` | append into a section; `'first': True` prepends, `'last': True` appends explicitly |
| `{}`, `{'first': True}` or `{'last': True}` | end / start of the root level |

```python
create {"path": "draft/edit", "id": "dc16", "move": {"before": "dc15"}}  # reorder among siblings
create {"path": "draft/edit", "id": "dc17", "move": {"after": "dc18"}}  # move into dc18's section
create {"path": "draft/edit", "id": "dc19", "move": {"into": "dc20"}}  # to a section's end
```

`before` and `after` don't combine with each other or with
`into`/`first`/`last`, and `first` with `last` — contradictory forms are
refused. Any other key (`parent`, typos) is refused naming the valid
forms, never silently dropped (gr572842).

Moving a heading carries its whole subtree; no text changes, nothing
re-embeds.

**Table-chunk edit grammar** (`chunk_kind='table'`; plain `text=` is
rejected on a table chunk)

| call | effect |
|---|---|
| `table={'header':…, 'rows':…}` | whole grid, re-derives markdown |
| `cell='<row-id>.<col-id>'` + `text=` | one cell by stable ids (the `ids:` line under the grid in `draft/get`; a column may also be named) — `text=` carries the new value |
| `cell={'row','col','value'}` | same edit as one argument — `row`/`col` are the id strings, `value` the new content |
| `find=` + `text=` | find-replace across string cells (literal) |
| `sub='s/a/b/'` | regex across cells, commits immediately, no dry-run |
| `caption=` / `regen=` | metadata only, data untouched |

**`authors=` grammar** — a list, each entry `{'name', 'affiliation'?,
'ror'?, 'orcid'?}` (or `{'family','given',…}`, or a bare name string; a
name may carry the ORCID as a trailing bracket, `'Doe, Jane
[0000-0002-1825-0097]'`). Replaces the whole byline (not additive). Exports
render the ORCID as a linked iD mark after the name.

**`draft/put`** creates: a new draft, a chunk (`at=` places it —
`{'first'\|'last': True}`, `{'into': 'dc<id>'}`, `{'before'\|'after':
'dc<id>'}`), or a fork — see `precis-draft-help` *Create a draft*.
`{'after': 'dc<id>'}` queues behind the anchor: inserts sharing one
anchor land in call order — the next `after:` goes behind what earlier
`after:`s put there (transitively), never between the anchor and its
queue. `{'into': 'dc<id>'}` appends inside a section; `{'last': True}`
is the same slot at the root level.


## Read the document — outline, verbatim, fisheye

```python
get {"path": "draft/get", "id": "nanotrans"}  # outline: handle | §-path | gist
get {"path": "draft/get", "id": "nanotrans", "q": "amine"}  # passages inside it (find-in-ref)
get {"path": "draft/get", "id": "dc12"}  # one chunk, verbatim source
get {"path": "draft/get", "id": "nanotrans~Methods"}  # ~<heading title> → that heading's dc chunk
get {"path": "draft/get", "id": "dc12-5..3"}  # reading-order window: 5 chunks before → 3 after,
                     # signed offsets from dc12 (not a sibling run)
get {"path": "draft/get", "id": "dc12+1"}  # next sibling under the same parent; dc12^ = enclosing heading
get {"path": "draft/get", "id": "dc12", "extent": "fisheye"}  # verbatim center + reading-order neighbors; "fisheye+1hop" adds what it points at
```

A range anchored on a heading stays inside that heading's subtree,
including nested sections; negative offsets do not add preceding context.
Ranges anchored on other chunk kinds cross headings and clamp at the
document ends. Both endpoints are signed offsets: `dc12+41..80` reads
offsets 41 through 80, while `dc12-41..80` starts 41 chunks before dc12.
Large ranges stop at a whole chunk, name the last chunk shown, and give
an exact `next:` range retaining the original anchor. Follow that handle
to read the remaining window without skipping nested sections. A single
chunk too large for the budget refuses with a retry instruction; no partial
chunk is shown. Plain list-container reads use the same whole-chunk limit
and continuation. Recovery notices and other footers also count toward the
budget; if a single chunk with its footer cannot fit, the read refuses.

A chunk read shows that chunk alone; with children, the footer names the
`dc<N>-0..K` span that reads the whole subtree inline.

Reading order follows `pos`, not insertion time. Read the outline before prose.
For view rungs, reference rings and section eyes, see [[precis-fisheye-help]].

The outline’s **Work in progress** block lists blocked/in-flight todos
from the draft’s project. Inspect with `get {"path": "todo/get", "id": "<id>"}`.
Retry, split, or drop failed work; dropping removes the `child-failed:`
bubble and sets `STATUS:done`.

## See also

- [[precis-draft-help]] — author a living document: create, search, edit, review, audit.
- [[precis-draft-cite-help]] — citations and cross-references in draft prose.
- [[precis-cite-paper-help]] — add a finding cite while keeping chunk prose.
- [[precis-draft-rich-content-help]] — figures, images, and data tables.
- [[precis-draft-export-help]] — LaTeX/PDF/Word/reMarkable export.
- [[precis-edit-help]] — the generic edit verb across kinds.

## Regex find and substitute

**Regex find + substitute** (vi `/pattern` and `:%s/a/b/`) — for a
**literal** pattern (markup, punctuation, a malformed citation), not
meaning: Python regex (`\w`, `\d`, groups, `|`) over chunk text. Audits
house style: stray `**bold**`, em-dashes, double spaces, a bare
`paper:123` cite.

```python
search {"t": "draft", "mode": "regex", "q": "\\*\\*\\w+\\*\\*", "scope": "nanotrans"}  # find **bold**
search {"t": "draft", "mode": "regex", "q": "TODO", "scope": "nanotrans", "flags": "i"}  # case-fold
create {"path": "draft/edit", "id": "nanotrans", "sub": {"find": "\\*\\*(\\w+)\\*\\*", "replace": "\\1"}, "apply": true}  # backreferences: strip bold
```

Find hits show `draft:<slug> dc<id> [kind]` and, per match,
`L<line>:<col>` with the span wrapped `»…«`. `flags='i'` case-folds,
`flags='s'` makes `.` cross newlines; `^`/`$` anchor per line; reads
table/figure text too (read-only). `replace` is a regex template
(`\1`/`\g<name>` resolve); every occurrence in each chunk is replaced —
`s/pat/repl/` string form works too, and `sub=` dry-runs (counts +
before→after sample) unless `apply=True`. Rewritten chunks go through
the normal edit path (re-embed/keywords/gist re-derive, prior text kept
in history); table/figure chunks are skipped in a slug/section-scoped
substitute — point `sub=` at the table's own `dc<id>` to edit its cells
instead.

**Scope** (find and substitute):

| `scope=`/`id=` | covers |
|---|---|
| a draft slug | the whole draft |
| a `dc<id>` heading | that section's subtree |
| a `dc<id>` leaf | just that chunk |
| omitted (find only) | every draft |

Substitute **requires** a scope — no corpus-wide rewrite.
