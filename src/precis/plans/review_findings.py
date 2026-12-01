"""Classified findings and explicit builder declines for pre-land review."""

import re

LAND_WITH_FOLLOWUPS = "LAND WITH FOLLOW-UPS"
LAND_VERDICTS = ("LAND", LAND_WITH_FOLLOWUPS)

FINDING_INSTRUCTIONS = (
    "For pre-land review, use LAND for a clean diff, LAND WITH FOLLOW-UPS "
    "when every finding is a follow-up, and FIX when any finding blocks. "
    "A finding blocks if it breaks existing behaviour, loses or corrupts "
    "existing data, opens a security or licence hole, or leaves an acceptance "
    "criterion unmet. Other findings, including edge cases and races confined "
    "to new code, are follow-ups. After the verdict line, write one finding per "
    "line as `blocking: <finding>` or `follow-up F1: <finding>` (use a unique "
    "F-number for each follow-up). Include every finding on FIX. The builder "
    "must fix blockers and may decline a numbered follow-up with a reason. "
    "The pipeline files approved and declined follow-ups after the land."
)

_FINDING_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(blocking|follow-up (F[1-9][0-9]*)):[ \t]*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_DECLINE_RE = re.compile(
    r"^[ \t]*declined (F[1-9][0-9]*):[ \t]*(.+)$", re.IGNORECASE | re.MULTILINE
)


def classified_findings(
    text: str, *, strict: bool = False
) -> tuple[list[str], dict[str, str]] | None:
    """Read finding lines. A new approval admits only findings and the judged head."""
    blockers: list[str] = []
    followups: dict[str, str] = {}
    for line in text.splitlines():
        match = _FINDING_RE.fullmatch(line)
        if match is None:
            if (
                strict
                and line.strip()
                and not re.fullmatch(
                    r"verified head [0-9a-f]{7,40}", line.strip(), re.IGNORECASE
                )
            ):
                return None
            continue
        number, finding = match[2], match[3].strip()
        if not finding or (number and number.upper() in followups):
            return None
        if number:
            followups[number.upper()] = finding
        else:
            blockers.append(finding)
    return blockers, followups


def declined_findings(handoff: str, followups: dict[str, str]) -> dict[str, str]:
    """Accept declines only for numbered follow-ups supplied in this FIX."""
    return {
        followups[match[1].upper()]: match[2].strip()
        for match in _DECLINE_RE.finditer(handoff)
        if match[1].upper() in followups and match[2].strip()
    }
