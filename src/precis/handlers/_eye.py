"""Names and recovery advice for skill display modes."""

from __future__ import annotations

from precis.utils.eye_render import RECALL_SUFFIX
from precis.workers.working_set import Extent

#: The rung labels, in ladder order (``kwd`` … ``fisheye+2hop``).
EYE_LADDER: tuple[str, ...] = tuple(e.label for e in Extent if e is not Extent.NONE)

#: The ``next=`` line every eye error carries.
EYE_NEXT = f"extent ∈ {'|'.join(EYE_LADDER)}, optionally +recall"


def is_eye_view(view: str | None) -> bool:
    """True when ``view`` names a ladder rung (``fisheye``, ``kwd``, …) or
    carries the ``+recall`` suffix — the values the ``view=`` door forwards
    to the eye."""
    return view is not None and (view in EYE_LADDER or view.endswith(RECALL_SUFFIX))
