"""Observe the owner reaching an ordinary, local handle conversion."""

from __future__ import annotations

from typing import Any

import pytest

from precis import principal
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.store import Store


def observe_owners(
    runtime: PrecisRuntime, store: Store, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, bool]]:
    """Check durable receipt keys at the handler, across real HTTP requests."""
    handler = runtime.hub.handlers["handle"]
    original = handler.get
    observed: list[tuple[str, bool]] = []

    def get(**kwargs: Any) -> Response:
        result = original(**kwargs)
        owner = principal.current_owner_key()
        assert owner is not None
        identity = "record:owner-check"
        observed.append((owner, store.has_receipt(owner_key=owner, identity=identity)))
        if len(observed) == 1:
            store.record_receipt(owner_key=owner, identity=identity)
        return result

    monkeypatch.setattr(handler, "get", get)
    return observed
