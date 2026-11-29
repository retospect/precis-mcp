"""Per-service + container memory samples behind the machine memory view.

gr813107: the heartbeat stamps ``meta.unit_mem`` (cgroup MemoryMax /
MemoryCurrent / MemoryPeak per running service), ``meta.container_mem``
(docker stats use + limit) and the host ``mem_total_mb`` /
``mem_reserve_mb`` stamps, so ``get(kind='machine')`` can join reserve,
use now, peak and live headroom per lane and standing service.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis.store import Store
from precis.workers import heartbeat

_GIB = 1024**3


def _result(stdout: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, returncode=returncode)


def _linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heartbeat.platform, "system", lambda: "Linux")
    monkeypatch.setattr(heartbeat, "_in_container", lambda: False)
    monkeypatch.setattr(heartbeat.shutil, "which", lambda name: "/usr/bin/systemctl")


def _show_block(
    unit: str,
    *,
    current: str,
    peak: str = "",
    max_: str = "infinity",
    high: str = "infinity",
) -> str:
    lines = [f"Id={unit}", f"MemoryCurrent={current}"]
    if peak:
        lines.append(f"MemoryPeak={peak}")
    lines.append(f"MemoryMax={max_}")
    lines.append(f"MemoryHigh={high}")
    return "\n".join(lines) + "\n"


def test_collect_unit_memory_parses_caps_use_and_peak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _linux(monkeypatch)
    calls = iter(
        [
            _result(
                "precis-worker-compute.service loaded active running worker\n"
                "sglang.service loaded active running sglang\n"
            ),
            _result(
                _show_block(
                    "precis-worker-compute.service",
                    current=str(3 * _GIB),
                    peak=str(20 * _GIB),
                    max_=str(48 * _GIB),
                    high=str(40 * _GIB),
                )
                + "\n"
                + _show_block(
                    "sglang.service",
                    current=str(85 * _GIB),
                    peak="[not set]",
                )
            ),
        ]
    )
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: next(calls))

    sample = heartbeat.collect_unit_memory()

    assert sample["precis-worker-compute"] == {
        "used_mb": 3 * 1024.0,
        "peak_mb": 20 * 1024.0,
        "max_mb": 48 * 1024.0,
        "high_mb": 40 * 1024.0,
    }
    # Uncapped and without MemoryPeak (older systemd): kept via the
    # top-by-use arm, unknowns read None — never a fabricated 0.
    assert sample["sglang"] == {
        "used_mb": 85 * 1024.0,
        "peak_mb": None,
        "max_mb": None,
        "high_mb": None,
    }


def test_collect_unit_memory_bounds_to_precis_capped_and_top_n(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _linux(monkeypatch)
    n = heartbeat._UNIT_MEM_TOP_N
    listing = ["precis-worker.service loaded active running w"]
    listing.append("capped.service loaded active running c")
    blocks = [
        _show_block("precis-worker.service", current=str(_GIB // 8)),
        _show_block("capped.service", current=str(_GIB // 8), max_=str(2 * _GIB)),
    ]
    # n + 3 uncapped services, descending use; the 3 smallest must drop.
    for i in range(n + 3):
        name = f"svc{i:02d}.service"
        listing.append(f"{name} loaded active running s")
        blocks.append(_show_block(name, current=str((100 - i) * _GIB)))
    calls = iter([_result("\n".join(listing) + "\n"), _result("\n".join(blocks))])
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: next(calls))

    sample = heartbeat.collect_unit_memory()

    # precis-* and capped units survive regardless of size.
    assert "precis-worker" in sample
    assert "capped" in sample
    kept_services = [u for u in sample if u.startswith("svc")]
    assert len(kept_services) == n
    assert "svc00" in sample and f"svc{n - 1:02d}" in sample
    assert f"svc{n:02d}" not in sample  # the smallest uncapped dropped


def test_collect_unit_memory_tolerates_vanished_and_partial_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _linux(monkeypatch)
    calls = iter(
        [
            _result(
                "gone.service loaded active running g\nok.service loaded active running o\n"
            ),
            # 'gone' vanished between the two probes; 'ok' lacks MemoryPeak.
            _result(_show_block("ok.service", current=str(_GIB))),
        ]
    )
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: next(calls))

    sample = heartbeat.collect_unit_memory()

    assert set(sample) == {"ok"}
    assert sample["ok"]["peak_mb"] is None


@pytest.mark.parametrize(
    ("system", "in_container", "systemctl"),
    [
        ("Darwin", False, "/usr/bin/systemctl"),
        ("Linux", True, "/usr/bin/systemctl"),
        ("Linux", False, None),
    ],
)
def test_collect_unit_memory_skips_unsupported_hosts(
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    in_container: bool,
    systemctl: str | None,
) -> None:
    monkeypatch.setattr(heartbeat.platform, "system", lambda: system)
    monkeypatch.setattr(heartbeat, "_in_container", lambda: in_container)
    monkeypatch.setattr(heartbeat.shutil, "which", lambda name: systemctl)
    monkeypatch.setattr(
        heartbeat.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("systemctl should not run")
        ),
    )
    assert heartbeat.collect_unit_memory() == {}


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("systemctl"),
        subprocess.TimeoutExpired("systemctl", 5),
        UnicodeError("bad output"),
    ],
)
def test_collect_unit_memory_swallows_collection_failures(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    _linux(monkeypatch)
    monkeypatch.setattr(
        heartbeat.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(failure)
    )
    assert heartbeat.collect_unit_memory() == {}


@pytest.mark.parametrize("fail_at", [0, 1])
def test_collect_unit_memory_failed_probe_returns_empty(
    monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    _linux(monkeypatch)
    calls = iter(
        [
            _result("ok.service loaded active running o\n")
            if fail_at == 1
            else _result(returncode=1),
            _result(returncode=1),
        ]
    )
    monkeypatch.setattr(heartbeat.subprocess, "run", lambda *a, **k: next(calls))
    assert heartbeat.collect_unit_memory() == {}


def test_systemd_mem_mb() -> None:
    assert heartbeat._systemd_mem_mb(str(1024**2)) == 1.0
    assert heartbeat._systemd_mem_mb(str(48 * _GIB)) == 49152.0
    assert heartbeat._systemd_mem_mb("infinity") is None
    assert heartbeat._systemd_mem_mb("[not set]") is None
    assert heartbeat._systemd_mem_mb("") is None
    assert heartbeat._systemd_mem_mb("12.5") is None


def test_parse_container_mem_limit_mb() -> None:
    assert heartbeat._parse_container_mem_limit_mb("123.4MiB / 8GiB") == 8192.0
    assert heartbeat._parse_container_mem_limit_mb("1.5GiB / 121GiB") == 121 * 1024.0
    assert heartbeat._parse_container_mem_limit_mb("123.4MiB") is None
    assert heartbeat._parse_container_mem_limit_mb("oops") is None


def test_container_mem_snapshot_nets_host_total_limit() -> None:
    containers = [
        {"name": "small", "rss_mb": 100.0, "limit_mb": 8192.0},
        # docker reports the host total when no cap is set — no reserve.
        {"name": "uncapped", "rss_mb": 90000.0, "limit_mb": 121 * 1024.0},
        {"name": "nolimit", "rss_mb": 50.0, "limit_mb": None},
    ]
    rows = heartbeat._container_mem_snapshot(containers, 121 * 1024)
    by_name = {r["name"]: r for r in rows}
    assert by_name["small"]["limit_mb"] == 8192.0
    assert by_name["uncapped"]["limit_mb"] is None
    assert by_name["nolimit"]["limit_mb"] is None
    # sorted by use, descending
    assert [r["name"] for r in rows] == ["uncapped", "small", "nolimit"]


def test_container_mem_snapshot_bounds_top_n() -> None:
    containers = [
        {"name": f"c{i:02d}", "rss_mb": float(i), "limit_mb": None}
        for i in range(heartbeat._CONTAINER_MEM_TOP_N + 4)
    ]
    rows = heartbeat._container_mem_snapshot(containers, None)
    assert len(rows) == heartbeat._CONTAINER_MEM_TOP_N
    assert rows[0]["name"] == f"c{heartbeat._CONTAINER_MEM_TOP_N + 3:02d}"


def test_collect_and_upsert_publishes_memory_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class _Store:
        def record_heartbeat(self, host: str, **kwargs: Any) -> None:
            seen.update(kwargs["meta"])

        def record_heartbeat_history(self, *args: Any, **kwargs: Any) -> None:
            pass

    monkeypatch.setattr(heartbeat, "collect_loads", lambda: (1.0, 1.0, 1.0))
    monkeypatch.setattr(heartbeat, "read_temp_c", lambda: None)
    monkeypatch.setattr(heartbeat, "collect_top_cpu", lambda: [])
    monkeypatch.setattr(heartbeat, "collect_worker_units", lambda: {})
    monkeypatch.setattr(heartbeat, "collect_mem_used_pct", lambda: 37.5)
    monkeypatch.setattr(heartbeat, "collect_mem_free_mb", lambda: 60000)
    monkeypatch.setattr(heartbeat, "collect_vram_free_mb", lambda: None)
    monkeypatch.setattr(heartbeat, "_probe_nas", lambda: {})
    monkeypatch.setattr(heartbeat, "nas_attestation_entry", lambda nas: None)
    monkeypatch.setattr(heartbeat, "_own_boot_ids_meta", lambda: {})
    monkeypatch.setattr(heartbeat.activity, "snapshot", lambda: {})
    monkeypatch.setattr(heartbeat, "_resolve_process_name_for_boot", lambda: None)
    monkeypatch.setattr(heartbeat, "_report_resource_slots", lambda *args: "n/a")
    monkeypatch.setattr(
        heartbeat,
        "collect_unit_memory",
        lambda: {
            "precis-worker": {
                "used_mb": 100.0,
                "peak_mb": 200.0,
                "max_mb": 4096.0,
                "high_mb": 3072.0,
            }
        },
    )
    monkeypatch.setattr(
        heartbeat,
        "_collect_containers",
        lambda: [{"name": "sandbox-7", "rss_mb": 512.0, "limit_mb": 8192.0}],
    )
    monkeypatch.setattr(
        "precis.workers.capability_probe._total_mem_mb", lambda: 128 * 1024
    )
    monkeypatch.setattr("precis.workers.capability_probe.mem_reserve_mb", lambda: 10240)
    monkeypatch.setattr("precis.settings.advertised_env_presence", lambda: {})

    heartbeat._collect_and_upsert(cast(Store, _Store()), "host")

    assert seen["mem_total_mb"] == 128 * 1024
    assert seen["mem_reserve_mb"] == 10240
    assert seen["unit_mem"]["precis-worker"]["max_mb"] == 4096.0
    assert seen["container_mem"] == [
        {"name": "sandbox-7", "used_mb": 512.0, "limit_mb": 8192.0}
    ]
