"""Pin the tools used to build and test the Memory + Factory host."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO / "docker" / "Dockerfile"
PYPROJECT = REPO / "pyproject.toml"
DEV_IMAGE_HASH = REPO / "scripts" / "lib" / "dev-image-hash.sh"
CHECK_TOOL_VERSIONS = REPO / "scripts" / "lib" / "check-dev-tool-versions.py"

DEV_TOOLS: tuple[str, ...] = ("pytest", "ruff", "mypy", "shellcheck-py")
MIN_GIT_VERSION: tuple[int, int, int] = (2, 43, 0)
MIN_RG_VERSION: tuple[int, int, int] = (15, 0, 0)
PINNED_RG_VERSION: tuple[int, int, int] = (15, 2, 0)
DEV_SYSTEM_PACKAGES: tuple[str, ...] = (
    "tmux",
    "openssh-client",
    "lsof",
)


def _dev_group_names() -> set[str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return {
        str(canonicalize_name(Requirement(spec).name))
        for spec in data.get("dependency-groups", {}).get("dev", [])
        if isinstance(spec, str)
    }


def _dockerfile_code_lines() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(
        DOCKERFILE.read_text(encoding="utf-8").splitlines(), start=1
    ):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append((lineno, line))
    return out


def _dockerfile_stages() -> dict[str, list[str]]:
    """Split docker/Dockerfile into {stage_name: logical instructions}."""
    stages: dict[str, list[str]] = {}
    current: str | None = None
    buf = ""
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
            continue
        instruction = (buf + stripped).strip()
        buf = ""
        m = re.match(r"^FROM\s+.+\s+AS\s+([A-Za-z0-9_.-]+)$", instruction, re.I)
        if m:
            current = m.group(1)
            stages[current] = []
            continue
        if current is not None and instruction:
            stages[current].append(instruction)
    return stages


def _load_check_versions():
    spec = importlib.util.spec_from_file_location(
        "check_dev_tool_versions", CHECK_TOOL_VERSIONS
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- 1. No dev-tool version spelled in docker/Dockerfile --------------------


def test_no_dev_tool_version_spelled_in_dockerfile() -> None:
    """Every dev-group tool (pytest, ruff, mypy, …) must come from uv.lock,
    never from a hand-written pin or version ARG in docker/Dockerfile."""
    dev_names = _dev_group_names()
    assert set(DEV_TOOLS) <= dev_names
    code_lines = _dockerfile_code_lines()

    violations: list[str] = []
    for lineno, line in code_lines:
        for name in sorted(dev_names):
            pat = re.escape(name).replace(r"\-", r"[-_]")
            if re.search(rf"(?<![A-Za-z0-9_.-]){pat}\s*(==|>=|<=|~=|!=|<|>|@)", line):
                violations.append(f"line {lineno}: {line.strip()}")
        if re.search(
            r"^\s*(ARG|ENV)\s+(PYTEST|RUFF|MYPY|SHELLCHECK)[A-Z0-9_]*=",
            line,
            re.IGNORECASE,
        ):
            violations.append(f"line {lineno}: {line.strip()}")

    assert not violations, (
        "docker/Dockerfile must not spell dev-tool versions (take them from uv.lock): "
        + "; ".join(violations)
    )


def test_dockerfile_stages_source_dev_tools_from_uv_lock() -> None:
    code = "\n".join(line for _, line in _dockerfile_code_lines())
    assert 'ARG PRECIS_DEPS_EXTRAS="--group dev"' in code
    assert "uv sync --frozen --no-install-project ${PRECIS_DEPS_EXTRAS}" in code
    assert "COPY pyproject.toml uv.lock" in code
    assert "AUTOCATPATH_REV" not in code
    assert "type=secret" not in code
    assert "bake-models" not in code
    assert "--all-extras" not in code


def test_gate_tools_stay_in_the_dev_image() -> None:
    stages = _dockerfile_stages()
    dev = "\n".join(stages["dev-system"])
    runtime = "\n".join(
        inst
        for name in ("system-base", "service", "host", "serve", "worker")
        for inst in stages[name]
    )
    for tool in DEV_SYSTEM_PACKAGES:
        assert tool in dev.split()
        assert tool not in runtime.split()
    assert "openssh-server" not in dev
    for target in ("serve", "worker", "embedder"):
        assert "USER precis" in stages[target]
    assert "PRECIS_AUTO_MIGRATE=0" in "\n".join(stages["service"])
    assert 'ENV PRECIS_WORKER_SERVICES=""' in stages["worker"]


def test_dev_system_installs_pinned_git_above_floor_and_omits_bookworm_apt_git() -> (
    None
):
    """Stage git-build compiles a sha256-pinned upstream git >= 2.43.0 against
    the base bookworm image and dev-system copies it instead of installing
    Debian bookworm's git 2.39.5 via apt."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    ver_m = re.search(r"^ARG GIT_VERSION=(\d+)\.(\d+)\.(\d+)$", text, re.M)
    assert ver_m, "docker/Dockerfile must declare ARG GIT_VERSION=X.Y.Z"
    pinned_ver = tuple(int(g) for g in ver_m.groups())
    assert pinned_ver >= MIN_GIT_VERSION, (
        f"ARG GIT_VERSION={pinned_ver} must be >= {MIN_GIT_VERSION}"
    )
    sha_m = re.search(r"^ARG GIT_SHA256=([0-9a-f]{64})$", text, re.M)
    assert sha_m, "docker/Dockerfile must pin ARG GIT_SHA256=<64 hex chars>"

    stages = _dockerfile_stages()
    assert "git-build" in stages
    git_build = "\n".join(stages["git-build"])
    assert (
        "mirrors.edge.kernel.org/pub/software/scm/git/git-${GIT_VERSION}.tar.xz"
        in git_build
    )
    assert "sha256sum -c -" in git_build
    assert "prefix=/usr/local" in git_build
    assert "DESTDIR=/out" in git_build

    dev_sys = "\n".join(stages["dev-system"])
    assert "COPY --from=git-build /out/usr/local/ /usr/local/" in dev_sys
    assert "git --version" in dev_sys
    assert "git-remote-https" in dev_sys
    # Bookworm apt's `git` (2.39.5) must not be installed in dev-system.
    for inst in stages["dev-system"]:
        if "apt-get install" in inst:
            assert not re.search(r"(?<![A-Za-z0-9_.-])git(?![A-Za-z0-9_.-])", inst), (
                f"dev-system must not install Debian bookworm apt git: {inst}"
            )

    base_and_runtime = "\n".join(stages["system-base"] + stages["host"])
    assert "COPY --from=git-build" not in base_and_runtime


def test_dev_system_installs_pinned_ripgrep_above_floor_and_omits_bookworm_apt_ripgrep() -> (
    None
):
    """Stage dev-system installs a sha256-pinned upstream ripgrep >= 15.0.0
    static musl archive for both amd64 and arm64 (matching
    check-dev-tool-versions.py::PINNED_RG_VERSION) instead of Debian bookworm's
    apt ripgrep 13.0.0, and non-dev stages omit ripgrep."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    ver_m = re.search(r"^ARG RIPGREP_VERSION=(\d+)\.(\d+)\.(\d+)$", text, re.M)
    assert ver_m, "docker/Dockerfile must declare ARG RIPGREP_VERSION=X.Y.Z"
    pinned_ver = tuple(int(g) for g in ver_m.groups())
    assert pinned_ver >= MIN_RG_VERSION, (
        f"ARG RIPGREP_VERSION={pinned_ver} must be >= {MIN_RG_VERSION}"
    )
    mod = _load_check_versions()
    assert pinned_ver == tuple(mod.PINNED_RG_VERSION), (
        f"docker/Dockerfile RIPGREP_VERSION={pinned_ver} != "
        f"check-dev-tool-versions.py PINNED_RG_VERSION={mod.PINNED_RG_VERSION}"
    )
    assert re.search(r"^ARG RIPGREP_SHA256_AMD64=([0-9a-f]{64})$", text, re.M), (
        "docker/Dockerfile must pin ARG RIPGREP_SHA256_AMD64=<64 hex chars>"
    )
    assert re.search(r"^ARG RIPGREP_SHA256_ARM64=([0-9a-f]{64})$", text, re.M), (
        "docker/Dockerfile must pin ARG RIPGREP_SHA256_ARM64=<64 hex chars>"
    )

    stages = _dockerfile_stages()
    dev_sys = "\n".join(stages["dev-system"])
    assert (
        "https://github.com/BurntSushi/ripgrep/releases/download/"
        "${RIPGREP_VERSION}/ripgrep-${RIPGREP_VERSION}-${target}.tar.gz" in dev_sys
    )
    assert "x86_64-unknown-linux-musl" in dev_sys
    assert "aarch64-unknown-linux-musl" in dev_sys
    assert "${RIPGREP_SHA256_AMD64}" in dev_sys
    assert "${RIPGREP_SHA256_ARM64}" in dev_sys
    assert "sha256sum -c -" in dev_sys
    assert "/usr/local/bin/rg" in dev_sys
    assert "rg --version" in dev_sys
    # Bookworm apt's `ripgrep` (13.0.0) must not be installed in dev-system.
    for inst in stages["dev-system"]:
        if "apt-get install" in inst:
            assert not re.search(
                r"(?<![A-Za-z0-9_.-])ripgrep(?![A-Za-z0-9_.-])", inst
            ), f"dev-system must not install Debian bookworm apt ripgrep: {inst}"

    non_dev_stages = [
        "system-base",
        "service",
        "host",
        "serve",
        "worker",
        "embedder",
    ]
    non_dev = "\n".join(inst for name in non_dev_stages for inst in stages[name])
    assert "BurntSushi/ripgrep" not in non_dev
    assert not re.search(r"(?<![A-Za-z0-9_.-])ripgrep(?![A-Za-z0-9_.-])", non_dev)


# --- 2. Combined uv.lock + Dockerfile label & hash helper -------------------


def test_dockerfile_dev_stage_declares_lock_and_combined_input_labels() -> None:
    """Stage dev keeps precis.uv_lock_sha256 for existing readers and adds
    precis.dev_inputs_sha256 for uv.lock + docker/Dockerfile together."""
    dev_stage = "\n".join(_dockerfile_stages()["dev"])
    assert "ARG PRECIS_UV_LOCK_SHA256=unknown" in dev_stage
    assert "ARG PRECIS_DEV_INPUTS_SHA256=unknown" in dev_stage
    assert "precis.uv_lock_sha256=$PRECIS_UV_LOCK_SHA256" in dev_stage
    assert "precis.dev_inputs_sha256=$PRECIS_DEV_INPUTS_SHA256" in dev_stage


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash helper")
def test_dev_image_inputs_hash_tracks_uv_lock_and_dockerfile(tmp_path: Path) -> None:
    """scripts/lib/dev-image-hash.sh hashes uv.lock AND docker/Dockerfile
    together and changes whenever either input changes."""
    root = tmp_path / "repo"
    (root / "docker").mkdir(parents=True)
    lock_a = "version = 1\n# lock-a\n"
    df_a = "FROM scratch\n# df-a\n"
    (root / "uv.lock").write_text(lock_a, encoding="utf-8")
    (root / "docker" / "Dockerfile").write_text(df_a, encoding="utf-8")

    def _compute(target: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{DEV_IMAGE_HASH}" && dev_image_inputs_sha256 "{target}"',
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )

    r1 = _compute(root)
    assert r1.returncode == 0, r1.stderr
    h1 = r1.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", h1)

    expected = hashlib.sha256(
        (
            f"uv.lock:{hashlib.sha256(lock_a.encode('utf-8')).hexdigest()}\n"
            f"docker/Dockerfile:{hashlib.sha256(df_a.encode('utf-8')).hexdigest()}\n"
        ).encode()
    ).hexdigest()
    assert h1 == expected

    # Changing docker/Dockerfile alone changes the combined hash.
    (root / "docker" / "Dockerfile").write_text(
        "FROM scratch\n# df-b\n", encoding="utf-8"
    )
    r2 = _compute(root)
    assert r2.returncode == 0, r2.stderr
    h2 = r2.stdout.strip()
    assert h2 != h1

    # Changing uv.lock alone changes the combined hash too.
    (root / "uv.lock").write_text("version = 1\n# lock-b\n", encoding="utf-8")
    r3 = _compute(root)
    assert r3.returncode == 0, r3.stderr
    h3 = r3.stdout.strip()
    assert h3 not in {h1, h2}

    # Missing either file fails nonzero.
    (root / "docker" / "Dockerfile").unlink()
    r4 = _compute(root)
    assert r4.returncode != 0


# --- 3. Build-time installed-versions check as last RUN step ----------------


def test_dockerfile_runs_installed_versions_check_as_last_run_step() -> None:
    stages = _dockerfile_stages()

    dev_runs = [i for i in stages["dev"] if i.startswith("RUN ")]
    assert dev_runs
    last_dev = dev_runs[-1]
    assert "scripts/lib/check-dev-tool-versions.py" in last_dev
    assert "/app/uv.lock" in last_dev
    assert "git --version" in last_dev
    assert "--git-version=" in last_dev
    assert "rg --version" in last_dev
    assert "--rg-version=" in last_dev


def _write_fake_site(site: Path, versions: dict[str, str]) -> None:
    """Populate a synthetic PYTHONPATH dir with PEP 376 .dist-info metadata."""
    site.mkdir(parents=True, exist_ok=True)
    for name, version in versions.items():
        dist_dir = site / f"{name.replace('-', '_')}-{version}.dist-info"
        dist_dir.mkdir(exist_ok=True)
        (dist_dir / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            encoding="utf-8",
        )


def test_check_dev_tool_versions_passes_and_fails_cleanly(tmp_path: Path) -> None:
    """scripts/lib/check-dev-tool-versions.py accepts matching versions and
    rejects mismatches, missing installs, and missing lock entries for all
    DEV_TOOLS (pytest, ruff, mypy, shellcheck-py) without reading the running
    container's pre-rebuild venv."""
    import os

    mod = _load_check_versions()
    assert tuple(mod.DEV_TOOLS) == DEV_TOOLS
    lock = (
        '[[package]]\nname = "pytest"\nversion = "9.1.1"\n\n'
        '[[package]]\nname = "ruff"\nversion = "0.17.3"\n\n'
        '[[package]]\nname = "mypy"\nversion = "2.3.0"\n\n'
        '[[package]]\nname = "shellcheck-py"\nversion = "0.11.0.1"\n'
    )
    good_versions = {
        "pytest": "9.1.1",
        "ruff": "0.17.3",
        "mypy": "2.3.0",
        "shellcheck-py": "0.11.0.1",
    }

    mismatches, verified = mod.check_versions(lock, installed=good_versions.get)
    assert mismatches == []
    assert verified == good_versions

    # Stale tool version fails and names the tool + both versions.
    mismatches_bad, _ = mod.check_versions(
        lock,
        installed={**good_versions, "pytest": "9.0.3"}.get,
    )
    assert len(mismatches_bad) == 1
    assert "pytest: installed 9.0.3 != uv.lock 9.1.1" in mismatches_bad[0]

    # Missing installed tool (including shellcheck-py) fails.
    mismatches_missing, _ = mod.check_versions(
        lock,
        installed={**good_versions, "shellcheck-py": None}.get,
    )
    assert len(mismatches_missing) == 1
    assert "shellcheck-py: not installed" in mismatches_missing[0]

    # Missing lock entry fails.
    mismatches_lock, _ = mod.check_versions(
        '[[package]]\nname = "pytest"\nversion = "9.1.1"\n',
        installed=good_versions.get,
    )
    assert any("ruff: missing from uv.lock" in m for m in mismatches_lock)
    assert any("mypy: missing from uv.lock" in m for m in mismatches_lock)
    assert any("shellcheck-py: missing from uv.lock" in m for m in mismatches_lock)

    # CLI against synthetic .dist-info metadata on PYTHONPATH (works before
    # and after image rebuild without depending on the pre-rebuild container's
    # venv or spawning git from Python).
    site = tmp_path / "site"
    _write_fake_site(site, good_versions)
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(lock, encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(site),
    }
    env.pop("DEV_TOOL_GIT_VERSION", None)
    env.pop("DEV_TOOL_RG_VERSION", None)
    sample_rg = "ripgrep 15.2.0 (rev deadbeef)\n\nfeatures:+pcre2\n"

    p_path = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.47.3",
            f"--rg-version={sample_rg}",
            str(lock_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_path.returncode == 0, p_path.stderr
    assert "dev-tool versions match uv.lock:" in p_path.stdout
    assert "shellcheck-py 0.11.0.1" in p_path.stdout
    assert "git 2.47.3" in p_path.stdout
    assert "rg 15.2.0" in p_path.stdout

    p_stdin = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.47.3",
            f"--rg-version={sample_rg}",
            "-",
        ],
        env=env,
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_stdin.returncode == 0, p_stdin.stderr

    p_env = subprocess.run(
        [sys.executable, str(CHECK_TOOL_VERSIONS), "-"],
        env={
            **env,
            "DEV_TOOL_GIT_VERSION": "git version 2.47.3",
            "DEV_TOOL_RG_VERSION": sample_rg,
        },
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_env.returncode == 0, p_env.stderr
    assert "git 2.47.3" in p_env.stdout
    assert "rg 15.2.0" in p_env.stdout

    # CLI exits 1 on version mismatch (ruff and shellcheck-py).
    skewed_lock = lock.replace("0.17.3", "0.0.1").replace("0.11.0.1", "0.10.0.1")
    p_bad = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.47.3",
            f"--rg-version={sample_rg}",
            "-",
        ],
        env=env,
        input=skewed_lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_bad.returncode == 1
    assert "ruff: installed 0.17.3 != uv.lock 0.0.1" in p_bad.stderr
    assert "shellcheck-py: installed 0.11.0.1 != uv.lock 0.10.0.1" in p_bad.stderr

    # CLI exits 1 when git < 2.43.0 (e.g. Debian bookworm's 2.39.5).
    p_old_git = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.39.5",
            f"--rg-version={sample_rg}",
            "-",
        ],
        env=env,
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_old_git.returncode == 1
    assert "git: installed 2.39.5 < minimum 2.43.0" in p_old_git.stderr

    # CLI exits 1 when rg drifts from the pin (e.g. Debian bookworm's 13.0.0).
    p_old_rg = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.47.3",
            "--rg-version=ripgrep 13.0.0\n-SIMD -AVX (compiled)\n",
            "-",
        ],
        env=env,
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_old_rg.returncode == 1
    assert "rg: installed 13.0.0 != pinned 15.2.0" in p_old_rg.stderr

    p_missing_git = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            f"--rg-version={sample_rg}",
            "-",
        ],
        env=env,
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_missing_git.returncode == 1
    assert (
        "git: not installed or version unreadable (minimum 2.43.0)"
        in p_missing_git.stderr
    )

    p_missing_rg = subprocess.run(
        [
            sys.executable,
            str(CHECK_TOOL_VERSIONS),
            "--git-version=git version 2.47.3",
            "-",
        ],
        env=env,
        input=lock,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert p_missing_rg.returncode == 1
    assert (
        "rg: not installed or version unreadable (expected 15.2.0)"
        in p_missing_rg.stderr
    )


def test_check_dev_tool_versions_git_floor_parsing_and_bounds() -> None:
    """scripts/lib/check-dev-tool-versions.py parses standard and platform git
    version strings, enforces MIN_GIT_VERSION == (2, 43, 0), and spawns no
    subprocess."""
    tree = ast.parse(CHECK_TOOL_VERSIONS.read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "subprocess" not in imported
    mod = _load_check_versions()
    assert tuple(mod.MIN_GIT_VERSION) == MIN_GIT_VERSION

    assert mod.parse_git_version("git version 2.39.5\n") == (2, 39, 5)
    assert mod.parse_git_version("git version 2.43.0\n") == (2, 43, 0)
    assert mod.parse_git_version("git version 2.50.1 (Apple Git-155)\n") == (2, 50, 1)
    assert mod.parse_git_version("git version 2.56.1.windows.1\n") == (2, 56, 1)
    assert mod.parse_git_version("2.43.0") == (2, 43, 0)
    assert mod.parse_git_version("not a version") is None
    assert mod.parse_git_version("") is None

    ok_floor, ver_floor = mod.check_git_version("git version 2.43.0\n")
    assert ok_floor == []
    assert ver_floor == "2.43.0"

    ok_newer, ver_newer = mod.check_git_version((2, 47, 3))
    assert ok_newer == []
    assert ver_newer == "2.47.3"

    bad_old, ver_old = mod.check_git_version("git version 2.39.5\n")
    assert bad_old == ["git: installed 2.39.5 < minimum 2.43.0"]
    assert ver_old is None

    bad_missing, ver_missing = mod.check_git_version(None)
    assert len(bad_missing) == 1
    assert "git: not installed or version unreadable (minimum 2.43.0)" in bad_missing[0]
    assert ver_missing is None

    bad_empty, ver_empty = mod.check_git_version("")
    assert len(bad_empty) == 1
    assert "git: not installed or version unreadable (minimum 2.43.0)" in bad_empty[0]
    assert ver_empty is None


def test_check_dev_tool_versions_rg_pin_parsing_and_validation() -> None:
    """scripts/lib/check-dev-tool-versions.py parses standard rg --version
    strings and enforces exact equality with PINNED_RG_VERSION (>= MIN_RG_VERSION)."""
    mod = _load_check_versions()
    assert tuple(mod.MIN_RG_VERSION) == MIN_RG_VERSION
    assert tuple(mod.PINNED_RG_VERSION) == PINNED_RG_VERSION
    assert tuple(mod.PINNED_RG_VERSION) >= tuple(mod.MIN_RG_VERSION)

    assert mod.parse_rg_version("ripgrep 13.0.0\n-SIMD -AVX (compiled)\n") == (13, 0, 0)
    assert mod.parse_rg_version(
        "ripgrep 15.2.0 (rev 1234abcd)\n\nfeatures:+pcre2\n"
    ) == (15, 2, 0)
    assert mod.parse_rg_version("15.2.0") == (15, 2, 0)
    assert mod.parse_rg_version("not ripgrep") is None
    assert mod.parse_rg_version("") is None

    ok, ver = mod.check_rg_version("ripgrep 15.2.0 (rev 1234abcd)\n")
    assert ok == []
    assert ver == "15.2.0"

    ok_tuple, ver_tuple = mod.check_rg_version((15, 2, 0))
    assert ok_tuple == []
    assert ver_tuple == "15.2.0"

    bad_bookworm, ver_bookworm = mod.check_rg_version("ripgrep 13.0.0\n")
    assert bad_bookworm == ["rg: installed 13.0.0 != pinned 15.2.0"]
    assert ver_bookworm is None

    bad_drift, ver_drift = mod.check_rg_version("ripgrep 15.0.0\n")
    assert bad_drift == ["rg: installed 15.0.0 != pinned 15.2.0"]
    assert ver_drift is None

    bad_none, ver_none = mod.check_rg_version(None)
    assert bad_none == ["rg: not installed or version unreadable (expected 15.2.0)"]
    assert ver_none is None

    bad_empty, ver_empty = mod.check_rg_version("")
    assert bad_empty == ["rg: not installed or version unreadable (expected 15.2.0)"]
    assert ver_empty is None
