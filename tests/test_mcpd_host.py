"""The dispatch host over a real FastMCP, with stub kinds and a fake core.

Every test goes through ``tests/mcpd_stub.ask``: a FastMCP with the host's four
tools registered through the production ``_offload_sync`` seam, and a real MCP
client session over in-memory streams. Core's seven verbs are replaced by
``FakeCore`` (what reached them is the assertion), except where a test says it
uses the real stateless runtime.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent
from mcp_dispatch import Bound, check

from precis.mcpd import host as host_module
from precis.mcpd import texts
from precis.mcpd.calls import parse
from precis.mcpd.host import (
    Host,
    build_dispatch,
    infer_create_verb,
    legacy_label,
    render_error,
)
from precis.runtime import PrecisRuntime
from precis.tools import core
from tests.mcpd_stub import (
    STUB_KINDS,
    FakeCore,
    Plain,
    ask,
    list_tools,
    stub_dispatch,
    stub_host,
    text_of,
)

IMAGE = ImageContent(type="image", mimeType="image/png", data="YQ==")


@pytest.fixture(autouse=True)
def stateless(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> None:
    monkeypatch.setattr(core, "_runtime", runtime_stateless)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCore:
    return FakeCore().install(monkeypatch)


@pytest.fixture(scope="module")
def host() -> Host:
    return stub_host()


def one(host: Host, tool: str, **arguments: Any) -> CallToolResult:
    return ask(host, (tool, arguments))[0]


def error_call(result: CallToolResult) -> tuple[str, dict[str, Any]]:
    """The call a refusal names in its `next:` line, parsed."""
    line = next(l for l in text_of(result).split("\n") if l.startswith("  next: "))
    tool, path, params = parse(line.removeprefix("  next: "))
    return tool, ({"path": path, **params} if path else params)


# ------------------------------------------------------------------- tools


def test_four_tools_without_share_or_library_guides(host: Host) -> None:
    tools = {t.name: t for t in list_tools(host)}
    assert list(tools) == ["get", "search", "create", "destroy"]
    hints = {name: t.annotations for name, t in tools.items()}
    assert hints["get"].readOnlyHint and hints["search"].readOnlyHint
    assert hints["create"].readOnlyHint is False and not hints["create"].destructiveHint
    assert hints["destroy"].destructiveHint is True
    assert all(t.meta == {"anthropic/alwaysLoad": True} for t in tools.values())
    assert "skill" not in host.registry.names()


def test_texts_stay_small(host: Host) -> None:
    for tool in list_tools(host):
        assert len(tool.description) < 1000, tool.name
    assert len(texts.INSTRUCTIONS.encode()) < 2000
    assert len(texts.RESTRICTED_INSTRUCTIONS.encode()) < 2000
    assert host.dispatch.initial_message == texts.INSTRUCTIONS
    sizes = host.dispatch.first_read()
    assert sum(sizes.values()) < 6000, sizes


def test_instruction_calls_are_in_the_call_form() -> None:
    for line in (texts.INSTRUCTIONS, texts.RESTRICTED_INSTRUCTIONS):
        assert "get(" not in line and "kind=" not in line
    registry = stub_dispatch().registry
    assert list(registry.example_calls(texts.INSTRUCTIONS))


def test_the_library_check_is_clean_for_the_host_itself() -> None:
    # the stubs are not written for the check; the host's own tools, texts and
    # initial message, with precis-static's packages, are
    assert check.problems(build_dispatch({})) == []


def test_build_dispatch_registers_the_explicit_list_and_static() -> None:
    names = set(build_dispatch(STUB_KINDS).registry.names())
    assert names == {"memory", "paper", "gripe", "plain", "calc", "time"}


def test_only_the_default_host_discovers_wrappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.mcpd import kinds

    def broken() -> None:
        raise ModuleNotFoundError("missing wrapper dependency")

    monkeypatch.setattr(kinds, "all_kinds", broken)
    assert set(build_dispatch({}).registry.names()) == {"calc", "time"}
    with pytest.raises(ModuleNotFoundError, match="missing wrapper dependency"):
        build_dispatch()


# -------------------------------------------------------------------- help


def test_help_lists_kinds_and_runs_nothing(host: Host, fake: FakeCore) -> None:
    root, package, action = ask(
        host,
        ("get", {"path": "?"}),
        ("get", {"path": "memory/?"}),
        ("get", {"path": "memory/get?"}),
    )
    assert not (root.isError or package.isError or action.isError)
    assert "memory" in text_of(root) and "paper" in text_of(root)
    assert "memory/put" in text_of(package)
    assert "id" in text_of(action) and "Example" in text_of(action)
    assert fake.calls == []


def test_search_help_is_built_by_the_host(host: Host, fake: FakeCore) -> None:
    page, kind, missing = ask(
        host,
        ("search", {"path": "search?"}),
        ("get", {"path": "memory/search?"}),
        ("search", {"path": "gripe/search?"}),
    )
    text = text_of(page)
    assert "memory" in text and "paper" in text and "page_size" in text
    assert len(text) < 1500  # the library's page lists every kind's search in full
    assert "- q (" in text_of(kind) and "ligand" in text_of(kind)
    assert missing.isError and "gripe has no search" in text_of(missing)
    assert fake.calls == []


def test_search_help_across_kinds_tracks_copied_database() -> None:
    page = text_of(
        one(
            stub_host(copied_cross_kind_kinds=lambda: ("memory",)),
            "search",
            path="search?",
        )
    )
    across = next(
        line for line in page.splitlines() if line.startswith("Across kinds: ")
    )
    assert "limit" in across and "offset" in across
    assert "page_size" not in across and "sort" not in across
    assert len(page) < 1500

    empty_page = text_of(
        one(stub_host(copied_cross_kind_kinds=lambda: ()), "search", path="search?")
    )
    assert "Across kinds:" not in empty_page
    assert len(empty_page) < 1500


def test_help_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_module, "HELP_LIMIT", 200)
    result = one(stub_host(), "get", path="?")
    assert "help cut at 200 bytes" in text_of(result)
    assert not result.isError


def test_root_help_marks_unavailable_kinds() -> None:
    marked = stub_host(unavailable=lambda: {"paper": "missing key"})
    text = text_of(one(marked, "get", path="?"))
    assert "- paper: " in text
    assert "(unavailable: missing key)" in text.split("- paper: ")[1].split("\n")[0]
    assert "(unavailable" not in text.split("- memory: ")[1].split("\n")[0]


# ------------------------------------------------------- get, create, destroy


def test_get_reaches_core_with_the_path_kind(host: Host, fake: FakeCore) -> None:
    result = one(host, "get", path="memory/get", id="me1", extent="fisheye")
    assert not result.isError
    assert text_of(result).startswith("get(")
    assert fake.calls == [("get", {"kind": "memory", "id": "me1", "extent": "fisheye"})]


def test_create_runs_put_edit_and_tag(host: Host, fake: FakeCore) -> None:
    results = ask(
        host,
        ("create", {"path": "memory/put", "title": "t", "text": "x", "tags": ["a"]}),
        ("create", {"path": "memory/edit", "id": "me1", "find": "x", "text": "y"}),
        ("create", {"path": "memory/tag", "id": "me1", "add": ["b"]}),
    )
    assert not any(r.isError for r in results)
    assert fake.verbs == ["put", "edit", "tag"]
    assert fake.calls[0][1] == {
        "kind": "memory",
        "title": "t",
        "text": "x",
        "tags": ["a"],
    }


def test_destroy_runs_delete(host: Host, fake: FakeCore) -> None:
    result = one(host, "destroy", path="gripe/delete", id="gr5")
    assert not result.isError
    assert fake.calls == [("delete", {"kind": "gripe", "id": "gr5"})]


def test_a_verb_on_the_wrong_tool_is_refused(host: Host, fake: FakeCore) -> None:
    result = one(host, "destroy", path="memory/put", title="t")
    assert result.isError
    assert "goes through the `create` tool" in text_of(result)
    assert fake.calls == []


def test_unknown_argument_is_refused_before_core(host: Host, fake: FakeCore) -> None:
    result = one(host, "get", path="memory/get", idd="me1")
    assert result.isError and "unknown argument `idd`" in text_of(result)
    assert fake.calls == []


# ------------------------------------------------------------------ search


def test_search_with_one_kind_goes_through_the_registry(
    host: Host, fake: FakeCore
) -> None:
    result = one(host, "search", q="ligand", t="memory", page_size=3)
    assert not result.isError
    assert fake.calls == [("search", {"kind": "memory", "q": "ligand", "page_size": 3})]
    typed = one(host, "search", q="ligand", t="memory", page_size="many")
    assert typed.isError and "page_size" in text_of(typed)
    assert len(fake.calls) == 1


def test_search_without_a_kind_is_the_cross_kind_search(
    host: Host, fake: FakeCore
) -> None:
    ask(
        host,
        ("search", {"q": "ligand"}),
        ("search", {"q": "ligand", "t": "*", "sort": "recency"}),
        ("search", {"q": "ligand", "t": "paper, patent"}),
    )
    assert fake.verbs == ["search"] * 3
    kinds = [kwargs.get("kind") for _, kwargs in fake.calls]
    assert kinds == [None, "*", "paper, patent"]
    assert fake.calls[1][1] == {"kind": "*", "q": "ligand", "sort": "recency"}
    assert fake.calls[0][1] == {"q": "ligand"}


def test_source_is_the_cross_kind_paper_and_finding_search(
    host: Host, fake: FakeCore
) -> None:
    """``t: "source"`` names no package: the runtime expands it to paper and
    finding, as it did for ``search(kind='source')``."""
    result = one(host, "search", q="ligand", t="source")
    assert not result.isError, text_of(result)
    assert fake.calls == [("search", {"kind": "source", "q": "ligand"})]


def test_cross_kind_search_refuses_what_is_not_an_argument(
    host: Host, fake: FakeCore
) -> None:
    result = one(host, "search", q="x", ctx="me")
    assert result.isError and "unknown argument `ctx`" in text_of(result)
    assert fake.calls == []


def test_unknown_kind_is_refused_with_the_kinds(host: Host, fake: FakeCore) -> None:
    result = one(host, "search", q="x", t="nothing")
    assert result.isError and "nothing installed here finds the kind" in text_of(result)
    assert "memory" in text_of(result)


def test_search_of_a_kind_without_a_search_names_its_calls(
    host: Host, fake: FakeCore
) -> None:
    """calc is installed and has no search. The registry's refusal lists the
    kinds that have one, which reads as "calc does not exist"; the host names
    calc's own calls instead."""
    result = one(host, "search", q="evaluate an expression", t="calc")
    text = text_of(result)
    assert result.isError and "calc has no search of its own" in text
    assert 'get {"path": "calc/?"} lists its calls' in text
    assert "it is read with calc/eval" in text
    assert "nothing installed here" not in text
    assert fake.calls == []
    assert not one(host, "get", path="calc/?").isError


def test_resume_offset_is_the_one_key_of_args(host: Host, fake: FakeCore) -> None:
    ok, other, bad = ask(
        host,
        ("search", {"q": "x", "sort": "recency", "args": {"offset": 20}}),
        (
            "search",
            {"q": "x", "t": "memory", "sort": "recency", "args": {"offset": 20}},
        ),
        ("search", {"q": "x", "args": {"sort": "recency"}}),
    )
    assert not ok.isError and not other.isError
    assert fake.calls[0][1]["args"] == {"offset": 20}
    assert fake.calls[1][1] == {
        "kind": "memory",
        "q": "x",
        "sort": "recency",
        "args": {"offset": 20},
    }
    assert bad.isError and '"args" is not an argument of search' in text_of(bad)
    assert len(fake.calls) == 2


# ------------------------------------------------------------------ batches


def test_batch_of_reads_runs_each_on_its_own(host: Host, fake: FakeCore) -> None:
    result = one(
        host,
        "get",
        calls=[
            {"path": "memory/get", "id": "me1"},
            {"path": "nothing/get", "id": "x"},
            {"path": "paper/get", "id": "pa2"},
        ],
    )
    text = text_of(result)
    assert "3 calls, each on its own: 2 ok, 1 failed (2)" in text
    assert fake.verbs == ["get", "get"]
    assert not result.isError


def test_batch_of_writes_is_checked_whole_first(host: Host, fake: FakeCore) -> None:
    result = one(
        host,
        "create",
        calls=[
            {"path": "memory/put", "title": "a"},
            {"path": "memory/put", "titel": "b"},
            {"path": "memory/tag", "id": "me1", "add": ["x"]},
        ],
    )
    text = text_of(result)
    assert fake.calls == []
    assert "unknown argument `titel`" in text
    assert text.count("[error:NotRun]") == 2
    assert result.isError  # every item failed: none was run


def test_batch_of_valid_writes_runs_all(host: Host, fake: FakeCore) -> None:
    result = one(
        host,
        "create",
        calls=[
            {"path": "memory/put", "title": "a"},
            {"path": "memory/edit", "id": "me1", "find": "a", "text": "b"},
        ],
    )
    assert not result.isError and fake.verbs == ["put", "edit"]


def test_runtime_failure_does_not_cancel_an_independent_write(
    host: Host, fake: FakeCore
) -> None:
    def reply(verb: str, kwargs: dict[str, Any]) -> str:
        if kwargs.get("title") == "first":
            return "[error:Conflict] duplicate title"
        return "saved"

    fake.reply = reply
    result = one(
        host,
        "create",
        calls=[
            {"path": "memory/put", "title": "first"},
            {"path": "memory/put", "title": "second"},
        ],
    )
    assert fake.verbs == ["put", "put"]
    assert "1 ok, 1 failed (1)" in text_of(result)
    assert "saved" in text_of(result)
    assert not result.isError


def test_batch_is_an_error_only_when_every_item_failed(
    host: Host, fake: FakeCore
) -> None:
    def reply(verb: str, kwargs: dict[str, Any]) -> Any:
        if kwargs.get("id") == "me9":
            body = "[error:NotFound] no such thing\n  next: look"
            return CallToolResult(
                content=[TextContent(type="text", text=body)], isError=True
            )
        return f"{verb} ok"

    fake.reply = reply
    some, every = ask(
        host,
        (
            "get",
            {
                "calls": [
                    {"path": "memory/get", "id": "me1"},
                    {"path": "memory/get", "id": "me9"},
                ]
            },
        ),
        (
            "get",
            {
                "calls": [
                    {"path": "memory/get", "id": "me9"},
                    {"path": "memory/get", "id": "me9"},
                ]
            },
        ),
    )
    assert not some.isError
    assert "1 ok, 1 failed (2)" in text_of(some)
    assert every.isError
    assert "0 ok, 2 failed" in text_of(every)


def test_batch_keeps_every_image_in_call_order(host: Host, fake: FakeCore) -> None:
    other = ImageContent(type="image", mimeType="image/png", data="Yg==")

    def reply(verb: str, kwargs: dict[str, Any]) -> Any:
        image = IMAGE if kwargs["id"] == "me1" else other
        return CallToolResult(
            content=[TextContent(type="text", text=f"shot {kwargs['id']}"), image]
        )

    fake.reply = reply
    result = one(
        host,
        "get",
        calls=[
            {"path": "memory/get", "id": "me1"},
            {"path": "memory/get", "id": "me2"},
        ],
    )
    images = [c for c in result.content if isinstance(c, ImageContent)]
    assert [i.data for i in images] == ["YQ==", "Yg=="]
    assert isinstance(result.content[0], TextContent)
    assert result.content[-1] is not None and result.content[-1].type == "image"


def test_batch_answer_budget_omits_later_answers(
    fake: FakeCore,
) -> None:
    fake.reply = lambda verb, kwargs: "x" * 400
    small = stub_host(batch_bytes=500)
    reads = text_of(
        one(
            small,
            "get",
            calls=[{"path": "memory/get", "id": f"me{n}"} for n in (1, 2, 3)],
        )
    )
    assert reads.count("x" * 400) == 1
    assert reads.count(texts.OMITTED_READ) == 2
    writes = text_of(
        one(small, "create", calls=[{"path": "memory/put", "title": "a"}] * 2)
    )
    assert texts.OMITTED_WRITE in writes
    assert fake.verbs.count("put") == 2  # the omitted call did run


def test_batch_repairs_are_said(host: Host, fake: FakeCore) -> None:
    text = text_of(one(host, "get", calls='[{"path": "memory/get", "id": "me1",}]'))
    assert text.startswith("note: JSON sent as text was repaired")
    assert fake.verbs == ["get"]


def test_batch_that_cannot_be_read_is_one_refusal(host: Host) -> None:
    result = one(host, "get", calls=[], path="memory/get")
    assert result.isError and '"calls" stands alone' in text_of(result)


# --------------------------------------------------------- isError and images


def test_core_refusal_marks_the_answer_as_an_error(host: Host, fake: FakeCore) -> None:
    body = "[error:NotFound] no such ref\n  next: search"
    fake.reply = lambda verb, kwargs: CallToolResult(
        content=[TextContent(type="text", text=body)], isError=True
    )
    result = one(host, "get", path="memory/get", id="me404")
    assert result.isError and text_of(result) == body


def test_images_come_with_the_text(host: Host, fake: FakeCore) -> None:
    fake.reply = lambda verb, kwargs: CallToolResult(
        content=[TextContent(type="text", text="a figure"), IMAGE]
    )
    result = one(host, "get", path="memory/get", id="me1")
    assert not result.isError
    assert text_of(result) == "a figure"
    assert [c.data for c in result.content if isinstance(c, ImageContent)] == ["YQ=="]


def test_plain_answer_is_plain_text(host: Host, fake: FakeCore) -> None:
    result = one(host, "get", path="memory/get", id="me1")
    assert not result.isError
    assert [c.type for c in result.content] == ["text"]


# ---------------------------------------------------------- old form, bare ids


def test_old_form_get_is_refused_with_the_new_call(host: Host, fake: FakeCore) -> None:
    result = one(host, "get", kind="memory", id="me1", view="x")
    assert result.isError
    assert error_call(result) == (
        "get",
        {"path": "memory/get", "id": "me1", "view": "x"},
    )
    assert fake.calls == []


@pytest.mark.parametrize(
    ("tool", "old", "path", "extra"),
    [
        ("destroy", {"kind": "gripe", "id": "gr5"}, "gripe/delete", {"id": "gr5"}),
        (
            "create",
            {"kind": "memory", "text": "n", "title": "t"},
            "memory/put",
            {"text": "n", "title": "t"},
        ),
        (
            "create",
            {"kind": "memory", "id": "me1", "find": "a", "text": "b"},
            "memory/edit",
            {"id": "me1", "find": "a", "text": "b"},
        ),
        (
            "create",
            {"kind": "memory", "id": "me1", "add": ["x"]},
            "memory/tag",
            {"id": "me1", "add": ["x"]},
        ),
        (
            "create",
            {"kind": "memory", "id": "me1", "target": "pa2"},
            "memory/link",
            {"id": "me1", "target": "pa2"},
        ),
    ],
)
def test_old_form_writes_name_their_path(
    host: Host, fake: FakeCore, tool: str, old: dict, path: str, extra: dict
) -> None:
    result = one(host, tool, **old)
    assert result.isError
    assert error_call(result) == (tool, {"path": path, **extra})
    assert fake.calls == []


def test_old_form_search_names_t(host: Host, fake: FakeCore) -> None:
    kind, star, listed, both = ask(
        host,
        ("search", {"kind": "paper", "q": "x"}),
        ("search", {"kind": "*", "q": "x"}),
        ("search", {"kind": "paper,patent", "q": "x"}),
        ("search", {"kind": "paper", "t": "memory", "q": "x"}),
    )
    assert error_call(kind) == ("search", {"t": "paper", "q": "x"})
    assert error_call(star) == ("search", {"q": "x"})
    assert error_call(listed) == ("search", {"t": "paper,patent", "q": "x"})
    assert both.isError and "`t` already names the kind" in text_of(both)
    assert fake.calls == []


def test_a_verb_as_the_path_is_refused_with_the_call(host: Host) -> None:
    result = one(host, "get", path="get", kind="memory", id="me1")
    assert error_call(result) == ("get", {"path": "memory/get", "id": "me1"})
    result = one(host, "create", path="put", kind="memory", title="t")
    assert error_call(result) == ("create", {"path": "memory/put", "title": "t"})


def test_bare_handle_names_the_path_from_its_prefix(host: Host, fake: FakeCore) -> None:
    single, listed, mixed, path = ask(
        host,
        ("get", {"id": "pa12", "extent": "kwd"}),
        ("get", {"id": ["me1", "me2"]}),
        ("get", {"id": ["me1", "pa2", "me3"]}),
        ("get", {"path": "pa12"}),
    )
    assert "the handle pa12 is a paper" in text_of(single)
    assert error_call(single) == (
        "get",
        {"path": "paper/get", "id": "pa12", "extent": "kwd"},
    )
    assert error_call(listed) == ("get", {"path": "memory/get", "id": ["me1", "me2"]})
    tool, calls = error_call(mixed)
    assert tool == "get"
    assert calls == {
        "calls": [
            {"path": "memory/get", "id": ["me1", "me3"]},
            {"path": "paper/get", "id": ["pa2"]},
        ]
    }
    assert error_call(path) == ("get", {"path": "paper/get", "id": "pa12"})
    assert fake.calls == []


def test_a_kind_alone_as_path_gets_the_full_path(host: Host) -> None:
    result = one(host, "get", path="memory", id="me1")
    assert "a path is \"<kind>/<action>\", not 'memory'" in text_of(result)
    assert error_call(result) == ("get", {"path": "memory/get", "id": "me1"})
    result = one(host, "create", path="memory", text="n")
    assert error_call(result) == ("create", {"path": "memory/put", "text": "n"})
    assert '"<kind>/edit"' in text_of(result)


def test_a_handle_code_for_a_kind_is_refused_with_the_name(
    host: Host, fake: FakeCore
) -> None:
    package, search = ask(
        host,
        ("get", {"path": "pa/get", "id": "pa12"}),
        ("search", {"q": "x", "t": "pa"}),
    )
    assert '"pa" is the handle code of paper' in text_of(package)
    assert error_call(package) == ("get", {"path": "paper/get", "id": "pa12"})
    assert error_call(search) == ("search", {"t": "paper", "q": "x"})
    assert fake.calls == []


def test_no_path_and_nothing_to_guess_is_the_librarys_refusal(host: Host) -> None:
    result = one(host, "get", q="x")
    assert result.isError and 'a call needs a "path"' in text_of(result)


def test_every_refusal_is_an_error_with_a_next_line(host: Host) -> None:
    for tool, args in [
        ("get", {"kind": "memory", "id": "me1"}),
        ("get", {"id": "pa1"}),
        ("get", {"path": "nothing/get"}),
        ("get", {"path": "memory/nothing"}),
        ("get", {"path": "memory/get/x"}),
        ("search", {"path": "memory/get", "q": "x"}),
    ]:
        result = one(host, tool, **args)
        assert result.isError, args
        text = text_of(result)
        assert text.startswith("[error:"), text
        assert "\nhint:" not in text, text


def test_infer_create_verb() -> None:
    assert infer_create_verb({"title": "t"}) == "put"
    assert infer_create_verb({"id": "me1", "remove": ["a"]}) == "tag"
    assert infer_create_verb({"id": "me1", "target": "pa1"}) == "link"
    assert infer_create_verb({"id": "me1", "mode": "append", "text": "x"}) == "edit"
    assert infer_create_verb({"id": "me1", "where": "after", "text": "x"}) == "edit"


# ----------------------------------------------------- one dialect for errors


def test_library_static_and_precis_errors_read_alike(
    host: Host, fake: FakeCore
) -> None:
    fake.reply = lambda verb, kwargs: CallToolResult(
        content=[
            TextContent(
                type="text",
                text='[error:BadInput] precis says\n  next: get {"path": "?"}',
            )
        ],
        isError=True,
    )
    library = text_of(one(host, "get", path="memory/get", idd=1))
    static = text_of(one(host, "get", path="plain/echo"))
    precis = text_of(one(host, "get", path="memory/get", id="me1"))
    for text in (library, static, precis):
        lines = text.split("\n")
        assert lines[0].startswith("[error:BadInput] ")
        assert lines[1].startswith("  next: ")
        assert "hint:" not in text
    assert static == (
        '[error:BadInput] echo needs `q`\n  next: get {"path": "plain/echo", "q": "hi"}'
    )


def test_render_error_without_a_hint_is_one_line() -> None:
    from mcp_dispatch import DispatchError

    assert render_error(DispatchError("NotFound", "gone")) == "[error:NotFound] gone"


# ---------------------------------------------------- an action that skips core


def test_action_that_never_reaches_core_answers_as_text(
    host: Host, fake: FakeCore
) -> None:
    result = one(host, "get", path="plain/echo", q="hi")
    assert not result.isError and text_of(result) == "echo hi"
    assert fake.calls == []
    assert Plain.__name__ == "Plain"


@pytest.mark.skipif(
    sys.platform == "darwin", reason="the calc worker's address-space cap is Linux-only"
)
def test_calc_runs_through_the_guard(host: Host, fake: FakeCore) -> None:
    ok, bad = ask(
        host,
        ("get", {"path": "calc/eval", "q": "2+3*4"}),
        ("get", {"path": "calc/eval", "q": "   "}),
    )
    assert not ok.isError and "14" in text_of(ok)
    assert bad.isError and "calc needs an expression" in text_of(bad)
    assert "\n  next: " in text_of(bad) and "hint:" not in text_of(bad)
    assert fake.calls == []


# ------------------------------------------------------------- real core


def test_real_core_answers_through_the_host() -> None:
    """The stateless ``handle`` kind: no fake, a real FastMCP context."""
    from mcp_dispatch import GET, Plugin, action

    class Handle(Plugin):
        """Spoken handles."""

        @action(GET)
        def get(self, call: Any, *, id: str | None = None) -> str:
            """Say a handle.

            Args:
                id: The number.
            """
            return call.verb("get", "handle", id=id)

    real = Host(build_dispatch({"handle": Handle}))
    result = one(real, "get", path="handle/get", id="674030")
    assert not result.isError
    assert "674030 = gentle beacon" in text_of(result)


# ----------------------------------------------------------------- labels


@pytest.mark.parametrize(
    ("tool", "item", "expected"),
    [
        ("get", {"path": "memory/get", "view": "x"}, ("get", "memory", "x")),
        ("create", {"path": "memory/edit"}, ("edit", "memory", None)),
        ("create", {"path": "memory/put"}, ("put", "memory", None)),
        ("destroy", {"path": "gripe/delete"}, ("delete", "gripe", None)),
        ("get", {"path": "calc/eval"}, ("get", "calc", None)),
        ("create", {"path": "plain/echo"}, ("put", "plain", None)),
        ("get", {"path": "memory/?"}, ("get", "memory", None)),
        ("get", {"path": "?"}, ("get", None, None)),
        ("search", {"q": "x", "t": "paper"}, ("search", "paper", None)),
        ("search", {"q": "x"}, ("search", None, None)),
        ("get", {"path": 3}, ("get", None, None)),
        ("get", {}, ("get", None, None)),
    ],
)
def test_legacy_label(tool: str, item: dict, expected: tuple) -> None:
    assert legacy_label(tool, item) == expected


def test_describe_a_batch(host: Host) -> None:
    get = {"path": "memory/get"}
    assert host.describe("get", {"calls": [get, get]}) == ("get", "memory", None)
    assert host.describe("get", {"calls": [get, {"path": "paper/get"}]}) == (
        "get",
        None,
        None,
    )
    assert host.describe(
        "create", {"calls": [{"path": "memory/put"}, {"path": "memory/edit"}]}
    ) == ("batch", "memory", None)
    assert host.describe("get", {"calls": "not json"}) == ("get", None, None)


def test_the_offload_wrapper_sees_the_request_in_todays_words(
    monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    from precis import calllat

    seen: list[tuple[str, Any, Any]] = []
    monkeypatch.setattr(
        calllat, "record", lambda verb, kind, view, **_: seen.append((verb, kind, view))
    )
    ask(
        stub_host(),
        ("get", {"path": "memory/get", "id": "me1", "view": "x"}),
        ("search", {"q": "x", "t": "paper"}),
    )
    assert seen[0][1:] == ("memory", "x")
    assert seen[1][1] == "paper"


def test_serialised_arguments_are_json(host: Host) -> None:
    # the refusal's call is the call: it parses and resolves
    result = one(host, "get", kind="memory", id="me1")
    tool, args = error_call(result)
    found = host.registry.resolve(tool, args)
    assert isinstance(found, Bound)
    assert found.action.path == "memory/get"
    assert json.dumps(args)


def test_ids_of_several_kinds_are_answered_with_one_call_per_kind() -> None:
    refusal = host_module._handle_refusal(
        "get", "get", ["me1", "gr2", "me3"], {"view": "body"}
    )
    assert refusal is not None
    assert refusal.message == 'a call needs a "path", and the ids are of several kinds'
    assert refusal.hint == (
        'get {"calls": [{"path": "memory/get", "view": "body", "id": ["me1", "me3"]}, '
        '{"path": "gripe/get", "view": "body", "id": ["gr2"]}]}'
    )


def test_a_nan_argument_does_not_lose_the_several_kinds_refusal() -> None:
    """The hint is built from the client's own arguments; one the call form
    cannot carry (NaN is not JSON) must not turn the refusal into a crash."""
    refusal = host_module._handle_refusal(
        "get", "get", ["me1", "gr2"], {"x": float("nan")}
    )
    assert refusal is not None
    assert refusal.message == 'a call needs a "path", and the ids are of several kinds'
