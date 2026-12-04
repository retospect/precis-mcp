---
id: precis-mermaid-gitgraph
family: mermaid
title: precis — git graph / git branching diagram / commit history / branch flow
summary: a mermaid gitGraph — branches, commits, and merges of a git history
answers:
  - how do I diagram git branches, commits, and merges?
applies-to: mermaid/put, mermaid/edit
tags: [orientation, drafting]
kinds: [mermaid]
status: active
---
A **git graph** draws a git history: branches, commits, and merges. Reach for
it when the user says "git graph", "git branching diagram", "branch flow", or
"commit history".

    gitGraph
      commit
      branch develop
      checkout develop
      commit
      checkout main
      merge develop

CRUD, bindings, the /mermaid canvas → `precis-mermaid-help`. Authoring craft →
`precis-mermaid`.
