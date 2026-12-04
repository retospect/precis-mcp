---
id: precis-markdown-help
family: files
title: precis — read and edit markdown files
summary: markdown files — chunk grammar, available views, slug stability, line and name selectors
answers:
  - how do I address a markdown file or one chunk inside it?
  - how do I get the table of contents for a markdown file before reading it?
  - how do I rewrite just one paragraph without touching the rest of the file?
  - how do I make a surgical find-replace edit inside one chunk?
applies-to: markdown/get, search t="markdown", markdown/put, markdown/edit, markdown/delete
tags: addressing, verbs
kinds: markdown
status: active
---

# precis-markdown-help — `.md` chunk grammar and recipes

Project prose lives in the memory mesh: find the project hub with `search {"t": "memory", "tags": ["project:<slug>"]}`, then read its navigation links. Write linked memories or the bound draft; file kinds are import/export only. `meta.workspace` is the export home. Compile/export a draft only when requested. See [[precis-memory-help]] and [[precis-draft-help]].

Markdown files under `PRECIS_ROOT`. Read `precis-files-help` for the
shared address grammar, write modes, and two-track addressing. This
skill covers markdown-specific behaviour: chunk kinds, available
views, and slug stability under edits.

## What does a markdown id look like?
## How do I address a markdown file or chunk?
## Path form vs slug form — which one do I use?

Either form works; the handler accepts both.

```python
get {"path": "markdown/get", "id": "notes/meeting.md"}  # path form
get {"path": "markdown/get", "id": "notes--meeting"}  # slug form ('/' ↔ '--')
get {"path": "markdown/get", "id": "notes/meeting.md~L42-58"}  # line range (1-indexed inclusive)
get {"path": "markdown/get", "id": "notes/meeting.md~conclusion"}  # name selector
get {"path": "markdown/get", "id": "notes/meeting.md~3"}  # by chunk pos (output shows the handle mc<id>; get {"path": "markdown/get", "id": "mc<id>"} works too)
get {"path": "markdown/get", "id": "/Users/me/notes/meeting.md"}  # absolute path also accepted <!-- home-path: allow — example absolute-path input -->
```

`/` and `--` are interchangeable in the file portion. `..` parent
traversal is rejected. Path-form lookup is **case-insensitive** —
each segment is lowercased before resolving to the slug, so
`id="AGENTS.md"` resolves the same file as `agents.md`. Full address
grammar lives in `precis-files-help`.

## Chunk grammar

Each chunk is one heading, paragraph, code fence, table, or list:

| Chunk kind | Recognised form | Slug shape |
|---|---|---|
| `heading` | ATX only (`# H1` … `###### H6`) | from heading text (`# Hello World` → `hello-world`) |
| `paragraph` | runs of non-empty, non-special lines | first ~5 words + 6-hex hash |
| `code` | fenced (``` ``` ``` ``` or `~~~`) | first words of code + hash; `lang` in `chunk.meta` |
| `table` | pipe tables with separator row | first cell + hash |
| `list` | ordered (`1.`, `1)`) or unordered (`-`, `*`, `+`) | first item + hash |

Setext headings (`===` / `---` underlines) aren't parsed — use ATX.
Front-matter, footnotes, and inline images stay in their home chunk.

Heading slugs are deterministic on the heading text. Other-kind slugs
include a 6-hex content hash, so editing a chunk changes its slug.
The handler stores the old slug as an alias for one re-ingest cycle;
stale references resolve with a rename hint.

```text
get {"path": "markdown/get", "id": "notes/meeting.md~old-intro"}
→ Chunk 'old-intro' was renamed to 'final-intro' after edit.
  # notes/meeting.md~final-intro  (chunk 5, lines 42-58)
  ...
```

## See the structure of a file before reading it
## Get the table of contents for a markdown file
## What's in this note?

```python
get {"path": "markdown/get", "id": "<slug>", "view": "toc"}  # heading-driven TOC
get {"path": "markdown/get", "id": "<slug>/toc"}  # path form is equivalent
get {"path": "markdown/get", "id": "<slug>/raw"}  # untouched source text
get {"path": "markdown/get", "id": "<slug>", "view": "links", "limit": 20}
get {"path": "markdown/get", "id": "<slug>", "view": "log"}  # ref event trail
get {"path": "markdown/get", "id": "<slug>"}  # overview with TOC preview
```

The overview previews the heading TOC. `/toc` gives the full table and
`/raw` returns the file bytes verbatim. Use `view="links"` to list graph
links, with optional `limit` and `cursor` for paging, and
`view="log"` for the file ref's `ref_events` trail. A path ending in
`/links` or `/log` addresses a file — pass the view explicitly.

## Edit one section, leave the rest alone
## Replace a single chunk by name or line range
## How do I rewrite just one paragraph?

```python
create {"path": "markdown/edit", "id": "notes/meeting.md~conclusion", "text": "## Final thoughts\n\nReplaced.", "mode": "replace"}

create {"path": "markdown/edit", "id": "notes/meeting.md~L42-58", "text": "Updated paragraph.", "mode": "replace"}  # from grep -n

create {"path": "markdown/edit", "id": "notes/meeting.md", "text": "Action item: review the plan.", "mode": "append"}
```

Chunk kinds (paragraph / heading / code / table / list) are addressed
the same way — the parser tells you what unit you hit; the editor
rewrites that unit. The response carries the new slug, chunk pos,
and line range together so chained edits skip the `/toc` round-trip.

`~<heading-slug>` names the heading paragraph, not the section
beneath it. To replace a whole section, delete each chunk in the
range and append new content, or use `mode='find-replace'` on the
file with the heading as an anchor.

## Make a surgical change inside a chunk
## Find-replace a token, citation, or date
## How do I change one word without rewriting the paragraph?

```python
create {"path": "markdown/edit", "id": "notes--foo~intro", "mode": "find-replace", "find": "the", "before": "over ", "after": " fence", "text": "a"}

create {"path": "markdown/edit", "id": "notes--foo", "mode": "insert", "find": "## Conclusion", "where": "before", "text": "\n## TL;DR\n\nQuick summary.\n\n"}

create {"path": "markdown/edit", "id": "notes--foo~intro", "mode": "find-replace", "find": "(draft) ", "text": ""}  # empty text = delete the span
```

`text=''` (empty string) is the span-delete idiom: `find-replace` with no
replacement text removes the matched span outright.

Selector bounds the search region: `id='notes--foo'` searches the
whole file; `id='notes--foo~intro'` searches just that chunk. Full
find-replace + insert grammar lives in `precis-edit-help`.

## Drafting a new file

```python
create {"path": "markdown/put", "id": "notes/proposal.md", "text": "# Proposal\n\nFirst cut.\n\n## Goals\n\n- One\n- Two\n", "mode": "create"}
```

## Limits

- ATX headings only.
- Chunk slugs are content-derived — editing content changes the
  slug; the rename alias survives one re-ingest cycle.
- Files larger than ~10 MB are rejected with a hint to chunk
  externally first.

## See also

- [[precis-files-help]] — shared address grammar, write modes
- [[precis-edit-help]] — find-replace + insert grammar
- [[precis-plaintext-help]] — .txt / .log — no chunk grammar
- [[precis-tex-help]] — .tex section-aware chunks
- [[precis-python-help]] — code navigation, AST-gated edits
- [[precis-relations]] — typed links between files and refs

## Preview a deletion

`destroy {"path": "markdown/delete", "id": "doc~L1-3", "dry_run": true}` previews the region and line count without writing. Omit the selector to preview the whole-file delete — a preview needs no confirmation:

```text
destroy {"path": "markdown/delete", "id": "doc", "dry_run": true}
→ would delete file 'doc' and retire ref 42 (3 chunks)
```

`reason=` applies only to the whole-file delete — it is recorded on
the retired ref's `deleted` event. A region delete rewrites the file
and retires nothing, so `reason=` there is refused. A file with no
ingested ref retires nothing either — the ack names an unrecorded
`reason=`.
