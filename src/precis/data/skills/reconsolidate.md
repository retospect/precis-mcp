---
id: reconsolidate
family: memory
title: precis — the live MCP gardening pass for repo-dev memory
summary: the periodic live MCP gardening pass for the repo-dev memory graph — review bodies and links per hub, fix mechanical findings in the main loop, delegate per-hub verify-and-recommend for judgment findings, then read back live and record the bounded scope
answers:
  - how do I run the reconsolidation pass the SessionStart hook says is due?
  - how do I fix smells findings like orphan, no hub or flat hub over live MCP?
  - which memory smells need a delegated agent vs a direct fix?
  - what may a bounded live gardening pass claim about the graph?
  - where do I record a completed reconsolidation pass?
applies-to: the repo-dev memory graph (memory nodes, their links and tags)
status: active
tags: [workflow]
kinds: [memory]
governs: factory
---

# reconsolidate — the live MCP gardening pass for the repo-dev graph

Writes from the [[remember]] skill keep the graph in shape; this pass catches
what slipped. A finding that recurs means the write path has a gap — improve the [[remember]] recipe as well as correcting the node.

## The pass

1. **Survey live.** List the requested hub's memories with `search {"t": "memory", "under": "me<hub>", "view": "index", "limit": 100}`.
   Follow pages and inspect selected bodies and links. Review open memory-review todos and `project:memory` gripes.
2. **Verify.** Check one claim per node, one filing parent, type tags, scope links, evidence and current truth.
   Compare claims with current code or primary evidence before proposing a correction.
3. **Correct.** Keep still-true claims, edit unique exact passages, and explicitly maintain tags and links.
   Use `memory/link` with `remove=true` to remove a live edge. Ask before changing human-origin prose.
   Review dependent prose and preserve useful claims before `memory/delete`; a replacement is another memory.
4. **Read back.** Read every touched node and its links, then repeat the original search or link walk.
5. **Record.** Record the reviewed handles, evidence, changes and unreviewed coverage on the pass log.
   A bounded pass claims only the scope it actually read.

## Bounded live-MCP pass

For a scoped request ("garden this hub"), skip the export and work live:

1. **Scope.** Name the handles or the subtree (`"under": "me<hub>"`)
   up front.
2. **Review.** Read-only agents (step 3's remit and fallback) verify each
   node's claims against git and prod and return evidence-backed
   recommendations.
3. **Correct.** The main loop applies only corrections the evidence
   supports — anchored `edit`, links, retire after
   preservation. Hold and ask before changing a human-origin node.
4. **Read back live.** `get` each touched node and its fisheye; replay the
   recall route that exposed the problem (the original `search` or link
   walk) and confirm it now answers right.
5. **Record.** Log entry per step 5: reviewed handles, changes, what is left
   unreviewed.

A live pass claims only what it covered: the handles or hub subtree it
read, the bodies and links checked over that scope, and
the coverage still unreviewed. Say it per hub; a graph-wide "clean" is not
something a bounded live pass can truthfully report.

## Export vs refresh

The authority is AGENTS.md "Repo-dev graph memory". Native graph edits and
operator CLI mirror commands are distinct. The export is a diagnostic
someone asks for, never part of a gardening pass: never import or export at
task start, to answer a question, inside a pass, or automatically on an MCP
outage. When an operator does ask for one:

```
scripts/prod-precis memory index --budget-tok 20000 --export-dir <dir>
```

A cache refresh a hook or a habit triggers is not asked for. When in doubt,
read live.

## See also

- [[remember]] — the write recipe whose misses this pass catches.
- [[precis-memory-help]] — graph semantics and the retirement contract.
- [[precis-fisheye-help]] — the fisheye read used in step 4's verify.
