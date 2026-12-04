# The call-form trial
Does an assistant that has never seen precis do as well with the new call form
(arm B, `PRECIS_MCP_PROFILE=dispatch`, the default) as with the old one (arm A,
`typed`, still selectable), on 16 common tasks (`scenarios.py`)? Each task is a
plain request (find a paper, save a memory, close a todo, ...) run by `haiku`
and `sonnet` through the `claude` CLI, which has no tool but the precis server
and sees only the server's own instructions. A task is done by what is in the
database and in the server's answers, not by what the assistant says.

## Needs
- A dedicated Postgres (`--pg` or `PRECIS_TRIAL_PG`) with a template database
  `precis_trial_seed`, made by `migrate.py` and `seed.py` (12 papers, 6
  memories, 4 todos, 3 tags, 1 link; `seed.json` holds their handles). Each run
  gets a clone, dropped afterwards.
- The `claude` CLI, and two worktrees of this repository, one per arm: an arm's
  server runs from its tree, with its own code, skills and texts.
- An environment with `mcp_dispatch`, `psycopg` and `scipy` (this repo's works).

## Commands
    uv run --project <arm B worktree> python trials/mcpd/kit.py \
        --arm-a-tree <worktree> --arm-b-tree <worktree> --pilot
    ... --models haiku sonnet --scenarios all --runs 3 --parallel 4
    ... --table <batch>      # per scenario and model, arms side by side
    ... --reread <batch>     # counts again from the transcripts
    ... --check-seed         # the template is what the seed says

`--pilot` stops each run after its first call. Transcripts go to `trials/runs/`
(ignored by git); rows go to `trials/results/mcpd.jsonl`.

## A row
One JSON object per run: `scenario`, `arm`, `model_asked`, `run`, `batch`,
`commit` and `texts_hash` of the arm, `done` and `done_why` (the judge),
cost, time and tokens, and what the transcript shows: `calls`, `refused`,
`first_call_ok`, `first_action_ok` (the first call that is not a guide read
was accepted), `refusal_codes`, `first_refusal`, and for arm B
`oldform_carryover`, `wrong_tool`, `bare_handle`. A run the harness could not
finish is a row with `harness_error` (none in the committed file).

## Batches
972 rows, counted from the file. Cells are `done / first action ok of runs`.
The `judge-check` batches ran arm A only. Pilot rows stop after one call, so
their `done` is not a result. A `+` after a commit is a tree with changes.

| batch | rows | commit A | commit B | haiku A | haiku B | sonnet A | sonnet B |
|---|---|---|---|---|---|---|---|
| `harness-pilot` | 64 | `6e4c8ce2f` | `e5ab69589` | 4/13 of 16 | 0/9 of 16 | 3/12 of 16 | 2/9 of 16 |
| `judge-check-calc-try0` | 2 | `31bfb75df` | - | 0/0 of 1 | - | 0/0 of 1 | - |
| `judge-check-calc-try` | 2 | `31bfb75df` | - | 0/0 of 1 | - | 0/0 of 1 | - |
| `judge-check-calc-try2` | 2 | `31bfb75df+` | - | 1/1 of 1 | - | 1/1 of 1 | - |
| `judge-check-20261204-mem` | 6 | `31bfb75df+` | - | 3/3 of 3 | - | 3/3 of 3 | - |
| `judge-check-20261204` | 32 | `31bfb75df+` | - | 16/14 of 16 | - | 16/14 of 16 | - |
| `judge-check-20261204-extra` | 64 | `31bfb75df+` | - | 32/28 of 32 | - | 32/28 of 32 | - |
| `s9full-pilot` | 32 | - | `2e1b246d6` | - | 1/9 of 16 | - | 2/7 of 16 |
| `s9full-full` | 192 | `08e29d5d9+` | `2e1b246d6` | 45/42 of 48 | 42/37 of 48 | 48/42 of 48 | 45/38 of 48 |
| `s9full-r2` | 192 | `3db45725f+` | `f30a89e00` | 47/42 of 48 | 41/37 of 48 | 48/42 of 48 | 47/40 of 48 |
| `s9full-r3` | 192 | `20a30cbc5+` | `757d3fe2d` | 48/42 of 48 | 47/41 of 48 | 48/42 of 48 | 48/42 of 48 |
| `s9full-r4` | 192 | `34643de57+` | `5f37e8370` | 46/42 of 48 | 47/39 of 48 | 48/41 of 48 | 48/42 of 48 |

`tests/test_mcpd_trial_rows.py` checks the rows file against this table.
