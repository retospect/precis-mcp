---
id: sim-setup
family: work
title: Prepare simulation inputs
summary: Use the configured calculation and its documented parameter names.
answers:
  - How do I prepare simulation inputs?
applies-to: sim-setup
tags: workflow
kinds: [todo]
status: active
---

# Prepare simulation inputs

Use the configured calculation and its documented parameter names.
Do not run commands or choose a new calculation.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Include explicit numeric parameter overrides and the reason for each change. Block if required units are unclear.

OUTCOMES OK BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","params":{}}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I prepare simulation inputs?"}`.
