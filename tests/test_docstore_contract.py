"""The core record store obeys the package's shared document contract."""

from __future__ import annotations

import uuid
from typing import Any

import mcp_dispatch_store as api
import psycopg
from mcp_dispatch_store.testing import check_store

from precis.docstore import RecordStore


def test_the_record_store_obeys_the_complete_document_contract(
    docstore_connection: psycopg.Connection[Any],
) -> None:
    def make() -> RecordStore:
        return RecordStore(
            docstore_connection, prefix="contract/" + uuid.uuid4().hex, actor="writer"
        )

    check_store(make, api)
