---
id: verify-quotes
family: work
title: Verify quoted passages
summary: Check each item against the source, independently of the first reader.
answers:
  - How do I verify quoted passages?
applies-to: verify-quotes
tags: workflow
kinds: [todo]
status: active
---

# Verify quoted passages

Check each item against the source, independently of the first reader.
Preserve the exact text and the source handles.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Use RETRY for a repairable mismatch or BLOCK for unavailable evidence. Accept only if every item checks out.

OUTCOMES OK RETRY BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","findings":[]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I verify quoted passages?"}`.
