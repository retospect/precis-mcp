"""Check both managed worker units with an isolated, credential-free inventory."""

from __future__ import annotations

import plistlib
import shlex
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
ROLE = DEPLOY / "roles/service_unit"
ENV = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
ENV.filters["combine"] = lambda first, second: {**first, **second}


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _render(values: dict[str, Any], variables: dict[str, Any]) -> dict[str, Any]:
    return {
        k: ENV.from_string(v).render(**variables) if isinstance(v, str) else v
        for k, v in values.items()
    }


def _unit(platform: str, host: str, selected: list[str]) -> tuple[str, dict[str, str]]:
    (play,) = _load(DEPLOY / "worker.yml")
    model = bool({"llm_task", "draft_turn"}.intersection(selected))
    local = {
        "inventory_hostname": host,
        "os_family": platform,
        "precis_worker_venv": "/opt/precis/worker/releases/example/venv",
        "precis_worker_dsn": "postgresql://worker@queue.example.org:5432/precis_test",
        "precis_worker_services": selected,
        "precis_suspended_job_types": "hold_test",
        "precis_worker_llm_model": "local/model" if model else "",
        "precis_worker_llm_port": "8000" if model else "",
        "precis_worker_llm_disable_thinking": model,
    }
    inputs = play["vars"]
    local.update(_render(inputs, local))
    environment = _render(inputs["worker_environment"], local)
    activation = play["tasks"][-1]
    assert activation["ansible.builtin.include_role"] == {"name": "service_unit"}
    condition = ENV.compile_expression(activation["when"])
    assert not condition(**local)
    assert not condition(**local, precis_worker_activate_host="another-host")
    assert condition(**local, precis_worker_activate_host=host)
    unit = _render(activation["vars"], local)
    assert unit["service_unit_env"] == str(local["worker_environment"])
    unit["service_unit_env"] = environment
    settings = _load(ROLE / "defaults/main.yml")
    settings["ansible_managed"] = "Managed by Ansible"
    settings.update(unit)
    settings = _render(settings, settings)
    filename = "launchd.plist.j2" if platform == "darwin" else "systemd.service.j2"
    source = (ROLE / "templates" / filename).read_text(encoding="utf-8")
    rendered = ENV.from_string(source).render(**settings)
    if platform == "darwin":
        data = plistlib.loads(rendered.encode())
        assert data["Label"] == "com.precis.worker" and data["KeepAlive"] is True
        assert data["UserName"] == "deploy"
        shell, flag, command = data["ProgramArguments"]
        assert [shell, flag] == ["/bin/bash", "-c"] and command.startswith("exec ")
        return command.removeprefix("exec "), data["EnvironmentVariables"]
    assert "User=deploy" in rendered and "Restart=always" in rendered
    commands = [
        line.removeprefix("ExecStart=")
        for line in rendered.splitlines()
        if line.startswith("ExecStart=")
    ]
    assert len(commands) == 1
    result = {}
    for line in rendered.splitlines():
        if line.startswith("Environment="):
            (item,) = shlex.split(line.removeprefix("Environment="))
            key, value = item.split("=", 1)
            assert key not in result
            result[key] = value
    return commands[0], result


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize(
    "selected",
    [
        [],
        ["derive", "wake_runner"],
        ["factory_check"],
        ["llm_task"],
        ["draft_turn"],
        ["draft_docx"],
        ["llm_task", "draft_turn", "draft_docx"],
    ],
)
def test_one_worker_per_host_with_explicit_selection(
    platform: str, selected: list[str]
) -> None:
    """The deployment matches the machine plan and preserves operator suspensions."""
    command, env = _unit(platform, "maple", selected)
    assert (
        command
        == "/opt/precis/worker/releases/example/venv/bin/precis worker --profile all"
    )
    assert env["PRECIS_NODE"] == env["PRECIS_HOST_NAME"] == "maple"
    assert env["PRECIS_PROCESS"] == "precis-worker"
    assert env["PRECIS_WORKER_SERVICES"] == ",".join(selected)
    model = bool({"llm_task", "draft_turn"}.intersection(selected))
    assert env["PRECIS_LLM_TASK_MODEL"] == ("local/model" if model else "")
    assert env["PRECIS_LLM_TASK_PORT"] == ("8000" if model else "")
    assert env["PRECIS_LLM_TASK_DISABLE_THINKING"] == ("1" if model else "0")
    assert (
        env["PRECIS_DRAFT_LOCAL"]
        == env["PRECIS_DRAFT_LOCAL_ONLY"]
        == ("1" if "draft_turn" in selected else "0")
    )
    assert "PRECIS_DRAFT_ROUTES_FILE" not in env
    assert env["PRECIS_JOB_RUN"] == "1" and env["PRECIS_AUTO_MIGRATE"] == "0"
    assert env["PRECIS_CORE_KINDS"] == "memory,todo,alert,seal"
    assert env["PRECIS_EMBEDDER"] == "remote"
    assert env["PRECIS_EMBEDDER_URL"] == "http://127.0.0.1:8181"
    assert env["HOME"] == (
        "/var/lib/precis" if platform == "linux" else "/Users/deploy"
    )
    assert env["PGPASSFILE"] == (
        "/home/deploy/.pgpass" if platform == "linux" else "/Users/deploy/.pgpass"
    )
    assert set(env["PRECIS_SUSPENDED_JOB_TYPES"].split(",")) == {
        "hold_test",
        "factory_tick",
        "factory_run",
        "factory_check",
        "factory_land",
    }


def test_worker_deployment_has_a_read_only_preflight() -> None:
    """Validate the exact executable as the deployment account before activation."""
    (play,) = _load(DEPLOY / "worker.yml")
    assert play["hosts"] == "precis_worker_nodes"
    tasks = play["tasks"]
    (inspect,) = [item for item in tasks if "ansible.builtin.command" in item]
    assert inspect["become_user"] == "deploy"
    assert inspect["environment"] == "{{ worker_environment }}"
    assert inspect["ansible.builtin.command"]["argv"] == [
        "{{ worker_executable }}",
        "worker",
        "--profile",
        "all",
        "--show-services",
    ]
    assert inspect["changed_when"] is False
    assert len([item for item in tasks if "ansible.builtin.include_role" in item]) == 1
    group = _load(DEPLOY / "inventory.example/worker.yml")["precis_worker_nodes"]
    assert {row["os_family"] for row in group["hosts"].values()} == {"darwin", "linux"}
    assert all(
        isinstance(row["precis_worker_services"], list)
        for row in group["hosts"].values()
    )
