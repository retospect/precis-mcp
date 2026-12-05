"""``GET /design`` — the design-workbench tree list (S1, docs/backlog/
the design-workbench build, slice 1): one tree per live ``se`` design down to
each atomic-mode leaf's bound ``structure``, plus a flat "Loose
structures" section. Real-store integration only (the query-budget
assertion needs the actual pool) — no FakeStore degradation layer, unlike
``test_blocktree_view.py``'s split, since this route has no 404 path of
its own to degrade.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.store import Store
from precis.store import pool as _pool
from precis.store import revision_context as _revision_context
from precis_web.app import create_app
from precis_web.config import WebConfig


@pytest.fixture
def design_client(store: Store, runtime_with_store: Any, tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


@contextlib.contextmanager
def _counting(store: Store) -> Iterator[list[str]]:
    """Monkeypatch ``store.pool.connection`` so every ``conn.execute``
    inside the ``with`` block records its statement — the S1 acceptance
    criterion's "≤ 3 SELECTs per render" check, without needing a real
    query-log sidecar.

    The count is only meaningful when no foreign statement can land on a
    patched conn, so the block also clears the two pieces of
    context-local pool state an earlier test in this worker can leak in
    (gr588029): a live ``revision_context``, which makes every checkout
    send ``set_config`` — on a shared conn that execute lands while the
    patch is on; and ``pin_connection``'s ``_PINNED``, which makes every
    checkout share one conn — another holder's statements then count
    too, and a closed pin fails the checkout outright.
    """
    calls: list[str] = []
    original = store.pool.connection
    rc_token = _revision_context._current.set(None)
    pin_token = _pool._PINNED.set(None)

    @contextlib.contextmanager
    def counting_connection() -> Iterator[Any]:
        with original() as conn:
            real_execute = conn.execute

            def counted(*args: Any, **kwargs: Any) -> Any:
                calls.append(str(args[0]) if args else "")
                return real_execute(*args, **kwargs)

            conn.execute = counted  # type: ignore[method-assign]
            try:
                yield conn
            finally:
                conn.execute = real_execute  # type: ignore[method-assign]

    store.pool.connection = counting_connection  # type: ignore[assignment]
    try:
        yield calls
    finally:
        store.pool.connection = original  # type: ignore[method-assign]
        _pool._PINNED.reset(pin_token)
        _revision_context._current.reset(rc_token)


def test_design_list_empty_renders_zero_designs_and_zero_structures(
    design_client: TestClient,
) -> None:
    r = design_client.get("/design")
    assert r.status_code == 200
    assert "No live se designs or structures yet" in r.text
