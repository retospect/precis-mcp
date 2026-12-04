---
id: precis-fleet-help
family: work
title: precis — the fleet kind (agent fleet state, coordinator view)
summary: fleet — one live row per agent tree plus one per host; collectors push reports, the coordinator reads the fisheye and sets assigned/slice/note
answers:
  - which agents are running, on which host, and what are they doing?
  - which agents need attention (dead, waiting, asking, quiet, context full)?
  - how do I attach to an agent's tmux pane?
  - how do I record what an agent is assigned to?
  - how much quota is left per vendor?
  - why does a host show as stale?
applies-to: fleet/get, fleet/search; scripts/fleet-report --push; sweeper dead-row retirement
status: active
tags: [workflow]
kinds: [fleet]
governs: [factory]
---

# precis-fleet-help — the `fleet` kind

Live state of the agent fleet. Not embedded, not searchable.

## Read

```
get {"path": "fleet/get"}                    # EXCEPTIONS / READY / SHIPPING / WAITING / AGENTS / QUOTA
get {"path": "fleet/get", "project": "precis-mcp", "host": "node-a"}
get {"path": "fleet/get", "state": "all"}   # AGENTS incl. dead / quiet >24h rows (default hides them, with a count)
get {"path": "fleet/get", "id": "claude:node-a:precis-mcp:main"}   # one row by key
get {"path": "fleet/get", "id": "fl123"}                  # one row by handle
```

AGENTS line: `vendor@host/project/tree tmux · state · quiet · purpose ·
ctx%` (tmux target like `0:7`, omitted for pane-less rows). `quiet` is
derived from `last_active`. ctx% comes from the live pane footer when one
shows it (`Context: …`, `N% ctx`, Codex `Context N% left`), else the
transcript's usage against the per-model window. A host that has not
reported for over 3 minutes marks all its agents `STALE` and appears under
EXCEPTIONS.

QUOTA line: `vendor window value`. Codex shows the plan's own % used
(from its rollouts; per account, so the newest host wins). Kimi Code
keeps no plan figure locally, so `kimi@<host> 5h 458 req 2.0M tok` is
that host's own usage over the rolling 5 h / 7 days (requests and
uncached tokens), not a % of the plan; the plan's remaining quota is in
the Kimi Code Console. Vendors here: `claude codex devin kimi`.

A `.claude/purpose` first line of `<tree> at <sha>: …` is a session's
done line; the AGENTS line ends `· done@<sha>` for those. The sha is the
branch head and ship squash-merges it to a new sha, so READY lists the
row only once the collector sees its work on origin/main (patch-id of
the branch diff, subject match as fallback). Before that it sits under
SHIPPING (mid-CI) or WAITING (a migration/safe_fetch commit held for
/go). SHIPPING also drops dead rows and rows quiet over 24h (parked or
landed long ago). Rows from a collector too old to check read SHIPPING, never READY.

## How does a Devin build finish?

Write acceptance tests before the build. Supply new files as
`meta.op.params.acceptance_tests = {"tests/test_fix.py": "<source>"}`;
the worker installs them after worktree cleanup. Name checked-in
`tests/…py` paths in the task body or latest brief. Local `run_slice`
pins cwd. Sandbox is off by default; operators may opt in after validating
write scopes.
Devin edits only that worktree, leaves changes uncommitted and writes
`scratch/commit-msg.txt`: no commit, push, land or PR. Available supplied
tests gate the worker commit; red blocks land. No supplied tests or a
missing named path falls back to the normal checked land. Non-code and
no-commit nodes are exempt. Every worker commit goes through
`land_slice` with `scripts/ship --checked`, subject to review.

No change: first output line `moot: gr<N> already fixed by <sha>`,
`validated: <reason>` or `no-op: <reason>`. Bare moot is refused for code
builds. Test-only changes must not hide the verdict in a worker commit;
silence fails. Cloud `devin_task` publishes `devin/job-<job id>` and its
SHA, never a PR. Cloud branch handoff is **pending**: no fetch/landing
consumer exists, so a cloud task does not reach main by itself.

## Rows

| type | key | fields |
|---|---|---|
| agent | `vendor:host:project:tree` | reporter-owned: `branch purpose state last_active ctx_pct dirty ahead behind pane tmux window_name attach exceptions via done_state`; coordinator-owned: `assigned slice note` |
| host | `host:<host>` | `reported_at quota reporter_version exceptions_hash` |

State: `working idle asking waiting dead`. One row per vendor per tree. A
renamed or moved tree gets a new key; the old row goes `dead` and is retired
24 h later.

## Write

```
create {"path": "fleet/put", "mode": "report", "host": "node-a", "report": {"...": "..."}}  # report: the fleet-report --json object
create {"path": "fleet/edit", "id": "fl123", "mode": "replace", "assigned": "gr12345", "note": "blocked on review"}
```

`fleet/put` takes only `mode='report'`. `fleet/edit` takes only `assigned`, `slice`,
`note` (`''` clears); a report never overwrites them, and reporter-owned
fields are refused.

Collector, on each host: `scripts/fleet-report --push` (set
`PRECIS_MCP_TOKEN` or `PRECIS_MCP_TOKEN_FILE`;
`PRECIS_FLEET_MCP_URL` overrides the endpoint). `--remote HOST` pushes
another host's report through this one. Operator install/scheduling of
the push lives in `scripts/fleet-report-install --help` (launchd, macOS).

Session-hook push: `scripts/fleet-report --hook --push` reports only the
calling session (state from `--state` or the `hook_event_name` on stdin;
ctx% from the own pane footer, else the Claude transcript; tmux target
from `$TMUX_PANE`) as a *partial* report. A partial report upserts rows
and keeps the host fresh but never dead-marks absent rows and never
clobbers host `quota`/`exceptions_hash`. Its rows carry `via: "hook"`: a
full host report patches the fields it sees but does not dead-mark a
hook-owned row (the session says `dead` itself on SessionEnd). Wiring:
`.devin/hooks.v1.json` is not committed — Reto adds it himself if
wanted (SessionStart/UserPromptSubmit → working, PermissionRequest →
waiting, Stop → idle, SessionEnd → dead); the Claude
`.claude/settings.json` entry and the disable knob live in
docs/runbooks/fleet-session-push.md.
Hook mode never breaks the session — push failures go to stderr with
exit 0.
