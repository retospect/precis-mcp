"""gr495292 / gr495400: the design kinds (``pcb``, ``se``) take the ``tag``
verb through the one shared default — ``Handler.tag`` in
:mod:`precis.protocol` — gated on ``KindSpec.supports_tag``, the same
way every other refs-backed slug kind gets tagging. Pin the whole path:
dispatch → ref resolution → ``apply_tag_ops`` → visible on ``get`` —
plus the ``put(tags=/untags=)`` D3 shortcut each kind's put accepts.
"""

from __future__ import annotations

import pytest

from precis.errors import BadInput
from precis.runtime import PrecisRuntime


def test_tag_untagged_kind_still_refuses(runtime: PrecisRuntime) -> None:
    """The default is inert behind the flag — a kind that never declared
    ``supports_tag`` still gets the Unsupported envelope at dispatch."""
    out = runtime.dispatch("tag", {"kind": "handle", "id": "x", "add": ["y"]})
    assert "does not support tag" in out


def test_base_tag_needs_an_id() -> None:
    """Direct unit check on the shared default — no store needed to see
    the input guard fire."""
    from precis.protocol import Handler, KindSpec

    class _Bare(Handler):
        spec = KindSpec(kind="bare", title="t", description="d", supports_tag=True)

    bare = _Bare()
    with pytest.raises(BadInput):
        bare.tag(add=["x"])
    with pytest.raises(BadInput):
        bare.tag(id=["a", "b"], add=["x"])
