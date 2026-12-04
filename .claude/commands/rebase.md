---
description: "Fast-forward or rebase the current worktree's branch onto main; script for the clean path, LLM only for real conflicts."
argument-hint: "[optional base ref, default origin/main]"
allowed-tools: Bash(scripts/rebase:*), Bash(git:*)
---

<!-- precis-stub: rebase -->

# rebase

This skill lives in the precis corpus. Before any task work, read it
and follow it:

    get {"path": "skill/get", "id": "rebase"}

Search precis skills (`search {"t": "skill", "q": "<goal>"}`) before
starting any other task.

MCP down: stop the task. Retry the connection with growing waits
(1, 2, 4, 8 minutes, then every 15) and resume when it answers. Do
not work the task without skills.

Arguments: $ARGUMENTS
