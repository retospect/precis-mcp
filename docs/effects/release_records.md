# Release records on the copied database

## Production today

Whether an eligible production worker currently suspends `release_confirm`, and whether anyone currently submits it, are **to be answered by CONSOLE from the running config**. The repository default for `precis_suspended_job_types` is empty. Each worker reads its own `PRECIS_SUSPENDED_JOB_TYPES`. Listing the type holds queued work at claim time and leaves in-flight work to poll. See `src/precis/workers/executors/__init__.py::suspended_job_types`.

The normal submitter is the plan dispatcher. The release poll mints a release-pass plan with a confirm task blocked on deploy. When that task becomes eligible, the dispatcher mints or reuses its job. A merge-back task and a corrective carry task can also use the `release_confirm` job type. See `src/precis/workers/job_types/release_poll.py::run_pass`, `src/precis/plans/templates.py::mint_release_pass`, `src/precis/workers/job_types/release_confirm.py::submit` and `src/precis/workers/job_types/plan_dispatch.py::_mint_job`.

## First attempted run

**On the copied database, a confirm attempt writes no release record.** Submit validation returns a stand-down reason. If a queued job reaches the worker, submit records a job failure before probing, confirming, carrying or merging. Poll checks the same guard before acting on an existing handle. A watch-only takeover leaves the handle pending. The release poll also stands down before minting another pass. See `src/precis/workers/job_types/release_confirm.py::_refusal`, `src/precis/workers/job_types/release_confirm.py::submit`, `src/precis/workers/job_types/release_confirm.py::poll` and `src/precis/workers/job_types/release_poll.py::run_pass`.

When a caller invokes a **release-record helper** with `todo` in `PRECIS_CORE_KINDS`, the helper resolves the plan root, locks its live core todo, reads the current release under that lock and edits the `release` key in `core.record.data` only if it changed. The write goes through worker-bound `Content.edit` in the caller's transaction. See `src/precis/plans/release.py::_edit_release`, `src/precis/todocore/read.py::reader` and `src/precis/todocore/write.py::stamp`.

| Caller | Record effect |
| --- | --- |
| `src/precis/plans/release.py::record_cut` | Replaces the root's release value with the round, revision, range, cut time and supplied checkout details. |
| `src/precis/plans/release.py::record_head` | Updates the head, range and head time while retaining the original cut and any deploy marker. |
| `src/precis/plans/release.py::mark_deploy_started` and `src/precis/plans/release.py::clear_deploy_started` | Set or clear the root's deploy-start timestamp. |
| `src/precis/plans/release.py::record_confirm` and `src/precis/plans/release.py::_confirm_round` | Stamp the recorded release with the confirmed revision, time and evidence. Refresh the `release.round` setting and update it through the audited settings door when the round and deployed revision match. Fill missing confirmation evidence and advance a nonterminal round to confirmed. A missing deploy revision can be recovered from a matching recorded production head. The root and eligible round update commit together. |

These calls bypass frozen `refs.meta`. Cut and head return a stand-down note for child updates. They leave the tests-green gate and its status tags, the loop condition, and the approval ask's metadata, title and body chunks untouched. There is no plan-wide rewrite or backfill. See `src/precis/plans/release.py::_follow_release`, `src/precis/settings.py::set_setting` and `tests/plans/test_release_records_core.py::test_release_record_lifecycle`.

## Bounds and switches

- **Layout.** Omitting `todo` from `PRECIS_CORE_KINDS` on a copied database makes the release-record helpers refuse the frozen fallback. The job has a stricter guard. Any of core todos, the enabled `PRECIS_JOB_RUN` switch, or a completed copy makes it stand down, even on a worker that allows the job type. See `src/precis/plans/release.py::on_core`, `src/precis/plans/release.py::stood_down` and `src/precis/jobapi.py::on_run`.
- **Factory stop.** The scheduled plan dispatcher consults the shared stop, which covers both `PRECIS_FACTORY=off` and a zero-priority `plan_dispatch` service configuration. Confirm submission checks the environment switch only after the layout guard passes. Neither the record helpers nor the confirm poll consult the shared stop directly. See `src/precis/workers/job_types/plan_dispatch.py::read_only_reason`, `src/precis/workers/factory_stop.py::state`, `src/precis/workers/job_types/release_cut.py::factory_refusal` and `src/precis/workers/job_types/release_confirm.py::_refusal`.

## Read-only counts for CONSOLE

Production counts are **not measured**. These SELECTs count retained runs by state, live todos carrying release data, and live plan tasks naming the job. The task count includes completed tasks. The round query reports the current stored state without returning evidence.

```sql
SELECT state, count(*) AS runs, max(created_at) AS latest_submission
FROM job.run
WHERE job_type = 'release_confirm'
GROUP BY state
ORDER BY state;

SELECT count(*) AS release_records,
       count(*) FILTER (WHERE (data->'release') ? 'deploy_started_at') AS with_deploy_start,
       count(*) FILTER (WHERE (data->'release') ? 'confirmed') AS with_confirmation
FROM core.record
WHERE type = 'todo' AND retired_at IS NULL AND data ? 'release';

SELECT count(*) AS confirm_tasks
FROM core.record
WHERE type = 'todo' AND retired_at IS NULL
  AND (data->>'op' = 'release_confirm' OR data #>> '{op,type}' = 'release_confirm');

SELECT value::jsonb->>'state' AS round_state, count(*) AS round_rows
FROM app_settings
WHERE key = 'release.round'
GROUP BY value::jsonb->>'state';
```
