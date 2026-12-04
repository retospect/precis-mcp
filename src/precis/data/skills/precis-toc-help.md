---
id: precis-toc-help
family: core
title: precis — table of contents for any TOC-capable kind
summary: TOC views — drillable handles for long documents, keyword-labelled ranges, reading entry point
answers:
  - how do I see what's inside a long paper or skill before reading the whole thing?
  - what do the columns in a TOC table mean?
  - I picked a TOC row — how do I drill into it?
applies-to: get {"path": "paper/get", "view": "toc"}, slug~N / slug~A..B / slug/toc
status: active
tags: addressing, verbs
kinds: paper, skill, draft, markdown, tex, plan, python, datasheet, edgar, cfp
---

# precis-toc-help — table of contents for any TOC-capable kind

The TOC is the reading entry point for a document you haven't located
in yet — the whole-document map for anything longer than a snippet.
(Already holding the chunk handle you want? `extent='fisheye'` on it is
the shorter context route — `precis-fisheye-help`.) It returns a table
of drillable handles, each labelled with the keywords that distinguish
its range.

## Ask for the TOC of something
## Open the table of contents
## How do I see what's inside a paper or skill?

```python
get {"path": "paper/get", "id": "pa5", "view": "toc"}  # kwarg form (handle)
get {"path": "paper/get", "id": "pa5/toc"}  # path form, equivalent
get {"path": "skill/get", "id": "precis-overview/toc"}  # same on skills
```

Path form and kwarg form are interchangeable. Pick whichever reads
better. Both work on every TOC-capable kind: `paper`, `skill`, `draft`,
`markdown`, `tex`, `plan`, `python`, `datasheet`, `edgar`, `cfp`.

## What the TOC looks like
## Read a TOC table
## What do the columns mean?

```text
# pa5 TOC — 142 chunks, 8 clusters

{handle	keywords}
pa5~0..14	keyword phrases for this range
pa5~15..29	keyword phrases for the next range
…
```

Each row is a `<handle>~A..B` handle, where `<handle>` is the record's
universal handle (`pa<id>` for a paper). Paste any row handle straight
back as `id=` to read that range — it round-trips verbatim. Keywords
are most-distinctive first — `keywords[0]` is what makes the range
unique, not what the whole document is about.

A short *top-level* TOC (under a page or so of chunks) renders one row
per chunk — its keywords as the label — because there's nothing to
cluster. Drilling is different: see below.

## Drill into a section
## Read a TOC row
## I picked a row — now what?

```python
get {"path": "paper/get", "id": "pa5~15..29"}  # read the range
get {"path": "paper/get", "id": "pa5~15..29", "view": "toc"}  # sub-TOC of the range
get {"path": "paper/get", "id": "pa5~15..29/toc"}  # path form
```

Sub-TOC re-clusters the chosen range into its own sub-groups —
*regardless of how few chunks it holds*, unlike the top-level TOC
which only clusters a long body. Each sub-group is itself a
`~A..B` handle you can drill again, so recursing walks a hierarchy
(papers have no heading tree; the hierarchy *is* this recursive
keyword clustering). It stops sub-grouping only when a range is small
enough to be a leaf — then it shows those chunks directly. So you never
hit a wall of undrillable one-row-per-chunk singletons on the way down.

## A drilled-in range exceeds the result budget

A wide `~A..B` range can exceed the transport cap. It then returns
the leading chunks that fit plus a `rest: <handle>~a..b` line naming
the exact remaining range to ask for next.

## Browse the skill catalogue — id='toc'

`get {"path": "skill/get", "id": "toc"}` lists every skill grouped by purpose.
Each row's `open` column in the **Categories** menu gives the argument
as an assignment, such as `"category": "drafting"`. Copy
that assignment into the call to open only that group's table.

```python
get {"path": "skill/get", "id": "toc", "category": "drafting"}  # one group only
```

Case-insensitive substring, unique match required — the error names
the real category list. `"tag": "<t>"` / `"kinds": "<k>"`
/`"family": "<f>"` filter the whole listing instead;
`"by": "family"` regroups it. `search {"t": "skill", "q": "<q>"}` is
the fuzzy alternative when no category name fits.

## See also

- [[precis-paper-help]] — paper-specific TOC + drill-in
- [[precis-overview]] — address grammar (slug~N, /toc)
- [[precis-search-help]] — search returns pc<id> chunk handles
- [[precis-toon]] — the table wire format + oversize-result recovery
