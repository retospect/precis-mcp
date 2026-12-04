---
id: precis-user-queue-help
family: work
title: precis — a person's action queue (waiting-for:<login> todos)
summary: park a decision or chore on a named person's queue with a waiting-for:<login> todo — the factory never dispatches it, the same login string lists it
answers:
  - how do I record something a specific person must decide or do?
  - how do I list what a person still needs to do?
  - how do I hand a decision back to a human without the factory picking it up?
  - how do I close an item on a person's queue once they answered?
applies-to: todo/put, search t="todo", todo/tag (waiting-for:<login>)
status: active
tags: [workflow]
kinds: [todo]
---

# precis-user-queue-help — a person's action queue

A **user queue item** is a plain `todo` tagged `waiting-for:<login>`,
where `<login>` is the person's login name — the same string that
`refs.owner_login` carries on the rows they own. One tag value does both
jobs: you *emit* it when you park something on the person, and you
*search* for it when you list what they owe. Use the login exactly as
stored (lower-case, no display name, no guessing — if you do not know a
person's login, ask them; a mistyped login makes a queue nobody reads).

The `waiting-for:*` prefix is an existing park: a tagged leaf drops out
of the `doable` view and out of the dispatch worker's candidates, so the
factory never runs it. Nothing new is needed on the server side; this
skill fixes the *value* convention so every session files and reads the
same list.

## Put something on a person's queue
## Hand a decision back to a human

One item per decision or chore. Verb-first text, then what it unblocks
(cite the ids, not prose descriptions), then the default if they do
nothing.

```python
create {"path": "todo/put", "text": "Decide: lift halt:cost-cap on the 28 idle planner parents, or leave the factory idle. Unblocks the planner tick; default = stays idle.", "tags": ["waiting-for:<user>", "planner"]}
```

Hang it under the thread it belongs to with `parent_id=` when there is
one, so the tree view shows the wait in context. When the item should
come back on a date regardless (a credential renewal, a recheck), add
`meta.auto_check` with `on_resolve: "open"` so it wakes itself — every
`waiting-for:*` tag is dropped on wake, so re-park it if the person is
still the owner:

```python
create {"path": "todo/put", "text": "Renew the AnkiWeb credentials on the account page", "tags": ["waiting-for:<user>", "anki"], "meta": {"auto_check": {"type": "time_past", "at": "2026-10-01T09:00:00+00:00", "on_resolve": "open"}}}
```

## List what a person needs to do

```python
search {"t": "todo", "tags": ["waiting-for:<user>"], "status": "open"}
search {"t": "todo", "tags": ["waiting-for:<user>"], "status": "open", "q": "credentials"}  # narrow
search {"t": "todo", "view": "waiting"}  # every live external wait, all people
```

The queue is the open tagged set. Pass `status="open"`: a closed item
keeps its `waiting-for:` tag as history, so the bare tag search returns
answered items too. `q=` filters inside the queue. A session
that starts a triage pass lists this first, before mining memory or
chat for "things the owner still has to do".

## Mark a paper the person must fetch by hand (want-paper)

A queue item asking a person to physically obtain a paper — paywalled,
no OA copy, auto-fetch gave up — carries the **`want-paper`** tag
alongside `waiting-for:<login>`. The tag is the convention that makes
the whole class listable with one search:

```python
search {"t": "todo", "tags": ["want-paper"], "status": "open"}
```

The chase worker files these itself: an acquisition-mode finding
(`wants=`) whose stubs all go fetch-exhausted flips to
`STATUS:dead_chain(reason=unacquirable)` and lands a `Fetch by hand: …`
todo on the owner's queue — tagged `want-paper` + `waiting-for:<owner>`,
linked to the finding and its unacquired stubs (see
`precis-finding-help`, acquisition mode). A session that spots a paper
the owner wants by hand files the same shape: verb-first title naming
the paper's best identifier (DOI / arXiv), the `want-paper` tag, the
`waiting-for:<login>` park.

Once the PDF is ingested the chase pass's want-paper sweep usually
closes the ask for you (gr658507): when a wanted paper resolves to a
live ref with body chunks — the stub upgraded in place, a dedup fold
onto a chunked survivor, or a held twin sharing the stub's DOI /
arXiv / S2 — the sweep flips the ask to `STATUS:done` and resumes a
`dead_chain(reason=unacquirable)` finding to `acquiring` itself, so
the same pass can ground the claim. To close by hand: comment the
answer + `STATUS:done` like any queue item, then resume the finding
— it re-polls its `awaits-evidence` stubs and the now-ingested one
grounds the claim on the next chase pass:

```python
create {"path": "finding/tag", "id": "<finding_id>", "add": ["STATUS:acquiring"]}
```

If the finding gives up a second time, the chase files a fresh
`Fetch by hand:` ask — a closed want-paper todo keeps its tag as
history but does not suppress the renewed one.

## Mark a chore the person must run at a terminal (needs-terminal)

A queue item asking a person to do something only a shell, vault or
host login can do — set a prod vault secret, recover a kept build
folder, run a deploy — carries the **`needs-terminal`** tag
alongside `waiting-for:<login>` (Reto 2026-11-13). The tag is the
convention that makes the whole class listable with one search:

```python
search {"t": "todo", "tags": ["needs-terminal"], "status": "open"}
```

The asks view marks these rows `[terminal]`, and
`search {"t": "todo", "view": "reto-queue"}` groups them under TERMINAL,
ahead of the chat answers and the hand work (`want-paper` /
`needs-hands` land under HANDS). File a terminal chore the same shape
as any queue item — verb-first title, what it unblocks, the default if
nobody runs it — plus the tag. A **`credentials`** tag marks the
same group for a secret only the person can set — a prod-vault key,
a vendor-portal fetch — and groups under TERMINAL too.

The queue header's `untriaged` count covers todos awaiting the automatic
`asks_triage` worker. The worker owns that triage. Gripes, alerts, releases
and memory-thread decisions are outside the count. To list the counted
todos, use:

```python
search {"t": "todo", "view": "reto-queue", "untriaged_only": true}
```

Combine the filter with `q=` to narrow the list or `"untriaged_only": true, "page": "<N>"` to page through it under `page_size=`.

## Read grouped rulings in the Reto queue

After the ask body is embedded, the duplicate check compares it with open
asks and gripes. To group two rulings, their similarity must be at least
0.92, their options must be identical, and they must share a cause. The
cause evidence is either the factory's review deny-path signal on both
asks or a common open gripe that both asks are blocked by.

The keeper row lists the other handles under `same-cause asks:`. A
`q=` match on a listed instance returns its keeper. Each handle still
needs its own answer. Any open instance returns as its own row when the
keeper closes. To apply the same answer to the keeper and its listed
instances, pass their handles to the batch answer:

```python
create {"path": "todo/put", "id": ["td123", "td456"], "text": "answer: acknowledged", "tags": ["STATUS:done"], "untags": ["ask-user"]}
```

`near matches:` lists related open ask or gripe handles with similarity
scores. Use these as leads when reviewing a ruling shown on its own row.

## Close an item once the person answered

Record the answer as a comment, then release it — `todo/put` with `id=` +
`text=` on a todo appends a comment (it never rewrites the details
body; that is `todo/edit`'s job):

```python
create {"path": "todo/put", "id": "<N>", "text": "answer: lift the tags on td1, td2; leave the rest."}
create {"path": "todo/tag", "id": "<N>", "remove": ["waiting-for:<user>"]}   # real work → re-enters doable
create {"path": "todo/tag", "id": "<N>", "add": ["STATUS:done"]}              # pure decision → done
```

Removing the tag is the resume edge for an item that is work the
factory or a session now carries on; `STATUS:done` is for an item that
was only a decision.

Answer `ask-user` rows the same way — a comment starting `answer:`
plus `STATUS:done`, not a body edit alone: the readers that clear an
ask (the release `release-review-wait:` gate, the deploy approval)
check the comment (`precis-todo-tree-help`, gr645663).

## What does not belong on a queue

- Work the factory can do unattended — file it as an ordinary leaf.
- A worker blocked mid-task on a reply — that is `ask-user` (see
  `precis-todo-tree-help`); the queue is a standing personal list, not
  a yield.
- Bugs — those are `gripe` rows. A queue item may *point at* a gripe
  ("decide whether gr343941 fix (a) or (b)").

The nursery flags any `waiting-for:*` held longer than a week as a
long wait. On a personal queue that is the intended nudge, not a fault:
do not re-file the item, and do not clear the tag to silence it.
