"""Bound the live headroom by each visible cgroup's own usage and limit."""

import pytest

from precis.workers import capability_probe as cap

MIB = 1024 * 1024


@pytest.fixture
def tree(monkeypatch, tmp_path):
    """Use a private mock hierarchy and a known independent host measurement."""
    group = tmp_path / "worker"
    leaf = group / "small"
    leaf.mkdir(parents=True)
    proc = tmp_path / "membership"
    proc.write_text("0::/worker/small\n", encoding="utf-8")
    monkeypatch.setattr(cap.sys, "platform", "linux")
    monkeypatch.setattr(cap, "_PROC_SELF_CGROUP", str(proc))
    monkeypatch.setattr(cap, "_CGROUP_ROOT", str(tmp_path))
    monkeypatch.setattr(cap, "_linux_mem_available_mb", lambda: 10240)
    monkeypatch.setattr(cap, "_linux_mem_total_mb", lambda: 32768)
    monkeypatch.setenv("PRECIS_HOST_MEM_RESERVE_MB", "128")
    return tmp_path, group, leaf


def _memory(directory, limit, current):
    for key, n in {"max": limit, "current": current}.items():
        if n is not None:
            (directory / f"memory.{key}").write_text(f"{n}\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("parent", "local", "free"),
    [
        ((16000 * MIB, 15000 * MIB), (7000 * MIB, 500 * MIB), 1000),
        ((16000 * MIB, 15000 * MIB), (7000 * MIB, 6500 * MIB + 1), 499),
        ((1000 * MIB, 2000 * MIB), ("max", 0), 0),
        ((7000 * MIB, 6990 * MIB), ("max", 0), 10),
        ((20000 * MIB, 0), ("max", 0), 10240),
        (("max", 100 * MIB), (800 * MIB, None), 800),
        ((2000 * MIB, 100 * MIB), ("bad", 200 * MIB), 1900),
        ((2000 * MIB, 100 * MIB), (800 * MIB, -10 * MIB), 800),
    ],
)
def test_bound_live_free_before_reserve(tree, parent, local, free):
    """Use the smallest available amount across host and visible ancestors."""
    _, group, leaf = tree
    _memory(group, *parent)
    _memory(leaf, *local)
    assert cap.mem_free_mb() == max(free - 128, 0)


def test_root_quota_resizes_without_a_process_restart(tree):
    """The live reading must track new room, including a real zero."""
    root, _, _ = tree
    _memory(root, 4096 * MIB, 0)
    assert cap.mem_free_mb() == 4096 - 128
    _memory(root, 1024 * MIB, 1024 * MIB)
    assert cap.mem_free_mb() == 0
    _memory(root, 4096 * MIB, 512 * MIB)
    assert cap.mem_free_mb() == 4096 - 512 - 128


def test_mac_does_not_apply_linux_group_fixture(tree, monkeypatch):
    """A Darwin process uses its own native measurement."""
    _memory(tree[0], 1024 * MIB, 1024 * MIB)
    monkeypatch.setattr(cap.sys, "platform", "darwin")
    monkeypatch.setattr(cap, "_linux_mem_available_mb", lambda: None)
    monkeypatch.setattr(cap, "_macos_mem_free_pct", lambda: 25.0)
    monkeypatch.setattr(cap, "_darwin_mem_total_mb", lambda: 8192)
    assert cap.mem_free_mb() == 2048 - 128
