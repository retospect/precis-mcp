---
id: precis-delete-help
family: core
title: precis — soft-delete a ref or remove a region of a file
summary: the destroy tool, path <kind>/delete — soft-delete numeric refs, remove file regions via selectors
answers:
  - how do I soft-delete a memory or todo I no longer want?
  - how do I remove one section from a markdown or tex file without rewriting the whole thing?
  - how do I delete a Python function or class?
  - can I undo a delete if I removed the wrong thing?
  - why can't I delete a paper or a cached tool answer?
applies-to: the destroy tool, path <kind>/delete (every kind that supports it)
status: active
tags: [verbs]
scope: write
---

# precis-delete-help — remove a ref or a selector region

Project prose lives in the memory mesh: find the project hub with `search {"t": "memory", "tags": ["project:<slug>"]}`, then read its navigation links. Write linked memories or the bound draft; file kinds are import/export only. `meta.workspace` is the export home. Compile/export a draft only when requested. See [[precis-memory-help]] and [[precis-draft-help]].

`<kind>/delete`, sent through `destroy`, removes content two ways. Numeric-ref kinds soft-delete:
the row hides from list/search but is recoverable. File selectors
remove the addressed region. Markdown, plaintext and tex also allow
whole-file removal with explicit confirmation (see below).

## Soft-delete a memory, todo, or other numeric ref
## Remove a note I no longer want
## How do I drop a todo from the list?

```python
destroy {"path": "memory/delete", "id": 42}
destroy {"path": "todo/delete", "id": 122}
destroy {"path": "gripe/delete", "id": 9}
destroy {"path": "anki/delete", "id": 204}
destroy {"path": "citation/delete", "id": 18}
```

The examples above are the common cases, not the full set —
soft-delete is what `<kind>/delete` does for **every** store-backed numeric
kind (finding, quest, alert, job, taxon, concept, ...). Design kinds
delete through their own doors — a draft/plan heading retires with
`mode='cascade'` or `'promote'`; pcb/make/cad/structure delete the
design — and a kind with no delete door refuses: `Unsupported`, or
`NotFound` when it has no `delete` action at all (`<kind>/?` lists its actions).

Soft-delete only. The ref disappears from list views and search;
the row is retained for audit. Memory and finding retirement also clean up links and check live memory
prose mentions; see the memory recipe below. Findings accept the same
`dry_run=`, `superseded_by=` and `"force": true` options. For example,
`destroy {"path": "finding/delete", "id": "fi42", "dry_run": true, "superseded_by": "fi77"}`
previews retirement without writing; repeat without `dry_run` to retire and
record the successor redirect. This retires a duplicate finding; claim-hub
merging still uses the Taproot merge door. A claim hub past `candidate`
(reviewed, signed, published) refuses here and retires only with
`"retire_published": true` and a `reason=`, which keeps its publish
record: see `precis-taproot-hub-edit-help` "Retire a hub past candidate".

An anki card takes `superseded_by='ak<N>'` too, recorded as the successor
when a duplicate card is folded away.

Pass `reason=` to say why — it lands as an
`agent/deleted` row on the ref's `ref_events` log, the audit line a
mass cleanup otherwise lacks (`draft/delete` accepts it too: the same
row on a whole-draft delete, the chunk's `retired` event for one chunk;
`pcb/delete` likewise on the design delete):

```python
destroy {"path": "memory/delete", "id": 42, "reason": "stale duplicate, folded into me77"}
```

## Check dependants before you delete

`destroy {"path": "memory/delete", "id": 42, "dry_run": true}` previews a soft-delete — nothing
written — and ends with a `## Dependants` block: the refs that rely on
the target (a hub that cites it, a draft grounded on it), walked
depth-first to 2 hops and page-capped. The real delete's ack ends with
a `dependants: X shown of Y` line that says `INCOMPLETE` when the walk
was cut — an incomplete count is not "no dependants". Page the full
set yourself:

```python
get {"path": "memory/get", "id": 42, "view": "dependants", "depth": 2, "limit": 25}
```

Deletion never refuses on dependants — the block is review surface,
not a gate.

## Retire a memory without leaving stale claims behind

Dry-run the delete, fix the listed nodes, then retire:

```python
destroy {"path": "memory/delete", "id": "me42", "dry_run": true}
# Use each prefilled edit call: replace the sentence with the current truth.
destroy {"path": "memory/delete", "id": "me42", "superseded_by": "me77"}
```

Both preview and delete list live memories whose bodies mention the handle,
including mentions without links. Each entry gives the mentioning handle,
the sentence, and an anchored edit with a retirement reason prefilled.
Write the current truth into the placeholder; changing only the handle
may leave the old claim false. The list shows at most 25 nodes, then
`+N more`.

An inbound `supersedes` edge supplies the successor. Without one, use
`superseded_by=` or `"superseded_by": "<full handle>"`: the
successor can be any kind, including a skill, a todo, a gripe, a docs
section such as `md:main/docs/<file>.md~<heading>`, or a python symbol
such as `python:<alias>::<qualname>` / `python:<alias>/<path>.py`.
Chunk handles are refused; use their containing record or an `md:` section.
Multiple live inbound successors require an explicit `superseded_by=` choice.
Retirement preserves `supersedes` edges on the tombstone.
The other links move to the successor, with one exception: a successor
that already has a `part-of` parent keeps it, and the receipt reports the
retired node's own `part-of` edge as not moved. A successor with no parent
inherits that edge.
The retired handle redirects there on `get`;
`view='retired'` still reads the tombstone.

With no successor, live claims refuse retirement and name the mentioning
nodes. A line starting with a date, or under an `Earlier` / `Retired here`
marker, is listed as history and does not block retirement. To retire
despite live claims:

```python
destroy {"path": "memory/delete", "id": "me42", "force": true, "reason": "claim withdrawn"}
```

Forced mentions remain for review as successor-less dangling mentions.
Each retirement is also queued: the `memory_retirement` pass files one todo
tagged `origin:memory-retirement` listing the mentioning memories and the
successor, for a gardener to rewrite. Page through the todo's lexical
handle replay, which includes speculative memories by default. For a prose
query, add `"include_speculative": true` to include them. Earlier
retirements are backfilled.
The preview writes nothing, including when the real delete would refuse.
The mention scan is an indexed whole-handle lookup, complete at any
corpus size. A handle glued inside a dotted or slashed token —
`docs/me<N>`, `me<N>.md`, a URL path — is one lexeme and is not found;
cite such neighbours with an explicit link instead.

## Hide a stale comment on a gripe or todo

```python
destroy {"path": "gripe/delete", "id": 470905, "comment": 7}  # hide comment 7
destroy {"path": "gripe/delete", "id": 470905, "comment": 7, "restore": true}  # undo
```

This does not delete the ref: the comment drops out of the default read (it
stays searchable, and `view='comments'` shows it marked `[hidden]`). The body
and comments of other refs are refused.

## Delete a chunk or section from a markdown / tex file
## Remove one part of a file without rewriting the whole thing
## How do I drop section X from this file?

```python
destroy {"path": "markdown/delete", "id": "notes/foo.md~intro"}  # named chunk
destroy {"path": "markdown/delete", "id": "notes/foo.md~3..5"}  # chunk range
destroy {"path": "tex/delete", "id": "chapters/intro.tex~background"}  # tex section
```

The file is rewritten without the addressed region. The selector
grammar is the same one `get` uses — see `precis-files-help`.

## Delete a line range from a plaintext or log file
## Cut lines 40–60 of this file

```python
destroy {"path": "plaintext/delete", "id": "captures/log~L40-60"}
destroy {"path": "plaintext/delete", "id": "captures/log~L12"}
```

`~L<n>` is a single line; `~L<n>-<m>` is an inclusive range.

## Delete a Python symbol
## Remove a function or class from a module

```python
destroy {"path": "python/delete", "id": "r::pkg.module.deprecated_func"}
destroy {"path": "python/delete", "id": "r::pkg.module.OldClass"}
```

The symbol's source span is removed; the rest of the module stays.
`r::` is the repo prefix — see `precis-python-help`. Line-range
deletes (`~L<a>-<b>`) accept `base_sha=` — the `sha=` of the read's
`range:` line. The delete refuses if the lines changed, but a run that
merely *moved* still lands: the guard accepts a relocated exact-hash
run, same as `edit`.

## Clear an entire file
## I want to empty this file, not delete a region

```python
create {"path": "markdown/edit", "id": "notes/foo.md", "mode": "find-replace", "find": "# Title\n\nBody.\n", "text": ""}
```

Read `get {"path": "markdown/get", "id": "notes/foo.md/raw"}` and pass the complete
source, including any final newline, as `find=`. The example assumes the
file contains exactly the source shown. Skip the edit if it is already empty.

To remove a markdown, plaintext or tex file and retire its ref:

```python
destroy {"path": "markdown/delete", "id": "<slug>", "confirm": "delete-file-<slug>"}
```

Add `dry_run=True` to preview without changing disk or the ref;
`reason='...'` records why on the retired ref's `deleted` event — a
file that was never ingested has no ref to record it on, and the ack
says so. Without confirmation, a whole-file delete refuses. The
empty-body edit above keeps the file.

## Delete a single matched span (one citation, one line)
## Cut one occurrence of a string from a file

For the supported `<kind>/delete` selectors, see [[precis-edit-help]].
For a span in a `markdown`, `plaintext`, `tex`, or `python` file, use
`create {"path": "markdown/edit", "id": "<file>", "mode": "find-replace", "find": "<span>", "text": ""}`
(`plaintext/edit`, `tex/edit` and `python/edit` likewise).
See [[precis-edit-help]] for the modes each kind accepts.

Gripe bodies and comments are append-only. To correct the record, append a
comment with `create {"path": "gripe/put", "id": "<N>", "text": "Correction: …"}`.

## Why can't I delete a paper or a cached tool answer?

`destroy {"path": "paper/delete", "id": "<slug>"}` with no `comment` refuses as `BadInput` —
the paper itself is never deleted, but two doors exist. Retire a
phantom stub with
`create {"path": "paper/edit", "id": "<slug>", "retire": true, "args_reason": "<why>"}`,
and hide one of its notes with
`destroy {"path": "paper/delete", "id": "<slug>", "comment": 7}` (see
[[precis-paper-help]]). Patents have no `delete` action, and
neither do the cache-backed kinds (`calc`, `math`, `web`,
`youtube`, `websearch`, `perplexity-reasoning`, `perplexity-research`):
the call is refused as `NotFound`.
Cache entries expire on TTL; to re-fetch one now, pass
`"refresh": true` on the `get` ([[precis-cache]]).

## Undo a delete
## I deleted the wrong thing — can I get it back?

No MCP call restores a soft-deleted numeric ref — ask the owner to
click Undelete on the ref's tombstone page in precis-web. Selector
deletes on file kinds rewrite the file; recover from VCS or your
editor's undo.

## See also

- [[precis-edit-help]] — span-delete, find-replace, whole-file clear.
- [[precis-files-help]] — selector grammar for file kinds.
- [[precis-overview]] — tools, paths and kinds.
- [[precis-memory-help]] — what a soft-deleted memory looks like.
- [[precis-todo-help]] — closing vs deleting a todo.
