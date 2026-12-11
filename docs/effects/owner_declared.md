# Owner is declared, never assumed: production effect (gr8888386)

Target path: `docs/effects/owner_declared.md`. Written from lane
sec-gate-followups at 3c55231ec (base 1b6006b1a). Every file:line below refers to that head.

## The change in one line

The content gate's owner flag used to be the serving process's `PRECIS_SOURCE`
judged by `todo.guards.is_owner`, where unset and unknown names count as owner,
minus slice principals. It is now `principal.holds_owner_authority()`
(`src/precis/content/gate.py:156`, `src/precis/principal.py:192-224`):

- A bound principal is the owner only when it is `install` (`principal.py:185`, `:214-216`).
- A served MCP request that bound nothing is never the owner, and that includes stdio (`principal.py:219-220`).
- A caller with no request is the owner only when every source it declares is `cli` or `user`
  (`principal.py:189`, `:221-224`). Its sources are the job's `PRECIS_CURRENT_SOURCE` and then the
  process's `PRECIS_SOURCE` (`principal.py:138-150`).

## Where owner is asked for: two rules, nothing else

`Principal.owner` is read in exactly two places:

| Rule | Where | Attached to | Fires when |
|---|---|---|---|
| `ClaimIsALease` | `gate.py:792` | gripe `tag_rules` (`content/kinds/gripe.py:63`), todo `tag_rules` (`content/kinds/todo.py:32-34`) | A put or tag adds `claimed-by:X` to an existing record on which another holder has a live claim |
| `OwnerLifts("halt")` | `gate.py:822` | todo `tag_rules` (`content/kinds/todo.py:35`) | A write removes `halt` or `halt:*` from a todo |

Both run inside `gate.check_write` (`gate.py:670-671`).

The following do not read the owner flag:
- Reads, including `owner_private`: those use `viewer` (`gate.py:230-235`).
- Deletes: the write-verb deny comes from the envelope (`workers/envelope.py:263-267`).
- Memory writes, links, edits, and puts that create a record. `ClaimIsALease` returns when the write has no subjects (`gate.py:792`).

The legacy `todo.guards.is_owner` (`todo/guards.py:505-524`) is unchanged by this lane, and no core door
calls it (grep of `src/precis/content`, `todocore`, `runtime`, `tools`).

Workers that claim or lift halts do so on `Content` directly, which bypasses `gate.check_write`:
- `todocore/gripe_claim.py:50`
- `workers/halt_policy.py:189`
- `workers/halt_recovery.py:66`

## Q3: which write made the same way tomorrow gets a different answer

**None of the ledger's write classes since 6 Dec 12:00Z.** The reasons:

1. **The ledger's `source` is not the gate's caller.** `tool_calls.source` is the producing job
   (`PRECIS_CURRENT_SOURCE`; `tool_ledger.py:47-51`, `agentlog.py:550-566`). An empty source means no
   job, not "no declared identity".
2. **Profile `dispatch` with an empty source is the HTTP server reached with a bearer.** That covers
   coordinator sessions' connector (`.mcp.json`: `Authorization: Bearer ${PRECIS_MCP_TOKEN}`) and the
   coordination kit's `mcpcall.sh`, which reads the same secret. That token is the install bearer:
   - The server reads it as `PRECIS_MCP_TOKEN` (`server.py:3904-3905`).
   - It stamps `SCOPE_INSTALL` (`server.py:3001-3002`).
   - `_ctx_principal` binds `install` (`tools/core.py:1233-1234`).
   - `holds_owner_authority` returns True (`principal.py:214-216`).

   Before the lane this caller was the owner too, unless the session server's own `PRECIS_SOURCE`
   started with `asa-` or `fleet-` (`todo/guards.py:517-520`). That unit is not in this repo. So owner
   stays owner. It is now fixed by the credential, not the server's environment.
3. **The owner rules are reached by none of the ledger's write classes as made.** gripe put, memory
   put/link/edit/delete/tag, todo put/edit and gripe link/edit never run either rule. gripe tag (67) and
   todo tag (6) do run them, but they came over the install bearer, which is the owner before and after.
4. **`prod-precis:tools` (36 gripe puts) does flip to not-owner.** `scripts/prod-precis:131` exports
   `PRECIS_CURRENT_SOURCE=prod-precis:tools`, and `precis tools` adds `PRECIS_SOURCE=cli`
   (`cli/main.py:69`, `:86-87`). The pair is not all-owner. But a put that creates a gripe has no
   subjects (`gate.py:792`) and removes no halt, so those 36 calls get the same answer.
5. **No `run_slice` or `agent-container` rows.** Nothing in this window goes through those callers.

## KNOWN CHANGES

These are deliberate (COORD decision (i)). They are not regressions to fix in this lane.

- **(a) Web START.** A signed-in web write binds `user:<abbrev>` (`precis_web/deps.py:342`), which is not
  the owner. With auth off, the web process declares `web:owner` (`cli/web.py:94`), which is not an owner
  source either. Before the lane the web was the owner through `is_owner("web:owner")`.
  - ▶ START (`precis_web/routes/todo.py:1942-1947`) removes `halt`/`halt:*` through the todo door.
  - On the copied-database layout production serves, todo is a core door, so after the deploy
    `OwnerLifts` (`gate.py:822`) refuses it for a signed-in web user, who is not the owner without the
    owner flag.
  - The button CHOOSES the subtree and the halts to remove from the frozen copy
    (`_subtree_rows`, `routes/todo.py:699`; `_halt_tags_for`, `:736`), so a halt set on the new layout
    since the copy is invisible to it.
  - For a todo without a workspace it fails earlier, on a write to the frozen refs table
    (`store.update_ref`, `routes/todo.py:1927`; the frozen tables raise on write, `alerts.py:143`).
    (From the code and a comment, not run.)
  - Making the button work is the web lane's part 2 (the todo pages read and write the new layout or are
    refused). After that, the owner flag decides.
- **(b) OAuth, personal and capability tokens, and prod-precis, can no longer take over a claim or lift a halt.**
  - `oauth:` (`tools/core.py:1235-1237`), `personal:` (`:1252-1254`) and `cap:` (`:1255-1257`) are bound
    principals outside `OWNER_PRINCIPALS`.
  - `prod-precis:tools` is a declared non-owner source (point 4 above).
  - Before the lane each of them was the owner whenever the serving process's `PRECIS_SOURCE` was.
- **(c) ClaimIsALease and no-expiry tag-door claims.** A `claimed-by:` tag written through the tag door
  carries no expiry. It used to be skipped (`expires_at is not None` was required). It now counts as a
  live claim (`gate.py:796-810`). So a non-owner, for example a slice session, can no longer claim a
  record that already holds such a claim. The owner can still take it over.

## What the owner does instead

Lift a halt, or take over a claim, through the install bearer (a coordinator session's connector or
`mcpcall.sh`), or through the host CLI (`precis tools`, which declares `cli`; `cli/main.py:74-87`).
Do not use prod-precis, because its job source makes it a non-owner.

A web user who is a declared owner is the owner-flag design (a coordinator design note, not in this repository). It is waiting
on Reto and is not part of this lane.

## Owner verdict by caller class, after the lane

| Caller | Declaration | Owner after | Owner before |
|---|---|---|---|
| HTTP MCP with the install token: coordinator connector, `mcpcall.sh`, the factory kit's tool calls | Bound `install` (`server.py:3001-3002`, `tools/core.py:1233-1234`) | **yes** (`principal.py:185`, `:216`) | yes, unless the server's `PRECIS_SOURCE` was `asa-*`/`fleet-*` |
| Per-slice bearer, including scoped reader/triage grants | Bound `slice:<grant>:<role>` (`tools/core.py:1238-1251`) | no | no (the old gate excluded `slice:`). **Unchanged.** |
| Slice that fell back to the shared token (`run_slice.py:1620-1630`) | Same secret as install, so bound `install` | yes | yes (as row 1). **Unchanged.** |
| `prod-precis:tools` | Job `prod-precis:tools` plus process `cli` | no | yes |
| Web UI, signed in | Bound `user:<abbrev>` (`precis_web/deps.py:342`) | no | yes |
| Web UI, auth off | Process `web:owner` (`cli/web.py:94`) | no | yes |
| stdio `precis serve` (web chat, asa `claude -p` turn, agent container) | Request served, so never the owner (`principal.py:219-220`) | no | yes, unless an `asa-*`/`fleet-*` source |
| Workers in process | Process `precis-worker*` (deploy playbooks), job from the tick | no | yes (unknown names were the owner) |
| Host CLI `precis tools`/`eval`/`repl` | Process `cli` (`cli/main.py:86-87`) | yes, unless a non-owner job source is set | yes |

Stdio launchers, each pinned to a declared non-owner source (`tests/test_stdio_launch_sources.py`):
- `deploy/roles/precis_web/templates/chat_mcp.json.j2` declares `web-chat`.
- `deploy/roles/asa_bot/templates/claude_mcp.json.j2` declares `claude-turn`.
- `docker/agent-mcp.json` has no env block; the container env sets `agent-container`
  (`agent_container.py:383`, `:436`), and an overlay cannot replace it (`:424-437`; test `:87-96`).
- The asa `precis_client` spawn declares `asa_bot` (`asa_bot/precis_client.py:142`).
- The asa read-only bridge declares its `call_source` (`asa_bot/bridge_policy.py:68`).

The census test (`:68-77`) fails on any new `serve` launch file that it does not cover.

## Agent containers (`PRECIS_SOURCE=agent-container`)

**Who gets it.** `container_env` (`workers/executors/agent_container.py:386-451`) is called by
`build_agent_run` (`:677`) and `containerize_claude_argv` (`:766`). `build_agent_run` has no caller in
`src/`. The one live path is `utils/claude_agent.py:449`, inside the sync `call_claude_agent`. The async
twin never containerizes (`claude_agent.py:636-645`). Its callers:

1. `ClaudeAgentProvider.run` (`utils/llm/router.py:1727-1739`, `allow_container=req.allow_agent_container`,
   default True at `:1593`). These are the router-dispatched `claude -p` passes that carry an MCP config:
   - plan_tick (`workers/job_types/plan_tick.py:666`, `:844`)
   - doctor_tick (`doctor_tick.py:234`)
   - halt_heal (`halt_heal.py:323`)
   - review (`workers/review.py:286`)
   - dream (`workers/dream_agent.py:282`)

   asa_slack opts out (`asa_slack/bot.py:395`).
2. `fix_gripe` (`workers/job_types/fix_gripe.py:1105`) and `diagnose_gripe` (`diagnose_gripe.py:359`).
   Both pass `mcp_config=None` (`fix_gripe.py:1125`, `diagnose_gripe.py:372`), so no `--mcp-config` is
   rebased in (`agent_container.py:686-701`), no `precis serve` starts, and the variable has no reader.

**What they can call.**
- The baked `precis serve` (`docker/agent-mcp.json`) serves the four tools under the process's
  `PRECIS_MCP_PROFILE`.
- A `write:none` envelope denies every write verb (`envelope.py:263-264`, pinned at
  `agent_container.py:437`) and runs as DB role `agent_ro` (`envelope.py:270-278`, pinned at `:428`,
  enforced per transaction at `:433`). Writes are refused by Postgres.
- Other envelopes run as `agent_rw`, with `delete` denied for `write:scoped`.
- Run-context keys that cross into the container: `agent_container.py:355-366`.

**What the gate judges differently.** Nothing at the gate. A stdio-served call is not the owner whatever
its source (`principal.py:219-220`). The variable changes two other things:
- The in-process write principal. `worker:agent-container` replaces `worker:<job>`/`worker:cli` only when
  no job source crossed in (`principal.py:153-160`).
- The legacy `is_owner` verdict. It still reads `agent-container` as the owner (unknown name,
  `todo/guards.py:521-524`), the same as the unset value before.

**Chains that depend on a now-refused call.** None found:
- review runs `write:none`.
- fix_gripe and diagnose_gripe have no MCP.
- halt_heal clears halt keys in code from the model's verdict, not through a tag call
  (`halt_heal.py:366-373`).
- Worker claims and halt lifts use `Content` directly (above).

## Factory slice bearer (FACTORY's questions)

**(a)** The per-slice bearer resolves to the bound principal `slice:<grant>:<role>`, which is not the
owner. That is the same verdict as before: the old gate also excluded `slice:`. The lane does not change
that. The lane changes two things for slices:
- (c) above: a tag-door claim with no expiry now blocks a slice's claim.
- When the mint falls back to the shared token, the session is `install`, and so the owner, now by the
  credential rather than the server's environment.

**(b)** Query 2 below.

## Read-only queries (`scratch/agent-source-ledger.sql`; not run)

They read `public.tool_calls` and `public.refs` only. No host names in them.

- **Query 1, "agent-run calls, last 14 days":** calls inside an agent run (`agentlog_id` set) from a
  Claude Code client, excluding `run_slice`, grouped by job source, client, profile, verb and kind, with
  counts of errors and writes. The ledger cannot tell a containerized run from an in-process one, so this
  is the superset the container path draws from.
- **Query 2, "yesterday's slice writes by kind":** write verbs on the UTC day before today, from slice
  sessions (agentlog `meta.source = 'run_slice'`, or a `slice-td%` session id), grouped by verb and kind,
  with errors and distinct sessions.
