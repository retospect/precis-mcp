"""Per-host memory budget for the GB10 lane layout (host-lanes, 2026-10-15).

cedar wedged twice on 2026-10-15: vLLM at 0.70 plus a 56G compute lane, a
24G sandbox lane and a 24G worker summed far past its 121 GiB. The hardening
role now derives every lane cap from the inventory group that places the lane
and renders one plan (templates/memory-budget.json.j2) that both writes the
drop-ins and asserts the budget. These tests render that same template for
every combination of lane-placing groups, using the role defaults, so a cap or
LLM-fraction change that would overcommit some host fails here.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml
from jinja2.nativetypes import NativeEnvironment

_DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
_ROLES = _DEPLOY / "roles"
_HARDENING = _ROLES / "hardening"

# Every inventory group that places a lane or an LLM on a Linux host.
# agent_sandbox_lane: play 35's dynamic group — declared members plus hosts
# adopted for an installed precis-worker-sandbox unit (gr485861).
_LANE_GROUPS = (
    "serving",
    "compute",
    "agent_sandbox_hosts",
    "agent_sandbox_lane",
    "inference",
    "vllm_serving",
    "sglang_serving",
)


def _yaml(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def _defaults() -> dict[str, Any]:
    return _yaml(_HARDENING / "defaults" / "main.yml")


def _llm_lanes() -> list[dict[str, Any]]:
    """host_llm_lanes resolved the way memory_budget.yml resolves them."""
    return [
        {
            "group": "vllm_serving",
            "fraction": _yaml(_ROLES / "vllm" / "defaults" / "main.yml")[
                "vllm_gpu_memory_utilization"
            ],
        },
        {
            "group": "sglang_serving",
            "fraction": _yaml(_ROLES / "sglang" / "defaults" / "main.yml")[
                "sglang_mem_fraction_static"
            ],
        },
    ]


def _env() -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.Undefined)
    env.filters["regex_replace"] = lambda s, pat, rep="": re.sub(pat, rep, str(s))
    env.filters["intersect"] = lambda a, b: [x for x in a if x in b]
    return env


def _plan(group_names: list[str], **overrides: Any) -> dict[str, Any]:
    ctx = {k: v for k, v in _defaults().items() if k != "host_llm_lanes"}
    ctx["host_llm_lanes"] = _llm_lanes()
    ctx["group_names"] = group_names
    ctx.update(overrides)
    src = (_HARDENING / "templates" / "memory-budget.json.j2").read_text(
        encoding="utf-8"
    )
    plan: dict[str, Any] = json.loads(_env().from_string(src).render(**ctx))
    return plan


def _gib(size: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgt]?)", size.strip().lower())
    assert m, size
    scale = {"k": 1 / 1024**2, "m": 1 / 1024, "g": 1.0, "t": 1024.0, "": 1 / 1024**3}
    return float(m.group(1)) * scale[m.group(2)]


def _combos() -> list[tuple[str, ...]]:
    out: list[tuple[str, ...]] = []
    for n in range(len(_LANE_GROUPS) + 1):
        out.extend(itertools.combinations(_LANE_GROUPS, n))
    return out


def _excluded(groups: tuple[str, ...]) -> bool:
    pairs = _defaults()["host_lane_exclusive_groups"]
    return any(set(p) <= set(groups) for p in pairs)


@pytest.mark.parametrize("groups", _combos(), ids=lambda g: "+".join(g) or "none")
def test_every_allowed_lane_combination_fits(groups: tuple[str, ...]) -> None:
    plan = _plan(list(groups))
    if _excluded(groups):
        assert plan["exclusive"], plan
        return
    assert plan["exclusive"] == []
    if "inference" in groups:
        # 20b's collapsed worker carries no lane cap: uncapped by default, so
        # an inference host is refused until precis_worker_memory_max is set.
        assert plan["uncapped"] == ["precis-worker.service"], plan
        return
    assert plan["uncapped"] == []
    assert plan["total_mib"] <= plan["limit_mib"], plan["items"]


def test_cedar_2026_10_15_layout_is_refused() -> None:
    """The layout that wedged cedar: vLLM 0.70, compute 56G, sandbox 24G, worker 24G."""
    plan = _plan(
        ["serving", "compute", "agent_sandbox_hosts", "vllm_serving"],
        host_lane_exclusive_groups=[],
        precis_worker_memory_overrides={
            "precis-worker": {"memory_high": "20G", "memory_max": "24G"},
            "precis-worker-compute": {"memory_high": "40G", "memory_max": "56G"},
            "precis-worker-sandbox": {"memory_high": "20G", "memory_max": "24G"},
        },
        host_llm_lanes=[{"group": "vllm_serving", "fraction": 0.70}],
    )
    assert plan["total_mib"] > plan["limit_mib"]


def test_llm_host_takes_no_science_lane() -> None:
    plan = _plan(["serving", "compute", "vllm_serving"])
    assert plan["exclusive"] == ["vllm_serving+compute"]


def test_unknown_llm_fraction_counts_the_whole_box() -> None:
    plan = _plan(
        ["serving", "vllm_serving"],
        host_llm_lanes=[{"group": "vllm_serving", "fraction": 1.0}],
    )
    assert plan["total_mib"] > plan["limit_mib"]


def test_lane_caps_win_over_top_level_and_overrides_win_over_lanes() -> None:
    plan = _plan(
        ["serving", "compute"],
        precis_worker_memory_high="20G",
        precis_worker_memory_max="24G",
        precis_worker_memory_overrides={"precis-worker-compute": {"memory_max": "30G"}},
    )
    units = {u["name"]: u for u in plan["units"]}
    lanes = {lane["lane"]: lane for lane in _defaults()["precis_lane_memory"]}
    assert (
        units["precis-worker.service"]["memory_max"] == lanes["heartbeat"]["memory_max"]
    )
    assert units["precis-worker-compute.service"]["memory_max"] == "30G"
    assert (
        units["precis-worker-compute.service"]["memory_high"]
        == lanes["compute"]["memory_high"]
    )
    # Not placed here: the top-level values still apply, and nothing is counted.
    assert units["precis-worker-sandbox.service"]["placed"] is False
    assert units["precis-worker-sandbox.service"]["memory_max"] == "24G"
    assert not any("sandbox" in label for label, _ in plan["items"])


def test_extra_reserve_and_guard_units_count() -> None:
    base = _plan(["compute"])["total_mib"]
    plan = _plan(
        ["compute"],
        host_memory_extra_reserve="6G",
        host_memory_guard_units=[{"name": "x.service", "memory_max": "2G"}],
    )
    assert plan["total_mib"] == base + 8 * 1024


def test_size_parsing() -> None:
    plan = _plan(
        [],
        host_memory_guard_units=[
            {"name": "a.service", "memory_max": "1536M"},
            {"name": "b.service", "memory_max": "2g"},
            {"name": "c.service", "memory_max": "infinity"},
        ],
    )
    items = dict(plan["items"])
    assert items["unit a.service"] == 1536
    assert items["unit b.service"] == 2048
    assert items["unit c.service"] == 0
    assert plan["limit_mib"] == 121 * 1024


def test_gpu_container_reserve_covers_the_fold_cap() -> None:
    lanes = {lane["lane"]: lane for lane in _defaults()["precis_lane_memory"]}
    fold = _yaml(_ROLES / "alphafold" / "defaults" / "main.yml")["alphafold_mem_limit"]
    assert _gib(fold) <= _gib(lanes["compute"]["container_reserve"])


def test_gpu_container_reserve_covers_the_dft_cap() -> None:
    """gr489395: the gpaw relax container rides the same compute lane
    container_reserve the fold cap is sized against — dft_mem_limit must
    fit inside it, or a relax pushes the host past its budget."""
    lanes = {lane["lane"]: lane for lane in _defaults()["precis_lane_memory"]}
    dft = _yaml(_ROLES / "dft" / "defaults" / "main.yml")["dft_mem_limit"]
    assert _gib(dft) <= _gib(lanes["compute"]["container_reserve"])


def test_sandbox_container_reserve_covers_the_executor_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deploy leaves PRECIS_SANDBOX_MEMORY unset, so the executor's own
    resolution sizes the container. Ask it directly rather than regex its
    source: since gr595538 the unset-env cap is a branch (8g, or a bumped
    ``meta.footprint_req``), not one ``or "8g"`` literal. This covers the
    first-attempt cap; the memory-kill retry's bumped cap and in-flight
    concurrency are budgeted by the two gr764816 tests below."""
    from precis.workers.executors.claude_docker import _cgroup_caps

    monkeypatch.delenv("PRECIS_SANDBOX_MEMORY", raising=False)
    monkeypatch.delenv("PRECIS_SANDBOX_MEMORY_RESERVE", raising=False)
    lanes = {lane["lane"]: lane for lane in _defaults()["precis_lane_memory"]}
    memory = _cgroup_caps(None)[0]
    assert _gib(memory) <= _gib(lanes["sandbox"]["container_reserve"])


def test_sandbox_reserve_knob_clamps_the_memory_kill_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr764816: the memory-kill retry's bumped ``meta.footprint_req``
    (8192 × MEMORY_KILL_BUMP 1.5 = 12288, gr595538) sized the retry 4 GiB
    past the lane's 8G container_reserve, with no ceiling. Play 35 now
    exports the plan's reserve as PRECIS_SANDBOX_MEMORY_RESERVE and the
    executor clamps at it: the bump escalates within the budgeted reserve,
    never past it."""
    from precis.utils.container_limits import container_size_mb
    from precis.workers.executors.claude_docker import _cgroup_caps

    monkeypatch.delenv("PRECIS_SANDBOX_MEMORY", raising=False)
    lanes = {lane["lane"]: lane for lane in _defaults()["precis_lane_memory"]}
    reserve = str(lanes["sandbox"]["container_reserve"])
    reserve_mb = container_size_mb(reserve)
    assert reserve_mb is not None
    bumped = {"footprint_req": 12288}

    # Without the knob the bump sizes past the reserve — the gr764816 hole.
    monkeypatch.delenv("PRECIS_SANDBOX_MEMORY_RESERVE", raising=False)
    hole = container_size_mb(_cgroup_caps(bumped)[0])
    assert hole is not None and hole > reserve_mb

    # With the lane's deploy reserve exported, retry and first attempt
    # both stay within it.
    monkeypatch.setenv("PRECIS_SANDBOX_MEMORY_RESERVE", reserve)
    retry_cap = container_size_mb(_cgroup_caps(bumped)[0])
    first_cap = container_size_mb(_cgroup_caps(None)[0])
    assert retry_cap is not None and retry_cap <= reserve_mb
    assert first_cap is not None and first_cap <= reserve_mb

    # The operator pin can tighten the cap, and the reserve also bounds
    # pins that would exceed the host budget.
    monkeypatch.setenv("PRECIS_SANDBOX_MEMORY", "12g")
    assert container_size_mb(_cgroup_caps(bumped)[0]) == reserve_mb
    monkeypatch.setenv("PRECIS_SANDBOX_MEMORY", "4g")
    assert _cgroup_caps(bumped)[0] == "4g"


_SANDBOX_LANE_GROUPS = ("agent_sandbox_hosts", "agent_sandbox_lane")


def _sandbox_lane_play() -> dict[str, Any]:
    doc = yaml.safe_load(
        (_DEPLOY / "playbooks" / "35-precis-worker-sandbox.yml").read_text(
            encoding="utf-8"
        )
    )
    plays = [
        p
        for p in doc
        if p.get("name") == "Deploy the sandbox_run worker lane (agent_sandbox_lane)"
    ]
    assert len(plays) == 1
    return plays[0]


def _play_sandbox_pin(plan: dict[str, Any]) -> dict[str, float]:
    """Render the environment exported by play 35's service unit."""
    play = _sandbox_lane_play()
    env = NativeEnvironment(undefined=jinja2.StrictUndefined)
    env.filters["combine"] = lambda left, right: {**left, **right}
    ctx: dict[str, Any] = {
        "host_memory_plan": plan,
        "precis_shared_env": {},
        "_sb_venv": "/opt/precis/venv",
        "_sb_dsn": "postgresql:///precis",
        "inventory_hostname": "maple",
        "groups": {"agent_sandbox_hosts": ["maple"]},
        "nas_root": "/mnt/nas",
    }
    for name in (
        "_sb_reserve_mib",
        "_sb_headroom_mib",
        "_sb_concurrency",
        "_sb_reserve_env",
    ):
        ctx[name] = env.from_string(play["vars"][name]).render(**ctx)
    (unit_env,) = (
        task["vars"]["service_unit_env"]
        for task in play["tasks"]
        if "service_unit_env" in task.get("vars", {})
    )
    exported: object = env.from_string(unit_env).render(**ctx)
    assert isinstance(exported, dict)
    return {
        "reserve_mib": _gib(exported["PRECIS_SANDBOX_MEMORY_RESERVE"]) * 1024,
        "concurrency": int(exported["PRECIS_SANDBOX_CONCURRENCY"]),
    }


@pytest.mark.parametrize("groups", _combos(), ids=lambda g: "+".join(g) or "none")
def test_sandbox_concurrency_pin_matches_the_budget(
    groups: tuple[str, ...],
) -> None:
    """gr764816: two 8g containers (PRECIS_SANDBOX_CONCURRENCY default 2)
    ran under one 8G container_reserve. Play 35 now pins the concurrency
    per host out of the memory plan — 2 only where a second
    reserve-sized container fits the lane-combination budget (headroom ≥
    reserve: compute+sandbox, serving+sandbox), else 1
    (serving+sandbox+sglang) — and exports the plan's reserve as the
    executor's per-container cap, so concurrency × cap fits the budget."""
    if not set(groups) & set(_SANDBOX_LANE_GROUPS):
        pytest.skip("no sandbox lane placed")
    if _excluded(groups) or "inference" in groups:
        pytest.skip("layout refused by the budget (see the combination test)")
    plan = _plan(list(groups))
    reserve_item = dict(plan["items"])["containers sandbox"]
    pin = _play_sandbox_pin(plan)
    # The executor's cap knob IS the budgeted reserve, not a copy that can
    # drift from it.
    assert pin["reserve_mib"] == reserve_item
    headroom = plan["limit_mib"] - plan["total_mib"]
    assert pin["concurrency"] == (2 if headroom >= reserve_item else 1)
    # The plan counts one reserve; concurrency × cap must fit the budget.
    total = plan["total_mib"] - reserve_item + pin["concurrency"] * pin["reserve_mib"]
    assert total <= plan["limit_mib"], plan["items"]


def test_lane_plays_run_the_budget_check() -> None:
    """The check must run on the play that lands the lane — for 35 that is
    the second play (the first only builds agent_sandbox_lane, and a
    budget check there would run before group_by populates it, so an
    adopted host's plan could not count the lane anyway)."""
    lane_plays = {
        "35-precis-worker-sandbox.yml": (
            "Deploy the sandbox_run worker lane (agent_sandbox_lane)"
        ),
        "43-precis-worker-compute.yml": (
            "Deploy the dedicated GPU/compute worker lane (job_ssh_node only)"
        ),
        "49-vllm.yml": "Run vLLM on the dedicated serving host",
        "49a-sglang.yml": "Run SGLang on the dedicated serving host",
    }
    for play, lane_play in lane_plays.items():
        doc = yaml.safe_load((_DEPLOY / "playbooks" / play).read_text(encoding="utf-8"))
        found = [p for p in doc if p.get("name") == lane_play]
        assert len(found) == 1, (play, lane_play)
        roles = [
            t.get("ansible.builtin.import_role", {})
            for t in found[0].get("pre_tasks", [])
        ]
        assert {"name": "hardening", "tasks_from": "memory_budget"} in roles, play


def test_drop_ins_follow_the_plan() -> None:
    tasks = yaml.safe_load(
        (_HARDENING / "tasks" / "main.yml").read_text(encoding="utf-8")
    )
    names = [t.get("name", "") for t in tasks]
    plan_at = names.index("Plan + budget-check this host's lane memory (Linux)")
    for name in (
        "Ensure precis worker memory-guard drop-in dirs (Linux)",
        "Memory-guard drop-in for precis worker units (Linux)",
    ):
        i = names.index(name)
        assert i > plan_at
        assert tasks[i]["loop"] == "{{ host_memory_plan.units | default([]) }}"
