---
id: precis-conv-help
family: memory
title: precis — find, read, tag past conversations
summary: captured chat transcripts — address by slug, read turns, browse recent conversations
answers:
  - how do I reopen a past conversation by its slug?
  - how do I search across all captured conversations for a past decision?
  - how do I cite a turn from a past conversation in a memory or draft?
  - how do I browse recent conversation transcripts?
applies-to: conv/get, search t="conv", conv/put, conv/tag, conv/link
status: active
tags: [addressing]
kinds: [conv]
---

# precis-conv-help — find, read, tag past conversations

Conversations are captured chat transcripts. One ref per conversation,
one block per message turn. The canonical address is the **handle**
`co<id>` (e.g. `co73`) shown in get/search output.

## Read a past conversation
## Open a conversation by slug
## I have a date-stamped slug — show me the conversation

```python
get {"path": "conv/get", "id": "co73"}  # overview + turn count (handle; prefix infers kind)
get {"path": "conv/get", "id": "co73/transcript"}  # full transcript
get {"path": "conv/get", "id": "co73~14"}  # single turn (output shows the cc<id> handle to cite)
```

Turn selector is `~N` (single turn). Path view is `/transcript`. No
range selector — for a span, fetch `/transcript` and scan.

## Browse recent conversations
## List captured transcripts
## What conversations are in the store?

```python
get {"path": "conv/get"}  # 20 most recent
get {"path": "conv/get", "id": "/recent"}  # explicit
```

## Find a past decision or discussion
## Search across all conversations
## What did we decide about X?

```python
search {"t": "conv", "q": "why we dropped mode="}
search {"t": "conv", "q": "tag axis", "scope": "2026-04-28-tag-axes"}  # scope to one conv
search {"t": "conv", "q": "register endpoint", "page_size": 20}
```

Lexical search over turn text. Each result is a turn chunk handle
`cc<chunk_id>`; paste one as `id=` to read the turn. Cross-kind search
(`search {"q": "..."}`) folds conv hits in with paper / memory
matches when a question spans both.

## Link a decision back to the conversation that produced it
## Cite a turn from memory or a citation
## How do I reference a past discussion?

```python
create {"path": "memory/put", "text": "Dropped mode= in favour of typed kwargs.", "tags": ["topic:api-design"], "link": "conv:2026-04-26-spec~14", "rel": "derived-from"}

create {"path": "conv/link", "id": "2026-04-26-spec~14", "target": "memory:88", "rel": "derived-into"}
```

Use a turn handle (`cc<chunk_id>`, or the legacy `slug~pos`) as the
link target to point at a specific message; use the bare slug or `co<id>`
to point at the conversation.

## Tag a conversation
## Mark a conversation as pivotal or topic:X
## Categorise a transcript

```python
create {"path": "conv/tag", "id": "2026-04-26-spec", "add": ["topic:api-design", "pivotal"]}
create {"path": "conv/tag", "id": "2026-04-26-spec", "remove": ["pivotal"]}
```

Open tags only. Closed workflow axes (`STATUS:`, `PRIO:`) are
rejected — `conv` is capture, not workflow. Tag and link operate at
the conversation level; turn selectors are rejected.

## Capture a new conversation

Transcripts arrive via the chat-bridge. The Hermes Discord adapter
calls `create {"path": "conv/put"}` once per inbound user message and
once per outbound assistant reply:

```python
create {"path": "conv/put", "id": "discord/<guild>/<channel>/<thread>", "text": "hi, what do we know about X?", "author": "alice#1234", "msg_id": "1185923456789012345", "title": "X discussion", "ref_meta": {"platform": "discord", "guild_id": "...", "channel_id": "...", "thread_id": "..."}, "meta": {"ts": "2026-06-11T10:00:00Z"}}  # slug — stable per thread; message body; who said it; platform id — idempotency key; optional, set on first call only; set on first call only  # per-turn extras
```

The first call mints the conv ref; later calls append a turn
(block) and skip silently if `msg_id` is already captured. So a
bridge replay after a disconnect is safe — no duplicates.

To annotate a conversation in flight from an agent, create a
`memory` and `link=` it to the turn; do not call
`create {"path": "conv/put"}` from agent code (the bridge will already be
capturing the same turn).

## See also

- [[precis-overview]] — verbs and kinds.
- [[precis-search-help]] — search mechanics.
- [[precis-memory-help]] — annotate a conversation.
- [[precis-relations]] — derived-from, supports, cites.
- [[precis-tags]] — tag vocabulary.
