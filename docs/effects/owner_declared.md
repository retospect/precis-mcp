# Owner is declared, never assumed: production effect (gr8888386)

Target path: `docs/effects/owner_declared.md`. Written from lane
sec-gate-followups, as landed in the release that carried this lane. Code is cited by anchor (path.py::Qual.name).

## The change in one line

The content gate's owner flag used to be the serving process's `PRECIS_SOURCE`
judged by `todo.guards.is_owner`, where unset and unknown names count as owner,
minus slice principals. It is now `principal.holds_owner_authority()`
(`src/precis/content/gate.py::principal`, `src/precis/principal.py::holds_owner_authority`):

- A bound principal is the owner only when it is `install` (`src/precis/principal.py::OWNER_PRINCIPALS`, `::holds_owner_authority`).
- A served MCP request that bound nothing is never the owner, and that includes stdio (`src/precis/principal.py::holds_owner_authority`).
- A caller with no request is the owner only when every source it declares is `cli` or `user`
  (`src/precis/principal.py::LOCAL_OWNER_SOURCES`, `::holds_owner_authority`). Its sources are the job's `PRECIS_CURRENT_SOURCE` and then the
  process's `PRECIS_SOURCE` (`src/precis/principal.py::local_sources`).

## Where owner is asked for: two rules, nothing else

`Principal.owner` is read in exactly two places:

| Rule | Where | Attached to | Fires when |
|---|---|---|---|
| `ClaimIsALease` | `src/precis/content/gate.py::ClaimIsALease.__call__` | gripe `tag_rules` (`src/precis/content/kinds/gripe.py::GripeHandler`), todo `tag_rules` (`src/precis/content/kinds/todo.py::TodoHandler`) | A put or tag adds `claimed-by:X` to an existing record on which another holder has a live claim |
| `OwnerLifts("halt")` | `src/precis/content/gate.py::OwnerLifts.__call__` | todo `tag_rules` (`src/precis/content/kinds/todo.py::TodoHandler`) | A write removes `halt` or `halt:*` from a todo |

Both run inside `gate.check_write` (`src/precis/content/gate.py::check_write`).

The following do not read the owner flag:
- Reads, including `owner_private`: those use `viewer` (`src/precis/content/gate.py::_mine`).
- Deletes: the write-verb deny comes from the envelope (`src/precis/workers/envelope.py::denied_verbs`).
- Memory writes, links, edits, and puts that create a record. `ClaimIsALease` returns when the write has no subjects (`src/precis/content/gate.py::ClaimIsALease.__call__`).

The legacy `todo.guards.is_owner` (`src/precis/todo/guards.py::is_owner`) is unchanged by this lane, and no core door
calls it (grep of `src/precis/content`, `todocore`, `runtime`, `tools`).

Workers that claim or lift halts do so on `Content` directly, which bypasses `gate.check_write`:
- `src/precis/todocore/gripe_claim.py::HOLDER`
- `src/precis/workers/halt_policy.py::_remove_tick_halts`
- `src/precis/workers/halt_recovery.py::_tags`

## Q3: which write made the same way tomorrow gets a different answer

**None of the ledger's write classes since 6 Dec 12:00Z.** The reasons:

1. **The ledger's `source` is not the gate's caller.** `tool_calls.source` is the producing job
   (`PRECIS_CURRENT_SOURCE`; `src/precis/tool_ledger.py` (module docstring), `src/precis/agentlog.py::current_source_from_env`). An empty source means no
   job, not "no declared identity".
2. **Profile `dispatch` with an empty source is the HTTP server reached with a bearer.** That covers
   coordinator sessions' connector (`.mcp.json`: `Authorization: Bearer ${PRECIS_MCP_TOKEN}`) and the
   coordination kit's `mcpcall.sh`, which reads the same secret. That token is the install bearer:
   - The server reads it as `PRECIS_MCP_TOKEN` (`src/precis/server.py::main`).
   - It stamps `SCOPE_INSTALL` (`src/precis/server.py::_install_token_auth._TokenAuthMiddleware.__call__`).
   - `_ctx_principal` binds `install` (`src/precis/tools/core.py::_ctx_principal`).
   - `holds_owner_authority` returns True (`src/precis/principal.py::holds_owner_authority`).

   Before the lane this caller was the owner too, unless the session server's own `PRECIS_SOURCE`
   started with `asa-` or `fleet-` (`src/precis/todo/guards.py::is_owner`). That unit is not in this repo. So owner
   stays owner. It is now fixed by the credential, not the server's environment.
3. **The owner rules are reached by none of the ledger's write classes as made.** gripe put, memory
   put/link/edit/delete/tag, todo put/edit and gripe link/edit never run either rule. gripe tag (67) and
   todo tag (6) do run them, but they came over the install bearer, which is the owner before and after.
4. **`prod-precis:tools` (36 gripe puts) does flip to not-owner.** `scripts/prod-precis:131` exports
   `PRECIS_CURRENT_SOURCE=prod-precis:tools`, and `precis tools` adds `PRECIS_SOURCE=cli`
   (`src/precis/cli/main.py::main`, `::declare_operator_source`). The pair is not all-owner. But a put that creates a gripe has no
   subjects (`src/precis/content/gate.py::ClaimIsALease.__call__`) and removes no halt, so those 36 calls get the same answer.
5. **No `run_slice` or `agent-container` rows.** Nothing in this window goes through those callers.

## KNOWN CHANGES

These are deliberate (COORD decision (i)). They are not regressions to fix in this lane.

- **(a) Web START.** A signed-in web write binds `user:<abbrev>` (`src/precis_web/deps.py::human_write_context`), which is not
  the owner. With auth off, the web process declares `web:owner` (`src/precis/cli/web.py::run`), which is not an owner
  source either. Before the lane the web was the owner through `is_owner("web:owner")`.
  - ▶ START (`src/precis_web/routes/todo.py::start_task`) removes `halt`/`halt:*` through the todo door.
  - On the copied-database layout production serves, todo is a core door, so after the deploy
    `OwnerLifts` (`src/precis/content/gate.py::OwnerLifts.__call__`) refuses it for a signed-in web user, who is not the owner without the
    owner flag.
  - The button CHOOSES the subtree and the halts to remove from the frozen copy
    (`_subtree_rows`, `src/precis_web/routes/todo.py::_subtree_rows`; `_halt_tags_for`, `::_halt_tags_for`), so a halt set on the new layout
    since the copy is invisible to it.
  - For a todo without a workspace it fails earlier, on a write to the frozen refs table
    (`store.update_ref`, `src/precis_web/routes/todo.py::start_task`; the frozen tables raise on write, `src/precis/alerts.py` (module comment above the legacy writers)).
    (From the code and a comment, not run.)
  - Making the button work is the web lane's part 2 (the todo pages read and write the new layout or are
    refused). After that, the owner flag decides.
- **(b) OAuth, personal and capability tokens, and prod-precis, can no longer take over a claim or lift a halt.**
  - `oauth:` (`src/precis/tools/core.py::_ctx_principal`), `personal:` (`::_ctx_principal`) and `cap:` (`::_ctx_principal`) are bound
    principals outside `OWNER_PRINCIPALS`.
  - `prod-precis:tools` is a declared non-owner source (point 4 above).
  - Before the lane each of them was the owner whenever the serving process's `PRECIS_SOURCE` was.
- **(c) ClaimIsALease and no-expiry tag-door claims.** A `claimed-by:` tag written through the tag door
  carries no expiry. It used to be skipped (`expires_at is not None` was required). It now counts as a
  live claim (`src/precis/content/gate.py::ClaimIsALease.__call__`). So a non-owner, for example a slice session, can no longer claim a
  record that already holds such a claim. The owner can still take it over.

## What the owner does instead

Lift a halt, or take over a claim, through the install bearer (a coordinator session's connector or
`mcpcall.sh`), or through the host CLI (`precis tools`, which declares `cli`; `src/precis/cli/main.py::OPERATOR_COMMANDS` and `src/precis/cli/main.py::declare_operator_source`).
Do not use prod-precis, because its job source makes it a non-owner.

A web user who is a declared owner is the owner-flag design (a coordinator design note, not in this repository). It is waiting
on Reto and is not part of this lane.

## Owner verdict by caller class, after the lane

| Caller | Declaration | Owner after | Owner before |
|---|---|---|---|
| HTTP MCP with the install token: coordinator connector, `mcpcall.sh`, the factory kit's tool calls | Bound `install` (`src/precis/server.py::_install_token_auth._TokenAuthMiddleware.__call__`, `src/precis/tools/core.py::_ctx_principal`) | **yes** (`src/precis/principal.py::OWNER_PRINCIPALS`, `::holds_owner_authority`) | yes, unless the server's `PRECIS_SOURCE` was `asa-*`/`fleet-*` |
| Per-slice bearer, including scoped reader/triage grants | Bound `slice:<grant>:<role>` (`src/precis/tools/core.py::_ctx_principal`) | no | no (the old gate excluded `slice:`). **Unchanged.** |
| Slice that fell back to the shared token (`src/precis/workers/job_types/run_slice.py::slice_env`) | Same secret as install, so bound `install` | yes | yes (as row 1). **Unchanged.** |
| `prod-precis:tools` | Job `prod-precis:tools` plus process `cli` | no | yes |
| Web UI, signed in | Bound `user:<abbrev>` (`src/precis_web/deps.py::human_write_context`) | no | yes |
| Web UI, auth off | Process `web:owner` (`src/precis/cli/web.py::run`) | no | yes |
| stdio `precis serve` (web chat, asa `claude -p` turn, agent container) | Request served, so never the owner (`src/precis/principal.py::holds_owner_authority`) | no | yes, unless an `asa-*`/`fleet-*` source |
| Workers in process | Process `precis-worker*` (deploy playbooks), job from the tick | no | yes (unknown names were the owner) |
| Host CLI `precis tools`/`eval`/`repl` | Process `cli` (`src/precis/cli/main.py::declare_operator_source`) | yes, unless a non-owner job source is set | yes |

Stdio launchers, each pinned to a declared non-owner source (`tests/test_stdio_launch_sources.py`):
- `deploy/roles/precis_web/templates/chat_mcp.json.j2` declares `web-chat`.
- `deploy/roles/asa_bot/templates/claude_mcp.json.j2` declares `claude-turn`.
- `docker/agent-mcp.json` has no env block; the container env sets `agent-container`
  (`src/precis/workers/executors/agent_container.py::AGENT_CONTAINER_SOURCE`, `::container_env`), and an overlay cannot replace it (`::container_env`; test `tests/test_stdio_launch_sources.py::test_the_container_server_takes_a_pinned_non_owner_source`).
- The asa `precis_client` spawn declares `asa_bot` (`src/asa_bot/precis_client.py::PrecisClient._spawn`).
- The asa read-only bridge declares its `call_source` (`src/asa_bot/bridge_policy.py::write_read_config`).

The census test (`tests/test_stdio_launch_sources.py::test_every_launch_file_that_runs_precis_serve_is_covered`) fails on any new `serve` launch file that it does not cover.

## Agent containers (`PRECIS_SOURCE=agent-container`)

**Who gets it.** `container_env` (`src/precis/workers/executors/agent_container.py::container_env`) is called by
`build_agent_run` (`::build_agent_run`) and `containerize_claude_argv` (`::containerize_claude_argv`). `build_agent_run` has no caller in
`src/`. The one live path is `src/precis/utils/claude_agent.py::call_claude_agent`, inside the sync `call_claude_agent`. The async
twin never containerizes (`src/precis/utils/claude_agent.py::call_claude_agent_async`). Its callers:

1. `ClaudeAgentProvider.run` (`src/precis/utils/llm/router.py::ClaudeAgentProvider.run`, `allow_container=req.allow_agent_container`,
   default True at `::LlmRequest`). These are the router-dispatched `claude -p` passes that carry an MCP config:
   - plan_tick (`src/precis/workers/job_types/plan_tick.py::_run_oss_tick`, `::_run_claude_tick`)
   - doctor_tick (`src/precis/workers/job_types/doctor_tick.py::run`)
   - halt_heal (`src/precis/workers/job_types/halt_heal.py::_supervise`)
   - review (`src/precis/workers/review.py::run_review_pass`)
   - dream (`src/precis/workers/dream_agent.py::run_dream_pass`)

   asa_slack opts out (`src/asa_slack/bot.py::AsaSlack._handle_one`).
2. `fix_gripe` (`src/precis/workers/job_types/fix_gripe.py::_spawn_claude`) and `diagnose_gripe` (`src/precis/workers/job_types/diagnose_gripe.py::_spawn_claude`).
   Both pass `mcp_config=None` (`src/precis/workers/job_types/fix_gripe.py::_spawn_claude`, `src/precis/workers/job_types/diagnose_gripe.py::_spawn_claude`), so no `--mcp-config` is
   rebased in (`src/precis/workers/executors/agent_container.py::_rebase_mcp_config`), no `precis serve` starts, and the variable has no reader.

**What they can call.**
- The baked `precis serve` (`docker/agent-mcp.json`) serves the four tools under the process's
  `PRECIS_MCP_PROFILE`.
- A `write:none` envelope denies every write verb (`src/precis/workers/envelope.py::denied_verbs`, pinned at
  `src/precis/workers/executors/agent_container.py::container_env`) and runs as DB role `agent_ro` (`src/precis/workers/envelope.py::db_role`, pinned at `src/precis/workers/executors/agent_container.py::container_env` (`PRECIS_MCP_DB_ROLE`),
  enforced per transaction at `src/precis/workers/executors/agent_container.py::container_env` (`PRECIS_MCP_DB_ROLE_ENFORCE`)). Writes are refused by Postgres.
- Other envelopes run as `agent_rw`, with `delete` denied for `write:scoped`.
- Run-context keys that cross into the container: `src/precis/workers/executors/agent_container.py::RUN_CONTEXT_ENV_KEYS`.

**What the gate judges differently.** Nothing at the gate. A stdio-served call is not the owner whatever
its source (`src/precis/principal.py::holds_owner_authority`). The variable changes two other things:
- The in-process write principal. `worker:agent-container` replaces `worker:<job>`/`worker:cli` only when
  no job source crossed in (`src/precis/principal.py::current`).
- The legacy `is_owner` verdict. It still reads `agent-container` as the owner (unknown name,
  `src/precis/todo/guards.py::is_owner`), the same as the unset value before.

**Chains that depend on a now-refused call.** None found:
- review runs `write:none`.
- fix_gripe and diagnose_gripe have no MCP.
- halt_heal clears halt keys in code from the model's verdict, not through a tag call
  (`src/precis/workers/job_types/halt_heal.py::_supervise`).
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
