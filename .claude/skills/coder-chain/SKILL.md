---
name: coder-chain
description: "Chain small stateless coder rounds via compact handoffs for builds too large for one coder call (many files, many test-fix cycles)."
---

<!-- precis-stub: coder-chain -->

# coder-chain

This skill lives in the precis corpus. Before any task work, read it
and follow it:

    get {"path": "skill/get", "id": "coder-chain"}

Search precis skills (`search {"t": "skill", "q": "<goal>"}`) before
starting any other task.

MCP down: stop the task. Retry the connection with growing waits
(1, 2, 4, 8 minutes, then every 15) and resume when it answers. Do
not work the task without skills.
