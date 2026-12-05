"""The data a kind package contributes: checklists, skill evals, plan templates.

``precis.plugin_data`` reads three entry-point groups; each test installs a
stand-in plugin by faking the entry-point listing, so no package is needed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from precis import plugin_data
from precis.plans import templates as plan_templates
from precis.plugin_data import PlanPlugin, plugin_data_dirs


class _Ep:
    def __init__(self, name: str, value: Any) -> None:
        self.name = name
        self._value = value

    def load(self) -> Any:
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    """``install(group, **entries)`` makes those entry points the group's."""
    table: dict[str, list[_Ep]] = {}

    def fake(group: str) -> list[_Ep]:
        return sorted(table.get(group, []), key=lambda e: e.name)

    monkeypatch.setattr(plugin_data, "_entry_points", fake)
    plan_templates._reset_plugin_plans()

    def _install(group: str, **entries: Any) -> None:
        table[group] = [_Ep(n, v) for n, v in entries.items()]
        plan_templates._reset_plugin_plans()

    yield _install
    plan_templates._reset_plugin_plans()


# ── directories ───────────────────────────────────────────────────────────────


def test_directory_entry_points_resolve_path_callable_and_skip_the_broken(
    install: Any, tmp_path: Path
) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    install(
        plugin_data.CHECKLISTS_GROUP,
        aa=a,
        bb=lambda: str(b),
        cc=RuntimeError("boom"),
        dd=tmp_path / "missing",
    )
    assert plugin_data_dirs(plugin_data.CHECKLISTS_GROUP) == [a, b]


def test_no_plugins_means_no_directories(install: Any) -> None:
    assert plugin_data_dirs(plugin_data.SKILL_EVALS_GROUP) == []


# ── checklists ────────────────────────────────────────────────────────────────

_CHECKLIST = """\
name: standin-checklist
items:
  - name: one
    prevents: "a stand-in failure"
"""


def test_checklist_dirs_are_the_cores_then_the_plugins(
    install: Any, tmp_path: Path
) -> None:
    from precis.jobs.checklist_sync import bundled_checklists_dir, checklist_dirs

    (tmp_path / "standin.yaml").write_text(_CHECKLIST, encoding="utf-8")
    install(plugin_data.CHECKLISTS_GROUP, pcb=tmp_path)
    assert checklist_dirs() == [bundled_checklists_dir(), tmp_path]


# ── skill evals ───────────────────────────────────────────────────────────────


def test_load_cases_reads_a_plugins_directory_after_the_shipped_corpus(
    install: Any, tmp_path: Path
) -> None:
    from precis.skill_eval.cases import load_cases

    (tmp_path / "precis-overview.yaml").write_text(
        "skill: precis-overview\n"
        "cases:\n"
        "  - id: standin\n"
        "    prompt: where do I start?\n"
        "    expect:\n"
        "      calls: [{verb: get, kind: skill}]\n"
        "    fake:\n"
        "      calls: [{verb: get, kind: skill, args: {id: precis-overview}}]\n",
        encoding="utf-8",
    )
    baseline = load_cases(skills=["precis-overview"])
    install(plugin_data.SKILL_EVALS_GROUP, pcb=tmp_path)
    more = load_cases(skills=["precis-overview"])
    assert len(more) == len(baseline) + 1
    assert "precis-overview/standin" in {c.case_id for c in more}
    # naming a directory reads only that directory
    assert len(load_cases(tmp_path, skills=["precis-overview"])) == 1


# ── plan templates and loop bodies ────────────────────────────────────────────


def _mint(store: Any, parent_id: int | None = None, **args: Any):
    raise AssertionError("not minted in this test")


def test_plugin_templates_and_bodies_join_the_registries(install: Any) -> None:
    tpl = plan_templates.Template("standin-plan", ("x",), "a stand-in", _mint)
    install(
        plugin_data.PLAN_TEMPLATES_GROUP,
        pcb=lambda: PlanPlugin(templates=[tpl], bodies={"standin-fix": _mint}),
    )
    assert plan_templates.all_templates()["standin-plan"] is tpl
    assert plan_templates.all_bodies()["standin-fix"] is _mint
    # the built-ins stay, and the module tables are not mutated
    assert "gripe-fix" in plan_templates.all_templates()
    assert "standin-plan" not in plan_templates.TEMPLATES
    assert "standin-fix" not in plan_templates.BODIES


def test_a_plugin_cannot_replace_a_built_in_template(
    install: Any, caplog: pytest.LogCaptureFixture
) -> None:
    clash = plan_templates.Template("gripe-fix", ("x",), "clash", _mint)
    install(
        plugin_data.PLAN_TEMPLATES_GROUP,
        pcb=PlanPlugin(templates=[clash], bodies={"release-fix": _mint}),
    )
    assert plan_templates.all_templates()["gripe-fix"] is not clash
    assert plan_templates.all_bodies()["release-fix"] is not _mint


def test_a_plugin_that_is_not_a_plan_plugin_is_skipped(install: Any) -> None:
    install(plugin_data.PLAN_TEMPLATES_GROUP, bad=lambda: object(), worse=42)
    assert plugin_data.plugin_plans() == []
