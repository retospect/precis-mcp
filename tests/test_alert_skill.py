"""The alert guide must explain why a persistent condition opens a new alert."""

from __future__ import annotations

from precis.utils.skill_common import parse_frontmatter
from tests._skill_roots import BUILTIN_SKILLS_DIR

SKILL_PATH = BUILTIN_SKILLS_DIR / "precis-alert-help.md"

_REQUIRED_MARKERS = (
    "does not fix the cause",
    "next check still finds the problem",
    "opens a new alert with a new ID",
    "original stays resolved",
    "timed acknowledgement",
    "alert-state:resolved",
)


def test_alert_skill_declares_itself() -> None:
    fm = parse_frontmatter(SKILL_PATH.read_text(encoding="utf-8"))
    assert fm.id == "precis-alert-help"
    assert fm.family == "work"
    assert fm.status == "active"
    assert "alert" in (fm.kinds or ())


def test_alert_skill_pins_the_resolve_refire_warning() -> None:
    text = " ".join(SKILL_PATH.read_text(encoding="utf-8").split())
    missing = [m for m in _REQUIRED_MARKERS if m not in text]
    assert not missing, (
        f"precis-alert-help lost the resolve re-fires warning (gr635727): {missing}"
    )
