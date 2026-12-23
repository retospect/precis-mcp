"""Page open issues across the native resource boundary."""

from __future__ import annotations

import re
from typing import Any

import psycopg
from mcp_dispatch_pg import Content

from precis.store import Store
from precis.testing.content import served_copied


def test_open_list_pages_through_args(
    store: Store, content_db: psycopg.Connection[Any], content: Content
) -> None:
    with served_copied("todo", store, content_db) as (runtime, _recording):
        ids = [
            content.put(
                "todo",
                title=f"paging probe {i:02d}",
                text="body",
                tags=["STATUS:open"],
            ).handle
            for i in range(25)
        ]
        closed = content.put("todo", title="Closed", text="body", tags=["STATUS:done"])

        def get(offset: int) -> list[str]:
            body, failed = runtime.dispatch_with_status(
                "get",
                {
                    "kind": "todo",
                    "id": "/open",
                    "__extras__": {"limit": 10, "offset": offset},
                },
            )
            assert not failed, body
            assert closed.handle not in body
            if offset < 20:
                assert f'"offset": {offset + 10}' in body, body
            return re.findall(r"\btd\d+\b", body)

        pages = [get(i) for i in (0, 10, 20)]
        assert list(map(len, pages)) == [10, 10, 5]
        assert [handle for page in pages for handle in page] == ids[::-1]
