---
id: read-paper
family: work
title: Read the extracted paper
summary: Read the supplied extraction and locate passages that support or contradict the question.
answers:
  - How do I read the extracted paper?
applies-to: read-paper
tags: workflow
kinds: [todo]
status: active
---

# Read the extracted paper

Read the supplied extraction and locate passages that support or contradict the question.
Use only text you can inspect and preserve the source handles.

Read with `get {"id":"td123"}` or `search {"t":"todo","q":"words"}`.
A comment uses `todo/put` with `id` and `text`. An edit uses `todo/edit` with `id`, `text`, optional `parent` and the current hash in `expect`.
Use `link` and `rel` for one target or `links=[{"target":"me123","rel":"related-to"}]` for several.

Return one item per quotation with its source and location. Block when the text cannot be read.

OUTCOMES OK BLOCK
Return one JSON object. Use one of the outcomes above.
`{"outcome":"OK","summary":"one line","items":[{"source":"handle","quote":"exact text","location":"page"}]}`
See [[precis-job-help]]. For other tools, use `search {"t":"skill","q":"How can I read the extracted paper?"}`.
