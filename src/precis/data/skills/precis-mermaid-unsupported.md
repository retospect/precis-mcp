---
id: precis-mermaid-unsupported
family: mermaid
title: precis — mermaid render coverage (sankey / block included)
summary: in-process render coverage for sankey-beta and block-beta, plus the quoted class cardinality limitation
answers:
  - can precis render a sankey or block diagram?
  - what should I use instead of an unsupported mermaid diagram type?
applies-to: mermaid/put, mermaid/edit
tags: [troubleshooting]
kinds: [mermaid]
status: active
---
Every mermaid diagram type in the tested render matrix renders on the in-process engine (mermaidx /
QuickJS, no browser DOM) — a write validates against the real mermaid.js, so
reach for whichever type fits:

- **sankey-beta** (flow / sankey diagram) — renders since `mermaidx>=0.10`.
  It used to need a `precis-mermaid-flowchart` with labelled edges as the
  stand-in; that workaround is no longer needed.
- **block-beta** (block diagram) — renders since `mermaidx>=0.10` (was the
  other holdout; same story).

The render matrix covers both types (gr690433). **gantt**, **pie**, and
**C4Context** closed earlier with `mermaidx>=0.9` — a stale claim they still
failed was gr311345. If a type not on the render matrix silently fails,
that is a real regression, not an intentional gap — file it. The supported
set is pinned by a per-type render test. Known gap: a classDiagram with
quoted cardinalities (`"1" --> "*"`) still fails on a QuickJS
`structuredClone` gap — omit the quotes. Everything else — flowchart,
sequence, class, state, ER, journey, quadrant, requirement, git graph,
timeline, xychart, mindmap — has a `precis-mermaid-*` skill; see
`precis-mermaid-help`.
