"""The job types a chain's steps run as.

Kept apart from the runner code so that discovering the job types imports
nothing heavy: the dispatcher loads the steps when a row is run.
"""

from __future__ import annotations

from typing import Any

from precis.workers.job_types import JobTypeSpec

_PARAMS = {
    "type": "object",
    "properties": {"flow": {"type": "string"}, "pc": {"type": "string"}},
    "required": ["flow", "pc"],
}


def _dispatch(ctx: Any, spec: JobTypeSpec) -> None:
    if ctx.meta.get("workflow_version") == 2:
        from precis.flow import workflow

        workflow.dispatch(ctx, spec)
        return
    from precis.flow.steps import dispatch

    dispatch(ctx, spec)


def _spec(name: str, description: str) -> JobTypeSpec:
    return JobTypeSpec(
        name=name,
        params_schema=_PARAMS,
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        description=description,
        dispatch=_dispatch,
    )


def llm_code() -> JobTypeSpec:
    return _spec("llm_code", "One step of a chain: a session that changes files.")


def llm_ro() -> JobTypeSpec:
    return _spec("llm_ro", "One step of a chain: a session that only reads.")


def compute() -> JobTypeSpec:
    return _spec("compute", "One deterministic step of a workflow.")
