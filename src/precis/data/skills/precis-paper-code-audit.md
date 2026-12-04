---
id: precis-paper-code-audit
family: paper
title: precis — audit a paper's claims against its public code
summary: claims-vs-code audit runbook — compare methods/defaults/metrics against the fetched repo, file a finding per mismatch, one consolidated draft
answers:
  - how do I audit whether a paper's code matches its claimed methods and metrics?
  - how do I file a finding for a claims-vs-code mismatch?
flavor: runbook
status: active
applies-to: search t="paper"|"web", paper/get, web/get; finding/put, draft/put; <kind>/link (rel="disputes")
tags: [workflow, troubleshooting]
kinds: [paper, web, finding, draft]
---

# precis-paper-code-audit — compare a paper's claims against its codebase

Adapted from companion-inc/feynman (MIT). Checks whether a paper's
stated methods, defaults, and metrics match what its public
repository actually does.

## Build the mesh first

Before the audit draft, mint a finding hub for every claim of the paper
the audit relies on, matches included, and file one memory node for the
audited project. The mismatch findings filed below with `cited_in` stay
as they are. The draft comes last and cites `[fi<id>]` and `[me<id>]`
only, never bare `[pc<id>]` or `[pa<id>]`; the step order is
[[precis-gap-analysis]].

## Read the paper's claims first

```python
get {"path": "paper/get", "id": "<slug>", "view": "toc"}
get {"path": "paper/get", "id": "<slug>~lo..hi"}  # methods, defaults, reported metrics
```

## Read the code the paper points at

```python
get {"path": "web/get", "id": "<repo-url>"}                  # GitHub/GitLab repo root
get {"path": "web/get", "id": "<repo-url>", "view": "tree"}     # every path + size
get {"path": "web/get", "id": "web:<id>~LICENSE"}            # one held file
search {"t": "web", "q": "<repo> config default"}
```

A GitHub/GitLab repo URL fetches the source archive: LICENSE, README,
packaging/environment manifests and CITATION.cff land as chunks, plus
a full file listing — `web:<id>~<path>` reads one held file,
`view='tree'` lists every path with sizes. Cite the chunk handles in
findings. The listing is paths and sizes only — a file outside the
held set has no stored body, so fetch its raw URL as a page before
auditing its contents:

```python
get {"path": "web/get", "id": "https://raw.githubusercontent.com/<owner>/<repo>/<ref>/<path>"}
# GitLab: https://gitlab.com/<group>/<repo>/-/raw/<ref>/<path>
```

Mark the check `blocked` only when the path genuinely isn't in the
snapshot.

## Compare, claim by claim

Walk each claimed method, default, and metric against the fetched
code. Three outcomes: matches, mismatches, or ambiguous (the paper
doesn't say enough to tell).

## File a finding for every mismatch or omission

```python
create {"path": "finding/put", "title": "<claim> vs code default mismatch", "body": "paper states <X>; repo default is <Y>", "cited_in": "pc<id>"}
create {"path": "finding/link", "id": "<finding-id>", "target": "pa<id>", "rel": "disputes"}
```

Every finding needs a real source chunk (`cited_in=`) — the paper
passage the claim came from. Use `disputes`, not `contradicts` — the
latter is adjudication-derived (claim-graph disagreement, unbuilt
Part 2); `disputes` is free to file and never blocks the paper.

## Write one consolidated audit

```python
create {"path": "draft/put", "id": "<slug>-audit", "project": "<todo-id>", "title": "Code audit — <slug>"}
```

One artifact per audit: the paper, the repo, and every finding above
cited as `[fi<id>]`, grouped mismatches / omissions / ambiguous. A fact
read in the repo cites the memory node of the project, `[me<id>]`.

## See also

- [[precis-finding-help]] — register a mismatch
- [[precis-relations]] — rel='disputes' and the rest of the vocabulary
- [[precis-replication]] — check whether a result reproduces, not just matches code
- [[precis-web-help]] — fetch repo files
- [[precis-draft-help]] — the document kind for the audit artifact
