---
id: precis-ml-recipe
family: paper
title: precis — extract ranked training recipes from the corpus
summary: recipe-extraction runbook — one entry per claimed result (dataset/method/hyperparameters/compute/code path), verified/unverified/blocked/inferred labels, ranked brief
answers:
  - how do I extract a reproducible recipe from a claimed ML result?
  - how do I check whether the dataset and code for a result are actually available?
  - how do I record my confidence per field instead of one blanket confidence?
flavor: runbook
status: active
applies-to: search {"t": "paper,citation,web"}; paper/get, citation/get, web/get; draft/put, plan/put
tags: [workflow, drafting]
kinds: [paper, citation, web, draft, plan]
---

# precis-ml-recipe — extract ranked, implementable recipes from the corpus

Adapted from companion-inc/feynman (MIT). Turns a task or paper into
a ranked list of training recipes backed by what the corpus actually
holds — not a literature summary.

## Start from evidence of a result, not from a script

```python
search {"t": "paper", "q": "<task> benchmark result"}
search {"t": "citation", "q": "<task>"}
```

A recipe entry needs a stated result to anchor it — start from the
number, then trace back to its setup.

## Build one entry per candidate approach

Per paper/result: dataset, method, hyperparameters, compute
assumptions, metric, and the code path that produced it (repo
file/function if the paper names one).

```python
get {"path": "paper/get", "id": "<slug>~lo..hi"}  # the methods/results chunks
```

## Check dataset and code availability, don't assume it

```python
get {"path": "web/get", "id": "<dataset-or-repo-url>"}
```

No URL to check, or the fetch fails? Label the entry `unverified`,
not usable-as-is.

## Rank and write the brief

A ranked brief needs: one recommendation (the recipe to try first,
and why), a table of every candidate, known gaps, and sources.

```python
create {"path": "draft/put", "id": "<task>-recipe", "project": "<todo-id>", "title": "<Task> training recipes"}
create {"path": "draft/put", "id": "<task>-recipe", "chunk_kind": "table", "table": {"header": ["approach", "result", "dataset", "method", "hyperparameters", "compute", "code", "status"], "rows": [["<approach>", "<result>", "<dataset>", "<method>", "<hyperparameters>", "<compute>", "<code>", "<status>"]]}, "at": {"last": true}}
```

Prefer `plan/put` over `draft/put` when the brief is scratch work for
your own next step rather than a deliverable to hand off.

## Say exactly how sure you are, per field

`verified` (checked directly) / `unverified` (not checked, don't
imply usable) / `blocked` (checked and unavailable) / `inferred`
(reasoned, not read). Apply per field, not per entry — a recipe can
be `verified` on dataset and `inferred` on hyperparameters in the
same row.

## Cite the exact source behind every field

Cite the finding hub backing each recipe field: `[fi<id>]`, grounded
on the paper passage (`precis-citation-help`). A field you're still
chasing gets a chase `finding`, not a guess.

## See also

- [[precis-replication]] — design a check before you run one
- [[precis-paper-code-audit]] — verify a recipe against its actual code
- [[precis-finding-help]] — chase a cited-but-unheld source
- [[precis-draft-help]] — the document kind used for the final brief
- [[precis-plan-help]] — scratch-work alternative to a draft
