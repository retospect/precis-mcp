"""``restore_test.sh.j2``: clean up on ANY exit, never drop the live DB.

gripe 496659: the script ran ``set -euo pipefail`` with no trap, so the
~03:00Z nightly reboot killed ``nice -n 19 pg_restore -j1`` mid-HNSW-build
(>21 h on ~50 GB ``chunk_embeddings``) and the abort skipped the final
``dropdb`` — ~43 GB of ``precis_prod_restore_test`` stranded every week since
2026-08-17.

The fix, pinned here:

* an ``EXIT`` trap drops the scratch DB and scratch dir on every exit;
* every ``dropdb`` goes through ``restore_test_drop``, which refuses (nonzero,
  drops nothing) the live DB name and any name outside the scratch prefix —
  no glob or stray ``TEST_DB`` expansion can reach the live DB;
* the restore runs ``-j4`` un-niced and filters the vector HNSW indexes out
  of the pg_restore TOC — the test validates the dump, not the ANN index.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import jinja2
import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shipped bash scripts are POSIX-only"
)

_TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / "deploy"
    / "roles"
    / "backups"
    / "templates"
    / "restore_test.sh.j2"
)

_VARS: dict[str, object] = {
    "ansible_managed": "managed",
    "shared_mount": "/mnt/cluster",
    "host_local_root": "/var/local",
    "nas_root": "/nas",
    "os_family": "linux",
    "pg_user": "postgres",
}


def _render(**extra: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["bool"] = bool
    return env.from_string(_TEMPLATE.read_text(encoding="utf-8")).render(
        **{**_VARS, **extra}
    )


def _fn(rendered: str, name: str) -> str:
    """One ``name() { ... }`` definition, verbatim, from the rendered script."""
    _, sep, rest = rendered.partition(f"{name}() {{")
    assert sep, f"{name}() not found in rendered script"
    body = rest.split("\n}", 1)[0]
    return f"{name}() {{{body}\n}}"


def _bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


# ── render-level pins ──────────────────────────────────────────────────────


def test_exit_trap_and_guard_render() -> None:
    out = _render()
    assert "trap on_exit EXIT" in out
    assert "restore_test_drop() {" in out
    # The guard checks the live name AND the scratch prefix, in that order.
    assert 'if [ "${db}" = "${LIVE_DB}" ]' in out
    assert '"${TEST_DB_PREFIX}"*) ;;' in out
    # on_exit drops through the guard; a failed drop warns (naming the
    # scratch DB) rather than hiding behind a silent || true.
    assert 'if ! restore_test_drop "${TEST_DB}"' in out
    assert "WARNING: cleanup could not drop scratch DB" in out


def test_every_dropdb_goes_through_the_guard() -> None:
    """Exactly one ``dropdb`` invocation exists — inside the guard. The stale-
    DB drop and the EXIT-trap drop both call ``restore_test_drop``, so editing
    in a second bare dropdb (the 43 GB-leak shape) reddens here."""
    out = _render()
    for flag in (True, False):
        body = _render(pg_backup_local_keep_verified_only=flag)
        assert body.count("dropdb -U") == 1
        assert 'dropdb -U "${PG_USER}" --if-exists "${db}"' in body
    assert out.count("restore_test_drop") >= 3  # def + stale-drop + trap call


def test_restore_is_parallel_unniced_and_hnsw_free() -> None:
    out = _render()
    assert "nice " not in out
    assert "-j4" in out and "-L " in out
    # The TOC filter drops HNSW index entries only, and logs each skip.
    assert "pg_restore -l" in out
    assert "INDEX [^ ]+ [^ ]*hnsw" in out
    assert "toc.skip" in out
    assert "Restore test skips these HNSW index entries:" in out


# ── the guard, run for real in bash with dropdb stubbed ────────────────────

_GUARD_HARNESS = """
set -u
DROP_LOG="{log}"
dropdb() {{ printf '%s\\n' "$*" >> "${{DROP_LOG}}"; }}
PG_USER="pg"
TEST_DB_PREFIX="precis_prod_restore_test"
TEST_DB="${{TEST_DB_PREFIX}}"
LIVE_DB="precis_prod"
{fn}
"""


def _guard(tmp_path: Path, call: str) -> tuple[subprocess.CompletedProcess[str], str]:
    log = tmp_path / "drop.log"
    fn = _fn(_render(), "restore_test_drop")
    script = _GUARD_HARNESS.format(log=log, fn=fn) + f"\n{call}\n"
    r = _bash(script)
    dropped = log.read_text(encoding="utf-8") if log.exists() else ""
    return r, dropped


def test_guard_refuses_the_live_db_name(tmp_path: Path) -> None:
    r, dropped = _guard(tmp_path, 'restore_test_drop "precis_prod"')
    assert r.returncode != 0 and dropped == ""
    assert "REFUSING" in r.stderr


def test_guard_refuses_live_name_via_test_db_variable(tmp_path: Path) -> None:
    """No expansion path: even if TEST_DB itself were corrupted to the live
    name, the trap's call still refuses."""
    r, dropped = _guard(tmp_path, 'TEST_DB="precis_prod"; restore_test_drop')
    assert r.returncode != 0 and dropped == ""


def test_guard_refuses_off_prefix_names(tmp_path: Path) -> None:
    for name in ("postgres", "precis_prod_restore", "", "precis_prod_evil"):
        call = f'restore_test_drop "{name}"' if name else "TEST_DB= restore_test_drop"
        r, dropped = _guard(tmp_path, call)
        assert r.returncode != 0, f"{name!r} unexpectedly accepted"
        assert dropped == "", f"{name!r} reached dropdb: {dropped}"


def test_guard_drops_the_scratch_name(tmp_path: Path) -> None:
    r, dropped = _guard(tmp_path, 'restore_test_drop "precis_prod_restore_test"')
    assert r.returncode == 0, r.stderr
    assert dropped == "-U pg --if-exists precis_prod_restore_test\n"


def test_on_exit_drops_scratch_db_and_removes_scratch_dir(tmp_path: Path) -> None:
    """The trap composition: scratch dir under BACKUP_DIR is removed, the
    scratch DB is dropped through the guard."""
    rendered = _render()
    scratch = tmp_path / "backups" / "postgres" / "restore_test_abc123"
    scratch.mkdir(parents=True)
    log = tmp_path / "drop.log"
    script = (
        _GUARD_HARNESS.format(
            log=log,
            fn=_fn(rendered, "restore_test_drop") + "\n" + _fn(rendered, "on_exit"),
        )
        + f'\nBACKUP_DIR="{scratch.parent}"'
        + f'\nSCRATCH_DIR="{scratch}"'
        + "\non_exit\n"
    )
    r = _bash(script)
    assert r.returncode == 0, r.stderr
    assert not scratch.exists()
    assert "precis_prod_restore_test" in log.read_text(encoding="utf-8")


def test_on_exit_warns_but_keeps_status_when_drop_fails(tmp_path: Path) -> None:
    """dropdb failing in the trap (e.g. active connections at SIGTERM) must
    surface a one-line warning naming the scratch DB — and NOT change the
    script's exit status."""
    rendered = _render()
    scratch = tmp_path / "backups" / "postgres" / "restore_test_abc123"
    scratch.mkdir(parents=True)
    script = (
        "set -u\n"
        "dropdb() { return 1; }\n"
        'PG_USER="pg"\n'
        'TEST_DB_PREFIX="precis_prod_restore_test"\n'
        'TEST_DB="${TEST_DB_PREFIX}"\n'
        'LIVE_DB="precis_prod"\n'
        f'BACKUP_DIR="{scratch.parent}"\n'
        f'SCRATCH_DIR="{scratch}"\n'
        + _fn(rendered, "restore_test_drop")
        + "\n"
        + _fn(rendered, "on_exit")
        + "\non_exit\n"
    )
    r = _bash(script)
    assert r.returncode == 0
    assert "WARNING" in r.stderr and "precis_prod_restore_test" in r.stderr
    assert not scratch.exists()


_TOC_SAMPLE = (
    "215; 1259 16396 TABLE public chunks postgres\n"
    "300; 0 0 INDEX public chunks_keywords_gin postgres\n"
    "3446; 0 0 INDEX public chunk_embeddings_vec_hnsw_idx postgres\n"
    "3450; 0 0 INDEX public tag_embeddings_vector_hnsw postgres\n"
    "400; 0 0 CONSTRAINT public chunks_pkey postgres\n"
)


def test_toc_filter_drops_hnsw_keeps_rest(tmp_path: Path) -> None:
    """Drive the real grep pipeline on a synthetic pg_restore -l listing."""
    out = _render()
    grep_line = next(ln for ln in out.splitlines() if "grep -vE" in ln)
    # The rendered line is `| grep -vE '<pattern>' \`; pull out the pattern.
    pattern = grep_line.split("grep -vE ", 1)[1].strip().split("'")[1]
    toc = tmp_path / "toc"
    toc.write_text(_TOC_SAMPLE, encoding="utf-8")
    r = _bash(f"grep -vE '{pattern}' '{toc}'")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert len(lines) == 3
    assert all("hnsw" not in ln for ln in lines)
    assert any("chunks_keywords_gin" in ln for ln in lines)
    assert any("CONSTRAINT" in ln for ln in lines)


def test_skip_block_logs_each_excluded_index_by_name(tmp_path: Path) -> None:
    """Drive the rendered skip block verbatim, with pg_restore stubbed to
    emit a synthetic TOC: every hnsw entry is echoed to the log and removed
    from toc.list, the rest is kept."""
    out = _render()
    start = out.index('pg_restore -l "${LATEST_DUMP}" > "${SCRATCH_DIR}/toc.full"')
    end = out.index('> "${SCRATCH_DIR}/toc.list"') + len('> "${SCRATCH_DIR}/toc.list"')
    block = out[start:end]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    toc = tmp_path / "toc"
    toc.write_text(_TOC_SAMPLE, encoding="utf-8")
    script = f"""
set -euo pipefail
SCRATCH_DIR="{scratch}"
pg_restore() {{ cat "{toc}"; }}
LATEST_DUMP="stub"
{block}
"""
    r = _bash(script)
    assert r.returncode == 0, r.stderr
    assert "Restore test skips these HNSW index entries:" in r.stdout
    assert "chunk_embeddings_vec_hnsw_idx" in r.stdout
    assert "tag_embeddings_vector_hnsw" in r.stdout
    kept = (scratch / "toc.list").read_text(encoding="utf-8")
    assert "hnsw" not in kept and "chunks_keywords_gin" in kept


def test_skip_block_with_no_hnsw_indexes_is_quiet(tmp_path: Path) -> None:
    """No hnsw entries → nothing logged, toc.list equals the full TOC."""
    out = _render()
    start = out.index('pg_restore -l "${LATEST_DUMP}" > "${SCRATCH_DIR}/toc.full"')
    end = out.index('> "${SCRATCH_DIR}/toc.list"') + len('> "${SCRATCH_DIR}/toc.list"')
    block = out[start:end]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    toc = tmp_path / "toc"
    toc.write_text(
        "215; 1259 16396 TABLE public chunks postgres\n"
        "300; 0 0 INDEX public chunks_keywords_gin postgres\n",
        encoding="utf-8",
    )
    script = f"""
set -euo pipefail
SCRATCH_DIR="{scratch}"
pg_restore() {{ cat "{toc}"; }}
LATEST_DUMP="stub"
{block}
"""
    r = _bash(script)
    assert r.returncode == 0, r.stderr
    assert "skips" not in r.stdout
    kept = (scratch / "toc.list").read_text(encoding="utf-8")
    assert "chunks_keywords_gin" in kept


# ── the space check, run for real in bash with psql and df stubbed ─────────

_GIB_KB = 1024 * 1024

_SPACE_HARNESS = """
set -u
PG_USER="pg"
LIVE_DB="precis_prod"
RESTORE_RESERVE_GB={reserve}
psql() {{
    case "$*" in
        *data_directory*) {data_dir_cmd} ;;
        *) {size_cmd} ;;
    esac
}}
df() {{ {df_cmd}; }}
{fn}
restore_test_space_check
"""


def _space(
    *,
    need_gib: int | None = 90,
    avail_gib: int | None = 120,
    reserve: int = 20,
    size_cmd: str | None = None,
    data_dir_cmd: str = "echo /pgdata",
) -> subprocess.CompletedProcess[str]:
    if size_cmd is None:
        size_cmd = f"echo {need_gib * _GIB_KB}" if need_gib is not None else "return 1"
    df_cmd = (
        "printf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
        f"/dev/x 1 1 {avail_gib * _GIB_KB} 1%% /\\n'"
        if avail_gib is not None
        else "return 1"
    )
    return _bash(
        _SPACE_HARNESS.format(
            reserve=reserve,
            size_cmd=size_cmd,
            data_dir_cmd=data_dir_cmd,
            df_cmd=df_cmd,
            fn=_fn(_render(), "restore_test_space_check"),
        )
    )


def test_space_check_passes_when_the_copy_and_the_reserve_fit() -> None:
    r = _space(need_gib=90, avail_gib=120)
    assert r.returncode == 0, r.stderr
    assert "Space check OK" in r.stdout
    assert "~90GB plus a 20GB reserve, 120GB free on /pgdata" in r.stdout


def test_space_check_refuses_the_2026_11_28_shape() -> None:
    """146 GiB live DB minus 56 GiB of HNSW = 90 GiB to restore, 62 GiB free:
    the run that would have filled the volume again (gr807802)."""
    r = _space(need_gib=90, avail_gib=62)
    assert r.returncode != 0
    assert "SKIPPING restore to keep the live DB writable" in r.stderr
    assert "only 62GB free on /pgdata" in r.stderr


def test_space_check_counts_the_reserve() -> None:
    assert _space(need_gib=90, avail_gib=110).returncode == 0  # exactly enough
    assert _space(need_gib=90, avail_gib=109).returncode != 0  # reserve short
    assert _space(need_gib=90, avail_gib=95, reserve=5).returncode == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"need_gib": None},  # the size query failed
        {"size_cmd": "printf '94371840\\nTime: 3.1 ms\\n'"},  # psqlrc noise
        {"size_cmd": "echo ''"},
        {"avail_gib": None},  # df failed
        {"data_dir_cmd": "return 1"},  # no data directory to measure
    ],
)
def test_space_check_refuses_what_it_cannot_measure(kwargs: dict[str, Any]) -> None:
    r = _space(**kwargs)
    assert r.returncode != 0
    assert "cannot size the restore" in r.stderr
    assert "SKIPPING restore" in r.stderr


def test_space_check_runs_after_the_stale_drop_and_before_createdb() -> None:
    for flag in (True, False):
        out = _render(pg_backup_local_keep_verified_only=flag)
        stale_drop = out.index('\nrestore_test_drop "${TEST_DB}"\n')
        check = out.index("\nrestore_test_space_check\n")
        create = out.index("\ncreatedb -U")
        assert stale_drop < check < create
        assert "set -euo pipefail" in out  # the bare call aborts the script


def test_space_check_reserve_is_configurable() -> None:
    assert "RESTORE_RESERVE_GB=20\n" in _render()
    assert "RESTORE_RESERVE_GB=35\n" in _render(restore_test_reserve_gb=35)


# ── the NAS-archive branch, run end to end with the tools stubbed (gr750240) ──

_GB = 1024 * 1024  # KB per GB

_STUBS = {
    "df": """printf "Filesystem 1024-blocks Used Available Capacity Mounted\\n"
printf "fake %s 0 %s 0%% /\\n" "$TEST_AVAIL_KB" "$TEST_AVAIL_KB\"""",
    "du": """for last; do :; done
if [ -f "$last.kb" ]; then printf "%s\\t%s\\n" "$(cat "$last.kb")" "$last"
else printf "1\\t%s\\n" "$last"; fi""",
    "zstd": 'echo "zstd $*" >> "$TEST_LOG"; cat',
    # the fake archive body is "dump <dirname>" (or "notoc <dirname>")
    "tar": """read -r kind name
echo "tar-x $name" >> "$TEST_LOG"
for a; do dest="$a"; done
mkdir -p "$dest/$name"
[ "$kind" = notoc ] || printf "toc\\n" > "$dest/$name/toc.dat\"""",
    "pg_restore": """case "$1" in
    -l) printf "215; 1259 16396 TABLE public chunks postgres\\n" ;;
    *) for a; do last="$a"; done; echo "pg_restore ${last##*/}" >> "$TEST_LOG" ;;
esac""",
    # the guard's size reads: net of HNSW answers TEST_DB_NET_BYTES, the full
    # pg_database_size TEST_DB_BYTES ("fail": exit 2)
    "psql": """case "$*" in
    # gr807802's space check: the net size in KB, then the data directory
    # (the df stub reports TEST_AVAIL_KB for any path).
    *current_database*)
        case "$TEST_DB_NET_BYTES" in
            '' | *[!0-9]*) echo 0 ;;
            *) echo $(( TEST_DB_NET_BYTES / 1024 )) ;;
        esac ;;
    *data_directory*) echo /var/lib/postgresql/data ;;
    *hnsw*)
        echo "psql-net $*" >> "$TEST_LOG"
        [ "$TEST_DB_NET_BYTES" != fail ] || exit 2
        echo "$TEST_DB_NET_BYTES" ;;
    *pg_database_size*)
        echo "psql-size $*" >> "$TEST_LOG"
        [ "$TEST_DB_BYTES" != fail ] || exit 2
        echo "$TEST_DB_BYTES" ;;
    *"SELECT count(*) FROM public."*)
        query=${!#}
        table=${query##*public.}
        echo "count $*" >> "$TEST_LOG"
        case "$table:$TEST_EMPTY_TABLE:$TEST_MISSING_TABLE" in
            "$TEST_EMPTY_TABLE":*) echo 0 ;;
            "$TEST_MISSING_TABLE":*) exit 1 ;;
            refs:*) echo 100 ;;
            chunks:*) echo 200 ;;
            chunk_embeddings:*) echo 300 ;;
            *) exit 2 ;;
        esac ;;
    *) echo 300 ;;
esac""",
    "createdb": 'echo "createdb $*" >> "$TEST_LOG"',
    "dropdb": 'echo "dropdb $*" >> "$TEST_LOG"',
    "logger": 'echo "logger $*" >> "$TEST_LOG"',
}


def _run_restore(
    tmp_path: Path,
    *,
    archives: dict[str, tuple[str, int]],
    avail_gb: int = 500,
    last_dump_kb: int | None = None,
    mtimes_reversed: bool = False,
    db_bytes: str = "0",
    net_bytes: str | None = None,
    empty_table: str = "",
    missing_table: str = "",
) -> tuple[subprocess.CompletedProcess[str], Path, str]:
    """``archives``: NAS file name -> (body, size in KB the stub ``du`` reports).
    ``db_bytes`` is what the full live DB size read returns, ``net_bytes`` the
    read net of HNSW indexes (default: the same); "fail": psql exits 2.
    Returns the result, the local backups dir and the stub-call log."""
    backup = tmp_path / "local" / "backups" / "postgres"
    backup.mkdir(parents=True)
    nas = tmp_path / "nas" / "backups" / "postgres"
    nas.mkdir(parents=True)
    for i, (name, (body, kb)) in enumerate(sorted(archives.items())):
        (nas / name).write_text(body, encoding="utf-8")
        (nas / f"{name}.kb").write_text(f"{kb}\n", encoding="utf-8")
        if mtimes_reversed:  # the oldest name carries the newest mtime
            stamp = 2_000_000_000 - i * 3600
            os.utime(nas / name, (stamp, stamp))
    if last_dump_kb is not None:
        (backup / ".last_dump_kb").write_text(f"{last_dump_kb}\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in _STUBS.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls.log"
    script = tmp_path / "restore_test.sh"
    script.write_text(
        _render(
            host_local_root=str(tmp_path / "local"),
            nas_root=str(tmp_path / "nas"),
            pg_backup_local_keep_verified_only=True,
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        ["bash", str(script)],
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
            "TEST_AVAIL_KB": str(avail_gb * _GB),
            "TEST_LOG": str(log),
            "TEST_DB_BYTES": db_bytes,
            "TEST_DB_NET_BYTES": db_bytes if net_bytes is None else net_bytes,
            "TEST_EMPTY_TABLE": empty_table,
            "TEST_MISSING_TABLE": missing_table,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return r, backup, log.read_text(encoding="utf-8") if log.exists() else ""


def _scratch_dirs(backup: Path) -> list[Path]:
    return list(backup.glob("restore_test_*"))


def test_restore_from_the_newest_archive_by_name(tmp_path: Path) -> None:
    # Not by mtime, never a .partial, never an empty file.
    r, backup, log = _run_restore(
        tmp_path,
        archives={
            "precis_prod_2026-11-20.tar.zst": ("dump precis_prod_20261120_033000", 1),
            "precis_prod_2026-11-21.tar.zst": ("dump precis_prod_20261121_033000", 1),
            "precis_prod_2026-11-22.tar.zst.partial.7": ("dump partial", 1),
            "precis_prod_2026-11-23.tar.zst": ("", 1),
        },
        mtimes_reversed=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Extracting " in r.stdout and "precis_prod_2026-11-21.tar.zst" in r.stdout
    assert "tar-x precis_prod_20261121_033000" in log
    assert "pg_restore precis_prod_20261121_033000" in log
    passed = r.stdout.index("Restore test PASSED.")
    for table, count in (("refs", 100), ("chunks", 200), ("chunk_embeddings", 300)):
        assert r.stdout.index(f"Restored {table} rows: {count} (") < passed
        query = (
            "count -X -U postgres -d precis_prod_restore_test "
            f"-tAc SELECT count(*) FROM public.{table}"
        )
        assert log.index("pg_restore precis_prod_20261121_033000") < log.index(query)
        assert log.index(query) < log.rindex("dropdb ")
    assert _scratch_dirs(backup) == []  # the trap removed the extraction


@pytest.mark.parametrize("missing", [False, True])
def test_restore_fails_for_empty_or_missing_table(
    tmp_path: Path, *, missing: bool
) -> None:
    r, backup, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 1)},
        empty_table="" if missing else "refs",
        missing_table="refs" if missing else "",
    )
    assert r.returncode == 1
    if missing:
        assert "ERROR: could not count restored public.refs" in r.stderr
    else:
        assert "Restored refs rows: 0 (" in r.stdout
        assert "ERROR: restored public.refs is empty" in r.stderr
    assert "Restored chunk_embeddings rows: 300 (" in r.stdout
    assert "Restore test FAILED." in r.stderr
    assert "Restore test PASSED." not in r.stdout
    assert log.rindex("dropdb ") > log.index("FROM public.chunk_embeddings")
    assert _scratch_dirs(backup) == []


def test_restore_guard_skips_before_extracting_when_short(tmp_path: Path) -> None:
    # 50 GB free < 25 + the 35 GB archive: nothing extracted, nothing restored.
    r, backup, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 35 * _GB)},
        avail_gb=50,
    )
    assert r.returncode == 1
    assert "only 50GB free" in r.stdout and "(< 60GB required" in r.stdout
    assert "SKIPPING restore test" in r.stdout
    assert "logger -t restore-test ABORT: 50GB free < 60GB required" in log
    assert "tar-x" not in log and "pg_restore" not in log and "createdb" not in log
    assert _scratch_dirs(backup) == []


def test_restore_guard_uses_the_recorded_dump_size_when_larger(tmp_path: Path) -> None:
    # The archive reads 30 GB but the last dump dir was 40: 64 free < 25 + 40.
    r, _, log = _run_restore(
        tmp_path / "short",
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=64,
        last_dump_kb=40 * _GB,
    )
    assert r.returncode == 1
    assert "(< 65GB required: 25GB + extracted dump 40GB + restored DB 0GB)" in r.stdout
    assert "tar-x" not in log
    r, _, log = _run_restore(
        tmp_path / "ok",
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=65,
        last_dump_kb=40 * _GB,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tar-x precis_prod_x" in log
    assert "Restore test PASSED." in r.stdout


_DB_40GB = str(40 * _GB * 1024)  # bytes


def test_restore_guard_budgets_the_restored_db_and_skips_when_short(
    tmp_path: Path,
) -> None:
    # 25 floor + 30 extracted + 40 live DB = 95 GB; 94 free skips before any
    # extraction, though 94 would cover the floor and the extraction alone.
    r, backup, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=94,
        db_bytes=_DB_40GB,
    )
    assert r.returncode == 1
    assert (
        "(< 95GB required: 25GB + extracted dump 30GB + restored DB 40GB)" in r.stdout
    )
    assert "SKIPPING restore test" in r.stdout
    assert "logger -t restore-test ABORT: 94GB free < 95GB required" in log
    # the live DB's own size net of HNSW, read with -X (no ~/.psqlrc); no
    # fallback read needed
    assert "psql-net -X -U postgres -d precis_prod -tAc" in log
    assert "pg_database_size('precis_prod')" in log
    assert "psql-size" not in log
    assert "tar-x" not in log and "createdb" not in log
    assert _scratch_dirs(backup) == []


def test_restore_guard_runs_when_the_restored_db_fits(tmp_path: Path) -> None:
    r, _, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=95,
        db_bytes=_DB_40GB,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tar-x precis_prod_x" in log
    assert "Restore test PASSED." in r.stdout


_DB_140GB = str(140 * _GB * 1024)
_DB_90GB = str(90 * _GB * 1024)


def test_restore_guard_leaves_the_skipped_hnsw_indexes_out(tmp_path: Path) -> None:
    # A 140 GB live DB of which 50 GB is HNSW: the restore skips those
    # indexes, so the budget is 25 + 30 + 90 = 145 GB, not 195.
    r, _, log = _run_restore(
        tmp_path / "short",
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=144,
        db_bytes=_DB_140GB,
        net_bytes=_DB_90GB,
    )
    assert r.returncode == 1
    assert (
        "(< 145GB required: 25GB + extracted dump 30GB + restored DB 90GB)" in r.stdout
    )
    (net_call,) = [ln for ln in log.splitlines() if ln.startswith("psql-net ")]
    assert "pg_database_size('precis_prod') - coalesce((SELECT sum(" in net_call
    assert "pg_relation_size(i.indexrelid)" in net_call
    assert "JOIN pg_am a ON a.oid = c.relam WHERE a.amname = 'hnsw'" in net_call
    r, _, log = _run_restore(
        tmp_path / "ok",
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=145,
        db_bytes=_DB_140GB,
        net_bytes=_DB_90GB,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Restore test PASSED." in r.stdout


def test_restore_guard_falls_back_on_the_full_db_size(tmp_path: Path) -> None:
    # The net-of-HNSW read fails: the full 140 GB is budgeted instead.
    r, _, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 30 * _GB)},
        avail_gb=150,
        db_bytes=_DB_140GB,
        net_bytes="fail",
    )
    assert r.returncode == 1
    assert "WARN: could not read the HNSW index sizes" in r.stdout
    assert "+ restored DB 140GB)" in r.stdout
    assert "psql-size " in log and "tar-x" not in log


@pytest.mark.parametrize("db_bytes", ["fail", "", "ERROR: boom"])
def test_restore_guard_skips_when_the_db_size_cannot_be_read(
    tmp_path: Path, db_bytes: str
) -> None:
    r, backup, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("dump precis_prod_x", 1)},
        db_bytes=db_bytes,
    )
    assert r.returncode == 1
    assert "could not read pg_database_size('precis_prod')" in r.stdout
    assert "SKIPPING restore test" in r.stdout
    assert "logger -t restore-test ABORT: could not read the size of precis_prod" in log
    assert "tar-x" not in log and "createdb" not in log
    assert _scratch_dirs(backup) == []


def test_restore_without_any_archive_fails_loudly(tmp_path: Path) -> None:
    r, backup, log = _run_restore(tmp_path, archives={})
    assert r.returncode == 1
    assert "No precis_prod archive found" in r.stdout
    assert "createdb" not in log
    assert _scratch_dirs(backup) == []


def test_restore_refuses_an_archive_without_toc(tmp_path: Path) -> None:
    r, backup, log = _run_restore(
        tmp_path,
        archives={"precis_prod_2026-11-21.tar.zst": ("notoc precis_prod_x", 1)},
    )
    assert r.returncode == 1
    assert "holds no toc.dat" in r.stdout
    assert "createdb" not in log
    assert _scratch_dirs(backup) == []
