# Rotating the `agent_rw` DB password (and `OPENROUTER_API_KEY`)

> `agent_rw` is the prod DB role every precis daemon, the MCP, and the web app
> authenticate as. Rotating it touches nine render sites and needs a short
> coordinated window — Postgres roles hold exactly one password, so there is no
> overlap period. This is the ordered procedure. `OPENROUTER_API_KEY` is at the
> bottom and is much simpler.

## When

- A credential reached somewhere it shouldn't (an agent context, a shell
  history, a pasted log).
- Routine hygiene, or an operator leaving.

**Pick the window deliberately.** The planner is the heaviest DB client; a
rotation during a `plan_tick` storm means many in-flight jobs fail at once. The
cheapest window is while dispatch is frozen — check first:

    scripts/prod-psql "SELECT round(sum(cost_usd)::numeric,2) FROM llm_call_log
                       WHERE ts > now() - interval '24 hours'"

Over `PRECIS_DAILY_COST_CEILING` ⇒ the planner is parked and the window is free.

## The constraint that shapes everything

`pgbouncer` runs `auth_type = md5` against a **static** `userlist.txt` that
holds the password in cleartext (`roles/pgbouncer/templates/userlist.txt.j2`,
via `postgres_roles[].password_var`). So the password lives in two places that
must move together:

1. the Postgres role itself (`ALTER ROLE`), and
2. pgbouncer's `userlist.txt` (re-rendered + reloaded).

Change one without the other and **every** connection through `:6432` fails
instantly. There is no graceful overlap — plan for a ~1–2 minute auth gap while
the playbooks converge, and roll forward rather than trying to be clever.

## Where the secret is rendered

All nine come from the single vault var `vault_pg_agent_rw_pass` in the
gitignored `deploy/inventory` overlay. Nothing is hand-placed:

| Site | What it feeds |
|---|---|
| `roles/pgbouncer/templates/userlist.txt.j2` | pgbouncer client auth (**the gate**) |
| `roles/pgpass/templates/pgpass.j2` | `~deploy/.pgpass` + `~hermes/.pgpass` (0600) — the password-free DSN path |
| `roles/asa_bot/templates/config.yaml.j2` | asa's `ACATOME_PG_PASSWORD` |
| `roles/asa_bot/templates/com.asa.bot.plist.j2` | asa's inline DSN (`127.0.0.1:5433`) |
| `roles/asa_slack/templates/config.yaml.j2` | asa-slack's `ACATOME_PG_PASSWORD` |
| `roles/extract_watch/templates/extract-watch.plist.j2` | acatome-meta's `ACATOME_PG_*` |
| `playbooks/22-papers-sync.yml` | papers-sync `config.toml` |
| `run-reconcile.yml`, `run-fix-metadata.yml`, `run-migrate-refs.yml` | one-shot ops DSNs |

`roles/asa_bot/templates/claude_mcp.json.j2` is deliberately **not** on this
list: since 2026-08-07 the rendered `~/.claude/mcp.json` carries no credential
at all (`PRECIS_DATABASE_URL` is password-free, `PGPASSFILE` points at
`.pgpass`). Don't reintroduce an inline password there.

## Procedure

**1 — Mint the new password.** Avoid `@ : / ?` so it stays safe in a DSN:

    LC_ALL=C tr -dc 'A-Za-z0-9_.-' < /dev/urandom | head -c 40; echo

**2 — Update the vault.** In the `deploy/inventory` overlay:

    ansible-vault edit group_vars/all/vault.yml

Set `vault_pg_agent_rw_pass` to the new value. If `postgres_roles` names a
different `password_var` for `agent_rw`, update that var instead — the userlist
resolves through it.

**3 — Change the role in Postgres.** Connect to the data node on the **direct**
Postgres port (`postgres_port`, 5432), not pgbouncer's 6432 — you are about to
invalidate the pooler's copy, and you need a session that doesn't depend on it:

    ssh <db-host>
    psql -h 127.0.0.1 -p 5432 -U admin -d precis_prod

Then, at the `psql` prompt:

    \password agent_rw

**Use `\password`, not `ALTER ROLE … PASSWORD '<literal>'`.** The meta-command
prompts twice with no echo, hashes client-side per the server's
`password_encryption`, and sends only the hash — so the cleartext never lands in
shell history, in `ps` output, in `~/.psql_history`, or on the wire. Typing the
`ALTER ROLE` form by hand puts the new password in at least two of those
immediately, which is how the credential you are rotating got exposed in the
first place.

Paste the value generated in step 1 (you need that exact cleartext again for the
vault and the pooler's userlist, so it must already be in your password manager
— `\password` must not be the only place it exists).

From here until step 4 finishes, connections through `:6432` fail. Expected.

**4 — Re-render and reload, pooler first.**

    ansible-playbook playbooks/02-postgres.yml    # userlist.txt + pgbouncer reload
    ansible-playbook playbooks/19-pgpass.yml      # ~deploy/.pgpass, ~hermes/.pgpass
    scripts/deploy                                # daemons + web pick up new DSNs
    ansible-playbook playbooks/31-asa-bot.yml     # asa (SSH_AUTH_SOCK= — see runbook)
    ansible-playbook playbooks/27-extract-watch.yml

**5 — Verify** — through the pooler, as the app does:

    scripts/prod-psql "SELECT current_user, now()"

Then confirm nothing is auth-looping. The authoritative worker log is the
`worker_logs` table — the `/var/log/precis-worker*.log` stdout files only
carry bootstrap/fallback lines (migration 0015; `docs/runbooks/cluster-logs.md`):

    ssh <db-host> 'tail -50 /usr/local/var/log/pgbouncer.log' | grep -i "auth\|error"
    scripts/prod-psql "SELECT to_char(ts,'HH24:MI'), host, process, left(message,110)
      FROM worker_logs
      WHERE ts > now() - interval '15 minutes'
        AND level IN ('WARNING','ERROR')
        AND message ~* 'auth|password|fe_sendauth|pgbouncer'
      ORDER BY ts DESC LIMIT 40;"

A `fe_sendauth: no password supplied` on a *sandboxed* job is a different,
known defect (gr196677 — `PGPASSFILE` pinning), not a rotation failure.

**6 — Sync the overlay to the agent host** so its checkout matches, or the next
in-place render there re-writes the OLD password:

    git -C <deploy/inventory> push deploy-helper main

**7 — Purge the old value** from anywhere it leaked: shell history on the
touched hosts (`~/.zsh_history`), and any agent transcript you can reach. Treat
transcripts as unpurgeable — that is why the value is being rotated.

## `OPENROUTER_API_KEY`

Much simpler — no coordinated window, since the old key stays valid until you
revoke it:

1. Mint a new key at `openrouter.ai/keys`.
2. `ansible-vault edit` the overlay; set the OpenRouter key var.
3. `scripts/deploy` (every host reads it from the vault-injected env).
4. Confirm traffic flows on the new key (`llm_call_log` gains rows, or the
   OpenRouter dashboard shows the new key active).
5. **Only then** revoke the old key in the OpenRouter dashboard.

Because step 5 is last, this rotation has no outage — do it whenever.

## `CLAUDE_CODE_OAUTH_TOKEN`

Use the vault key that matches the credential's source and billing.

| Vault key | Credential | Where to get it |
|---|---|---|
| `ANTHROPIC_API_KEY` | Anthropic API key, usage-billed (`sk-ant-api…`) | Anthropic Console |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude Code subscription OAuth token, long-lived (`sk-ant-oat…`) | `claude setup-token` |

The web secrets editor and `precis secret set` check the format before saving.

**One store, one edit.** Since 2026-08-07 `ensure_oauth_token` (both mirrors,
`utils/claude_oauth.py` + `asa_bot/oauth.py`) resolves env → vault →
`~/.secrets/pw/CLAUDE_CODE_OAUTH_TOKEN`. The per-user `~/.claude_oauth_token`
files are retired and redeploy step **0a2** re-purges the service-account paths
every deploy. Before that change this rotation was unreliable in a way that
gave no signal: the file was read *first*, so a rotated vault value was
silently ignored on every host that still had a stale copy.

1. Run `claude setup-token` as yourself to mint a fresh Claude Code subscription OAuth token.
2. `precis secret set CLAUDE_CODE_OAUTH_TOKEN` against prod on the owner DSN
   (or the web secrets editor) — an `agent_rw` DSN is refused (0307). No deploy needed — daemons pick it up within the 60s
   `secrets._CACHE_TTL_SECONDS`.
3. Confirm: `llm_call_log` gains `transport='claude_agent'` rows with no auth
   errors, and `vault.events` shows reveals from the expected `host`/`process`
   (migration 0111 records both).

The vault row is class `api` (migration 0304, Reto 2026-11-11), not `infra`:
the session MCP runs as `agent_rw` and calls `claude -p` in-process for the
finding mint door's dedup judge, so it must be able to reveal the token. Any
`agent_rw` holder can reveal it, but writes gate as `infra` (migration 0307,
`vault._write_class_for`): only `precis_system`, `precis_ingress` or the owner
DSN can set or delete it. There is
no host file and no `ensure.sh` step for this secret. gr610977 (judge on a
credentialed worker) is the route back to `infra`.

Two credential locations are deliberately **outside** the automated purge and
must be handled by hand if you are rotating because of exposure:

- `/var/root/.claude.json` on the agent host — Claude Code *config*, root-owned;
  deleting it discards settings, so it is a judgement call, not a sweep.
- any human's `~/.claude/.credentials.json` — an interactive login. Rotating
  the service token does not touch it; re-run `claude` to re-auth if you
  revoke the underlying grant.

To re-verify the fleet is clean (the 2026-08-07 sweep missed the GPU node on the
first pass by grepping only for `.claude_oauth_token`):

    for h in <agent-host> <db-host> <worker-host> <gpu-node>; do
      ssh $h 'sudo find /Users /home /var/root -maxdepth 3 \
        \( -name ".claude_oauth_token" -o -name ".credentials.json" \) 2>/dev/null'
    done

## Related

- `docs/conventions/container-ops.md` — `scripts/prod-psql` / `scripts/db`
- `scripts/hooks/guard-secret-read.py` — denies wholesale reads of the files
  above; `ALLOW_SECRET_READ=1` for a deliberate rotation read
- memory `melchior_overlay_sync`, `asa_bot_oauth_and_deploy`
