"""The dispatch SQL score over a core record, without old-table reads.

This follows ``dispatch_score.score_sql`` rather than ``gripe_score``: the
SQL accepts zero and digit-string severities and does not clamp future age.
Only the upper age cap applies. Supersedes counts are core edges, including
retired targets; edges omitted or collapsed by the copy cannot be recovered.
"""

from __future__ import annotations

import re
from datetime import datetime

from mcp_dispatch_pg import Content

from precis.todocore import read
from precis.utils import dispatch_score

_SEVERITY = re.compile(r"[0-9]+")


def score(content: Content, id: int, now: datetime) -> float | None:
    """The SQL score, or None for an absent record; malformed stamps raise.

    ``now`` is explicit so comparisons can share the database transaction's
    clock. Retirement does not filter the old ``record_score`` reader.
    """
    row = read.one(content, id)
    if row is None:
        return None
    dispatch = read.value(row, dispatch_score.DISPATCH_META_KEY)
    severity = dispatch.get("severity") if isinstance(dispatch, dict) else None
    # ->> returns the JSON scalar as text: booleans and numeric fractions
    # cannot match the SQL's unsigned-digit predicate.
    raw = str(severity) if severity is not None else ""
    if _SEVERITY.fullmatch(raw):
        dups = len(content.links(id, types="supersedes"))
        age = (now - row.created_at).total_seconds() / 604800.0
        base = float(raw) * (1 + dups) * min(1 + age, dispatch_score.AGE_FACTOR_CAP)
    else:
        stamp = read.text(row, dispatch_score.SCORE_META_KEY)
        base = dispatch_score.UNSCORED_BASE if stamp is None else float(stamp)
    result = base * dispatch_score.prio_multiplier(read.priority(row))
    if "showstopper" in row.tags:
        result *= dispatch_score.SHOWSTOPPER_MULT
    if any(tag in row.tags for tag in dispatch_score.FACTORY_TAGS):
        result *= dispatch_score.FACTORY_MULT
    return result
