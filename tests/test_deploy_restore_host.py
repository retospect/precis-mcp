"""Weekly restore test on a restore host (gr8888390) and the database-host
refusals (gr8888552).

Pins, rendered and run with every outside tool stubbed:

* the role is DARK by default: no baseline cron, the restore-host timer
  installed stopped, and the old weekly restore test on the database host
  removed (state absent) — turning it on FAILS the play;
* the restore-host tasks fail (never skip) on a host in the data group, a
  host the overlay names as a database host, or one running Postgres;
* the script refuses the live server, restores only into a throwaway
  container (--network none, large --shm-size, random password passed by
  name), runs the drill's checks against the baseline the DB node wrote,
  ALWAYS tears down (EXIT trap, also on SIGTERM) and writes a result file
  plus a textfile metric; the monitoring rules alert on a failed, stale or
  missing result;
* the baseline script writes the SQL's output beside today's archive.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import shutil
import signal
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

_ROLES = Path(__file__).resolve().parent.parent / "deploy" / "roles"
_DEPLOY = _ROLES.parent
_BACKUPS = _ROLES / "backups"
_SQL = _BACKUPS / "files" / "restore_baseline.sql"
_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only shell script")
_BASH = shutil.which("bash") or "/bin/bash"
_GB = 1024 * 1024  # KB per GB


def _defaults() -> dict[str, Any]:
    raw: dict[str, Any] = yaml.safe_load(
        (_BACKUPS / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    return raw


def _env() -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = bool
    env.filters["quote"] = shlex.quote
    env.filters["regex_replace"] = lambda s, pat, rep: re.sub(pat, rep, str(s))
    return env


def _render(name: str, **over: object) -> str:
    values: dict[str, Any] = {
        **_defaults(),
        "ansible_managed": "managed",
        "os_family": "linux",
        "nas_root": "/nas",
        "shared_mount": "/mnt/cluster",
        "pg_user": "postgres",
        "restore_host_prom_dir": "/var/lib/prometheus/node-exporter",
        **over,
    }
    src = (_BACKUPS / "templates" / name).read_text(encoding="utf-8")
    return _env().from_string(src).render(**values)


def _tasks(name: str) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = yaml.safe_load(
        (_BACKUPS / "tasks" / name).read_text(encoding="utf-8")
    )
    return tasks


# ── dark by default; the database host is refused (gr8888552) ──


def test_everything_new_is_dark_by_default() -> None:
    d = _defaults()
    assert d["restore_host_enabled"] is False
    assert d["restore_baseline_enabled"] is False
    assert d["restore_test_db_node_enabled"] is False
    assert d["restore_host_oncalendar"] == ""
    # host-specific paths come from the overlay only
    assert d["restore_host_archive_dir"] == "" and d["restore_host_scratch_root"] == ""
    assert d["restore_host_refuse_hostnames"] == []
    timer = next(
        t for t in _tasks("restore_host.yml") if "ansible.builtin.systemd" in t
    )["ansible.builtin.systemd"]
    assert timer["enabled"] == "{{ restore_host_enabled | bool }}"
    assert "'started' if restore_host_enabled | bool else 'stopped'" in timer["state"]
    baseline = next(
        t
        for t in _tasks("main.yml")
        if t["name"].startswith("Schedule the restore-test baseline")
    )["ansible.builtin.cron"]
    assert (
        baseline["state"]
        == "{{ 'present' if restore_baseline_enabled | bool else 'absent' }}"
    )


def test_dump_defaults_are_the_live_0100_slot() -> None:
    d = _defaults()
    assert (d["pg_backup_cron_hour"], d["pg_backup_cron_minute"]) == ("1", "0")
    assert (d["backup_window_start_utc"], d["backup_window_end_utc"]) == (
        "00:30",
        "04:30",
    )


def _baseline_slot(d: dict[str, Any], **over: object) -> tuple[str, str]:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    values = {**d, **over}
    hour, minute = (
        env.from_string(d[f"restore_baseline_cron_{k}"]).render(**values)
        for k in ("hour", "minute")
    )
    return hour, minute


@pytest.mark.parametrize(
    ("hour", "minute", "delay", "want"),
    [
        (None, None, None, ("1", "5")),  # the defaults: dump 01:00, +5 min
        ("2", "57", None, ("3", "2")),  # carries into the next hour
        ("1", "0", 0, ("1", "0")),
    ],
)
def test_baseline_slot_derives_from_the_dumps_start_not_the_window_end(
    hour: str | None, minute: str | None, delay: int | None, want: tuple[str, str]
) -> None:
    # gr8888390: the baseline is taken just past the dump's snapshot; at the
    # window's end it carried three hours of drift against a 2 % tolerance.
    d = _defaults()
    assert d["restore_baseline_delay_minutes"] == 5
    for key in ("hour", "minute"):
        src = d[f"restore_baseline_cron_{key}"]
        assert "pg_backup_cron_hour" in src and "pg_backup_cron_minute" in src
        assert "backup_window_end_utc" not in src
    over: dict[str, object] = {}
    if hour is not None:
        over |= {"pg_backup_cron_hour": hour, "pg_backup_cron_minute": minute}
    if delay is not None:
        over["restore_baseline_delay_minutes"] = delay
    assert _baseline_slot(d, **over) == want
    # moving the window's end does not move the baseline
    assert _baseline_slot(d, **over, backup_window_end_utc="09:45") == want


def test_old_weekly_restore_test_is_removed_and_enabling_it_fails_the_play() -> None:
    tasks = _tasks("main.yml")
    names = [t["name"] for t in tasks]
    refuse = tasks[names.index("Refuse the weekly restore test on the database host")]
    assert "ansible.builtin.fail" in refuse
    assert refuse["when"] == "restore_test_db_node_enabled | default(false) | bool"
    keep_off = tasks[names.index("Keep the weekly restore test off the database host")]
    assert keep_off["ansible.builtin.cron"]["name"] == "weekly restore test"
    assert keep_off["ansible.builtin.cron"]["state"] == "absent"
    # no task schedules restore_test.sh any more
    for t in tasks:
        cron = t.get("ansible.builtin.cron") or {}
        assert "restore_test.sh" not in str(cron.get("job", "")), t["name"]


def test_restore_host_play_targets_its_own_group_with_the_role_tasks() -> None:
    plays = yaml.safe_load(
        (_DEPLOY / "playbooks" / "11-backups.yml").read_text(encoding="utf-8")
    )
    play = next(p for p in plays if p["hosts"] == "restore_test_hosts")
    inc = play["tasks"][0]["ansible.builtin.include_role"]
    assert inc == {"name": "backups", "tasks_from": "restore_host"}
    assert next(p for p in plays if p["name"] == "Configure backups")["hosts"] == "data"


def test_restore_host_tasks_fail_on_a_database_host_before_installing() -> None:
    tasks = _tasks("restore_host.yml")
    first = tasks[0]["ansible.builtin.assert"]
    assert "inventory_hostname not in (groups['data'] | default([]))" in first["that"]
    assert (
        "inventory_hostname not in (restore_host_refuse_hostnames | default([]))"
        in first["that"]
    )
    names = [t["name"] for t in tasks]
    probe = names.index("Probe for a Postgres server on the restore host")
    guard = names.index("The restore host does not run a Postgres server")
    install = names.index("Install the restore test script")
    assert 0 < probe < guard < install
    # an assert fails the play; nothing here is a `when:` skip
    for t in tasks[: guard + 1]:
        assert "when" not in t, t["name"]
        assert "ignore_errors" not in t, t["name"]


@_POSIX
def test_restore_host_probe_reports_sockets_and_listeners(tmp_path: Path) -> None:
    probe = next(
        t
        for t in _tasks("restore_host.yml")
        if t["name"].startswith("Probe for a Postgres")
    )["ansible.builtin.shell"]
    sockdir = Path(tempfile.mkdtemp(prefix="rt", dir="/tmp"))
    try:
        rendered = (
            _env().from_string(probe).render(restore_host_pg_socket_dirs=[str(sockdir)])
        )
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for name, body in {
            "ss": 'printf "%s" "$TEST_SS"',
            "hostname": "echo dbhost",
        }.items():
            (bindir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (bindir / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "TEST_SS": ""}

        def run(**extra: str) -> list[str]:
            r = subprocess.run(
                [_BASH, "-c", rendered],
                env={**env, **extra},
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            return r.stdout.splitlines()

        assert run() == ["dbhost"]
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sockdir / ".s.PGSQL.5432"))
        try:
            assert run() == [f"socket {sockdir}/.s.PGSQL.5432", "dbhost"]
        finally:
            s.close()
            (sockdir / ".s.PGSQL.5432").unlink()
        lines = run(TEST_SS="LISTEN 0 244 0.0.0.0:5432 0.0.0.0:*\n")
        assert lines == ["listener 0.0.0.0:5432", "dbhost"]
    finally:
        shutil.rmtree(sockdir, ignore_errors=True)


def test_units_render_and_the_timer_skips_missed_runs() -> None:
    svc = _render("restore-host-test.service.j2")
    assert (
        "ExecStart=/bin/bash -c 'exec /usr/local/sbin/precis-restore-test.sh >> /var/lib/precis-restore-test/restore-test.log 2>&1'"
        in svc
    )
    assert "TimeoutStartSec=6h" in svc
    timer = _render(
        "restore-host-test.timer.j2", restore_host_oncalendar="Sat *-*-* 09:00:00 UTC"
    )
    assert "OnCalendar=Sat *-*-* 09:00:00 UTC" in timer
    assert "Persistent=false" in timer


def test_baseline_sql_is_plain_selects_with_every_line_kind() -> None:
    sql = _SQL.read_text(encoding="utf-8")
    code = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert not re.search(r"\b(SET|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER)\b", code)
    for kind in ("taken_at", "vector", "count", "table", "ledger"):
        assert f"'{kind}'" in code
    for table in (
        "public.refs",
        "public.chunks",
        "core.record",
        "core.state",
        "core.blob",
    ):
        assert f"FROM {table})" in code
    assert "n.nspname IN ('core', 'job', 'vault')" in code
    assert "FROM public._migrations" in code and "FROM core.migration" in code


# ── the restore-host script, end to end with every tool stubbed ──

_DOCKER = r"""
echo "docker $*" >> "$TEST_LOG"
case "$1" in
    info) exit "${TEST_DOCKER_RC:-0}" ;;
    image) exit "${TEST_IMAGE_RC:-0}" ;;
    ps) [ -n "$TEST_STALE_CID" ] && echo "$TEST_STALE_CID"; exit 0 ;;
    rm) exit 0 ;;
    logs)
        echo "PostgreSQL init process complete; ready for start up."
        # a real server log goes on long past that line: a reader that stops
        # early (grep -q) SIGPIPEs this writer
        [ -z "$TEST_LONG_LOG" ] || yes "LOG:  checkpoint complete" | head -n 200000
        exit 0 ;;
    inspect) echo true; exit 0 ;;
    run)
        for a; do
            case "$a" in
                --rm) helper=1 ;;
                *:/scratch) scratch="${a%:/scratch}" ;;
                *:/dump:ro) printf '%s' "${a%:/dump:ro}" > "$TEST_DUMP_MOUNT" ;;
            esac
        done
        if [ -n "$helper" ]; then rm -rf "$scratch/pgdata"; exit 0; fi
        echo "password-env-length ${#POSTGRES_PASSWORD}" >> "$TEST_LOG"
        echo cid
        exit 0 ;;
    exec)
        shift
        args="$*"
        case "$args" in
            *pg_isready*) exit 0 ;;
            *"pg_restore -l"*)
                # like pg_restore: /dump must BE the directory-format archive
                if [ ! -f "$(cat "$TEST_DUMP_MOUNT")/toc.dat" ]; then
                    echo 'pg_restore: error: directory "/dump" does not appear to be a valid archive ("toc.dat" does not exist)' >&2
                    exit 1
                fi
                cat "$TEST_TOC"; exit 0 ;;
            *pg_restore*)
                echo "pg_restore: creating TABLE public.refs"
                if [ -n "$TEST_SLOW" ]; then touch "$TEST_SLOW"; sleep 3; fi
                [ -z "$TEST_ERRLINE" ] || echo "$TEST_ERRLINE"
                exit "${TEST_RESTORE_RC:-0}" ;;
            *psql*" -c "*)
                case "$args" in
                    *"ANALYZE public"*) exit 0 ;;
                    *pg_index*) echo "${TEST_INVALID:-0}"; exit 0 ;;
                    *chunk_embeddings*)
                        echo "Limit"
                        echo "  ->  Index Scan using chunk_embeddings_vec_hnsw_idx on chunk_embeddings"
                        echo "Execution Time: 20.700 ms"
                        exit 0 ;;
                esac ;;
            *psql*)
                in=$(cat)
                case "$in" in
                    *taken_at*) cat "$TEST_RESTORED" ;;
                    *embedding_memory*)
                        echo BEGIN; echo SET; echo Limit
                        echo "  ->  Index Scan using embedding_hnsw_395310d6 on embedding_memory"
                        echo COMMIT ;;
                esac
                exit 0 ;;
        esac ;;
esac
exit 0
"""

_STUBS = {
    "docker": _DOCKER,
    "zstd": 'echo "zstd $*" >> "$TEST_LOG"; cat',
    # the fake archive body is "dump <dirname>"
    "tar": r"""read -r kind name
for a; do case "$prev" in -C) dest="$a" ;; esac; prev="$a"; done
echo "tar $*" >> "$TEST_LOG"
mkdir -p "$dest/$name"
chmod 700 "$dest/$name"
[ "$kind" = notoc ] || printf "toc\n" > "$dest/$name/toc.dat"
""",
    "df": r"""printf "Filesystem 1024-blocks Used Available Capacity Mounted\n"
printf "fake %s 0 %s 0%% /\n" "$TEST_AVAIL_KB" "$TEST_AVAIL_KB"
""",
    "hostname": 'echo "$TEST_HOSTNAME"',
    "ss": 'printf "%s" "$TEST_SS"',
    "flock": "exit 0",
}

_TOC = (
    "215; 1259 16396 TABLE public chunks postgres\n"
    "4101; 1259 99001 INDEX public chunk_embeddings_vec_hnsw_idx postgres\n"
    "4102; 1259 99002 INDEX public chunk_embeddings_vec_hnsw_anki_idx postgres\n"
)


def _today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


def _facts(
    *,
    taken_at: str,
    counts: dict[str, int],
    tables: list[str],
    ledgers: list[tuple[str, str, str, str]],
    vector: str = "0.8.7",
) -> str:
    lines = [f"taken_at\t{taken_at}", f"vector\t{vector}"]
    lines += [f"count\t{t}\t{n}" for t, n in counts.items()]
    lines += [f"table\t{t}" for t in tables]
    lines += [f"ledger\t{a}\t{b}\t{c}\t{d}" for a, b, c, d in ledgers]
    return "\n".join(lines) + "\n"


_COUNTS = {"public.refs": 846869, "core.record": 7226516, "core.blob": 71669}
_TABLES = ["core.record", "core.state", "job.job", "vault.events"]
_LEDGERS = [
    ("public._migrations", "precis", "0386_x", "2026-12-06T20:25:51Z"),
    ("core.migration", "core", "25", "2026-12-07T09:26:50Z"),
]


def _run(
    tmp_path: Path,
    *args: str,
    avail_gb: int = 500,
    baseline: str | None = None,
    restored: str | None = None,
    write_baseline: bool = True,
    hostname: str = "restorehost",
    ss: str = "",
    socket_dirs: list[str] | None = None,
    toc: str = _TOC,
    env_over: dict[str, str] | None = None,
    stale: bool = False,
    signal_after_start: bool = False,
    seed_results: int = 0,
    **over: object,
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """Run the rendered script; return (result, stub log, state dir)."""
    today = _today()
    dump = f"precis_prod_{today:%Y%m%d}_010001"
    nas = tmp_path / "nas"
    nas.mkdir()
    archive = nas / f"precis_prod_{today:%Y-%m-%d}.tar.zst"
    archive.write_text(f"dump {dump}\n", encoding="utf-8")
    # an older archive must lose to the newest by name
    (nas / "precis_prod_2001-01-01.tar.zst").write_text("dump old\n", encoding="utf-8")
    if baseline is None:
        baseline = _facts(
            taken_at=f"{today:%Y-%m-%d}T04:00:00Z",
            counts=_COUNTS,
            tables=_TABLES,
            ledgers=_LEDGERS,
        )
    if write_baseline:
        (nas / f"precis_prod_{today:%Y-%m-%d}.baseline.tsv").write_text(
            baseline, encoding="utf-8"
        )
    if restored is None:
        restored = _facts(
            taken_at="2099-01-01T00:00:00Z",
            counts={k: v - 1 for k, v in _COUNTS.items()},
            tables=_TABLES,
            ledgers=_LEDGERS,
        )
    (tmp_path / "restored.tsv").write_text(restored, encoding="utf-8")
    (tmp_path / "toc").write_text(toc, encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    if stale:
        (scratch / "precis-restore-test.ABC123" / "pgdata").mkdir(parents=True)
    state = tmp_path / "state"
    prom = tmp_path / "prom"
    prom.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in _STUBS.items():
        (bindir / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (bindir / name).chmod(0o755)
    script = tmp_path / "restore-test.sh"
    script.write_text(
        _render(
            "restore_host_test.sh.j2",
            restore_host_archive_dir=str(nas),
            restore_host_scratch_root=str(scratch) + "/",
            restore_host_state_dir=str(state),
            restore_host_prom_dir=str(prom),
            restore_host_refuse_hostnames=["dbhost"],
            restore_host_pg_socket_dirs=socket_dirs or [str(tmp_path / "nosock")],
            **over,
        ),
        encoding="utf-8",
    )
    log = tmp_path / "calls.log"
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.defpath}",
        "TEST_LOG": str(log),
        "TEST_AVAIL_KB": str(avail_gb * _GB),
        "TEST_HOSTNAME": hostname,
        "TEST_SS": ss,
        "TEST_TOC": str(tmp_path / "toc"),
        "TEST_RESTORED": str(tmp_path / "restored.tsv"),
        "TEST_DUMP_MOUNT": str(tmp_path / "dump-mount"),
        "TEST_STALE_CID": "deadbeef" if stale else "",
        **(env_over or {}),
    }
    # the role installs the SQL into the state dir
    state.mkdir()
    shutil.copy(_SQL, state / "restore_baseline.sql")
    if seed_results:
        (state / "results").mkdir()
        for i in range(seed_results):
            for ext in ("tsv", "pg_restore.log"):
                (state / "results" / f"2001010{i}T000000Z.{ext}").write_text(
                    "x", encoding="utf-8"
                )
    if signal_after_start:
        marker = tmp_path / "restore-started"
        env["TEST_SLOW"] = str(marker)
        proc = subprocess.Popen(
            [_BASH, str(script), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
        result = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    else:
        result = subprocess.run(
            [_BASH, str(script), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    return result, calls, state


def _result(state: Path) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    facts: dict[str, str] = {}
    checks: dict[str, tuple[str, str]] = {}
    for line in (state / "last-result.tsv").read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if parts[0] == "check":
            checks[parts[1]] = (parts[2], parts[3])
        else:
            facts[parts[0]] = parts[1]
    return facts, checks


def _prom(tmp_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (
        (tmp_path / "prom" / "precis_restore_test.prom")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        if line and not line.startswith("#"):
            k, v = line.rsplit(" ", 1)
            out[k] = v
    return out


def _torn_down(tmp_path: Path, calls: str) -> None:
    assert list((tmp_path / "scratch").iterdir()) == []
    assert "docker rm -f precis-restore-test-" in calls


def test_script_renders_and_parses() -> None:
    out = _render(
        "restore_host_test.sh.j2",
        restore_host_archive_dir="/a",
        restore_host_scratch_root="/s",
    )
    r = subprocess.run(
        [_BASH, "-n"], input=out, text=True, encoding="utf-8", capture_output=True
    )
    assert r.returncode == 0, r.stderr
    assert "{{.State.Running}}" in out  # the docker template survives Jinja
    assert "QUICK_SKIP=( chunk_embeddings_vec_hnsw_idx )" in out
    assert "MIN_FREE_GB=350\n" in out and "SHM_SIZE=48g\n" in out


@_POSIX
def test_quick_run_passes_restores_into_a_sealed_container_and_tears_down(
    tmp_path: Path,
) -> None:
    r, calls, state = _run(tmp_path, "--quick")
    assert r.returncode == 0, r.stdout + r.stderr
    facts, checks = _result(state)
    assert facts["verdict"] == "PASS" and facts["mode"] == "quick"
    assert facts["dump"] == f"precis_prod_{_today():%Y%m%d}_010001"
    assert facts["archive"] == f"precis_prod_{_today():%Y-%m-%d}.tar.zst"
    run_line = next(
        line for line in calls.splitlines() if line.startswith("docker run -d")
    )
    assert "--network none" in run_line and "--shm-size 48g" in run_line
    assert " -p " not in run_line and "--publish" not in run_line
    # the password goes by name only, never on the command line
    assert (
        "-e POSTGRES_PASSWORD -e" in run_line and "POSTGRES_PASSWORD=" not in run_line
    )
    assert "password-env-length 48" in calls
    assert "-c fsync=off" in run_line and "-c shared_buffers=8GB" in run_line
    restore = next(line for line in calls.splitlines() if "-d restore -j 8" in line)
    assert "-L /work/toc.list" in restore and "--no-owner --no-privileges" in restore
    assert "maintenance_work_mem=4GB" in restore
    for name in (
        "not_live_server",
        "docker",
        "free_space",
        "archive",
        "toc_filter",
        "pg_restore_exit",
        "pg_restore_errors",
        "vector_extversion",
        "baseline_after_dump",
        "count public.refs",
        "count core.record",
        "count core.blob",
        "tables",
        "ledger public._migrations precis",
        "ledger core.migration core",
        "invalid_indexes",
        "cosine_core_memory",
    ):
        assert checks[name][0] == "ok", (name, checks[name])
    assert checks["cosine_chunks"][0] == "skip"
    assert "embedding_hnsw_395310d6" in checks["cosine_core_memory"][1]
    _torn_down(tmp_path, calls)
    prom = _prom(tmp_path)
    assert prom["precis_restore_test_success"] == "1"
    assert prom["precis_restore_test_full_build"] == "0"
    assert prom["precis_restore_test_last_success_timestamp_seconds"] != "0"
    assert prom['precis_restore_test_scratch_free_bytes{when="before"}'] == str(
        500 * _GB * 1024
    )
    assert "free on" in r.stdout and "500 GB before, 500 GB after" in r.stdout


@_POSIX
def test_quick_filter_leaves_out_only_the_big_hnsw_index(tmp_path: Path) -> None:
    # The list file lives in the scratch dir, torn down with it: capture it
    # from the log line the script prints instead.
    r, _, _ = _run(tmp_path, "--quick")
    assert (
        "quick mode leaves out: 4101; 1259 99001 INDEX public chunk_embeddings_vec_hnsw_idx postgres"
        in r.stdout
    )
    assert (
        "anki_idx" not in r.stdout.split("quick mode leaves out:", 1)[1].splitlines()[0]
    )


@_POSIX
def test_full_run_builds_everything_and_proves_the_cosine_index(tmp_path: Path) -> None:
    r, calls, state = _run(tmp_path, "--full")
    assert r.returncode == 0, r.stdout + r.stderr
    _, checks = _result(state)
    assert checks["cosine_chunks"][0] == "ok"
    assert "Execution Time: 20.700 ms" in checks["cosine_chunks"][1]
    restore = next(line for line in calls.splitlines() if "-d restore -j 8" in line)
    assert "-L" not in restore
    assert _prom(tmp_path)["precis_restore_test_full_build"] == "1"


@_POSIX
@pytest.mark.parametrize(
    ("hostname", "ss", "reason"),
    [
        ("dbhost", "", "host name dbhost is a database host"),
        (
            "restorehost",
            "LISTEN 0 244 127.0.0.1:5432 0.0.0.0:*\n",
            "a listener on 5432/6432",
        ),
    ],
)
def test_refuses_the_live_server_before_touching_docker(
    tmp_path: Path, hostname: str, ss: str, reason: str
) -> None:
    r, calls, state = _run(tmp_path, "--quick", hostname=hostname, ss=ss)
    assert r.returncode == 1
    facts, checks = _result(state)
    assert facts["verdict"] == "FAIL"
    assert (
        checks["not_live_server"][0] == "fail"
        and reason in checks["not_live_server"][1]
    )
    assert "docker" not in calls and "zstd" not in calls
    assert _prom(tmp_path)["precis_restore_test_success"] == "0"


@_POSIX
def test_dump_mount_is_the_directory_holding_toc_dat(tmp_path: Path) -> None:
    # tar unpacks precis_prod_<ts>/ UNDER scratch/dump; /dump must be that
    # inner dir, or pg_restore finds no toc.dat (Gemini fix round 1).
    r, calls, state = _run(tmp_path, "--quick")
    assert r.returncode == 0, r.stdout + r.stderr
    mount = (tmp_path / "dump-mount").read_text(encoding="utf-8")
    assert mount.endswith(f"/dump/precis_prod_{_today():%Y%m%d}_010001")
    assert _result(state)[1]["pg_restore_exit"][0] == "ok"


@_POSIX
def test_readiness_survives_a_long_server_log_under_pipefail(tmp_path: Path) -> None:
    # `docker logs | grep -q` under pipefail SIGPIPEs the writer on a long
    # log and never reads as ready; the script must capture the log instead.
    r, _, state = _run(
        tmp_path,
        "--quick",
        restore_host_ready_timeout_s=4,
        env_over={"TEST_LONG_LOG": "1"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "container" not in _result(state)[1]


def test_live_server_probe_runs_in_check_mode_too() -> None:
    # the mandatory --check --diff pass must not skip the guard's input
    for t in _tasks("restore_host.yml"):
        if "ansible.builtin.shell" in t or "ansible.builtin.command" in t:
            assert t.get("check_mode") is False, t["name"]


@_POSIX
def test_refuses_when_a_postgres_socket_exists(tmp_path: Path) -> None:
    sockdir = Path(tempfile.mkdtemp(prefix="rt", dir="/tmp"))
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sockdir / ".s.PGSQL.5432"))
    try:
        r, calls, state = _run(tmp_path, "--quick", socket_dirs=[str(sockdir)])
    finally:
        s.close()
        shutil.rmtree(sockdir, ignore_errors=True)
    assert r.returncode == 1
    _, checks = _result(state)
    assert "Postgres socket" in checks["not_live_server"][1]
    assert "docker" not in calls


@_POSIX
def test_too_little_space_stages_nothing(tmp_path: Path) -> None:
    r, calls, state = _run(tmp_path, "--quick", avail_gb=349)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["free_space"] == (
        "fail",
        f"349 GB free on {tmp_path}/scratch < 350 GB",
    )
    assert "zstd" not in calls and "docker run -d" not in calls


@_POSIX
def test_missing_image_fails_without_pulling(tmp_path: Path) -> None:
    r, calls, state = _run(tmp_path, "--quick", env_over={"TEST_IMAGE_RC": "1"})
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["image"][0] == "fail" and "cannot pull" in checks["image"][1]
    assert "docker pull" not in calls and "docker run" not in calls


@_POSIX
def test_failed_restore_still_tears_down_and_alerts(tmp_path: Path) -> None:
    r, calls, state = _run(
        tmp_path,
        "--quick",
        env_over={
            "TEST_RESTORE_RC": "1",
            "TEST_ERRLINE": "pg_restore: error: could not resize shared memory segment",
        },
    )
    assert r.returncode == 1
    facts, checks = _result(state)
    assert facts["verdict"] == "FAIL"
    assert checks["pg_restore_exit"][0] == "fail"
    assert checks["pg_restore_errors"] == ("fail", checks["pg_restore_errors"][1])
    assert checks["pg_restore_errors"][1].startswith("1 'pg_restore: error' lines")
    _torn_down(tmp_path, calls)
    prom = _prom(tmp_path)
    assert prom["precis_restore_test_success"] == "0"
    assert prom["precis_restore_test_last_success_timestamp_seconds"] == "0"
    assert prom["precis_restore_test_checks_failed"] == "2"


@_POSIX
def test_sigterm_mid_restore_tears_down_and_records_the_failure(tmp_path: Path) -> None:
    r, calls, state = _run(tmp_path, "--quick", signal_after_start=True)
    assert r.returncode == 1
    facts, checks = _result(state)
    assert facts["verdict"] == "FAIL"
    assert checks["run"] == ("fail", "stopped with exit 143 during: restore")
    _torn_down(tmp_path, calls)


@_POSIX
def test_counts_above_production_or_far_below_fail(tmp_path: Path) -> None:
    restored = _facts(
        taken_at="x",
        counts={"public.refs": 846870, "core.record": 7000000, "core.blob": 71669},
        tables=_TABLES,
        ledgers=_LEDGERS,
    )
    r, _, state = _run(tmp_path, "--quick", restored=restored)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["count public.refs"] == ("fail", "restore 846870 > production 846869")
    assert (
        checks["count core.record"][0] == "fail"
        and "(> 2.0%)" in checks["count core.record"][1]
    )
    assert checks["count core.blob"][0] == "ok"


@_POSIX
def test_missing_table_and_old_ledger_fail(tmp_path: Path) -> None:
    restored = _facts(
        taken_at="x",
        counts=_COUNTS,
        tables=[t for t in _TABLES if t != "vault.events"],
        ledgers=[_LEDGERS[0], ("core.migration", "core", "24", "2026-12-01T00:00:00Z")],
    )
    r, _, state = _run(tmp_path, "--quick", restored=restored)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["tables"] == ("fail", "missing from the restore: vault.events")
    assert checks["ledger core.migration core"][0] == "fail"


@_POSIX
def test_a_migration_applied_after_the_dump_is_expected(tmp_path: Path) -> None:
    today = _today()
    late = f"{today:%Y-%m-%d}T03:00:00Z"  # after the 01:00:01 dump start
    baseline = _facts(
        taken_at=f"{today:%Y-%m-%d}T04:00:00Z",
        counts=_COUNTS,
        tables=[*_TABLES, "core.new_table"],
        ledgers=[*_LEDGERS, ("core.migration", "precis_content", "5", late)],
    )
    restored = _facts(
        taken_at="x",
        counts=_COUNTS,
        tables=_TABLES,
        ledgers=[
            *_LEDGERS,
            ("core.migration", "precis_content", "4", "2026-12-07T07:51:36Z"),
        ],
    )
    r, _, state = _run(tmp_path, "--quick", baseline=baseline, restored=restored)
    assert r.returncode == 0, r.stdout + r.stderr
    _, checks = _result(state)
    assert checks["ledger core.migration precis_content"][0] == "ok"
    assert "after the dump" in checks["ledger core.migration precis_content"][1]
    assert checks["tables"][0] == "ok" and "core.new_table" in checks["tables"][1]


@_POSIX
def test_baseline_taken_before_the_dump_fails(tmp_path: Path) -> None:
    baseline = _facts(
        taken_at=f"{_today():%Y-%m-%d}T00:30:00Z",
        counts=_COUNTS,
        tables=_TABLES,
        ledgers=_LEDGERS,
    )
    r, _, state = _run(tmp_path, "--quick", baseline=baseline)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["baseline_after_dump"][0] == "fail"


@_POSIX
def test_missing_baseline_fails_but_still_proves_the_restore(tmp_path: Path) -> None:
    r, calls, state = _run(tmp_path, "--quick", write_baseline=False)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["baseline"][0] == "fail"
    assert checks["pg_restore_exit"][0] == "ok"
    assert "count public.refs" not in checks
    _torn_down(tmp_path, calls)


@_POSIX
def test_old_vector_extension_fails(tmp_path: Path) -> None:
    restored = _facts(
        taken_at="x", counts=_COUNTS, tables=_TABLES, ledgers=_LEDGERS, vector="0.8.0"
    )
    r, _, state = _run(tmp_path, "--quick", restored=restored)
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["vector_extversion"] == (
        "fail",
        "restored vector 0.8.0 < pinned minimum 0.8.7",
    )


@_POSIX
def test_invalid_index_fails(tmp_path: Path) -> None:
    r, _, state = _run(tmp_path, "--quick", env_over={"TEST_INVALID": "2"})
    assert r.returncode == 1
    assert _result(state)[1]["invalid_indexes"] == ("fail", "2")


@_POSIX
def test_quick_mode_refuses_when_the_named_index_is_not_in_the_toc(
    tmp_path: Path,
) -> None:
    r, calls, state = _run(
        tmp_path, "--quick", toc="215; 1259 16396 TABLE public chunks postgres\n"
    )
    assert r.returncode == 1
    _, checks = _result(state)
    assert checks["toc_filter"][0] == "fail"
    assert "-d restore -j" not in calls
    _torn_down(tmp_path, calls)


@_POSIX
def test_stale_leftovers_of_a_killed_run_are_removed_first(tmp_path: Path) -> None:
    r, calls, _ = _run(tmp_path, "--quick", stale=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "docker rm -f deadbeef" in calls
    assert "removing stale scratch dir" in r.stdout
    assert list((tmp_path / "scratch").iterdir()) == []


@_POSIX
def test_remove_scratch_refuses_paths_outside_its_prefix(tmp_path: Path) -> None:
    out = _render(
        "restore_host_test.sh.j2",
        restore_host_archive_dir="/a",
        restore_host_scratch_root=str(tmp_path / "scratch"),
    )
    fn = out[out.index("remove_scratch() {") : out.index("\nteardown() {")]
    victim = tmp_path / "scratch" / "other"
    victim.mkdir(parents=True)
    script = (
        f"SCRATCH_ROOT={shlex.quote(str(tmp_path / 'scratch'))}\n"
        "SCRATCH_PREFIX=precis-restore-test.\n"
        'log() { echo "$*"; }\n'
        f"{fn}\n"
        f"remove_scratch {shlex.quote(str(victim))}\n"
    )
    r = subprocess.run(
        [_BASH, "-c", script], capture_output=True, text=True, encoding="utf-8"
    )
    assert r.returncode == 1 and "REFUSING" in r.stderr
    assert victim.exists()


@_POSIX
def test_results_are_pruned_to_the_configured_count(tmp_path: Path) -> None:
    r, _, state = _run(tmp_path, "--quick", seed_results=5, restore_host_keep_results=2)
    assert r.returncode == 0, r.stdout + r.stderr
    kept = sorted(p.name for p in (state / "results").iterdir())
    # this run plus the newest seeded one; the seeded logs go with their tsv
    assert len([k for k in kept if k.endswith(".tsv")]) == 2
    assert "20010104T000000Z.tsv" in kept and "20010104T000000Z.pg_restore.log" in kept
    assert "20010103T000000Z.pg_restore.log" not in kept


# ── the DB-node baseline ──


@_POSIX
@pytest.mark.parametrize("complete", [True, False])
def test_baseline_script_writes_beside_todays_archive(
    tmp_path: Path, complete: bool
) -> None:
    nas = tmp_path / "nas" / "backups" / "postgres"
    nas.mkdir(parents=True)
    scripts = tmp_path / "local" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(_SQL, scripts / "restore_baseline.sql")
    body = _facts(taken_at="t", counts=_COUNTS, tables=_TABLES, ledgers=_LEDGERS)
    if not complete:
        body = "\n".join(
            line for line in body.splitlines() if not line.startswith("ledger")
        )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "psql").write_text(
        f'#!/bin/sh\necho "psql $*" >> {shlex.quote(str(tmp_path / "log"))}\n'
        f"cat > /dev/null\nprintf '%s' {shlex.quote(body)}\n",
        encoding="utf-8",
    )
    (bindir / "logger").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for p in bindir.iterdir():
        p.chmod(0o755)
    script = tmp_path / "restore_baseline.sh"
    script.write_text(
        _render(
            "restore_baseline.sh.j2",
            nas_root=str(tmp_path / "nas"),
            host_local_root=str(tmp_path / "local"),
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        [_BASH, str(script)],
        env={**os.environ, "PATH": f"{bindir}{os.pathsep}{os.defpath}"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    out = nas / f"precis_prod_{_today():%Y-%m-%d}.baseline.tsv"
    assert "-X -At -v ON_ERROR_STOP=1 -U postgres -d precis_prod" in (
        tmp_path / "log"
    ).read_text(encoding="utf-8")
    if complete:
        assert r.returncode == 0, r.stderr
        assert out.read_text(encoding="utf-8") == body
    else:
        assert r.returncode == 1 and "no 'ledger' line" in r.stderr
        assert not out.exists()
    assert list(nas.glob("*.partial.*")) == []


# ── monitoring and node_exporter ──


def _alert_rules(**over: object) -> dict[str, dict[str, Any]]:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["bool"] = bool
    src = (_ROLES / "monitoring" / "templates" / "alert_rules.yml.j2").read_text(
        encoding="utf-8"
    )
    values: dict[str, Any] = {
        "group_names": [],
        "ansible_host": "203.0.113.11",
        "monitoring_db_exporters": False,
        "monitoring_nas_hostkey": False,
        "groups": {"restore_test_hosts": ["r1"]},
        "hostvars": {"r1": {"ansible_host": "203.0.113.20"}},
        **over,
    }
    doc = yaml.safe_load(env.from_string(src).render(**values))
    return {r["alert"]: r for g in doc["groups"] for r in g["rules"]}


def test_restore_test_alerts_only_when_enabled() -> None:
    assert "RestoreTestFailed" not in _alert_rules()
    rules = _alert_rules(monitoring_restore_test=True)
    assert rules["RestoreTestFailed"]["expr"] == "precis_restore_test_success == 0"
    assert (
        rules["RestoreTestOld"]["expr"]
        == "time() - precis_restore_test_last_success_timestamp_seconds > 777600"
    )
    assert rules["RestoreTestMetricAbsent"]["expr"] == (
        'up{job="node", instance=~"203[.]0[.]113[.]20:9100"} == 1 '
        "unless on(instance) precis_restore_test_last_success_timestamp_seconds"
    )
    defaults = yaml.safe_load(
        (_ROLES / "monitoring" / "defaults" / "main.yml").read_text(encoding="utf-8")
    )
    assert defaults["monitoring_restore_test"] is False


def test_node_exporter_reads_the_textfile_dir_on_a_restore_host() -> None:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    src = (
        _ROLES / "node_exporter" / "templates" / "prometheus-node-exporter.default.j2"
    ).read_text(encoding="utf-8")
    common = {
        "node_exporter_extra_args": [],
        "node_exporter_fs_mount_exclude": "x",
        "node_exporter_textfile_dir": "/var/lib/prometheus/node-exporter",
    }
    on = env.from_string(src).render(
        **common, group_names=["linux", "restore_test_hosts"]
    )
    assert "--collector.textfile.directory=/var/lib/prometheus/node-exporter" in on
    off = env.from_string(src).render(**common, group_names=["linux"])
    assert "--collector.textfile.directory" not in off
