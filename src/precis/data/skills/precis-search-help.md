---
id: precis-search-help
family: core
title: "Find memories, tasks and job results"
summary: "Use search criteria the selected kind accepts and choose a page size."
answers:
  - "how do I find all memories about a topic?"
  - "how can I search without an embedding service?"
  - "how do I filter or count results by tag?"
  - "how do I find tasks by date?"
applies-to: "all"
tags: [verbs]
status: active
---

# Find memories, tasks and job results

## What should I search?

Use the `search` tool with `t` naming a kind. Start with the narrowest
kind that can answer. When you know the handle, use [[precis-get-help]].

```text
search {"t":"memory","q":"worker queue","mode":"words","limit":5}
search {"t":"todo","tags":["STATUS:open"],"limit":10}
search {"t":"todo","tags":["gripe"],"since":"5d","sort":"recency","limit":5}
```

## Which mode should I choose?

Choose `words` for known phrases and identifiers. Choose `meaning` for
a paraphrase when an embedding service is available. The default `both`
combines available search methods. Check mode availability before relying
on semantic search. See [[precis-good-search-help]].

## Can I narrow or count the results?

Use `tags` for required labels and `without` for labels to omit. Use
`since` and `until` for time bounds. Use `limit` and `offset` to page.
For direct children of an ordinary todo, use `parent` with its handle.

```text
search {"t":"memory","tags":["topic:worker"],"count":true}
search {"t":"memory","tags":["topic:worker"],"limit":5,"offset":5}
search {"t":"todo","parent":"td123"}
```

## How do I search jobs and guides?

For jobs use `status`, `job_type` and `page_size`.
For a guide search by topic with `t` set to `skill`.
See [[precis-job-find-help]] and [[precis-startup-skills-help]].
