"""Check the deadline and reason on a gripe hold."""

import re
from datetime import date

#: A review date inside a hold reason: ``review by 2026-12-01``,
#: ``until 2026-12-01``, … — word-bounded so version-looking prose
#: (``fix-2026-12``) is not read as a date.
_REVIEW_DATE = re.compile(
    r"\b(?:review(?:\s+(?:by|on|at))?|until|till|by)\s*:?\s*"
    r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)",
    re.IGNORECASE,
)
#: Alphabetic characters a hold reason must carry beyond its review-date
#: expression — a bare deadline (``until 2026-12-01``) says when, not why
#: (td765975 review).
_HOLD_WHY_MIN_LETTERS = 3


def hold_review_date(reason: str) -> str | None:
    """The ``YYYY-MM-DD`` review date a hold reason must carry (td765975:
    a hold without a date outlives its cause silently — the tag door
    refuses those, and the listing displays the date as its own field so
    a long reason cannot hide it)."""
    for m in _REVIEW_DATE.finditer(reason):
        try:
            date.fromisoformat(m.group(1))
        except ValueError:
            continue
        return m.group(1)
    return None


def hold_reason_has_why(reason: str) -> bool:
    """The reason says why the hold exists, not only until when — what
    remains once every review-date expression is removed still carries
    prose (td765975 review: ``until 2026-12-01`` alone is a deadline,
    not a reason)."""
    rest = _REVIEW_DATE.sub(" ", reason)
    return sum(c.isalpha() for c in rest) >= _HOLD_WHY_MIN_LETTERS
