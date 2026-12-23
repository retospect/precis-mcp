"""Measure the tightest visible Linux memory limit before reserving RAM."""

import builtins

import pytest

from precis.workers import capability_probe as cp
from precis.workers.admission import CPU_MILLI, MEM_MB

MIB = 1024 * 1024
GIB, HOST = 1024 * MIB, 65536
LIM, KID, PCPU, KCPU = "a/memory.max", "a/b/memory.max", "a/cpu.max", "a/b/cpu.max"


@pytest.fixture
def cg(monkeypatch, tmp_path):
    root, proc, opened = tmp_path / "cgroup", tmp_path / "self_cgroup", []
    root.mkdir()

    def spy_open(path, *, encoding):
        opened.append(str(path))
        return builtins.open(path, encoding=encoding)

    monkeypatch.setattr(cp, "_CGROUP_ROOT", str(root))
    monkeypatch.setattr(cp, "_PROC_SELF_CGROUP", str(proc))
    monkeypatch.setattr(cp, "open", spy_open, raising=False)
    monkeypatch.setattr(cp.sys, "platform", "linux")
    monkeypatch.setattr(cp, "_linux_mem_total_mb", lambda: HOST)
    monkeypatch.setattr(cp, "_darwin_mem_total_mb", lambda: pytest.fail("darwin"))
    monkeypatch.setattr(cp, "_total_vram_mb", lambda: 0)
    monkeypatch.setattr(cp, "_max_card_vram_mb", lambda: 0)
    monkeypatch.setattr(
        cp.os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3}, raising=False
    )
    monkeypatch.setenv("PRECIS_HOST_MEM_RESERVE_MB", "1024")
    monkeypatch.delenv("PRECIS_HOST_CPU_RESERVE_MILLI", raising=False)
    cp.reset_capacity_cache()
    yield root, proc, opened
    cp.reset_capacity_cache()


def _tree(cg, proc_body, files):
    if proc_body is not None:
        cg[1].write_text(proc_body, encoding="utf-8")
    for name, body in files.items():
        (cg[0] / name).parent.mkdir(parents=True, exist_ok=True)
        if body is None:  # present but unreadable as a file
            (cg[0] / name).mkdir()
        else:
            (cg[0] / name).write_text(body, encoding="utf-8")


@pytest.mark.parametrize(
    ("proc_body", "files", "want"),
    [
        ("0::/a/b\n", {LIM: str(8 * GIB), KID: "max\n"}, 8192),
        ("0::/a/b\n", {LIM: str(8 * GIB), KID: str(6 * GIB)}, 6144),
        ("0::/a/b\n", {"memory.max": str(GIB), LIM: str(8 * GIB)}, 1024),
        ("0::/\n", {"memory.max": str(2 * GIB)}, 2048),  # namespaced container
        ("0::/a\n", {LIM: str(128 * GIB)}, HOST),  # host is tighter
        ("0::/a/b\n", {}, HOST),  # no limit file anywhere
        ("0::/a/b\n", {KID: None}, HOST),
        ("0::/a/b\n", {LIM: "bogus", KID: str(4 * GIB)}, 4096),
        ("0::/a\n", {LIM: "0\n"}, 0),
        ("0::/a\n", {LIM: str(MIB - 1)}, 0),
        ("0::/a\n", {LIM: str(3 * MIB + 5)}, 3),
        ("4:memory:/a\n", {LIM: str(GIB)}, HOST),  # cgroup v1 only
        (None, {LIM: str(GIB)}, HOST),  # membership file missing
    ],
)
def test_linux_total_takes_tightest_finite_limit(
    cg, proc_body, files, want, monkeypatch
):
    """Memory capacity is the smallest of host RAM and readable v2 memory.max values on the path."""
    monkeypatch.setattr(cp, "mem_reserve_mb", lambda: 0)
    _tree(cg, proc_body, files)
    assert cp._total_mem_mb() == HOST
    assert cp.probe_host_capacity()[MEM_MB] == want
    assert all(p.startswith(str(cg[0].parent)) for p in cg[2])


def test_unknown_host_stays_unknown(cg, monkeypatch):
    """An unknown Linux host total leaves memory capacity None even with a 2 GiB cgroup limit."""
    _tree(cg, "0::/a\n", {LIM: str(2 * GIB)})
    monkeypatch.setattr(cp, "_linux_mem_total_mb", lambda: None)
    assert cp._total_mem_mb() is None
    assert cp.probe_host_capacity()[MEM_MB] is None


@pytest.mark.parametrize(("plat", "darwin"), [("darwin", 16384), ("sunos5", None)])
def test_non_linux_reads_no_cgroup_file(cg, monkeypatch, plat, darwin):
    """The Darwin memory probe runs without opening a Linux cgroup file."""
    _tree(cg, "0::/a\n", {LIM: str(GIB)})
    monkeypatch.setattr(cp.sys, "platform", plat)
    monkeypatch.setattr(cp, "_linux_mem_total_mb", lambda: None)
    if darwin:
        monkeypatch.setattr(cp, "_darwin_mem_total_mb", lambda: darwin)
    assert cp._total_mem_mb() == darwin
    assert cg[2] == []


@pytest.mark.parametrize(
    ("mem_max", "cpu_files", "mem", "quota", "cpu"),
    [
        (str(24 * GIB), {}, 23552, None, 4000),
        ("max", {PCPU: "150000 100000", KCPU: "max 100000"}, HOST - 1024, 1500, 1500),
        ("0", {PCPU: "600000 100000\n"}, 0, 6000, 4000),
        (str(512 * MIB), {KCPU: "50000 100000\n"}, 0, 500, 500),
    ],
)
def test_capacity_nets_reserve_and_keeps_cpu(cg, mem_max, cpu_files, mem, quota, cpu):
    """Memory keeps a 1024 MB reserve and CPU capacity respects both quota and cores."""
    _tree(cg, "0::/a/b\n", {**cpu_files, KID: mem_max})
    assert cp._cgroup_cpu_quota_milli() == quota
    assert cp._available_cpu_milli() == cpu
    cap = cp.probe_host_capacity()
    assert (cap[MEM_MB], cap[CPU_MILLI]) == (mem, cpu)


def test_recheck_quota_even_when_physical_size_is_cached(cg):
    """Effective capacity tracks both withdrawal and restoration."""
    _tree(cg, "0::/a/b\n", {KID: str(8 * GIB)})
    assert cp.probe_host_capacity()[MEM_MB] == 7168
    for value, expected in [(str(2 * GIB), 1024), ("max", HOST - 1024)]:
        (cg[0] / KID).write_text(value, encoding="utf-8")
        assert cp.probe_host_capacity()[MEM_MB] == expected
