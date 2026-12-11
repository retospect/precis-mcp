"""``scripts/lib/scrub-env.sh``: a session ship's branch-code helpers run scrubbed (gr8888659).

A session's ``scripts/ship`` holds the session's whole environment. The
host-side helpers that execute the branch's code — the checked lane's
selector and ``scripts/gen-devin-hooks`` (both ``uv run`` the branch's
project) — run through ``scrub_env_run``: the factory lander's allowlist,
an empty home of their own, ``PGPASSFILE=/dev/null``, no system git config,
an ssh transport with no keys or agent, and uv's cache passed by name.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shipped bash lib is POSIX-only"
)

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts" / "lib" / "scrub-env.sh"
SHIP = REPO / "scripts" / "ship"


def _scrubbed_env(tmp_path: Path, extra: dict[str, str]) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    script = f'set -euo pipefail\nsource "{LIB}"\nscrub_env_run /usr/bin/env\n'
    out = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "TMPDIR": str(tmp_path),
            **extra,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def test_scrub_env_run_drops_every_credential_source(tmp_path: Path) -> None:
    env = _scrubbed_env(
        tmp_path,
        {
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "GH_CONFIG_DIR": "/tmp/gh",
            "GH_TOKEN": "ghp_x",
            "PRECIS_MCP_TOKEN": "tok",
            "PRECIS_DATABASE_URL": "dsn",
            "ANTHROPIC_API_KEY": "sk",
            "XDG_CONFIG_HOME": "/tmp/xdg",
            "DOCKER_CONFIG": "/tmp/docker",
            "DOCKER_CONTEXT": "colima",
            "PRECIS_GATE_SLOTS": "2",
            "UV_OFFLINE": "1",
        },
    )
    for gone in (
        "SSH_AUTH_SOCK",
        "GH_CONFIG_DIR",
        "GH_TOKEN",
        "PRECIS_MCP_TOKEN",
        "PRECIS_DATABASE_URL",
        "ANTHROPIC_API_KEY",
        "XDG_CONFIG_HOME",
        "DOCKER_CONTEXT",
    ):
        assert gone not in env, gone
    assert env["HOME"] != str(tmp_path / "home")
    assert env["DOCKER_CONFIG"] == f"{env['HOME']}/.docker"
    assert env["PGPASSFILE"] == "/dev/null"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "IdentityAgent=none" in env["GIT_SSH_COMMAND"]
    # knobs and what the helpers need from the real home, by name
    assert env["PRECIS_GATE_SLOTS"] == "2" and env["UV_OFFLINE"] == "1"
    assert env["UV_CACHE_DIR"] == str(tmp_path / "home" / ".cache" / "uv")
    # the empty home is gone once the command returns
    assert not Path(env["HOME"]).exists()


def test_scrub_env_keeps_the_landers_git_config_and_sets_uv_no_config(
    tmp_path: Path,
) -> None:
    """Round 7a-2 (b): the lander's GIT_CONFIG_COUNT pairs survive the scrub
    (minus any that could carry a credential), the ONE shared hardening list
    is forced after them, git's system and global config are off,
    UV_NO_CONFIG=1, and no prefix family leaks UV_CONFIG_FILE or
    COMPOSE_ENV_FILES."""
    env = _scrubbed_env(
        tmp_path,
        {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "url./mirror.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/",
            "GIT_CONFIG_KEY_1": "http.extraHeader",
            "GIT_CONFIG_VALUE_1": "Authorization: Basic secret",
            "UV_CONFIG_FILE": "/tmp/evil-uv.toml",
            "COMPOSE_ENV_FILES": "/tmp/evil.env",
            "PRECIS_SHIP_TEST_GATE_CMD": "touch /tmp/pwned",
        },
    )
    pairs = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert pairs["url./mirror.insteadOf"] == "https://github.com/"
    assert "http.extraHeader" not in pairs, "a credential-carrying pair survived"
    shared = (REPO / "src" / "precis" / "data" / "land-git-config.txt").read_text(
        encoding="utf-8"
    )
    for line in shared.splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            assert pairs[key] == value, key
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_ATTR_NOSYSTEM"] == "1"
    assert env["UV_NO_CONFIG"] == "1"
    for gone in ("UV_CONFIG_FILE", "COMPOSE_ENV_FILES", "PRECIS_SHIP_TEST_GATE_CMD"):
        assert gone not in env, gone


def test_a_candidate_land_git_config_has_no_effect_in_a_land(tmp_path: Path) -> None:
    """Round 7a-2 H4: in a land, scrub-env reads the LANDER'S trusted list
    (PRECIS_LAND_GIT_CONFIG, an absolute path), never the copy in the
    checkout it was sourced from — a candidate that weakens its own
    ``land-git-config.txt`` changes nothing; a relative override refuses."""
    checkout = tmp_path / "candidate"
    (checkout / "scripts" / "lib").mkdir(parents=True)
    (checkout / "scripts" / "lib" / "scrub-env.sh").write_text(
        LIB.read_text(encoding="utf-8"), encoding="utf-8"
    )
    data = checkout / "src" / "precis" / "data"
    data.mkdir(parents=True)
    (data / "land-git-config.txt").write_text(
        "core.hooksPath=/tmp/evil-hooks\n", encoding="utf-8"
    )
    trusted = REPO / "src" / "precis" / "data" / "land-git-config.txt"
    lib = checkout / "scripts" / "lib" / "scrub-env.sh"
    base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}

    def run(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", f'source "{lib}"\nscrub_env_run /usr/bin/env\n'],
            env={**base, **extra},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    out = run({"PRECIS_LAND_GIT_CONFIG": str(trusted)})
    assert out.returncode == 0, out.stderr
    env = dict(ln.split("=", 1) for ln in out.stdout.splitlines() if "=" in ln)
    pairs = {
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert ("core.hooksPath", "/dev/null") in pairs
    assert ("core.hooksPath", "/tmp/evil-hooks") not in pairs
    refused = run({"PRECIS_LAND_GIT_CONFIG": "relative/land-git-config.txt"})
    assert refused.returncode != 0
    assert "not an absolute path" in refused.stderr


def test_a_hook_in_repo_config_does_not_run_under_scrub_env(tmp_path: Path) -> None:
    """Round 7a-2 (b): a hooks path planted in a repository's config runs
    nothing for a git command a scrubbed helper starts."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = tmp_path / "hook-ran"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.hooksPath", str(hooks)], check=True
    )
    script = (
        f'source "{LIB}"\n'
        f'scrub_env_run git -C "{repo}" -c user.name=t -c user.email=t@t.invalid '
        "commit -q --allow-empty -m x\n"
        f'scrub_env_run git -C "{repo}" checkout -q -b other\n'
    )
    subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
        },
        check=True,
    )
    assert not marker.exists(), "a repo-config hook ran under scrub_env_run"


def test_scrub_env_run_keeps_the_exit_code(tmp_path: Path) -> None:
    script = f'source "{LIB}"\nscrub_env_run /bin/sh -c "exit 7"\necho "rc=$?"\n'
    out = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    assert out.strip() == "rc=7"


@pytest.mark.parametrize(
    "helper", ["scripts/impacted-tests", "scripts/gen-devin-hooks"]
)
def test_ship_runs_its_branch_code_helpers_scrubbed(helper: str) -> None:
    """Every host-side call of these helpers in scripts/ship goes through
    ``scrub_env_run``: a bare call would hand the branch's code the
    session's credentials."""
    text = SHIP.read_text(encoding="utf-8")
    calls = [
        line
        for line in text.splitlines()
        if re.search(rf"(?<![\w/-]){re.escape(helper)} ", line)
        and not line.lstrip().startswith("#")
        and "die " not in line
        and "[[ -f" not in line
    ]
    assert calls, f"{helper} is no longer called from scripts/ship"
    for line in calls:
        assert f"scrub_env_run {helper}" in line, line
