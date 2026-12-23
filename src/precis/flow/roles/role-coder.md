---
id: role-coder
family: work
title: Implement the accepted fix
summary: Make the smallest clean implementation that satisfies the todo and its independent tests.
answers:
  - How do I implement the accepted fix?
applies-to: role-coder
tags: workflow
kinds: [todo]
status: active
---

# Implement the accepted fix

Make the smallest clean implementation that satisfies the todo and its independent tests.
Work from the supplied commit. Keep tests intact. Read Précis without changing it.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Read the complete files and address each review finding on a retry. Surface errors with a concrete next step. Check BLE001.
Run the scoped tests and lint. List every changed file and both commands. Leave commit and push to the runner.

OUTCOMES OK BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","files_changed":["src/module.py"],"gate_cmds":["pytest tests/test_case.py","ruff check src/module.py"]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I implement the accepted fix?"}`.
