# `deploy/` — portable cluster provisioning

This tree ships **with** precis-mcp and knows how to stand up and redeploy a
precis cluster on any set of hosts. It is deliberately **cluster-agnostic**:
nothing here names a real machine, address, or secret. Everything specific to
*your* cluster lives in a small local overlay that this repo never sees.

Design-of-record: gr690514 (gr690514)
(open scope; shipped portion in the `precis.workers` docstring + git history). This directory is **slice 12a** —
the repo rationalization, **complete since 2026-07-19**: `scripts/deploy` runs
from this tree by default, and it is the authoritative deploy path. The only
per-cluster piece is the gitignored local overlay (`deploy/inventory/` +
`deploy/.vault-pass`).

## Choose services for an installed worker

Use `worker.yml` to check a single worker unit on Linux or macOS. It does
not run the cluster bootstrap. The host needs its existing deploy account,
database connection and pgpass. Use an isolated queue for a trial.

Stage a new release on each target platform. The wheelhouse contains the
host wheel, installed job providers and their dependencies, with every
version and SHA-256 pinned in `requirements.txt`. From the release tree,
run the following as the deployment account in a writable release directory.

```sh
scripts/stage-worker /path/to/python3.13 /path/to/wheelhouse /opt/precis/worker/releases/example/venv
```

Each install needs a fresh path. Staging uses local wheels, checks the
installed dependencies and validates idle mode. It leaves service units alone.

Copy `deploy/inventory.example/worker.yml` to a private overlay. Use the same
host names as the cluster inventory, a password-free DSN and the new venv.
Set `precis_worker_services` separately for each machine.
The existing Linux unit uses `/var/lib/precis` for state and reads pgpass
from the deploy account's home. Override `precis_worker_home` and
`precis_worker_pgpass` in the overlay for a different layout.

| Selection | What runs alongside the heartbeat |
|---|---|
| `[]` | Nothing |
| `[derive]` | Consume queued Content vectors, keywords and summaries on a copied database |
| `[wake_runner, sweeper]` | Wake and maintenance passes |
| `[embedder]` | Local embedding service configured by the existing embedder role |
| `[llm_task, draft_turn]` | Short tasks and Drafts editing share one local inference slot |
| `[draft_docx]` | Drafts Word export on a worker with Pandoc 3 |

Add the desired Drafts jobs to each host's existing list. Install the optional
`precis-draft` plugin and `precis-corpus` reader on those workers and register
the Drafts database module first.
For `draft_turn`, set `precis_worker_llm_model` and `precis_worker_llm_port` to the
existing loopback model server. The play sets `PRECIS_DRAFT_LOCAL=1` and
`PRECIS_DRAFT_LOCAL_ONLY=1`. The heartbeat checks the exact model and advertises
one `llm_task` slot even if both jobs are enabled. The separate `draft_docx` slot
requires the plugin's Pandoc check to pass. On grouped installations, set
`precis_draft_workspace_group` to the same group ID used by the submitting app.
The Load overlay must offer the configured local model by name, alias or
`local-model` with local billing. Local-only requests show a retry option when
the model is busy. Other deployments that defer model requests need a
`wake_runner` in the cluster.

For `derive`, set `precis_worker_embedder_url` to a reachable endpoint.
It defaults to the local HTTP service on port 8181. Configure the summary
model route on machines that take this work. The worker checks the copy
ledger before it claims work. Selecting `embedder` starts the local model
service and requires the existing `worker-embedder.json` and embedder runtime.
Choose both names if the same machine should serve and consume embeddings.

From `deploy/`, inspect the installed plan on each assigned machine.

```sh
ansible-playbook -i inventory/hosts.yml -i /private/worker.yml worker.yml
```

The default play runs `precis worker --profile all --show-services` as
`deploy`. It validates registered names and prints selected jobs, executor
passes and suspensions without opening the queue. For assigned jobs,
`PRECIS_NODE` and the heartbeat identity (`PRECIS_HOST_NAME`) must match.
The play sets both to the inventory name. At runtime a zero service
priority can pause new claims. A positive priority cannot add a job to the
machine's list. Suspending a job blocks fresh starts while the assigned
worker continues to monitor its running jobs. Removing it from the list
also stops monitoring and cancellation on that worker. Drain assigned
jobs before changing the list and restarting the worker.

For an approved change, drain the previous worker first. Run the same play
with `--limit maple -e precis_worker_activate_host=maple` to replace the single
`com.precis.worker` or `precis-worker.service` unit on that host. Keep its old
venv and assignment until verification. To reverse, drain the new worker
and reapply the previous unit and release. A separate cluster redeploy that
manages this same unit can replace the selection.

### Session and dashboard

On the private session service set `PRECIS_JOB_RUN=1` and
`PRECIS_JOB_LLM_ONLY=1` against the migrated queue. This limits new jobs to
`llm_task` and enables `get {"path":"job/get","id":"/workers"}` for unscoped
sessions on that service. Keep the session behind the authenticated proxy.
The `precis-web` Jobs plugin uses its own read-only database role.
It does not need a worker account or a new MCP listener.

### Local prompt jobs

Assign `llm_task` to workers with a local OpenAI-compatible inference
server. Set `precis_worker_llm_model` to an exact ID from
`http://127.0.0.1:8000/v1/models` and `precis_worker_llm_port` to the
local port, here `'8000'`. Keep existing services on each machine.
Workers without a model can keep an empty list or other assignments.
For servers that support `chat_template_kwargs.enable_thinking`, set
`precis_worker_llm_disable_thinking: true` to reserve the short output
budget for the answer. Other servers receive only the standard request fields.

The offline plan checks the port and model settings. At runtime a heartbeat
offers one `llm_task` slot only while the configured model appears in the
local catalogue. A missing model, failed probe, suspension or removed
assignment withdraws the offer. Use `precis llm-task workers` to inspect
fresh assignments and capacity. A busy worker can still accept queued work.
The catalogue cannot guarantee a successful generation. Verify each new
host with a small prompt using `precis llm-task submit td123 --host maple`
and inspect the returned job with `precis llm-task get jo456`.

The worker calls loopback directly with a 90-second read timeout. A server
failure or truncated reply fails the job. Inspect its card before resubmitting.
Drain before changing the assignment. An outstanding pinned job waits for
that host even if other machines have free slots.

### Task activity

The owner can open **Todos → Log** for a todo or gripe. Workers capture
task exchanges only for `llm_task`, `llm_ro` and `llm_code` while they hold
a live claim on a run with a live task parent. Each attempt keeps its own
masked exchange in `job.run.data.task_log`. It shares the run's retention.
Do not pass that field to subsequent jobs or include it in diagnostics.

The local worker records the submitted prompt and any visible response,
including requested tools. It still accepts only a complete text answer
and never runs a requested tool. Flow sessions use structured CLI events
to record the task input, visible replies and text tool calls and results.
The projection excludes private instructions, reasoning, unverified
comments and whole review bundles. Credential reads and unscoped search
results are withheld. A single record lookup also needs permission to
open its source in the browser. Masking catches recognized secrets only.
Keep queue access restricted. Capture is optional and skips lost claims,
cancelled work and unavailable storage.

## Fresh cluster from zero

1. Copy `deploy/inventory.example/` → your private overlay per
   ["Setting up the overlay"](#setting-up-the-overlay-operator) below; fill
   in hosts + `all.vars` + the `precis_capabilities` map
   (`topology.example.yml`); encrypt `vault.yml` with `ansible-vault`
   (key list: `inventory.example/group_vars/all/vault.yml.example`).
2. `ansible-playbook bootstrap-macos.yml` — once per fresh macOS node, over
   LAN.
3. `ansible-playbook bootstrap-tailscale.yml --ask-vault-pass` — once; after
   this, everything runs over Tailscale.
4. `ansible-playbook site.yml` — full converge; imports the numbered
   playbooks in order.
5. Ongoing code pushes: `scripts/deploy [ref]` (wraps `redeploy-precis.yml`;
   ping-gate + report — see ["Canary-staged deploys"](#canary-staged-deploys-opt-in)).
   `/go` does not use the bare form: `scripts/release` cuts `release/r<N>`
   and `scripts/round deploy` deploys that exact CI-green head `--pinned`;
   a local full-gate ship deploys its **gated sha**,
   `scripts/deploy "$(cat .ship-sha)" --pinned`. Bare `scripts/deploy`
   resolves the branch name `main` at deploy time, so a sibling `/qland`
   landing between the gate and the deploy substitutes an ungated tree.
   `--pinned` says the target is deliberately behind `origin/main`: it drops
   that leg of the rollback guard only, keeps the currently-deployed-sha leg,
   and refuses when no deploy-state marker exists. The pin is a **one-shot
   token**: while an unconsumed `.ship-sha` sits in the worktree, any other
   target is refused (bypass with `--ignore-pin`, or `--force-rollback`), and
   a successful deploy of that sha removes the file. So a bare `scripts/deploy`
   keeps working everywhere except the one window where it would be wrong.
   Inside the nightly backup window (`roles/backups/defaults/main.yml`,
   00:30–04:30 UTC) a deploy that adds a migration relative to `origin/prod`
   is refused — the pg_dump would block its DDL — and a code-only deploy
   warns and proceeds; `--ignore-backup-window` overrides
   (`docs/runbooks/migration-deploy-window.md`).

   The cluster deliberately leaves `PRECIS_AUTO_MIGRATE` off: the deploy
   runs `precis migrate` itself, once, from the gateway
   (`playbooks/07-precis-migrate.yml` → `roles/precis_web/tasks/migrate.yml`),
   before any play restarts a daemon onto the new code — a failed migration
   ends the run there and `origin/prod` does not move (r36, gr488897;
   order pinned by `tests/test_deploy_play_order.py`). A long migration must
   not kick off inside N racing daemons (the 0077/0078 db-thrash
   lesson). The startup schema gate is still armed — a daemon that finds
   pending migrations refuses to boot until the migrate step lands, and
   a host running an *older* build against a migrated DB warns and keeps
   running, which is what makes mid-deploy mixed versions safe. A
   read-mostly client of the same DB that must not lose service in that
   window (the session MCP, `deploy/mcp-http/`) sets
   `PRECIS_SCHEMA_GATE=warn` instead — it boots onto the behind-schema DB
   with a loud warning rather than refusing, and never migrates.

   Two refs on origin publish where a commit has got to; nobody commits to
   either, the scripts move them (`scripts/lib/env-pointers.sh`):

   | Ref | Means | Moved by |
   |-----|-------|----------|
   | `main` | landed, possibly untested | a land |
   | `gated` | last sha with a full green gate or CI verdict | `scripts/ship`, on green; `scripts/round deploy` |
   | `prod` | what the cluster runs | `scripts/deploy`, on success |

   Both are fast-forward only; `prod` goes backward only under
   `--force-rollback`. `prod` ahead of `gated` means the cluster runs code no
   gate has passed (a `/qgo`). Moving a ref is best-effort — a refused push is
   a warning, and the local `.ship-sha` / deploy-state marker stay the guards'
   inputs.

   The same deploy step also moves the **prod clone** the shared session MCP
   serves (`env_prod_checkout_sync` — see `mcp-http/README.md` for how the
   server mounts it). The clone's path is derived as the sibling `-prod` of
   the checkout's repo (`<dirname of git common dir>-prod`); set
   `PRECIS_PROD_CHECKOUT` when deploying from a second checkout whose
   sibling is not the served clone. A resolved clone left behind the
   deployed sha fails the deploy's runtime confirmation; a path that
   resolves to nothing warns on stderr.
6. App secrets: once the web role is up, load API keys via the `/secrets`
   page or `precis secret set` — **not** the ansible vault (scope boundary:
   `inventory.example/group_vars/all/vault.yml.example`).

## The three layers (by rate-of-change)

| Layer | Lives in | Changes | Public? |
|-------|----------|---------|---------|
| **Provisioning recipes** — roles + playbooks | `deploy/roles`, `deploy/playbooks` | rarely | ✅ yes (this tree) |
| **Placement overlay** — which host is what, network facts, secrets | `deploy/inventory/` (local) | per-cluster | ❌ **never** |
| **Runtime discovery** — what's actually installed, live prio | the worker + `service_config` in the DB | continuously | n/a |

Roles reference **inventory variables and capability groups**, never a literal
hostname or IP — so the recipes are the same everywhere and only the overlay
differs.

## Runtime topology (what runs where)

- **One collapsed worker per host.** Every host runs a single
  `precis worker --profile all` unit (union of the historical `system` +
  `agent` rotations), rendered by `playbooks/20b-precis-worker-collapsed.yml`
  through the `service_unit` role (one abstract spec → launchd plist or
  systemd unit; imported by `site.yml` + `redeploy-precis.yml`). The split
  system/agent units are retired (`retire-split-agents.yml`); the legacy
  playbooks `20-precis-worker.yml` / `37-precis-worker-agent.yml` stay on
  disk as per-host rollback, no longer imported. Profile is pass
  *ownership* only — the live on/off switch is the `service_config` row,
  not a plist env flag (see below).
- **Compute-lane exception (GPU nodes).** Each `compute`-group host (the DGX
  twins; the `inference` group is empty — its GPU node was permanently
  retired from cluster duty 2026-08-29 via
  `playbooks/retire-node-precis-units.yml`) runs
  one extra tiny worker alongside its collapsed/heartbeat unit:
  `precis-worker-compute.service`, `--only job_ssh_node`, polling every few
  seconds (`playbooks/43-precis-worker-compute.yml`). The collapsed worker's
  `run_loop` is a strictly-serial round-robin, so a slow pass starves
  `job_ssh_node` — the submit/poll executor driving every node-pinned
  detached GPU job — down to ~1 claim per multi-minute rotation. Safe
  alongside the collapsed worker: claims are `FOR UPDATE SKIP LOCKED` and
  the capacity-1 `gpu` resource slot still serializes GPU compute; distinct
  `PRECIS_PROCESS=precis-worker-compute` identity in `worker_logs`.
- **Agent-lane placement.** `job_claude_inproc` / `quota_check` claim only
  where OAuth + `PRECIS_MCP_CONFIG` exist (the gateway); minting is
  cluster-wide. The opus reviewers fire via fleet-wide scheduler leases,
  with eligibility (`PRECIS_STRUCTURAL_REVIEW` / `PRECIS_DEEP_REVIEW`)
  scoped by the collapsed-unit template to the gateway + inference hosts;
  `dream_agent` / `anki_sync` are host-pinned cadences on the gateway.
- **No standalone thin timers.** The old heartbeat/cron/watch/dream/anki
  launchd+systemd timers are retired (`retire-thin-timers.yml`); recurring
  work rides the worker's own `scheduler` pass, and the per-host heartbeat
  is a worker pass + dedicated thread (`src/precis/workers/heartbeat.py`).
- **Enable-flag lifecycle.** Live run control is `service_config`
  (`precis service prio|model|seed|clear|list`). Worker roles run
  `precis service seed` (INSERT-if-absent) before stripping a retiring
  `PRECIS_*_ENABLED` plist flag, so a cutover is behaviour-preserving and a
  console override set after first-seed survives every later redeploy.
- **Secrets discipline.** Deploy-run daemons render password-free
  `postgresql://…` DSNs; libpq resolves the password from `~/.pgpass` (the
  `pgpass` role). Documented in-template exceptions: env vars a third-party
  tool reads directly as a raw password (not a libpq DSN). Agentic daemons
  resolve the Claude Code subscription OAuth token (`CLAUDE_CODE_OAUTH_TOKEN`)
  env → vault → `~/.secrets/pw/`. For the credential sources and prefixes,
  see [credential rotation](../docs/runbooks/rotate-agent-rw-credential.md#claude_code_oauth_token).
- **Bounce discipline.** Roles use the idempotent `launchctl load -w`
  (no-op when loaded); a real reload-with-new-env fires only via each
  role's `notify` handler through the shared `tasks/reload_launchd.yml`.
  `scripts/restart-worker-and-watch` picks `launchctl kickstart -k` vs
  `systemctl restart` per host OS.
- **CPU fencing.** Spawned job containers splice `container_limit_flags()`
  (`PRECIS_JOB_CPUSET` / `PRECIS_JOB_CPU_SHARES`; a container doesn't
  inherit the worker's `nice`); systemd inference units carry matching
  `Nice`/`CPUAffinity`, macOS plists `Nice`/`LowPriorityIO` (worker plists
  stay `ProcessType=Interactive` for jetsam).
- **Deploy cadence.** A fix only helps once deployed — a spin-loop /
  ref_events alert spike on prod usually means "redeploy" (check the
  deployed sha under the deploy user's `~/.cache/uv/git-v0/checkouts/`),
  not a new bug.

## Canary-staged deploys (opt-in)

`scripts/deploy` runs one `ansible-playbook redeploy-precis.yml` pass against
the whole fleet by default — every health probe in the playbook is
`failed_when: false`, so the in-run convergence assert is the only hard gate.
Set `PRECIS_DEPLOY_CANARY=<ansible-host-name>` (e.g. `scheduler`, the least-
special collapsed-worker host) to stage that rollout instead: the target sha
is resolved once (`git ls-remote`, the same resolution the playbook's own
step-0 pin does) and pinned via explicit `-e precis_worker_git_ref=` /
`precis_web_git_ref=` / `precis_embedder_git_ref=` on **both** phases below —
an explicit `-e` beats the playbook's step-0 `set_fact` pin, so a `main` that
moves mid-rollout can't split the two phases onto different commits.

1. `ansible-playbook redeploy-precis.yml --limit <canary>` — the canary only.
2. Verify: poll `scripts/prod-psql` for the canary's `host_heartbeat` row —
   green once `ts` is newer than when phase 1 started *and* under 120s old
   (the deployed worker came up and is heartbeating on the new code), timeout
   `PRECIS_DEPLOY_CANARY_TIMEOUT_S` (default 300s). A `scripts/prod-psql`
   failure during the poll is treated as red (fail closed), same as a timeout.
3. Green → `ansible-playbook redeploy-precis.yml --limit 'all:!<canary>'` — the
   rest of the fleet, same sha pins. Red → abort non-zero **before** touching
   the fleet, with a loud mixed-state warning (canary on new code, fleet on
   old) and a rollback line (`scripts/deploy` from the previous sha with
   `PRECIS_DEPLOY_CANARY=<canary>`, which targets just the canary).

`PRECIS_DEPLOY_CANARY_DB_HOST` overrides the `host_heartbeat.host` value
polled in step 2, for the rare case where it differs from the ansible host
name (fqdn vs short, or a custom `precis heartbeat --host`) — default is the
canary name itself. Unset (the default), `scripts/deploy` is byte-identical
to the single-pass behavior above; no inventory group, no playbook change —
the host comes from the env var.

## Deploy fault tolerance and scoping

The reachability ping partitions its failures instead of aborting on any
one host: hosts outside the serving-critical set — the `data` (DB/pgbouncer)
and `gateway` (web/MCP) inventory groups — that are down are skipped
automatically with a loud WARNING and recorded in the shared
`precis-deploy-skipped` file with the sha they still run. `scripts/round
status` shows the laggards; the next deploy or `scripts/round deploy
--catch-up` installs them. A non-critical host that drops *during* the
playbook is marked skipped the same way and the deploy completes; a
critical host down, before or mid-run, still aborts. `PRECIS_DEPLOY_SKIP_HOSTS`
keeps working and lands in the same record.

Inside the playbook a failed or unreachable host is dropped for the rest of
the run and the other hosts' plays continue: no play sets `any_errors_fatal`
(except the migrate-first play), `max_fail_percentage` or `serial`. Ansible
still ends the whole run when every host of one play's batch fails — r36:
play 43 failed on both compute hosts and play 38 never ran — so each play
that targets only lane hosts (20c, 43, 34, 35, the orphan sweep) lists the
gateway as an isolation anchor that leaves in its first pre_task.

`scripts/deploy` moves `origin/prod` and the deploy-state marker only when
the playbook output carries `PRECIS_DEPLOY_MIGRATED` (the migrate-first play
passed) and `PRECIS_DEPLOY_COMPLETE` (the gateway reached the last play) and
every critical host is clean in the PLAY RECAP. The recap alone cannot tell a
finished run from one ansible stopped early: hosts it never reached read
`failed=0`. A finished run with non-critical hosts behind is a partial
success — they are recorded for `scripts/round deploy --catch-up`; a run
missing either line moves nothing and records nothing.

The controller also scopes work: it diffs the deploy-state marker sha
against the target and passes `--skip-tags` for the optional imports in
`redeploy-precis.yml` whose inputs the change did not touch (`pythonorg`,
`agentimg`, `tts`, `asa`, `codetask`, `sandbox`). A precis-code-only change
runs install+bounce plus the sha-baked artifacts — not the interpreter or
Dockerfile-hash-keyed plays. Unknown/unmapped paths, a missing marker, an
overlay change, or lagging hosts all fail safe to a full run;
`PRECIS_DEPLOY_ROLE_SCOPE=0` forces one.

`redeploy-precis.yml` is the only playbook the controller runs, so a merged
fix to a role none of its imports renders (`backups`, `monitoring`,
`pgbouncer`, …) reaches `origin/prod` without reaching a host. After every
deploy the controller diffs the marker→target range for
`deploy/roles/<role>/` and `deploy/playbooks/<pb>` changes and prints an
ADVISORY line naming the numbered playbook to run by hand for each one the
rollout did not render (a role no playbook names is reported as `no
playbook`, never dropped; a role rendered only through another role's meta
`dependencies` — e.g. `asa_common` via `asa_bot` — maps to the parent's
playbook). Advisory only: it never fails a deploy. Running the other
playbooks automatically is deliberately not done — see
`docs/backlog/deploy-renders-only-precis-roles.md` — with two exceptions:
the asa bridges and the db-role/userlist slice. `32-asa-code-refresh.yml`
(an import of `redeploy-precis.yml`, so already inside the rollout) renders
the `asa_bot`/`asa_slack` roles when their inputs differ from the gateway's
last verified config checkpoint (gr636361). A gateway without a checkpoint
renders both roles when the ASA play runs. `scripts/deploy` itself runs
`playbooks/02-postgres.yml --tags roles` (logins, passwords, grants and the
pgbouncer userlist through a SIGHUP reload — the tag can never reach
postgresql.conf, pg_hba or a restart handler) before the migrate-first
play whenever the overlay hash moved since the last recorded deploy, or the
overlay's merged vars declare `precis_db_own_cutover_done: true` and the
deploy-state marker carries no `roles_synced=1` stamp — the stamp is
written by the same success write that records `overlay=`, and carries
forward only while the hash does not move (gr583700, r241). To run the
same slice by hand, from the main checkout's `deploy/` dir:
`ansible-playbook playbooks/02-postgres.yml --tags roles`.

Hand-run playbooks: every role that pip-installs precis-mcp refuses when its
`*_git_ref` is unset (gr489462 — a "main" default crash-looped the workers
twice on 2026-10-15). Run leaf plays via `scripts/host-ops/play` (pins all
three refs to `origin/prod`) or pass the refs explicitly, e.g.
`-e precis_worker_git_ref=<sha> -e precis_web_git_ref=<sha>
-e precis_embedder_git_ref=<sha>` (`-e asa_git_ref=<sha>` for the asa
plays).

## A stdio MCP server gets only its `env` block

Claude Code spawns a stdio MCP server with just the `env` block of its mcp
config, not the parent `claude -p` environment. A var set on the claude
process reaches the MCP server only through an explicit passthrough entry,
`"VAR": "${VAR:-}"`, in `deploy/roles/asa_bot/templates/claude_mcp.json.j2`
(rendered by the `asa_bot` role via `32-asa-code-refresh.yml` when the
gateway needs a config render, or by running `31-asa-bot.yml` by hand). The template passes
`PRECIS_CURRENT_AGENTLOG`, `PRECIS_CURRENT_SOURCE`, `PRECIS_CURRENT_MODEL` and
`PRECIS_ACTING_USER`. `PRECIS_CURRENT_TODO`, `PRECIS_WORKSPACE` and
`PRECIS_KINDS_DISABLED` are not passed through, so subprocess-spawned agents (dream, `claude -p` plan ticks)
do not see them; in-process ticks use the `inproc_context` ContextVar instead.

## claude runs as a non-admin user on mac workers

Ruling (Reto 2026-10-26): on a macOS worker node that runs `claude` in-proc
(the collapsed `precis worker` daemon spawning `claude -p`), claude must run
as a dedicated **non-admin** user — never as the admin `deploy` user —
mirroring the `hermes` daemon-user pattern on the gateway (no `admin` group,
no `/etc/sudoers.d` entry). Linux nodes are unaffected — they use the
containerized `job_claude_docker` lane, and the `claude_code` role refuses
`claude_run_user` there.

Setup, per mac worker:

1. In the worker's `host_vars` set `claude_run_user` plus a pinned
   `claude_run_uid` (`claude_run_gid` defaults to the uid,
   `claude_run_shell` defaults to `/bin/zsh` so `sudo -iu <user>` works).
2. Deploy (`scripts/deploy`, or by hand `playbooks/10-hardening.yml` for the
   sudoers line plus `playbooks/29-claude-code.yml` — site.yml and
   redeploy-precis.yml both order these before the worker-unit render). The
   `claude_code` role creates the user, renders
   `/opt/precis/bin/claude-run-user` (a `sudo -n` re-exec shim — the ONE
   grant lives in deploy's own sudoers file, whose Cmnd-scoped `env_keep`
   is the allowlist carrying claude's auth and tick-context vars only: no
   DB creds, no vault vars), and **fails the deploy** if the user is in
   `admin` or has any sudo grant. The role also refuses `claude_run_user`
   on a gateway-group host: that worker binds `PRECIS_MCP_CONFIG`, and a
   stdio `precis serve` child spawned as the run user would have no
   `~/.pgpass` and no DB env. The worker units' env then points
   `PRECIS_CLAUDE_BIN` at the wrapper, so every in-proc `claude` spawn
   drops privileges.
3. One-time login as that user: `sudo -iu <user>`, then `claude` (device
   flow → `~<user>/.claude/.credentials.json`). The env-token path
   (`CLAUDE_CODE_OAUTH_TOKEN`, injected by `ensure_oauth_token` and passed
   through the wrapper's allowlist) still works too — the login is the
   fallback.
4. Clear the triage breaker's blocked flag so it retries under the new
   user: `scripts/prod-precis service clear <node> gripe_triage`.

## The secret boundary (read before you commit)

precis-mcp is a **public** repository. A commit that leaks the real cluster's
Tailscale IPs, LAN addresses, node hostnames, or the encrypted vault is
**irreversible** — a public git push is forever, even after a later delete.

Therefore:

* **`deploy/inventory/`** — your live overlay (real `hosts.yml`,
  `group_vars/all/vault.yml`, `.vault-pass`, …). It is **gitignored** and
  local-only — real files in the main checkout's `deploy/` (no symlink). It is
  **never** committed and is **skipped** by the leak-gate.
* **`deploy/inventory.example/`** — the scrubbed template that documents the
  overlay's *shape* using RFC-5737 documentation addresses and placeholder
  node names. This **is** tracked, and it must stay scrubbed.
* **`tests/test_deploy_tree_no_secrets.py`** — the leak-gate. It runs in the
  normal `scripts/ship` pytest gate and fails the ship if any tracked file
  under `deploy/` contains a real IP (the Tailscale CGNAT range or the private
  LAN range), a real node hostname, the tailnet name, or an ansible-vault
  blob. A secret can never reach a push because it can never get past the gate.

## Setting up the overlay (operator)

Put your private overlay as **real files** in the **main checkout's** `deploy/`
(both paths are gitignored, so they never reach the public repo — no symlinks):

```sh
# one-time, in the MAIN checkout (not a worktree):
cp -R /path/to/your/private/inventory   deploy/inventory
cp    /path/to/your/private/.vault-pass deploy/.vault-pass
chmod 600 deploy/.vault-pass
```

`scripts/deploy` is install-from-tree by **default**. It resolves the overlay
symlink-free and checkout-independently: it uses **this** checkout's
`deploy/inventory` if present, otherwise falls back to the **main checkout's**
`deploy/inventory` (found via `git --git-common-dir`), or `$PRECIS_OVERLAY_DIR`.
So a deploy works from any worktree — `/go` ships+deploys from one — with the
overlay stored in exactly one place and no per-worktree secret copies.

If `deploy/inventory` is itself a git repo with a remote named `deploy-helper`
(a *private* mirror of the overlay — never this public repo), `scripts/deploy`
and `scripts/host-ops/play` reconcile the two before rendering: fetch,
fast-forward when behind, push when ahead, refuse on divergence or uncommitted
edits (`PRECIS_DEPLOY_ALLOW_OVERLAY_DRIFT=1` renders the local copy as-is
once). `scripts/overlay-sync status|commit|push|log|diff` operates that repo
from any session. A plain directory is left alone. Details:
`docs/runbooks/cluster-overlay-sync.md`.

### Fix-lane deploys

The factory's `release_deploy` job runs `scripts/release --deploy-only` as the
`deploy` user in the gateway's fix-lane checkout
(`precis_fix_repo_dir`, default `/Users/deploy/precis-fix-repo`), which has no
overlay of its own. Set `precis_fix_lane_deploys: true` (with
`precis_fix_lane_enabled`) in the gateway's host_vars and the
`precis_worker_agent` role places, on every play, from the controller:

- the overlay at `deploy/inventory/`. After 20b copies the controller's
  files, `20k-precis-fix-lane-overlay.yml` refreshes a private bare mirror
  at `deploy/.overlay-mirror.git` from the controller overlay's Git `main`
  branch (a bundle carries history across the connection; the fetch is
  forced so a rewritten controller main cannot wedge later deploys) and
  installs a clean clone of it with the remote named `deploy-helper`
  (gr772444). The mirror lives in the deploy user's own home because a
  shared helper in another login's home fails git's dubious-ownership
  check for the deploy user — on the clone and on every release-time
  overlay-sync fetch. See
  [cluster overlay sync](../docs/runbooks/cluster-overlay-sync.md).
- the vault key (the sibling path `scripts/deploy` passes with the overlay) as `deploy/.vault-pass`, 0600;
- the prod DSN into `~deploy/.secrets/pw/PRECIS_DATABASE_URL`, 0600 (what
  `scripts/round` looks for);
- the controller's `~/.ssh/cluster` (and `.pub`) into `~deploy/.ssh/`.

All secret-bearing tasks are `no_log`. The play must run through
`scripts/deploy` (the paths are its extra vars). **Authority:** with these
files the deploy account holds the same deploy authority as the operator:
it can decrypt the vault and reach every node. It is off by default; an
overlay edit or key rotation lands on the next deploy, nothing is hand-copied.

> **Back up `.vault-pass`.** It is the only key to the ansible-encrypted
> `vault.yml`; it has no git history and no remote. Keep a copy in your password
> manager — if the main checkout is lost, the vault is unrecoverable without it.

## Sharing the overlay between operators

When more than one operator drives deploys, sync `inventory/` through a
**private git repo on shared cluster infra** (a bare remote on the NAS or a
node you both SSH to — never GitHub; a public push of real IPs/hostnames is
irreversible), and distribute `.vault-pass` **out-of-band** through 1Password.
Ciphertext (the already-vault-encrypted `vault.yml`) lives in git; the plaintext
key that unlocks it never does — so an exposed remote alone can't decrypt the
vault.

The overlay repo is laid out to match `scripts/deploy`'s resolution: its root
holds `inventory/` (what `$PRECIS_OVERLAY_DIR` points at) with `.vault-pass`
as `inventory/`'s sibling.

```sh
# 1. Create the bare remote once, on a host you both SSH to:
ssh node-gateway 'git init --bare ~/precis-overlay.git'

# 2. Operator with the live files seeds it:
mkdir ~/precis-overlay && cd ~/precis-overlay
cp -R /path/to/main/deploy/inventory ./inventory   # NOT .vault-pass
git init && git add -A && git commit -m 'cluster overlay'
git remote add origin node-gateway:precis-overlay.git
git push -u origin main

# 3. Each operator points deploys at the clone (shell profile):
git clone node-gateway:precis-overlay.git ~/precis-overlay   # 2nd operator
export PRECIS_OVERLAY_DIR=$HOME/precis-overlay/inventory

# 4. Each operator drops the key from 1Password (out-of-band, once):
#    → ~/precis-overlay/.vault-pass
chmod 600 ~/precis-overlay/.vault-pass
```

Thereafter `git pull` in `~/precis-overlay` is the whole sync. `.vault-pass`
changes only on a vault re-key — hand it over through 1Password, not the repo.
(The second operator also needs `~/.ssh/cluster`, the deploy key `ansible.cfg`
references — likewise shared out-of-band, not here.)

## Migration status

Populated so far:

- [x] leak-gate (`tests/test_deploy_tree_no_secrets.py`)
- [x] gitignore + `deploy/inventory.example/` scrubbed template
- [x] portable roles — all through the gate; `litellm` was never carried
      into this tree and its `06-litellm.yml` retired 2026-07-26 (below)
- [x] portable playbooks (56 in `playbooks/`) + `redeploy-precis.yml` +
      `site.yml` + `run-*.yml` + `bootstrap-*.yml` + `ansible.cfg`
- [x] `scripts/deploy` install-from-tree is the **DEFAULT** (2026-07-19); roll
      back to the legacy checkout with `PRECIS_DEPLOY_FROM_TREE= scripts/deploy`
- [x] top-level `tasks/reload_launchd.yml` carried (the shared safe-launchd-reload
      include every persistent-daemon handler pulls via `role_path/../../tasks/`)
- [x] `service_unit` role — §15h's multiplatform launch-unit abstraction (one
      abstract spec → launchd plist **or** systemd unit). Dark: no playbook
      includes it yet. `roles/service_unit/examples/collapsed-worker.yml` is
      the authored single-collapsed-worker spec (slice 10; the Phase-2 window
      swaps the four hand-written worker plists for this one delegation, and
      the retired `PRECIS_*_ENABLED` flags → `service_config.prio`)
- [x] Phase-2 drift carried in (2026-07-19): `precis_worker_agent` role
      (run-as deploy + colima autostart + Linux/systemd review-worker branch +
      container-executor env + autocatpath route), `playbooks/37` (`+inference`),
      `site.yml` (retire imports 30/39), new `playbooks/retire-thin-timers.yml`.
- [x] `ansible --check` rehearsal against the wired overlay: both trees resolve
      the same 4-host plan; the `precis-worker-agent` play converges — the only
      delta is scrubbed **comment** text in the inference node's rendered systemd
      unit (zero functional directives differ); self-heals on the first deploy.
- [x] overlay var aliases added (`~/work/cluster/inventory`, slice-12a commit):
      `postgres_host`/`gateway_host` + `nas_*` over the `finnmaccool_*` facts —
      additive, both trees resolve identically. (Full `finnmaccool_* → nas_*`
      *rename* still deferred to when the legacy tree is deleted.)
- [x] retired `06-litellm.yml` + its `site.yml` entry (2026-07-26, the central
      `:4000` proxy teardown) — the `litellm` role itself was never carried
      into this in-repo tree (only referenced by name), so there was nothing
      to `git rm` there.
- [x] **switched** (2026-07-19): default flipped + a full tree-deploy landed
      green on all 4 nodes and was health-verified (Phase-2 scheduler live).
- [x] **demoted** (2026-07-19): `~/work/cluster` retired; its roles/playbooks are
      the in-repo `deploy/` tree. The overlay (real `inventory/` + `.vault-pass`)
      moved into the main checkout's `deploy/` as gitignored files, resolved from
      any worktree via the `git --git-common-dir` fallback in `scripts/deploy`.

Overlay variables the portable roles expect (define these in your local
`deploy/inventory/`): `postgres_host`, `gateway_host`, `nfs_server`, plus
`nas_host` / `nas_mount_base` / `nas_nfs_export` / `nas_mount_name` and the
`precis_capabilities` map. The `deploy/inventory.example/` templates show
every one.
`gateway_host` also feeds code: the precis_web migrate step writes it to the
`cluster.gateway_host` setting (`PRECIS_GATEWAY_HOST`), which the sandbox
exclusion, the SMALL-band pin and the gateway-pinned cadences read.

The cluster share's move to the NAS (me695259)
adds optional ones, all dark while unset: `nas_lan_ip` / `nas_lan_name` (the
NAS's `/etc/hosts` line), `nas_cluster_export` and `nas_dbbackup_export` (its
two shares), `cluster_share_on_nas` (the cutover flag for `nfs_client`; leave
it false until the cutover window), `science_container_user` (`docker run
--user` for dft/fold/retrosynth) and, in the DB node's host_vars,
`host_local_root`. The NAS host-key pin check (gr513894) reads `nas_ssh_port`
(the TOS sshd port, non-standard) plus the `nas_hostkey_sha256_ed25519` /
`nas_hostkey_sha256_ecdsa` pins — operator-set fingerprint values that live
in the overlay only; `monitoring_nas_hostkey` turns on the hourly probe. Scripts root runs install to `ops_script_dir`
(`group_vars/all.yml`), never under `shared_mount`.

Never bulk-copy from the private checkout: move one file, run the gate, commit.

## Mount absence alert membership

Hung and full mount alerts inspect filesystem metrics wherever they appear.
Absence alerts require explicit inventory groups: `nfs_mount_hosts` for
`/mnt/cluster`, and `nas_mount_hosts` for `/mnt/archive/botshome`. Leave these
groups absent or empty unless the listed hosts keep the corresponding mount
continuously active; idle autofs clients legitimately have no filesystem series.
`nfs_mount_hosts` must be a subset of `nfs_clients`; server and non-client entries
are excluded when rendering. macOS NFS servers expose `/mnt/cluster` as a symlink
to their export, so a healthy server has no filesystem metric for that path.

No explicit membership means no absence rule, rather than paging on healthy
lazy mounts. This deliberately leaves missing mounts on unlisted hosts to their
canary checks. Membership does not provision mounts or enable rule evaluation;
the running Prometheus must load the rendered rules and have alert delivery wired.
