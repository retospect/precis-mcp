"""Unit tests for the ``precis heartbeat`` reporter collection helpers.

No DB and no real sensors: each platform probe is monkeypatched so
the parsing / fallback logic is exercised deterministically.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis.store import Store
from precis.workers import heartbeat
from tests._timing import budget

# ``os.getloadavg`` is Unix-only; the monkeypatch tests assume the
# attribute exists on the real module so it can be replaced. Windows
# never has it, so the tests can't be exercised there.
_NO_GETLOADAVG = not hasattr(os, "getloadavg")

# These tests force ``platform.system() == "Darwin"`` via monkeypatch to
# exercise ``read_temp_c``'s macOS branch on any host — they lean on the
# IOKit probe's graceful-degrade fallback (``ctypes.CDLL(None)`` opening
# the running process on POSIX rather than raising) to land on the
# expected "no sensor" result. On Windows ``ctypes.CDLL(None)`` raises
# ``TypeError`` instead, which isn't part of the degrade contract. Real
# Windows hosts never hit this code path — ``platform.system()`` never
# lies — so this is a test-harness limitation, not a product bug.
_needs_posix_dlopen_none = pytest.mark.skipif(
    sys.platform == "win32",
    reason="macOS IOKit-probe fallback relies on POSIX ctypes.CDLL(None)"
    " semantics; raises TypeError on Windows instead of degrading",
)


@pytest.fixture(autouse=True)
def _no_memory_sample_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gr813107 memory-sample arms (docker stats, systemctl) shell out
    on a real host; the collect_and_report tests here exercise other meta
    keys, so keep the probes stubbed and hermetic."""
    monkeypatch.setattr(heartbeat, "collect_unit_memory", lambda: {})
    monkeypatch.setattr(heartbeat, "_collect_containers", lambda: [])


def test_parse_first_float() -> None:
    assert heartbeat._parse_first_float("52.3") == 52.3
    assert heartbeat._parse_first_float("temp: 61.0C\n") == 61.0
    assert heartbeat._parse_first_float("-5") == -5.0
    assert heartbeat._parse_first_float("no number here") is None


def test_resolve_host_precedence(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_HOST_NAME", "envhost")
    assert heartbeat.resolve_host("flaghost") == "flaghost"  # flag wins
    assert heartbeat.resolve_host(None) == "envhost"  # env next
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    assert heartbeat.resolve_host(None)  # hostname fallback, non-empty


# ── gr306275: unset-container-ID identities are marked ephemeral ─────────


def test_resolve_host_ephemeral_flags_bare_container_id(monkeypatch, caplog) -> None:
    """No ``PRECIS_HOST_NAME``/flag + a 12-lowercase-hex hostname (Docker's
    unset-container short ID shape) is marked ephemeral, with a warning."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "725f7e94fb1a", raising=False)
    with caplog.at_level("WARNING"):
        resolved, ephemeral = heartbeat._resolve_host_ephemeral(None)
    assert resolved == "725f7e94fb1a"
    assert ephemeral is True
    assert any("ephemeral" in rec.message for rec in caplog.records)


def test_resolve_host_ephemeral_ignores_named_host(monkeypatch) -> None:
    """A real hostname shape (not 12 lowercase hex chars) is never ephemeral."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "maple", raising=False)
    resolved, ephemeral = heartbeat._resolve_host_ephemeral(None)
    assert resolved == "maple"
    assert ephemeral is False


def test_resolve_host_ephemeral_never_when_env_set(monkeypatch) -> None:
    """``PRECIS_HOST_NAME`` set — even to a container-ID-shaped value — is
    an explicit identity and is never marked ephemeral."""
    monkeypatch.setenv("PRECIS_HOST_NAME", "725f7e94fb1a")
    resolved, ephemeral = heartbeat._resolve_host_ephemeral(None)
    assert resolved == "725f7e94fb1a"
    assert ephemeral is False


def test_resolve_host_ephemeral_never_when_flag_set(monkeypatch) -> None:
    """An explicit ``--hostname`` flag override is never marked ephemeral,
    whatever its shape."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    resolved, ephemeral = heartbeat._resolve_host_ephemeral("725f7e94fb1a")
    assert resolved == "725f7e94fb1a"
    assert ephemeral is False


class _EphemeralRecordingStore:
    """Records the ``meta`` dict :func:`_collect_and_upsert` writes, so a
    test can assert on the ``ephemeral`` marker without a real DB.

    Everything :func:`_report_resource_slots`/``record_heartbeat_history``
    touch beyond ``record_heartbeat`` is absent on purpose (best-effort,
    swallowed — same pattern as ``tests/workers/test_heartbeat_thread.py``'s
    ``_FakeStore``).
    """

    def __init__(self) -> None:
        self.meta: dict | None = None

    def record_heartbeat(self, host: str, **kwargs: object) -> None:
        self.meta = kwargs.get("meta")  # type: ignore[assignment]


def test_collect_and_report_stamps_ephemeral_meta(monkeypatch) -> None:
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "725f7e94fb1a", raising=False)
    store = _EphemeralRecordingStore()
    heartbeat.collect_and_report(store)  # type: ignore[arg-type]
    assert store.meta is not None
    assert store.meta.get("ephemeral") is True


def test_collect_and_report_no_ephemeral_meta_for_named_host(monkeypatch) -> None:
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "maple", raising=False)
    store = _EphemeralRecordingStore()
    heartbeat.collect_and_report(store)  # type: ignore[arg-type]
    assert store.meta is not None
    assert "ephemeral" not in store.meta


def test_collect_and_report_stamps_live_free_headroom(monkeypatch) -> None:
    """td655172: the per-beat snapshot carries the measured *admittable*
    RAM/VRAM headroom footprint admission cross-checks reservations
    against (available less the host's reserve, td655171); absent when
    the probe has nothing to say."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "maple", raising=False)
    monkeypatch.setattr(heartbeat, "collect_mem_free_mb", lambda: 51200)
    monkeypatch.setattr(heartbeat, "collect_vram_free_mb", lambda: 40960)
    monkeypatch.setattr(heartbeat, "collect_vram_free_cards_mb", lambda: [40960, 1024])
    monkeypatch.setattr(heartbeat, "collect_vram_reserve_mb", lambda: 2048)
    store = _EphemeralRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.meta is not None
    assert store.meta["mem_free_mb"] == 51200
    assert store.meta["vram_free_mb"] == 40960
    # The per-card list card-bound admission picks from (td655172) —
    # with the host's own reserve stamped alongside so the pick never
    # reads the claimer's env (td655172 review).
    assert store.meta["vram_free_cards_mb"] == [40960, 1024]
    assert store.meta["vram_reserve_mb"] == 2048

    monkeypatch.setattr(heartbeat, "collect_vram_free_mb", lambda: None)
    monkeypatch.setattr(heartbeat, "collect_vram_free_cards_mb", lambda: None)
    store = _EphemeralRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.meta is not None
    assert "vram_free_mb" not in store.meta
    assert "vram_free_cards_mb" not in store.meta
    assert "vram_reserve_mb" not in store.meta


def _fake_ps(stdout: str, returncode: int = 0):
    def _run(*args, **kwargs):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return _run


def test_collect_top_cpu_sorts_limits_and_basenames(monkeypatch) -> None:
    # Unsorted `ps -Ao pcpu=,comm=` output with an absolute path, a zero-CPU
    # process, and a blank line — sorted desc, cpu>0 kept, comm basenamed, top-n.
    out = (
        " 7.3 /System/Library/.../WindowServer\n"
        "100.0 /opt/homebrew/opt/postgresql/bin/postgres\n"
        " 0.0 idled\n"
        "\n"
        " 99.8 /opt/homebrew/opt/postgresql/bin/postgres\n"
    )
    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_ps(out))
    top = heartbeat.collect_top_cpu(n=2)
    assert top == [
        {"cpu": 100.0, "cmd": "postgres"},
        {"cpu": 99.8, "cmd": "postgres"},
    ]


def test_collect_top_cpu_degrades_on_failure(monkeypatch) -> None:
    def _boom(*args, **kwargs):
        raise OSError("no ps")

    monkeypatch.setattr(heartbeat.subprocess, "run", _boom)
    assert heartbeat.collect_top_cpu() == []
    # Non-zero exit → empty, not a crash.
    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_ps("", returncode=1))
    assert heartbeat.collect_top_cpu() == []


@pytest.mark.skipif(_NO_GETLOADAVG, reason="os.getloadavg is Unix-only")
def test_collect_loads_normal(monkeypatch) -> None:
    monkeypatch.setattr(heartbeat.os, "getloadavg", lambda: (1.5, 1.2, 0.9))
    assert heartbeat.collect_loads() == (1.5, 1.2, 0.9)


@pytest.mark.skipif(_NO_GETLOADAVG, reason="os.getloadavg is Unix-only")
def test_collect_loads_unavailable(monkeypatch) -> None:
    def _boom() -> tuple[float, float, float]:
        raise OSError("no loadavg")

    monkeypatch.setattr(heartbeat.os, "getloadavg", _boom)
    assert heartbeat.collect_loads() == (None, None, None)


def test_read_temp_via_cmd(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_TEMP_CMD", "fake-sensor")

    def _fake_run(*_a, **_k):
        return SimpleNamespace(returncode=0, stdout="58.4\n", stderr="")

    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_run)
    assert heartbeat.read_temp_c() == 58.4


@_needs_posix_dlopen_none
def test_read_temp_cmd_failure_falls_through(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_TEMP_CMD", "fake-sensor")

    def _fake_run(*_a, **_k):
        return SimpleNamespace(returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_run)
    # Non-Linux + failed cmd → None (no thermal zones to read).
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    assert heartbeat.read_temp_c() is None


@_needs_posix_dlopen_none
def test_read_temp_cmd_timeout_is_swallowed(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_TEMP_CMD", "slow-sensor")

    def _boom(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="slow-sensor", timeout=10)

    monkeypatch.setattr(heartbeat.subprocess, "run", _boom)
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    assert heartbeat.read_temp_c() is None


def test_temp_from_linux_thermal(monkeypatch) -> None:
    monkeypatch.setattr(
        heartbeat.glob,
        "glob",
        lambda _pat: [
            "/sys/class/thermal/thermal_zone0/temp",
            "/sys/class/thermal/thermal_zone1/temp",
        ],
    )
    contents = {
        "/sys/class/thermal/thermal_zone0/temp": "45000\n",
        "/sys/class/thermal/thermal_zone1/temp": "62000\n",
    }

    import io

    def _fake_open(path, *_a, **_k):
        return io.StringIO(contents[path])

    monkeypatch.setattr("builtins.open", _fake_open)
    # Max across zones, millidegrees → °C.
    assert heartbeat._temp_from_linux_thermal() == 62.0


@_needs_posix_dlopen_none
def test_read_temp_none_on_mac_without_cmd(monkeypatch) -> None:
    """Mac without ``osx-cpu-temp`` installed and without
    PRECIS_TEMP_CMD → None. Stub the macOS SMC probe to None so we
    don't accidentally pick up a real brew install in CI."""
    monkeypatch.delenv("PRECIS_TEMP_CMD", raising=False)
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(heartbeat, "_temp_from_macos_smc", lambda: None)
    assert heartbeat.read_temp_c() is None


@_needs_posix_dlopen_none
def test_read_temp_uses_macos_smc_when_available(monkeypatch) -> None:
    """When ``osx-cpu-temp`` returns "47.5°C" we lift that float into
    the heartbeat reading."""
    monkeypatch.delenv("PRECIS_TEMP_CMD", raising=False)
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(heartbeat, "_temp_from_macos_smc", lambda: 47.5)
    assert heartbeat.read_temp_c() == 47.5


def test_temp_from_macos_smc_parses_brew_binary_output(monkeypatch) -> None:
    """The brew binary outputs "47.5°C\\n"; parse the first float."""
    import subprocess as _sp

    def _fake_run(cmd, **kw):
        # Match either Apple Silicon or Intel install path.
        if cmd[0] in (
            "/opt/homebrew/bin/osx-cpu-temp",
            "/usr/local/bin/osx-cpu-temp",
        ):

            class _R:
                returncode = 0
                stdout = "47.5°C\n"
                stderr = ""

            return _R()
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(_sp, "run", _fake_run)
    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_run)
    assert heartbeat._temp_from_macos_smc() == 47.5


def test_temp_from_macos_smc_returns_none_when_binary_missing(monkeypatch) -> None:
    """When neither install path exists, the probe returns None
    (every Mac without the brew install just reports no temp)."""

    def _raise_missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(heartbeat.subprocess, "run", _raise_missing)
    assert heartbeat._temp_from_macos_smc() is None


# ── host_heartbeat_log retention knob (migration 0113) ───────────────────


def test_history_retention_days_default_and_env(monkeypatch) -> None:
    monkeypatch.delenv("PRECIS_HEARTBEAT_HISTORY_DAYS", raising=False)
    assert heartbeat._history_retention_days() == 14.0
    monkeypatch.setenv("PRECIS_HEARTBEAT_HISTORY_DAYS", "7")
    assert heartbeat._history_retention_days() == 7.0
    monkeypatch.setenv("PRECIS_HEARTBEAT_HISTORY_DAYS", "0")
    assert heartbeat._history_retention_days() == 0.0  # disables history
    monkeypatch.setenv("PRECIS_HEARTBEAT_HISTORY_DAYS", "not-a-number")
    assert heartbeat._history_retention_days() == 14.0  # junk → default


# ── NAS launchd-context probe ─────────────────────────────────────────────


class _FakeScandirIter:
    """Minimal ``os.scandir`` context-manager stand-in."""

    def __enter__(self):
        return iter([])

    def __exit__(self, *exc):
        return False


def test_probe_nas_readable(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_NAS_PROBE_PATH", "/opt/nas/botshome")
    monkeypatch.setattr(heartbeat.os, "scandir", lambda _p: _FakeScandirIter())
    assert heartbeat._probe_nas() == {
        "nas_ok": True,
        "nas_path": "/opt/nas/botshome",
    }


def test_probe_nas_permission_denied(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_NAS_PROBE_PATH", "/opt/nas/botshome")

    def _boom(_p):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(heartbeat.os, "scandir", _boom)
    result = heartbeat._probe_nas()
    assert result == {
        "nas_ok": False,
        "nas_path": "/opt/nas/botshome",
        "nas_errno": 1,
    }


def test_probe_nas_path_absent_is_silent(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_NAS_PROBE_PATH", "/opt/nas/botshome")

    def _missing(_p):
        raise FileNotFoundError("no such path")

    monkeypatch.setattr(heartbeat.os, "scandir", _missing)
    assert heartbeat._probe_nas() == {}


def test_probe_nas_other_oserror_is_recorded_not_alerted(monkeypatch) -> None:
    monkeypatch.setenv("PRECIS_NAS_PROBE_PATH", "/opt/nas/botshome")

    def _boom(_p):
        raise OSError("stale NFS file handle")

    monkeypatch.setattr(heartbeat.os, "scandir", _boom)
    result = heartbeat._probe_nas()
    assert result["nas_path"] == "/opt/nas/botshome"
    assert "stale NFS file handle" in result["nas_probe_err"]
    assert "nas_ok" not in result


def test_probe_nas_hang_times_out_and_second_call_skips_cleanly(monkeypatch) -> None:
    """gr270434: a stale-handle/unresponsive-NFS hang blocks os.scandir in
    an uninterruptible syscall that no exception handler can catch. The
    probe must bound its OWN wait (the worker thread stays stuck forever —
    that part is unfixable) and a second call while the first is still
    stuck must report that rather than piling up another abandoned
    thread."""
    monkeypatch.setenv("PRECIS_NAS_PROBE_PATH", "/opt/nas/botshome")
    monkeypatch.setenv("PRECIS_NAS_PROBE_TIMEOUT_SECONDS", "0.2")
    # Reset module state so this test doesn't inherit another test's thread.
    monkeypatch.setattr(heartbeat, "_nas_probe_thread", None)

    release = threading.Event()

    def _hang(_p):
        # Simulates the uninterruptible-syscall hang: blocks well past the
        # probe timeout. Released at the end of the test (not left to hang
        # for the rest of the process) via the Event.
        release.wait(timeout=10)
        return _FakeScandirIter()

    monkeypatch.setattr(heartbeat.os, "scandir", _hang)

    start = time.monotonic()
    result = heartbeat._probe_nas()
    elapsed = time.monotonic() - start
    assert result == {"nas_probe_err": "timeout", "nas_path": "/opt/nas/botshome"}
    assert elapsed < budget(5.0)  # bounded by the 0.2s timeout, not the 10s hang

    # The abandoned worker thread is still stuck — a second call must skip
    # launching a new one rather than leaking another thread per tick.
    start2 = time.monotonic()
    result2 = heartbeat._probe_nas()
    elapsed2 = time.monotonic() - start2
    assert result2 == {
        "nas_probe_err": "previous probe still stuck",
        "nas_path": "/opt/nas/botshome",
    }
    assert elapsed2 < budget(1.0)  # returns immediately, no join wait

    release.set()  # let the abandoned thread finish so it doesn't linger


# ── slice 6b: the resource-slot self-probe wiring ────────────────────────


class _RecordingStore:
    def __init__(self, boom: bool = False) -> None:
        self.boom = boom
        self.synced: tuple | None = None
        self.soft: list[tuple] = []
        self.deleted: list[tuple] = []

    def sync_host_resource_slots(self, host, slots, *, kinds=None) -> None:
        if self.boom:
            raise RuntimeError("db down")
        self.synced = (host, slots, kinds)

    def sync_soft_signal(self, host, resource, free, capacity, *, conn=None) -> None:
        if self.boom:
            raise RuntimeError("db down")
        self.soft.append((host, resource, free, capacity))

    def delete_soft_signal(self, host, resource, *, conn=None) -> None:
        if self.boom:
            raise RuntimeError("db down")
        self.deleted.append((host, resource))


def test_report_resource_slots_syncs_and_summarises(monkeypatch) -> None:
    from precis.workers import capability_probe

    monkeypatch.setattr(
        capability_probe,
        "probe_host_resources",
        lambda: {"gpu": 1, "podman": 0, "tts": None},
    )
    # Deterministic soft signal (6d-deferred) so the test doesn't read real RAM.
    monkeypatch.setattr(capability_probe, "probe_soft_signals", lambda: {"mem": 0})
    store = _RecordingStore()
    summary = heartbeat._report_resource_slots(store, "maple")
    # Only present (>0) capabilities land in the CLI summary.
    assert summary == "gpu=1"
    # The full verdict (including the 0 and the None) is handed to the store.
    assert store.synced is not None
    host, slots, kinds = store.synced
    assert host == "maple"
    assert slots == {"gpu": 1, "podman": 0, "tts": None}
    assert kinds == {"gpu": "hard", "podman": "hard", "tts": "hard"}
    # The soft memory gauge is written free-first with the nominal capacity.
    assert store.soft == [("maple", "mem", 0, capability_probe.mem_capacity())]


def test_report_resource_slots_threads_per_resource_soft_capacity(monkeypatch) -> None:
    """Each soft gauge is written with ITS OWN capacity, not one stamp for all.

    Regression for the pre-fix bug where the heartbeat passed ``mem_capacity()``
    for every soft signal — a ``container_agent`` 0/1 flag would have been
    advertised with mem's capacity of 2, mis-rendering the console."""
    from precis.workers import capability_probe

    monkeypatch.setattr(capability_probe, "probe_host_resources", lambda: {})
    monkeypatch.setattr(
        capability_probe,
        "probe_soft_signals",
        lambda: {"mem": 1, "container_agent": 0},
    )
    store = _RecordingStore()
    heartbeat._report_resource_slots(store, "maple")
    assert ("maple", "mem", 1, capability_probe.soft_capacity("mem")) in store.soft
    assert (
        "maple",
        "container_agent",
        0,
        capability_probe.soft_capacity("container_agent"),
    ) in store.soft
    # The two capacities genuinely differ (the point of the fix).
    assert capability_probe.soft_capacity("mem") != capability_probe.soft_capacity(
        "container_agent"
    )


def test_report_resource_slots_retracts_dropped_soft_gauge(monkeypatch) -> None:
    """A retractable soft gauge absent from the probe (container_agent once a
    host opts out, anki_sync once AnkiConnect stops answering, upload_staging once PRECIS_UPLOAD_STAGING stops resolving)
    is DELETEd, so the console stops showing a stale chip. mem, always
    present, is never retracted."""
    from precis.workers import capability_probe

    monkeypatch.setattr(capability_probe, "probe_host_resources", lambda: {})
    # container_agent, upload_staging and anki_sync have dropped out; only mem remains.
    monkeypatch.setattr(capability_probe, "probe_soft_signals", lambda: {"mem": 2})
    store = _RecordingStore()
    heartbeat._report_resource_slots(store, "maple")
    # Retraction iterates the RETRACTABLE_SOFT_SIGNALS frozenset — order
    # is hash-dependent, not part of the contract.
    assert sorted(store.deleted) == [
        ("maple", "anki_sync"),
        ("maple", "container_agent"),
        ("maple", "gate_image_lock"),
        ("maple", "upload_staging"),
    ]
    # mem was synced, not deleted.
    assert ("maple", "mem") not in store.deleted


def test_report_resource_slots_no_retract_when_gauge_present(monkeypatch) -> None:
    """When the retractable gauges ARE reported (host still opted into
    containers, upload-staging dir still resolving), nothing is retracted —
    the rows are synced, not deleted."""
    from precis.workers import capability_probe

    monkeypatch.setattr(capability_probe, "probe_host_resources", lambda: {})
    monkeypatch.setattr(
        capability_probe,
        "probe_soft_signals",
        lambda: {
            "mem": 2,
            "container_agent": 1,
            "upload_staging": 1,
            "anki_sync": 1,
            "gate_image_lock": 1,
        },
    )
    store = _RecordingStore()
    heartbeat._report_resource_slots(store, "maple")
    assert store.deleted == []


def test_report_resource_slots_swallows_failure(monkeypatch) -> None:
    """A probe/sync failure must not fail the (liveness-critical) heartbeat."""
    from precis.workers import capability_probe

    monkeypatch.setattr(capability_probe, "probe_host_resources", lambda: {"gpu": 1})
    store = _RecordingStore(boom=True)
    assert heartbeat._report_resource_slots(store, "maple") == "n/a"


def test_report_resource_slots_none_when_nothing_present(monkeypatch) -> None:
    from precis.workers import capability_probe

    monkeypatch.setattr(
        capability_probe, "probe_host_resources", lambda: {"gpu": 0, "tts": 0}
    )
    monkeypatch.setattr(capability_probe, "probe_soft_signals", lambda: {"mem": None})
    store = _RecordingStore()
    assert heartbeat._report_resource_slots(store, "spruce") == "none"


# ── gr634242: slices_running + compressor_mb correlation fields ──────


def test_collect_slices_running_counts_running_slices_on_host(store: Store) -> None:
    """STATUS:running ``run_slice`` rows leased to this host OR a
    ``<host>-<user>`` builder identity on it (gr695674) count — the
    split-identity case the bare host's series was blind to. Queued
    rows, ``land_slice`` (serialised ship gate, not build concurrency),
    other job types, retired rows and other hosts don't."""
    from precis.store.types import Tag

    def mk(
        *,
        job_type: str = "run_slice",
        host: str = "maple",
        status: str = "running",
        retired: bool = False,
    ) -> int:
        ref = store.insert_ref(
            kind="job",
            slug=None,
            title="slice job",
            meta={"job_type": job_type, "lease_host": host, "params": {}},
        )
        store.add_tag(ref.id, Tag.parse_strict(f"STATUS:{status}"), set_by="agent")
        if retired:
            with store.pool.connection() as conn:
                conn.execute(
                    "UPDATE refs SET retired_at = now() WHERE ref_id = %s",
                    (int(ref.id),),
                )
                conn.commit()
        return int(ref.id)

    mk()  # maple — counts
    mk(host="maple-coder")  # a dedicated builder identity on maple — counts
    mk(host="maple-deploy")  # a second builder identity — counts
    mk(job_type="land_slice")  # land_slice is not build concurrency
    mk(job_type="land_slice", host="maple-coder")
    mk(host="birch")  # leased elsewhere
    mk(host="birch-coder")  # birch's builder, not maple's
    mk(status="queued")  # not running
    mk(job_type="embed_batch")  # not a slice build
    mk(retired=True)  # retired

    # The bare host's row is the whole-physical-host series.
    assert heartbeat.collect_slices_running(store, "maple") == 3
    # A builder identity's own beat covers its own leases only (and any
    # deeper-suffixed identity, though none exists in practice).
    assert heartbeat.collect_slices_running(store, "maple-coder") == 1
    assert heartbeat.collect_slices_running(store, "birch") == 2
    assert heartbeat.collect_slices_running(store, "oak") == 0


def test_collect_slices_running_none_without_pool() -> None:
    assert heartbeat.collect_slices_running(object(), "maple") is None


def test_collect_slices_running_none_on_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BoomPool:
        def connection(self) -> Any:
            raise RuntimeError("pool down")

        def close(self) -> None:  # the store fixture's teardown calls it
            pass

    monkeypatch.setattr(store, "pool", _BoomPool())
    assert heartbeat.collect_slices_running(store, "maple") is None


_VM_STAT_OUT = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               111381.
Pages active:                            2198385.
Pages inactive:                          1998000.
Pages occupied by compressor:            3145728.
"""


def test_collect_compressor_mb_parses_vm_stat(monkeypatch: pytest.MonkeyPatch) -> None:
    # 3145728 pages * 16384 B = 48 GiB = 49152 MiB.
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_ps(_VM_STAT_OUT))
    assert heartbeat.collect_compressor_mb() == 49152


def test_collect_compressor_mb_none_off_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Linux")
    assert heartbeat.collect_compressor_mb() is None


def test_collect_compressor_mb_none_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(heartbeat.subprocess, "run", _fake_ps("", returncode=1))
    assert heartbeat.collect_compressor_mb() is None


class _HistoryRecordingStore(_EphemeralRecordingStore):
    """Also captures the ``record_heartbeat_history`` kwargs — the
    per-beat columns gr634242's correlation fields must land on (the
    meta snapshot UPSERT overwrites; only the log row keeps a series)."""

    def __init__(self) -> None:
        super().__init__()
        self.history_kwargs: dict | None = None

    def record_heartbeat_history(self, host: str, **kwargs: object) -> None:
        self.history_kwargs = dict(kwargs)


def test_collect_and_report_stamps_spike_correlation_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The beat's meta carries slices_running + compressor_mb when their
    probes answer, and omits them when they don't (None)."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "maple", raising=False)
    monkeypatch.setattr(heartbeat, "collect_slices_running", lambda store, host: 3)
    monkeypatch.setattr(heartbeat, "collect_compressor_mb", lambda: 49152)
    store = _HistoryRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.meta is not None
    assert store.meta["slices_running"] == 3
    assert store.meta["compressor_mb"] == 49152

    monkeypatch.setattr(heartbeat, "collect_slices_running", lambda store, host: None)
    monkeypatch.setattr(heartbeat, "collect_compressor_mb", lambda: None)
    store = _HistoryRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.meta is not None
    assert "slices_running" not in store.meta
    assert "compressor_mb" not in store.meta


def test_collect_and_report_stamps_spike_correlation_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same two fields ride the ``host_heartbeat_log`` row (migration
    0377_host_heartbeat_log_slice_corr) — measured or not, since the history call carries them as
    explicit kwargs so an unmeasured beat writes NULL."""
    monkeypatch.delenv("PRECIS_HOST_NAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "maple", raising=False)
    monkeypatch.setattr(heartbeat, "collect_slices_running", lambda store, host: 6)
    monkeypatch.setattr(heartbeat, "collect_compressor_mb", lambda: 49152)
    store = _HistoryRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.history_kwargs is not None
    assert store.history_kwargs["slices_running"] == 6
    assert store.history_kwargs["compressor_mb"] == 49152

    monkeypatch.setattr(heartbeat, "collect_slices_running", lambda store, host: None)
    monkeypatch.setattr(heartbeat, "collect_compressor_mb", lambda: None)
    store = _HistoryRecordingStore()
    heartbeat.collect_and_report(cast("Any", store))
    assert store.history_kwargs is not None
    assert store.history_kwargs["slices_running"] is None
    assert store.history_kwargs["compressor_mb"] is None
