---
id: gripe-triage
family: work
title: Triage a quarantined gripe
summary: Read the linked code and confirm the cause before moving a gripe.
answers:
  - How do I triage a quarantined gripe?
applies-to: gripe-triage
tags: workflow
kinds: [todo]
status: active
---

# Triage a quarantined gripe

Read the linked code and confirm the cause before moving a gripe.
Never add factory:build or plan-root. Return BLOCK if the code or cause cannot be verified.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Search for duplicate todos and inspect the actual Python source. Return NOISE for duplicates or invalid reports.
For a confirmed cause, return the root cause, code anchor and target plan. Leave all writes to the runner.
The runner rechecks the filing, adds the comment and link, and moves the confirmed report or closes it as STATUS:won't-do.

OUTCOMES OK NOISE BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","code_anchor":"handle or null","target_plan":"td handle or null"}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I triage a quarantined gripe?"}`.
