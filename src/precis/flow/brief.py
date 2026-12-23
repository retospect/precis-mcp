"""What one session is told: the skill, the todo, the plan and the runner's facts."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources

from precis.flow.rules import Chain
from precis.flow.template import Step

#: Longest block of runner output or diff that a brief carries.
BLOCK_CHARS = 60_000

#: Told to every session: a repository's conventions may ask for tools that a
#: session does not have, and a model that takes them as binding gives up.
SESSION = (
    "This session has the clone in the current directory and nothing else: no MCP "
    "tools, no memory graph and no service of the repository. Where the "
    "repository's conventions ask for one of those, skip that rule and go on. "
    "A tool that is missing is never a reason to answer BLOCK."
)


@dataclass(frozen=True, slots=True)
class Todo:
    id: int
    text: str
    comments: tuple[str, ...] = ()


def skill(name: str) -> str:
    """The packaged brief of one role."""
    path = resources.files("precis.flow").joinpath("skills", f"{name}.md")
    return path.read_text(encoding="utf-8").strip()


def clip(text: str, limit: int = BLOCK_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[cut: {len(text) - limit} more characters]"


def brief(
    step: Step,
    chain: Chain,
    todo: Todo,
    attempt: str,
    blocks: Sequence[tuple[str, str]] = (),
) -> str:
    """The whole prompt of one session.

    ``attempt`` says what this session starts from and how to run the checks;
    ``blocks`` are titled runner outputs, such as the diff for a review.
    """
    parts = [
        skill(step.skill),
        "",
        SESSION,
        "",
        f"== Todo td{todo.id}",
        todo.text,
        "",
        "Comments on the todo (oldest first):",
        *([f"- {c}" for c in todo.comments] or ["(none)"]),
    ]
    if chain.plan is not None:
        plan = json.dumps(chain.plan, indent=1)
        parts += ["", "== Plan of the plan step (binding)", plan]
    if chain.receipt is not None:
        receipt = json.dumps(chain.receipt, indent=1)
        parts += ["", "== Receipt of the previous step (written by the runner)"]
        parts.append(clip(receipt))
    parts += ["", "== This attempt", attempt]
    if chain.findings:
        parts += ["", "== Findings of the last review", *chain.findings]
    for title, text in blocks:
        parts += ["", f"== {title}", clip(text)]
    if chain.report:
        parts += [
            "",
            "== The previous attempt at this step failed. The runner's report:",
        ]
        parts.append(clip(chain.report))
    return "\n".join(parts)
