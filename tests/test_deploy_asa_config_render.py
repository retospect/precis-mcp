"""gr636361: an asa role change must render with the deploy, not wait for a hand run.

``scripts/deploy`` runs only ``redeploy-precis.yml``, whose asa import is
``playbooks/32-asa-code-refresh.yml`` (component tag ``asa``). Until the
config path was added there, a merged change under
``deploy/roles/asa_bot|asa_common|asa_slack`` (config.yaml, mcp.json,
plists, TOOL_HINTS/SLACK_HINTS, hooks) shipped to ``origin/prod`` without
reaching the bridge — the 2026-11-11 ``com.asa.bot`` plist fix went live
only via a manual ``31-asa-bot.yml -e asa_git_ref=<sha>``.

Two couplings pin the fix:

* ``scripts/deploy``'s role scoping maps ``deploy/roles/asa_*`` to the
  ``asa`` component, so those diffs keep the tag (and this playbook) in
  the run — the render can never be scoped out from under itself;
* inside 32, a controller-side classifier diffs the gateway's verified config checkpoint against the target
  revision for the three role dirs and ``include_role``s the matching role —
  the same task list a hand-run 31/48 executes, pinned to ``_asa_ref``
  (which IS ``precis_target_sha`` inside ``redeploy-precis.yml``).

Same YAML-structure style as tests/test_deploy_git_ref_guard.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEPLOY = _REPO_ROOT / "deploy"
_REFRESH = _DEPLOY / "playbooks" / "32-asa-code-refresh.yml"


def _gateway_play() -> dict[str, Any]:
    doc = yaml.safe_load(_REFRESH.read_text(encoding="utf-8"))
    return next(p for p in doc if isinstance(p, dict) and p.get("tasks"))


def _includes(play: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    return [
        (i, t)
        for i, t in enumerate(play["tasks"])
        if "ansible.builtin.include_role" in t
    ]


def test_asa_roles_render_from_the_refresh_play() -> None:
    """Both roles render through include_role, bot before slack (48's own
    header names the 31-first prerequisite), each pinned to _asa_ref and
    gated on the shared venv existing plus its render-scope word."""
    play = _gateway_play()
    includes = _includes(play)
    names = [t["ansible.builtin.include_role"]["name"] for _, t in includes]
    assert names == ["asa_bot", "asa_slack"], names
    for _, t in includes:
        assert t["vars"]["asa_git_ref"] == "{{ _asa_ref }}"
        when = t["when"]
        assert any("asa_venv.stat.exists" in w for w in when), t["name"]
        assert any("asa_render" in w for w in when), t["name"]


def test_includes_run_after_the_wheel_install() -> None:
    """Config renders against the code it belongs to: the role includes sit
    after the pinned wheel install, not before."""
    play = _gateway_play()
    install_at = next(
        i
        for i, t in enumerate(play["tasks"])
        if "precis-mcp[asa,asa-slack]" in yaml.safe_dump(t)
    )
    includes = _includes(play)
    assert includes
    for i, _ in includes:
        assert i > install_at


def _classifier(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return next(t for t in tasks if t.get("register") == "asa_render_scope")


def test_catch_up_uses_the_gateway_checkpoint_even_at_the_fleet_target() -> None:
    """An already advanced fleet marker cannot hide missed gateway config."""
    play = _gateway_play()
    tasks = play["tasks"]
    read = next(t for t in tasks if t.get("register") == "asa_config_base")
    classify = _classifier(tasks)
    assert read.get("delegate_to") is None
    assert read["ansible.builtin.command"]["argv"] == [
        "cat",
        "{{ _asa_config_checkpoint }}",
    ]
    assert tasks.index(read) < tasks.index(classify)
    assert classify["delegate_to"] == "localhost"
    assert classify["become"] is False
    assert classify["failed_when"] is False
    assert "asa_config_base.stdout" in classify["environment"]["ASA_CONFIG_BASE"]
    body = classify["ansible.builtin.shell"]
    assert "precis-deploy-state" not in yaml.safe_dump(classify)
    assert 'git diff --no-renames --name-only "$base" "$target"' in body
    for role in ("asa_bot", "asa_common", "asa_slack"):
        assert f"deploy/roles/{role}" in body


def test_missing_checkpoint_renders_both_even_with_target_wheel() -> None:
    """An installed wheel cannot establish that either role completed."""
    play = _gateway_play()
    tasks = play["tasks"]
    classify = _classifier(tasks)
    assert "asa_preflight" not in yaml.safe_dump(classify)
    base = classify["environment"]["ASA_CONFIG_BASE"]
    assert "asa_config_base.rc" in base
    assert "else ''" in base
    body = classify["ansible.builtin.shell"]
    assert '"$base" =~ ^[0-9a-f]{40}$' in body
    assert "else\n  bot=1; slack=1" in body
    write = next(t for t in tasks if "Record the verified asa config" in t["name"])
    assert tasks.index(write) > max(i for i, _ in _includes(play))
    assert tasks[-1] == write
    assert write["ansible.builtin.copy"]["dest"] == "{{ _asa_config_checkpoint }}"


def test_retry_replaces_loaded_plist_even_when_render_is_unchanged() -> None:
    """The role queues a reload independently of template change detection."""
    shared = yaml.safe_load(
        (_DEPLOY / "tasks/reload_launchd.yml").read_text(encoding="utf-8")
    )[0]["ansible.builtin.shell"]
    assert "if ! gone;" in shared
    assert 'if ! launchctl bootstrap system "${plist}"' in shared
    assert shared.count('[ "${require_replacement}" = "no" ] || continue') == 2

    for role in ("asa_bot", "asa_slack"):
        role_path = _DEPLOY / "roles" / role
        tasks = yaml.safe_load(
            (role_path / "tasks/main.yml").read_text(encoding="utf-8")
        )
        invalidate = next(i for i, t in enumerate(tasks) if "Invalidate" in t["name"])
        template = next(
            i for i, t in enumerate(tasks) if t["name"] == "Deploy LaunchDaemon"
        )
        queued = next(
            i for i, t in enumerate(tasks) if t["name"].startswith("Queue a reload")
        )
        flush = next(
            i
            for i, t in enumerate(tasks)
            if t.get("ansible.builtin.meta") == "flush_handlers"
        )
        verify = next(i for i, t in enumerate(tasks) if t["name"].startswith("Verify"))
        assert invalidate < template < queued < flush < verify
        assert tasks[queued]["changed_when"] is True
        assert tasks[queued]["when"] == 'os_family == "darwin"'
        handlers = yaml.safe_load(
            (role_path / "handlers/main.yml").read_text(encoding="utf-8")
        )
        handler = next(t for t in handlers if t["name"] == tasks[queued]["notify"])
        assert handler["vars"]["reload_require_replacement"] is True


def test_render_scope_fails_safe_to_rendering_both_roles() -> None:
    """A classifier that dies before printing must render, not skip: stale
    config is the bug this closes."""
    play = _gateway_play()
    facts = [
        t
        for t in play["tasks"]
        if "asa_render" in yaml.safe_dump(t.get("ansible.builtin.set_fact", {}))
    ]
    assert len(facts) == 1
    assert "else 'both'" in facts[0]["ansible.builtin.set_fact"]["asa_render"]
    assert "default('both')" in facts[0]["vars"]["_asa_scope"]


def test_role_scoping_still_maps_asa_roles_to_the_asa_component() -> None:
    """The render can only fire when the `asa` tag runs — scripts/deploy's
    component map is what keeps it in the run on a roles-only diff."""
    src = (_REPO_ROOT / "scripts" / "deploy").read_text(encoding="utf-8")
    for needle in (
        "deploy/roles/asa_bot/*",
        "deploy/roles/asa_common/*",
        "deploy/roles/asa_slack/*",
    ):
        assert needle in src, needle


def test_redeploy_import_keeps_the_asa_component_tag() -> None:
    """scripts/deploy's --skip-tags mechanism reaches 32 only through the
    `asa` tag on this import."""
    redeploy = yaml.safe_load(
        (_DEPLOY / "redeploy-precis.yml").read_text(encoding="utf-8")
    )
    entry = next(
        e
        for e in redeploy
        if e.get("ansible.builtin.import_playbook")
        == "playbooks/32-asa-code-refresh.yml"
    )
    assert "asa" in entry["tags"]
