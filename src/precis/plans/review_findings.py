"""Classified findings and explicit builder declines for pre-land review.

Strict parsing accepts inline-code SHAs, a trailing parenthetical note and a
closing punctuation mark to match the dispatcher's judged-head check.
"""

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
_VERIFIED_HEAD_RE = re.compile(
    r"verified head (`?)[0-9a-f]{7,40}\1(?:[ \t]*\([^()\n]*\))?[.;,]?",
    re.IGNORECASE,
)


def _scan_findings(
    text: str, strict: bool
) -> tuple[str | None, list[str], dict[str, str]]:
    """One scan behind :func:`classified_findings` and
    :func:`findings_reject_reason`: the rejection reason (``None`` when the
    text classifies) plus the blockers/followups read before it. A strict
    text admits only finding lines and the judged head — the first other
    non-blank line is the rejection."""
    blockers: list[str] = []
    followups: dict[str, str] = {}
    for line in text.splitlines():
        match = _FINDING_RE.fullmatch(line)
        if match is None:
            stripped = line.strip()
            if strict and stripped and not _VERIFIED_HEAD_RE.fullmatch(stripped):
                return f"unparsed tail line: {stripped!r}", blockers, followups
            continue
        number, finding = match[2], match[3].strip()
        if not finding:
            return f"finding with no text: {line.strip()!r}", blockers, followups
        if number and number.upper() in followups:
            return f"duplicate finding number {number.upper()}", blockers, followups
        if number:
            followups[number.upper()] = finding
        else:
            blockers.append(finding)
    return None, blockers, followups


def classified_findings(
    text: str, *, strict: bool = False
) -> tuple[list[str], dict[str, str]] | None:
    """Read finding lines. A new approval admits only findings and the judged head."""
    reason, _blockers, _followups = _scan_findings(text, strict)
    if reason is not None:
        return None
    return _blockers, _followups


def findings_reject_reason(text: str, *, strict: bool = False) -> str | None:
    """Why :func:`classified_findings` rejects ``text``: the first tail
    line that is neither a finding nor (in strict mode) a judged head, or
    the empty/duplicate finding that failed the parse — ``None`` when the
    text classifies. Naming the offending line keeps a strict rejection
    diagnosable from the malformed-verdict note (gr829407: it printed only
    the verdict line, hiding which tail line failed)."""
    reason, _blockers, _followups = _scan_findings(text, strict)
    return reason


def declined_findings(handoff: str, followups: dict[str, str]) -> dict[str, str]:
    """Accept declines only for numbered follow-ups supplied in this FIX."""
    return {
        followups[match[1].upper()]: match[2].strip()
        for match in _DECLINE_RE.finditer(handoff)
        if match[1].upper() in followups and match[2].strip()
    }
