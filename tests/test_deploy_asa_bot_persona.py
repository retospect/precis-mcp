"""Deployment contracts for the Asa persona and retired agent sync."""

import re
from pathlib import Path
from typing import Any

import yaml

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


def test_missing_controller_persona_fails_before_deployed_soul_can_be_replaced() -> (
    None
):
    defaults = yaml.safe_load((_ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    assert (
        defaults["asa_bot_soul_source"]
        == "{{ lookup('env', 'HOME') }}/work/grimoire/agents/asa.md"
    )
    tasks = _tasks()
    check_name = "Check the SOUL.md source on the controller"
    fail_name = "Require a SOUL.md source file before replacing the deployed persona"
    deploy_name = "Deploy SOUL.md"
    order = list(tasks)
    assert order.index(check_name) < order.index(fail_name) < order.index(deploy_name)
    check = tasks[check_name]
    assert check["delegate_to"] == "localhost"
    assert check["become"] is False
    assert check["ansible.builtin.stat"]["path"] == "{{ asa_bot_soul_source }}"
    failure = tasks[fail_name]
    assert failure["when"] == f"not ({check['register']}.stat.isreg | default(false))"
    message = failure["ansible.builtin.fail"]["msg"]
    assert "Set asa_bot_soul_source" in message
    assert "\n" not in message
    assert (
        tasks[deploy_name]["ansible.builtin.copy"]["src"] == "{{ asa_bot_soul_source }}"
    )
