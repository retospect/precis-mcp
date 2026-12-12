"""End to end: archive, base backup, cut stream, restore to a point in time.

A throwaway Postgres cluster in a temp dir archives through the rendered
``wal_archive_recv.sh`` (the ssh hop is replaced by a direct call; the
receiver sees the same stdin and ``SSH_ORIGINAL_COMMAND``). The rendered
``pg_basebackup.sh`` takes a base. One segment's first delivery is cut in
half, as a dying ssh client would leave it: the receiver must refuse it and
Postgres' retry must archive the whole segment. Then the base plus the
archive are restored into a second data dir with ``recovery_target_time``
between two markers: the first marker is there, the second is not.

Needs Postgres server binaries of the production major (17): set
``PRECIS_PITR_PG_BIN`` to their directory (for example the Homebrew
``postgresql@17/bin`` on the proof Mac). Without it the test skips; the
gate image has no server binaries. Uses the real ``zstd`` when it is on
PATH, else a pass-through stand-in. docs/runbooks/wal-archiving.md, "The
point-in-time proof".
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.test_deploy_wal_archive import _pitr, _render_script

_PG_BIN = os.environ.get("PRECIS_PITR_PG_BIN", "")
_NEEDED = ("initdb", "pg_ctl", "pg_basebackup", "psql", "postgres")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32"
    or not _PG_BIN
    or not all((Path(_PG_BIN) / b).exists() for b in _NEEDED),
    reason="set PRECIS_PITR_PG_BIN to a Postgres 17 server bin dir",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _bin_dir(tmp_path: Path) -> Path:
    """stat reads <dir>/.fake_dev (the archive looks mounted); zstd is the
    real one when present."""
    b = tmp_path / "bin"
    b.mkdir()
    (b / "stat").write_text(
        "#!/bin/bash\nfor last; do :; done\n"
        'if [ -f "$last/.fake_dev" ]; then cat "$last/.fake_dev"; else echo 1; fi\n',
        encoding="utf-8",
    )
    if shutil.which("zstd") is None:
        (b / "zstd").write_text(
            "#!/bin/bash\nmode=c\n"
            'for a; do case "$a" in -t*) mode=t ;; -d*) mode=d ;; esac; done\n'
            'if [ "$mode" = t ]; then cat > /dev/null; else cat; fi\n',
            encoding="utf-8",
        )
    for p in b.iterdir():
        p.chmod(0o755)
    return b


class _Cluster:
    def __init__(self, data: Path, port: int, sock: Path, env: dict[str, str]):
        self.data, self.port, self.sock, self.env = data, port, sock, env

    def ctl(self, *args: str) -> None:
        subprocess.run(
            [f"{_PG_BIN}/pg_ctl", "-D", str(self.data), "-w", "-t", "60", *args],
            env=self.env,
            check=True,
            capture_output=True,
        )

    def sql(self, q: str, db: str = "postgres") -> str:
        r = subprocess.run(
            [
                f"{_PG_BIN}/psql",
                "-h",
                str(self.sock),
                "-p",
                str(self.port),
                "-d",
                db,
                "-AtX",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                q,
            ],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return r.stdout.strip()


def _wait(pred: Callable[[], bool], what: str, timeout: float = 120) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


def test_pitr_with_a_cut_stream_retries_and_restores_to_a_point_in_time(
    tmp_path: Path,
) -> None:
    user = os.environ.get("USER") or "postgres"
    root = _pitr(tmp_path)
    bins = _bin_dir(tmp_path)
    sock = tmp_path / "sock"
    sock.mkdir()
    port = _free_port()
    env = {
        **os.environ,
        "PATH": f"{bins}{os.pathsep}{_PG_BIN}{os.pathsep}{os.environ['PATH']}",
        "PGHOST": str(sock),
        "PGPORT": str(port),
        "TMPDIR": str(tmp_path),
    }
    recv = _render_script("wal_archive_recv", tmp_path, pg_user=user)
    (tmp_path / "local" / "scripts").mkdir(parents=True)
    base_sh = _render_script(
        "pg_basebackup", tmp_path, pg_user=user, wal_archive_base_wal_wait_s=120
    )
    expire = tmp_path / "local" / "scripts" / "wal_expire.sh"
    expire.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    expire.chmod(0o755)

    # archive_command: deliver straight to the receiver; while the cut flag
    # exists, the first full segment goes over half-sent (the flag is then
    # dropped) and the attempt fails like a dead ssh client.
    cut_flag = tmp_path / "cut-next-segment"
    deliver = tmp_path / "deliver.sh"
    deliver.write_text(
        "#!/bin/bash\n"
        'f="$1"; p="$2"\n'
        f'if [ -e "{cut_flag}" ] && [ "${{#f}}" -eq 24 ]; then\n'
        f'  rm -f "{cut_flag}"\n'
        f'  head -c 8388608 < "$p" | SSH_ORIGINAL_COMMAND="$f" bash "{recv}"\n'
        "  exit 1\n"
        "fi\n"
        f'SSH_ORIGINAL_COMMAND="$f" exec bash "{recv}" < "$p"\n',
        encoding="utf-8",
    )
    deliver.chmod(0o755)

    data = tmp_path / "primary"
    subprocess.run(
        [f"{_PG_BIN}/initdb", "-D", str(data), "-U", user, "-A", "trust"],
        env=env,
        check=True,
        capture_output=True,
    )
    with (data / "postgresql.conf").open("a", encoding="utf-8") as fh:
        fh.write(
            f"port = {port}\nunix_socket_directories = '{sock}'\n"
            "listen_addresses = ''\nwal_level = replica\narchive_mode = on\n"
            f"archive_command = '{deliver} %f %p'\narchive_timeout = 0\n"
        )
    pg = _Cluster(data, port, sock, env)
    pg.ctl("-l", str(tmp_path / "primary.log"), "start")
    try:
        pg.sql("CREATE TABLE marker (name text, at timestamptz DEFAULT now())")
        r = subprocess.run(["bash", str(base_sh)], env=env, capture_output=True)
        assert r.returncode == 0, r.stderr.decode()
        (base,) = list((root / "base").glob("base_*"))

        cut_flag.write_text("", encoding="utf-8")
        pg.sql("INSERT INTO marker (name) VALUES ('A')")
        time.sleep(1.5)
        target = pg.sql("SELECT now()")
        time.sleep(1.5)
        pg.sql("INSERT INTO marker (name) VALUES ('B')")
        last = pg.sql("SELECT pg_walfile_name(pg_switch_wal())")
        _wait(lambda: (root / "wal" / f"{last}.zst").exists(), f"{last} archived")
        # the cut happened, was refused, and the retry archived the segment
        assert not cut_flag.exists()
        assert int(pg.sql("SELECT failed_count FROM pg_stat_archiver")) >= 1
        assert (root / "wal" / f"{last}.zst").stat().st_size > 0
    finally:
        pg.ctl("stop", "-m", "fast")

    # Restore on a fresh data dir: the base, the archive, a point in time.
    restored = tmp_path / "restored"
    restored.mkdir(mode=0o700)
    subprocess.run(
        f'zstd -dcq < "{base}/base.tar.zst" | tar -xf - -C "{restored}"',
        shell=True,
        env=env,
        check=True,
    )
    port2 = _free_port()
    (restored / "postgresql.auto.conf").write_text(
        f"port = {port2}\nunix_socket_directories = '{sock}'\n"
        "archive_mode = off\n"
        f"restore_command = '[ -f {root}/wal/%f.zst ] && zstd -dcq < {root}/wal/%f.zst > %p'\n"
        f"recovery_target_time = '{target}'\nrecovery_target_action = 'promote'\n",
        encoding="utf-8",
    )
    (restored / "recovery.signal").write_text("", encoding="utf-8")
    pg2 = _Cluster(restored, port2, sock, {**env, "PGPORT": str(port2)})
    pg2.ctl("-l", str(tmp_path / "restored.log"), "start")
    try:
        _wait(lambda: pg2.sql("SELECT pg_is_in_recovery()") == "f", "promotion")
        assert pg2.sql("SELECT string_agg(name, ',' ORDER BY name) FROM marker") == "A"
    finally:
        pg2.ctl("stop", "-m", "fast")
