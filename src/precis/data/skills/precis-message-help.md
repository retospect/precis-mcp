---
id: precis-message-help
family: work
title: precis — proactive outbound messages (Discord posts)
summary: proactive outbound messaging — unprompted channel posts, stored for introspection
answers:
  - how do I post a proactive message to a Discord channel?
  - how do I attach files to an outbound message?
  - how do I record why I'm pinging someone, for the audit trail?
  - how do I check whether a message was actually sent?
applies-to: message/get, search t="message", message/put, message/delete, message/tag, message/link
tags: [verbs, workflow]
kinds: [message]
status: active
---

# precis-message-help — ping the user without being prompted

`message` is the verb you use to send Discord messages *without*
waiting for the user to message you first. Every send is stored as
a searchable ref — useful for "what have I been nagging the user
about this week?" introspection.

Canonical address is the handle `ms<id>` (e.g. `ms42`), copied from
get/search output.
Body lives as a `message_body` chunk.

## Post a message to a Discord channel/thread

```python
create {"path": "message/put", "text": "Hey, you said you would ship that PR today — still on track?", "target": "discord/<guild>/<channel>/<thread>"}
```

The target points at the same conversation slug shape used by
`conv` refs. Asa_bot LISTENs on the `precis.messages` pg_notify
channel and delivers immediately.

## Post with attachments

```python
create {"path": "message/put", "text": "here is the lit-review I drafted", "target": "discord/<guild>/<channel>/<thread>", "attachments": [{"filename": "lit-review.md", "content_type": "text/markdown", "archive_path": "/opt/nfs/.../reports/lit-review.md"}, {"filename": "diagram.png", "content_type": "image/png", "archive_path": "/opt/nfs/.../reports/diagram.png"}]}
```

Attachments must already exist at `archive_path` (on NFS, visible
to asa_bot). The delivery layer uploads them inline.

## Annotate why you're pinging (audit trail)

```python
create {"path": "message/put", "text": "cluster postmortem deadline tomorrow", "target": "discord/<g>/<c>/<t>", "reason": "recurring:42 fired", "link": "memory:217", "rel": "derived-from"}
```

`reason=` is a free-form short trace string. The link to the
motivating context (a memory, a recurring todo, a conv turn) makes
future "why did I send this?" debugging instant.

## Inspect, cancel, search

```python
get {"path": "message/get", "id": 42}  # full message + status + reason
get {"path": "message/get", "id": "/recent"}  # recent sends across all targets
search {"t": "message", "q": "PR status"}  # find past sends by content

destroy {"path": "message/delete", "id": 42}  # cancel before delivery
```

A message that hasn't yet been delivered (`meta.status='queued'`)
can be soft-deleted. asa_bot won't deliver it. After delivery
(`meta.status='sent'`), delete just removes it from the agent
surface; the actual Discord message stays posted.

## What happens after `message/put`

1. Handler stores the ref + body chunk in postgres.
2. Same transaction: emits `pg_notify('precis.messages',
   '{"ref_id": N, "target": "..."}')`.
3. asa_bot LISTENs on that channel, picks up the notification.
4. asa_bot fetches the ref + chunks + attachments, posts to Discord
   via the appropriate transport.
5. asa_bot stamps `meta.status='sent'` (or `'failed'` with `meta.error`)
   after each attempt, via `create {"path": "message/put", "id": "<N>", "status": "<sent|failed|expired>", "error": "..."}`. That put changes only
   status/error; the message stays otherwise immutable.

If the listener was down, NOTIFY is gone — so on each (re)connect
asa_bot sweeps rows with no status or `status='queued'`: sends from
the last 24 h are re-posted in queue order; older ones are stamped
`expired` with no post, so an outage doesn't flood Discord. A `failed`
message is not retried automatically — send a fresh `message/put` (a failed
row is immutable to agents). A crash between the Discord post and the
status write can replay a message.

You don't see asa_bot. You just see the message land.

## Rate sense

Don't spam. The cost of a wrongly-timed proactive ping is real —
the user lives with their phone in their pocket. Use messages for:

- A scheduled recurring fired (you scheduled this; the user expected it)
- Verified results (researcher came back with the paper you queued)
- Real-time anomalies (a watch detected drift)

NOT for:

- "Still working on it" status updates (use a Discord typing
  indicator if anything — asa_bot handles that automatically)
- Filler / acknowledgement
- Anything you'd be annoyed to receive on your own phone

When in doubt, don't send. The user can always pull state via a
fresh question; you can't unsend a ping.

## See also

- [[precis-recurring-help]] — schedule future sends
- [[precis-conv-help]] — captured conversations
- [[precis-overview]] — verbs and kinds
