"""The "+ New draft" flow against a real store.

The route creates the owning project todo, reads the new id out of that
create receipt, and binds the draft to it. The unit tests in
``test_drafts.py`` answer the dispatch with a canned body, so they cannot
show a receipt the route no longer reads: this test runs the real handlers.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.runtime import PrecisRuntime
from precis.store.store import Store
from precis_web.app import create_app
from precis_web.config import WebConfig
from precis_web.routes.drafts import _parse_id

pytestmark = pytest.mark.db


@pytest.fixture
def client(runtime_with_store: PrecisRuntime) -> TestClient:
    app = create_app(
        runtime=runtime_with_store,
        web_config=WebConfig(auth_required=False, corpus_dir=None),
    )
    return TestClient(app)


def test_parse_id_reads_a_real_todo_create_receipt(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    body, is_error = runtime_with_store.dispatch_with_status(
        "put", {"kind": "todo", "text": "receipt reader probe"}, fold=False
    )
    assert not is_error, body
    project_id = _parse_id(body)
    assert project_id is not None, body
    ref = store.get_ref(kind="todo", id=project_id)
    assert ref is not None and ref.title == "receipt reader probe"


def test_parse_id_ignores_ids_below_the_first_line() -> None:
    assert _parse_id("created todo td41 (STATUS:open).\nnext: see td7, id=9") == 41
    assert _parse_id("created widget id=12 (queued)") == 12
    assert _parse_id("error: nothing created\nid=5") is None
    assert _parse_id("") is None


def test_new_draft_binds_the_draft_to_its_new_project(
    client: TestClient, store: Store
) -> None:
    r = client.post(
        "/drafts/new",
        data={
            "title": "Receipt Reader Draft",
            "doctype": "patent",
            "summary": "A widget that folds itself.",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/drafts/receipt-reader-draft"

    draft = store.get_ref(kind="draft", id="receipt-reader-draft")
    assert draft is not None
    project_id = store.drafts.draft_owner(draft.id)
    assert project_id is not None
    project = store.get_ref(kind="todo", id=project_id)
    assert project is not None
    assert project.title == "A widget that folds itself."
    assert (project.meta or {})["workspace"]["doc_type"] == "patent"
