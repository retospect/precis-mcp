"""Deploy-lint: the vendor account of a builder host (gr562902).

Reto 2026-11-30 (S27 G2, S28 a, S37 b): the lane CLIs run as a second
account through the worker's sudo hop (src/precis/utils/run_as.py); the
role creates that account and its directories, nothing more. It must hold
nothing of the worker's (no DB login, no shared group, no docker, no sudo),
install no sudoers rule (the operator does, from the arming runbook), and
set PRECIS_RUN_AS on the unit only behind its own switch. Pure YAML/Jinja
walks, as in test_deploy_builder_user.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tests.test_deploy_builder_user import _defaults, _eval, _task, _tasks, _unit_env

_ROLE = (
    Path(__file__).resolve().parent.parent / "deploy" / "roles" / "precis_builder_host"
)
_RUNBOOK = (
    Path(__file__).resolve().parent.parent
    / "docs"
    / "runbooks"
    / "dark-factory-arming.md"
)


def _all_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tasks:
        out.append(t)
        out.extend(_all_tasks(t.get("block") or []))
    return out


def test_vendor_account_is_off_by_default() -> None:
    d = _defaults()
    assert d["precis_vendor_user"] == ""
    assert _eval(d["precis_vendor_manage"], precis_vendor_user="") == "False"
    assert _eval(d["precis_vendor_manage"], precis_vendor_user="agent") == "True"
    assert d["precis_vendor_run_as"] is False


def test_vendor_home_follows_the_account() -> None:
    d = _defaults()
    for os_family, home in (("linux", "/home/agent"), ("darwin", "/Users/agent")):
        assert (
            _eval(
                d["precis_vendor_home"], os_family=os_family, precis_vendor_user="agent"
            )
            == home
        )


def test_main_imports_vendor_tasks_only_when_set() -> None:
    task = _task(_tasks(), "Vendor account and its directories")
    assert task["ansible.builtin.import_tasks"] == "vendor.yml"
    assert task["when"] == "precis_vendor_manage | bool"
    guard = _task(_tasks(), "Run-as needs the vendor account")
    assert guard["ansible.builtin.assert"]["that"] == "precis_vendor_manage | bool"


def test_linux_vendor_account_is_locked_and_ungrouped() -> None:
    acct = _task(_tasks("vendor.yml"), "Vendor account (Linux")
    user = acct["ansible.builtin.user"]
    assert user["password_lock"] is True
    assert user["groups"] == "" and user["append"] is False
    assert "password" not in user


def test_vendor_account_is_never_the_worker_deploy_or_root() -> None:
    check = _task(_tasks("vendor.yml"), "The vendor account is its own account")
    that = " ".join(check["ansible.builtin.assert"]["that"])
    assert "precis_builder_user" in that and "deploy" in that and "root" in that


def test_vendor_tasks_hold_nothing_of_the_workers() -> None:
    text = (_ROLE / "tasks" / "vendor.yml").read_text(encoding="utf-8")
    body = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    for forbidden in (
        "sudoers",
        "visudo",
        "NOPASSWD",
        "pgpass",
        "docker",
        ".ssh",
        "precis_builder_dsn",
    ):
        assert forbidden not in body, forbidden
    for t in _all_tasks(_tasks("vendor.yml")):
        user = t.get("ansible.builtin.user")
        if user:
            assert user.get("groups", "") == "", t["name"]


def test_no_role_installs_a_sudoers_rule_for_the_hop() -> None:
    """S37 b: the rule is Reto's, installed by hand from the runbook."""
    for path in (_ROLE / "tasks").glob("*.yml"):
        body = "\n".join(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        assert "/etc/sudoers" not in body, path.name
    runbook = _RUNBOOK.read_text(encoding="utf-8")
    assert "coder SLICE_HOST=(agent)" in runbook


def test_vendor_directories_match_the_runbook() -> None:
    tasks = _tasks("vendor.yml")
    home = _task(tasks, "Vendor home")["ansible.builtin.file"]
    assert home["owner"] == "{{ precis_vendor_user }}" and home["mode"] == "0711"
    area = _task(tasks, "Vendor slice area")
    assert area["ansible.builtin.file"]["mode"] == "0755"
    assert "{{ precis_vendor_home }}/precis-slices" in area["loop"]
    ops = _task(tasks, "Worker slice-ops directory")["ansible.builtin.file"]
    assert ops["owner"] == "{{ precis_builder_user }}" and ops["mode"] == "0700"


def test_unit_env_has_no_run_as_by_default() -> None:
    env = _unit_env(os_family="linux", precis_builder_home="/home/coder")
    assert "PRECIS_RUN_AS" not in env and "PRECIS_SLICE_OPS_DIR" not in env
    assert env["PRECIS_DEVIN_BIN"] == "/home/coder/.local/bin/devin"


def test_unit_env_sets_run_as_only_behind_its_switch() -> None:
    env = _unit_env(
        os_family="linux",
        precis_builder_home="/home/coder",
        precis_vendor_run_as=True,
        precis_vendor_user="agent",
        precis_vendor_home="/home/agent",
        precis_builder_slice_ops_dir="/home/coder/precis-slice-ops",
    )
    assert env["PRECIS_RUN_AS"] == "agent"
    assert env["PRECIS_SLICE_OPS_DIR"] == "/home/coder/precis-slice-ops"
    assert env["PRECIS_DEVIN_BIN"] == "/home/agent/.local/bin/devin"
    assert env["PGPASSFILE"] == "/home/coder/.pgpass", "the DB login stays the worker's"


def test_defaults_parse() -> None:
    assert isinstance(
        yaml.safe_load((_ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")),
        dict,
    )
