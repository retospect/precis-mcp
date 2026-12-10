"""Render-level pins for the backups role's fileserver-move knobs.

Defaults must reproduce today's behaviour (flags off / today's source path);
each new flag has an on-state asserted too. Also pins the nfs_client macOS
stale-fstab cleanup task and that logrotate stays on shared_mount.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

_ROLES = Path(__file__).resolve().parent.parent / "deploy" / "roles"
_DEPLOY = _ROLES.parent
_VARS: dict[str, object] = {
    "ansible_managed": "managed",
    "shared_mount": "/mnt/cluster",
    "nas_root": "/nas",
    "os_family": "linux",
    "pg_user": "postgres",
}


def _render(name: str, **extra: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["bool"] = bool
    env.filters["quote"] = shlex.quote
    src = (_ROLES / "backups" / "templates" / name).read_text(encoding="utf-8")
    return env.from_string(src).render(**{**_VARS, **extra})


def test_pg_backup_flag_off_keeps_local_dump() -> None:
    out = _render("pg_backup.sh.j2", pg_backup_local_keep_verified_only=False)
    assert "removed local dump" not in out
    assert "Keeping local dump" in out
    assert 'LOCAL_BACKUP_DIR="/mnt/cluster/backups/postgres"' in out


def test_pg_backup_verified_only_deletes_after_zstd_test() -> None:
    out = _render("pg_backup.sh.j2", pg_backup_local_keep_verified_only=True)
    assert 'if zstd -tq < "${NAS_ARCHIVE}"; then' in out
    assert 'rm -rf "${LOCAL_DUMP_DIR}"' in out
    assert "Keeping local dump" not in out
    # existing safeguards untouched
    assert "trap on_exit EXIT" in out and "MIN_FREE_GB" in out


_FLAG = "pg_backup_local_keep_verified_only"


def test_keep_verified_only_is_on_by_default_in_role_and_templates() -> None:
    # gr750240: Reto, "we just want them on the nas". The role default is what
    # deploys; the templates carry the same default so a bare render agrees.
    defaults = (_ROLES / "backups" / "defaults" / "main.yml").read_text(
        encoding="utf-8"
    )
    assert re.search(rf"^{_FLAG}: true$", defaults, re.M)
    for name in ("pg_backup.sh.j2", "restore_test.sh.j2"):
        src = (_ROLES / "backups" / "templates" / name).read_text(encoding="utf-8")
        assert f"{_FLAG} | default(true) | bool" in src, name
        assert "default(false)" not in src, name
    assert "removed local dump" in _render("pg_backup.sh.j2")
    assert "tar.zst" in _render("restore_test.sh.j2")


def test_pg_backup_zstd_never_opens_nas_paths() -> None:
    # gr496659: TCC denies Homebrew zstd on the network volume; the shell
    # (Full Disk Access) must do every NAS open via redirection.
    out = _render("pg_backup.sh.j2")
    assert '| zstd -T0 -q > "${NAS_TMP}"' in out
    assert 'zstd -tq < "${NAS_TMP}"' in out
    assert "--use-compress-program" not in out


def test_pg_backup_uses_host_local_root_when_set() -> None:
    out = _render("pg_backup.sh.j2", host_local_root="/var/local")
    assert 'LOCAL_BACKUP_DIR="/var/local/backups/postgres"' in out


def test_pg_backup_local_retention_is_a_role_variable_with_the_old_default() -> None:
    assert "LOCAL_RETENTION_DAYS=2\n" in _render("pg_backup.sh.j2")
    out = _render("pg_backup.sh.j2", pg_backup_local_retention_days=5)
    assert "LOCAL_RETENTION_DAYS=5\n" in out
    defaults = (_ROLES / "backups" / "defaults" / "main.yml").read_text(
        encoding="utf-8"
    )
    assert re.search(r"^pg_backup_local_retention_days: 2$", defaults, re.M)


_GB = 1024 * 1024  # KB per GB

# (name, size_gb, archived): archived is True (verified NAS archive for the
# dump's date), False (none) or "empty" (a zero-byte file under that name).
_Dump = tuple[str, int, bool | str]


def _run_pg_backup(
    tmp_path: Path,
    *,
    total_gb: int,
    dumps: list[_Dump],
    new_dump_gb: int = 1,
    reverse_mtimes: bool = False,
    df_frozen: bool = False,
    du_blank: tuple[str, ...] = (),
    zstd_fail: bool = False,
    psql_exit: int = 0,
    keep_verified_only: bool = False,
    nas_archives: dict[str, tuple[str, int]] | None = None,
    last_dump_kb: str | None = None,
    tar_fail: bool = False,
    zstd_test_fail_at: int = 0,
    pg_dump_exit: int = 0,
    prom_dir: Path | None = None,
    create_prom_dir: bool = True,
    broken_root: bool = False,
    psql_fail_at: int = 0,
    stderr_full: bool = False,
    mtime_step_s: int = 3600,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Run the rendered nightly script against a fake volume.

    ``dumps`` is oldest first by name; every dir has a ``toc.dat`` (a killed
    dump has one too). ``df`` reports the volume's total minus the sizes the
    fake dump dirs declare (``.size_kb``), so a deletion really frees space
    (``df_frozen`` pins it instead: a deletion frees nothing); ``du`` reads the
    same file (prints nothing for ``du_blank`` names; for a NAS archive it reads
    a ``<archive>.kb`` sidecar, else 1); ``pg_dump`` makes a dir. ``date``
    pins tonight to 2026-11-22 03:30:00Z. ``tar -c`` emits ``tar-of <dir>``
    (``tar_fail``: emits it, then exits 1, a mid-stream failure); ``zstd``
    passes data through, ``zstd_fail`` fails the compress step and
    ``zstd_test_fail_at=N`` fails the Nth ``zstd -t``. ``nas_archives`` maps a
    NAS file name to (content, size in KB); ``last_dump_kb`` is written to
    ``.last_dump_kb``. ``psql_exit`` is the stub psql's exit status (it logs
    ``psql <args>`` on one line). ``keep_verified_only`` renders the flag
    (default False here: the guard tests need local dumps to accumulate).
    ``prom_dir`` renders ``backup_prom_dir`` at that dir so the
    textfile drop lands in the tmp tree (``create_prom_dir=False`` leaves it
    unmade — the dir-existence warning path); ``psql_fail_at=N`` fails only
    the Nth psql call of the run; ``broken_root`` makes the local
    root a file, so the startup mkdir fails before anything else can run;
    ``stderr_full`` sends stderr to /dev/full, so every log line dies ENOSPC
    like the real full log volume — its writes must not abort reporting
    (gr814304 review).
    Returns the result, the backup dir and the stub-call log; the NAS dir is
    ``tmp_path / "nas" / "backups" / "postgres"``.
    """
    if sys.platform == "win32":
        pytest.skip("POSIX-only: runs the rendered bash backup script")
    local_root = tmp_path / "local"
    backup = local_root / "backups" / "postgres"
    if broken_root:
        local_root.write_text("x\n", encoding="utf-8")
    else:
        backup.mkdir(parents=True)
    if prom_dir is not None and create_prom_dir:
        prom_dir.mkdir(parents=True, exist_ok=True)
    nas = tmp_path / "nas" / "backups" / "postgres"
    nas.mkdir(parents=True)
    now = time.time()
    for i, (name, size_gb, archived) in enumerate(dumps):
        d = backup / name
        d.mkdir()
        (d / ".size_kb").write_text(f"{size_gb * _GB}\n", encoding="utf-8")
        (d / "toc.dat").write_text("toc\n", encoding="utf-8")
        if name in du_blank:
            (d / ".no_du").write_text("", encoding="utf-8")
        if archived:
            ymd = name.split("_")[2]
            tag = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
            body = "" if archived == "empty" else "archive\n"
            (nas / f"precis_prod_{tag}.tar.zst").write_text(body, encoding="utf-8")
        # all inside the 2-day age prune, so only the free-space guard acts;
        # reversed, the oldest name carries the newest mtime
        age_rank = i if reverse_mtimes else len(dumps) - i
        stamp = now - age_rank * mtime_step_s
        os.utime(d, (stamp, stamp))
    for name, (body, kb) in (nas_archives or {}).items():
        (nas / name).write_text(body, encoding="utf-8")
        (nas / f"{name}.kb").write_text(f"{kb}\n", encoding="utf-8")
    if last_dump_kb is not None:
        (backup / ".last_dump_kb").write_text(last_dump_kb, encoding="utf-8")

    log = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_date = shutil.which("date")
    assert real_date is not None
    commands = {
        "date": f"""case "$*" in
    "-u +%Y%m%d_%H%M%S") echo 20261122_033000 ;;
    "-u +%Y-%m-%d") echo 2026-11-22 ;;
    *) exec {shlex.quote(real_date)} "$@" ;;
esac""",
        "df": """if [ -n "$TEST_DF_FROZEN_KB" ]; then
    avail="$TEST_DF_FROZEN_KB"
else
    used=$(cat "$TEST_BACKUP"/precis_prod_*/.size_kb 2>/dev/null \\
      | awk '{s+=$1} END {print s+0}')
    avail=$((TEST_TOTAL_KB - used))
fi
printf "Filesystem 1024-blocks Used Available Capacity Mounted\\n"
printf "fake %s 0 %s 0%% /\\n" "$TEST_TOTAL_KB" "$avail\"""",
        "du": """for last; do :; done
if [ -f "$last/.no_du" ]; then
    exit 0
elif [ -f "$last/.size_kb" ]; then
    printf "%s\\t%s\\n" "$(cat "$last/.size_kb")" "$last"
elif [ -f "$last.kb" ]; then
    printf "%s\\t%s\\n" "$(cat "$last.kb")" "$last"
else
    printf "1\\t%s\\n" "$last"
fi""",
        "pg_dump": """for a; do case "$a" in --file=*) out="${a#--file=}";; esac; done
mkdir -p "$out"
printf "toc\\n" > "$out/toc.dat"
printf "%s\\n" "$TEST_NEW_KB" > "$out/.size_kb"
echo "pg_dump $out" >> "$TEST_LOG"
exit "$TEST_PG_DUMP_EXIT\"""",
        "logger": 'echo "logger $*" >> "$TEST_LOG"',
        "tar": """case "$1" in
    -cf) printf "tar-of %s\\n" "${@: -1}"; exit "${TEST_TAR_EXIT:-0}" ;;
    *) cat > /dev/null ;;
esac""",
        "zstd": """mode=c
for a; do case "$a" in -t*) mode=t ;; -d*) mode=d ;; esac; done
case "$mode" in
    c) cat; exit "${TEST_ZSTD_EXIT:-0}" ;;
    d) cat ;;
    t) cat > /dev/null
       n=$(( $(cat "$TEST_ZSTD_T_COUNT" 2>/dev/null || echo 0) + 1 ))
       echo "$n" > "$TEST_ZSTD_T_COUNT"
       echo "zstd -t $n" >> "$TEST_LOG"
       [ "$n" != "${TEST_ZSTD_T_FAIL_AT:-0}" ] ;;
esac""",
        "psql": """n=$(( $(cat "$TEST_PSQL_COUNT" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$TEST_PSQL_COUNT"
echo "psql $n $(printf '%s ' "$@" | tr '\\n' ' ')<<< $(tr '\\n' ' ')" >> "$TEST_LOG"
if [ "$n" = "${TEST_PSQL_FAIL_AT:-0}" ]; then exit 2; fi
exit "${TEST_PSQL_EXIT:-0}\"""",
    }
    for name, body in commands.items():
        command = bin_dir / name
        command.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        command.chmod(0o755)
    script = tmp_path / "pg_backup.sh"
    script.write_text(
        _render(
            "pg_backup.sh.j2",
            host_local_root=str(local_root),
            nas_root=str(tmp_path / "nas"),
            pg_backup_local_keep_verified_only=keep_verified_only,
            **({"backup_prom_dir": str(prom_dir)} if prom_dir is not None else {}),
        ),
        encoding="utf-8",
    )
    run_kw: dict[str, Any] = {
        "env": {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
            "TEST_BACKUP": str(backup),
            "TEST_TOTAL_KB": str(total_gb * _GB),
            "TEST_DF_FROZEN_KB": str(total_gb * _GB) if df_frozen else "",
            "TEST_NEW_KB": str(new_dump_gb * _GB),
            "TEST_LOG": str(log),
            "TEST_ZSTD_EXIT": "1" if zstd_fail else "0",
            "TEST_ZSTD_T_COUNT": str(tmp_path / "zstd_t.count"),
            "TEST_ZSTD_T_FAIL_AT": str(zstd_test_fail_at),
            "TEST_TAR_EXIT": "1" if tar_fail else "0",
            "TEST_PSQL_EXIT": str(psql_exit),
            "TEST_PSQL_COUNT": str(tmp_path / "psql.count"),
            "TEST_PSQL_FAIL_AT": str(psql_fail_at),
            "TEST_PG_DUMP_EXIT": str(pg_dump_exit),
        },
        "stdout": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "timeout": 30,
        "check": False,
    }
    if stderr_full:
        if not Path("/dev/full").exists():
            pytest.skip("/dev/full is the full-log-volume stub (Linux only)")
        with open("/dev/full", "wb") as sink:
            result = subprocess.run(["bash", str(script)], stderr=sink, **run_kw)
    else:
        result = subprocess.run(["bash", str(script)], stderr=subprocess.PIPE, **run_kw)
    return result, backup, log


def _survivors(backup: Path) -> list[str]:
    """The fixture dirs still there (they are dated 2001; tonight's is not)."""
    return sorted(p.name for p in backup.glob("precis_prod_2001*"))


def _dump_ran(log: Path) -> bool:
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return any(line.startswith("pg_dump ") for line in lines)


def _logged(log: Path) -> str:
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _tonights(backup: Path) -> list[str]:
    return sorted(p.name for p in backup.glob("precis_prod_*") if "_2001" not in p.name)


_D1, _D2, _D3, _D4 = (f"precis_prod_2001010{n}_033000" for n in (1, 2, 3, 4))


def test_pg_backup_guard_enough_room_deletes_nothing(tmp_path: Path) -> None:
    # 200 GB volume, 90 GB of dumps: 110 GB free >= 25 + 30 required.
    dumps: list[_Dump] = [(_D1, 30, True), (_D2, 30, True), (_D3, 30, True)]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=200, dumps=dumps)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "deleting oldest" not in result.stdout
    assert _survivors(backup) == [_D1, _D2, _D3]
    assert len(_tonights(backup)) == 1
    assert _dump_ran(log)


def test_pg_backup_guard_drops_only_the_oldest_archived_dump_that_makes_room(
    tmp_path: Path,
) -> None:
    # 125 GB volume, 100 GB of dumps (40 + 30 + 30): 25 GB free, 65 needed
    # (25 + the largest, 40). Dropping the oldest frees 40 -> exactly enough.
    dumps: list[_Dump] = [(_D1, 40, True), (_D2, 30, True), (_D3, 30, True)]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=125, dumps=dumps)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _survivors(backup) == [_D2, _D3]
    assert result.stdout.count("deleting oldest local dump") == 1
    assert f"dump {backup / _D1} (verified NAS archive " in result.stdout
    assert "precis_prod_2001-01-01.tar.zst" in result.stdout
    assert len(_tonights(backup)) == 1 and _dump_ran(log)


def test_pg_backup_guard_survives_a_list_larger_than_the_pipe_buffer(
    tmp_path: Path,
) -> None:
    # gr8888459: the guard picked the oldest/newest with `printf | head -n 1`;
    # head quits after a line, printf dies SIGPIPE (141) under pipefail once
    # the list does not fit the 64 KB pipe buffer. 800 archived dumps with the
    # long tmp path put the list well past it.
    base = datetime(2001, 1, 1, tzinfo=UTC)
    dumps: list[_Dump] = [
        (f"precis_prod_{(base + timedelta(minutes=30 * n)):%Y%m%d_%H%M%S}", 1, True)
        for n in range(800)
    ]
    # 825 GB total, 800 used: 25 free, 26 needed (floor + largest dump): the
    # guard has to drop exactly the oldest one.
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=825, dumps=dumps, mtime_step_s=2
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("deleting oldest local dump") == 1
    assert not (backup / dumps[0][0]).exists()
    assert (backup / dumps[1][0]).exists()
    assert _dump_ran(log)


def test_pg_backup_guard_skips_an_unarchived_oldest_and_takes_the_next(
    tmp_path: Path,
) -> None:
    # The oldest has no NAS archive: it may be the only copy. The next archived
    # one goes instead; the newest archived one is never a candidate.
    dumps: list[_Dump] = [
        (_D1, 30, False),
        (_D2, 30, True),
        (_D3, 30, True),
        (_D4, 30, True),
    ]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=150, dumps=dumps)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _survivors(backup) == [_D1, _D3, _D4]
    assert result.stdout.count("deleting oldest local dump") == 1
    assert _dump_ran(log)


def test_pg_backup_guard_never_deletes_the_newest_archived_dump(
    tmp_path: Path,
) -> None:
    # 60 GB volume: 20 (no archive) + 5 + 5 + 20 GB leaves 10; 45 needed. The
    # two small archived dumps go (-> 20 GB) and it is still short: the newest
    # archived dump and the unarchived one stay, the run skips.
    dumps: list[_Dump] = [
        (_D1, 20, False),
        (_D2, 5, True),
        (_D3, 5, True),
        (_D4, 20, True),
    ]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=60, dumps=dumps)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _survivors(backup) == [_D1, _D4]
    assert result.stdout.count("deleting oldest local dump") == 2
    assert "[ERROR] only 20GB free on backup volume (< 45GB required" in result.stdout
    assert "logger -t pg-backup ABORT: 20GB free < 45GB required" in _logged(log)
    assert not _dump_ran(log)


def test_pg_backup_guard_with_nothing_archived_deletes_nothing_and_skips(
    tmp_path: Path,
) -> None:
    # toc.dat is no proof (pg_dump writes it first); only a NAS archive is.
    dumps: list[_Dump] = [(_D1, 30, False), (_D2, 30, False), (_D3, 30, False)]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=100, dumps=dumps)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _survivors(backup) == [_D1, _D2, _D3]
    assert "deleting oldest" not in result.stdout
    assert "[ERROR] only 10GB free on backup volume (< 55GB required" in result.stdout
    assert not _dump_ran(log)


def test_pg_backup_guard_treats_an_empty_archive_as_no_archive(
    tmp_path: Path,
) -> None:
    dumps: list[_Dump] = [(_D1, 30, "empty"), (_D2, 30, True), (_D3, 30, True)]
    result, backup, _ = _run_pg_backup(tmp_path, total_gb=120, dumps=dumps)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _survivors(backup) == [_D1, _D3]


def test_pg_backup_guard_orders_by_name_not_mtime(tmp_path: Path) -> None:
    # The oldest name carries the NEWEST mtime (a touched or copied dump).
    dumps: list[_Dump] = [(_D1, 30, True), (_D2, 30, True), (_D3, 30, True)]
    result, backup, _ = _run_pg_backup(
        tmp_path, total_gb=120, dumps=dumps, reverse_mtimes=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _survivors(backup) == [_D2, _D3]


def test_pg_backup_guard_stops_when_a_deletion_frees_nothing(
    tmp_path: Path,
) -> None:
    # df reports the same free space whatever is deleted (APFS local snapshots
    # hold the blocks): one deletion, then stop and skip, not all but the newest.
    dumps: list[_Dump] = [(_D1, 30, True), (_D2, 30, True), (_D3, 30, True)]
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=30, dumps=dumps, df_frozen=True
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert _survivors(backup) == [_D2, _D3]
    assert result.stdout.count("deleting oldest local dump") == 1
    assert "freed no space" in result.stdout
    assert "SKIPPING dump" in result.stdout
    assert not _dump_ran(log)


def test_pg_backup_guard_skips_when_the_dump_size_cannot_be_read(
    tmp_path: Path,
) -> None:
    # du prints nothing: sizing would read 0 and wave the dump through.
    dumps: list[_Dump] = [(_D1, 30, True)]
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=500, dumps=dumps, du_blank=(_D1,)
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "could not read the size of the existing dumps" in result.stdout
    assert "logger -t pg-backup ABORT: could not read existing dump sizes" in _logged(
        log
    )
    assert _survivors(backup) == [_D1]
    assert not _dump_ran(log)


def test_pg_backup_guard_ignores_a_killed_dump_when_choosing_what_to_keep(
    tmp_path: Path,
) -> None:
    # A killed dump has toc.dat but no archive, and is the newest dir. It is
    # neither deletable nor the protected newest: the newest ARCHIVED dump is.
    # 133 GB volume, 130 GB used, 65 needed (25 + the 40 GB killed dir): both
    # older archived dumps go (-> 63 GB), the newest archived stays, run skips.
    killed = "precis_prod_20010105_033000"
    dumps: list[_Dump] = [
        (_D1, 30, True),
        (_D2, 30, True),
        (_D3, 30, True),
        (killed, 40, False),
    ]
    result, backup, log = _run_pg_backup(tmp_path, total_gb=133, dumps=dumps)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _survivors(backup) == [_D3, killed]
    assert not _dump_ran(log)


def test_pg_backup_guard_only_deletes_fixed_pattern_names(tmp_path: Path) -> None:
    # An archived-looking dir with a name outside precis_prod_YYYYMMDD_HHMMSS
    # is never a candidate, however old.
    odd = "precis_prod_2001-manual"
    dumps: list[_Dump] = [(odd, 30, True), (_D2, 30, True), (_D3, 30, True)]
    result, backup, _ = _run_pg_backup(tmp_path, total_gb=120, dumps=dumps)
    assert odd in _survivors(backup)
    assert _D2 not in _survivors(backup)


def test_pg_backup_guard_with_no_dumps_requires_only_the_floor(
    tmp_path: Path,
) -> None:
    result, _, _ = _run_pg_backup(tmp_path / "ok", total_gb=26, dumps=[])
    assert result.returncode == 0, result.stdout + result.stderr
    result, _, _ = _run_pg_backup(tmp_path / "short", total_gb=24, dumps=[])
    assert result.returncode == 1
    assert "(< 25GB required: 25GB + largest recent dump 0GB)" in result.stdout


def _psql_calls(log: Path) -> list[str]:
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [line for line in lines if line.startswith("psql ")]


def _success_calls(log: Path) -> list[str]:
    """The completed-run stamp (it carries the backup.last_run_at INSERT)."""
    return [c for c in _psql_calls(log) if "backup.last_run_at" in c]


def _failure_calls(log: Path) -> list[str]:
    """The EXIT trap's failure record (gr814304) — never the success stamp
    and never the completed run's standalone failure-key DELETE (which also
    names the keys but carries no -v failed_at=)."""
    return [c for c in _psql_calls(log) if "-v failed_at=" in c]


def _clear_calls(log: Path) -> list[str]:
    """The completed run's standalone failure-key DELETE (gr814304)."""
    return [c for c in _psql_calls(log) if "DELETE FROM app_state" in c]


def _prom_text(prom_dir: Path, leg: str) -> str:
    """The leg's node_exporter textfile drop ("" when never written)."""
    f = prom_dir / f"pg_backup_{leg}.prom"
    return f.read_text(encoding="utf-8") if f.exists() else ""


def test_pg_backup_success_stamps_the_in_db_backup_contract(tmp_path: Path) -> None:
    result, _, log = _run_pg_backup(tmp_path, total_gb=200, dumps=[], new_dump_gb=3)
    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = _success_calls(log)  # the stamp, exactly once
    # same flags and user as pg_backup_dir.sh's stamp
    assert "-U postgres -d precis_prod -q -v ON_ERROR_STOP=1" in call
    assert re.search(r"-v run_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", call)
    assert f"-v size_bytes={3 * _GB * 1024} " in call  # the stub dump, in bytes
    for key in ("backup.last_run_at", "backup.last_size_bytes", "backup.last_kind"):
        assert f"'{key}'" in call
    assert "'backup.last_kind', 'pg-dump-tar-zst'" in call
    assert "ON CONFLICT (key) DO UPDATE" in call
    assert "Stamped app_state backup.*" in result.stdout
    # the statement reaches psql on stdin, after the argv
    args, _, stdin = call.partition("<<< ")
    assert "INSERT INTO app_state" in stdin and "INSERT" not in args


def test_pg_backup_success_writes_the_last_success_time(tmp_path: Path) -> None:
    # gr8888390: PgBackupArchiveOld reads this; it lives in its own file so a
    # failed night's failure drop (which overwrites pg_backup_<leg>.prom)
    # cannot erase it, and only a verified archive writes it.
    prom = tmp_path / "prom"
    result, _, _ = _run_pg_backup(tmp_path, total_gb=200, dumps=[], prom_dir=prom)
    assert result.returncode == 0, result.stdout + result.stderr
    f = prom / "pg_backup_pg-dump-tar-zst_last_success.prom"
    assert re.fullmatch(
        r'precis_pg_backup_last_success_timestamp_seconds\{leg="pg-dump-tar-zst"\} \d{10}\n',
        f.read_text(encoding="utf-8"),
    )


def test_pg_backup_failed_night_writes_no_last_success_time(tmp_path: Path) -> None:
    prom = tmp_path / "prom"
    result, _, _ = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], pg_dump_exit=1, prom_dir=prom
    )
    assert result.returncode != 0
    assert not (prom / "pg_backup_pg-dump-tar-zst_last_success.prom").exists()


def test_pg_backup_success_clears_the_failure_record(tmp_path: Path) -> None:
    # gr814304: the completed run is the only thing that closes the
    # backup-failed alert — the run deletes this leg's keys and the
    # textfile drop goes back to 0. The DELETE is its own statement, not
    # folded into the stamp (gr814304 review: a failed stamp would take it
    # down under ON_ERROR_STOP and leave the keys open after a good night).
    prom = tmp_path / "prom"
    result, _, log = _run_pg_backup(tmp_path, total_gb=200, dumps=[], prom_dir=prom)
    assert result.returncode == 0, result.stdout + result.stderr
    (stamp,) = _success_calls(log)
    assert "DELETE FROM app_state" not in stamp
    (clear,) = _clear_calls(log)
    assert "'backup.pg-dump-tar-zst.failed_at'" in clear
    assert "'backup.pg-dump-tar-zst.error'" in clear
    assert "backup.last_run_at" not in clear
    assert _failure_calls(log) == []
    assert _prom_text(prom, "pg-dump-tar-zst").endswith("} 0\n")


def test_pg_backup_failed_stamp_still_clears_the_failure_keys(
    tmp_path: Path,
) -> None:
    # gr814304 review: when the stamp's psql fails on a good night the clear
    # still runs on its own — otherwise the leg's keys survive and
    # backup-failed keeps reporting the good night as failed.
    prom = tmp_path / "prom"
    result, _, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], prom_dir=prom, psql_fail_at=1
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[WARN] app_state backup.* stamp failed" in result.stderr
    assert "could not clear the backup failure record" not in result.stderr
    (stamp, clear) = _psql_calls(log)  # failed stamp, then the standalone clear
    assert "backup.last_run_at" in stamp
    assert "'backup.pg-dump-tar-zst.failed_at'" in clear
    assert _prom_text(prom, "pg-dump-tar-zst").endswith("} 0\n")


def test_pg_backup_missing_prom_dir_warns_instead_of_failing_silently(
    tmp_path: Path,
) -> None:
    # gr814304 review: the unprovisioned textfile dir is the same silent hole
    # the gripe reported — every prom_write costs a [WARN] until the dir is
    # there, on the failure drop and on the success clear alike.
    missing = tmp_path / "prom-not-provisioned"
    result, _, _ = _run_pg_backup(
        tmp_path / "a",
        total_gb=200,
        dumps=[],
        pg_dump_exit=1,
        prom_dir=missing,
        create_prom_dir=False,
    )
    assert result.returncode == 1
    assert f"[WARN] {missing} is missing" in result.stderr

    ok, _, _ = _run_pg_backup(
        tmp_path / "b",
        total_gb=200,
        dumps=[],
        prom_dir=missing,
        create_prom_dir=False,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"[WARN] {missing} is missing" in ok.stderr


def test_pg_backup_unwritable_prom_dir_warns_instead_of_failing_silently(
    tmp_path: Path,
) -> None:
    prom = tmp_path / "prom"
    prom.mkdir()
    prom.chmod(0o555)
    try:
        result, _, _ = _run_pg_backup(
            tmp_path, total_gb=200, dumps=[], pg_dump_exit=1, prom_dir=prom
        )
    finally:
        prom.chmod(0o755)
    assert result.returncode == 1
    assert f"[WARN] could not write {prom}/pg_backup_pg-dump-tar-zst.prom" in (
        result.stderr
    )


@pytest.mark.parametrize("template", ["pg_backup.sh.j2", "pg_backup_dir.sh.j2"])
def test_backup_stamp_sql_is_never_a_dash_c_string(template: str) -> None:
    # psql expands :'var' only in input it lexes itself (stdin, -f). Inside a
    # -c string the server gets the colon and answers "syntax error at or near
    # :", so the dir leg's stamp failed on every run and /facts never saw a
    # backup record (gr738880). A stubbed psql cannot see this; the shape can.
    out = _render(template)
    assert ":'run_at'" in out and ":'size_bytes'" in out
    assert not re.search(r"""-c\s+"[^"]*:'""", out)
    # Both stamps — the EXIT trap's failure record (gr814304) and the
    # completed-run stamp — put their SQL on stdin, never in argv.
    inserts = [m.start() for m in re.finditer("INSERT INTO app_state", out)]
    assert len(inserts) == 2
    for at in inserts:
        segment = out[out.rindex("psql ", 0, at) : at]
        assert "<<'SQL'" in segment and "-c " not in segment


def test_pg_backup_skip_by_the_guard_stamps_the_failure_not_the_success(
    tmp_path: Path,
) -> None:
    result, _, log = _run_pg_backup(tmp_path, total_gb=24, dumps=[])
    assert result.returncode == 1 and "SKIPPING dump" in result.stdout
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "'backup.pg-dump-tar-zst.failed_at'" in call
    assert "exit 1 during free-space guard" in call


def test_pg_backup_failed_nas_archive_stamps_the_failure_not_the_success(
    tmp_path: Path,
) -> None:
    result, _, log = _run_pg_backup(tmp_path, total_gb=200, dumps=[], zstd_fail=True)
    assert result.returncode != 0
    assert _dump_ran(log)  # the dump ran; only the archive step failed
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "exit 1 during NAS archive" in call


def test_pg_backup_pg_dump_failure_stamps_the_failure_and_reclaims(
    tmp_path: Path,
) -> None:
    # gr814304's failing nights: pg_dump itself died (No space left on
    # device). The partial dir is reclaimed AND the failure record lands.
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], pg_dump_exit=1
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert _dump_ran(log)
    assert _tonights(backup) == []  # the partial dir is gone
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "'backup.pg-dump-tar-zst.failed_at'" in call
    assert "'backup.pg-dump-tar-zst.error'" in call
    assert "exit 1 during pg_dump" in call
    assert re.search(r"-v failed_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", call)


def test_pg_backup_failing_failure_stamp_keeps_the_runs_exit_status(
    tmp_path: Path,
) -> None:
    # The failure record is best-effort: a psql failure there must not mask
    # the run's own status (nor turn a failed run into a "success").
    result, _, log = _run_pg_backup(tmp_path, total_gb=24, dumps=[], psql_exit=2)
    assert result.returncode == 1
    assert "SKIPPING dump" in result.stdout
    assert "[WARN] app_state backup failure stamp failed" in result.stderr
    assert len(_failure_calls(log)) == 1


@pytest.mark.parametrize("template", ["pg_backup.sh.j2", "pg_backup_dir.sh.j2"])
def test_backup_trap_is_armed_before_the_first_fallible_step(template: str) -> None:
    # gr814304 review: a run that dies in setup (the backup-dir mkdir) is
    # still a failed backup night and must report, so the EXIT trap comes
    # before every fallible step.
    out = _render(template)
    assert out.index("trap on_exit EXIT") < out.index('mkdir -p "${LOCAL_BACKUP_DIR}"')


def test_pg_backup_setup_failure_still_reports(tmp_path: Path) -> None:
    # The mkdir is the first fallible step: with the trap armed before it, a
    # broken root is a reported failed night, not a silent one.
    prom = tmp_path / "prom"
    result, _, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], broken_root=True, prom_dir=prom
    )
    assert result.returncode != 0
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "'backup.pg-dump-tar-zst.failed_at'" in call
    assert "exit 1 during startup" in call
    assert _prom_text(prom, "pg-dump-tar-zst").endswith("} 1\n")


def test_pg_backup_failure_drops_the_textfile_metric(tmp_path: Path) -> None:
    # The .prom write is the alert path that survives Postgres being
    # unwritable (gr814304): it needs no DB at all.
    prom = tmp_path / "prom"
    result, _, _ = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], pg_dump_exit=1, prom_dir=prom
    )
    assert result.returncode == 1
    assert _prom_text(prom, "pg-dump-tar-zst") == (
        'precis_pg_backup_failed{leg="pg-dump-tar-zst"} 1\n'
    )


def test_pg_backup_failing_stamp_warns_but_does_not_fail_the_backup(
    tmp_path: Path,
) -> None:
    result, _, log = _run_pg_backup(tmp_path, total_gb=200, dumps=[], psql_exit=2)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Backup done." in result.stdout
    assert "[WARN] app_state backup.* stamp failed" in result.stderr
    # The failure-key clear runs on its own statement and warns too when the
    # DB is fully unreachable — the night stays good, the alert may lag.
    assert "could not clear the backup failure record" in result.stderr
    assert len(_psql_calls(log)) == 2


def test_pg_backup_failure_reports_when_the_log_volume_is_full(
    tmp_path: Path,
) -> None:
    # gr814304 review: the log lives on the same volume the failure fills —
    # stderr -> /dev/full makes every >&2 write die ENOSPC, and one dead
    # log line must not end the EXIT trap before the metric and the stamp
    # publish.
    prom = tmp_path / "prom"
    result, _, log = _run_pg_backup(
        tmp_path,
        total_gb=200,
        dumps=[],
        pg_dump_exit=1,
        prom_dir=prom,
        stderr_full=True,
    )
    assert result.returncode == 1
    assert _prom_text(prom, "pg-dump-tar-zst").endswith("} 1\n")
    (call,) = _failure_calls(log)
    assert "exit 1 during pg_dump" in call


def test_pg_backup_success_when_the_log_volume_is_full(tmp_path: Path) -> None:
    prom = tmp_path / "prom"
    result, _, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], prom_dir=prom, stderr_full=True
    )
    assert result.returncode == 0, result.stdout
    assert _prom_text(prom, "pg-dump-tar-zst").endswith("} 0\n")
    assert _failure_calls(log) == []


def test_pg_backup_missing_prom_dir_under_a_full_log_stays_a_good_night(
    tmp_path: Path,
) -> None:
    # The WARN a missing prom dir costs dies on the full log — prom_write
    # must still return 0 or the completed run's `prom_write 0` would exit
    # non-zero under `set -e` and turn a good night into a reported failure.
    missing = tmp_path / "no-prom"
    result, _, log = _run_pg_backup(
        tmp_path,
        total_gb=200,
        dumps=[],
        prom_dir=missing,
        create_prom_dir=False,
        stderr_full=True,
    )
    assert result.returncode == 0
    assert _success_calls(log) != []
    assert _failure_calls(log) == []


# ── No local copy kept (pg_backup_local_keep_verified_only, gr750240) ──

_TONIGHT = "precis_prod_20261122_033000"
_TODAY_ARCHIVE = "precis_prod_2026-11-22.tar.zst"
_OLD_BODY = "old verified archive\n"
_NEW_BODY = f"tar-of {_TONIGHT}\n"


def _nas(tmp_path: Path) -> Path:
    return tmp_path / "nas" / "backups" / "postgres"


def _nas_files(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in _nas(tmp_path).iterdir() if p.suffix != ".kb")


def test_pg_backup_verified_only_success_leaves_no_local_dump(
    tmp_path: Path,
) -> None:
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], new_dump_gb=3, keep_verified_only=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tonights(backup) == []  # no dump dir left on the DB node
    assert f"removed local dump {backup / _TONIGHT}" in result.stdout
    archive = _nas(tmp_path) / _TODAY_ARCHIVE
    assert archive.read_text(encoding="utf-8") == _NEW_BODY
    assert _nas_files(tmp_path) == [_TODAY_ARCHIVE]  # no .partial left behind
    # temp file tested, then the renamed archive tested again before the delete
    assert "zstd -t 1" in _logged(log) and "zstd -t 2" in _logged(log)
    # the size survives the dump for the next run's guard and the restore test
    assert (backup / ".last_dump_kb").read_text(encoding="utf-8") == f"{3 * _GB}\n"
    assert len(_psql_calls(log)) == 2  # stamp + standalone failure-key clear


def test_pg_backup_same_day_rerun_replaces_the_archive_only_once_verified(
    tmp_path: Path,
) -> None:
    result, backup, _ = _run_pg_backup(
        tmp_path,
        total_gb=200,
        dumps=[],
        keep_verified_only=True,
        nas_archives={_TODAY_ARCHIVE: (_OLD_BODY, 1)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (_nas(tmp_path) / _TODAY_ARCHIVE).read_text(encoding="utf-8") == _NEW_BODY
    assert _nas_files(tmp_path) == [_TODAY_ARCHIVE]
    assert _tonights(backup) == []


@pytest.mark.parametrize(
    "failure",
    [
        {"tar_fail": True},  # tar dies mid-stream
        {"zstd_fail": True},  # the compressor dies
        {"zstd_test_fail_at": 1},  # the temp file fails zstd -t
    ],
    ids=["tar", "compress", "zstd-t"],
)
def test_pg_backup_failed_same_day_rerun_keeps_old_archive_and_local_dump(
    tmp_path: Path, failure: dict[str, Any]
) -> None:
    # gr750240 finding 2: with no local copy kept, a re-run that truncated the
    # day's verified archive would leave no good copy at all.
    result, backup, log = _run_pg_backup(
        tmp_path,
        total_gb=200,
        dumps=[],
        keep_verified_only=True,
        nas_archives={_TODAY_ARCHIVE: (_OLD_BODY, 1)},
        **failure,
    )
    assert result.returncode != 0
    assert (_nas(tmp_path) / _TODAY_ARCHIVE).read_text(encoding="utf-8") == _OLD_BODY
    assert _nas_files(tmp_path) == [_TODAY_ARCHIVE]  # the temp file is gone
    assert _tonights(backup) == [_TONIGHT]  # and tonight's dump is kept
    assert (backup / _TONIGHT / "toc.dat").exists()
    assert _success_calls(log) == []
    assert len(_failure_calls(log)) == 1  # gr814304: the failure is recorded


def test_pg_backup_failed_recheck_after_rename_keeps_the_local_dump(
    tmp_path: Path,
) -> None:
    result, backup, log = _run_pg_backup(
        tmp_path, total_gb=200, dumps=[], keep_verified_only=True, zstd_test_fail_at=2
    )
    assert result.returncode != 0
    assert "NAS archive failed zstd -t; keeping local dump" in result.stderr
    assert _tonights(backup) == [_TONIGHT]
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "exit 1 during NAS archive recheck" in call


def test_pg_backup_guard_sizes_from_the_recorded_dump_when_none_is_kept(
    tmp_path: Path,
) -> None:
    # No local dir to measure: the last dump's recorded 40 GB still counts.
    # 60 GB free < 25 + 40.
    result, _, log = _run_pg_backup(
        tmp_path / "short",
        total_gb=60,
        dumps=[],
        keep_verified_only=True,
        last_dump_kb=f"{40 * _GB}\n",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "(< 65GB required: 25GB + largest recent dump 40GB)" in result.stdout
    assert not _dump_ran(log)
    result, _, log = _run_pg_backup(
        tmp_path / "ok",
        total_gb=70,
        dumps=[],
        keep_verified_only=True,
        last_dump_kb=f"{40 * _GB}\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _dump_ran(log)


def test_pg_backup_guard_falls_back_on_the_newest_nas_archive(tmp_path: Path) -> None:
    # No local dir and no record (first run after the switch, or a lost file):
    # the newest archive by name sizes it, not an older bigger one or a partial.
    result, _, log = _run_pg_backup(
        tmp_path,
        total_gb=60,
        dumps=[],
        keep_verified_only=True,
        nas_archives={
            "precis_prod_2026-11-20.tar.zst": ("a\n", 10 * _GB),
            "precis_prod_2026-11-21.tar.zst": ("a\n", 38 * _GB),
            "precis_prod_2026-11-21.tar.zst.partial.123": ("p\n", 90 * _GB),
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "(< 63GB required: 25GB + largest recent dump 38GB)" in result.stdout
    assert not _dump_ran(log)


def test_pg_backup_guard_ignores_a_garbled_size_record(tmp_path: Path) -> None:
    result, _, log = _run_pg_backup(
        tmp_path, total_gb=26, dumps=[], keep_verified_only=True, last_dump_kb="junk\n"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _dump_ran(log)


def test_plaintext_b2_sync_path_is_gone_and_cannot_be_enabled() -> None:
    # gr460347: `b2 sync` uploaded the dump tarballs unencrypted. The only
    # offsite path is the encrypted restic leg; nothing may bring the old one
    # back by flipping a variable or leaving a file behind.
    role = _ROLES / "backups"
    assert not (role / "templates" / "b2_sync.sh.j2").exists()
    defaults = yaml.safe_load((role / "defaults/main.yml").read_text(encoding="utf-8"))
    assert "b2_sync_enabled" not in defaults
    assert "b2_postgres_source" not in defaults
    tasks = yaml.safe_load((role / "tasks/main.yml").read_text(encoding="utf-8"))
    for task in tasks:
        # the only b2 tasks left REMOVE the retired cron, script and symlink
        blob = yaml.safe_dump(task)
        if "b2" in blob.lower():
            assert "state: absent" in blob, task["name"]
        assert "b2_sync_enabled" not in blob
    cron = next(t for t in tasks if "nightly b2 offsite sync" in yaml.safe_dump(t))
    assert cron["ansible.builtin.cron"]["state"] == "absent"


def test_nfs_client_removes_stale_darwin_fstab_line() -> None:
    text = (_ROLES / "nfs_client" / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "Remove stale fstab entries for shared_mount" in text
    assert "state: absent" in text


def test_logrotate_unchanged_on_shared_mount() -> None:
    for p in (_ROLES / "logrotate" / "templates").glob("shared_logs*"):
        assert "host_local_root" not in p.read_text(encoding="utf-8")


def test_restore_test_flag_off_uses_local_dump() -> None:
    out = _render("restore_test.sh.j2", pg_backup_local_keep_verified_only=False)
    assert "toc.dat" in out
    assert "tar.zst" not in out and "NAS_BACKUP_DIR" not in out


def test_restore_test_verified_only_extracts_nas_archive() -> None:
    out = _render(
        "restore_test.sh.j2",
        pg_backup_local_keep_verified_only=True,
        host_local_root="/var/local",
    )
    assert 'NAS_BACKUP_DIR="/nas/backups/postgres"' in out
    assert "precis_prod_[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].tar.zst" in out
    assert "ls -t" not in out  # newest by name, not mtime
    assert 'BACKUP_DIR="/var/local/backups/postgres"' in out
    assert "mktemp -d" in out and "trap on_exit EXIT" in out


def test_drill_pull_renders_in_both_states() -> None:
    # Deliberately flag-independent: both vocabularies are always there.
    for flag in (False, True):
        out = _render("drill_pull.sh.j2", pg_backup_local_keep_verified_only=flag)
        assert 'DUMP_ROOT="/mnt/cluster/backups/postgres"' in out
        assert 'ARCHIVE_ROOT="/nas/backups/postgres"' in out


def _drill_pull(tmp_path: Path, command: str) -> subprocess.CompletedProcess[bytes]:
    if sys.platform == "win32":
        pytest.skip("POSIX-only: runs the rendered bash wrapper")
    script = tmp_path / "drill_pull.sh"
    script.write_text(
        _render(
            "drill_pull.sh.j2",
            host_local_root=str(tmp_path / "local"),
            nas_root=str(tmp_path / "nas"),
        ),
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": command},
        capture_output=True,
        timeout=10,
        check=False,
    )


def _drill_fixture(tmp_path: Path) -> Path:
    local = tmp_path / "local" / "backups" / "postgres"
    (local / _D1).mkdir(parents=True)
    nas = _nas(tmp_path)
    nas.mkdir(parents=True)
    (nas / "precis_prod_2026-11-21.tar.zst").write_bytes(b"older\n")
    (nas / "precis_prod_2026-11-22.tar.zst").write_bytes(b"\x28\xb5\x2f\xfdnewest")
    (nas / "precis_prod_2026-11-23.tar.zst.partial.42").write_bytes(b"partial")
    (nas / "precis_prod_2026-11-24.tar.zst").write_bytes(b"")  # empty: not listed
    (tmp_path / "secret").write_text("no\n", encoding="utf-8")
    return nas


def test_drill_pull_lists_only_final_nonempty_nas_archives_newest_last(
    tmp_path: Path,
) -> None:
    # gr750240 finding 1: with no local dump kept, ls-dumps is empty; the drill
    # reads the NAS archives.
    _drill_fixture(tmp_path)
    r = _drill_pull(tmp_path, "ls-archives")
    assert r.returncode == 0, r.stderr
    assert r.stdout.decode().splitlines() == [
        "precis_prod_2026-11-21",
        "precis_prod_2026-11-22",
    ]
    assert _drill_pull(tmp_path, "ls-dumps").stdout.decode().splitlines() == [_D1]


def test_drill_pull_get_archive_streams_the_file_as_stored(tmp_path: Path) -> None:
    nas = _drill_fixture(tmp_path)
    r = _drill_pull(tmp_path, "get-archive precis_prod_2026-11-22")
    assert r.returncode == 0, r.stderr
    assert r.stdout == (nas / "precis_prod_2026-11-22.tar.zst").read_bytes()


@pytest.mark.parametrize(
    "command",
    [
        "get-archive ../../secret",
        "get-archive precis_prod_2026-11-22.tar.zst",
        "get-archive precis_prod_2026-11-22/../../secret",
        "get-archive precis_prod_2026-11-23.tar.zst.partial.42",
        "get-archive precis_prod_2026-11-30",  # well-formed, absent
        "get-archive",
        "ls-archives /",
        "get-dump ../etc",
        "sh",
    ],
)
def test_drill_pull_refuses_anything_else(tmp_path: Path, command: str) -> None:
    _drill_fixture(tmp_path)
    r = _drill_pull(tmp_path, command)
    assert r.returncode == 1
    assert r.stdout == b""
    assert b"drill_pull: refused:" in r.stderr


# ── Incremental leg (backup-incremental phase 1) ──


def test_pg_backup_dir_dump_flags_fixed_dir_and_vault_key() -> None:
    out = _render("pg_backup_dir.sh.j2")
    # -Fd -Z0 -j4 into a FIXED dir — no dated path, no tar anywhere.
    assert "--format=directory" in out
    assert "--compress=0" in out
    assert "--jobs=4" in out
    assert "precis_prod_current" in out
    assert "TIMESTAMP" not in out and "tar -c" not in out
    # gr505334 carried forward: the dump must never carry the vault key.
    assert "--exclude-table-data=vault._key" in out


def test_pg_backup_legacy_chain_also_excludes_vault_key() -> None:
    out = _render("pg_backup.sh.j2")
    assert "--exclude-table-data=vault._key" in out


def test_pg_backup_dir_rsync_sends_only_diffs() -> None:
    out = _render("pg_backup_dir.sh.j2")
    # --checksum is load-bearing: pg_dump rewrites every file's mtime, so a
    # plain rsync would re-send the whole ~47 GB nightly.
    assert "rsync -rt --delete --inplace --checksum" in out
    # The sync-ok stamp is written after the rsync, and the local copy is
    # deleted afterwards (no retained backups on the DB node).
    assert "precis_prod_current.sync-ok" in out
    assert 'rm -rf "${LOCAL_DUMP_DIR}"' in out


def test_pg_backup_dir_cannot_overlap_itself() -> None:
    out = _render("pg_backup_dir.sh.j2")
    # mkdir lock (macOS has no flock), pid liveness, dead-pid reclaim. Age
    # alone must never steal a lock whose pid is still alive (the defect
    # scripts/lib/lock-holder.sh documents and fixed in four other
    # scripts) — there is no "-mmin -1200"-style wait-vs-steal gate on a
    # parseable pid.
    assert 'mkdir "${LOCK_DIR}"' in out
    assert "kill -0" in out
    assert "breaking dead-pid lock" in out
    assert "-mmin -1200" not in out


def test_pg_backup_dir_refuses_an_unmounted_dbbackup() -> None:
    # Without this guard rsync would write into the empty mount point on the
    # root disk — a backup that never leaves the node.
    out = _render("pg_backup_dir.sh.j2", dbbackup_mount="/mnt/dbbackup")
    assert 'mount | grep -q " on ${DBBACKUP_MOUNT} "' in out
    assert 'DBBACKUP_MOUNT="/mnt/dbbackup"' in out
    assert "nas_dbbackup_export" in out


def test_pg_backup_dir_reclaims_local_dump_on_sync_failure() -> None:
    # A dump that completed but whose rsync then failed must not survive
    # on the DB node (cluster-fileserver-move 4a) — the EXIT trap must
    # reclaim it while owning the lock, including a partial/aborted pg_dump.
    out = _render("pg_backup_dir.sh.j2")
    assert "DUMP_OK" not in out
    on_exit = out.split("on_exit() {", 1)[1].split("trap on_exit EXIT", 1)[0]
    assert 'if [ -d "${LOCAL_DUMP_DIR}" ]; then' in on_exit
    assert "Reclaiming unsynced dump dir" in on_exit


def _run_backup_dir(
    tmp_path: Path,
    *,
    held_lock: str | None = None,
    pidless_lock: bool = False,
    dump_exit: int = 0,
    rsync_exit: int = 0,
    psql_exit: int = 0,
    replace_lock: bool = False,
    successor_on_release: bool = False,
    lock_age_minutes: float | None = None,
    prom_dir: Path | None = None,
    create_prom_dir: bool = True,
    broken_root: bool = False,
    psql_fail_at: int = 0,
    stderr_full: bool = False,
    lock_unwritable: bool = False,
    lock_mkdir_fails: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    if sys.platform == "win32":
        pytest.skip("POSIX-only: runs the rendered bash backup script")
    local_root = tmp_path / "local"
    mount = tmp_path / "nas"
    staging = local_root / "backups" / "postgres" / "precis_prod_current"
    lock = staging.parent / "pg_backup_dir.lock"
    if broken_root:
        local_root.write_text("x\n", encoding="utf-8")
    else:
        staging.mkdir(parents=True)
        (staging / "original").write_text("another run", encoding="utf-8")
        if held_lock is not None or pidless_lock:
            lock.mkdir()
            if held_lock is not None:
                (lock / "pid").write_text(held_lock, encoding="utf-8")
            if lock_age_minutes is not None:
                old = time.time() - lock_age_minutes * 60
                os.utime(lock, (old, old))
    if prom_dir is not None and create_prom_dir:
        prom_dir.mkdir(parents=True, exist_ok=True)

    log = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_rm = shutil.which("rm")
    real_mkdir = shutil.which("mkdir")
    assert real_rm is not None and real_mkdir is not None
    commands = {
        # lock_unwritable: the lock's own mkdir lands 0555, so the
        # `echo $$ > pid` right after fails — the gr814304-review case
        # where LOCKED=1 stood with no pid in the lock.
        "mkdir": f"""last=""
for a; do last="$a"; done
if [ "$TEST_LOCK_MKDIR_FAILS" = 1 ] && [ "$last" = "$TEST_LOCK" ]; then
    printf '%s\n' 'mkdir: No space left on device' >&2
    exit 73
fi
{shlex.quote(real_mkdir)} "$@"
rc=$?
if [ "$rc" -eq 0 ] && [ "$TEST_LOCK_UNWRITABLE" = 1 ] && [ "$last" = "$TEST_LOCK" ]; then
    chmod 0555 "$last"
fi
exit "$rc\"""",
        "mount": 'printf "test on %s type test\\n" "$TEST_MOUNT"',
        "df": '''printf "Filesystem 1024-blocks Used Available Capacity Mounted\\n"
printf "test 209715200 0 209715200 0%% /\\n"''',
        "pg_dump": '''mkdir -p "$TEST_STAGING"
printf "dump\\n" > "$TEST_STAGING/toc.dat"
if [ "$TEST_REPLACE_LOCK" = 1 ]; then
    printf "successor\\n" > "$TEST_LOCK/pid"
    rm -rf "$TEST_STAGING"
    mkdir -p "$TEST_STAGING"
    printf "successor\\n" > "$TEST_STAGING/successor"
fi
exit "$TEST_DUMP_EXIT"''',
        "rsync": 'exit "$TEST_RSYNC_EXIT"',
        # Records whether the lock was still held when psql ran: the failure
        # record must publish BEFORE the lock is released (gr814304 review).
        "psql": """if [ -d "$TEST_LOCK" ]; then held=yes; else held=no; fi
n=$(( $(cat "$TEST_PSQL_COUNT" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$TEST_PSQL_COUNT"
echo "psql lock=$held n=$n $(printf '%s ' "$@" | tr '\\n' ' ')<<< $(tr '\\n' ' ')" >> "$TEST_LOG"
if [ "$n" = "${TEST_PSQL_FAIL_AT:-0}" ]; then exit 2; fi
exit "${TEST_PSQL_EXIT:-0}\"""",
        "rm": f"""{shlex.quote(real_rm)} "$@"
if [ "$TEST_SUCCESSOR_ON_RELEASE" = 1 ] && [ "${{@: -1}}" = "$TEST_LOCK" ]; then
    mkdir -p "$TEST_LOCK" "$TEST_STAGING"
    printf "successor\\n" > "$TEST_LOCK/pid"
    printf "successor\\n" > "$TEST_STAGING/successor"
fi""",
    }
    for name, body in commands.items():
        command = bin_dir / name
        command.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        command.chmod(0o755)
    script = tmp_path / "pg_backup_dir.sh"
    script.write_text(
        _render(
            "pg_backup_dir.sh.j2",
            host_local_root=str(local_root),
            dbbackup_mount=str(mount),
            **({"backup_prom_dir": str(prom_dir)} if prom_dir is not None else {}),
        ),
        encoding="utf-8",
    )
    run_kw: dict[str, Any] = {
        "env": {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
            "TEST_MOUNT": str(mount),
            "TEST_STAGING": str(staging),
            "TEST_LOCK": str(lock),
            "TEST_DUMP_EXIT": str(dump_exit),
            "TEST_RSYNC_EXIT": str(rsync_exit),
            "TEST_PSQL_EXIT": str(psql_exit),
            "TEST_PSQL_COUNT": str(tmp_path / "psql.count"),
            "TEST_PSQL_FAIL_AT": str(psql_fail_at),
            "TEST_REPLACE_LOCK": str(int(replace_lock)),
            "TEST_SUCCESSOR_ON_RELEASE": str(int(successor_on_release)),
            "TEST_LOCK_UNWRITABLE": str(int(lock_unwritable)),
            "TEST_LOCK_MKDIR_FAILS": str(int(lock_mkdir_fails)),
            "TEST_LOG": str(log),
        },
        "stdout": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "timeout": 10,
        "check": False,
    }
    if stderr_full:
        if not Path("/dev/full").exists():
            pytest.skip("/dev/full is the full-log-volume stub (Linux only)")
        with open("/dev/full", "wb") as sink:
            result = subprocess.run(["bash", str(script)], stderr=sink, **run_kw)
    else:
        result = subprocess.run(["bash", str(script)], stderr=subprocess.PIPE, **run_kw)
    return result, staging, lock, log


@pytest.mark.parametrize("pidless", [False, True])
def test_pg_backup_dir_contender_preserves_holder_staging(
    tmp_path: Path, pidless: bool
) -> None:
    pid = None if pidless else str(os.getpid())
    result, staging, lock, log = _run_backup_dir(
        tmp_path, held_lock=pid, pidless_lock=pidless
    )
    assert result.returncode == 0, result.stderr
    assert (staging / "original").read_text(encoding="utf-8") == "another run"
    assert lock.is_dir()
    if pid is not None:
        assert (lock / "pid").read_text(encoding="utf-8") == pid
    else:
        assert not (lock / "pid").exists()
    # A lock-held exit is 0 by design — not a failed run, nothing to stamp.
    assert _psql_calls(log) == []


def test_pg_backup_dir_waits_on_an_old_but_alive_lock(tmp_path: Path) -> None:
    # The lock-holder.sh defect, ported here: a lock older than the old
    # 20 h age threshold must still be waited on, not stolen, as long as
    # its pid is alive. An NFS hang mid-rsync easily clears 20 h.
    result, staging, lock, _log = _run_backup_dir(
        tmp_path, held_lock=str(os.getpid()), lock_age_minutes=2000
    )
    assert result.returncode == 0, result.stderr
    assert "another pg_backup_dir run holds" in result.stdout
    assert (staging / "original").read_text(encoding="utf-8") == "another run"
    assert lock.is_dir()
    assert (lock / "pid").read_text(encoding="utf-8") == str(os.getpid())


@pytest.mark.parametrize(
    ("dump_exit", "rsync_exit", "step"),
    [(17, 0, "pg_dump"), (0, 23, "rsync to dbbackup")],
)
def test_pg_backup_dir_failure_reclaims_owned_staging_and_keeps_status(
    tmp_path: Path, dump_exit: int, rsync_exit: int, step: str
) -> None:
    prom = tmp_path / "prom"
    result, staging, lock, log = _run_backup_dir(
        tmp_path, dump_exit=dump_exit, rsync_exit=rsync_exit, prom_dir=prom
    )
    assert result.returncode == (dump_exit or rsync_exit), result.stderr
    assert not staging.exists()
    assert not lock.exists()
    # gr814304: the failure record names the step that died, and no
    # success stamp lands.
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "'backup.pg-dump-dir.failed_at'" in call
    assert "'backup.pg-dump-dir.error'" in call
    assert f"exit {dump_exit or rsync_exit} during {step}" in call
    # gr814304 review: the failure publishes BEFORE the lock is released —
    # outcome publication is serialized under the lock, so a successor's
    # completed run can never clear the keys and then have this older run
    # recreate them behind it.
    assert "lock=yes" in call
    # ...and the DB-independent textfile metric went out at the same time.
    assert _prom_text(prom, "pg-dump-dir").endswith("} 1\n")


def test_pg_backup_dir_success_stamps_and_clears_the_failure_record(
    tmp_path: Path,
) -> None:
    prom = tmp_path / "prom"
    result, staging, lock, log = _run_backup_dir(tmp_path, prom_dir=prom)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not staging.exists() and not lock.exists()
    (stamp,) = _success_calls(log)
    assert "-U postgres -d precis_prod -q -v ON_ERROR_STOP=1" in stamp
    assert "'backup.last_kind', 'pg-dump-dir'" in stamp
    # The clear is its own statement (gr814304 review): folded into the
    # stamp it would die with it under ON_ERROR_STOP and leave this leg's
    # keys — and the open alert — behind after a good night.
    assert "DELETE FROM app_state" not in stamp
    (clear,) = _clear_calls(log)
    assert "'backup.pg-dump-dir.failed_at'" in clear
    assert "'backup.pg-dump-dir.error'" in clear
    assert "lock=yes" in clear  # the clear publishes under the lock too
    assert _failure_calls(log) == []
    assert _prom_text(prom, "pg-dump-dir").endswith("} 0\n")


def test_pg_backup_dir_failed_stamp_still_clears_the_failure_keys(
    tmp_path: Path,
) -> None:
    result, _, _, log = _run_backup_dir(tmp_path, psql_fail_at=1)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[WARN] app_state backup.* stamp failed" in result.stderr
    assert "could not clear the backup failure record" not in result.stderr
    (stamp, clear) = _psql_calls(log)  # failed stamp, then the standalone clear
    assert "backup.last_run_at" in stamp
    assert "'backup.pg-dump-dir.failed_at'" in clear


def test_pg_backup_dir_missing_prom_dir_warns_instead_of_failing_silently(
    tmp_path: Path,
) -> None:
    # gr814304 review: a missing textfile dir costs a [WARN], not silence.
    missing = tmp_path / "prom-not-provisioned"
    result, _, _, _ = _run_backup_dir(
        tmp_path / "a",
        dump_exit=17,
        prom_dir=missing,
        create_prom_dir=False,
    )
    assert result.returncode == 17
    assert f"[WARN] {missing} is missing" in result.stderr

    ok, _, _, _ = _run_backup_dir(
        tmp_path / "b", prom_dir=missing, create_prom_dir=False
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"[WARN] {missing} is missing" in ok.stderr


def test_pg_backup_dir_replaced_lock_preserves_successor_staging(
    tmp_path: Path,
) -> None:
    prom = tmp_path / "prom"
    result, staging, lock, log = _run_backup_dir(
        tmp_path, dump_exit=17, replace_lock=True, prom_dir=prom
    )
    assert result.returncode == 17, result.stderr
    assert (staging / "successor").read_text(encoding="utf-8") == "successor\n"
    assert (lock / "pid").read_text(encoding="utf-8") == "successor\n"
    # gr814304 review: the lock is no longer ours, so a successor owns the
    # leg's state — stamping here could only land after its clear and
    # resurrect a closed alert. The older run stays quiet on both sinks.
    assert _failure_calls(log) == []
    assert _prom_text(prom, "pg-dump-dir") == ""


def test_pg_backup_dir_setup_failure_reports_without_the_lock(
    tmp_path: Path,
) -> None:
    # The startup mkdir is the first fallible step: the armed trap still
    # reports it — no lock was ever taken, so there is no peer to race.
    prom = tmp_path / "prom"
    result, _, _, log = _run_backup_dir(tmp_path, broken_root=True, prom_dir=prom)
    assert result.returncode != 0
    (call,) = _failure_calls(log)
    assert "'backup.pg-dump-dir.failed_at'" in call
    assert "exit 1 during startup" in call
    assert _prom_text(prom, "pg-dump-dir").endswith("} 1\n")


@pytest.mark.parametrize("stale_lock", [False, True])
def test_pg_backup_dir_failed_lock_mkdir_reports_failure(
    tmp_path: Path, stale_lock: bool
) -> None:
    prom = tmp_path / "prom"
    result, staging, lock, log = _run_backup_dir(
        tmp_path,
        pidless_lock=stale_lock,
        lock_age_minutes=10,
        lock_mkdir_fails=True,
        prom_dir=prom,
    )
    assert result.returncode == 73, result.stdout + result.stderr
    assert "No space left on device" in result.stderr
    assert not lock.exists()
    assert (staging / "original").exists()
    assert _success_calls(log) == []
    (call,) = _failure_calls(log)
    assert "exit 73 during startup" in call
    assert _prom_text(prom, "pg-dump-dir").endswith("} 1\n")


def test_pg_backup_dir_releases_lock_after_staging_cleanup(tmp_path: Path) -> None:
    result, staging, lock, _log = _run_backup_dir(
        tmp_path, dump_exit=17, successor_on_release=True
    )
    assert result.returncode == 17, result.stderr
    assert (staging / "successor").read_text(encoding="utf-8") == "successor\n"
    assert (lock / "pid").read_text(encoding="utf-8") == "successor\n"


def test_pg_backup_dir_failure_reports_when_the_log_volume_is_full(
    tmp_path: Path,
) -> None:
    # gr814304 review: stderr -> /dev/full — a dead log line must not end
    # the EXIT trap before the metric and the stamp publish.
    prom = tmp_path / "prom"
    result, _, lock, log = _run_backup_dir(
        tmp_path, dump_exit=17, prom_dir=prom, stderr_full=True
    )
    assert result.returncode == 17
    assert _prom_text(prom, "pg-dump-dir").endswith("} 1\n")
    (call,) = _failure_calls(log)
    assert "exit 17 during pg_dump" in call
    assert not lock.exists()


def test_pg_backup_dir_success_when_the_log_volume_is_full(tmp_path: Path) -> None:
    prom = tmp_path / "prom"
    result, _, lock, log = _run_backup_dir(tmp_path, prom_dir=prom, stderr_full=True)
    assert result.returncode == 0, result.stdout
    assert _prom_text(prom, "pg-dump-dir").endswith("} 0\n")
    assert _failure_calls(log) == []
    assert not lock.exists()


def test_pg_backup_dir_pid_write_failure_reports_and_releases(
    tmp_path: Path,
) -> None:
    # gr814304 review: LOCKED=1 stood before `echo $$ > pid` — when that
    # write fails (full volume, perms) the old code exited with neither
    # ownership nor LOCKED=0, so the night went unreported and the pidless
    # lock stood until a successor's grace broke it. Now the failed night
    # reports and the lock we made goes.
    prom = tmp_path / "prom"
    result, staging, lock, log = _run_backup_dir(
        tmp_path, lock_unwritable=True, prom_dir=prom
    )
    assert result.returncode == 1
    (call,) = _failure_calls(log)
    assert "exit 1 during startup" in call
    assert _prom_text(prom, "pg-dump-dir").endswith("} 1\n")
    assert not lock.exists()
    # the exit precedes the staging cleanup — another run's files survive
    assert (staging / "original").exists()


def test_pg_backup_dir_pid_write_failure_never_drops_a_foreign_lock() -> None:
    # The rm is gated on the lock carrying no foreign pid: a successor's —
    # however unlikely inside the grace — must never be removed here.
    out = _render("pg_backup_dir.sh.j2")
    assert 'if ! echo $$ > "${LOCK_DIR}/pid"' in out
    assert 'case "$(cat "${LOCK_DIR}/pid"' in out
    assert '""|"$$") rm -rf "${LOCK_DIR}"' in out


def _restic_defaults() -> dict[str, object]:
    raw = yaml.safe_load(
        (_ROLES / "backups/defaults/main.yml").read_text(encoding="utf-8")
    )
    out = {k: v for k, v in raw.items() if k.startswith("restic_nas_")}
    # Ansible resolves a default that names another variable; do the same.
    out["restic_nas_log_file"] = jinja2.Template(
        str(out["restic_nas_log_file"])
    ).render(**out)
    return out


def _restic_tasks() -> list[dict[str, Any]]:
    path = _ROLES / "backups/tasks/restic_nas.yml"
    tasks: list[dict[str, Any]] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return tasks


def test_restic_tasks_take_become_from_the_overlay_and_own_by_number() -> None:
    # The account named root is not uid 0 on every NAS: no hardcoded sudo, no
    # ownership by name.
    tasks = _restic_tasks()
    for t in tasks:
        assert t["become"] == "{{ restic_nas_become | bool }}", t["name"]
    written = [t for t in tasks if "ansible.builtin.template" in t]
    assert len(written) == 4
    for t in written:
        spec = t["ansible.builtin.template"]
        for key in ("owner", "group"):
            assert spec[key] == "{{ '0' if restic_nas_become | bool else omit }}"
    assert "root" not in [
        v for t in written for v in t["ansible.builtin.template"].values()
    ]
    assert _restic_defaults()["restic_nas_become"] is True
    play = yaml.safe_load(
        (_DEPLOY / "playbooks/11-backups.yml").read_text(encoding="utf-8")
    )
    nas = next(p for p in play if p["hosts"] == "nas_restic_hosts")
    assert "become" not in nas


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only shell task")
@pytest.mark.parametrize(("uid", "rc"), [("0", 0), ("1000", 1)])
def test_restic_first_task_requires_numeric_uid_zero(
    tmp_path: Path, uid: str, rc: int
) -> None:
    first = _restic_tasks()[0]
    assert "uid 0" in first["name"]
    stub = tmp_path / "id"
    stub.write_text(f"#!/bin/sh\necho {uid}\n", encoding="utf-8")
    stub.chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", first["ansible.builtin.shell"]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode == rc
    if rc:
        assert "restic_nas_become" in result.stderr and uid in result.stderr


def test_restic_log_defaults_under_the_state_dir_not_var_log() -> None:
    defaults = _restic_defaults()
    log = str(defaults["restic_nas_log_file"])
    assert log == f"{defaults['restic_nas_state_dir']}/restic-offsite.log"
    assert not log.startswith("/var/log")
    names = [t["name"] for t in _restic_tasks()]
    assert names.index("Ensure the state directory exists") < names.index(
        "Enable and start the timer"
    )
    assert log in _render_restic("restic-offsite.service.j2")


def test_restic_overlay_can_express_other_retention_with_dry_run_off() -> None:
    out = _render_restic(
        "restic-dbdump.sh.j2",
        restic_nas_keep_daily=7,
        restic_nas_keep_weekly=4,
        restic_nas_keep_monthly=6,
        restic_nas_retention_dry_run=False,
        restic_nas_papers_paths=["/a/papers", "/a/root"],
    )
    assert "--keep-daily 7 --keep-weekly 4 --keep-monthly 6" in out
    assert "\nDRY_RUN=0\n" in out
    assert "set -- /a/papers /a/root" in out


_RESTIC_OVERLAY: dict[str, object] = {
    "restic_nas_repository": "s3:https://example.invalid/bucket",
    "restic_nas_password_file": "/pwfile",
    "restic_nas_credentials": {
        "AWS_ACCESS_KEY_ID": "KID-VALUE-1",
        "AWS_SECRET_ACCESS_KEY": "SEC-VALUE-2",
    },
}


def _render_restic(name: str, **over: object) -> str:
    return _render(name, **{**_restic_defaults(), **over})


def test_restic_script_adopts_one_repository_with_tagged_sets() -> None:
    out = _render_restic("restic-dbdump.sh.j2")
    # ONE repository, from the env the NAS already has: no second repo, no copy
    assert "restic copy" not in out and "--from-repo" not in out
    assert "restic -r" not in out and "LOCAL_REPO" not in out
    # the env file is only ever sourced, never written
    assert '. "${ENV_FILE}"' in out
    assert not re.search(r'>>?\s*"?\$\{?ENV_FILE', out)
    assert re.search(r"^\s*restic .*\binit\b", out, re.M) is None
    # the gate precedes every backup
    assert out.index("restic cat config") < out.index("restic backup")
    # every forget is limited to one set's tag and groups by host, so the
    # changing archive path does not make every snapshot its own group
    forgets = re.findall(r"restic forget -[^\n]*", out)
    assert len(forgets) == 2
    for forget in forgets:
        assert '--tag "$1"' in forget and "--group-by host" in forget, forget
        assert "${KEEP}" in forget
    assert "--dry-run" in forgets[0] and "--dry-run" not in forgets[1]
    assert "--keep-daily 7 --keep-weekly 8 --keep-monthly 12" in out
    # the newest archive is picked by glob order, never `ls -t ... | head`
    assert "ls -t" not in out and "| head" not in out
    assert "precis_prod_[0-9][0-9][0-9][0-9]" in out
    assert "LC_ALL=C" in out
    # the stamps are the role's own; the heartbeat only follows a passing check
    assert "precis-offsite-db-ok" in out and "precis-offsite-papers-ok" in out
    check_at = out.index('restic check --read-data-subset="${CHECK_SUBSET}"')
    assert check_at < out.index('touch "${HEARTBEAT}"')
    assert out.count('touch "${HEARTBEAT}"') == 1
    # prune never runs in a dry run
    assert 'if [ "${DRY_RUN}" -eq 0 ]' in out and "restic prune" in out
    # no secret and no overlay value in the script
    out2 = _render_restic("restic-dbdump.sh.j2", **_RESTIC_OVERLAY)
    for leak in ("s3:https", "KID-VALUE-1", "SEC-VALUE-2", "/pwfile"):
        assert leak not in out2
    assert "/usr/local/bin" in out.split("command -v restic")[0]


def test_restic_env_template_is_the_optional_vault_render() -> None:
    env = _render_restic("restic-env.j2", **_RESTIC_OVERLAY)
    assert "RESTIC_REPOSITORY=s3:https://example.invalid/bucket" in env
    assert "export RESTIC_PASSWORD_FILE=/pwfile" in env
    assert "RESTIC_PASSWORD=" not in env
    assert "export AWS_ACCESS_KEY_ID=KID-VALUE-1" in env
    assert "export AWS_SECRET_ACCESS_KEY=SEC-VALUE-2" in env
    assert "precis-managed" in env
    via_vault = _render_restic(
        "restic-env.j2",
        **{
            **_RESTIC_OVERLAY,
            "restic_nas_password_file": "",
            "vault_restic_password": "p w",
        },
    )
    assert "export RESTIC_PASSWORD='p w'" in via_vault
    assert "RESTIC_PASSWORD_FILE" not in via_vault


def test_restic_leg_is_role_managed_adopts_and_never_overwrites() -> None:
    path = _ROLES / "backups/tasks/restic_nas.yml"
    tasks = yaml.safe_load(path.read_text(encoding="utf-8"))
    names = [t["name"] for t in tasks]
    by_name = dict(zip(names, tasks, strict=True))
    text = path.read_text(encoding="utf-8")
    # the older weekly script is never referenced as something to write
    assert "restic-weekly" not in text
    # the env file is written only when the overlay names a repository AND
    # the file is absent or the role's own
    render = by_name["Render the env file (only when the role owns it; root only)"]
    assert render["when"] == "_restic_write_env | bool" and render["no_log"] is True
    decide = by_name["Decide whether the role may write the env file"]
    expr = decide["ansible.builtin.set_fact"]["_restic_write_env"]
    assert "restic_nas_repository" in expr and "_restic_env_marker.rc" in expr
    # the read-only probe checks modes and the repository, and hides values
    probe = by_name[
        "Read the env and password file as they are and probe the repository"
    ]
    assert probe["no_log"] is True
    script = probe["ansible.builtin.shell"]
    assert "restic cat config" in script and "= 600" in script
    assert "restic init" not in script
    for code in ("11", "12", "13", "14", "15"):
        assert (
            f"{code}:"
            in by_name[
                "The env file, the password file and the repository are as the leg needs"
            ]["ansible.builtin.fail"]["msg"]
        )
    # every role-owned path is checked before the first write of the script
    refuse = names.index("Refuse to replace a file the role did not write")
    assert refuse < names.index("Install the restic script")
    looked_at = " ".join(
        by_name["Look at the other paths the role would write"]["loop"]
    )
    for var in (
        "restic_nas_script_path",
        "restic_nas_unit_name",
        "restic_nas_log_file",
    ):
        assert var in looked_at
    # a systemd timer, not a crontab entry, read back after the apply
    assert not any("ansible.builtin.cron" in t for t in tasks)
    timer = by_name["Enable and start the timer"]["ansible.builtin.systemd"]
    assert timer["enabled"] is True and timer["state"] == "started"
    assert "Read the timer back" in names
    assert "Persistent=true" in _render_restic("restic-offsite.timer.j2")
    svc = _render_restic("restic-offsite.service.j2")
    assert "restic-offsite.sh" in svc and "precis-managed" in svc
    # defaults: empty overlay values, no address or live path in the files
    defaults = _restic_defaults()
    assert defaults["restic_nas_papers_paths"] == []
    assert defaults["restic_nas_repository"] == ""
    assert defaults["restic_nas_credentials"] == {}
    assert defaults["restic_nas_retention_dry_run"] is True
    assert str(defaults["restic_nas_script_path"]).endswith("restic-offsite.sh")
    for rel in ("tasks/restic_nas.yml", "defaults/main.yml", "templates/restic-env.j2"):
        body = (_ROLES / "backups" / rel).read_text(encoding="utf-8")
        assert re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", body) is None, rel
    play = yaml.safe_load(
        (_DEPLOY / "playbooks/11-backups.yml").read_text(encoding="utf-8")
    )
    nas = next(p for p in play if p["hosts"] == "nas_restic_hosts")
    assert nas["tasks"][0]["ansible.builtin.include_role"]["tasks_from"] == (
        "restic_nas"
    )


def _run_restic_leg(
    tmp_path: Path,
    *,
    archives: tuple[str, ...] = ("precis_prod_2026-12-08.tar.zst",),
    extra_files: tuple[str, ...] = (),
    repo_ok: bool = True,
    check_ok: bool = True,
    env_file: bool = True,
    papers: list[str] | None = None,
    env_text: str = "RESTIC_REPOSITORY=REPO\nRESTIC_PASSWORD=pw\n",
    dry_run_default: bool = True,
    args: tuple[str, ...] = (),
    state_files: dict[str, str] | None = None,
    **over: object,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    """Run the rendered NAS script against a stub `restic` that logs its argv."""
    botshome = tmp_path / "botshome"
    archive_dir = botshome / "backups" / "postgres"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate((*archives, *extra_files)):
        f = archive_dir / name
        f.write_text("x", encoding="utf-8")
        os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    for name, text in (state_files or {}).items():
        (state / name).write_text(text, encoding="utf-8")
    envf = tmp_path / "restic-env"
    pwfile = tmp_path / "pwfile"
    pwfile.write_text("pw", encoding="utf-8")
    if env_file:
        envf.write_text(env_text.replace("/pwfile", str(pwfile)), encoding="utf-8")
    script = tmp_path / "restic-offsite.sh"
    script.write_text(
        _render_restic(
            "restic-dbdump.sh.j2",
            restic_nas_env_file=str(envf),
            restic_nas_state_dir=str(state),
            restic_nas_retention_dry_run=dry_run_default,
            nas_nfs_export=str(botshome),
            restic_nas_papers_paths=papers or [],
            **over,
        ),
        encoding="utf-8",
    )
    log = tmp_path / "restic.log"
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "restic"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {shlex.quote(str(log))}\n'
        'case "$*" in\n'
        + (
            '  "cat config") echo "restic: Fatal: 401 unauthorized" >&2; exit 1 ;;\n'
            if not repo_ok
            else ""
        )
        + ("  check*) exit 1 ;;\n" if not check_ok else "")
        + "esac\nexit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["sh", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls, botshome / "backups"


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only shell script")
_DB_TAGS = "--tag pgdump --tag precis-offsite"


@_POSIX
def test_restic_leg_uploads_the_newest_verified_archive_only(tmp_path: Path) -> None:
    result, calls, backups = _run_restic_leg(
        tmp_path,
        archives=(
            "precis_prod_2026-12-07.tar.zst",
            "precis_prod_2026-12-09.tar.zst",
            "precis_prod_2026-12-08.tar.zst",
        ),
        # a temporary name, an empty file and a lookalike are never candidates
        extra_files=(
            "precis_prod_2026-12-10.tar.zst.tmp",
            "precis_prod_2026-12-10.tar.zst.part",
            "precis_prod_latest.tar.zst",
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "precis-managed" in result.stdout  # the role's marker in the log
    assert calls[0] == "cat config"
    backup = [c for c in calls if c.startswith("backup")]
    assert len(backup) == 1
    assert backup[0].startswith(f"backup {_DB_TAGS} ")
    assert backup[0].endswith("precis_prod_2026-12-09.tar.zst")
    assert (backups / "precis-offsite-db-ok").exists()
    assert not (backups / "precis-offsite-papers-ok").exists()


@_POSIX
def test_restic_leg_skips_an_archive_it_already_uploaded(tmp_path: Path) -> None:
    result, calls, _ = _run_restic_leg(
        tmp_path, state_files={"last-archive": "precis_prod_2026-12-08.tar.zst\n"}
    )
    assert result.returncode == 0 and calls == []
    empty, calls2, stamps = _run_restic_leg(tmp_path / "e", archives=())
    assert empty.returncode == 0 and calls2 == []
    assert not (stamps / "precis-offsite-db-ok").exists()


@_POSIX
def test_restic_leg_retention_is_a_dry_run_by_default(tmp_path: Path) -> None:
    result, calls, _ = _run_restic_leg(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    forget = [c for c in calls if c.startswith("forget")]
    assert forget == [
        "forget --dry-run --tag pgdump --group-by host "
        "--keep-daily 7 --keep-weekly 8 --keep-monthly 12"
    ]
    assert "DRY RUN" in result.stdout
    assert "prune" not in " ".join(calls)


@_POSIX
def test_restic_leg_real_retention_prunes_at_most_weekly(tmp_path: Path) -> None:
    result, calls, _ = _run_restic_leg(tmp_path, dry_run_default=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "forget --tag pgdump --group-by host --keep-daily 7 --keep-weekly 8 --keep-monthly 12"
        in calls
    )
    assert "prune" in calls
    # pruned an hour ago: forget again, no prune
    recent = str(int(time.time()) - 3600)
    again, calls2, _ = _run_restic_leg(
        tmp_path / "again",
        dry_run_default=False,
        state_files={"last-prune-epoch": recent},
    )
    assert again.returncode == 0
    assert any(c.startswith("forget --tag") for c in calls2)
    assert "prune" not in calls2


@_POSIX
def test_restic_leg_check_refreshes_the_heartbeat_only_when_it_passes(
    tmp_path: Path,
) -> None:
    ok, calls, backups = _run_restic_leg(tmp_path)
    assert ok.returncode == 0
    assert "check --read-data-subset=5%" in calls
    assert (backups / "restic-last-ok").exists()
    # not due again straight away
    fresh = str(int(time.time()))
    quiet, calls2, backups2 = _run_restic_leg(
        tmp_path / "q",
        state_files={"last-check-epoch": fresh},
        archives=("precis_prod_2026-12-08.tar.zst",),
    )
    assert quiet.returncode == 0
    assert not any(c.startswith("check") for c in calls2)
    assert not (backups2 / "restic-last-ok").exists()
    # a failing check: non-zero, and no heartbeat
    bad, _, backups3 = _run_restic_leg(tmp_path / "bad", check_ok=False)
    assert bad.returncode != 0
    assert not (backups3 / "restic-last-ok").exists()
    assert (backups3 / "precis-offsite-db-ok").exists()  # the backup itself stood


@_POSIX
def test_restic_leg_dry_run_argument_only_prints_retention(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    result, calls, backups = _run_restic_leg(
        tmp_path, args=("--dry-run",), papers=[str(corpus)], dry_run_default=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(c.startswith(("backup", "prune")) for c in calls)
    forgets = [c for c in calls if c.startswith("forget")]
    assert len(forgets) == 2 and all("--dry-run" in c for c in forgets)
    assert list(p.name for p in backups.iterdir()) == ["postgres"]


@_POSIX
def test_restic_leg_refuses_an_unreachable_repo_and_keeps_the_error(
    tmp_path: Path,
) -> None:
    result, calls, backups = _run_restic_leg(tmp_path, repo_ok=False)
    assert result.returncode == 1
    assert "REFUSING" in result.stderr and "401 unauthorized" in result.stderr
    assert not any(c.startswith(("backup", "init")) for c in calls)
    assert not (backups / "precis-offsite-db-ok").exists()


@_POSIX
def test_restic_leg_reads_the_env_file_without_writing_it(tmp_path: Path) -> None:
    result, _, _ = _run_restic_leg(tmp_path)
    assert result.returncode == 0
    envf = tmp_path / "restic-env"
    assert (
        envf.read_text(encoding="utf-8")
        == "RESTIC_REPOSITORY=REPO\nRESTIC_PASSWORD=pw\n"
    )
    # `set -a` exports a file that has no `export` words, as the NAS's may not
    ok, calls, _ = _run_restic_leg(
        tmp_path / "b", env_text="RESTIC_REPOSITORY=R\nRESTIC_PASSWORD_FILE=/pwfile\n"
    )
    assert ok.returncode == 0 and calls[0] == "cat config"


@_POSIX
def test_restic_leg_refuses_without_its_inputs(tmp_path: Path) -> None:
    missing, calls, _ = _run_restic_leg(tmp_path, env_file=False)
    assert missing.returncode == 1 and "env file" in missing.stderr and calls == []
    sub1 = tmp_path / "a"
    no_repo, _, _ = _run_restic_leg(sub1, env_text="RESTIC_PASSWORD=pw\n")
    assert no_repo.returncode == 1 and "RESTIC_REPOSITORY" in no_repo.stderr
    sub2 = tmp_path / "b"
    no_pw, _, _ = _run_restic_leg(sub2, env_text="RESTIC_REPOSITORY=R\n")
    assert no_pw.returncode == 1 and "password" in no_pw.stderr


@_POSIX
def test_restic_leg_papers_set_has_its_own_tag_stamp_and_daily_cadence(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    old = tmp_path / "older folder"
    old.mkdir()
    result, calls, stamps = _run_restic_leg(
        tmp_path, papers=[str(corpus), str(old)], archives=()
    )
    assert result.returncode == 0, result.stdout + result.stderr
    backups = [c for c in calls if c.startswith("backup")]
    assert len(backups) == 1
    assert backups[0].startswith("backup --tag papers --tag precis-offsite ")
    assert str(corpus) in backups[0] and str(old) in backups[0]
    assert any(c.startswith("forget --dry-run --tag papers ") for c in calls)
    assert (stamps / "precis-offsite-papers-ok").exists()
    assert not (stamps / "precis-offsite-db-ok").exists()
    today = time.strftime("%Y-%m-%d", time.gmtime())
    again, calls2, _ = _run_restic_leg(
        tmp_path / "again",
        papers=[str(corpus)],
        archives=(),
        state_files={"papers-last-day": today},
    )
    assert again.returncode == 0 and calls2 == []


@_POSIX
def test_restic_leg_papers_off_by_default_and_guarded(tmp_path: Path) -> None:
    off, calls, _ = _run_restic_leg(tmp_path, archives=())
    assert off.returncode == 0 and calls == []
    archive = tmp_path / "x" / "botshome" / "backups" / "postgres"
    archive.mkdir(parents=True)
    inside, calls2, _ = _run_restic_leg(
        tmp_path / "x", papers=[str(archive)], archives=()
    )
    assert inside.returncode == 1 and "dump archive" in inside.stderr and calls2 == []
    gone, calls3, _ = _run_restic_leg(
        tmp_path / "y", papers=[str(tmp_path / "nope")], archives=()
    )
    assert gone.returncode == 1 and "not a directory" in gone.stderr and calls3 == []


def test_pg_backup_dir_stamps_facts_backup_contract() -> None:
    # gr593053: `get(kind='job', id='/facts')` reads app_state backup.*
    # — the DB-node dir-dump leg is the only part of the chain that can
    # both measure the dump and reach the DB, so it writes the keys.
    out = _render("pg_backup_dir.sh.j2")
    assert "INSERT INTO app_state" in out
    for key in ("backup.last_run_at", "backup.last_size_bytes", "backup.last_kind"):
        assert key in out
    assert "ON CONFLICT (key) DO UPDATE" in out
    # A failed stamp must not fail a backup that already succeeded —
    # and it runs after the sync-ok write (never holds up the restic
    # leg) but before the local staging dir goes (it measures it).
    assert "if ! psql" in out
    assert "[WARN] app_state backup.* stamp failed" in out
    # the completed-run stamp (the failure record lives in the EXIT trap,
    # earlier in the file) runs after the sync-ok write, before staging goes
    sync_ok_at = out.index('> "${SYNC_OK}"')
    success_insert = out.index("INSERT INTO app_state", sync_ok_at)
    assert sync_ok_at < success_insert < out.rindex('rm -rf "${LOCAL_DUMP_DIR}"')


# ── The .prom drop dir is the dir node_exporter is pointed at (gr814304) ──


def _jinja() -> jinja2.Environment:
    return jinja2.Environment(undefined=jinja2.ChainableUndefined)


def test_backup_prom_dir_defaults_to_node_exporters_textfile_dir() -> None:
    # gr814304 review: the rendered BACKUP_PROM_DIR must equal the directory
    # the node_exporter role configures for the node's OS, or the failure
    # drop is written where nothing scrapes it. One variable carries it:
    # backups' backup_prom_dir defaults to node_exporter_textfile_dir, whose
    # per-OS value is what node_exporter is actually pointed at.
    for name in ("pg_backup.sh.j2", "pg_backup_dir.sh.j2"):
        src = (_ROLES / "backups" / "templates" / name).read_text(encoding="utf-8")
        assert 'BACKUP_PROM_DIR="{{ backup_prom_dir }}"' in src, name
        for literal in (
            "/opt/homebrew/var/node_exporter/textfile",
            "/var/lib/prometheus/node-exporter",
        ):
            assert literal not in src, f"{name} re-states the dir literal"

    env = _jinja()
    backup_defaults = yaml.safe_load(
        (_ROLES / "backups/defaults/main.yml").read_text(encoding="utf-8")
    )
    ne_defaults = yaml.safe_load(
        (_ROLES / "node_exporter/defaults/main.yml").read_text(encoding="utf-8")
    )
    expected = {
        "darwin": "/opt/homebrew/var/node_exporter/textfile",
        # group_vars' nas_restic_textfile_dir — the dir the Linux ARGS render
        # points the collector at for both the monitoring and data groups.
        "linux": "/var/lib/prometheus/node-exporter",
    }
    assert "node_exporter_textfile_dir" in backup_defaults["backup_prom_dir"]
    for os_family, want in expected.items():
        got = env.from_string(str(ne_defaults["node_exporter_textfile_dir"])).render(
            os_family=os_family
        )
        assert got == want, f"{os_family}: node_exporter configures {got!r}"
        # the backups-only fallback (node_exporter never applied) agrees
        prom = env.from_string(str(backup_defaults["backup_prom_dir"])).render(
            os_family=os_family
        )
        assert prom == want, f"{os_family}: the backup drop would land in {prom!r}"
    gv = yaml.safe_load((_DEPLOY / "group_vars/all.yml").read_text(encoding="utf-8"))
    assert gv["nas_restic_textfile_dir"] == expected["linux"]


def test_backups_role_provisions_the_prom_dir_for_pg_user() -> None:
    # gr814304 review: the cron runs as pg_user, so the role itself must make
    # the dir exist and be writable by it — node_exporter's own dir task only
    # fires for its colima/overlay metrics.
    tasks = yaml.safe_load(
        (_ROLES / "backups/tasks/main.yml").read_text(encoding="utf-8")
    )
    (dir_task,) = [
        t
        for t in tasks
        if (t.get("ansible.builtin.file") or {}).get("path") == "{{ backup_prom_dir }}"
    ]
    f = dir_task["ansible.builtin.file"]
    assert f["state"] == "directory"
    assert f["owner"] == "{{ pg_user }}"

    # macOS: the role also points node_exporter's args at the dir — the
    # colima/overlay gates that write this flag on other hosts may both be
    # off on the data node, leaving the drop unscraped.
    (args_task,) = [
        t
        for t in tasks
        if "textfile.directory" in str(t.get("ansible.builtin.lineinfile", ""))
    ]
    assert args_task["when"] == 'os_family == "darwin"'
    li = args_task["ansible.builtin.lineinfile"]
    assert "node_exporter_args_file" in li["path"]
    assert li["line"] == "--collector.textfile.directory={{ backup_prom_dir }}"
    assert args_task.get("notify") == "restart node_exporter"
    # ...and a backups-only run still has a handler that resolves the notify
    handlers = yaml.safe_load(
        (_ROLES / "backups/handlers/main.yml").read_text(encoding="utf-8")
    )
    assert any(h.get("listen") == "restart node_exporter" for h in handlers), (
        "no restart node_exporter listener in the backups role"
    )

    # Linux: the flag lives in the rendered /etc/default instead — the
    # node_exporter role's ARGS template adds it for the data group.
    args_template = (
        _ROLES / "node_exporter/templates/prometheus-node-exporter.default.j2"
    ).read_text(encoding="utf-8")
    rendered = (
        _jinja()
        .from_string(args_template)
        .render(
            ansible_managed="x",
            node_exporter_extra_args=[],
            node_exporter_fs_mount_exclude="^/proc$",
            node_exporter_textfile_dir="/var/lib/prometheus/node-exporter",
            group_names=["data"],
        )
    )
    assert (
        "--collector.textfile.directory=/var/lib/prometheus/node-exporter" in rendered
    )


def test_pg_backup_dir_slot_outside_the_backup_window() -> None:
    # The cron slot must stay clear of the nightly backup window (00:30–04:30
    # UTC by default, read from the same defaults file) and of the optional
    # 03:00 reboot; the defaults file is the single source the task consumes.
    defaults = (_ROLES / "backups/defaults/main.yml").read_text(encoding="utf-8")
    for key in (
        "pg_backup_dir_cron_hour",
        "pg_backup_dir_cron_minute",
        "pg_backup_dir_enabled",
    ):
        assert f"\n{key}:" in defaults, f"defaults/main.yml lacks {key}"

    tasks = (_ROLES / "backups/tasks/main.yml").read_text(encoding="utf-8")
    cron = tasks.split('name: "pg_dump dir backup to dbbackup"', 1)[1].split(
        "become:", 1
    )[0]
    assert "{{ pg_backup_dir_cron_minute }}" in cron
    assert "{{ pg_backup_dir_cron_hour }}" in cron

    hour_m = re.search(r"\npg_backup_dir_cron_hour: *\"?(\d+)", defaults)
    minute_m = re.search(r"\npg_backup_dir_cron_minute: *\"?(\d+)", defaults)
    assert hour_m and minute_m
    hour, minute = int(hour_m.group(1)), int(minute_m.group(1))
    bounds = []
    for key in ("backup_window_start_utc", "backup_window_end_utc"):
        m = re.search(rf'\n{key}: "(\d{{2}}):(\d{{2}})"', defaults)
        assert m, f"defaults/main.yml lacks {key}"
        bounds.append(int(m.group(1)) * 60 + int(m.group(2)))
    start, end = bounds
    assert (start, end) == (30, 270), "window moved: update the 00:30–04:30 prose"
    slot = hour * 60 + minute
    inside = start <= slot < end if start <= end else (slot >= start or slot < end)
    assert not inside and hour != 3, (
        f"dir-dump slot {hour:02d}:{minute:02d} falls inside "
        f"{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d} UTC "
        "or the 03:00 reboot hour"
    )
