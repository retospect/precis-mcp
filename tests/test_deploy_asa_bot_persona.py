"""Deployment contracts for the Asa persona and retired agent sync."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

_ROLE = Path(__file__).resolve().parents[1] / "deploy" / "roles" / "asa_bot"


def _tasks() -> dict[str, dict[str, Any]]:
    tasks = yaml.safe_load((_ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
    return {task["name"]: task for task in tasks}


def test_cleanup_only_selects_files_stamped_by_the_retired_sync() -> None:
    tasks = _tasks()
    find = tasks["Find specialist agent files written by the retired sync"]
    selection = find["ansible.builtin.find"]
    assert selection["paths"] == "/Users/hermes/.claude/agents"
    assert selection["patterns"] == "*.md"
    assert set(selection["excludes"]) == {"asa.md", "mcp-critic.md"}
    assert selection["file_type"] == "file"
    assert selection["read_whole_file"]
    assert not selection.get("recurse", False)
    marker = re.compile(selection["contains"])
    header = (
        "---\nname: coder\n"
        "description: Specialist agent for coder tasks (synced from grimoire/agents/).\n"
    )
    assert marker.search(header + "---\n\nOld profile\n")
    assert marker.search(header + "tools: Read, Glob, Grep, Agent, mcp__precis\n---\n")
    assert not marker.search("---\nname: coder\ndescription: Custom profile\n---\n")
    assert not marker.search("Documentation quoting an example:\n" + header + "---\n")
    assert not marker.search(header.replace("name: coder", "name: reviewer") + "---\n")
    remove = tasks["Remove retired specialist agent files"]
    assert remove["loop"] == "{{ " + find["register"] + ".files }}"
    assert remove["ansible.builtin.file"] == {
        "path": "{{ item.path }}",
        "state": "absent",
    }


@pytest.mark.parametrize(
    ("source_stat", "target_stat", "expected"),
    [
        ({"isreg": True}, {}, "copy"),
        ({"exists": False}, {"isreg": True}, "keep"),
        ({"exists": False}, {"exists": False}, "fail"),
        ({"isreg": False}, {"isreg": False}, "fail"),
    ],
)
def test_persona_deploy_handles_missing_source(
    source_stat: dict[str, bool], target_stat: dict[str, bool], expected: str
) -> None:
    tasks = _tasks()
    check_name = "Check the SOUL.md source on the controller"
    fallback_name = (
        "Keep the deployed persona when the controller has no SOUL.md source"
    )
    deploy_name = "Deploy SOUL.md"
    order = list(tasks)
    assert (
        order.index(check_name) < order.index(fallback_name) < order.index(deploy_name)
    )
    check = tasks[check_name]
    assert check["delegate_to"] == "localhost"
    assert check["become"] is False
    copy = tasks[deploy_name]
    assert check["ansible.builtin.stat"]["path"] == copy["ansible.builtin.copy"]["src"]
    assert copy["ansible.builtin.copy"]["src"] == "{{ asa_bot_soul_source }}"

    fallback = tasks[fallback_name]
    target_check, failure, note = fallback["block"]
    assert "delegate_to" not in target_check
    assert target_check["become"] is True
    assert (
        target_check["ansible.builtin.stat"]["path"]
        == copy["ansible.builtin.copy"]["dest"]
    )
    assert "Set asa_bot_soul_source" in failure["ansible.builtin.fail"]["msg"]
    assert "Keeping" in note["ansible.builtin.debug"]["msg"]
    assert "when" not in note

    evaluate = Environment(undefined=StrictUndefined).compile_expression
    facts = {check["register"]: {"stat": source_stat}}
    actions = []
    if evaluate(fallback["when"])(**facts):
        facts[target_check["register"]] = {"stat": target_stat}
        actions.append("fail" if evaluate(failure["when"])(**facts) else "keep")
    if evaluate(copy["when"])(**facts):
        actions.append("copy")
    assert actions == [expected]
