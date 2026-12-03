"""Deploy-lint: the dedicated builder user (`coder`) is least-privilege.

roles/precis_builder_host runs the builder worker, the lane CLIs, the
checkout and the MCP tunnel as `precis_builder_user`. For anything but
`deploy` the role creates the account (no password, no sudo, no extra
groups), keeps it OFF the root-equivalent docker group (rootless docker on
Linux, its own colima on macOS), gives it a `.pgpass` with only the DB login
its worker uses, and confines the tunnel key to the one forward. Pure
YAML/Jinja walks, no ansible needed (same approach as
test_deploy_orphan_worker_lanes.py). The deploy default must keep rendering
what it rendered before.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

_DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
_ROLE = _DEPLOY / "roles" / "precis_builder_host"
_PGPASS = _DEPLOY / "roles" / "pgpass"


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _tasks(name: str = "main.yml") -> list[dict[str, Any]]:
    return _yaml(_ROLE / "tasks" / name)


def _task(tasks: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    found = [t for t in tasks if str(t.get("name", "")).startswith(prefix)]
    assert len(found) == 1, f"expected one task starting {prefix!r}, got {len(found)}"
    return found[0]


def _defaults() -> dict[str, Any]:
    return _yaml(_ROLE / "defaults" / "main.yml")


def _env() -> jinja2.Environment:
    """Jinja with the two ansible filters the role's expressions use."""
    env = jinja2.Environment(trim_blocks=True, keep_trailing_newline=True)
    env.filters["combine"] = _combine
    env.filters["to_json"] = json.dumps
    env.filters["bool"] = lambda v: v is True or str(v).lower() in ("true", "yes", "1")
    return env


def _eval(expr: str, **ctx: Any) -> str:
    return _env().from_string(expr).render(**ctx)


def _combine(base: dict[str, Any], *more: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for m in more:
        out.update(m)
    return out


# ── defaults: deploy unchanged, coder managed ──────────────────────────


def test_deploy_keeps_its_home_and_manages_nothing() -> None:
    d = _defaults()
    for os_family, home in (("darwin", "/Users/deploy"), ("linux", "/home/deploy")):
        ctx = {"os_family": os_family, "precis_builder_user": "deploy"}
        assert _eval(d["precis_builder_home"], **ctx) == home
        assert _eval(d["precis_builder_manage_user"], **ctx) == "False"
        assert _eval(d["precis_builder_rootless_docker"], **ctx) == "False"


def test_coder_home_follows_the_user_and_is_managed() -> None:
    d = _defaults()
    for os_family, home in (("darwin", "/Users/coder"), ("linux", "/home/coder")):
        ctx = {"os_family": os_family, "precis_builder_user": "coder"}
        assert _eval(d["precis_builder_home"], **ctx) == home
        assert _eval(d["precis_builder_manage_user"], **ctx) == "True"
    linux = {"os_family": "linux", "precis_builder_user": "coder"}
    mac = {"os_family": "darwin", "precis_builder_user": "coder"}
    rootless = d["precis_builder_rootless_docker"]
    assert _eval(rootless, precis_builder_manage_user=True, **linux) == "True"
    assert _eval(rootless, precis_builder_manage_user=True, **mac) == "False", (
        "macOS uses colima, never the Linux rootless path"
    )


def test_the_role_names_no_fixed_home() -> None:
    """No path in the role hardcodes deploy's home: the user is a variable."""
    for path in [*(_ROLE / "tasks").glob("*.yml"), _ROLE / "defaults" / "main.yml"]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"/(Users|home)/deploy", text), path.name


def test_pgpass_roles_follow_the_workers_dsn() -> None:
    roles = _defaults()["precis_builder_pg_roles"]
    assert len(roles) == 1
    assert _eval(roles[0]) == "agent_rw"
    assert _eval(roles[0], precis_db_own_cutover_done=True) == "precis_system"
    for forbidden in ("admin", "agent_ro", "precis_owner", "precis_ingress"):
        assert forbidden not in roles[0]


# ── the account ────────────────────────────────────────────────────────


def test_linux_account_is_locked_ungrouped_and_private() -> None:
    tasks = _tasks("user.yml")
    acct = _task(tasks, "Builder user account (Linux")
    user = acct["ansible.builtin.user"]
    assert user["password_lock"] is True
    assert user["groups"] == "" and user["append"] is False
    assert user["system"] is True and user["shell"] == "/bin/bash"
    assert "password" not in user
    home = _task(tasks, "Builder home is private")
    assert home["ansible.builtin.file"]["mode"] == "0700"
    text = (_ROLE / "tasks" / "user.yml").read_text(encoding="utf-8")
    assert "sudo" not in yaml.safe_dump(acct).lower()
    assert "docker" not in yaml.safe_dump(acct).lower()
    assert "NOPASSWD" not in text


def test_macos_account_is_a_standard_user_checked_against_admin() -> None:
    block = _task(_tasks("user.yml"), "Builder user account (macOS)")["block"]
    create = _task(block, "Create the builder account")
    cmd = " ".join(str(create["ansible.builtin.command"]).split())
    assert "sysadminctl -addUser" in cmd
    assert "-admin" not in cmd and "-password" not in cmd
    assert "-GID" in cmd, "own primary group, like the Linux account"
    guard = _task(block, "The builder account must not be an administrator")
    assert "_builder_admin_probe.rc != 0" in str(
        guard["ansible.builtin.assert"]["that"]
    )


def test_macos_account_has_no_blank_password_and_is_hidden() -> None:
    block = _task(_tasks("user.yml"), "Builder user account (macOS)")["block"]
    names = [t["name"] for t in block]

    def idx(prefix: str) -> int:
        return names.index(_task(block, prefix)["name"])

    setpw = _task(block, "Set a random builder password")
    cmd = " ".join(str(setpw["ansible.builtin.shell"]).split())
    assert "dscl . -passwd /Users/{{ precis_builder_user }}" in cmd
    assert "openssl rand -base64" in cmd
    assert setpw["no_log"] is True, "the password must never be printed"
    cond = setpw["when"]
    assert "_builder_user_probe.rc != 0" in cond
    assert "_builder_blank_before.rc == 0" in cond
    assert _task(block, "Probe for a blank builder password")["no_log"] is True

    hide = _task(block, "Hide the builder account")
    assert (
        hide["ansible.builtin.command"]
        == "dscl . -create /Users/{{ precis_builder_user }} IsHidden 1"
    )

    # A fresh account has no IsHidden key: dscl exits 0 with empty stdout.
    # The condition must hide it then, not fail indexing an empty list.
    jinja2 = pytest.importorskip("jinja2")
    when = jinja2.Environment().compile_expression(hide["when"])
    assert when(_builder_hidden_probe={"rc": 0, "stdout": ""}) is True
    assert when(_builder_hidden_probe={"rc": 1, "stdout": ""}) is True
    assert (
        when(_builder_hidden_probe={"rc": 0, "stdout": "dsAttrTypeNative:IsHidden: 1"})
        is False
    )

    guard = _task(block, "The builder account must not accept a blank password")
    assert "_builder_blank_after.rc != 0" in str(
        guard["ansible.builtin.assert"]["that"]
    )
    after = _task(block, "Probe the builder password again")
    assert after["ansible.builtin.command"] == (
        'dscl . -authonly {{ precis_builder_user }} ""'
    )
    assert after["register"] == "_builder_blank_after"
    assert after["no_log"] is True
    assert idx("Create the builder account") < idx("Probe for a blank")
    assert idx("Probe for a blank") < idx("Set a random builder password")
    assert idx("Set a random builder password") < idx(
        "Probe the builder password again"
    )
    assert idx("Probe the builder password again") < idx(
        "The builder account must not accept"
    )


def test_deploy_is_never_created_by_this_role() -> None:
    main = _tasks()
    for prefix in ("Builder user account", "Builder user's own .pgpass"):
        assert _task(main, prefix)["when"] == "precis_builder_manage_user | bool"
    refuse = _task(_tasks("user.yml"), "Refuse to manage the deploy account")
    assert "!= 'deploy'" in refuse["ansible.builtin.assert"]["that"]


# ── docker: never the docker group for coder ───────────────────────────


def test_docker_group_is_deploy_only() -> None:
    grp = _task(_tasks(), "Put the deploy user in the docker group")
    assert "not (precis_builder_manage_user | bool)" in grp["when"]
    assert grp["ansible.builtin.user"]["groups"] == "docker"
    # Nothing in the managed-user path adds a group.
    for name in ("user.yml", "docker_rootless.yml", "colima.yml"):
        text = (_ROLE / "tasks" / name).read_text(encoding="utf-8")
        assert not re.search(r"groups:\s*docker", text), name


def test_system_docker_install_is_skipped_for_the_rootless_user() -> None:
    main = _tasks()
    for prefix in ("Check for an existing docker daemon", "Install docker + compose"):
        assert (
            "not (precis_builder_rootless_docker | bool)" in _task(main, prefix)["when"]
        )
    rootless = _task(main, "Rootless docker for the builder user")
    assert rootless["when"] == "precis_builder_rootless_docker | bool"


def test_rootless_docker_setup_covers_the_moving_parts() -> None:
    tasks = _tasks("docker_rootless.yml")
    packages = {
        p
        for t in tasks
        if "ansible.builtin.apt" in t
        for p in (
            t["ansible.builtin.apt"]["name"]
            if isinstance(t["ansible.builtin.apt"]["name"], list)
            else [t["ansible.builtin.apt"]["name"]]
        )
    }
    assert {"uidmap", "docker-ce-rootless-extras"} <= packages
    text = (_ROLE / "tasks" / "docker_rootless.yml").read_text(encoding="utf-8")
    assert "/etc/subuid" in text and "/etc/subgid" in text
    install = _task(tasks, "Install the rootless docker daemon")
    assert install["ansible.builtin.command"].startswith(
        "dockerd-rootless-setuptool.sh install"
    )
    assert install["become_user"] == "{{ precis_builder_user }}"
    linger = _task(tasks, "Enable linger")
    assert linger["ansible.builtin.command"].startswith("loginctl enable-linger")
    sock = _task(tasks, "Record the rootless docker socket")
    assert (
        sock["ansible.builtin.set_fact"]["_builder_docker_host"]
        == "unix:///run/user/{{ _builder_uid }}/docker.sock"
    )


def test_macos_user_gets_its_own_colima_unit() -> None:
    main = _task(_tasks(), "The builder user's own colima VM")
    assert "precis_builder_manage_user | bool" in main["when"]
    unit = _tasks("colima.yml")[0]["vars"]
    assert unit["service_unit_run_as"] == "{{ precis_builder_user }}"
    assert unit["service_unit_schedule"]["mode"] == "interval"
    assert not re.search(r"[<>&]", unit["service_unit_exec"]), (
        "the plist embeds the command unescaped"
    )


# ── the worker unit's environment ──────────────────────────────────────


def _unit_env(**ctx: Any) -> dict[str, Any]:
    task = _task(_tasks(), "render + load the builder worker unit")
    expr = task["vars"]["service_unit_env"]
    env = _env()
    base: dict[str, Any] = {
        "precis_shared_env": {"SHARED": "1"},
        "precis_builder_venv": "/opt/precis/venv",
        "precis_builder_dsn": "postgresql://x@h:1/db",
        "precis_fix_repo_dir": ctx["precis_builder_home"] + "/precis-fix-repo",
        "precis_autocatpath_kinetics_seconds": 60,
        "precis_builder_rootless_docker": False,
        "precis_builder_coverage_db_dir": (
            ctx["precis_builder_home"] + "/.cache/precis/coverage-db"
        ),
    }
    base["precis_builder_path"] = _eval(
        _defaults()["precis_builder_path"], **{**base, **ctx}
    )
    rendered = env.from_string(expr).render(**{**base, **ctx})
    return eval(rendered, {})


@pytest.mark.parametrize(
    ("os_family", "home", "platform_path"),
    [
        ("linux", "/home/coder", ""),
        ("darwin", "/Users/coder", "/opt/homebrew/bin:/Library/TeX/texbin:"),
    ],
)
def test_ship_toolchain_checks_the_unit_path(
    os_family: str, home: str, platform_path: str
) -> None:
    unit = _unit_env(os_family=os_family, precis_builder_home=home)
    check = _task(_tasks("toolchain.yml"), "The ship tools resolve")
    assert _eval(check["environment"]["PATH"], precis_builder_path=unit["PATH"]) == (
        f"/opt/precis/venv/bin:{home}/.local/bin:{platform_path}"
        "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    )


def test_gate_extras_sync_covers_unmanaged_builders() -> None:
    """gr702380 review: a `deploy` builder's checkout serves lands the
    same way a managed one's does — the extras tasks must not gate on
    precis_builder_manage_user."""
    tasks = _tasks("toolchain.yml")
    for prefix in (
        "Read the gate checkout lockfile checksum",
        "Read the last successful gate sync marker",
        "Probe the checkout venv for the gate extras",
        "Sync and record the checkout gate extras",
    ):
        task = _task(tasks, prefix)
        when = task.get("when") or []
        if isinstance(when, str):
            when = [when]
        assert not any("manage_user" in str(cond) for cond in when), prefix


def test_gate_extras_sync_resolves_uv_on_the_unit_path() -> None:
    """A `deploy` builder's uv comes from the worker plays, not
    ~/.local/bin — the sync resolves `uv` through the unit PATH."""
    block = _task(_tasks("toolchain.yml"), "Sync and record")
    assert block["environment"]["PATH"] == "{{ precis_builder_path }}"
    sync = _task(block["block"], "Sync the checkout venv")
    argv = sync["ansible.builtin.command"]["argv"]
    assert "['uv', 'sync', '--locked']" in argv


def test_gate_extras_retry_until_the_current_lock_was_synced() -> None:
    sync = _task(_tasks("toolchain.yml"), "Sync and record")
    env = _env()
    env.filters["hash"] = lambda value, algorithm: hashlib.new(
        algorithm, value.encode("utf-8")
    ).hexdigest()
    should_sync = env.compile_expression(sync["when"][0])
    current = "new-lock web paper"
    old_marker = hashlib.sha256(b"old-lock web paper").hexdigest()
    current_marker = hashlib.sha256(current.encode("utf-8")).hexdigest()

    for marker, probe_rc, expected in (
        ({}, 0, True),
        ({"checksum": old_marker}, 0, True),
        ({"checksum": current_marker}, 1, True),
        ({"checksum": current_marker}, 0, False),
    ):
        assert (
            should_sync(
                _builder_sync_marker={"stat": marker},
                _builder_sync_record=current,
                _builder_extras_probe={"rc": probe_rc},
            )
            is expected
        )


def test_unit_env_points_docker_at_the_rootless_socket() -> None:
    env = _unit_env(
        os_family="linux",
        precis_builder_home="/home/coder",
        precis_builder_rootless_docker=True,
        _builder_uid="1234",
        _builder_docker_host="unix:///run/user/1234/docker.sock",
    )
    assert env["DOCKER_HOST"] == "unix:///run/user/1234/docker.sock"
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1234"
    assert env["HOME"] == "/home/coder"
    assert env["PGPASSFILE"] == "/home/coder/.pgpass"
    assert env["PRECIS_SLICE_ROOT"].startswith("/home/coder/")
    assert env["PRECIS_DEVIN_BIN"] == "/home/coder/.local/bin/devin"


def test_unit_env_for_deploy_and_macos_is_what_it_was() -> None:
    linux = _unit_env(os_family="linux", precis_builder_home="/home/deploy")
    assert "DOCKER_HOST" not in linux, "deploy on Linux uses the system socket"
    assert "XDG_RUNTIME_DIR" not in linux
    mac = _unit_env(os_family="darwin", precis_builder_home="/Users/coder")
    assert mac["DOCKER_HOST"] == "unix:///Users/coder/.colima/docker.sock"
    assert "XDG_RUNTIME_DIR" not in mac


def _slice_knobs(os_family: str, managed: bool) -> dict[str, Any]:
    """The role's per-slice defaults rendered for one host shape."""
    d = _defaults()
    return {
        k: _eval(str(d[k]), os_family=os_family, precis_builder_manage_user=managed)
        for k in (
            "precis_builder_slice_scope",
            "precis_builder_slice_tasks_max",
            "precis_builder_slice_memory_max",
            "precis_builder_slice_nproc",
        )
    }


@pytest.mark.parametrize(
    ("os_family", "managed", "scope", "nproc"),
    [
        ("linux", True, "auto", None),
        ("linux", False, "auto", None),
        ("darwin", True, "off", "2048"),
        ("darwin", False, "off", None),
    ],
)
def test_unit_env_carries_the_per_slice_bounds(
    os_family: str, managed: bool, scope: str, nproc: str | None
) -> None:
    """gr762463: the code keeps every slice bound off; this role turns them
    on for the builder unit — the scope on Linux, the nproc rlimit for a
    managed macOS user (its own account) and nowhere else."""
    home = ("/Users/" if os_family == "darwin" else "/home/") + "coder"
    env = _unit_env(
        os_family=os_family,
        precis_builder_home=home,
        **_slice_knobs(os_family, managed),
    )
    assert env["PRECIS_SLICE_SCOPE"] == scope
    assert env["PRECIS_SLICE_TASKS_MAX"] == "2048"
    assert env["PRECIS_SLICE_MEMORY_MAX"] == "25%"
    assert env.get("PRECIS_SLICE_NPROC") == nproc


def test_rootless_socket_parent_is_granted_to_the_codex_sandbox() -> None:
    """run_slice grants the DOCKER_HOST socket's parent as a writable root
    unless it is $HOME or an ancestor; /run/user/<uid> is neither."""
    from pathlib import PurePosixPath

    sock_dir = PurePosixPath(
        "unix:///run/user/1234/docker.sock".removeprefix("unix://")
    ).parent
    home = PurePosixPath("/home/coder")
    assert sock_dir != home and not home.is_relative_to(sock_dir)


# ── pgpass: only the worker's login, nothing copied into the repo ──────


def _render_pgpass(roles: list[str], secrets: dict[str, str]) -> str:
    env = _env()
    src = (_PGPASS / "templates" / "pgpass-user.j2").read_text(encoding="utf-8")
    return env.from_string(src).render(
        ansible_managed="managed",
        pgpass_user="coder",
        pgpass_user_roles=roles,
        pgpass_host="db.example",
        pgpass_port=6432,
        pgpass_database="precis_prod",
        lookup=lambda kind, name: secrets[name],
    )


def test_user_pgpass_carries_only_the_named_roles_lines() -> None:
    secrets = {
        "vault_pg_agent_rw_pass": "rw-secret",
        "vault_pg_admin_pass": "admin-secret",
        "vault_pg_agent_ro_pass": "ro-secret",
    }
    out = _render_pgpass(["agent_rw"], secrets)
    lines = [x for x in out.splitlines() if x and not x.startswith("#")]
    assert lines == [
        "db.example:6432:precis_prod:agent_rw:rw-secret",
        "db.example:6432:*:agent_rw:rw-secret",
    ]
    assert "admin" not in out and "ro-secret" not in out


def test_user_pgpass_task_is_private_and_no_log() -> None:
    tasks = _yaml(_PGPASS / "tasks" / "user.yml")
    place = _task(tasks, "Deploy .pgpass for")
    assert place["ansible.builtin.template"]["mode"] == "0600"
    assert place["ansible.builtin.template"]["owner"] == "{{ pgpass_user }}"
    assert place["no_log"] is True
    check = _task(tasks, "Assert the user's vault password")
    assert check["no_log"] is True
    # The variable name is assembled, never a literal credential name.
    assert not re.search(
        r"vault_[a-z]", (_PGPASS / "tasks" / "user.yml").read_text(encoding="utf-8")
    )


# ── the tunnel key is the user's own and confined ──────────────────────


def test_tunnel_key_is_confined_to_the_one_forward() -> None:
    block = _task(_tasks(), "Builder MCP tunnel")["block"]
    auth = _task(block, "Authorize the key on the MCP host")
    opts = auth["ansible.posix.authorized_key"]["key_options"]
    for needle in (
        "restrict",
        "port-forwarding",
        "permitopen=",
        'command="/bin/false"',
    ):
        assert needle in opts, needle
    gen = _task(block, "Generate the builder tunnel key")
    assert gen["become_user"] == "{{ precis_builder_user }}"
    assert _defaults()["precis_builder_tunnel_key"].startswith(
        "{{ precis_builder_home }}/"
    )


def test_checkout_is_owned_by_the_builder_user_and_home_stays_private() -> None:
    main = _tasks()
    parent = _task(main, "Ensure the slice checkout parent")
    f = parent["ansible.builtin.file"]
    assert f["owner"] == "{{ precis_builder_user }}"
    assert "'0700'" in f["mode"]
    clone = _task(main, "Clone/refresh the slice checkout")
    assert clone["become_user"] == "{{ precis_builder_user }}"
    unit = _task(main, "render + load the builder worker unit")
    assert unit["vars"]["service_unit_run_as"] == "{{ precis_builder_user }}"


def test_builder_user_gets_a_user_npm_prefix_and_a_first_devin_install() -> None:
    tasks = _tasks("user.yml")
    npmrc = _task(tasks, "Builder user's npm prefix")
    c = npmrc["ansible.builtin.copy"]
    assert c["dest"] == "{{ precis_builder_home }}/.npmrc"
    assert c["content"] == "prefix={{ precis_builder_home }}/.local\n"
    assert c["owner"] == "{{ precis_builder_user }}"
    assert c["mode"] == "0644"
    assert "when" not in npmrc, "npm prefix applies to Linux and macOS"
    bindir = _task(tasks, "Builder user's ~/.local/bin")
    f = bindir["ansible.builtin.file"]
    assert f["path"] == "{{ precis_builder_home }}/.local/bin"
    assert f["state"] == "directory" and f["owner"] == "{{ precis_builder_user }}"
    devin = _task(tasks, "First devin install")
    assert devin["become_user"] == "{{ precis_builder_user }}"
    assert devin["args"]["creates"] == "{{ precis_builder_home }}/.local/bin/devin"
    script = devin["ansible.builtin.shell"]
    assert "https://cli.devin.ai/install.sh" in script
    assert devin["timeout"] > 0
    assert "failed_when" not in devin and "ignore_errors" not in devin


def test_devin_installer_gets_no_stdin_and_success_is_the_binary() -> None:
    """The installer's interactive login exits 1 without a TTY: it runs with
    stdin from /dev/null, its exit code is ignored, and the play instead fails
    when the binary is missing or does not run."""
    devin = _task(_tasks("user.yml"), "First devin install")
    lines = [ln.strip() for ln in devin["ansible.builtin.shell"].splitlines()]
    assert 'bash "$installer" < /dev/null || true' in lines
    assert "curl | bash" not in " ".join(lines)
    assert not any(ln.startswith("curl") and "| bash" in ln for ln in lines)
    binary = "{{ precis_builder_home }}/.local/bin/devin"
    assert f"test -x {binary}" in lines
    assert f"{binary} --version > /dev/null" in lines
    assert lines.index(f"test -x {binary}") > lines.index(
        'bash "$installer" < /dev/null || true'
    ), "the binary check must come after the installer"
    head = devin["ansible.builtin.shell"].splitlines()[0]
    assert "-e" in head and "pipefail" in head, "a failed check must fail the play"
    assert devin["args"]["creates"] == binary


# ── bwrap under Ubuntu 24.04's AppArmor userns restriction ────────────
# codex sandboxes with bwrap, which needs an unprivileged user namespace;
# with kernel.apparmor_restrict_unprivileged_userns=1 it fails for every
# user. The role installs an unconfined, userns-only profile on the bwrap
# binaries and proves the builder user can run bwrap.

_USERNS_GATE = "(_builder_userns_probe.stdout | default('') | trim) == \"1\""


def test_bwrap_profile_grants_only_userns_and_covers_the_bwrap_binaries() -> None:
    text = (_ROLE / "files" / "precis-bwrap").read_text(encoding="utf-8")
    body = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert "userns," in body
    m = re.search(r"^profile precis-bwrap (\S+) flags=\(unconfined\) \{", text, re.M)
    assert m, "an unconfined profile named precis-bwrap"
    attach = m.group(1)
    assert "usr/bin/bwrap" in attach
    assert "codex-resources/bwrap" in attach, "codex's vendored bwrap too"
    rules = [
        ln for ln in body if ln.endswith(",") and not ln.startswith(("abi", "include"))
    ]
    assert rules == ["userns,"], "the profile grants nothing but userns"


def test_bwrap_profile_is_installed_only_on_linux_behind_the_sysctl_probe() -> None:
    main = _tasks()
    probe = _task(main, "Probe the AppArmor unprivileged-userns restriction")
    assert probe["when"] == 'os_family == "linux"'
    assert (
        probe["ansible.builtin.command"]
        == "sysctl -n kernel.apparmor_restrict_unprivileged_userns"
    )
    assert probe["changed_when"] is False and probe["failed_when"] is False
    reg = probe["register"]
    assert reg == "_builder_userns_probe"

    install = _task(main, "Install the bwrap AppArmor profile")
    c = install["ansible.builtin.copy"]
    assert c["src"] == "precis-bwrap"
    assert c["dest"] == "/etc/apparmor.d/precis-bwrap"
    assert (c["owner"], c["group"], c["mode"]) == ("root", "root", "0644")
    assert install["become"] is True
    assert 'os_family == "linux"' in install["when"]
    assert _USERNS_GATE in install["when"]

    load = _task(main, "Load the bwrap AppArmor profile")
    assert load["ansible.builtin.command"] == (
        "apparmor_parser -r /etc/apparmor.d/precis-bwrap"
    )
    assert load["become"] is True
    assert f"{install['register']} is changed" in load["when"]
    assert 'os_family == "linux"' in load["when"] and _USERNS_GATE in load["when"]


def test_bwrap_verify_runs_as_the_builder_user_and_fails_the_play() -> None:
    verify = _task(_tasks(), "Verify the builder user can run bwrap")
    assert verify["ansible.builtin.command"] == (
        "/usr/bin/bwrap --unshare-net --dev-bind / / true"
    )
    assert verify["become"] is True
    assert verify["become_user"] == "{{ precis_builder_user }}"
    assert verify["args"]["chdir"] == "/tmp"
    assert "failed_when" not in verify and "ignore_errors" not in verify
    assert 'os_family == "linux"' in verify["when"]
    assert _USERNS_GATE in verify["when"]


# ── the builder's own heartbeat identity (gr695674) ───────────────────
# A non-deploy builder user cannot ride the deploy unit's heartbeat: the
# probe sees a different home (/home/coder is 0700), so <host>'s
# resource_slots rows carry none of the builder's tokens and run_slice
# never places. Sharing the name is not an option either — two heartbeat
# passes under one host would retract each other's tokens every cycle.
# The unit therefore runs `heartbeat` itself under <host>-<user>, the
# same key the ssh_node claim reads (reserve_host == PRECIS_HOST_NAME).


def _exec(**ctx: Any) -> str:
    task = _task(_tasks(), "render + load the builder worker unit")
    return _eval(task["vars"]["service_unit_exec"], **ctx)


def _slots_host(**ctx: Any) -> str:
    return _eval(_defaults()["precis_builder_slots_host"], **ctx)


def test_slots_host_is_the_inventory_name_plus_the_user() -> None:
    assert (
        _slots_host(
            precis_builder_user="coder",
            precis_shared_env={},
            inventory_hostname="maple",
        )
        == "maple-coder"
    )
    # An overlay PRECIS_HOST_NAME is the heartbeat's real base — the
    # builder's identity follows it, never the bare inventory name.
    assert (
        _slots_host(
            precis_builder_user="coder",
            precis_shared_env={"PRECIS_HOST_NAME": "maple2"},
            inventory_hostname="maple",
        )
        == "maple2-coder"
    )


def test_managed_builder_heartbeats_under_its_own_host_name() -> None:
    """On a Linux host with precis_builder_user != deploy the unit runs
    the heartbeat pass and advertises under <host>-<user> — the key the
    claim's resource_slots read uses."""
    env = _unit_env(
        os_family="linux",
        precis_builder_home="/home/coder",
        precis_builder_manage_user=True,
        precis_builder_slots_host="maple-coder",
    )
    assert env["PRECIS_HOST_NAME"] == "maple-coder"
    assert env["PRECIS_NODE"] == "maple-coder", (
        "the claim-gate/target_node identity matches the slots host so a "
        "minted land_slice routes back to the worktree's host"
    )
    argv = _exec(
        precis_builder_venv="/opt/precis/venv",
        precis_builder_manage_user=True,
        precis_builder_batch_size=4,
        precis_builder_idle_seconds=5,
    ).split()
    assert "--only" in argv and "heartbeat" in argv
    assert argv.count("--only") == 2


def test_deploy_builder_keeps_the_host_heartbeat_and_plain_exec() -> None:
    """Deploy parity: no identity keys, no second heartbeat — the host's
    own heartbeat already probes the same home."""
    env = _unit_env(os_family="linux", precis_builder_home="/home/deploy")
    assert "PRECIS_HOST_NAME" not in env
    assert "PRECIS_NODE" not in env
    argv = _exec(
        precis_builder_venv="/opt/precis/venv",
        precis_builder_manage_user=False,
        precis_builder_batch_size=4,
        precis_builder_idle_seconds=5,
    ).split()
    assert "heartbeat" not in argv
    assert argv == [
        "/opt/precis/venv/bin/precis",
        "worker",
        "--only",
        "job_ssh_node",
        "--batch-size",
        "4",
        "--idle-seconds",
        "5",
    ]


def test_the_slots_key_is_the_one_the_ssh_node_claim_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same PRECIS_HOST_NAME drives both ends of gr695674: the
    heartbeat writes resource_slots[<name>] and claim_executor_jobs'
    default_host (liveness.reserve_host) reads advertised[<name>] — so
    tokens the builder's own probes find land exactly where
    _placement_ok looks."""
    from precis import liveness
    from precis.workers.executors._common import _placement_ok

    monkeypatch.setenv("PRECIS_HOST_NAME", "maple-coder")
    host = liveness.reserve_host()
    assert host == "maple-coder"
    advertised = {"maple-coder": {"repo_checkout", "devin_bin", "git"}}
    meta = {"job_type": "run_slice", "params": {}, "adapter": "devin_tree"}
    assert _placement_ok(meta, advertised, host)
    # The pre-fix shape: only <host> advertised (deploy's heartbeat, blind
    # to the builder's home) — the same job stays queued.
    assert not _placement_ok(meta, {"maple": set()}, host)


# ── a second repository's clone (PRECIS_SLICE_REPOS) ──────────────────


def test_slice_repos_renders_as_json_only_when_the_var_is_set() -> None:
    """Mirrors 20g: the clone is the operator's to place, so there is no
    default; unset or empty, the key is omitted and the host takes no
    second-repo slice."""
    repos = {"catpath": "/Users/coder/catpath"}
    env = _unit_env(
        os_family="darwin",
        precis_builder_home="/Users/coder",
        precis_builder_slice_repos=repos,
    )
    assert json.loads(env["PRECIS_SLICE_REPOS"]) == repos
    base = {"os_family": "darwin", "precis_builder_home": "/Users/coder"}
    assert "PRECIS_SLICE_REPOS" not in _unit_env(**base)
    assert "PRECIS_SLICE_REPOS" not in _unit_env(**base, precis_builder_slice_repos={})
    assert "precis_builder_slice_repos" not in _defaults(), "no default"


def test_the_builder_does_not_inherit_the_gateways_slice_repos() -> None:
    """20g's precis_slice_repos names deploy's clones; the builder account
    has its own."""
    env = _unit_env(
        os_family="linux",
        precis_builder_home="/home/coder",
        precis_slice_repos={"catpath": "/Users/deploy/catpath"},
    )
    assert "PRECIS_SLICE_REPOS" not in env


# ── the builder's colima VM size ───────────────────────────────────────

_COLIMA_PLAIN = "/bin/bash -c 'colima status || { colima stop --force; colima start; }'"


def _colima_exec(**ctx: Any) -> str:
    """The unit's exec with the role defaults for any size not given."""
    d = _defaults()
    sizes = {
        f"precis_builder_colima_{k}": d[f"precis_builder_colima_{k}"]
        for k in ("cpu", "memory", "disk")
    }
    sizes.update(ctx)
    unit = _tasks("colima.yml")[0]["vars"]
    flags = _eval(d["precis_builder_colima_start_flags"], **sizes)
    return _eval(unit["service_unit_exec"], precis_builder_colima_start_flags=flags)


def test_colima_sizes_default_to_no_flags() -> None:
    """Default unchanged: no flag, so the VM takes colima's own defaults, as
    deploy's does (this tree sizes neither)."""
    d = _defaults()
    assert {d[f"precis_builder_colima_{k}"] for k in ("cpu", "memory", "disk")} == {""}
    assert _colima_exec() == _COLIMA_PLAIN


def test_colima_sizes_render_as_integer_flags() -> None:
    cmd = _colima_exec(
        precis_builder_colima_cpu=4,
        precis_builder_colima_memory="16",
        precis_builder_colima_disk=200,
    )
    assert cmd.endswith("colima start --cpu 4 --memory 16 --disk 200; }'")
    only = _colima_exec(precis_builder_colima_memory=8)
    assert "colima start --memory 8; }" in only
    assert "--cpu" not in only and "--disk" not in only


@pytest.mark.parametrize("bad", ["0", "-2", "lots", "4; touch x", "1 --x"])
def test_colima_sizes_never_embed_free_text(bad: str) -> None:
    """The plist embeds the command unescaped: only positive integers pass."""
    cmd = _colima_exec(
        precis_builder_colima_cpu=bad,
        precis_builder_colima_memory=bad,
        precis_builder_colima_disk=bad,
    )
    assert cmd == _COLIMA_PLAIN


# ── the lander's coverage map ──────────────────────────────────────────


def test_builder_unit_env_uses_the_role_variable_for_the_coverage_dir() -> None:
    env = _unit_env(
        os_family="darwin",
        precis_builder_home="/Users/coder",
        precis_builder_coverage_db_dir="/Users/coder/.cache/precis/coverage-db",
    )
    assert env["PRECIS_COVERAGE_DB_DIR"] == "/Users/coder/.cache/precis/coverage-db"
    d = _defaults()
    assert (
        _eval(d["precis_builder_coverage_db_dir"], precis_builder_home="/Users/coder")
        == "/Users/coder/.cache/precis/coverage-db"
    )


def test_a_managed_builder_gets_its_own_coverage_map_copy() -> None:
    """land_slice runs scripts/ship --checked as the builder account, which
    reads $PRECIS_COVERAGE_DB_DIR/.coverage; 20g copies only deploy's."""
    task = _task(_tasks(), "Coverage map for the builder's lander")
    assert task["when"] == "precis_builder_manage_user | bool"
    imp = task["ansible.builtin.import_role"]
    assert imp == {"name": "precis_worker", "tasks_from": "coverage_map"}
    v = task["vars"]
    assert v["precis_coverage_db_dir"] == "{{ precis_builder_coverage_db_dir }}"
    assert v["precis_coverage_db_owner"] == "{{ precis_builder_user }}"
    assert v["precis_coverage_db_group"] == "{{ precis_builder_user }}"
    assert v["precis_coverage_db_make_parents"] is True, (
        "a fresh home has no ~/.cache/precis; the file module would create "
        "the parents root-owned"
    )


# ── deploy's colima VM (gr553519) ──────────────────────────────────────


_AGENT_ROLE = _ROLE.parent / "precis_worker_agent"


@pytest.mark.parametrize("entrypoint", ["site.yml", "redeploy-precis.yml"])
def test_deploy_colima_runs_after_gateway_worker_provisioning(entrypoint: str) -> None:
    imports = [
        play.get("ansible.builtin.import_playbook")
        for play in _yaml(_DEPLOY / entrypoint)
    ]
    colima = "playbooks/20j-deploy-colima.yml"
    assert imports.index(colima) > imports.index(
        "playbooks/20b-precis-worker-collapsed.yml"
    )
    (play,) = _yaml(_DEPLOY / colima)
    assert play["hosts"] == "gateway"
    (task,) = play["tasks"]
    assert task["when"] == 'os_family == "darwin"'
    assert task["ansible.builtin.import_role"] == {
        "name": "precis_worker_agent",
        "tasks_from": "colima_deploy",
    }


def test_deploy_colima_size_and_prune_defaults() -> None:
    d = _yaml(_AGENT_ROLE / "defaults" / "main.yml")
    assert d["precis_deploy_colima_cpu"] == 4
    assert d["precis_deploy_colima_memory"] == 8
    assert d["precis_deploy_colima_disk"] == 1000
    assert d["precis_deploy_colima_prune_enabled"] is True
    assert d["precis_deploy_gate_image_build"] is False


def test_deploy_colima_prune_targets_deploy_and_keeps_tagged_images() -> None:
    (profile,) = _yaml(_AGENT_ROLE / "tasks" / "colima_deploy.yml")
    prune = _task(profile["block"], "Schedule daily dangling-image prune")[
        "ansible.builtin.cron"
    ]
    assert prune["user"] == "deploy"
    assert profile["vars"]["_deploy_colima_env"]["DOCKER_HOST"] == (
        "unix:///Users/deploy/.colima/docker.sock"
    )
    assert _eval(
        prune["job"],
        _deploy_colima_env=profile["vars"]["_deploy_colima_env"],
        precis_worker_agent_container_bin="/opt/homebrew/bin/docker",
    ) == (
        "DOCKER_CONTEXT= DOCKER_HOST=unix:///Users/deploy/.colima/docker.sock "
        "/opt/homebrew/bin/docker image prune -f"
    )
    assert (prune["hour"], prune["minute"]) == ("3", "15")


def test_deploy_colima_build_repairs_either_gate_tag() -> None:
    (profile,) = _yaml(_AGENT_ROLE / "tasks" / "colima_deploy.yml")
    check = _task(profile["block"], "Check the gate images")
    assert check["become_user"] == "deploy"
    probes = _task(check["block"], "Check for missing gate image tags")
    probe = _task(probes["block"], "Probe gate image tags")
    assert probe["loop"] == ["precis-dev", "precis-mcp:premodels"]
    repair = _task(probes["block"], "Restore or report missing gate image tags")
    build = _task(repair["block"], "Build precis-dev")
    assert build["when"] == "precis_deploy_gate_image_build | bool"
    assert build["ansible.builtin.command"] == "scripts/build-image precis-dev"


# ── gate image currency (gr815620) ─────────────────────────────────────


def test_gate_image_probe_renders_the_docker_template() -> None:
    tasks = _tasks("gate_images.yml")
    probe = _task(tasks, "Each gate image's baked uv.lock label")
    argv = probe["ansible.builtin.command"]["argv"]
    assert [_eval(arg, item="precis-dev") for arg in argv] == [
        "docker",
        "image",
        "inspect",
        "--format",
        '{{index .Config.Labels "precis.uv_lock_sha256"}}',
        "precis-dev",
    ]
    assert probe["loop"] == "{{ precis_builder_gate_images }}"
    stat = _task(tasks, "The deployed checkout's lock sha256")
    assert stat["ansible.builtin.stat"]["path"].endswith("/uv.lock")


def test_gate_image_refresh_conditions_cover_missing_and_stale_images() -> None:
    load = _task(_tasks("gate_images.yml"), "Load the missing or stale gate images")
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    wants_load = [env.compile_expression(condition) for condition in load["when"]]
    defaults = dict(
        precis_builder_gate_image_source="source",
        _gate_source_repo="/checkout",
        _builder_lock_sha256="current",
        precis_builder_gate_lock_images=["precis-dev"],
    )

    def should_load(image: str, rc: int, label: str, **overrides: str) -> bool:
        ctx = (
            defaults | overrides | {"item": {"item": image, "rc": rc, "stdout": label}}
        )
        return all(condition(**ctx) for condition in wants_load)

    assert should_load("precis-dev", 0, "old")
    assert not should_load("precis-dev", 0, "current")
    assert not should_load("precis-dev", 1, "", _builder_lock_sha256="")
    assert should_load("precis-mcp:premodels", 1, "")
    assert not should_load("precis-mcp:premodels", 1, "", _gate_source_repo="")


def test_gate_image_transfer_uses_the_verified_id() -> None:
    load = _task(_tasks("gate_images.yml"), "Load the missing or stale gate images")
    assert "image-dist-check" in load["vars"]["_gate_verify_command"]
    assert "--lock-sha256" in load["vars"]["_gate_verify_args"]
    assert "--allow-model-cache" in load["vars"]["_gate_verify_args"]
    shell = load["ansible.builtin.shell"]
    assert "image_id=$(ssh" in shell
    assert 'docker image save "$image_id" | docker image load' in shell
    assert 'docker image tag "$image_id" "$target"' in shell


def test_gate_image_delivery_diagnostic_handles_skipped_items() -> None:
    diagnostic = _task(
        _tasks("gate_images.yml"), "Say which images the source could not deliver"
    )
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    condition = env.compile_expression(diagnostic["when"])
    probe = {"item": "precis-dev", "rc": 0}
    assert not condition(item={"item": probe, "skipped": True})
    assert not condition(item={"item": probe, "rc": 0})
    assert condition(item={"item": probe, "rc": 1})


def test_gate_image_defaults_lock_check_precis_dev_only() -> None:
    d = _defaults()
    assert d["precis_builder_gate_lock_images"] == ["precis-dev"]
    assert "precis-mcp:premodels" in d["precis_builder_gate_images"]
    assert "precis-dev" in d["precis_builder_gate_images"]
    assert d["precis_builder_gate_image_source_repo"] == ""


def test_node_exporter_colima_metric_probes_deploys_vm() -> None:
    ne = _yaml(_ROLE.parent / "node_exporter" / "defaults" / "main.yml")
    assert ne["node_exporter_colima_user"] == "deploy"


# ── load-spike capture (gr634242) ─────────────────────────────────────


def test_load_spike_script_is_installed_for_the_builder_user() -> None:
    task = _task(_tasks(), "Install the load-spike capture script")
    copy = task["ansible.builtin.copy"]
    assert copy["src"] == "precis-load-spike"
    assert copy["dest"] == "{{ precis_builder_home }}/.local/bin/precis-load-spike"
    assert copy["owner"] == "{{ precis_builder_user }}"
    assert copy["mode"] == "0755"
    # .local/bin is created first — copy does not make parent dirs.
    names = [str(t.get("name", "")) for t in _tasks()]
    assert names.index("Ensure the builder user's .local/bin") < names.index(
        "Install the load-spike capture script"
    )
    assert (_ROLE / "files" / "precis-load-spike").is_file()


def test_load_spike_unit_is_a_darwin_ten_second_interval() -> None:
    task = _task(_tasks(), "render + load the load-spike capture unit")
    assert "darwin" in str(task["when"]), (
        "service_unit renders periodic schedules on darwin only"
    )
    unit = task["vars"]
    assert unit["service_unit_name"] == "builder-load-spike"
    assert unit["service_unit_run_as"] == "{{ precis_builder_user }}"
    # service_unit asserts exec present — a periodic unit without it
    # fails the deploy before the plist renders.
    assert (
        unit["service_unit_exec"]
        == "{{ precis_builder_home }}/.local/bin/precis-load-spike"
    )
    assert unit["service_unit_schedule"] == {"mode": "interval", "seconds": 10}
    env = unit["service_unit_env"]
    assert env["HOME"] == "{{ precis_builder_home }}"
    # docker stats reads the builder user's colima VM socket.
    assert ".colima/docker.sock" in env["DOCKER_HOST"]
    assert "PRECIS_LOAD_SPIKE_PEER_CAPTURE_USERS" not in env


def test_load_spike_deploy_unit_is_its_own_flag() -> None:
    """The deploy account's unit and script copy sit behind their own
    flag, off by default and independent of the builder's."""
    d = _defaults()
    assert d["precis_builder_spike_capture"] is False
    assert d["precis_builder_spike_capture_deploy"] is False
    assert (
        _eval(
            d["precis_builder_spike_capture_deploy_home"],
            os_family="darwin",
            precis_builder_spike_capture_deploy_user="deploy",
        )
        == "/Users/deploy"
    )
    assert (
        _eval(
            d["precis_builder_spike_capture_deploy_home"],
            os_family="linux",
            precis_builder_spike_capture_deploy_user="deploy",
        )
        == "/home/deploy"
    )

    tasks = _tasks()
    ensure = _task(tasks, "Ensure deploy's .local/bin for the deploy capture")
    assert ensure["when"] == "precis_builder_spike_capture_deploy | bool"
    f = ensure["ansible.builtin.file"]
    assert f["path"] == "{{ precis_builder_spike_capture_deploy_home }}/.local/bin"
    assert f["owner"] == "{{ precis_builder_spike_capture_deploy_user }}"

    install = _task(tasks, "Install the deploy load-spike capture script")
    assert install["when"] == "precis_builder_spike_capture_deploy | bool"
    copy = install["ansible.builtin.copy"]
    assert copy["src"] == "precis-load-spike"
    assert (
        copy["dest"]
        == "{{ precis_builder_spike_capture_deploy_home }}/.local/bin/precis-load-spike-deploy"
    )
    assert copy["owner"] == "{{ precis_builder_spike_capture_deploy_user }}"
    names = [str(t.get("name", "")) for t in tasks]
    assert names.index("Ensure deploy's .local/bin for the deploy capture") < (
        names.index("Install the deploy load-spike capture script")
    )

    unit = _task(tasks, "render + load the deploy load-spike capture unit")
    when = unit["when"]
    assert 'os_family == "darwin"' in when
    assert "precis_builder_spike_capture_deploy | bool" in when
    v = unit["vars"]
    assert v["service_unit_name"] == "builder-load-spike-deploy"
    assert v["service_unit_run_as"] == "{{ precis_builder_spike_capture_deploy_user }}"
    assert (
        v["service_unit_exec"]
        == "{{ precis_builder_spike_capture_deploy_home }}/.local/bin/precis-load-spike-deploy"
    )
    assert v["service_unit_schedule"] == {"mode": "interval", "seconds": 10}
    env = v["service_unit_env"]
    assert env["HOME"] == "{{ precis_builder_spike_capture_deploy_home }}"
    assert env["DOCKER_HOST"] == (
        "unix://{{ precis_builder_spike_capture_deploy_home }}/.colima/docker.sock"
    )
    assert "PRECIS_LOAD_SPIKE_PEER_CAPTURE_USERS" not in env


def test_load_spike_install_is_gated_by_the_builder_flag() -> None:
    tasks = _tasks()
    for name in (
        "Ensure the builder user's .local/bin",
        "Install the load-spike capture script",
    ):
        assert _task(tasks, name)["when"] == "precis_builder_spike_capture | bool"
    unit = _task(tasks, "render + load the load-spike capture unit")
    assert "precis_builder_spike_capture | bool" in unit["when"]


def _remove_tasks(unit: str, flag: str, home: str, executable: str) -> None:
    tasks = _tasks()
    off = f"not ({flag} | bool)"
    plist = f"/Library/LaunchDaemons/com.precis.{unit}.plist"
    script = f"{home}/.local/bin/{executable}"

    bootout = next(
        t
        for t in tasks
        if "ansible.builtin.command" in t
        and t["ansible.builtin.command"]
        == f"launchctl bootout system/com.precis.{unit}"
    )
    assert off in bootout["when"] and 'os_family == "darwin"' in bootout["when"]
    assert bootout["failed_when"] is False, "not loaded must not fail the play"

    gone = [
        t
        for t in tasks
        if t.get("ansible.builtin.file", {}).get("state") == "absent"
        and t["ansible.builtin.file"]["path"] in (plist, script)
    ]
    by_path = {t["ansible.builtin.file"]["path"]: t for t in gone}
    assert set(by_path) == {plist, script}
    assert off in by_path[plist]["when"]
    assert 'os_family == "darwin"' in by_path[plist]["when"]
    # the script copy goes on every OS
    assert by_path[script]["when"] == off

    # bootout is async: a verify must prove the label deregistered —
    # after the tolerated bootout, before the file deletes — or a green
    # play leaves a capture unit registered on a deleted plist.
    verify = next(
        t
        for t in tasks
        if isinstance(t.get("ansible.builtin.shell"), dict)
        and f"launchctl print system/com.precis.{unit}"
        in t["ansible.builtin.shell"]["cmd"]
        and "exit 1" in t["ansible.builtin.shell"]["cmd"]
    )
    assert off in verify["when"] and 'os_family == "darwin"' in verify["when"]
    assert verify.get("failed_when") is not False, (
        "a label that survives bootout must fail the play"
    )
    inspect = next(
        t for t in tasks if t.get("ansible.builtin.stat", {}).get("path") == plist
    )
    read_home = next(
        t
        for t in tasks
        if isinstance(t.get("ansible.builtin.command"), dict)
        and t["ansible.builtin.command"].get("argv", [])[-2:]
        == ["Print :EnvironmentVariables:HOME", plist]
    )
    previous_home = read_home["register"]
    previous_delete = next(
        t
        for t in tasks
        if t.get("ansible.builtin.file", {}).get("path")
        == f"{{{{ {previous_home}.stdout }}}}/.local/bin/{executable}"
    )
    assert previous_delete["ansible.builtin.file"]["state"] == "absent"
    for task in (inspect, read_home, previous_delete):
        assert off in task["when"] and 'os_family == "darwin"' in task["when"]
    plist_exists = f"{inspect['register']}.stat.exists"
    assert plist_exists in read_home["when"]
    assert plist_exists in previous_delete["when"]
    env = _env()
    ctx = {
        previous_home: {"stdout": "/Users/previous"},
        inspect["register"]: {"stat": {"exists": True}},
        home[3:-3]: "/Users/current",
    }
    assert all(
        env.compile_expression(condition)(**ctx)
        for condition in previous_delete["when"]
        if condition.startswith(f"{previous_home}.stdout")
    )
    assert (
        env.from_string(previous_delete["ansible.builtin.file"]["path"]).render(**ctx)
        == f"/Users/previous/.local/bin/{executable}"
    )
    assert (
        tasks.index(bootout)
        < tasks.index(verify)
        < tasks.index(inspect)
        < tasks.index(read_home)
        < tasks.index(previous_delete)
        < tasks.index(by_path[plist])
        < tasks.index(by_path[script])
    )


def test_load_spike_builder_flag_off_removes_unit_and_script() -> None:
    _remove_tasks(
        "builder-load-spike",
        "precis_builder_spike_capture",
        "{{ precis_builder_home }}",
        "precis-load-spike",
    )


def test_load_spike_deploy_flag_off_removes_unit_and_script() -> None:
    _remove_tasks(
        "builder-load-spike-deploy",
        "precis_builder_spike_capture_deploy",
        "{{ precis_builder_spike_capture_deploy_home }}",
        "precis-load-spike-deploy",
    )


@pytest.mark.parametrize("builder_enabled", [False, True])
@pytest.mark.parametrize("deploy_enabled", [False, True])
def test_load_spike_flags_manage_independent_executables(
    builder_enabled: bool, deploy_enabled: bool
) -> None:
    env = _env()
    ctx = {
        **_defaults(),
        "os_family": "darwin",
        "precis_builder_spike_capture": builder_enabled,
        "precis_builder_spike_capture_deploy": deploy_enabled,
    }
    for key in ("precis_builder_home", "precis_builder_spike_capture_deploy_home"):
        ctx[key] = env.from_string(ctx[key]).render(**ctx)
    assert ctx["precis_builder_home"] == ctx["precis_builder_spike_capture_deploy_home"]

    tasks = _tasks()
    installs = [
        _task(tasks, "Install the load-spike capture script"),
        _task(tasks, "Install the deploy load-spike capture script"),
    ]
    paths = [
        env.from_string(task["ansible.builtin.copy"]["dest"]).render(**ctx)
        for task in installs
    ]
    assert len(set(paths)) == 2
    # Start with both copies present to exercise cleanup as well as enablement.
    present = set(paths)
    launched = set()
    for task in tasks:
        name = task["name"]
        if "load-spike capture" not in name:
            continue
        conditions = task["when"]
        if isinstance(conditions, str):
            conditions = [conditions]
        if not all(
            env.compile_expression(condition)(**ctx) for condition in conditions
        ):
            continue
        if task in installs:
            present.add(paths[installs.index(task)])
        elif name.startswith("Delete") and "script" in name:
            path = task["ansible.builtin.file"]["path"]
            present.discard(env.from_string(path).render(**ctx))
        elif name.startswith("render + load"):
            path = env.from_string(task["vars"]["service_unit_exec"]).render(**ctx)
            assert path in present
            launched.add(path)
    expected = {
        path
        for path, enabled in zip(paths, (builder_enabled, deploy_enabled), strict=True)
        if enabled
    }
    assert launched == present == expected


def test_service_unit_reload_allows_a_clean_short_exit() -> None:
    """service_unit's darwin reload can't demand a held pid from a
    periodic unit — interval/calendar one-shots exit between ticks, so
    the settle check must accept a clean short run (a still-running
    tick, or `last exit code = 0`) instead of failing the deploy."""
    tasks = _yaml(_DEPLOY / "roles" / "service_unit" / "tasks" / "main.yml")
    reload = _task(tasks, "service_unit[{{ service_unit_name }}]: reload on change")
    cmd = reload["ansible.builtin.shell"]["cmd"]
    assert "service_unit_schedule.mode" in cmd, (
        "the settle check must branch on the schedule mode"
    )
    assert "last exit code" in cmd, (
        "a one-shot that already exited cleanly is the healthy periodic state"
    )
    assert "pid = [0-9]+" in cmd, "a tick in flight stays a pass"


def test_load_spike_script_names_no_host_and_covers_the_differential() -> None:
    """The gripe's bar — no hostnames/addresses in script or bundles — and
    the four-cause differential (io wait, compressor, thermal,
    oversubscription) drives the probe list."""
    script = (_ROLE / "files" / "precis-load-spike").read_text(encoding="utf-8")
    # No hostname-gathering commands anywhere in the bundle capture.
    for cmd in ("hostname ", "hostname\n", "uname -n", "scutil --get"):
        assert cmd not in script, cmd
    for needle in (
        "vm_stat",
        "memory_pressure",
        "pmset -g therm",
        "iostat",
        "/proc/pressure",
        "colima ssh",
        "docker stats",
        "precis-slice-ops",
        "ps -axM",
        # the bundle states what its own run observed
        "probes.txt",
        "capture_user",
        "pressure_stall",
    ):
        assert needle in script, needle
    for gone in ("coverage:", "PEER_CAPTURE", "slice_accounts_not_covered"):
        assert gone not in script, gone


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_bundle_fields_cannot_leak_endpoints_or_args(
    tmp_path: Path,
) -> None:
    script = _ROLE / "files" / "precis-load-spike"
    text = script.read_text(encoding="utf-8")
    for leak in ("ps aux", "ps -ef", "-o args", "-o command", " -o cmd"):
        assert leak not in text, leak

    home = tmp_path / "home"
    socket_path = home / ".colima" / "docker.sock"
    socket_path.parent.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bundle_root = tmp_path / "bundles"
    ops = tmp_path / "ops"
    sample = "abcdef012345 2.5% 42MiB / 1GiB 3kB / 0B 0B / 0B 2"
    probes = {
        "uname": "echo Darwin",
        "sysctl": "echo '{ 25.00 10.00 5.00 }'",
        "colima": (
            '[ "$*" = "ssh -- /bin/sh -s" ] || exit 1; '
            'payload=$(cat); echo "$payload" | grep -q /proc/pressure/memory || exit 1; '
            'echo "$DOCKER_HOST"; echo "$DOCKER_HOST" >&2; '
            "echo 'sampled_at:2026-11-24T00:00:00Z'; "
            "echo '== /proc/loadavg'; "
            "echo '10.38 13.81 12.80 2/1234 5678'; "
            "echo '== /proc/pressure/cpu'; "
            "echo 'some avg10=1.00 avg60=2.00 avg300=3.00 total=4'; "
            "echo 'full avg10=0.00 avg60=0.00 avg300=0.00 total=0'; "
            "echo '== /proc/pressure/io'; "
            "echo 'some avg10=5.00 avg60=6.00 avg300=7.00 total=8'; "
            "echo '== /proc/pressure/memory'; "
            "echo 'some avg10=9.00 avg60=0.00 avg300=0.00 total=9'"
        ),
        "docker": (
            'echo "$DOCKER_HOST"; echo "$DOCKER_HOST" >&2; '
            'case "$DOCKER_HOST" in unix://*) ;; *) exit 1 ;; esac; '
            f"echo '{sample}'"
        ),
        "ps": (
            'case "$*" in '
            # run_slice.py mints ps_identity under LC_ALL=C — the probe
            # must re-read ps under the same locale, not the ambient
            # C.UTF-8 this run exports (review td764933).
            '*lstart*) [ "$LC_ALL" = C ] || exit 1; '
            'echo "Mon Nov 23 12:00:00 2026 builder S";; '
            "esac"
        ),
        "sleep": "exit 0",
        "top": "exit 0",
        "vm_stat": "exit 0",
        "memory_pressure": "exit 0",
        "iostat": "exit 0",
        "pmset": "exit 0",
    }
    for name, command in probes.items():
        probe = bin_dir / name
        probe.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        probe.chmod(0o755)

    for todo, identity, stem in (
        (123, "Mon Nov 23 12:00:00 2026 builder", "j789"),
        (456, "Mon Nov 23 11:00:00 2026 builder", "j789"),
        (789, "Mon Nov 23 12:00:00 2026 builder", "land-j790"),  # land: not a build
    ):
        attempt = ops / f"td{todo}" / "attempt"
        attempt.mkdir(parents=True)
        (attempt / "pid").write_text("321\n", encoding="utf-8")
        (attempt / "handle").write_text(
            json.dumps(
                {
                    "pid": 321,
                    "ps_identity": identity,
                    "worktree": str(home / f"slice-td{todo}-{stem}"),
                }
            ),
            encoding="utf-8",
        )

    # Stand in for the socket check without opening a listener in the sandbox.
    bash_env = tmp_path / "bash-env"
    bash_env.write_text(
        "function [ {\n"
        '  if [[ $1 == -S && $2 == "$HOME/.colima/docker.sock" ]]; then return 0; fi\n'
        '  builtin [ "$@"\n'
        "}\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["bash", str(script)],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(home),
            "BASH_ENV": str(bash_env),
            "DOCKER_HOST": "tcp://docker.invalid:1234",
            "LC_ALL": "C.UTF-8",
            "PRECIS_LOAD_SPIKE_DIR": str(bundle_root),
            "PRECIS_SLICE_OPS_DIR": str(ops),
            "PRECIS_LOAD_SPIKE_THRESHOLD": "15",
            "PRECIS_LOAD_SPIKE_COOLDOWN_S": "600",
        },
        check=True,
        timeout=10,
    )

    # run_slice.py::ops_root falls back to precis-slice-ops-<uid> when
    # workers share a temp dir; with no override the probe must find it.
    tmpdir = tmp_path / "tmp"
    fallback = tmpdir / "precis-slice-ops-501" / "td555" / "attempt"
    fallback.mkdir(parents=True)
    (fallback / "pid").write_text("321\n", encoding="utf-8")
    (fallback / "handle").write_text(
        json.dumps(
            {
                "pid": 321,
                "ps_identity": "Mon Nov 23 12:00:00 2026 builder",
                "worktree": str(home / "slice-td555-j791"),
            }
        ),
        encoding="utf-8",
    )
    fallback_root = tmp_path / "fallback-bundles"
    env_fallback = {
        k: v
        for k, v in {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(home),
            "BASH_ENV": str(bash_env),
            "TMPDIR": str(tmpdir),
            "LC_ALL": "C.UTF-8",
            "PRECIS_LOAD_SPIKE_DIR": str(fallback_root),
        }.items()
        if k != "PRECIS_SLICE_OPS_DIR"
    }
    subprocess.run(["bash", str(script)], env=env_fallback, check=True, timeout=10)
    (fb_bundle,) = fallback_root.glob("bundle-*")
    assert "td555 jo791 pid=321" in (fb_bundle / "slices.txt").read_text(
        encoding="utf-8"
    )

    (bundle,) = bundle_root.glob("bundle-*")
    assert (bundle / "docker_stats.txt").read_text(encoding="utf-8") == f"{sample}\n"
    assert (bundle / "slices.txt").read_text(
        encoding="utf-8"
    ) == "td123 jo789 pid=321\n"
    pressure = (bundle / "vm_pressure.txt").read_text(encoding="utf-8")
    assert pressure == (
        "sampled_at:2026-11-24T00:00:00Z\n"
        "== /proc/loadavg\n"
        "10.38 13.81 12.80 2/1234 5678\n"
        "== /proc/pressure/cpu\n"
        "some avg10=1.00 avg60=2.00 avg300=3.00 total=4\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
        "== /proc/pressure/io\n"
        "some avg10=5.00 avg60=6.00 avg300=7.00 total=8\n"
        "== /proc/pressure/memory\n"
        "some avg10=9.00 avg60=0.00 avg300=0.00 total=9\n"
    )
    for name in ("vm_pressure", "docker_stats", "slices"):
        timing = (bundle / f"{name}.txt.timing").read_text(encoding="utf-8")
        assert "exit_status: 0" in timing
        assert "started_at:" in timing and "finished_at:" in timing
    # The preset tcp:// endpoint failed, the colima socket answered — the
    # sidecar records the CLASS only, and probes.txt names it without
    # the withheld address.
    assert (bundle / "docker_stats.txt.endpoint").read_text(
        encoding="utf-8"
    ) == "colima\n"
    probes_txt = (bundle / "probes.txt").read_text(encoding="utf-8")
    assert "docker.invalid" not in probes_txt
    assert "docker_endpoint: colima" in probes_txt
    assert "capture_user:" in probes_txt
    assert "probe vm_pressure: exit 0" in probes_txt
    assert "probe docker_stats: exit 0" in probes_txt
    assert "pressure_stall: read" in probes_txt
    assert not (bundle / "coverage.txt").exists()


def _spike_run(
    tmp_path: Path,
    colima: str,
    docker: str,
    extra_env: dict[str, str] | None = None,
    *,
    extra_probes: dict[str, str] | None = None,
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    probes = {
        "uname": "echo Darwin",
        "sysctl": "echo '{ 25.00 10.00 5.00 }'",
        "colima": colima,
        "docker": docker,
        "ps": 'case "$*" in *lstart*) echo "Mon Nov 23 12:00:00 2026 builder S";; esac',
        "sleep": "exit 0",
        "top": "exit 0",
        "vm_stat": "exit 0",
        "memory_pressure": "exit 0",
        "iostat": "exit 0",
        "pmset": "exit 0",
    }
    probes.update(extra_probes or {})
    for name, command in probes.items():
        probe = bin_dir / name
        probe.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        probe.chmod(0o755)
    ops = tmp_path / "ops"
    ops.mkdir()
    bundle_root = tmp_path / "bundles"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        # Pin the preset endpoint so an ambient unix:// DOCKER_HOST
        # cannot make the preset attempt answer.
        "DOCKER_HOST": "tcp://preset.invalid:2375",
        "PRECIS_SLICE_OPS_DIR": str(ops),
        "PRECIS_LOAD_SPIKE_DIR": str(bundle_root),
        "PRECIS_LOAD_SPIKE_THRESHOLD": "15",
    }
    if extra_env:
        env.update(extra_env)
    subprocess.run(
        ["bash", str(_ROLE / "files" / "precis-load-spike")],
        env=env,
        check=True,
        timeout=10,
    )
    (bundle,) = bundle_root.glob("bundle-*")
    return bundle


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
@pytest.mark.parametrize("exit_status", [0, 7])
def test_load_spike_linux_iostat_omits_hostname(
    tmp_path: Path, exit_status: int
) -> None:
    bundle = _spike_run(
        tmp_path,
        colima="cat >/dev/null; exit 1",
        docker="exit 1",
        extra_probes={
            "uname": "echo Linux",
            "cut": "echo 25.00",
            "vmstat": "exit 0",
            "iostat": (
                "printf '%s\n' 'Linux 6.1 (builder.example.invalid) 11/30/26 _aarch64_ (8 CPU)'"
                " '' 'Device r/s w/s' 'vda 3.00 4.00'\n"
                f"exit {exit_status}"
            ),
        },
    )
    assert (bundle / "iostat.txt").read_text(encoding="utf-8").split() == [
        "Device",
        "r/s",
        "w/s",
        "vda",
        "3.00",
        "4.00",
    ]
    assert f"probe iostat: exit {exit_status}\n" in (bundle / "probes.txt").read_text(
        encoding="utf-8"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_probes_txt_records_a_failed_probe(tmp_path: Path) -> None:
    """A probe that fails shows its non-zero exit in probes.txt; the
    others stay at 0. No verdict line is written."""
    bundle = _spike_run(tmp_path, colima="cat >/dev/null; exit 1", docker="exit 1")
    probes_txt = (bundle / "probes.txt").read_text(encoding="utf-8")
    assert "probe vm_pressure: exit 1" in probes_txt
    assert "probe docker_stats: exit 1" in probes_txt
    assert "probe slices: exit 0" in probes_txt
    assert "docker_endpoint: none" in probes_txt
    assert "pressure_stall: not readable" in probes_txt
    assert "coverage" not in probes_txt


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_probes_txt_reports_unreadable_pressure_file(
    tmp_path: Path,
) -> None:
    """The in-VM read exits 0 but every /proc/pressure file is absent:
    probes.txt says the pressure-stall read was not readable."""
    # The fake drains stdin like a real `colima ssh -- /bin/sh -s`: a
    # consumer that exits before the producer's printf writes makes the
    # probe's pipefail report SIGPIPE (141) instead of the fake's exit —
    # a flake the gate host hit on a loaded run (td773640 checked land).
    colima = (
        "cat >/dev/null; "
        "echo 'sampled_at:2026-11-24T00:00:00Z'; "
        "echo '== /proc/loadavg'; "
        "echo '10.38 13.81 12.80 2/1234 5678'; "
        "echo '== /proc/pressure/cpu'; echo '(absent)'; "
        "echo '== /proc/pressure/io'; echo '(absent)'; "
        "echo '== /proc/pressure/memory'; echo '(absent)'"
    )
    bundle = _spike_run(tmp_path, colima=colima, docker="exit 1")
    probes_txt = (bundle / "probes.txt").read_text(encoding="utf-8")
    assert "probe vm_pressure: exit 0" in probes_txt
    assert "pressure_stall: not readable" in probes_txt


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_docker_rows_stay_with_their_endpoint(tmp_path: Path) -> None:
    """A preset endpoint that emits a valid row and then exits non-zero
    must not have that row attributed to the fallback: each attempt is
    buffered and only the answering endpoint's rows are published with
    its label (review td764933)."""
    home = tmp_path / "home"
    (home / ".colima").mkdir(parents=True)
    # A real socket for the `-S` check; bound at a short path and linked
    # in because pytest tmp dirs can exceed the AF_UNIX limit (macOS
    # tmp roots alone eat most of its 104 bytes).
    sock_dir = Path(tempfile.mkdtemp(prefix="ds-", dir="/tmp"))
    preset_row = "aaaaaa000001 9.9% 10MiB / 1GiB 0B / 0B 0B / 0B 3"
    colima_row = "bbbbbb000002 1.0% 20MiB / 1GiB 0B / 0B 0B / 0B 4"
    docker = (
        'case "$DOCKER_HOST" in '
        f'unix://*) echo "{colima_row}";; '
        f'*) echo "{preset_row}"; exit 1;; '
        "esac"
    )
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock_dir / "d.sock"))
            (home / ".colima" / "docker.sock").symlink_to(sock_dir / "d.sock")
            bundle = _spike_run(
                tmp_path, colima="cat >/dev/null; exit 1", docker=docker
            )
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    # The preset attempt's row survives no misattribution to colima.
    assert (bundle / "docker_stats.txt").read_text(
        encoding="utf-8"
    ) == f"{colima_row}\n"
    assert (bundle / "docker_stats.txt.endpoint").read_text(
        encoding="utf-8"
    ) == "colima\n"
    probes_txt = (bundle / "probes.txt").read_text(encoding="utf-8")
    assert "docker_endpoint: colima" in probes_txt
    assert "probe docker_stats: exit 0" in probes_txt


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_socket_probe_clears_an_inherited_docker_context(
    tmp_path: Path,
) -> None:
    """DOCKER_CONTEXT outranks DOCKER_HOST in the docker CLI, so an
    inherited context would send the explicit socket probe back to the
    configured endpoint while the sidecar credited the socket. Socket
    attempts clear the context (review td764933)."""
    home = tmp_path / "home"
    (home / ".colima").mkdir(parents=True)
    # Bind at a short path and link in: pytest tmp dirs can exceed the
    # AF_UNIX limit (macOS tmp roots alone eat most of its 104 bytes).
    sock_dir = Path(tempfile.mkdtemp(prefix="ds-", dir="/tmp"))
    count_file = tmp_path / "docker-calls"
    context_row = "cccccc000003 5.0% 30MiB / 1GiB 0B / 0B 0B / 0B 5"
    colima_row = "bbbbbb000002 1.0% 20MiB / 1GiB 0B / 0B 0B / 0B 4"
    # Emulate the CLI's precedence: a non-empty DOCKER_CONTEXT queries the
    # configured endpoint (down on the preset attempt, answering on the
    # retry), never the DOCKER_HOST socket the sidecar would credit.
    docker = (
        f'n=$(cat "{count_file}" 2>/dev/null || echo 0); '
        f'echo $((n + 1)) > "{count_file}"; '
        'if [ -n "$DOCKER_CONTEXT" ]; then '
        f'  [ "$n" -ge 1 ] && echo "{context_row}" && exit 0; '
        "  exit 1; "
        "fi; "
        'case "$DOCKER_HOST" in '
        f'unix://*) echo "{colima_row}";; '
        "*) exit 1;; "
        "esac"
    )
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock_dir / "d.sock"))
            (home / ".colima" / "docker.sock").symlink_to(sock_dir / "d.sock")
            bundle = _spike_run(
                tmp_path,
                colima="cat >/dev/null; exit 1",
                docker=docker,
                extra_env={"DOCKER_CONTEXT": "some-context"},
            )
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    # With the context cleared the socket probe answers the colima row;
    # a probe that re-queried the context would attribute its row to
    # colima instead.
    assert (bundle / "docker_stats.txt").read_text(
        encoding="utf-8"
    ) == f"{colima_row}\n"
    assert (bundle / "docker_stats.txt.endpoint").read_text(
        encoding="utf-8"
    ) == "colima\n"
    probes_txt = (bundle / "probes.txt").read_text(encoding="utf-8")
    assert "docker_endpoint: colima" in probes_txt
    assert "probe docker_stats: exit 0" in probes_txt


def test_load_spike_prunes_even_without_new_spikes() -> None:
    """Retention runs on the below-threshold polls too — a host that
    spikes once and stays quiet would otherwise keep its bundles past
    KEEP_DAYS forever. The throttled quiet-prune must sit BEFORE the
    threshold early-exit."""
    script = (_ROLE / "files" / "precis-load-spike").read_text(encoding="utf-8")
    assert "last-prune" in script, "the hourly prune marker throttles it"
    quiet_prune = script.index("last-prune")
    threshold_exit = script.index('awk -v l="$load_now"')
    assert quiet_prune < threshold_exit, (
        "the prune must run before the load1 threshold early-exit"
    )
    # And the capture path keeps its own unthrottled prune (a full dir
    # never blocks a capture).
    capture_prune = script.index("-mtime", threshold_exit)
    assert capture_prune > threshold_exit


def test_load_spike_retention_drops_a_bundle_at_keep_days() -> None:
    """find -mtime +N matches ages of N+1 whole days and up, so both
    prune passes must use +$((KEEP_DAYS - 1)) — at +KEEP_DAYS a bundle
    lived KEEP_DAYS+1 days (review td764933)."""
    script = (_ROLE / "files" / "precis-load-spike").read_text(encoding="utf-8")
    assert "prune_age=$(( KEEP_DAYS - 1 ))" in script
    assert script.count('-mtime "+$prune_age"') == 2, (
        "the quiet prune and the post-capture prune both use prune_age"
    )
    assert '-mtime "+$KEEP_DAYS"' not in script


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only bash probe script")
def test_load_spike_retention_keeps_seven_days_not_eight(tmp_path: Path) -> None:
    """Behavioural: with KEEP_DAYS=7 an 8-day-old bundle is pruned and a
    6-day-old one kept, even on a below-threshold poll."""
    bundle_root = tmp_path / "bundles"
    old = bundle_root / "bundle-20251120T000000Z"
    new = bundle_root / "bundle-20251124T000000Z"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    now = time.time()
    os.utime(old, (now - 8 * 86400, now - 8 * 86400))
    os.utime(new, (now - 6 * 86400, now - 6 * 86400))
    subprocess.run(
        ["bash", str(_ROLE / "files" / "precis-load-spike")],
        env={
            **os.environ,
            "PRECIS_LOAD_SPIKE_DIR": str(bundle_root),
            # Never capture: retention must run on the quiet poll alone.
            "PRECIS_LOAD_SPIKE_THRESHOLD": "999999",
        },
        check=True,
        timeout=10,
    )
    assert not old.exists(), "an 8-day-old bundle is past KEEP_DAYS=7"
    assert new.exists(), "a 6-day-old bundle is still inside KEEP_DAYS=7"
    assert (bundle_root / "last-prune").exists()
