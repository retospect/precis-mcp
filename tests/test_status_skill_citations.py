"""Every skill id the live-status texts cite resolves through the live SkillHandler.

e270ae9c7 renamed ``precis-status`` to the static ``precis-status-help`` in
every line that promises live build/sha/database values; the id it dropped
is a synthesised skill and was alive (gr8887570). This guard resolves each
cited id the way a reader would, and demands that a line promising live
values names a synthesised skill, not a file.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from precis import server
from precis.dispatch import Hub
from precis.handlers.skill import SkillHandler
from precis.mcpd import texts

_ID = re.compile(
    r"""(?:"skill/get",\s*"id":\s*"|kind='skill',\s*id=')([a-z0-9][a-z0-9-]*)["']"""
)
_LIVE = re.compile(r"\b(build|sha|database|DB|health)\b", re.IGNORECASE)
_PROMPTS = Path(server.__file__).parent / "data" / "prompts"
_SKILLS = Path(server.__file__).parent / "data" / "skills"
_CLAUSE_START = re.compile(r"(?:\.\s|\n)")


def _cites(text: str) -> list[tuple[str, str]]:
    """``(slug, clause)`` per cited skill id; the clause runs from the
    sentence start to 80 characters past the id, so the words that
    promise live values are in it whatever the line breaks do."""
    out = []
    for m in _ID.finditer(text):
        starts = [c.end() for c in _CLAUSE_START.finditer(text, 0, m.start())]
        out.append((m.group(1), text[(starts[-1] if starts else 0) : m.end() + 80]))
    return out


def _sources() -> dict[str, str]:
    skill = lambda n: (_SKILLS / n).read_text(encoding="utf-8")
    prompt = lambda n: (_PROMPTS / n).read_text(encoding="utf-8")
    return {
        "doctor-prompt": prompt("doctor-prompt.md"),
        "halt-heal-prompt": prompt("halt-heal-prompt.md"),
        "queue-timeout": server._queue_timeout_message("put", 3.0),
        "server-instructions": server._INSTRUCTIONS,
        "command-tool-description": server._COMMAND_TOOL_DESCRIPTION,
        "job-observe-help": skill("precis-job-observe-help.md"),
        "ai-contributions-help": skill("precis-ai-contributions-help.md"),
        "taproot-help": skill("precis-taproot-help.md"),
        # texts.py:77 still names the static page; gr8888089 owns the fix.
        "mcp-instructions": texts.INSTRUCTIONS,
    }


#: The sources that promise live values, or point at the live page, and so
#: must cite ``precis-status`` at least once.
_MUST_CITE_STATUS = {
    "doctor-prompt",
    "halt-heal-prompt",
    "queue-timeout",
    "server-instructions",
    "job-observe-help",
    "ai-contributions-help",
    "taproot-help",
}


@pytest.fixture
def skill() -> SkillHandler:
    return SkillHandler(hub=Hub())


@pytest.mark.parametrize("source", sorted(_sources()))
def test_every_cited_skill_id_resolves(skill: SkillHandler, source: str) -> None:
    cited = _cites(_sources()[source])
    assert cited, f"{source} cites no skill id; the guard has gone blind"
    for slug, clause in cited:
        body = skill.get(id=slug).body
        assert body, f"{source}: {slug!r} resolves to nothing: {clause.strip()}"


@pytest.mark.parametrize("source", sorted(_MUST_CITE_STATUS))
def test_live_status_sources_cite_precis_status_exactly(source: str) -> None:
    slugs = {slug for slug, _ in _cites(_sources()[source])}
    assert "precis-status" in slugs, f"{source} no longer cites precis-status"
    assert "precis-status-help" not in slugs, (
        f"{source} cites the static page for live values"
    )


@pytest.mark.parametrize(
    "source",
    [
        "doctor-prompt",
        "halt-heal-prompt",
        "queue-timeout",
        "server-instructions",
        "command-tool-description",
        "job-observe-help",
        pytest.param(
            "mcp-instructions",
            marks=pytest.mark.xfail(reason="texts.py:77 is gr8888089's", strict=False),
        ),
    ],
)
def test_live_value_clauses_cite_precis_status(source: str) -> None:
    matched = 0
    for slug, clause in _cites(_sources()[source]):
        if slug in {"precis-overview", "soul", "toc"}:
            continue
        if _LIVE.search(clause):
            matched += 1
            assert slug == "precis-status", (
                f"{source}: clause promises live values but cites {slug!r}: "
                f"{clause.strip()}"
            )
    if source != "command-tool-description":
        assert matched, f"{source}: no live-value clause matched; guard is blind"
