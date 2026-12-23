"""Read the original event ledger without requiring its old log view."""

import pytest

from precis.store import Store
from tests._refs import insert_gripe


@pytest.mark.parametrize("kind", ["memory", "todo", "gripe", "quest"])
@pytest.mark.parametrize(
    "reason",
    ["Status correction", "See the next line.\n" + "é" * 8192],
    ids=["short", "multiline"],
)
def test_log_recovers_the_stored_retag_reason(
    store: Store, kind: str, reason: str
) -> None:
    record = (
        insert_gripe(store, "Retag audit")
        if kind == "gripe"
        else store.insert_ref(kind=kind, slug=None, title="Retag audit")
    )
    event_id = store.append_event(
        record.id, source="agent", event="retagged", payload={"reason": reason}
    )
    (row,) = store.events_for(record.id, source="agent", event="retagged")
    assert row.event_id == event_id and row.ref_id == record.id
    assert row.payload["reason"] == reason
