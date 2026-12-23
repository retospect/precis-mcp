---
id: code-review
family: work
title: Review a candidate independently
summary: Review the full changed files, test diff, lint configuration and independent check results against every acceptance criterion.
answers:
  - How do I review a candidate independently?
applies-to: code-review
tags: workflow
kinds: [todo]
status: active
---

# Review a candidate independently

Review the full changed files, test diff, lint configuration and independent check results against every acceptance criterion.
Read only. Leave files and Précis records untouched.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Check edge cases, meaningful tests, error handling and BLE001. Reject empty changes or missing checks.
Use LAND when all checks pass, FIX with specific file and line findings for defects, or BLOCK for ambiguity.

OUTCOMES LAND FIX BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"LAND","summary":"one line","findings":["file:line and defect"]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I review a candidate independently?"}`.
