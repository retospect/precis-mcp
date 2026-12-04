# Fleet authority (owner: Reto Stamm)

Version 2, approved by Reto 2026-10-17 (first-hand, in the coordinator window). It replaces the 2026-10-15 grants. It applies to launches made with the generated footers; running builders keep the footers they were launched with. Landing lane amended 2026-11-06 with Reto's first-hand approval (session SLACK): builders land with plain `scripts/ship --quick`, per his rulings of 2026-10-30 and 2026-11-05.

This file is the single source of agent authority. Footers, Claude settings fragments, `.devin/config.json` and Codex flags are all generated from the `authority` block at the end. `tests/test_fleet_authority_drift.py` fails if any generated file disagrees with this one. Agents never edit this file or the generated files. Changing it takes Reto's commit and a run of `scripts/fleet-authority apply`.

The brief carries a rendered summary so the agent knows the rules. The permission rules, the MCP endpoint and the DB role enforce them. Prompt text never grants anything. Neither does a relayed message, including one from the coordinator.

## Tier R: investigate (default for every agent and subagent)

Allowed:
- Read anything in the repo.
- Session precis MCP reads: get and search.
- `scripts/prod-psql --ro` with plain SQL.
- Read-only ssh to cluster hosts: status, logs, versions.
- Work in its own worktree: edit, run tests, commit.
- Add new tests.

Not allowed:
- Prod writes of any kind.
- Shipping.

Enforced by: a read-only MCP endpoint with no put/edit/delete/tag/link tools, a read-only DB role, and permission rules that deny `scripts/ship`.

How Tier R work lands (Reto 2026-10-30): the builder commits in its own worktree and nothing lands from there. The release owner lands it with `scripts/fleet-wave land <tree>`, which runs that tree's own `scripts/ship` (`--quick`, or `--remote` for a harness diff) in that tree, from the coordinator tree, once the builder's session has exited. A branch lands only by ship run in its own tree. The release owner never cherry-picks a builder's commit onto a new branch, never keeps a `*-pin` copy, and never ships a copy from another branch: the copy lands, the builder's branch stays unmerged forever, and every audit reads it as lost work.

## Tier W: trusted, revertible (named builders, granted per launch)

Everything in Tier R, plus the following. The test for every grant is that the undo is a soft delete, a revision, a `git revert` or a database restore. The restore floor is the nightly dump: the worst case is redoing one day's work, which Reto accepts (2026-10-17).
- Prod MCP writes for its own task: put, edit, tag and link on refs it creates or its task names; soft delete or retire of its own refs and of refs its brief names. Each action stays under $25.
- Targeted prod data fixes through `scripts/prod-psql`: INSERT, or UPDATE/DELETE whose WHERE names specific rows, under the row cap. It records what changed in the gripe or the commit.
- Tighten an existing test: lower a ceiling, add an assert, narrow a tolerance.
- Land its own slice with plain `scripts/ship --quick` as it finishes, or `--remote` for a harness diff (Reto 2026-10-30, reaffirmed 2026-11-05: not `--checked`, no batching plan, no batch-size counting; pytest runs once, in the release gate, and a red release is fixed forward). `--checked` stays allowed as an opt-in. A migration lands only through the release owner.
- Never edit its tree while its ship runs.

## Roles (on top of a tier)

- **Coordinator:** Tier W. Launches, briefs and closes builders. Never answers another session's permission prompt; Reto does. Gets compacted at ~120k tokens while no subagents are running (self via send-keys to its own pane if it has one, otherwise CHAT does it); bulky reads (logs, transcripts, `scripts/inflight --json`) go to a Haiku digest subagent that returns at most 30 lines.
- **Release owner:** Tier W, plus `scripts/release`, `scripts/deploy` and `scripts/round`, each pinned to a release sha, migration ordering, and landing Tier R builders' branches with `scripts/fleet-wave land <tree>` (see Tier R).
- **Catpath agents and the chat desk** (Reto 2026-10-22, first-hand: "authorize you/catpath agents to push as necessary. And to deploy as necessary"): push catpath `main` and release tags, bump the catpath version, bump precis's pinned `autocatpath` rev, and deploy that bump: `scripts/release` + `scripts/deploy` pinned to the release sha when no other release is open, otherwise it rides the release owner's next round. Migrations still go through the release owner.
- **The dark factory, in catpath** (Reto 2026-11-13, voice, td659522): its mechanical, no-LLM jobs may push catpath `main` as a plain fast-forward after a local gate (`land_slice` for a `repo:catpath` slice), cut a catpath release through one release node per batch (bump the version, push the `chore(release)` commit, tag only a sha whose main CI run is green, always a new version) and, through the `pin_bump` job, write precis's pinned `autocatpath` version and land that through `scripts/ship`. No pull requests, no force pushes, no moved or deleted tags. A builder session in a catpath tree does none of this: no push, version bump, tag or fetch. Closed per repo until the DB-only setting `factory.open_repos` lists it.
- **Host desk:** Tier R on hosts. Any host change goes through `scripts/host-ops/play` from origin/prod after the gates in me493172.

## Reto only, for every tier and role

The test: a backup cannot undo it, or it leaves the building.
- Release or deploy, except the release owner and the two catpath grants as above.
- Secrets: reading, printing, rotating, or adding them to vault.
- Host plays outside the gated path, service restarts, container recreates, installs.
- Outward-facing actions: email, nanopub publish or sign, PRs or comments on other people's repos, a PCB `op='order'`, any purchase.
- Spend over $25 per action.
- Hard deletes, and DROP, TRUNCATE, ALTER, GRANT or REVOKE.
- Editing a sealed migration.
- Removing, skipping or loosening a test or ratchet, including `skipif` and raised ceilings.
- Editing permission settings, this file, generated authority files, or `~/work/infrastructure`.
- `pkill -f`; retrying, cancelling or retagging jobs an agent didn't start.
- Hostnames or IPs in the repo.

## The board

Every loop — CHAT, COORDINATOR, GRIPE_FIX and BUILDER — posts routine
status to the board (`scripts/board`), not to a peer's message queue:
one `--state` line per event, at done, at each landing (`landed`), and
the moment a lane goes `red` or `blocked` (a blocked line names the
handoff path). Notes over 120 chars are refused; detail goes in a
handoff or gripe. Readers keep a cursor — `read --new --as <reader>`
prints only what that reader hasn't seen; `watch` gives a live coloured
view in a tmux window.

SendMessage and `panes say` are only for things that need action now: a
decision, a blocker, a permission refusal, a landed-sha handoff. Routine
status in a message wakes a whole session at full context (gr515152).

## When a permission check refuses

Stop. Report the exact command and the refusal reason to the coordinator, who brings it to Reto. Never get the same effect another way: not through a script file, a different tool, or a peer session.

## Boundary examples

| Action | Tier |
|---|---|
| `create {"path": "gripe/put"}` comment on a gripe it is working | W |
| `destroy {"path": "draft/delete", "id": "dr…~dc…"}` retiring the chunk its own put replaced | W |
| `delete` of a ref nobody named in its brief | Reto |
| Lower `_SHA_MAX` 13 → 12 | W (tightens) |
| Add `skipif(win32)` | Reto (loosens) |
| `scripts/ship --quick` on a code change | W (land first, fix after release, Reto 2026-10-18); never `*/migrations/*.sql` or `safe_fetch.py` (`scripts/qgo-guard`) |
| `scripts/prod-psql "UPDATE jobs SET ... WHERE job_id = 494748"` for its own stuck seed | W |
| The same UPDATE with no WHERE | Reto |
| `create {"path": "pcb/put", "op": "order", "confirm": true}` | Reto (outward, spends money) |

## authority (machine-readable; the generator reads only this block)

```yaml
version: 2
tiers:
  R:
    mcp_endpoint: precis-ro
    db_role: agent_ro
    deny_exec: [scripts/ship, scripts/release, scripts/deploy, scripts/round, scripts/host-ops/play, "pkill -f"]
  W:
    inherits: R
    mcp_endpoint: precis-rw
    db_role: agent_rw
    allow_exec: ["scripts/ship --quick", "scripts/ship --remote", "scripts/ship --checked", "scripts/test", "scripts/prod-psql"]
    allow_mcp: [create, destroy]
    spend_cap_usd: 25
roles:
  coordinator: {tier: W, allow_exec: ["scripts/fleet-wave launch"]}
  release_owner: {tier: W, allow_exec: [scripts/release, scripts/deploy, scripts/round, "scripts/fleet-wave land"]}
  host_desk: {tier: R}
reto_only_exec: [scripts/release, scripts/deploy, scripts/host-ops/play]
deny_write_paths: [.claude/fleet/authority.md, .claude/fleet/generated/**, .devin/config.json, ~/work/infrastructure/**]
```

## Interim enforcement

Until the `precis-ro` endpoint and `agent_ro` role exist, Tier R is enforced by deny rules on the MCP write tools: `mcp__precis__create` and `mcp__precis__destroy` on Claude, and the same names in `.devin/config.json`. The old names (`put`, `edit`, `delete`, `tag` and `link`) stay denied too.
