"""Normalize ORCID identifiers on stored principals without a lookup."""

from __future__ import annotations

import re

from precis.errors import BadInput

_ID_RE = re.compile(r"(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[0-9X])", re.IGNORECASE)


def normalize_orcid_id(raw: str) -> str:
    """Coerce any accepted iD form to the canonical dashed 16-char iD.

    Accepts ``0000-0002-1825-0097``, ``0000000218250097``,
    ``orcid:0000-...``, ``https://orcid.org/0000-...``. Raises
    :class:`BadInput` when no well-formed iD is present (cheap feedback
    before any network call). Validates the ISO 7064 MOD 11-2 checksum.
    """
    s = (raw or "").strip()
    if not s:
        raise BadInput(
            "orcid requires an iD",
            next='get {"path": "orcid/get", "id": "0000-0002-1825-0097"}',
        )
    # Drop a leading ``orcid:`` handle prefix or any URL scheme/host.
    low = s.lower()
    if low.startswith("orcid:"):
        s = s[len("orcid:") :].strip()
    m = _ID_RE.search(s)
    if m is None:
        raise BadInput(
            f"not a valid ORCID iD: {raw!r}",
            next='get {"path": "orcid/get", "id": "0000-0002-1825-0097"}',
        )
    canonical = "-".join(m.groups()).upper()
    if not _checksum_ok(canonical):
        raise BadInput(
            f"ORCID iD {canonical} fails its checksum digit — likely mistyped",
            next="verify the iD on https://orcid.org",
        )
    return canonical


def _checksum_ok(dashed: str) -> bool:
    """ISO 7064 MOD 11-2 check over the first 15 digits → last char."""
    digits = dashed.replace("-", "")
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    remainder = total % 11
    result = (12 - remainder) % 11
    expected = "X" if result == 10 else str(result)
    return digits[-1].upper() == expected


def slug_for(orcid_id: str) -> str:
    """The universal handle slug for an author node: ``orcid:<iD>``."""
    return f"orcid:{orcid_id}"
