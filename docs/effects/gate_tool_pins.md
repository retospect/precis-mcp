# Gate dev-tool pins from `uv.lock`: rebuild effect (Step A)

Target path: `docs/effects/gate_tool_pins.md`. Code is cited by anchor
(`path.py::Qual.name`); hostnames are written by role per the public-repo
hostname gate (`src/precis/utils/public_scan.py::NODE_HOSTNAME_PATTERNS`).

## What changes

Step A moves `docker/Dockerfile`'s dev-tool pins (`pytest`, `ruff`, `mypy`)
onto `uv.lock` as their single source of truth, adds `shellcheck-py==0.11.0.1`
to `[dependency-groups] dev` (and `uv.lock`), adds the gate CLI apt packages
(`tmux`, `openssh-client`, `openssh-server` binary only, `sudo`, `lsof`),
pinned upstream `git 2.47.3` (`>= 2.43.0` floor), and pinned upstream
`ripgrep 15.2.0` (`>= 15.0.0` floor) to `dev-system`, stamps a combined input
label covering `uv.lock` and `docker/Dockerfile` together, and adds a
build-time version check as the final step of the image build.
Landing Step A keeps no red window before images are rebuilt: no repository
test reads the running container's tool versions, `scripts/test` adds no label
refusal yet (Step B adds that after every host carries the new label), and
`scripts/test`'s default-on `PRECIS_TEST_AUTOBRIDGE=1`
(`scripts/lib/check-dev-deps.py::main`) auto-bridges `shellcheck-py` until
`precis-dev` is rebuilt.

After the `precis-dev` rebuild, the container gate runs the locked versions
from `uv.lock` instead of the former hardcoded Dockerfile pins:

| Tool | Before rebuild (former Dockerfile pin) | After rebuild (`uv.lock`) |
| --- | --- | --- |
| `ruff` | `0.15.16` | `0.17.3` |
| `mypy` | `2.1.0` | `2.3.0` |
| `pytest` | `9.0.3` | `9.1.1` |
| `shellcheck-py` | *(absent; 4 shellcheck tests skipped)* | `0.11.0.1` |
| `git` | `2.39.5` *(Debian bookworm apt; ~38 `test_ship_release.py` tests skipped)* | `2.47.3` *(pinned kernel.org tarball; floor `>= 2.43.0`)* |
| `rg` | `13.0.0` *(Debian bookworm apt; fails `test_rgignore.py`)* | `15.2.0` *(pinned `BurntSushi/ripgrep` static musl archive; minimum `15.0.0`)* |
| `sshd` | *(absent; `test_remote_ssh_credentials.py` skipped)* | `OpenSSH 9.2p1` *(Debian bookworm `openssh-server` binary only; no host keys, no service)* |

What changes in the image build itself:

1. **One pin source (`uv.lock`).** `pyproject.toml` adds
   `shellcheck-py==0.11.0.1` to `[dependency-groups] dev` (matching
   `.github/workflows/check.yml`), locked in `uv.lock`. Stage `dev-venv`
   installs the locked `dev` group via
   `uv sync --frozen --no-install-project --inexact --only-group dev`, and
   stage `code-task` reads `ruff`, `mypy`, and `pytest` versions from a
   bind-mounted `uv.lock` (with `deploy/playbooks/34-code-task-image.yml`
   staging `uv.lock` and folding those three pins into its staleness hash).
   Note: on `linux/aarch64`, PyPI ships no prebuilt `shellcheck-py` wheel, so
   `uv sync` builds `shellcheck-py==0.11.0.1` from its locked sdist via
   `setuptools-download`, which fetches and sha256-verifies the official
   `shellcheck-v0.11.0.linux.aarch64.tar.xz` release archive from GitHub.
   `tests/test_dockerfile_tool_pins.py::test_no_dev_tool_version_spelled_in_dockerfile`
   pins that no `[dependency-groups] dev` package version is spelled in
   `docker/Dockerfile`.
2. **Combined label (`precis.dev_inputs_sha256`) alongside the retained lock-only label (`precis.uv_lock_sha256`).**
   `scripts/lib/dev-image-hash.sh` hashes `uv.lock` and `docker/Dockerfile`
   together (`sha256("uv.lock:<sha>\ndocker/Dockerfile:<sha>\n")`) and
   `scripts/build-image` passes it as `PRECIS_DEV_INPUTS_SHA256` to stamp
   `LABEL precis.dev_inputs_sha256` on stage `dev`. Because Step A also adds
   `shellcheck-py==0.11.0.1` to `uv.lock`, both labels change on this step;
   future Dockerfile-only changes (where `uv.lock` does not move) still move
   `precis.dev_inputs_sha256` while leaving `precis.uv_lock_sha256` unchanged.
   `precis.uv_lock_sha256` is kept because four existing readers inspect it:
   - `scripts/mcp-image-refresh` (compares `precis-mcp:dev`'s lock label with
     the served checkout's `uv.lock`);
   - `scripts/image-dist-check` (`--lock-sha256` verifies a candidate image's
     lock label before distribution to builders);
   - `deploy/roles/precis_builder_host/tasks/gate_images.yml` (inspects
     `precis.uv_lock_sha256` on `precis-dev` and passes `--lock-sha256` to
     `scripts/image-dist-check`);
   - `src/precis/workers/capability_probe.py::GATE_LOCK_LABEL` (read by
     `src/precis/workers/capability_probe.py::_gate_image_stale` and
     `src/precis/workers/capability_probe.py::gate_image_lock_state` for the
     `gate_image` capability and `host_heartbeat.meta`).
3. **Build-time installed-versions guard as the last step.** Stage `dev` ends
   with a shell `RUN` that rejects any baked `/etc/ssh/ssh_host_*` key,
   captures `git --version`, `rg --version`, and `sshd -V`, and passes them via
   `--git-version="$git_ver"`, `--rg-version="$rg_ver"`, and
   `--sshd-version="$sshd_ver"` into
   `/opt/venv/bin/python -B /app/scripts/lib/check-dev-tool-versions.py /app/uv.lock`
   (`scripts/lib/check-dev-tool-versions.py::check_versions`,
   `scripts/lib/check-dev-tool-versions.py::check_git_version`,
   `scripts/lib/check-dev-tool-versions.py::check_rg_version`,
   `scripts/lib/check-dev-tool-versions.py::check_sshd_version`, `::main` — no
   Python subprocess launch), stage `code-task` ends with the equivalent check
   against bind-mounted `uv.lock`, and `scripts/build-image` runs the same
   shell-fed `check-dev-tool-versions.py --git-version="$git_ver" --rg-version="$rg_ver" --sshd-version="$sshd_ver" - < uv.lock`
   check (including the `/etc/ssh/ssh_host_*` absence check) on the temp tag
   after its `import autocatpath` smoke check and before retagging `precis-dev`
   (`tests/test_dockerfile_tool_pins.py::test_dockerfile_runs_installed_versions_check_as_last_run_step`,
   `tests/test_build_image.py::test_failed_tool_version_check_leaves_latest_alone_and_exits_nonzero`).
   If any of `pytest`, `ruff`, `mypy`, or `shellcheck-py` differs from
   `uv.lock` (or is missing), if `git --version` is below `2.43.0`
   (`scripts/lib/check-dev-tool-versions.py::MIN_GIT_VERSION`, the oldest git
   across production workers), if `rg --version` differs from pinned `15.2.0`
   (`scripts/lib/check-dev-tool-versions.py::PINNED_RG_VERSION`), if `sshd -V`
   is missing or unreadable, or if any host key was baked into `/etc/ssh`, the
   build fails and leaves the previous `precis-dev` tag untouched.
4. **Host/container bytecode isolation for `pytest 9.1.1`.** Both
   `docker/dev/compose.yaml` and `docker/dev/compose.mirror.local.yaml` set
   `PYTHONPYCACHEPREFIX=/tmp/precis-pycache` on `precis-dev`
   (`tests/test_gate_tool_cache_dirs.py::test_precis_dev_pycache_prefix_off_worktree`)
   so once host and container share Python 3.13 + `pytest 9.1.1`, container
   pytest never loads host-written `tests/__pycache__/*-pytest-9.1.1.pyc`
   over the `/app` bind mount. `tests/test_scripts_test_output.py::test_prewarm_silences_pysbd_import`
   resolves `.pyc` paths via `importlib.util.cache_from_source` so it works
   with `PYTHONPYCACHEPREFIX` set.
5. **Gate CLI tools in `dev-system` (closing release-gate skips).** Release
   r382 skipped 339 tests in `precis-dev`, in part because CLI binaries used by
   test suites were absent from `dev-system`. Stage `dev-system` (which feeds
   only `dev`, never `system-base`, `runtime`, `serve`, `worker`, `ingest`,
   `embedder`, `agent`, or `code-task`, pinned by
   `tests/test_dockerfile_tool_pins.py::test_dev_system_installs_gate_cli_tools_and_omits_them_from_runtime`)
   now installs:

| Tool / binary | Source / Debian package | Unskipped / activated tests | Image-policy status |
| --- | --- | --- | --- |
| `shellcheck` | `shellcheck-py==0.11.0.1` (`dev-venv`, from `uv.lock`) | `tests/test_scripts_lib.py::test_shellcheck`, `tests/test_host_ops.py::test_shellcheck`, `tests/test_overlay_sync.py::test_shellcheck`, `tests/test_deploy_hardening_role.py::test_role_shell_scripts_pass_shellcheck` | Allowed; locked in `uv.lock` and verified in final build check |
| `rg` (`15.2.0`, minimum `15.0.0`) | Official `BurntSushi/ripgrep` `15.2.0` static musl archive (`x86_64-unknown-linux-musl` / `aarch64-unknown-linux-musl`) from GitHub Releases, sha256-pinned in `docker/Dockerfile` (`dev-system` installs `/usr/local/bin/rg` and omits bookworm apt `ripgrep` `13.0.0`) | `tests/test_python_code_anchors.py`, `tests/test_rgignore.py::test_rg_files_lists_only_authored` | Allowed; static musl binary (no bookworm glibc constraint), verified by `sha256sum -c -` and pinned in `check-dev-tool-versions.py` (`tests/test_dockerfile_tool_pins.py::test_dev_system_installs_pinned_ripgrep_above_floor_and_omits_bookworm_apt_ripgrep`) |
| `tmux` | `tmux` (`dev-system`) | `tests/test_fleet_verbs.py`, `tests/test_fleet_watch.py` | Allowed; non-root private-socket tests |
| `ssh-keygen`, `ssh-agent`, `ssh-add`, `ssh` | `openssh-client` (`dev-system`) | `tests/test_remote_ssh_credentials.py` (12 client tests unskipped) | Allowed; client tools only |
| `sshd` | `openssh-server` (`dev-system`, binary only) | `tests/test_remote_ssh_credentials.py::test_loopback_pins_and_auth` (2 loopback host-key pin + auth cases; missing `sshd` fails rather than skipping) | Allowed (binary only): package-generated `/etc/ssh/ssh_host_*` keys and service autostart links are removed in the same `RUN` layer so no host key is baked and no daemon is enabled or started; `/run/sshd` (`0755 root:root`) is created for the fixture, each test generates ephemeral host keys in `tmp_path`, and the final build check enforces `sshd -V` + zero baked host keys |
| `visudo` | `sudo` (`dev-system`) | `tests/test_deploy_claude_run_user.py::test_rendered_sudoers_parses_under_visudo` | Allowed; no repository image policy refuses `sudo` in `dev-system` (`precis` holds no sudoers grant, `/usr/sbin/visudo -cf` runs unprivileged, and `sudo` stays out of `system-base`/`runtime`) |
| `lsof` | `lsof` (`dev-system`) | `tests/test_index_lock_reap.py` (runs against real Linux `lsof` instead of its `/proc` stand-in) | Allowed; non-root `/proc` reader |
| `git` (`2.47.3`, floor `>= 2.43.0`) | Upstream `git-2.47.3.tar.xz` from `mirrors.edge.kernel.org`, sha256-pinned, compiled in stage `git-build` against the bookworm base image (`dev-system` copies `/usr/local/` and omits bookworm apt `git` `2.39.5`) | `tests/test_ship_release.py` (~38 tests unskipped: `git merge-tree --merge-base` requires `git >= 2.40`) | Allowed; Debian `bookworm-backports` has no `git` package and Debian `trixie` `git` requires `libc6 >= 2.38` (bookworm has `2.36`). Build tools stay in `git-build`, `system-base`/`runtime` stay untouched, and the final build check enforces `git --version >= 2.43.0` (`tests/test_dockerfile_tool_pins.py::test_dev_system_installs_pinned_git_above_floor_and_omits_bookworm_apt_git`) |

Developer-host floor: local `.rgignore` lookup with a path argument (`tests/test_rgignore.py::test_rg_files_lists_only_authored`) requires `ripgrep >= 15.0.0` (developers' machines are not pinned by the image).

Omitted tools / remaining known skips:

- **`docker`** (`tests/test_mcp_http_proxy_rig.py`) and **`tblite`**
  (`tests/_tblite.py`, no `linux/aarch64` PyPI wheel): stay as known skips.

## Findings list under the newer tools (on `main` today)

All checks were run against the synced `uv.lock` dev environment
(`ruff 0.17.3`, `mypy 2.3.0`, `pytest 9.1.1`, `shellcheck-py 0.11.0.1`,
Python `3.13.5`) before the rebuild:

| Check | Command | Count | Verdict / details |
| --- | --- | --- | --- |
| Ruff lint | `uv run --no-sync ruff check .` | **0** findings | `All checks passed!` |
| Ruff format | `uv run --no-sync ruff format --check .` | **0** findings | `4967 files already formatted` |
| Mypy (host darwin) | `uv run --no-sync mypy src tests` | **0** errors | `Success: no issues found in 4743 source files` |
| Mypy (Linux target) | `uv run --no-sync mypy --platform linux src tests` | **0** errors | `Success: no issues found in 4743 source files` |
| Shellcheck (`shellcheck-py 0.11.0.1`) | `shellcheck -x scripts/lib/*.sh scripts/overlay-sync scripts/host-ops/*` + `shellcheck deploy/roles/hardening/files/*` | **0** findings (1 fixed here) | Fixed `SC2034` on `DEV_IMAGE_INPUTS_LABEL` in our new `scripts/lib/dev-image-hash.sh`; all 4 gate shellcheck suites pass |
| Pytest collection / deprecations | `uv run --no-sync pytest --collect-only -n0 -W default` | **0** collection errors, **0** pytest deprecations | `76747 tests collected`; 0 `PytestDeprecationWarning` / `PytestRemovedIn*Warning` / `PytestUnknownMarkWarning` |

**Actionable findings to fix before rebuild: empty (0 items).** The only
finding from the newly added checks (`SC2034` in `scripts/lib/dev-image-hash.sh`)
is fixed in this lane; nothing needs a separate follow-up lane before the rebuild.

Notes on scope and non-pytest warnings observed during collection:

- Under `-W default`, `pytest --collect-only` emitted 8 pre-existing non-deprecation
  or third-party warnings: 1 `PytestAssertRewriteWarning` (`Module already imported so cannot be rewritten; precis.testing`),
  5 `<unknown>` `SyntaxWarning`s from dynamic string compilation in test fixtures,
  1 `ResourceWarning` (unclosed `sqlite3.Connection` at GC), and 1 SWIG
  `DeprecationWarning` at interpreter shutdown (`builtin type swigvarlink has no __module__ attribute`).
  None are new to `pytest 9.1.1`, and `scripts/lib/pytest-inner.sh` runs pytest
  with `-p no:warnings`.
- `mypy 2.3.0` was run from the host's synced dev venv (which omits container-only
  optional extras such as `[asa]`, `[asa-slack]`, and `[catalyst]`; those
  modules are already listed under `[[tool.mypy.overrides]]` with
  `ignore_missing_imports = true` in `pyproject.toml`). Once the gate host's
  `precis-dev` image is rebuilt with `mypy 2.3.0`, the first `scripts/test --typecheck`
  there will confirm the container-extra overlay as well.

## Local workstation `precis-dev` image and rebuild ownership

- **Does this local macOS workstation have its own `precis-dev` image that lane tests use?**
  **Yes.** Every local `scripts/test` run (including lane runs under the host
  test-slot lock) executes inside the local Docker daemon's `precis-dev` image
  (`docker/dev/compose.yaml`, service `precis-dev`). Before Step A lands, that
  local image's `precis.uv_lock_sha256` label matched `main`'s `uv.lock`, yet
  its baked `/opt/venv` carried the old hardcoded pins (`ruff 0.15.16`,
  `mypy 2.1.0`, `pytest 9.0.3`, no `shellcheck-py` on Python `3.13.15`) and
  had no `precis.dev_inputs_sha256` label.
- **Who rebuilds it (and the fleet images)?**
  Neither `scripts/test`, builder lanes, nor the dark factory
  (`src/precis/workers/job_types/pin_bump.py::REV_LABEL` — the factory waits
  on labels and files an ask; it never builds `precis-dev`) rebuilds
  `precis-dev`. Rebuild ownership by host role:
  - **Gate host (`deploy` user's Colima VM):** the operator / console runs
    `scripts/build-image precis-dev` as `deploy` in the gate checkout after
    pulling `main`. `deploy/roles/precis_worker_agent/tasks/colima_deploy.yml`
    only bootstraps `precis-dev` when the tag is absent (and only if
    `precis_deploy_gate_image_build` is enabled); it does not replace an
    existing tag.
  - **Managed fleet builders:** `deploy/roles/precis_builder_host/tasks/gate_images.yml`
    pulls a replacement `precis-dev` from `precis_builder_gate_image_source`
    (verified by `scripts/image-dist-check`) when the tag is missing or its
    `precis.uv_lock_sha256` label differs from the deployed checkout's
    `uv.lock`. Because Step A now adds `shellcheck-py==0.11.0.1` to `uv.lock`,
    `precis.uv_lock_sha256` moves alongside `precis.dev_inputs_sha256`, so once
    the operator / console publishes the rebuilt image, the builder role's
    existing lock probe detects the update (and for future Dockerfile-only
    edits where `uv.lock` does not move, Step B's `precis.dev_inputs_sha256`
    check catches staleness).
  - **This local macOS workstation:** unmanaged by `precis_builder_host`; the
    operator / console rebuilds it directly from a pulled `main` checkout with
    `scripts/build-image precis-dev` (requiring 60 GB free in the Docker VM
    and `GH_TOKEN` / `gh auth token` for the private `autocatpath` layer), or
    with `scripts/mcp-image-refresh --force` when refreshing `precis-mcp:dev`
    at the same time.
