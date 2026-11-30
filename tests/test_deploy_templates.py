"""Regression for the 2026-08-02 incident (gr197478): commit 23ff8cf8 dropped
the inline DB password from ``deploy/roles/asa_bot/templates/claude_mcp.json.j2``
without pinning ``PGPASSFILE`` in the same env block, so the rendered config
carried a passwordless ``PRECIS_DATABASE_URL`` with no compensating auth
channel — ``precis serve`` couldn't authenticate, no ``mcp__precis__*`` tool
ever registered, and 21 consecutive review passes over ~4.6 days went
undetected (the tool-starvation guard in ``src/precis/workers/review.py``
now catches the *symptom*; this test catches the *template regression*
directly, before it ships).
"""

from __future__ import annotations

from pathlib import Path

import jinja2

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TEMPLATE = (
    _REPO_ROOT / "deploy" / "roles" / "asa_bot" / "templates" / "claude_mcp.json.j2"
)

#: Minimal vars the template needs to render. ``hostvars``/``postgres_host``
#: mirror ansible's own name-then-index-by-name idiom; everything else the
#: template guards with a ``| default(...)`` filter except these two + the
#: pgbouncer port + the pgpass path, which are unconditionally interpolated.
_RENDER_VARS: dict[str, object] = {
    "postgres_host": "pg_primary",
    "hostvars": {"pg_primary": {"ansible_host": "203.0.113.10"}},
    "pgbouncer_port": 6432,
    "claude_mcp_pgpass_file": "/home/deploy/.pgpass",
}


def _render(**extra: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    # ansible's `bool` filter (jinja2 core has none): the DSN user keys on
    # precis_db_own_cutover_done | default(false) | bool.
    env.filters["bool"] = lambda v: str(v).strip().lower() in {"1", "true", "yes", "on"}
    template = env.from_string(_TEMPLATE.read_text(encoding="utf-8"))
    return template.render(**_RENDER_VARS, **extra)


def test_template_renders_to_valid_json() -> None:
    """Sanity: the jinja source (minus its ``{# #}`` comments) is valid JSON —
    a template rendering to broken JSON would break ``precis serve`` startup
    on every host, independent of the credential question below."""
    import json

    parsed = json.loads(_render())
    assert "precis" in parsed["mcpServers"]


def test_rendered_precis_env_has_a_compensating_auth_channel() -> None:
    """The regression this test exists for: a rendered ``PRECIS_DATABASE_URL``
    with no inline password MUST be paired with a ``PGPASSFILE`` entry (or
    carry the password inline itself) — never neither, which is exactly the
    passwordless-DSN-with-no-auth-channel shape 23ff8cf8 shipped."""
    import json

    parsed = json.loads(_render())
    env = parsed["mcpServers"]["precis"]["env"]

    dsn = env.get("PRECIS_DATABASE_URL", "")
    assert dsn, "PRECIS_DATABASE_URL must render to a non-empty DSN"
    # ``scheme://<userinfo>@host[:port]/db`` — the password lives in the
    # userinfo segment (before the first ``@``, as ``user:password``), so a colon there means an
    # inline password; no ``@`` at all means no userinfo, hence no password.
    userinfo = dsn.split("://", 1)[-1].split("@", 1)[0] if "@" in dsn else ""
    dsn_has_inline_password = ":" in userinfo

    pgpassfile = env.get("PGPASSFILE", "")

    assert dsn_has_inline_password or pgpassfile, (
        "rendered precis MCP env carries a passwordless PRECIS_DATABASE_URL "
        f"({dsn!r}) with no PGPASSFILE to compensate — this is the exact "
        "shape of the 2026-08-02 incident (23ff8cf8, gr197478): precis "
        "serve cannot authenticate and its tools silently never register."
    )
    # The current template's actual choice (PGPASSFILE, not an inline
    # password) — pin it so a future edit that swaps the auth channel is a
    # deliberate, reviewed decision rather than a silent drop.
    assert not dsn_has_inline_password
    assert pgpassfile == "/home/deploy/.pgpass"


def test_python_roots_passes_through_unless_pinned() -> None:
    """gr477865: unset/empty ``precis_python_roots`` must NOT pin the stdio
    server's PRECIS_PYTHON_ROOTS to "" (that shadowed plan_tick's per-tick
    overlay); it renders the ``${VAR:-}`` pass-through. A set var is kept."""
    import json

    def roots(**extra: object) -> str:
        env = json.loads(_render(**extra))["mcpServers"]["precis"]["env"]
        return env["PRECIS_PYTHON_ROOTS"]

    passthrough = "${PRECIS_PYTHON_ROOTS:-}"
    assert roots() == passthrough
    assert roots(precis_python_roots="") == passthrough
    assert roots(precis_python_roots="main:/srv/repo") == "main:/srv/repo"


def test_rendered_pgpassfile_is_not_blank() -> None:
    """A rendered-but-empty ``PGPASSFILE`` (e.g. ``claude_mcp_pgpass_file``
    silently defaulting to ``''``) would satisfy the "key exists" half of the
    guard above while still leaving the server unauthenticated — the key
    must carry a real path."""
    import json

    parsed = json.loads(_render())
    env = parsed["mcpServers"]["precis"]["env"]
    assert env.get("PGPASSFILE", "").strip() != ""


# ── gr208726: every worker launch unit must pin PGPASSFILE on BOTH OSes ──
#
# The collapsed worker's darwin env used to rely on libpq resolving
# ``~/.pgpass`` from the home directory — but the short-lived ``precis`` CLI
# subprocesses a plan_tick session's Bash tool spawns hit transient
# home-directory-lookup failures under deploy/memory load (getpwuid via the
# directory service), surfacing as ``fe_sendauth: no password supplied``
# bursts. The env pin removes that resolution path entirely; these tests keep
# a future edit from quietly re-narrowing the pin to one OS.

_WORKER_UNIT_SOURCES = [
    _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml",
    _REPO_ROOT / "deploy" / "playbooks" / "20c-precis-heartbeat-serving.yml",
    _REPO_ROOT / "deploy" / "playbooks" / "20d-precis-worker-drain.yml",
    _REPO_ROOT / "deploy" / "playbooks" / "20e-precis-worker-agentlane.yml",
    _REPO_ROOT
    / "deploy"
    / "roles"
    / "precis_worker"
    / "templates"
    / "precis-worker.plist.j2",
    _REPO_ROOT
    / "deploy"
    / "roles"
    / "precis_worker"
    / "templates"
    / "precis-worker.service.j2",
    _REPO_ROOT
    / "deploy"
    / "roles"
    / "precis_worker_agent"
    / "templates"
    / "precis-worker-agent.plist.j2",
    _REPO_ROOT
    / "deploy"
    / "roles"
    / "precis_worker_agent"
    / "templates"
    / "precis-worker-agent.service.j2",
]


def test_every_worker_unit_pins_pgpassfile() -> None:
    """Each worker launch-unit source (live collapsed/heartbeat/drain
    playbooks + the split-unit rollback templates, both OSes) must mention a
    ``PGPASSFILE`` pin somewhere in its env definition."""
    for src in _WORKER_UNIT_SOURCES:
        assert "PGPASSFILE" in src.read_text(encoding="utf-8"), (
            f"{src.relative_to(_REPO_ROOT)} defines a worker launch unit with "
            "no PGPASSFILE pin — its passwordless agent_rw DSN then depends on "
            "libpq's home-directory resolution, the gr208726 failure mode."
        )


def _render_collapsed_worker_base_env(os_family: str) -> dict[str, str]:
    """Render 20b's ``_l_b_base_env`` jinja expression for one OS family,
    with ansible's ``combine`` filter stubbed and every interpolated var
    given a placeholder."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    expr = plays[0]["vars"]["_l_b_base_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)

    def _combine(base: dict, extra: dict) -> dict:
        return {**base, **extra}

    env.filters["combine"] = _combine
    rendered = env.from_string(expr).render(
        os_family=os_family,
        precis_shared_env={},
        precis_identity_env={},
        precis_worker_venv="/opt/precis/venv",
        precis_worker_dsn="postgresql://agent_rw@203.0.113.10:6432/precis_prod",
        precis_worker_hf_home="/var/lib/precis/hf-cache",
        precis_worker_embedder="remote",
        precis_worker_embedder_url="http://127.0.0.1:8181",
    )
    assert isinstance(rendered, dict), f"_l_b_base_env rendered to {type(rendered)}"
    return rendered


def test_collapsed_worker_env_pins_pgpassfile_on_both_oses() -> None:
    """The rendered collapsed-worker env must carry the per-OS ``PGPASSFILE``
    path — the darwin branch is the gr208726 regression (it used to be
    linux-only)."""
    darwin = _render_collapsed_worker_base_env("darwin")
    assert darwin.get("PGPASSFILE") == "/Users/deploy/.pgpass"
    linux = _render_collapsed_worker_base_env("linux")
    assert linux.get("PGPASSFILE") == "/home/deploy/.pgpass"


def _render_collapsed_worker_fix_env(*, gateway: bool, enabled: bool) -> dict[str, str]:
    """Render 20b's ``_l_b_fix_env`` (dark-factory fix-lane env) for one
    host/gate combination — same stub idiom as
    :func:`_render_collapsed_worker_base_env`."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    expr = plays[0]["vars"]["_l_b_fix_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    rendered = env.from_string(expr).render(
        inventory_hostname="host-a",
        groups={"gateway": ["host-a"] if gateway else ["host-b"]},
        precis_fix_lane_enabled=enabled,
    )
    assert isinstance(rendered, dict), f"_l_b_fix_env rendered to {type(rendered)}"
    return rendered


def test_collapsed_worker_chase_env_renders_on_every_darwin_host() -> None:
    """gr333965: the taproot-chase forward-bridge pair
    (``PRECIS_TAPROOT_CHASE_ENABLED`` / ``PRECIS_CHASE_LLM``) must render for
    EVERY darwin host this play reaches, not just whichever host_var-flagged
    host happens to opt in — ``chase``/finding_chase is a default-profile
    system pass (``default_profiles=_SYS``, no ``capability_env`` gate), so
    it runs on every one of them regardless. The old per-host
    ``precis_worker_taproot_chase`` opt-in (mirrored here by simply never
    passing it) left alder, also darwin, without the LLM-verifier hook
    even though its collapsed unit runs the identical pass maple's does —
    the taproot forward-bridge never fired there. Deliberately omits
    ``precis_worker_taproot_chase`` from the render vars so a regression
    back to host_var-gating (undefined → ``default(false)`` → absent) would
    fail this assertion instead of silently passing."""
    darwin = _render_collapsed_worker_base_env("darwin")
    assert darwin.get("PRECIS_TAPROOT_CHASE_ENABLED") == "1"
    assert darwin.get("PRECIS_CHASE_LLM") == "1"
    # Linux never carried the pair (precis-worker.service.j2 has no
    # equivalent block) — pin the OS split stays intact.
    linux = _render_collapsed_worker_base_env("linux")
    assert "PRECIS_TAPROOT_CHASE_ENABLED" not in linux
    assert "PRECIS_CHASE_LLM" not in linux


def _render_sandbox_worker_env() -> dict[str, str]:
    """Render 35-precis-worker-sandbox.yml's ``service_unit_env`` expression
    — same stub idiom as :func:`_render_collapsed_worker_base_env`, plus the
    play's own ``_sb_*`` derivations (gr764816: the unit env references
    ``_sb_concurrency``/``_sb_reserve_env``, rendered here from the play's
    ``vars:`` exactly as tests/test_deploy_memory_budget.py does, with no
    ``host_memory_plan`` — the play's documented no-plan branch: no reserve
    env, concurrency 1)."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "35-precis-worker-sandbox.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    play = next(
        p
        for p in plays
        if any("service_unit_env" in t.get("vars", {}) for t in p.get("tasks", []))
    )
    render_task = next(
        t for t in play.get("tasks", []) if "service_unit_env" in t.get("vars", {})
    )
    expr = render_task["vars"]["service_unit_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)

    def _combine(base: dict, extra: dict) -> dict:
        return {**base, **extra}

    env.filters["combine"] = _combine
    ctx: dict[str, object] = {
        "precis_shared_env": {},
        "precis_identity_env": {},
        "_sb_venv": "/opt/precis/venv",
        "_sb_dsn": "postgresql://agent_rw@203.0.113.10:6432/precis_prod",
        "inventory_hostname": "cedar",
        "groups": {"agent_sandbox_hosts": ["cedar"]},
        "nas_root": "/mnt/archive/nas0",
    }
    for name in (
        "_sb_reserve_mib",
        "_sb_headroom_mib",
        "_sb_concurrency",
        "_sb_reserve_env",
    ):
        ctx[name] = env.from_string(play["vars"][name]).render(**ctx)
    rendered = env.from_string(expr).render(**ctx)
    assert isinstance(rendered, dict), f"service_unit_env rendered to {type(rendered)}"
    return rendered


def test_sandbox_worker_env_sets_precis_root() -> None:
    """gr333438 (ops half): cedar's sandbox_run lane must export
    PRECIS_ROOT (utils/workspace.py) so a sandboxed job can resolve its
    workspace files — the value must track the same fleet-wide
    ``nas_root``-derived path every other node uses (roles/asa_bot's
    ``precis_root`` default), not a hand-picked literal."""
    env = _render_sandbox_worker_env()
    assert env.get("PRECIS_ROOT") == "/mnt/archive/nas0/precis_root"


def _render_agentlane_env(**render_vars: object) -> dict[str, str]:
    """Render 20e's ``service_unit_env`` (the dedicated gateway agent lane)
    with the ansible-only filters stubbed — ``combine`` is a plain dict
    merge here — and the play-level ``_agentlane_*`` facts pinned."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20e-precis-worker-agentlane.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    task = next(
        t for t in plays[0]["tasks"] if "service_unit_env" in (t.get("vars") or {})
    )
    expr = task["vars"]["service_unit_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)

    def _combine(base: dict[str, str], *others: dict[str, str]) -> dict[str, str]:
        out = dict(base)
        for o in others:
            out.update(o)
        return out

    env.filters["combine"] = _combine
    rendered = env.from_string(expr).render(
        precis_shared_env={},
        precis_identity_env={},
        _agentlane_venv="/opt/precis/venv",
        _agentlane_dsn="postgresql://agent_rw@db/precis_prod",
        _agentlane_mcp_config="/Users/deploy/.claude/mcp.json",
        **render_vars,
    )
    assert isinstance(rendered, dict), f"service_unit_env rendered to {type(rendered)}"
    return rendered


def test_agentlane_carries_the_container_gate_and_autopromote_like_20b() -> None:
    """gr346813: the agent lane claims most claude_inproc jobs on the gateway,
    so it must carry the same §13 container env (PRECIS_AGENT_CONTAINER
    behind ``precis_agent_container_enabled``, plus bin + image) and the
    same PRECIS_DIAGNOSE_AUTOPROMOTE as 20b's collapsed unit — otherwise
    every diagnose/fix job it wins cancels on the gr179498 fail-closed gate
    while the collapsed unit's few wins succeed (the "flap")."""
    armed = _render_agentlane_env(
        precis_fix_lane_enabled=True, precis_agent_container_enabled=True
    )
    assert armed["PRECIS_AGENT_CONTAINER"] == "1"
    assert armed["PRECIS_CONTAINER_BIN"] == "/opt/homebrew/bin/docker"
    assert armed["PRECIS_AGENT_IMAGE"] == "precis-agent:latest"
    assert armed["PRECIS_DIAGNOSE_AUTOPROMOTE"] == "1"
    assert armed["PRECIS_FIX_WORK_DIR"] == "/Users/deploy/precis-fix-work"
    assert armed["PRECIS_PROCESS"] == "precis-worker-agentlane"

    gate_off = _render_agentlane_env(
        precis_fix_lane_enabled=True, precis_agent_container_enabled=False
    )
    assert "PRECIS_AGENT_CONTAINER" not in gate_off
    assert gate_off["PRECIS_CONTAINER_BIN"] == "/opt/homebrew/bin/docker"

    lane_off = _render_agentlane_env(precis_agent_container_enabled=True)
    assert "PRECIS_DIAGNOSE_AUTOPROMOTE" not in lane_off
    assert "PRECIS_FIX_WORK_DIR" not in lane_off
    assert lane_off["PRECIS_AGENT_CONTAINER"] == "1"


def test_agentlane_carries_the_embedder_env_its_job_inproc_lane_needs() -> None:
    """The agent lane drains ``job_inproc`` too, and its only job_type
    (``embed_batch``) resolves the embedder through ``load_config()`` —
    whose default is the non-production ``mock`` backend. Without
    PRECIS_EMBEDDER/PRECIS_EMBEDDER_URL in this unit's env every
    embed_batch it won (41 on maple, 2026-09-22 → 09-25) died on
    ``chunk_embeddings_embedder_fkey`` (``Key (embedder)=(mock)``), the
    gr346813 shape one env key over. Same pair as 20b's §F-b block; the
    role defaults are out of scope here, so the play-level ``default``
    filters must yield the production values on their own."""
    env = _render_agentlane_env()
    assert env["PRECIS_EMBEDDER"] == "remote"
    assert env["PRECIS_EMBEDDER_URL"] == "http://127.0.0.1:8181"

    pinned = _render_agentlane_env(
        precis_worker_agent_embedder="remote",
        precis_worker_agent_embedder_url="http://127.0.0.1:9181",
    )
    assert pinned["PRECIS_EMBEDDER_URL"] == "http://127.0.0.1:9181"


def test_collapsed_worker_fix_lane_env_is_gated() -> None:
    """The fix-lane env (PRECIS_FIX_WORK_DIR / PRECIS_FIX_REPO_DIR plus the
    lane-arming flag PRECIS_DIAGNOSE_AUTOPROMOTE) renders ONLY on a gateway
    host with ``precis_fix_lane_enabled`` set — everywhere else the block
    must be empty, so an unarmed host neither advertises the ``clones_dir``
    capability, nor lets a soft-fallback-routed diagnose job half-run, nor
    auto-promotes diagnoses (docs/runbooks/fix-gripe-ops.md, gripe
    210007)."""
    armed = _render_collapsed_worker_fix_env(gateway=True, enabled=True)
    # 367779ca armed diagnose auto-promote here; the groomer is NOT an env
    # switch post-§L (an `enable_env` pass runs only with a service_config
    # row) — its arming is the seed-loop entry tested below, and a
    # PRECIS_BACKLOG_GROOM_ENABLED export here would be an inert decoy.
    assert armed == {
        "PRECIS_FIX_WORK_DIR": "/Users/deploy/precis-fix-work",
        "PRECIS_FIX_REPO_DIR": "/Users/deploy/precis-fix-repo",
        "PRECIS_DIAGNOSE_AUTOPROMOTE": "1",
    }
    assert "PRECIS_BACKLOG_GROOM_ENABLED" not in armed
    assert _render_collapsed_worker_fix_env(gateway=True, enabled=False) == {}
    assert _render_collapsed_worker_fix_env(gateway=False, enabled=True) == {}


def _render_collapsed_worker_slice_env(
    *, gateway: bool, fix_lane: bool, **extra: object
) -> dict[str, str]:
    """Render 20b's ``_l_b_slice_env`` (the slice root the heartbeat's
    ``repo_checkout`` probe reads) for one host/gate combination — same stub
    idiom as :func:`_render_collapsed_worker_fix_env`."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    expr = plays[0]["vars"]["_l_b_slice_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    rendered = env.from_string(expr).render(
        inventory_hostname="host-a",
        groups={"gateway": ["host-a"] if gateway else ["host-b"]},
        precis_fix_lane_enabled=fix_lane,
        **extra,
    )
    assert isinstance(rendered, dict), f"_l_b_slice_env rendered to {type(rendered)}"
    return rendered


def test_collapsed_worker_slice_root_renders_on_the_gateway_unarmed() -> None:
    """``PRECIS_SLICE_ROOT`` renders on the gateway whether or not the fix
    lane is armed: the collapsed worker is the gateway's only heartbeating
    unit, so its ``repo_checkout`` probe (workers/capability_probe.py) is
    what lets run_slice / land_slice / release_cut place at all. The r222
    redeploy (2026-11-05) re-rendered the plists from these templates with
    no slice root and every factory land queued fleet-wide (gripe 570787).
    Off the gateway the block is empty — there is no checkout to advertise.
    ``precis_slice_root`` overrides the fix lane's clone path."""

    def root(env: dict[str, str]) -> str | None:
        return env.get("PRECIS_SLICE_ROOT")

    expected = "/Users/deploy/precis-fix-repo"
    assert (
        root(_render_collapsed_worker_slice_env(gateway=True, fix_lane=False))
        == expected
    )
    assert (
        root(_render_collapsed_worker_slice_env(gateway=True, fix_lane=True))
        == expected
    )
    assert _render_collapsed_worker_slice_env(gateway=False, fix_lane=True) == {}
    assert (
        root(
            _render_collapsed_worker_slice_env(
                gateway=True, fix_lane=False, precis_fix_repo_dir="/srv/fix-repo"
            )
        )
        == "/srv/fix-repo"
    )
    assert (
        root(
            _render_collapsed_worker_slice_env(
                gateway=True, fix_lane=False, precis_slice_root="/srv/slices"
            )
        )
        == "/srv/slices"
    )


def test_collapsed_worker_advertises_the_devin_lane_on_the_gateway() -> None:
    """The heartbeat's ``devin_bin`` lane token (capability_probe,
    gr676054) is probed from 20b's env, the gateway's only heartbeating
    unit. The CLI sits in ``~/.local/bin``, off that unit's PATH, so without
    ``PRECIS_DEVIN_BIN`` the probe deletes the host's row and every
    devin-lane run_slice queues unplaceable (r317 restart, 2026-11-15,
    td684896). Same value as 20g's slices lane; off the gateway, nothing."""
    env = _render_collapsed_worker_slice_env(gateway=True, fix_lane=False)
    assert env["PRECIS_DEVIN_BIN"] == "/Users/deploy/.local/bin/devin"
    assert (
        _render_collapsed_worker_slice_env(
            gateway=True, fix_lane=False, precis_devin_bin="/opt/devin"
        )["PRECIS_DEVIN_BIN"]
        == "/opt/devin"
    )
    assert "PRECIS_DEVIN_BIN" not in _render_collapsed_worker_slice_env(
        gateway=False, fix_lane=False
    )


def _render_drain_base_env(**extra: object) -> dict[str, str]:
    """Render 20d's ``_drain_base_env`` (the env every ``worker-drain-<N>``
    lane exports) with the play's own local constants and a minimal stand-in
    for Ansible's ``combine`` filter (shallow dict merge, later wins)."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20d-precis-worker-drain.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    expr = plays[0]["vars"]["_drain_base_env"]

    def combine(base: dict[str, str], *rest: dict[str, str]) -> dict[str, str]:
        out = dict(base)
        for r in rest:
            out.update(r)
        return out

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    env.filters["combine"] = combine
    rendered = env.from_string(expr).render(
        precis_shared_env={},
        _drain_venv="/opt/precis/venv",
        _drain_dsn="postgresql://x@db/precis_prod",
        _drain_hf_home="/var/lib/precis/hf-cache",
        _drain_embedder="remote",
        _drain_embedder_url="http://127.0.0.1:8181",
        **extra,
    )
    assert isinstance(rendered, dict), f"_drain_base_env rendered to {type(rendered)}"
    return rendered


def test_drain_lanes_render_slice_root() -> None:
    """``PRECIS_SLICE_ROOT`` renders in the drain lanes' env: ``release_poll``
    is ``job_inproc``, these lanes claim it, and its engine-review-gate read
    (``_git_lands`` -> ``run_slice.slice_root``) fails closed without it
    ("engine review gate unreadable", gr610176). Same expression as 20b's
    ``_l_b_slice_env`` / 20g; the play is gateway-only, so no host gate.
    ``precis_slice_root`` overrides the fix lane's clone path."""
    assert (
        _render_drain_base_env()["PRECIS_SLICE_ROOT"] == "/Users/deploy/precis-fix-repo"
    )
    assert (
        _render_drain_base_env(precis_fix_repo_dir="/srv/fix-repo")["PRECIS_SLICE_ROOT"]
        == "/srv/fix-repo"
    )
    assert (
        _render_drain_base_env(precis_slice_root="/srv/slices")["PRECIS_SLICE_ROOT"]
        == "/srv/slices"
    )


def _render_collapsed_worker_slice_token_env(
    *, gateway: bool, **extra: object
) -> dict[str, str]:
    """Render 20b's ``_l_b_slice_token_env`` (the shared MCP's per-slice
    grant registry run_slice mints into) — same stub idiom as
    :func:`_render_collapsed_worker_slice_env`."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    expr = plays[0]["vars"]["_l_b_slice_token_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    rendered = env.from_string(expr).render(
        inventory_hostname="host-a",
        groups={"gateway": ["host-a"] if gateway else ["host-b"]},
        **extra,
    )
    assert isinstance(rendered, dict), (
        f"_l_b_slice_token_env rendered to {type(rendered)}"
    )
    return rendered


def test_collapsed_worker_slice_token_dir_renders_only_when_the_host_var_is_set() -> (
    None
):
    """``PRECIS_MCP_SLICE_TOKEN_DIR`` is the operator's mcp-http state dir, so
    it has no default: set ``precis_mcp_slice_token_dir`` for the gateway and
    the key renders there; unset or empty, the key is omitted (the worker then
    falls back to its own home, which no server reads, and the slice runs on
    the shared token). The r224 redeploy (2026-11-06) re-rendered the plists
    with the hand-set value gone and every slice since launched blind to the
    MCP, 401 for the whole session (gripe 571617). Off the gateway the block
    is empty."""
    token_dir = "/Users/operator/.cache/precis-mcp-http/slice-tokens"
    assert _render_collapsed_worker_slice_token_env(
        gateway=True, precis_mcp_slice_token_dir=token_dir
    ) == {"PRECIS_MCP_SLICE_TOKEN_DIR": token_dir}
    assert _render_collapsed_worker_slice_token_env(gateway=True) == {}
    assert (
        _render_collapsed_worker_slice_token_env(
            gateway=True, precis_mcp_slice_token_dir=""
        )
        == {}
    )
    assert (
        _render_collapsed_worker_slice_token_env(
            gateway=False, precis_mcp_slice_token_dir=token_dir
        )
        == {}
    )


def _render_collapsed_worker_slice_repos_env(
    *, gateway: bool, **extra: object
) -> dict[str, str]:
    """Render 20b's ``_l_b_slice_repos_env`` (a second repo's clone path) —
    same stub idiom as :func:`_render_collapsed_worker_slice_token_env`, plus
    a stand-in for Ansible's ``to_json`` filter."""
    import json

    import yaml
    from jinja2.nativetypes import NativeEnvironment

    play_src = (
        _REPO_ROOT / "deploy" / "playbooks" / "20b-precis-worker-collapsed.yml"
    ).read_text(encoding="utf-8")
    plays = yaml.safe_load(play_src)
    play_vars = plays[0]["vars"]
    assert "combine(_l_b_slice_repos_env)" in play_vars["_l_b_env"]

    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    env.filters["to_json"] = json.dumps
    rendered = env.from_string(play_vars["_l_b_slice_repos_env"]).render(
        inventory_hostname="host-a",
        groups={"gateway": ["host-a"] if gateway else ["host-b"]},
        **extra,
    )
    assert isinstance(rendered, dict), (
        f"_l_b_slice_repos_env rendered to {type(rendered)}"
    )
    return rendered


def test_collapsed_worker_slice_repos_render_only_when_the_host_var_is_set() -> None:
    """``PRECIS_SLICE_REPOS`` is the JSON object ``run_slice.slice_root_for``
    parses (repo name -> absolute clone path). The collapsed worker runs
    ``job_ssh_node`` in its rotation, so a second-repo slice it claims needs
    the same value 20g renders (td659522). The clone is the operator's to
    place, so there is no default: unset or empty, or off the gateway, the
    key is omitted."""
    import json

    repos = {"catpath": "/Users/deploy/catpath"}
    rendered = _render_collapsed_worker_slice_repos_env(
        gateway=True, precis_slice_repos=repos
    )
    assert json.loads(rendered["PRECIS_SLICE_REPOS"]) == repos
    assert _render_collapsed_worker_slice_repos_env(gateway=True) == {}
    assert (
        _render_collapsed_worker_slice_repos_env(gateway=True, precis_slice_repos={})
        == {}
    )
    assert (
        _render_collapsed_worker_slice_repos_env(
            gateway=False, precis_slice_repos=repos
        )
        == {}
    )


def _seed_loop_enabled(service: str, **render_vars: object) -> bool:
    """Render the ``enabled`` expression of one entry of the precis_worker
    role's §L ``service seed`` loop (the task that mirrors a host's arming
    state into ``service_config`` rows on every deploy)."""
    import yaml
    from jinja2.nativetypes import NativeEnvironment

    provision = _REPO_ROOT / "deploy" / "roles" / "precis_worker" / "tasks"
    tasks = yaml.safe_load((provision / "provision.yml").read_text(encoding="utf-8"))
    seed_tasks = [t for t in tasks if str(t.get("name", "")).startswith("§L seed:")]
    assert len(seed_tasks) == 1, [t.get("name") for t in seed_tasks]
    entries = {item["service"]: item["enabled"] for item in seed_tasks[0]["loop"]}
    assert service in entries, sorted(entries)
    env = NativeEnvironment(undefined=jinja2.ChainableUndefined)
    # ansible's `bool` filter (jinja2 core has none): the truthy spellings
    # ansible.plugins.filter.core accepts, so the expression renders as-is.
    env.filters["bool"] = lambda v: (
        str(v).strip().lower()
        in {
            "1",
            "true",
            "yes",
            "on",
        }
    )
    rendered = env.from_string(str(entries[service])).render(**render_vars)
    return bool(rendered)


def test_seed_loop_arms_the_groomer_row_on_an_armed_gateway_only() -> None:
    """2026-09-19: the 08f79a3a deploy exported PRECIS_BACKLOG_GROOM_ENABLED
    on the fix host and the groomer stayed dark — post-§L a registry
    ``enable_env`` pass needs a ``service_config`` row to run, and the env
    flag is no longer a default source (cli/worker.py ``_profile_default_on``).
    The deploy's seed loop must therefore mint the ``backlog_groom`` row on
    exactly the host the fix lane is armed on — a gateway with
    ``precis_fix_lane_enabled`` — and nowhere else (a seed on an unarmed
    host would start minting fix_gripe todos no host can run)."""
    gateway = {"gateway": ["host-a"]}
    assert _seed_loop_enabled(
        "backlog_groom",
        inventory_hostname="host-a",
        groups=gateway,
        precis_fix_lane_enabled=True,
    )
    assert not _seed_loop_enabled(
        "backlog_groom",
        inventory_hostname="host-a",
        groups=gateway,
        precis_fix_lane_enabled=False,
    )
    assert not _seed_loop_enabled(
        "backlog_groom",
        inventory_hostname="host-b",
        groups=gateway,
        precis_fix_lane_enabled=True,
    )
    # No host_var at all (every non-gateway host in practice) → no row.
    assert not _seed_loop_enabled(
        "backlog_groom", inventory_hostname="host-a", groups=gateway
    )
