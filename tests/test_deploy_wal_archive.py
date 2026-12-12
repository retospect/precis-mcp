"""WAL archiving for point-in-time recovery, as role code (docs/runbooks/wal-archiving.md).

Four guarantees are pinned here:

- ``postgresql.conf.j2`` renders byte-identical until the overlay defines
  ``postgres_archive_mode``: archive_mode is the one restart, so the file
  that restarts Postgres must not change before Reto's line.
- Everything reloadable goes into ``conf.d/archive.conf`` with a reload
  handler, never the restart one.
- The receiver (the loopback key's forced command) refuses without the
  sentinel, on a local device, on a name that is not a WAL file and on an
  existing file with other content; it is run here against a fake target.
- Expiry deletes WAL only behind a newer verified base.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

from tests.test_deploy_monitoring_alerting import _render as _render_monitoring

_ROLES = Path(__file__).resolve().parent.parent / "deploy" / "roles"
_PG = _ROLES / "postgres"
_BK = _ROLES / "backups"

_CONF_VARS: dict[str, object] = {
    "postgres_port": 5432,
    "os_family": "darwin",
}

_ARCHIVE_BLOCK = re.compile(
    r"\{% if postgres_archive_mode is defined %\}.*?\{% endif -%\}\n?", re.S
)


def _ansible_env() -> jinja2.Environment:
    """Jinja as Ansible's template module sets it up (trim_blocks on, the
    trailing newline kept), so whitespace control is tested as deployed."""
    env = jinja2.Environment(
        trim_blocks=True,
        keep_trailing_newline=True,
        undefined=jinja2.StrictUndefined,
    )
    env.filters["bool"] = bool
    return env


def _conf_src() -> str:
    return (_PG / "templates" / "postgresql.conf.j2").read_text(encoding="utf-8")


def _render_conf(src: str, **extra: object) -> str:
    return _ansible_env().from_string(src).render(**{**_CONF_VARS, **extra})


# ── postgresql.conf.j2: byte-identical without the overlay variable ──


def test_conf_without_the_variable_renders_byte_identical_to_before() -> None:
    src = _conf_src()
    blocks = _ARCHIVE_BLOCK.findall(src)
    assert len(blocks) == 1, "exactly one postgres_archive_mode block"
    before = _ARCHIVE_BLOCK.sub("", src)
    assert "archive" not in before, "archive settings only inside the gated block"
    assert _render_conf(src) == _render_conf(before)
    assert "archive_mode" not in _render_conf(src)


def test_conf_with_the_variable_adds_only_the_archive_mode_lines() -> None:
    src = _conf_src()
    plain = _render_conf(src)
    for value, want in ((True, "on"), (False, "off")):
        out = _render_conf(src, postgres_archive_mode=value)
        assert out.startswith(plain), "the block only appends"
        added = out[len(plain) :]
        assert added.endswith(f"\narchive_mode = {want}\n")
        settings = [
            ln for ln in added.splitlines() if ln.strip() and not ln.startswith("#")
        ]
        assert settings == [f"archive_mode = {want}"]


_HBA_VARS: dict[str, object] = {
    "pg_user": "deploy",
    "lan_subnet": "192.0.2.0/24",
    "tailscale_subnet": "198.51.100.0/24",
}
_HBA_BLOCK = _ARCHIVE_BLOCK


def _hba_src() -> str:
    return (_PG / "templates" / "pg_hba.conf.j2").read_text(encoding="utf-8")


def test_pg_hba_without_the_variable_renders_byte_identical_to_before() -> None:
    src = _hba_src()
    assert len(_HBA_BLOCK.findall(src)) == 1
    before = _HBA_BLOCK.sub("", src)
    env = _ansible_env()
    assert env.from_string(src).render(**_HBA_VARS) == env.from_string(before).render(
        **_HBA_VARS
    )
    assert not re.search(r"^local\s+replication", before, re.M)


def test_pg_hba_with_the_variable_adds_local_replication_for_the_server_user_only() -> (
    None
):
    env = _ansible_env()
    plain = env.from_string(_hba_src()).render(**_HBA_VARS)
    out = env.from_string(_hba_src()).render(**_HBA_VARS, postgres_archive_mode=True)
    assert out.startswith(plain)
    rules = [
        ln.split()
        for ln in out[len(plain) :].splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert rules == [["local", "replication", "deploy", "trust"]]


def test_pg_hba_change_reloads_never_restarts() -> None:
    (task,) = [
        t
        for t in _tasks(_PG)
        if t.get("ansible.builtin.template", {}).get("src") == "pg_hba.conf.j2"
    ]
    assert task["notify"] == "reload postgresql"
    (check,) = [h for h in _handlers(_PG) if h.get("listen") == "reload postgresql"]
    assert "pg_hba_file_rules" in " ".join(check["ansible.builtin.command"]["argv"])


def test_archive_mode_lives_only_in_the_restart_file() -> None:
    conf = (_PG / "templates" / "archive.conf.j2").read_text(encoding="utf-8")
    assert not re.search(r"^\s*archive_mode\s*=", conf, re.M)


# ── conf.d/archive.conf: reloadable, with a reload handler ──


def _render_archive_conf(**extra: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined, trim_blocks=True)
    env.filters["bool"] = bool
    src = (_PG / "templates" / "archive.conf.j2").read_text(encoding="utf-8")
    return env.from_string(src).render(
        **{"shared_mount": "/mnt/cluster", "pg_user": "deploy", **extra}
    )


def _settings(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in text.splitlines():
        m = re.match(r"^(\w+) = (.*)$", ln)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def test_archive_conf_before_the_restart_carries_only_the_command() -> None:
    # archive_timeout switches segments even with archiving off and
    # wal_keep_size holds disk: both wait for archive_mode.
    s = _settings(_render_archive_conf())
    assert set(s) == {"archive_command"}


def test_archive_conf_ships_the_loopback_ssh_command() -> None:
    s = _settings(
        _render_archive_conf(host_local_root="/opt/nfs", postgres_archive_mode=True)
    )
    assert set(s) == {"archive_command", "archive_timeout", "wal_keep_size"}
    cmd = s["archive_command"]
    assert cmd.startswith(
        "'/usr/bin/ssh -F /dev/null -i /opt/nfs/wal-archive/id_ed25519 "
    )
    assert cmd.endswith(" deploy@127.0.0.1 %f < %p'")
    for opt in ("BatchMode=yes", "ConnectTimeout=10", "ServerAliveInterval=10"):
        assert f"-o {opt}" in cmd
    # no quote inside the quoted value
    assert "'" not in cmd[1:-1]
    assert s["archive_timeout"] == "300"
    assert s["wal_keep_size"] == "'8GB'"


def test_archive_conf_paused_is_the_rollback() -> None:
    s = _settings(_render_archive_conf(wal_archive_paused=True))
    assert s["archive_command"] == "'/usr/bin/true'"


def test_state_dir_default_agrees_between_the_roles() -> None:
    defaults = yaml.safe_load(
        (_BK / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    for over in ({"host_local_root": "/opt/nfs"}, {}):
        vars_ = {"shared_mount": "/mnt/cluster", **over}
        role = env.from_string(defaults["wal_archive_state_dir"]).render(**vars_)
        cmd = _settings(_render_archive_conf(**over))["archive_command"]
        assert f"-i {role}/id_ed25519 " in cmd


def _tasks(role: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load((role / "tasks" / "main.yml").read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def _handlers(role: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load((role / "handlers" / "main.yml").read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def test_archive_conf_task_reloads_and_is_dark_by_default() -> None:
    (task,) = [
        t
        for t in _tasks(_PG)
        if t.get("ansible.builtin.template", {}).get("src") == "archive.conf.j2"
    ]
    assert task["notify"] == "reload postgresql"
    assert task["when"] == "wal_archive_enabled | default(false) | bool"
    assert task["ansible.builtin.template"]["dest"].endswith("/conf.d/archive.conf")
    (cluster,) = [
        t
        for t in _tasks(_PG)
        if t.get("ansible.builtin.template", {}).get("src") == "postgresql.conf.j2"
    ]
    assert cluster["notify"] == "restart postgresql"


def test_play_asserts_the_server_segment_size_matches_the_receiver() -> None:
    # The receiver's exact-size check would refuse every segment on a
    # cluster initdb'd with another wal_segment_size: the play fails first.
    tasks = _tasks(_PG)
    names = [t["name"] for t in tasks]
    read = tasks[names.index("Read the server's WAL segment size (WAL archiving)")]
    check = tasks[
        names.index("Assert the WAL segment size matches the archive receiver's")
    ]
    assert names.index(read["name"]) > names.index(
        "Wait for PostgreSQL to accept connections on the /tmp socket"
    )
    assert names.index(check["name"]) == names.index(read["name"]) + 1
    for t in (read, check):
        assert t["when"] == "wal_archive_enabled | default(false) | bool"
    query = read["community.postgresql.postgresql_query"]["query"]
    assert "pg_size_bytes(current_setting('wal_segment_size'))" in query
    assert read["register"] == "pg_wal_segment_size"

    (that,) = check["ansible.builtin.assert"]["that"]
    env = jinja2.Environment()
    env.filters["int"] = int
    expr = env.compile_expression(that)

    def holds(server: int, **over: object) -> bool:
        res = {"query_result": [{"bytes": server}]}
        return bool(expr(pg_wal_segment_size=res, **over))

    assert holds(16777216)  # Postgres 17 default, no overlay value
    assert not holds(67108864)  # a 64 MiB cluster with the default
    assert holds(67108864, wal_archive_segment_bytes=67108864)
    # the backups role's default is the same number
    defaults = yaml.safe_load(
        (_BK / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    assert defaults["wal_archive_segment_bytes"] == 16777216
    assert "default(16777216)" in that


def test_reload_handler_reloads_and_never_restarts() -> None:
    reload_ = [
        h for h in _handlers(_PG) if "reload postgresql" in (h["name"], h.get("listen"))
    ]
    assert len(reload_) == 2
    text = yaml.safe_dump(reload_)
    assert "pg_reload_conf()" in text and "pg_file_settings" in text
    assert "kickstart" not in text and "restarted" not in text


# ── the backups role tasks ──


def test_backup_tasks_are_dark_and_the_key_is_loopback_forced_command() -> None:
    tasks = _tasks(_BK)
    wal = [t for t in tasks if "wal_archive_enabled" in str(t.get("when", ""))]
    assert len(wal) >= 5
    (auth,) = [t for t in wal if "ansible.posix.authorized_key" in t]
    opts = auth["ansible.posix.authorized_key"]["key_options"]
    assert opts.startswith('restrict,from="127.0.0.1,::1",command="')
    assert opts.endswith('/scripts/wal_archive_recv.sh"')
    (keygen,) = [t for t in wal if "ansible.builtin.command" in t]
    assert keygen["ansible.builtin.command"]["argv"][0] == "/usr/bin/ssh-keygen"
    assert keygen["ansible.builtin.command"]["creates"].endswith("/id_ed25519")
    # no NAS directory is created: an unmounted NAS must not get one locally
    for t in wal:
        path = str(t.get("ansible.builtin.file", {}).get("path", ""))
        assert "wal_archive_root" not in path


def test_backup_crons_have_no_percent_and_the_base_waits_for_archive_mode() -> None:
    crons = {
        t["ansible.builtin.cron"]["name"]: t["ansible.builtin.cron"]
        for t in _tasks(_BK)
        if "ansible.builtin.cron" in t
    }
    metrics = crons["wal archive metrics"]
    base = crons["pg_basebackup weekly (pitr)"]
    for cron in (metrics, base):
        assert "%" not in cron["job"]
        assert "wal_archive_enabled" in cron["state"]
    assert "postgres_archive_mode" in base["state"]


# ── rendered scripts against a fake NAS ──

_SEG1 = "000000010000000000000010"
_SEG2 = "000000010000000000000011"
# The receiver tests render a 32-byte segment size; production is 16 MiB.
_SEG_BYTES = 32
_SEGDATA = b"S" * _SEG_BYTES
_OTHER = b"O" * _SEG_BYTES


def _render_script(name: str, tmp_path: Path, **extra: object) -> Path:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["bool"] = bool
    src = (_BK / "templates" / f"{name}.sh.j2").read_text(encoding="utf-8")
    vars_: dict[str, object] = {
        "ansible_managed": "managed",
        "os_family": "linux",
        "pg_user": "postgres",
        "nas_root": str(tmp_path / "nas"),
        "host_local_root": str(tmp_path / "local"),
        "backup_prom_dir": str(tmp_path / "prom"),
        "wal_archive_local_devices": ["/", str(tmp_path / "datavol")],
        **extra,
    }
    script = tmp_path / f"{name}.sh"
    script.write_text(env.from_string(src).render(**vars_), encoding="utf-8")
    return script


def _fake_bin(tmp_path: Path) -> Path:
    """``stat -c %d P`` reads P/.fake_dev (default 1, the root device) and
    first sleeps TEST_STAT_SLEEP seconds; ``zstd`` passes data through
    (``-t`` fails when TEST_ZSTD_T_EXIT is set, compress sleeps
    TEST_ZSTD_SLEEP seconds); ``sync`` sleeps TEST_SYNC_SLEEP seconds. The
    sleeps stand in for a hung NAS."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    commands = {
        "stat": """sleep "${TEST_STAT_SLEEP:-0}"
for last; do :; done
if [ -f "$last/.fake_dev" ]; then cat "$last/.fake_dev"; else echo 1; fi""",
        "zstd": """mode=c
for a; do case "$a" in -t*) mode=t ;; -d*) mode=d ;; esac; done
case "$mode" in
    c) sleep "${TEST_ZSTD_SLEEP:-0}"; cat ;;
    d) cat ;;
    t) cat > /dev/null; exit "${TEST_ZSTD_T_EXIT:-0}" ;;
esac""",
        "sync": 'sleep "${TEST_SYNC_SLEEP:-0}"',
    }
    for name, body in commands.items():
        cmd = bin_dir / name
        cmd.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        cmd.chmod(0o755)
    return bin_dir


def _pitr(tmp_path: Path, *, sentinel: bool = True, mounted: bool = True) -> Path:
    root = tmp_path / "nas" / "backups" / "postgres" / "pitr"
    (root / "wal").mkdir(parents=True)
    (root / "base").mkdir()
    (tmp_path / "datavol").mkdir()
    (tmp_path / "datavol" / ".fake_dev").write_text("2\n", encoding="utf-8")
    (tmp_path / "prom").mkdir()
    if sentinel:
        (root / ".precis-pitr-sentinel").write_text("", encoding="utf-8")
    if mounted:
        for d in (root / "wal", root / "base"):
            (d / ".fake_dev").write_text("7\n", encoding="utf-8")
    return root


def _run(
    script: Path,
    tmp_path: Path,
    *,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[bytes]:
    if sys.platform == "win32":
        pytest.skip("POSIX-only: runs the rendered bash script")
    bin_dir = _fake_bin(tmp_path)
    return subprocess.run(
        ["bash", str(script)],
        input=stdin,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "TMPDIR": str(tmp_path),
            **(env or {}),
        },
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _recv(
    tmp_path: Path, name: str, data: bytes = _SEGDATA, **kw: Any
) -> subprocess.CompletedProcess[bytes]:
    render = {"wal_archive_segment_bytes": _SEG_BYTES, **kw.pop("render", {})}
    script = _render_script("wal_archive_recv", tmp_path, **render)
    env = {"SSH_ORIGINAL_COMMAND": name, **kw.pop("env", {})}
    return _run(script, tmp_path, stdin=data, env=env, **kw)


def _wal_files(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "wal").iterdir() if p.name != ".fake_dev")


def _local_leftovers(tmp_path: Path) -> list[str]:
    """The receiver's local spool and stderr files: always removed."""
    return sorted(
        p.name
        for pattern in ("wal_archive_recv.??????", "wal_archive_spool.??????")
        for p in tmp_path.glob(pattern)
    )


def test_recv_archives_a_new_segment(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 0, r.stderr
    assert _wal_files(root) == [f"{_SEG1}.zst"]
    assert (root / "wal" / f"{_SEG1}.zst").read_bytes() == _SEGDATA
    assert _local_leftovers(tmp_path) == []


def test_recv_segment_size_defaults_to_postgres_16_mib(tmp_path: Path) -> None:
    script = _render_script("wal_archive_recv", tmp_path)
    assert "SEGMENT_BYTES=16777216\n" in script.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name",
    [
        "00000002.history",
        f"{_SEG1}.00000028.backup",
        f"{_SEG1}.partial",
    ],
)
def test_recv_accepts_every_archived_file_shape(tmp_path: Path, name: str) -> None:
    # History, backup-history and partial files have no fixed size.
    root = _pitr(tmp_path)
    r = _recv(tmp_path, name, b"any length\n")
    assert r.returncode == 0, r.stderr
    assert _wal_files(root) == [f"{name}.zst"]


@pytest.mark.parametrize(
    "name", ["00000002.history", f"{_SEG1}.00000028.backup", f"{_SEG1}.partial"]
)
def test_recv_refuses_an_empty_unsized_file(tmp_path: Path, name: str) -> None:
    root = _pitr(tmp_path)
    r = _recv(tmp_path, name, b"")
    assert r.returncode == 1
    assert b"is empty" in r.stderr
    assert _wal_files(root) == []


@pytest.mark.parametrize("size", [0, 1, _SEG_BYTES - 1, _SEG_BYTES + 1])
def test_recv_refuses_a_segment_of_the_wrong_size(tmp_path: Path, size: int) -> None:
    root = _pitr(tmp_path)
    r = _recv(tmp_path, _SEG1, b"S" * size)
    assert r.returncode == 1
    assert f"is {size} bytes, a segment is {_SEG_BYTES}".encode() in r.stderr
    assert _wal_files(root) == []
    assert _local_leftovers(tmp_path) == []


def test_recv_cut_stream_is_refused_and_the_retry_succeeds(tmp_path: Path) -> None:
    # The ssh client dies mid-segment: the receiver sees a clean EOF after
    # half the bytes. It must not publish them, or every retry of the whole
    # segment would meet a "different" file and archiving would wedge.
    root = _pitr(tmp_path)
    cut = _recv(tmp_path, _SEG1, _SEGDATA[: _SEG_BYTES // 2])
    assert cut.returncode == 1
    assert _wal_files(root) == []
    retry = _recv(tmp_path, _SEG1, _SEGDATA)
    assert retry.returncode == 0, retry.stderr
    assert (root / "wal" / f"{_SEG1}.zst").read_bytes() == _SEGDATA
    again = _recv(tmp_path, _SEG1, _SEGDATA)  # a lost reply: same bytes again
    assert again.returncode == 0, again.stderr
    assert _wal_files(root) == [f"{_SEG1}.zst"]


def test_recv_refuses_without_the_sentinel(tmp_path: Path) -> None:
    root = _pitr(tmp_path, sentinel=False)
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 1
    assert b"sentinel" in r.stderr
    assert _wal_files(root) == []


def test_recv_refuses_a_target_on_the_root_device(tmp_path: Path) -> None:
    root = _pitr(tmp_path, mounted=False)
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 1
    assert b"local device of /" in r.stderr
    assert _wal_files(root) == []


def test_recv_refuses_a_target_on_the_local_data_volume(tmp_path: Path) -> None:
    # macOS: an unmounted mount point is a directory on the data volume,
    # which is not the / device.
    root = _pitr(tmp_path)
    (root / "wal" / ".fake_dev").write_text("2\n", encoding="utf-8")
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 1
    assert b"datavol" in r.stderr
    assert _wal_files(root) == []


def test_recv_same_content_again_is_success_and_untouched(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    final = root / "wal" / f"{_SEG1}.zst"
    final.write_bytes(_SEGDATA)
    os.utime(final, (1_000_000, 1_000_000))
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 0, r.stderr
    assert final.read_bytes() == _SEGDATA
    assert final.stat().st_mtime == 1_000_000
    assert _wal_files(root) == [f"{_SEG1}.zst"]


def test_recv_never_overwrites_different_content(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    final = root / "wal" / f"{_SEG1}.zst"
    final.write_bytes(_OTHER)
    r = _recv(tmp_path, _SEG1)
    assert r.returncode == 1
    assert b"DIFFERENT content" in r.stderr
    assert final.read_bytes() == _OTHER
    assert _wal_files(root) == [f"{_SEG1}.zst"]


def test_recv_failed_verify_leaves_nothing(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    r = _recv(tmp_path, _SEG1, env={"TEST_ZSTD_T_EXIT": "1"})
    assert r.returncode == 1
    assert _wal_files(root) == []


@pytest.mark.parametrize(
    "stall",
    [
        "TEST_STAT_SLEEP",  # the device check on a hung mount
        "TEST_ZSTD_SLEEP",  # the write to the NAS
        "TEST_SYNC_SLEEP",  # the flush
    ],
)
def test_recv_watchdog_answers_one_on_a_hung_target(tmp_path: Path, stall: str) -> None:
    # The whole job runs under the deadline and nothing it starts can hold
    # the caller's pipes: capture_output waits for EOF on stdout and stderr,
    # so a surviving child would hold this call for the full sleep.
    root = _pitr(tmp_path)
    started = time.monotonic()
    r = _recv(
        tmp_path,
        _SEG1,
        render={"wal_archive_recv_timeout_s": 1},
        env={stall: "30"},
    )
    elapsed = time.monotonic() - started
    assert r.returncode == 1
    assert b"not archived within 1s" in r.stderr
    assert elapsed < 5, elapsed
    assert f"{_SEG1}.zst" not in _wal_files(root)
    assert _local_leftovers(tmp_path) == []


@pytest.mark.parametrize(
    "name",
    [
        "",
        "sh",
        "../../etc/passwd",
        "00000001000000000000001g",  # lower case is not a WAL name
        "0000000100000000000000",  # short
        f"{_SEG1}/../x",
        f"{_SEG1} extra",
        f"{_SEG1}.zst",
        "00000002.history; rm -rf /",
    ],
)
def test_recv_refuses_anything_but_a_wal_name(tmp_path: Path, name: str) -> None:
    root = _pitr(tmp_path)
    r = _recv(tmp_path, name)
    assert r.returncode == 1
    assert b"wal_archive_recv: refused:" in r.stderr
    assert _wal_files(root) == []


# ── expiry: only behind a newer verified base ──

_OLD = time.time() - 30 * 86400


def _base(root: Path, ts: str, start: str, *, verified: bool = True) -> Path:
    d = root / "base" / f"base_{ts}"
    d.mkdir()
    (d / "base.tar.zst").write_bytes(b"base")
    if verified:
        (d / "start_wal").write_text(f"{start}\n", encoding="utf-8")
        (d / "VERIFIED").write_text("1765000000\n", encoding="utf-8")
    return d


def _wal(root: Path, name: str, mtime: float = _OLD) -> None:
    p = root / "wal" / f"{name}.zst"
    p.write_bytes(b"w")
    os.utime(p, (mtime, mtime))


def _expire(tmp_path: Path) -> subprocess.CompletedProcess[bytes]:
    return _run(_render_script("wal_expire", tmp_path), tmp_path)


def test_expire_keeps_everything_with_fewer_than_two_verified_bases(
    tmp_path: Path,
) -> None:
    root = _pitr(tmp_path)
    _base(root, "20261201T061500Z", "000000010000000000000020")
    _base(root, "20261208T061500Z", "000000010000000000000030", verified=False)
    for seg in ("000000010000000000000001", "000000010000000000000025"):
        _wal(root, seg)
    r = _expire(tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(_wal_files(root)) == 2
    assert len(list((root / "base").glob("base_*"))) == 2


def test_expire_deletes_only_behind_the_older_kept_base(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    _base(root, "20261124T061500Z", "000000010000000000000010")
    _base(root, "20261201T061500Z", "000000010000000000000020")
    _base(root, "20261208T061500Z", "000000010000000000000030")
    _wal(root, "00000001000000000000000F")  # before the deleted base
    _wal(root, "00000001000000000000001F")  # before the older kept base: goes
    _wal(root, "000000020000000000000019")  # other timeline, still before: goes
    _wal(root, "000000010000000000000020")  # the kept base's start: stays
    _wal(root, "000000010000000000000025")
    _wal(root, "000000010000000000000012", mtime=time.time())  # too young: stays
    _wal(root, "00000001000000000000001E.00000028.backup")  # before: goes
    _wal(root, "00000002.history")  # never
    r = _expire(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _wal_files(root) == [
        "000000010000000000000012.zst",
        "000000010000000000000020.zst",
        "000000010000000000000025.zst",
        "00000002.history.zst",
    ]
    bases = sorted(p.name for p in (root / "base").glob("base_*"))
    assert bases == ["base_20261201T061500Z", "base_20261208T061500Z"]
    assert (tmp_path / "prom" / "pg_backup_wal-expire.prom").read_text(
        encoding="utf-8"
    ) == 'precis_pg_backup_failed{leg="wal-expire"} 0\n'


def test_expire_refuses_without_the_sentinel(tmp_path: Path) -> None:
    root = _pitr(tmp_path, sentinel=False)
    _base(root, "20261201T061500Z", "000000010000000000000020")
    _base(root, "20261208T061500Z", "000000010000000000000030")
    _wal(root, "000000010000000000000001")
    r = _expire(tmp_path)
    assert r.returncode == 1
    assert _wal_files(root) == ["000000010000000000000001.zst"]
    assert "} 1" in (tmp_path / "prom" / "pg_backup_wal-expire.prom").read_text(
        encoding="utf-8"
    )


def test_expire_refuses_a_garbled_start_wal(tmp_path: Path) -> None:
    root = _pitr(tmp_path)
    old = _base(root, "20261201T061500Z", "000000010000000000000020")
    (old / "start_wal").write_text("ZZZ\n", encoding="utf-8")
    _base(root, "20261208T061500Z", "000000010000000000000030")
    _wal(root, "000000010000000000000001")
    r = _expire(tmp_path)
    assert r.returncode == 1
    assert _wal_files(root) == ["000000010000000000000001.zst"]


# ── base backup ──


def _basebackup_bin(tmp_path: Path, start: str, archive_mode: str) -> dict[str, str]:
    """A fake pg_basebackup that streams a real tar holding backup_label and
    global/pg_control, and a fake psql answering SHOW archive_mode."""
    src = tmp_path / "pgdata"
    (src / "global").mkdir(parents=True)
    (src / "global" / "pg_control").write_bytes(b"ctl")
    (src / "backup_label").write_text(
        f"START WAL LOCATION: 0/10000028 (file {start})\nLABEL: x\n",
        encoding="utf-8",
    )
    bin_dir = _fake_bin(tmp_path)
    (bin_dir / "pg_basebackup").write_text(
        f'#!/bin/bash\necho "pg_basebackup $*" >> "$TEST_LOG"\n'
        f'tar -cf - -C "{src}" backup_label global\n',
        encoding="utf-8",
    )
    (bin_dir / "psql").write_text(
        f"#!/bin/bash\necho {archive_mode}\n", encoding="utf-8"
    )
    for name in ("pg_basebackup", "psql"):
        (bin_dir / name).chmod(0o755)
    scripts = tmp_path / "local" / "scripts"
    scripts.mkdir(parents=True)
    expire = scripts / "wal_expire.sh"
    expire.write_text('#!/bin/bash\necho "expire" >> "$TEST_LOG"\n', encoding="utf-8")
    expire.chmod(0o755)
    return {"TEST_LOG": str(tmp_path / "calls.log")}


def _basebackup(
    tmp_path: Path, *, archive_mode: str = "on", start_archived: bool = True
) -> subprocess.CompletedProcess[bytes]:
    root = _pitr(tmp_path)
    start = "000000010000000000000040"
    if start_archived:
        _wal(root, start, mtime=time.time())
    env = _basebackup_bin(tmp_path, start, archive_mode)
    script = _render_script("pg_basebackup", tmp_path, wal_archive_base_wal_wait_s=0)
    return _run(script, tmp_path, env=env)


def test_basebackup_publishes_a_verified_base_and_runs_expiry(tmp_path: Path) -> None:
    r = _basebackup(tmp_path)
    assert r.returncode == 0, r.stderr
    root = tmp_path / "nas" / "backups" / "postgres" / "pitr"
    (base,) = list((root / "base").glob("base_*"))
    assert re.fullmatch(r"base_\d{8}T\d{6}Z", base.name)
    assert (base / "start_wal").read_text(
        encoding="utf-8"
    ) == "000000010000000000000040\n"
    assert (base / "VERIFIED").read_text(encoding="utf-8").strip().isdigit()
    assert not list((root / "base").glob(".base_*"))
    log = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "-D - -Ft -X fetch" in log and log.rstrip().endswith("expire")
    prom = tmp_path / "prom" / "pg_backup_pg-basebackup.prom"
    assert prom.read_text(encoding="utf-8").endswith("} 0\n")


def test_basebackup_refuses_with_archive_mode_off(tmp_path: Path) -> None:
    r = _basebackup(tmp_path, archive_mode="off")
    assert r.returncode == 1
    root = tmp_path / "nas" / "backups" / "postgres" / "pitr"
    assert not [p for p in (root / "base").iterdir() if p.name != ".fake_dev"]
    assert not (tmp_path / "calls.log").exists()


def test_basebackup_without_its_start_segment_is_not_published(tmp_path: Path) -> None:
    r = _basebackup(tmp_path, start_archived=False)
    assert r.returncode == 1
    assert b"start segment" in r.stderr
    root = tmp_path / "nas" / "backups" / "postgres" / "pitr"
    assert not [p for p in (root / "base").iterdir() if p.name != ".fake_dev"]
    prom = tmp_path / "prom" / "pg_backup_pg-basebackup.prom"
    assert prom.read_text(encoding="utf-8").endswith("} 1\n")
    assert "expire" not in (tmp_path / "calls.log").read_text(encoding="utf-8")


# ── metrics ──


def _metrics(tmp_path: Path, row: str | None) -> dict[str, str]:
    root = _pitr(tmp_path)
    _base(root, "20261201T061500Z", "000000010000000000000020")
    newest = _base(root, "20261208T061500Z", "000000010000000000000030")
    (newest / "VERIFIED").write_text("1765200000\n", encoding="utf-8")
    bin_dir = _fake_bin(tmp_path)
    psql = "exit 2" if row is None else f"echo '{row}'"
    (bin_dir / "psql").write_text(f"#!/bin/bash\n{psql}\n", encoding="utf-8")
    (bin_dir / "psql").chmod(0o755)
    r = _run(_render_script("wal_metrics", tmp_path), tmp_path)
    assert r.returncode == 0, r.stderr
    text = (tmp_path / "prom" / "pg_wal_archive.prom").read_text(encoding="utf-8")
    return dict(ln.split(" ", 1) for ln in text.splitlines())


def test_metrics_report_the_archiver_and_the_newest_base(tmp_path: Path) -> None:
    m = _metrics(tmp_path, "1 42 3 1765300000 1765299000 4000000000 2")
    assert m["precis_pg_wal_archiver_up"] == "1"
    assert m["precis_pg_archive_mode"] == "1"
    assert m["precis_pg_archiver_failed_count"] == "3"
    assert m["precis_pg_archiver_last_archived_timestamp_seconds"] == "1765300000"
    assert m["precis_pg_wal_bytes"] == "4000000000"
    assert m["precis_pg_wal_ready_files"] == "2"
    assert m["precis_pg_wal_archive_sentinel"] == "1"
    assert m["precis_pg_basebackup_last_verified_timestamp_seconds"] == "1765200000"
    assert "precis_pg_wal_archive_bytes" in m


@pytest.mark.parametrize("row", [None, "1 2", "on x 3 4 5 6 7"])
def test_metrics_without_a_clean_row_report_down_only(
    tmp_path: Path, row: str | None
) -> None:
    m = _metrics(tmp_path, row)
    assert m["precis_pg_wal_archiver_up"] == "0"
    assert "precis_pg_archive_mode" not in m
    assert m["precis_pg_wal_archive_sentinel"] == "1"


# ── alert rules ──


def test_wal_alert_rules_are_present_and_scoped() -> None:
    rules = {
        r["alert"]: r
        for g in yaml.safe_load(_render_monitoring("alert_rules.yml.j2"))["groups"]
        for r in g["rules"]
    }
    for name in (
        "PgWalArchiveFailing",
        "PgWalArchiveStale",
        "PgBaseBackupOld",
        "PgWalArchiveSentinelMissing",
    ):
        assert "precis_pg_archive_mode == 1" in rules[name]["expr"], name
    assert (
        "increase(precis_pg_archiver_failed_count[10m]) > 0"
        in (rules["PgWalArchiveFailing"]["expr"])
    )
    assert "> 900" in rules["PgWalArchiveStale"]["expr"]
    assert "precis_pg_wal_ready_files > 0" in rules["PgWalArchiveStale"]["expr"]
    assert "> 8 * 86400" in rules["PgBaseBackupOld"]["expr"]
    assert rules["PgWalBacklog"]["expr"].endswith("> 20 * 1024 * 1024 * 1024")
    assert rules["PgWalBacklogCritical"]["labels"]["severity"] == "critical"
    assert "pg_wal_archive[.]prom" in rules["PgWalArchiveMetricStale"]["expr"]
    assert rules["PgWalArchiveMetricDown"]["expr"] == "precis_pg_wal_archiver_up == 0"
