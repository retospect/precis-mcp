---
id: claim-chase
family: work
title: Find primary support for a claim
summary: Trace the assertion to a primary passage and retain each source in order.
answers:
  - How do I find primary support for a claim?
applies-to: claim-chase
tags: workflow
kinds: [todo]
status: active
---

# Find primary support for a claim

Trace the assertion to a primary passage and retain each source in order.
Read the actual primary text. Keep the chain short and checkable.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Include a contiguous quotation, its source handle and the ordered chain of handles ending there.

OUTCOMES OK BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","source":"handle","quote":"exact text","chain":["handle"]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I find primary support for a claim?"}`.
