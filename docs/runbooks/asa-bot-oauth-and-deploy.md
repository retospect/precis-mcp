# asa-bot: Claude auth and deploy

**What it is.** asa-bot (`src/asa_bot/`; the Discord bridge) runs Asa as a
Claude Code agent on **the agent host** as user **hermes** (LaunchDaemon
`com.asa.bot`, log `/Users/hermes/.asa/asa-bot.log`, needs `sudo`). Each Discord <!-- home-path: allow — the real path on the named host -->
turn spawns a fresh `claude -p` subprocess (`src/asa_bot/claude_invoke.py::invoke`).

## "Failed to authenticate." on every turn

Cause (2026-07-13Z): the subprocess inherited env but set no
`CLAUDE_CODE_OAUTH_TOKEN`, so `claude` fell back to the interactive keychain
credential `/Users/hermes/.claude/.credentials.json`, which is **short-lived <!-- home-path: allow — the real path on the named host -->
(~1 day)** and had expired (`claude: Not logged in · Please run /login`). The
Claude Code subscription OAuth token (from `claude setup-token`, ~1 year) was fine — asa just
wasn't wired to it.

Fix: `src/asa_bot/oauth.py::ensure_oauth_token(env)` fills
`CLAUDE_CODE_OAUTH_TOKEN` (idempotent, override-safe), called in `invoke()`
after building the subprocess env. It mirrors precis's `utils/claude_oauth`
(asa can't import precis; separate venv).

**Source of the token (changed 2026-08-07Z):** both mirrors now resolve
env → **DB vault** → `~/.secrets/pw/<NAME>`. The per-user
`~/.claude_oauth_token` leg is **gone** from the code and the files are purged
fleet-wide by redeploy step 0a2 (the agent host `deploy` + `hermes`, and the GPU node
atomsim user). **Don't "fix" an auth failure by recreating that file** — it no
longer resolves, and while it existed it sat *ahead* of the vault and silently
shadowed rotation. Rotate/repair with `precis secret set
CLAUDE_CODE_OAUTH_TOKEN` (picked up within the 60 s secrets cache, no deploy):
[`rotate-agent-rw-credential`](./rotate-agent-rw-credential.md)
§`CLAUDE_CODE_OAUTH_TOKEN`.

**"Not logged in" with the vault configured (2026-11).** asa log:
`vault reveal unavailable (InsufficientPrivilege: vault: role "agent_rw" is
not allowed to reveal "CLAUDE_CODE_OAUTH_TOKEN" (class infra))`, then
`claude -p` says `Not logged in · Please run /login`. Until migration 0304
(2026-11-11) the token was vault class `infra` (`vault._class_check`,
migration 0285): only `precis_system` members could reveal it, so the DSN asa
revealed over had to be `precis_system`. It is class `api` now, so an
`agent_rw` DSN reveals it too; the DSN still has to come from `config.yaml`
(the other infra secrets, such as the HPC key and mailbox passwords, still need
`precis_system`). The failure came from a stale
`PRECIS_DATABASE_URL=...agent_rw...` in the installed launchd plist used to
outrank `config.yaml`. Now `config.yaml` `precis.database_url` wins
(`Config.load`; threaded as `dsn` through `invoke` → `ensure_oauth_token` →
`reveal_secret`, and into the precis MCP child env in `PrecisClient._spawn`);
the env var is only a fallback when config names none. If it still shows
`agent_rw`, the rendered `~/.asa/config.yaml` is wrong: check
`precis_db_own_cutover_done` in the inventory and redeploy asa-bot.

## Deploy

`scripts/deploy` covers asa now: `redeploy-precis.yml` imports
`deploy/playbooks/32-asa-code-refresh.yml` (component tag `asa`), which
installs the same pinned `precis-mcp[asa,asa-slack]` wheel into the shared
`/opt/asa` venv and bounces `com.asa.*`. Since gr636361 it also renders the
`asa_bot`/`asa_slack` roles — `config.yaml`, `slack.yaml`, `mcp.json`,
`settings.json`, plists, `TOOL_HINTS`/`SLACK_HINTS`, hooks — whenever the
target differs from the gateway's verified config checkpoint in the role
inputs. A gateway without a checkpoint renders both roles when the ASA play
runs. The play records the checkpoint after the selected roles reload and
verify their daemons. A manual role run invalidates the checkpoint.
Because the classifier diffs role files, a vars-only move (the
`precis_db_own_cutover_done` flip, a vault rotation) or an on-host edit
leaves it nothing to see — so the play also check-renders each installed
`com.asa.*` plist (`tasks/plist_probe.yml`, no write, no bounce) and folds
any drift back into the render scope (gr605687).
The role refreshes `SOUL.md` from the controller file at
`asa_bot_soul_source`. When that file is unavailable, the role reports
that it is keeping the gateway's installed `SOUL.md`. A gateway without
an installed persona requires a controller source.

A manual render is still the tool when a config change must land BETWEEN
deploys, or when a grimoire-less controller left `SOUL.md` stale — run the
role playbook where the grimoire lives, with the pin it requires
(gr489462):

    cd <precis-mcp>/deploy && SSH_AUTH_SOCK= ansible-playbook playbooks/31-asa-bot.yml -e asa_git_ref=<sha>
    # the Slack bridge sibling:
    SSH_AUTH_SOCK= ansible-playbook playbooks/48-asa-slack.yml -e asa_git_ref=<sha>

Ansible runs from the repo `deploy/` tree (overlay = gitignored real files
in `deploy/inventory`). Both plays `uv pip install` the pinned wheel into
the shared `/opt/asa` venv (the pre-merge `/opt/asa/src` editable tree is
removed by the role) and restart their daemon. **Unset `SSH_AUTH_SOCK`**
(or add `-o IdentityAgent=none`): the flaky ssh-agent fails
`communication with agent failed` —
[`cluster-ssh-remote-access`](./cluster-ssh-remote-access.md).

## Bootout hazard (guarded)

The deploy's restart handler once left `com.asa.bot` de-domained
(`launchctl print system/com.asa.bot` empty, no process) while reporting
success — the same jetsam/bootout signature as the workers
([`worker-jetsam-bootout-recovery`](./worker-jetsam-bootout-recovery.md)).
Manual recovery: `sudo launchctl bootstrap system
/Library/LaunchDaemons/com.asa.bot.plist`.

Hardened in `deploy/roles/asa_bot/tasks/main.yml`: it ends with
`meta: flush_handlers` and a "Verify asa-bot is running" gate that settles,
asserts `pid = <n>`, self-heals one `bootstrap` on de-domain, and fails the
deploy RED if asa never comes up — a dead bot can't hide behind a green deploy.
asa's plist already carries `ProcessType=Interactive`.

Non-fatal boot-log noise: `ModuleNotFoundError: No module named 'precis'` from
the DB-log-handler attach — "continuing without DB logs"; ignore.
