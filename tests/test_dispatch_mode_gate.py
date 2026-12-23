"""Check the edit guide against the choices available in this host."""

import re
from pathlib import Path

from precis.content import registry
from precis.handlers.job import JobHandler
from precis.mcpd import _inventory


def test_documented_modes_match_handlers() -> None:
    guide = (
        Path(__file__).resolve().parents[1]
        / "src/precis/data/skills/precis-edit-help.md"
    )
    prose = guide.read_text(encoding="utf-8")
    documented = set(re.findall(r'(?:\x60mode=|"mode":\s*")([a-z-]+)', prose))
    assert documented == {"replace", "find-replace"}
    for kind in sorted(registry.BUILTINS):
        handler = registry.handler_class(kind)
        if handler.spec.supports("edit"):
            assert set(handler.door_choices("edit")["mode"]) == documented
        if handler.spec.supports("put"):
            assert not handler.door_choices("put").get("mode")


def test_job_put_lists_only_submission_fields() -> None:
    inventory = _inventory.argument_set(JobHandler, "put")
    assert {"mode", "id"}.isdisjoint(inventory)
    assert {"job_type", "parent_id", "params"} <= inventory.keys()
    assert JobHandler.spec.modes == ()
