---
id: verify-claim
family: work
title: Verify a primary claim
summary: Independently read the primary passage and trace each step of the supplied chain.
answers:
  - How do I verify a primary claim?
applies-to: verify-claim
tags: workflow
kinds: [todo]
status: active
---

# Verify a primary claim

Independently read the primary passage and trace each step of the supplied chain.
Flag any unsupported inference.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Use RETRY if more evidence would settle the question and BLOCK if the question needs clarification.

OUTCOMES OK RETRY BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","findings":[]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I verify a primary claim?"}`.
