---
id: sim-analyze
family: work
title: Assess simulation results
summary: Compare the resolved parameters and results with the stated acceptance criteria.
answers:
  - How do I assess simulation results?
applies-to: sim-analyze
tags: workflow
kinds: [todo]
status: active
---

# Assess simulation results

Compare the resolved parameters and results with the stated acceptance criteria.
Read the observed values and check their units.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Return RETRY for a specific parameter adjustment, BLOCK for missing evidence or OK with a concise conclusion.

OUTCOMES OK RETRY BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","findings":[]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I assess simulation results?"}`.
