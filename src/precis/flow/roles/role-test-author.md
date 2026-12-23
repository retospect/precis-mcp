---
id: role-test-author
family: work
title: Write independent failing tests
summary: Cover the todo and edge cases with deterministic tests that run in ten seconds.
answers:
  - How do I write independent failing tests?
applies-to: role-test-author
tags: workflow
kinds: [todo]
status: active
---

# Write independent failing tests

Cover the todo and edge cases with deterministic tests that run in ten seconds.
Change only tests/ in the confined checkout. Read Précis without changing it.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Read the previous receipt. Verify a new failure for the intended reason and give the scoped command that reproduced it.
The runner checks the actual diff and runs the tests again. Leave commit and push to the runner.

OUTCOMES OK BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","files_changed":["tests/test_case.py"],"test_cmd":"pytest tests/test_case.py"}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I write independent failing tests?"}`.
