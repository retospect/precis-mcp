"""``/eye/<handle>`` — the focus page (``fisheye-everywhere.md`` in-scope 4,
AC 5): the same ladder as the MCP ``get(extent=)``, rendered in the
browser with every handle linked to its own focus page."""

from __future__ import annotations

import base64
import html
import re
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.handlers.profile import ProfileHandler
from precis.users import hash_password
from precis.utils import handle_registry
from precis_web.app import create_app
from precis_web.config import WebConfig
from precis_web.routes.eye import linkify_handles
from tests._mcpd import calls_in, run_example
from tests._mcpd_drycall import DryCall
from tests.conftest import unframe

pytestmark = pytest.mark.db


@pytest.fixture
def client(runtime_with_store: Any) -> TestClient:
    app = create_app(
        runtime=runtime_with_store,
        web_config=WebConfig(auth_required=False, corpus_dir=None),
    )
    return TestClient(app)


def _seed(store: Any) -> tuple[Any, Any]:
    todo = store.insert_ref(kind="todo", slug=None, title="Ship the ring")
    quest = store.insert_ref(kind="quest", slug=None, title="Grow the mesh")
    store.add_link(src_ref_id=todo.id, dst_ref_id=quest.id, relation="serves")
    return todo, quest


def test_focus_page_stamps_server_timing(client: TestClient, store: Any) -> None:
    """gr489660: every /eye response carries Server-Timing so a cold load
    is attributable in logs/devtools."""
    todo, _quest = _seed(store)
    r = client.get(f"/eye/td{todo.id}")
    assert r.headers.get("server-timing", "").startswith("app;dur=")


def test_focus_page_renders_the_mcp_eye_with_linked_handles(
    client: TestClient, runtime_with_store: Any, store: Any
) -> None:
    todo, quest = _seed(store)
    page = client.get(f"/eye/td{todo.id}")  # default rung: fisheye+1hop
    assert page.status_code == 200
    mcp_body, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "todo", "id": todo.id, "extent": "fisheye+1hop"}
    )
    assert not err
    assert "Roadmap:" in page.text and "serves: <span" in page.text
    assert f'href="/eye/qu{quest.id}?extent=fisheye%2B1hop"' in page.text
    # the MCP head line, with its own handle turned into a self-link
    # (gr524009: the head now carries the age/read chip)
    assert re.fullmatch(
        rf"td{todo.id} \[todo\] Ship the ring  "
        rf"\[created -\d+s · read 1× · last -\d+s\]",
        unframe(mcp_body).splitlines()[0],
    )
    assert f">td{todo.id}</a>" in page.text and "[todo] Ship the ring" in page.text
    # the ladder row names every rung, the current one marked
    for rung in ("kwd", "summary", "verbatim", "fisheye", "fisheye+2hop", "+recall"):
        assert f">{rung}</a>" in page.text
    assert f"/todo/{todo.id}" in page.text  # the native reader link


def _shown_call(page_text: str) -> dict[str, Any]:
    """The one call the focus header shows, read back from the page."""
    (example,) = (
        e
        for e in calls_in(html.unescape(re.sub(r"<[^>]+>", "", page_text)))
        if e.arguments.get("extent")
    )
    assert not example.placeholder, example.arguments
    assert not run_example(example, dry=DryCall()).is_error
    return example.arguments


def test_focus_page_header_shows_a_call_that_runs(
    client: TestClient, store: Any
) -> None:
    """The header names the handle's own kind and the rung and filters of the
    page, not ``<kind>/get``. If this fails a reader copies a call that cannot
    run. Every focus the route renders has a known kind: a handle whose kind is
    unknown is the 404 "Not a handle" page, which has no header call."""
    todo, _quest = _seed(store)
    shown = _shown_call(client.get(f"/eye/td{todo.id}").text)
    assert shown == {
        "path": "todo/get",
        "id": f"td{todo.id}",
        "extent": "fisheye+1hop",
    }
    ringed = _shown_call(
        client.get(
            f"/eye/td{todo.id}",
            params={"extent": "kwd", "q": "serves", "kind": "quest"},
        ).text
    )
    assert ringed["path"] == "todo/get" and ringed["extent"] == "kwd"
    assert ringed["q"] == "serves" and ringed["ring"] == {"kinds": ["quest"]}
    skill = _shown_call(
        client.get("/eye/sk:precis-fisheye-help", params={"extent": "kwd"}).text
    )
    assert skill["path"] == "skill/get" and skill["id"] == "precis-fisheye-help"
    page = client.get(f"/eye/td{todo.id}").text
    assert "&lt;kind&gt;" not in page and "<kind>" not in page


def test_focus_page_takes_the_rung_and_the_group_filter(
    client: TestClient, store: Any
) -> None:
    todo, _quest = _seed(store)
    kwd = client.get(f"/eye/td{todo.id}", params={"extent": "kwd"})
    assert kwd.status_code == 200
    assert "— linked (1 hop) —" not in kwd.text and "Ship the ring" in kwd.text
    bad = client.get(f"/eye/td{todo.id}", params={"extent": "fisheye+9hop"})
    assert bad.status_code == 400 and "Unknown rung" in bad.text
    # q= at fisheye+2hop reaches the dispatcher as the group filter
    grp = client.get(
        f"/eye/td{todo.id}", params={"extent": "fisheye+2hop", "q": "paper:cites"}
    )
    assert grp.status_code == 200 and "no second-hop group" in grp.text


def test_focus_page_on_a_skill_and_on_a_dead_handle(
    client: TestClient, store: Any
) -> None:
    skill = client.get("/eye/sk:precis-fisheye-help", params={"extent": "kwd"})
    assert skill.status_code == 200
    assert ">sk:precis-fisheye-help</a> [skill]" in skill.text
    todo, _quest = _seed(store)
    store.retire_ref(todo.id)
    gone = client.get(f"/eye/td{todo.id}")
    assert gone.status_code == 404 and "[error:" in gone.text
    assert client.get("/eye/not-a-handle").status_code == 404


def test_chunk_focus_up_link_targets_its_record(client: TestClient, store: Any) -> None:
    """gr520288: a ``pc<id>`` focus's "up" is its owning record. The old
    disabled "a chunk handle; zoom out from its record" reason left the
    reader one manual step from the link they wanted."""
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(kind="paper", slug="uplink26", title="Host paper")
    chunks = store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text="body text")])
    page = client.get(f"/eye/pc{chunks[0].id}")
    assert page.status_code == 200
    assert f'data-zoom-out="pa{ref.id}"' in page.text
    assert f'href="/eye/pa{ref.id}?extent=fisheye%2B1hop"' in page.text
    assert 'data-key="U ArrowUp"' in page.text


def _assert_focuses_the_entry(page: str, entry_id: int, other_text: str) -> None:
    """A quest-log chunk takes the document eye (gr703057): the selected
    entry is the one verbatim focus, and another entry shows at most as a
    collapsed summary row — never as, or in place of, the focus."""
    lines = page.splitlines()
    focus = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("▸ ")]
    assert len(focus) == 1, page
    assert f">ql{entry_id}</a>" in lines[focus[0]]
    assert "because its exposed site may bind nitrogen." in lines[focus[0] + 1]
    others = [ln for ln in lines if other_text in ln]
    assert all(ln.lstrip().startswith("· ") for ln in others), others


def test_structure_log_entry_link_opens_the_quest_entry(
    client: TestClient, runtime_with_store: Any, store: Any
) -> None:
    """gr553318: follow the rendered entry link through the real dispatcher."""
    from precis.quest.logbook import append_entry

    quest = store.insert_ref(kind="quest", slug=None, title="Candidate search")
    candidate = store.insert_ref(
        kind="structure", slug="linked-candidate", title="Site"
    )
    other_text = "A separate log entry that must not replace the selected reasoning."
    append_entry(store, quest.id, text=other_text, entry_type="note", by="agent")
    text = f"Consider st{candidate.id} because its exposed site may bind nitrogen."
    append_entry(store, quest.id, text=text, entry_type="hypothesis", by="agent")
    entry = store.chunks.list_chunks_for_ref(quest.id)[1]
    assert entry.ord == 1

    page = client.get(f"/eye/st{candidate.id}")

    assert page.status_code == 200
    target = re.search(rf'href="([^"]+)"[^>]*>ql{entry.id}</a>', page.text)
    assert target is not None, page.text
    entry_page = client.get(target.group(1))
    assert entry_page.status_code == 200, entry_page.text
    _assert_focuses_the_entry(entry_page.text, entry.id, other_text)
    assert f'data-zoom-out="qu{quest.id}"' in entry_page.text
    assert "[error:" not in entry_page.text
    ordinal_page = client.get(f"/eye/qu{quest.id}~1")
    assert ordinal_page.status_code == 200, ordinal_page.text
    _assert_focuses_the_entry(ordinal_page.text, entry.id, other_text)

    body, error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "quest", "id": quest.id, "extent": "fisheye+1hop"}
    )
    assert not error, body
    assert f"qu{quest.id} [quest] Candidate search" in body


@pytest.mark.parametrize("kind, code", [("quest", "qu"), ("todo", "td")])
def test_plain_numeric_eye_keeps_record_focus(
    client: TestClient, runtime_with_store: Any, store: Any, kind: str, code: str
) -> None:
    ref = store.insert_ref(kind=kind, slug=None, title="Plain numeric focus")

    body, error = runtime_with_store.dispatch_with_status(
        "get", {"kind": kind, "id": ref.id, "extent": "fisheye+1hop"}
    )
    page = client.get(f"/eye/{code}{ref.id}")

    assert not error, body
    assert f"{code}{ref.id} [{kind}] Plain numeric focus" in body
    assert page.status_code == 200, page.text
    assert f">{code}{ref.id}</a>" in page.text
    assert f"[{kind}] Plain numeric focus" in page.text
    assert "[error:" not in page.text


def test_numeric_eye_missing_ordinal_falls_back_to_record(
    client: TestClient, runtime_with_store: Any, store: Any
) -> None:
    quest = store.insert_ref(kind="quest", slug=None, title="No entry yet")

    page = client.get(f"/eye/qu{quest.id}~99")
    body, error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "quest", "id": f"{quest.id}~99", "extent": "fisheye+1hop"}
    )

    assert page.status_code == 200, page.text
    assert not error, body
    assert f"qu{quest.id} [quest] No entry yet" in body
    assert "[error:" not in page.text


def test_numeric_eye_invalid_ordinal_still_refuses(
    runtime_with_store: Any, store: Any
) -> None:
    quest = store.insert_ref(kind="quest", slug=None, title="Invalid selector")

    body, error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "quest", "id": f"{quest.id}~invalid", "extent": "fisheye"}
    )

    assert error
    assert "[error:BadInput]" in body


def test_focus_page_keeps_the_up_link_on_a_soft_deleted_focus(
    client: TestClient, store: Any
) -> None:
    """``/graph`` parity: the focus resolves ``include_deleted``, so a
    soft-deleted focus — body 404s on ``[error:Gone]`` — still shows its
    up link to a live far end, or the rule's reason when none is live."""
    parent = store.insert_ref(kind="quest", slug=None, title="Parent")
    focus = store.insert_ref(kind="quest", slug=None, title="Retired")
    store.add_link(src_ref_id=focus.id, dst_ref_id=parent.id, relation="serves")
    store.retire_ref(focus.id)
    page = client.get(f"/eye/qu{focus.id}")
    assert page.status_code == 404 and "[error:" in page.text
    assert f'data-zoom-out="qu{parent.id}"' in page.text
    assert f'href="/eye/qu{parent.id}?extent=fisheye%2B1hop"' in page.text
    # no live far end: the disabled reason shows rather than hiding the row
    orphan = store.insert_ref(kind="todo", slug=None, title="Orphan")
    store.retire_ref(orphan.id)
    page = client.get(f"/eye/td{orphan.id}")
    assert page.status_code == 404
    assert "no live parent (out) link from this todo" in page.text


def test_focus_page_ring_filters_narrow_and_chip(
    client: TestClient, store: Any
) -> None:
    """``fisheye-everywhere.md`` AC 1: ``?kind=&space=`` narrow every
    ring; the URL is the state — chips show it and every linked handle
    carries it forward."""
    from precis.store import Tag

    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    repo = store.insert_ref(kind="memory", slug=None, title="Repo note")
    other = store.insert_ref(kind="memory", slug=None, title="Research note")
    paper = store.insert_ref(kind="paper", slug="wenzel16", title="XPS")
    store.add_tag(repo.id, Tag.closed("SPACE", "repo-dev"), set_by="system")
    for near in (repo, other, paper):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")

    page = client.get(
        f"/eye/me{focus.id}", params={"kind": "memory", "space": "repo-dev"}
    )
    assert page.status_code == 200
    assert f"me{repo.id}" in page.text  # the matching neighbour
    assert f"me{other.id}" not in page.text.split("ring:")[-1]  # untagged: out
    assert f"pa{paper.id}" not in page.text.split("ring:")[-1]  # wrong kind: out
    # the chips reflect the URL state and the links carry it forward
    assert "kind:memory" in page.text and "space:repo-dev" in page.text
    assert (
        f"/eye/me{repo.id}?extent=fisheye%2B1hop&kind=memory&space=repo-dev"
        in page.text
    )
    # the same URL without the params renders the full ring, no chips
    full = client.get(f"/eye/me{focus.id}")
    assert f"me{other.id}" in full.text and f"pa{paper.id}" in full.text
    assert 'aria-label="ring filters"' not in full.text


def test_focus_page_rejects_a_bad_ring_filter(client: TestClient, store: Any) -> None:
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    bad = client.get(f"/eye/me{focus.id}", params={"kind": "nosuchkind"})
    assert bad.status_code == 400 and "unknown kind" in bad.text
    bad = client.get(f"/eye/me{focus.id}", params={"space": "outer"})
    assert bad.status_code == 400 and "unknown space" in bad.text


def test_focus_page_redirects_a_draft_handle_to_its_root_section(
    client: TestClient, store: Any
) -> None:
    """gr489478: ``/eye/dr<id>`` focused nothing — a draft's eye is its
    root section, so the record handle redirects to the ``dc`` chunk."""
    ref, title_chunk = store.drafts.create_draft(name="deye", title="D")
    r = client.get(f"/eye/dr{ref.id}", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == (
        f"/eye/dc{title_chunk.chunk_id}?extent=fisheye%2B1hop"
    )
    # ring filter / rung state rides the redirect
    r = client.get(
        f"/eye/dr{ref.id}",
        params={"extent": "fisheye", "kind": "memory"},
        follow_redirects=False,
    )
    assert (
        r.headers["location"]
        == f"/eye/dc{title_chunk.chunk_id}?extent=fisheye&kind=memory"
    )
    page = client.get(f"/eye/dr{ref.id}")
    assert page.status_code == 200 and f"dc{title_chunk.chunk_id}" in page.text


def test_focus_page_second_hop_counts_link_to_their_expansion(
    client: TestClient, store: Any
) -> None:
    """gr489577: each ``N kind via rel`` line links to the page with that
    group's ``q=<kind>:<label>`` expansion applied."""
    focus = store.insert_ref(kind="todo", slug=None, title="Focus")
    near = store.insert_ref(kind="quest", slug=None, title="Near")
    far = store.insert_ref(kind="paper", slug="g18", title="Far")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="serves")
    store.add_link(src_ref_id=near.id, dst_ref_id=far.id, relation="cites")
    page = client.get(f"/eye/td{focus.id}", params={"extent": "fisheye+2hop"})
    assert page.status_code == 200
    assert "1 paper via cites" in page.text
    assert f"/eye/td{focus.id}?extent=fisheye%2B2hop&q=paper%3Acites" in page.text


def test_more_hint_overflow_line_links_to_the_group_expansion(
    client: TestClient, store: Any
) -> None:
    """gr520244: the ``… +N more · get(…)`` overflow line's get() hint is
    clickable — the link is that call, ``q=<label>`` on the same page."""
    focus = store.insert_ref(kind="todo", slug=None, title="Hub")
    for i in range(10):
        q = store.insert_ref(kind="quest", slug=None, title=f"Goal {i}")
        store.add_link(src_ref_id=focus.id, dst_ref_id=q.id, relation="serves")
    page = client.get(f"/eye/td{focus.id}")  # default rung: fisheye+1hop
    assert page.status_code == 200
    assert "serves (10):" in page.text
    href = f"/eye/td{focus.id}?extent=fisheye%2B1hop&q=serves"
    assert (
        f'<a class="eye-handle text-info underline" href="{href}">… +2 more</a>'
        in page.text
    )


def test_index_redirects_a_handle_and_searches_a_query(
    client: TestClient, store: Any
) -> None:
    todo, _quest = _seed(store)
    r = client.get("/eye/", params={"q": f"td{todo.id}"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/eye/td{todo.id}?extent=fisheye%2B1hop"
    hits = client.get("/eye/", params={"q": "ring"})
    assert hits.status_code == 200 and 'name="q"' in hits.text


def test_focus_page_tag_chips_link_to_the_tag_view(
    client: TestClient, store: Any
) -> None:
    """gr575024: a ``[ns:value]`` chip on the rendered eye links the tag
    view and carries the fetch-on-demand count popover."""
    from precis.store import Tag

    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    store.add_tag(focus.id, Tag.open("programme:factory-and-routing"), set_by="system")
    page = client.get(f"/eye/me{focus.id}")
    assert page.status_code == 200
    assert 'href="/tags/refs?tag=programme%3Afactory-and-routing"' in page.text
    assert 'hx-get="/preview/tag?text=programme%3Afactory-and-routing"' in page.text


def test_tag_chip_view_and_preview_resolve_the_chip(
    client: TestClient, store: Any
) -> None:
    """``/tags/refs?tag=`` + ``/preview/tag`` share
    :func:`resolve_tag_chip`: an OPEN-rendered chip (``section:index``)
    resolves its sentinel row, a closed chip (``SPACE:repo-dev``) its
    split, so click and hover land on the same refs."""
    from precis.store import Tag

    a = store.insert_ref(kind="memory", slug=None, title="ChipTarget")
    store.add_tag(a.id, Tag.open("section:index"))
    b = store.insert_ref(kind="todo", slug=None, title="ClosedTarget")
    store.add_tag(b.id, Tag.closed("SPACE", "repo-dev"))

    page = client.get("/tags/refs", params={"tag": "section:index"})
    assert page.status_code == 200 and "ChipTarget" in page.text
    page = client.get("/tags/refs", params={"tag": "SPACE:repo-dev"})
    assert "ClosedTarget" in page.text

    pop = client.get("/preview/tag", params={"text": "section:index"})
    assert pop.status_code == 200 and "1 live ref tagged" in pop.text
    missing = client.get("/preview/tag", params={"text": "nope:nothing"})
    assert "no such" in missing.text


def test_linkify_handles_links_only_real_handles() -> None:
    out = linkify_handles(
        "see me4641 and pc13 — not ab12, mao18 or 5mx20; sk:precis-get-help"
    )
    assert 'href="/eye/me4641?extent=fisheye%2B1hop"' in out
    assert ">me4641</a>" in out
    assert 'href="/eye/pc13?' in out
    assert "ab12" in out and 'href="/eye/ab12' not in out
    assert 'href="/eye/mao18' not in out and 'href="/eye/mx20' not in out
    assert 'href="/eye/sk:precis-get-help?' in out
    assert linkify_handles("<b>") == "&lt;b&gt;"


def test_linkify_handles_links_slash_chained_handles() -> None:
    """gr594855: ``gr592999/gr592563`` links BOTH handles — the chain
    roots at a handle admitted on its own boundary; a ``/`` after a
    letter stays the path guard."""
    out = linkify_handles("starts on sub-pieces like gr592999/gr592563.")
    assert 'href="/eye/gr592999?extent=fisheye%2B1hop"' in out
    assert ">gr592999</a>" in out
    assert 'href="/eye/gr592563?extent=fisheye%2B1hop"' in out
    assert ">gr592563</a>" in out
    out = linkify_handles("see https://x.ts.net/eye/td573348 and x/gr12")
    assert 'href="/eye/td573348' not in out and 'href="/eye/gr12' not in out


def test_linkify_handles_chains_only_off_recognized_handles() -> None:
    """td596055 (review of td595891): a bare ``\\d/`` boundary admitted
    the tail, so ``https://example.org/2026/gr592563`` linked
    ``gr592563``. Chaining requires the segment before the ``/`` to be
    a recognized handle itself."""
    out = linkify_handles("see https://example.org/2026/gr592563 today")
    assert 'href="/eye/gr592563' not in out
    # a digit run is not a handle, nor is a handle inside a path
    out = linkify_handles("paths 12345/td42 and x/gr12/zz9/qu3")
    assert 'href="/eye/td42' not in out
    assert 'href="/eye/gr12' not in out and 'href="/eye/qu3' not in out
    # an unrecognized code breaks the chain; the head still links
    out = linkify_handles("gr1/zz9/td2 here")
    assert 'href="/eye/gr1?' in out
    assert 'href="/eye/zz9' not in out and 'href="/eye/td2' not in out
    # a transitive chain of recognized handles links every segment
    out = linkify_handles("gr1/td2/qu3 all link")
    for h in ("gr1", "td2", "qu3"):
        assert f'href="/eye/{h}?extent=fisheye%2B1hop"' in out
        assert f">{h}</a>" in out


def test_linkify_handles_hover_preview_fetches_on_demand() -> None:
    """gr575024: a linked handle carries the shared Alpine/htmx popover
    slot — the card is a ``/preview/<kind>/<pk>`` (record) or
    ``/preview/chunk/<h>`` (chunk) fragment htmx fetches on first
    mouseenter; the Alpine hover-intent timer supplies the delay."""
    out = linkify_handles("see me4641 and pc13 and st7~aC12 and sk:precis-get-help")
    assert 'hx-get="/preview/memory/4641"' in out
    assert 'hx-get="/preview/chunk/pc13"' in out
    assert 'hx-get="/preview/structure/7"' in out  # ~-token previews its base
    assert 'hx-trigger="mouseenter once"' in out
    # a ``sk:<slug>`` eye handle has no ref-addressable preview — plain link
    assert 'href="/eye/sk:precis-get-help?' in out
    assert 'hx-get="/preview/skill' not in out


def test_linkify_handles_links_numeric_structure_atom_addresses() -> None:
    out = linkify_handles("st7#12 and issue#5")
    assert 'href="/eye/st7%2312?' in out
    assert 'hx-get="/preview/structure/7"' in out
    assert "and issue#5" in out


def test_linkify_handles_tag_chips_link_to_the_tag_view() -> None:
    """gr575024: a ``[ns:value]`` chip links to ``/tags/refs?tag=`` —
    the stored tag view — and hovers its carry-count from
    ``/preview/tag``; the closed-vs-OPEN split is the route's to make,
    so the chip text rides verbatim."""
    out = linkify_handles(
        "head [programme:factory-and-routing] [section:index] [SPACE:repo-dev] "
        "[created -1d · read 3× · last -2m] [todo] [error:Gone] tail"
    )
    for chip in (
        "programme:factory-and-routing",
        "section:index",
        "SPACE:repo-dev",
    ):
        q = chip.replace(":", "%3A")
        assert f'href="/tags/refs?tag={q}"' in out
        assert f'hx-get="/preview/tag?text={q}"' in out
        assert f">[{chip}]</a>" in out
    # a ``[kind]`` chip, the ``[created …]`` stamp and ``[error:…]`` are
    # not tags — they stay text
    tail = out.split("[created", 1)[1]
    assert "[todo]" in tail and "[error:Gone]" in tail
    assert 'href="/tags/refs' not in tail
    assert 'hx-get="/preview/tag' not in tail


def test_linkify_handles_exclude_keeps_a_handle_as_text() -> None:
    """The quest page's self-handle: ``exclude`` leaves it unlinked (the
    page already links it once via ``_eye_link.html.j2``) while a
    ``/``-chain through it stays live."""
    out = linkify_handles("see qu97 and td1", exclude={"qu97"})
    assert 'href="/eye/qu97' not in out and ">qu97</a>" not in out
    assert 'href="/eye/td1?extent=fisheye%2B1hop"' in out
    out = linkify_handles("chain qu97/td2", exclude={"qu97"})
    assert 'href="/eye/qu97' not in out
    assert 'href="/eye/td2?extent=fisheye%2B1hop"' in out


# ── gr490266: /eye must not leak another owner's profile ─────────────


@pytest.fixture
def authed_client(runtime_with_store: Any) -> TestClient:
    """Basic gate on, so the signed-in user reaches the handler as
    ``user:<abbrev>`` (the plain ``client`` runs auth-off, anonymous)."""
    cfg = WebConfig(corpus_dir=None, auth_required=True)
    return TestClient(create_app(runtime=runtime_with_store, web_config=cfg))


def _basic(login: str, password: str) -> dict[str, str]:
    raw = base64.b64encode(f"{login}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _seed_reto_profile(store: Any) -> Any:
    store.create_web_user(login="reto", abbrev="rs", password=hash_password("pw"))
    store.create_web_user(login="alice", abbrev="al", password=hash_password("pw"))
    store.upsert_kinds([ProfileHandler.spec])
    return store.insert_ref(
        kind="profile",
        slug=None,
        title="SecretPalette",
        meta={"profile": {"name": "SecretPalette"}},
        owner_login="reto",
    )


def test_eye_focus_exports_highlight_provenance(
    authed_client: TestClient, store: Any
) -> None:
    store.create_web_user(login="reto", abbrev="rs", password=hash_password("pw"))
    todo, _ = _seed(store)
    page = authed_client.get(f"/eye/td{todo.id}", headers=_basic("reto", "pw"))
    assert page.status_code == 200
    assert f'data-page-ref="td{todo.id}"' in page.text


def test_eye_workspace_slug_exports_canonical_highlight_provenance(
    authed_client: TestClient, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def render_workspace(request: Any, verb: str, args: dict[str, Any]) -> Any:
        assert args["id"] == "example-workspace~aC12"
        assert "page_ref" not in args
        return "Selected atom", False

    monkeypatch.setattr("precis_web.routes.eye.await_dispatch", render_workspace)
    store.create_web_user(login="reto", abbrev="rs", password=hash_password("pw"))
    ref = store.insert_ref(kind="structure", slug="example-workspace", title="Example")
    page = authed_client.get(
        "/eye/example-workspace~aC12", headers=_basic("reto", "pw")
    )
    assert page.status_code == 200
    assert f'data-page-ref="st{ref.id}"' in page.text


def test_eye_profile_is_hidden_from_another_owner(
    authed_client: TestClient, store: Any
) -> None:
    prof = _seed_reto_profile(store)
    r = authed_client.get(f"/eye/pf{prof.id}", headers=_basic("alice", "pw"))
    assert r.status_code == 404
    assert "SecretPalette" not in r.text


def test_eye_profile_is_visible_to_its_owner(
    authed_client: TestClient, store: Any
) -> None:
    prof = _seed_reto_profile(store)
    r = authed_client.get(f"/eye/pf{prof.id}", headers=_basic("reto", "pw"))
    assert r.status_code == 200
    assert "SecretPalette" in r.text


def test_eye_hub_ring_hides_other_owners_profile(
    authed_client: TestClient, store: Any
) -> None:
    prof = _seed_reto_profile(store)
    hub = store.insert_ref(kind="todo", slug=None, title="Ring hub")
    store.add_link(src_ref_id=hub.id, dst_ref_id=prof.id, relation="related-to")
    url = f"/eye/{handle_registry.format_handle('todo', hub.id)}"
    r = authed_client.get(url, headers=_basic("alice", "pw"))
    assert r.status_code == 200
    assert "Ring hub" in r.text
    assert "SecretPalette" not in r.text
    r = authed_client.get(url, headers=_basic("reto", "pw"))
    assert r.status_code == 200
    assert "SecretPalette" in r.text
