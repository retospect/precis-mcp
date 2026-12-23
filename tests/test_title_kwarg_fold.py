"""Memory titles are distinct from the body throughout a record's life."""

from mcp_dispatch_pg import Content

from precis.runtime import PrecisRuntime


def test_put_then_edit_title_preserves_the_body(
    copied_memory: PrecisRuntime, content: Content
) -> None:
    created, failed = copied_memory.dispatch_with_status(
        "put",
        {"kind": "memory", "title": "Original title", "text": "The original body"},
    )
    assert not failed, created
    handle = created.split()[1]
    row = content.get(int(handle[2:]), mark=None)[0]
    assert (row.title, row.text) == ("Original title", "The original body")
    edited, failed = copied_memory.dispatch_with_status(
        "edit", {"kind": "memory", "id": handle, "title": "Changed title"}
    )
    assert not failed, edited
    row = content.get(row.id, mark=None)[0]
    assert (row.title, row.text) == ("Changed title", "The original body")
