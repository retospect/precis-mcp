# Plan markers and scoped plan passes: production effect (gr8889465)

This change makes the plan markers system-owned and refuses scoped
`plan_dispatch` passes on the new layout. It touches
`src/precis/workers/job_types/plan_dispatch.py` and
`src/precis/workers/job_types/__init__.py` (a job type). This note says what
production sees once it lands.

## Scoped plan_dispatch jobs are refused

A `plan_dispatch` job whose params carry a `roots` key (the key's presence
counts, empty or not, any value) is refused. A job without `roots`, the
ordinary full pass, queues and runs as before.

- **At both job doors** (the copied layout and the old layout), before
  anything is queued. The refusal is a pure params check (`refuse_params`
  on the job type spec), so the copied door runs it with no store read. The
  text is: `scoped plan passes are not on the new layout yet`, with the hint
  `submit plan_dispatch without roots`.
- **At the worker**, for a job already queued with `roots`: it ends failed
  (failure class `input`) with the same sentence (`SCOPED_REFUSAL`) and runs
  no pass. It is never turned into a full pass in its place; nothing is
  dispatched.

## Plan markers are system-owned

The plan-root tag and the membership tags, and the five plan data keys
(`gate`, `loop`, `generate`, `auto_close`, `op`), are system-owned. Ordinary
tag, put and edit calls refuse them. A supplied plan root must carry the
plan-root marker (a job naming an unmarked tracking tree is refused at the
copied door), and `verdict:moot` and the release pass are written by the
system, not by callers.

## Exposure today

While the factory stop is on, a worker-run `plan_dispatch` is a dry run
(`read_only_reason` makes `run_pass` write nothing). So a caller-submitted
scoped tick wrote nothing even before this change. The change closes the
path at the door, before the factory is armed, so a scoped tick can never
become a partial-plan pass with store-wide steps once the stop is lifted.

Who is affected: any caller that submits `plan_dispatch` with a `roots`
param, and any caller that wrote the plan tags or data keys through ordinary
tag, put or edit.

## How an operator sees it

- At submit: the refusal text above, from the job put, nothing queued.
- On a job queued earlier: status failed, the summary line
  `scoped plan passes are not on the new layout yet`, no pass counts in the
  job meta.
- On a marker write: the ordinary refusal for a system-owned tag or key.

## Rollback

Revert the commit. Both doors accept `roots` again and the worker runs the
scoped pass as before (a dry run while the factory stop is on). Nothing is
migrated, so no data step is needed; jobs that already ended failed with
`SCOPED_REFUSAL` stay failed and are resubmitted by hand.
