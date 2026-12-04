---
id: precis-folder-help
family: files
title: precis — the folder kind (placement for authored artifacts)
summary: the folder kind — single-parent containers for what you MAKE (draft, structure, cad, todo roots); place via the link relation 'parent'; search {"folder": "<folder>"} scopes to a subtree; papers/memories stay out
answers:
  - how do I organize drafts, structures, and CADs into folders?
  - how do I scope a search to just one folder's subtree?
  - what's the reserved 'parent' relation for placing something into a folder?
applies-to: folder/put, folder/get, folder/delete; draft/link, structure/link, cad/link and todo/link with rel 'parent'; search {"folder": "<folder>"}
tags: workflow, verbs
kinds: folder, draft, structure, cad, todo
status: active
---

# precis-folder-help — the `folder` kind

Project prose lives in the memory mesh: find the project hub with `search {"t": "memory", "tags": ["project:<slug>"]}`, then read its navigation links. Write linked memories or the bound draft; file kinds are import/export only. `meta.workspace` is the export home. Compile/export a draft only when requested. See [[precis-memory-help]] and [[precis-draft-help]].

A **folder** is an organizational container (ADR 0045): a plain
numeric ref whose children are the live refs pointing at it via
`parent_id`. Placement is the *extrinsic* "where do I keep this?"
axis — deliberately dumb and uniform, and **orthogonal to
derivation**: a structure's `derived-from` lineage, a todo's
scheduling tree, and a draft's workspace are intrinsic per-kind
relations that folders never touch.

**Folders organize what you MAKE; search organizes what you
COLLECT.** Papers, cfps, and patents keep their own discovery layer
(search / clusters / TOC / tags). Stream kinds (memory, alert,
agentlog, job, news) arrive at machine rate and have their own
reviewers — they never go in folders. To keep a memory's insight in
a folder, *promote* it: distill into a draft / note and place that.

**Tags find; folders account.** A tag query has uncertain recall; a
folder listing is bounded and complete — the right unit for "have I
seen everything under X?" and for orienting at the start of a task.

## Verbs

```python
create {"path": "folder/put", "text": "Hardware"}                    # create
get {"path": "folder/get"}                                     # the whole folder tree
get {"path": "folder/get", "id": 12}                              # path + contents
get {"path": "folder/get", "id": 12, "view": "tree"}                 # full subtree (all kinds)
destroy {"path": "folder/delete", "id": 12}                           # refused while non-empty
```

## Placing artifacts — the reserved `parent` relation

`parent` is a *virtual* relation (ADR 0027, generalized): it writes
`refs.parent_id`, never a `links` row. Placeable kinds are those with
`role='artifact'`: **draft, structure, cad, todo (strategic roots),
folder**.

```python
create {"path": "draft/link", "id": "<slug>", "target": "folder:12", "rel": "parent"}
create {"path": "structure/link", "id": "<slug>", "target": "folder:12", "rel": "parent"}
create {"path": "cad/link", "id": "<slug>", "target": "folder:12", "rel": "parent"}
create {"path": "todo/link", "id": 42, "target": "folder:12", "rel": "parent"}  # strategic roots only
create {"path": "folder/link", "id": 13, "target": "folder:12", "rel": "parent"}  # nest
create {"path": "cad/link", "id": "<slug>", "rel": "parent", "mode": "remove"}  # unfile (any filed kind)
```

Rules:

- **Single parent.** A ref sits in at most one folder; moving is one
  call, no copy semantics.
- **Todo roots only.** A todo placed in a folder must carry
  `meta.rotation_root=true` — folder = *where*, project = *what/why/when*.
  The scheduling machinery (rotation, doable, picks, reviews) treats
  a folder-parented strategic exactly like a bare root, and folder
  levels never consume the tree's depth budget.
- **Unfiled is fine.** There is no forced inbox; an unplaced artifact
  simply lists as unfiled. Detaching (`mode='remove'`) returns it
  there.
- **Delete refuses non-empty.** Move the contents out first (the
  error lists them).

## Scoped search

`folder=` on `search` filters any query to the folder's live subtree
(recursive walk over `parent_id`). Accepts the id, `folder:N`, the
`fo<N>` handle, or the folder's unique name.

```python
search {"q": "relaxation cache", "folder": 12}          # everything about X, in here
search {"t": "draft", "q": "intro", "folder": "Hardware"}
search {"tags": ["throwaway"], "folder": 12}            # tags-only sweep, scoped
```

A folder-scoped search always runs through the cross-kind fan-out
(so hits can be membership-filtered); kinds that don't support
cross-kind search are rejected with the eligible list.

## Discipline

Keep folders **cheap and shallow** — 1–2 levels, artifact kinds
only. If a folder wants a third level, it probably wants to be a
project (a strategic todo with `meta.workspace`). No auto-foldering
pass exists on purpose; placement is an authored act.

## See also

- [[precis-todo-tree-help]] — projects (a strategic todo with `meta.workspace`)
- [[precis-structure-help]]
- [[precis-cad-help]]
- [[precis-draft-help]]
- [[precis-search-help]] — `folder=` scope on cross-kind search
