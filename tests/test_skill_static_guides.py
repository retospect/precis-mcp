"""The precis-static how-to guides are served from the installed wheel.

``calculate-and-convert`` (calc), ``read-a-time`` (time) and
``compare-molecules`` (chem) live once, in precis-static. The precis skill
corpus (``load_skills_map``) reads them from the wheel and adds the precis
frontmatter at load time; no copy of their text lives under
``src/precis/data/skills/``.
"""

from __future__ import annotations

import logging
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest
from mcp_dispatch import skills as dispatch_skills

from precis.handlers.skill import _load_skills_map_cache_clear
from precis.utils import skill_common
from precis.utils.skill_common import (
    STATIC_GUIDE_PLUGINS,
    extract_wikilinks,
    load_skills_map,
    parse_frontmatter,
)
from tests._skill_roots import BUILTIN_SKILLS_DIR

#: slug -> (package, applies-to) as the precis skill kind showed them when the
#: guides were copied into this repository.
SERVED = {
    "calculate-and-convert": ("calc", "calc/eval"),
    "read-a-time": ("time", "time/at, time/window"),
    "compare-molecules": ("chem", "chem/mol, chem/rxn"),
}


@pytest.fixture(autouse=True)
def _fresh_corpus() -> Iterator[None]:
    _load_skills_map_cache_clear()
    yield
    _load_skills_map_cache_clear()


def _wheel_guide(package: str, slug: str) -> Path:
    from importlib import import_module

    module, _, name = STATIC_GUIDE_PLUGINS[package].partition(":")
    directory = getattr(import_module(module), name).skills_dir()
    assert directory is not None, f"precis-static {package} ships no skills directory"
    return directory / f"{slug}.md"


def _body(text: str) -> str:
    """What follows the frontmatter, exactly as written."""
    lines = text.split("\n")
    end = next(n for n in range(1, len(lines)) if lines[n].strip() == "---")
    return "\n".join(lines[end + 1 :])


@pytest.mark.parametrize("slug", sorted(SERVED))
def test_guide_is_served_with_the_precis_frontmatter(slug: str) -> None:
    package, applies_to = SERVED[slug]
    fm = parse_frontmatter(load_skills_map()[slug])
    assert fm.id == slug
    assert fm.family == "tools"
    assert fm.tags == ("workflow",)
    assert fm.kinds == (package,)
    assert fm.status == "active"
    assert fm.applies_to == applies_to
    # The guide's own header (title, summary, answers) comes through.
    wheel = parse_frontmatter(_wheel_guide(package, slug).read_text(encoding="utf-8"))
    assert (fm.title, fm.summary, fm.answers) == (
        wheel.title,
        wheel.summary,
        wheel.answers,
    )
    assert fm.title and fm.summary and fm.answers


@pytest.mark.parametrize("slug", sorted(SERVED))
def test_guide_body_is_the_wheels_byte_for_byte(slug: str) -> None:
    package, _ = SERVED[slug]
    wheel = _wheel_guide(package, slug).read_text(encoding="utf-8")
    assert _body(load_skills_map()[slug]) == _body(wheel)


@pytest.mark.parametrize("slug", sorted(SERVED))
def test_no_repository_skill_copies_a_served_guide(slug: str) -> None:
    """DRY: the guide lives in precis-static, so no file here may carry its
    name, in any directory of the built-in skill root."""
    copies = sorted(
        p.relative_to(BUILTIN_SKILLS_DIR).as_posix()
        for p in BUILTIN_SKILLS_DIR.rglob(f"{slug}.md")
    )
    assert copies == [], f"{slug} is served from precis-static; delete {copies}"


def test_served_guides_are_exactly_those_of_the_plugins_precis_serves() -> None:
    """Every guide of a plugin in the table is served; a guide of a precis-static
    package precis does not serve (``words``) is not."""
    import precis_static

    wheel_root = Path(precis_static.__file__).parent
    on_disk = {
        package_dir.name: sorted(p.stem for p in (package_dir / "skills").glob("*.md"))
        for package_dir in wheel_root.iterdir()
        if (package_dir / "skills").is_dir()
    }
    corpus = load_skills_map()
    for package, slugs in on_disk.items():
        for slug in slugs:
            assert (slug in corpus) == (package in STATIC_GUIDE_PLUGINS), (
                f"precis-static {package}/{slug}: served={slug in corpus}, "
                f"plugin listed={package in STATIC_GUIDE_PLUGINS}"
            )
    assert {s for ss in on_disk.values() for s in ss} >= set(SERVED)


def test_static_guides_follow_the_installed_plugins_served_by_the_host() -> None:
    """Compare the selection to the installed wheel and the live wrapper bases."""
    from importlib.metadata import distribution

    from mcp_dispatch import GROUP

    from precis.mcpd.kinds import KINDS
    from precis.mcpd.static_host import STATIC_PLUGINS

    served = {**KINDS, **STATIC_PLUGINS}
    entries = distribution("precis-static").entry_points.select(group=GROUP)
    expected = {ep.name: ep.value for ep in entries if ep.name in served}
    assert expected == STATIC_GUIDE_PLUGINS
    for ep in entries:
        if ep.name in expected:
            plugin = served[ep.name]
            assert isinstance(plugin, type)
            assert issubclass(plugin, ep.load())


def test_wikilinks_to_served_guides_resolve_in_the_corpus() -> None:
    corpus = load_skills_map()
    targets = {
        target
        for text in corpus.values()
        for target in extract_wikilinks(text)
        if target in SERVED
    }
    assert targets == set(SERVED)  # the overview, handle and chem skills link all three
    assert targets <= set(corpus)


# -- the mechanism, on a synthetic precis-static -------------------------------


def _fake_wheel(root: Path) -> None:
    """Two plugins with a guide each: ``alpha`` is listed in the table by the
    tests, ``beta`` is not."""
    for name in ("alpha", "beta"):
        package = root / f"fake_static_{name}"
        (package / "skills").mkdir(parents=True)
        (package / "__init__.py").write_text(
            textwrap.dedent(
                f"""
                from mcp_dispatch import Plugin


                class {name.title()}(Plugin):
                    '''A plugin.'''
                """
            ),
            encoding="utf-8",
        )
        (package / "skills" / f"{name}-guide.md").write_text(
            textwrap.dedent(
                f"""\
                ---
                title: The {name} guide
                summary: how to use {name}
                answers:
                  - how do I use {name}?
                ---

                # The {name} guide

                get {{"path": "{name}/one", "q": "x"}}
                get {{"path": "{name}/two", "q": "y"}}
                """
            ),
            encoding="utf-8",
        )


@pytest.fixture
def fake_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("fake_static_alpha", "fake_static_beta"):
        sys.modules.pop(name, None)  # another test's tmp_path may hold it
    _fake_wheel(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(
        skill_common,
        "STATIC_GUIDE_PLUGINS",
        {"alpha": "fake_static_alpha:Alpha"},
    )
    yield
    for name in ("fake_static_alpha", "fake_static_beta"):
        sys.modules.pop(name, None)


def test_only_listed_plugins_contribute_and_header_derives_from_the_plugin(
    fake_wheel: None,
) -> None:
    served = skill_common.static_guide_texts()
    assert set(served) == {"alpha-guide"}
    fm = parse_frontmatter(served["alpha-guide"])
    assert (fm.id, fm.family, fm.kinds, fm.tags, fm.status) == (
        "alpha-guide",
        "tools",
        ("alpha",),
        ("workflow",),
        "active",
    )
    assert fm.applies_to == "alpha/one, alpha/two"
    header, body = dispatch_skills.split(served["alpha-guide"])
    assert header["title"] == "The alpha guide"
    assert body.startswith("# The alpha guide")


def test_a_key_the_guide_declares_is_kept(
    fake_wheel: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guide = tmp_path / "fake_static_alpha" / "skills" / "alpha-guide.md"
    guide.write_text(
        guide.read_text(encoding="utf-8").replace("summary:", "family: core\nsummary:"),
        encoding="utf-8",
    )
    fm = parse_frontmatter(skill_common.static_guide_texts()["alpha-guide"])
    assert fm.family == "core"
    assert fm.tags == ("workflow",)


def test_a_builtin_skill_wins_a_slug_clash(monkeypatch: pytest.MonkeyPatch) -> None:
    clash = "precis-overview"
    builtin = load_skills_map()[clash]
    monkeypatch.setattr(
        skill_common,
        "static_guide_texts",
        lambda: {clash: "---\ntitle: t\n---\nstatic", "only-static": "---\n---\nx"},
    )
    skill_common.skills_map_cache_clear()
    corpus = load_skills_map()
    assert corpus[clash] == builtin
    assert corpus["only-static"] == "---\n---\nx"


def test_a_plugin_that_cannot_be_imported_is_skipped_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        skill_common,
        "STATIC_GUIDE_PLUGINS",
        {"ghost": "no_such_precis_static_module:Ghost"},
    )
    with caplog.at_level(logging.WARNING, logger=skill_common.log.name):
        assert skill_common.static_guide_texts() == {}
    assert "ghost" in caplog.text
