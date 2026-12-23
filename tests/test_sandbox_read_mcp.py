"""Verify the read scope at the dispatch boundary."""

from typing import Any

import pytest

from precis.runtime import read_scope as read_mcp


def _dispatch_refusal(tool: str, arguments: dict[str, Any]) -> str | None:
    """``kind_refusal`` for a call in the dispatch form, judged on the legacy
    twin the way ``server._kind_gated_dispatch`` does: the verb and kind come
    from ``route_call`` (the path kind for ``get``, ``t`` for ``search``)."""
    from precis.mcpd import wire

    routed = wire.route_call(tool, arguments)
    assert not isinstance(routed, wire.Refusal), routed
    verb, kind, _flat = routed
    return read_mcp.kind_refusal(verb, kind)


def _package_names() -> frozenset[str]:
    from precis.mcpd.host import build_dispatch

    return frozenset(build_dispatch().registry.names())


class TestKindRefusalOfADispatchCall:
    def test_every_allowlisted_kind_is_served_in_both_forms(self) -> None:
        for kind in read_mcp.READ_KIND_ALLOWLIST:
            assert read_mcp.kind_refusal("get", kind) is None
            assert _dispatch_refusal("get", {"path": f"{kind}/get", "id": "x"}) is None
            assert _dispatch_refusal("search", {"t": kind, "q": "x"}) is None
            assert _dispatch_refusal("get", {"path": f"{kind}/?"}) is None

    def test_every_other_package_is_refused_in_both_forms(self) -> None:
        refused = _package_names() - read_mcp.READ_KIND_ALLOWLIST
        assert {"handle", "schema"} <= refused
        refused |= {"paper", "web", "perplexity-research", "email", "chem"}
        for kind in sorted(refused):
            old = read_mcp.kind_refusal("get", kind)
            assert old is not None and "not served by the sandbox" in old
            new = _dispatch_refusal("get", {"path": f"{kind}/get", "id": "x"})
            assert new is not None, kind
            assert _dispatch_refusal("search", {"t": kind, "q": "x"}) is not None

    def test_the_allowlist_names_only_packages_the_host_serves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A kind the allowlist lets through that no package carries would be
        dead text; a package is judged by its own name."""
        monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,seal")
        assert _package_names() >= read_mcp.READ_KIND_ALLOWLIST

    @pytest.mark.parametrize(
        "t", [None, "*", "all", "any", "ALL", ",", "memory,paper", "memory, *"]
    )
    def test_a_search_that_names_no_single_allowed_kind_is_refused(
        self, t: str | None
    ) -> None:
        arguments: dict[str, Any] = {"q": "x"} if t is None else {"t": t, "q": "x"}
        assert _dispatch_refusal("search", arguments) is not None

    def test_an_empty_t_is_not_a_call_at_all(self) -> None:
        from precis.mcpd import wire

        for t in ("", "  "):
            assert isinstance(
                wire.route_call("search", {"t": t, "q": "x"}), wire.Refusal
            )

    def test_a_comma_list_splits_as_the_old_form_does(self) -> None:
        for t in ("memory,skill", "memory, skill", " memory ,skill ", "memory,"):
            old = read_mcp.kind_refusal("search", t)
            new = _dispatch_refusal("search", {"t": t, "q": "x"})
            assert old is None and new is None, t
        for t in ("memory,paper", "paper,memory", "memory,skill,web"):
            assert read_mcp.kind_refusal("search", t) is not None
            assert _dispatch_refusal("search", {"t": t, "q": "x"}) is not None

    def test_the_bridge_list_is_judged_on_the_path_kind_and_on_t(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.acting_user import BRIDGE_READ_KINDS_ENV

        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, "paper,skill")
        # the bridge list replaces the sandbox allowlist, both ways
        assert _dispatch_refusal("get", {"path": "paper/get", "id": "x"}) is None
        assert _dispatch_refusal("search", {"t": "paper,skill", "q": "x"}) is None
        assert _dispatch_refusal("get", {"path": "paper/?"}) is None
        for refused in (
            ("get", {"path": "memory/get", "id": "x"}),
            ("get", {"path": "python/get", "id": "x"}),
            ("search", {"t": "paper,job", "q": "x"}),
            ("search", {"t": "*", "q": "x"}),
            ("search", {"q": "x"}),
            ("get", {"path": "?"}),
        ):
            assert _dispatch_refusal(*refused) is not None, refused
        # an empty list serves nothing
        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, "")
        assert _dispatch_refusal("get", {"path": "skill/get", "id": "x"}) is not None

    def test_the_kind_gate_does_not_judge_a_write_verb(self) -> None:
        """``kind_refusal`` is the kind gate only: it lets a verb that is not a
        read through. The serve removes the write tools and
        ``_kind_gated_dispatch`` refuses a non-read verb before this is asked
        (tests/test_mcpd_scope_matrix.py)."""
        for verb in ("put", "edit", "delete", "tag", "link"):
            assert read_mcp.kind_refusal(verb, "paper") is None
