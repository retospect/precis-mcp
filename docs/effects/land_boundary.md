# The landing boundary: production effect (gr8888659)

Target path: `docs/effects/land_boundary.md`. Written from lane land-boundary
at the head that carries rounds 1 to 7a-2 and the H4 fix. Code is cited as
`path.py::Qual.name`.

Status as given by the coordinator (11 Dec): `land_slice`, `pr_action`,
`pin_bump` and `repo_land` are **suspended on all six workers**. `run_slice`
is **live**: it serves factory builds. Session lands (`scripts/fleet-wave
land`) and human ships (`scripts/ship`) run on demand. Nothing below was
measured on a production host; every number is a test count or "not
measured".

## What changes when — in one table

| Path | Runs today | Changes at the next worker restart / next use |
|---|---|---|
| `run_slice.py` (factory builds) | LIVE | Three extra `-c` flags on its git calls. One optional keyword on two helpers, which run_slice itself never passes. Details below. |
| `land_slice.py` (factory land) | suspended | All of the land rules (i)-(vi). Takes effect only when unsuspended. |
| `pr_action.py` | suspended | `_gh` gains optional `env`/`cwd`/`exe` keywords and runs gh with stdin from `/dev/null`. |
| `pin_bump.py` | suspended | A pin bump's `pyproject.toml`/`uv.lock` must be byte-exactly the pin move. |
| `repo_land.py` | suspended | `gate_env` keeps the land env's `GIT_CONFIG_KEY_n`/`VALUE_n` slots. |
| `scripts/fleet-wave land` (session land) | on demand | **Requires `--sha <full reviewed sha>`.** Lands from the lander's own clone at that sha, in a fixed environment. |
| `scripts/ship` and its libs (every ship) | on demand | Host helpers run under a named-allowlist scrub. Host `python3` calls run isolated (`-I`). The land-notify journal moves. Details below. |

## run_slice.py — LIVE (factory builds)

What the diff changes for a build:

1. **The git flags on every build-side git call.** `run_slice._git` builds its argv as
   `["git", *_factory_git_mirror.TRUSTED_ARGS, *args]`
   (`src/precis/workers/job_types/run_slice.py::_git`).
   `TRUSTED_ARGS` used to be `-c core.hooksPath=/dev/null --no-replace-objects`. It is now
   `land_git.trusted_args()` (`src/precis/workers/factory_git_mirror.py::TRUSTED_ARGS`,
   `src/precis/workers/land_git.py::trusted_args`), which adds
   `-c core.fsmonitor=false -c core.attributesFile=/dev/null -c protocol.ext.allow=never`.
   The same tuple reaches the `_slice_ws` hub and ops calls
   (`src/precis/workers/job_types/_slice_ws.py::maintain_hub`,
   `src/precis/workers/job_types/_slice_ws.py::_fetch_via_ops`)
   and every mirror / ops git in `factory_git_mirror`.
   - **What a build does differently:**
     - git never starts an fsmonitor program, even when a config names one.
     - git reads no global attributes file, even when a config names one. The repository's own
       `.gitattributes` (in the tree) is still read; today it holds only `text eol=lf` rules.
     - an `ext::` remote URL is refused.
   - **What does not change:** run_slice's env (`src/precis/workers/job_types/run_slice.py::_git_env`) is untouched.
     The build's global git config (identity, credential wiring) is still read; only those three
     keys are overridden. Hooks were already off.
2. **`changed_paths` / `_ignored_restorations` gain an optional `git=` runner**
   (`src/precis/workers/job_types/run_slice.py::changed_paths`,
   `src/precis/workers/job_types/run_slice.py::_ignored_restorations`). run_slice's own callers
   (`src/precis/workers/job_types/run_slice.py::_deny_reason`,
   `src/precis/workers/job_types/run_slice.py::_poll_session`) pass none, so they use
   `run_slice._git` exactly as before.
3. **`_slice_ws.sync_build_env` gains optional `venv=` and `env=` keywords**
   (`src/precis/workers/job_types/_slice_ws.py::sync_build_env`).
   run_slice's call (`src/precis/workers/job_types/run_slice.py::submit`) passes neither, so it
   is unchanged.
4. **Import-time dependency (new).** Importing `factory_git_mirror` now reads
   `src/precis/data/land-git-config.txt` (`land_git.land_git_config`). It raises on a missing,
   empty or malformed file, failing closed. The file ships in the repository and the package data
   directory, as `land-boundary.ere` already does.

**What would show a regression, in order of appearance after a restart:**
- **The worker does not start, or the build job type fails to import.** The traceback names
  `land-git-config`, which means the data file is missing from the deployed tree.
- **The first build's claim and cut fail in their git steps** (hub fetch, clone, checkout,
  `status`) with `fatal: bad config` or `unknown option`. That would mean a host git older than
  `protocol.ext.allow` support (git ≥ 2.12). Not measured on the production hosts. The test
  container's git passes all of them (test counts below).
- **Slow `status` on very old git.** Before git 2.36, `core.fsmonitor` names a hook program, so
  `false` runs `/usr/bin/false`. That exits non-zero, and git falls back to a full scan: slower,
  not wrong. Host git versions not measured.
- **The build log shows a filter or attributes difference.** Expect none: the only tracked
  attributes are `eol` rules, and those are in-tree, so still applied.

## land_slice.py, pr_action.py, pin_bump.py, repo_land.py — suspended

These are suspended on all six workers (coordinator, 11 Dec). Nothing in them runs today. When
`land_slice` is unsuspended, a factory land changes as follows; each point is a rule in the
`land_slice` module docstring.

- **(i) Lander state lives outside the tree:**
  - The ship log, exit file and launch records go in a run dir under the ops root.
  - Verify logs go in `<ops>/verify-runs`.
  - The drift-helper copy, the main harness checkout (`<ops>/land-harness/<sha>`), the
    environments (`<ops>/land-envs`), and the env and harness bindings
    (`<ops>/land-bindings`, which survive a restart) are all under the ops root too.
  - A tracked file at an old in-tree lander path refuses the land. `Scratch/…` counts the same as
    `scratch/…`.
- **(ii) Fixed environment by allowlist:**
  - `land_env` takes named knobs only. An operator `PRECIS_*`/`UV_*` override that is not on the
    list no longer reaches a land child.
  - It sets `UV_NO_CONFIG=1`, a fixed `PATH` (absolute directories only), git's system and global
    config off, and the shared hardening list through `GIT_CONFIG_COUNT`.
  - The git identity rides the same `GIT_CONFIG_COUNT` pairs. A caller's `-c user.*` still wins.
  - `PRECIS_LAND_GIT_CONFIG` names this worker's own copy of the list, for ship's scrub-env.
- **(iii) Exact full-sha admission:**
  - A cut needs the reviewed head. There is no ref-tip fallback and no abbreviation.
  - Every bind, relaunch, verify probe and poll-time selector compares HEAD to it exactly.
  - PR lands record their head.
  - The lander's own release or resolver merge is admitted only as admitted plus a verified tip,
    with the right tree.
  - A legacy land job with no recorded admission is refused and re-minted.
- **(iv) Narrowed deletion:**
  - No sweep of other lands' stacks.
  - No name-based or age-based removal.
  - Success cleanup removes only what the land's journal recorded creating: its folder and compose
    project, the exact attempt ref at its sha, and a PR worktree or branch it made.
  - **Origin slice branches and the todo's other attempt refs are no longer deleted by a land**;
    they accumulate until land-env-prune. Growth rate not measured.
  - Failed and unfinished land folders are kept; an unfinished one is refused, never reused.
- **(vi) Containers:** the spot-selection selector and the `pytest --collect-only` count run in
  the gate container (`scripts/test --select-stdin`, `--collect-only`), only through a verified
  main harness.
- **pr_action.py:** `_gh` behaves as before when called without the new keywords, except that
  gh's stdin is now `/dev/null`.
- **pin_bump.py:** a pin bump's `pyproject.toml` and `uv.lock` must be exactly the pin move. If
  they are not, the land refuses.
- **repo_land.py:** `gate_env` stops dropping the `GIT_CONFIG_KEY_n` slots of the land env. Without
  that fix, a repo-land gate's git would have failed on a count naming missing keys.

**Still open at unsuspend time** (the 7a-3 lane; the coordinator lists it as a condition of the
factory unsuspend, not of this landing):
- PR land and main-verify probe as lander-owned clones.
- The workspace and cut git env shared with run_slice.
- Deletions not keyed to the journal (stale `index.lock` reaping).
- Validation of the recovery path.
- The host probe env.

The full list is in the lane's hand-off.

## The session path — scripts/fleet-wave land

The flags and the clone:
- `fleet-wave land TREE` **now requires `--sha <the reviewed commit's full sha>`**. A missing sha,
  an abbreviation or a ref refuses before anything runs. `--harness-reviewed` must equal it.
- The land runs in **the lander's own clone**: `$FLEET_STATE/land-clone/<tree>-<sha12>`, a new one
  per land, never reused or deleted. No git runs in the builder's worktree.
- The clone fetches `main` from `FLEET_LAND_ORIGIN`, which defaults to the public repository URL.

At every launch and retry:
- The clone must be **pristine at the admitted sha**: `git status --porcelain --ignored` prints
  nothing.
- The clone's own `.git/config` must be unchanged.

Environment and credentials:
- `uv sync` and ship run under a named-allowlist env with no shell before it.
- Ship keeps the operator's `HOME`, ssh agent and `GH_TOKEN` (the 7b lane removes them).
- The push authenticates through one helper the lander writes into the clone, `!<absolute gh> auth
  git-credential`. With no `gh` on the fixed PATH, no helper is written and a push has no
  credential.

Retries and environment variables:
- A ship that squashed before its push failed is no longer retried, because HEAD has moved off the
  admitted sha.
- `FLEET_LAND_PASSENV` refuses `PRECIS_*` and command-valued names.

## scripts/ship and its libraries — every ship (session or human)

- **Host helpers under scrub-env** (`scripts/lib/scrub-env.sh`): `migration-check`,
  `backlog-lint`, `gen-devin-hooks` and `impacted-tests`.
  - They now get a **named** allowlist: `PRECIS_*`/`UV_*`/`COMPOSE_*` are no longer passed as
    families, and an operator knob not on the list does not reach them.
  - They also get `UV_NO_CONFIG=1`, `GIT_CONFIG_GLOBAL=/dev/null`, and the hardening pairs. The
    list comes from `PRECIS_LAND_GIT_CONFIG` when a lander sets it, else the checkout's own copy.
  - A missing list fails the helper closed.
- **`python3 -I`** for host Python: the land-notify replay and run, factory_review, round_state,
  the round lock and git_network. All are stdlib-only scripts, so the import results are
  unchanged.
- **The land-notify journal moves** from `<checkout>/scratch/land-notify-pending/` to
  `~/.local/state/precis/land-notify-pending` (`PRECIS_LAND_NOTIFY_PENDING`, absolute, outside
  any checkout). **Pending notes in the old directory are not replayed automatically.** An
  operator moves any leftovers once. Count of leftovers not measured.
- `scripts/test` gains `--select-stdin`. It is additive; no existing mode changes.

## Test evidence (the 7a-2 H4 head, via test-slot)

- Every `test_ship_*`, `test_fleet_wave` and `test_land_*` file, plus `test_scrub_env`,
  `test_launch_admission_ratchet`, `test_repo_land`, `test_repo_release_job`, `test_pin_bump_job`,
  `workers/test_core_restart` and `test_run_slice`: 2469 passed, 45 skipped, 1 xfailed.
- The skips I inspected are `test_ship_release` cases that need git ≥ 2.40 in the test container.
- `scripts/test --typecheck`: no issues (4751 files).
- The coordinator's pretest on the round 7a-2 commit found 7 reds in `test_ship_narrow_lock.py`.
  They were rig gaps, fixed in the H4 commit.
