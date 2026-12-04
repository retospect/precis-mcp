"""Read guide examples and run the resolve and differential checks in process.

With no runtime, run_example checks the registry and wrapper forwarding. With
a test runtime it returns the host's actual answer. Callers compare that
answer with the old verb, including its error bit and any checked annotation.
"""

from __future__ import annotations

import re
from typing import NamedTuple
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent

from precis.mcpd.host import get_host
from precis.runtime import PrecisRuntime
from precis.skill_audit import Example as Example
from precis.skill_audit import calls_in as calls_in
from precis.skill_audit import dry_run
from precis.tools import core
from tests._mcpd_drycall import DryCall


class Outcome(NamedTuple):
    text: str
    is_error: bool

    @classmethod
    def from_result(cls, result: str | CallToolResult) -> Outcome:
        """Read either the old core verb's answer or the new host's answer."""
        if isinstance(result, str):
            return cls(result, False)
        text = "\n".join(p.text for p in result.content if isinstance(p, TextContent))
        return cls(text, result.isError)


def run_example(
    example: Example,
    *,
    runtime: PrecisRuntime | None = None,
    dry: DryCall | None = None,
) -> Outcome:
    """Resolve and dry-run, or execute on the explicitly supplied test runtime.

    Dry mode reports a refusal for any invalid batch member so partial success
    cannot hide drift. The live path preserves the host's batch semantics.
    Negative markers are expectations for callers to assert on either path.
    """
    host = get_host()
    if runtime is not None:
        if dry is not None or example.placeholder:
            raise ValueError("live execution needs a literal example and no DryCall")
        with patch.object(core, "_runtime", runtime):
            return Outcome.from_result(host.execute(example.tool, example.arguments))

    # The same registry without the production runtime availability probe on
    # catalogue help: building and resolving examples must need no store.
    text, is_error = dry_run(
        example.tool, example.arguments, dry if dry is not None else DryCall()
    )
    return Outcome(text, is_error)


def outcome_class(outcome: Outcome) -> str:
    """Return ok, the exact refusal code, or error for an unlabelled failure."""
    if not outcome.is_error:
        return "ok"
    marker = re.search(r"^\[error:([^\]\n]+)\]", outcome.text, flags=re.MULTILINE)
    return marker[1] if marker else "error"
