"""The private-kind registry generalises the learning-only private route.

A second registered private kind gets learning's privacy boundary — the
classifier, the credential allowlists, the audit redaction and the private
dispatch — from one registry entry, with no per-kind literals in the gates.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest

from precis import private_kinds
from precis.config import PrecisConfig
from precis.dispatch import Hub
from precis.errors import Denied
from precis.learning_privacy import is_learning_call
from precis.oauth.store import OAuthIdentity
from precis.private_kinds import PrivateKind, private_kind_of
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.tools.core import _log_tool_call, _personal_call_allowed
from precis.user_context import user_scope


class _JournalHandler(Handler):
    """A stub private kind; only its KindSpec reaches the privacy gates."""

    spec: ClassVar[KindSpec] = KindSpec(
        kind="journal",
        title="Private journal",
        description="Owner-scoped journal entries.",
        supports_get=True,
        supports_put=True,
        is_numeric=False,
        id_required=False,
        supports_chunk_selectors=False,
        placement="system",
        modes=(),
        edit_modes=("replace",),
    )
    ARGS: ClassVar[dict[str, ArgsSpec]] = {"get": ArgsSpec({"days"})}

    def get(
        self,
        *,
        id: str | int | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        return Response(body="private journal body")


_JOURNAL = PrivateKind(
    kind="journal",
    help_skill="precis-journal-help",
    oauth_scope="journal",
    handler=f"{_JournalHandler.__module__}:{_JournalHandler.__qualname__}",
    next_hint='get {"path": "journal/get", "id": "/recent"}',
)


@pytest.fixture
def journal_kind(monkeypatch: pytest.MonkeyPatch) -> PrivateKind:
    monkeypatch.setitem(private_kinds.PRIVATE_KINDS, "journal", _JOURNAL)
    return _JOURNAL


def _runtime(monkeypatch: pytest.MonkeyPatch) -> PrecisRuntime:
    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub())
    monkeypatch.setattr("precis.user_context.require_user", lambda _store: 7)
    return runtime


def _oauth(scopes: tuple[str, ...]) -> OAuthIdentity:
    return OAuthIdentity(
        user_id=7,
        grant_id=3,
        access_token_id=9,
        client_id="test-client",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def test_registered_kind_classifies_in_all_spellings(
    journal_kind: PrivateKind,
) -> None:
    """me663455: private_kind_of must recognize a second registered kind in the
    explicit, combined-kind and canonical-prefix spellings so its payloads take
    the private route exactly as learning's do."""
    for payload in (
        {"kind": "journal"},
        {"kind": "paper,journal"},
        {"kind": " JOURNAL "},
        {"id": "journal:jo1"},
        {"id": ["journal:jo1"]},
    ):
        assert private_kind_of(payload) == "journal"


def test_public_kinds_stay_unclassified(journal_kind: PrivateKind) -> None:
    """me663455: registry membership must not widen classification — paper,
    memory and kindless payloads still return None and keep public dispatch."""
    assert private_kind_of({"kind": "paper", "id": "pa1"}) is None
    assert private_kind_of({"kind": "memory"}) is None
    assert private_kind_of({}) is None


def test_personal_token_reaches_registered_kind_and_help(
    journal_kind: PrivateKind,
) -> None:
    """me663455: a personal MCP token is allowed any registered private kind's
    calls and that kind's exact help-skill read, and refused every other
    kind — the boundary follows the registry, not a learning literal."""
    with user_scope(7, 11):
        assert _personal_call_allowed("get", {"kind": "journal"})
        assert _personal_call_allowed("put", {"id": "journal:jo1"})
        assert _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-journal-help"}
        )
        assert _personal_call_allowed("get", {"kind": "profile", "id": "me"})
        assert not _personal_call_allowed("get", {"kind": "paper", "id": "pa1"})
        assert not _personal_call_allowed("get", {"kind": "memory"})
        assert not _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-overview"}
        )


def test_oauth_scope_gates_registered_kind(journal_kind: PrivateKind) -> None:
    """me663455: an OAuth connection without mcp:full reaches a private kind
    only when that kind's own oauth_scope is granted — a learning-scoped grant
    must not open journal, and a journal grant must not open learning."""
    with user_scope(7, oauth=_oauth(("learning",))):
        assert not _personal_call_allowed("get", {"kind": "journal"})
        assert not _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-journal-help"}
        )
        assert _personal_call_allowed("get", {"kind": "learning"})
    with user_scope(7, oauth=_oauth(("journal",))):
        assert _personal_call_allowed("get", {"kind": "journal"})
        assert _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-journal-help"}
        )
        assert _personal_call_allowed("get", {"kind": "profile", "id": "me"})
        assert _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-oauth-help"}
        )
        assert not _personal_call_allowed("get", {"kind": "learning"})
        assert not _personal_call_allowed(
            "get", {"kind": "skill", "id": "precis-learning-help"}
        )
        assert not _personal_call_allowed("get", {"kind": "paper", "id": "pa1"})


def test_oauth_denied_text_names_registry_not_input(
    journal_kind: PrivateKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    """me663455: the personal-scope Denied is built from the registry and never
    echoes caller input, so a private payload's fields cannot leak through the
    refusal text."""
    from precis.tools.core import _require_personal_scope

    with user_scope(7, 11):
        with pytest.raises(Denied) as caught:
            _require_personal_scope("get", {"kind": "paper", "id": "SECRET"})
    assert "learning" in str(caught.value) and "journal" in str(caught.value)
    assert "SECRET" not in str(caught.value)
    assert "SECRET" not in (caught.value.next or "")


def test_audit_sample_redacts_registered_kind(
    journal_kind: PrivateKind, caplog: pytest.LogCaptureFixture
) -> None:
    """me663455: the shared audit line for a call to a registered private kind
    must contain only the kind name — ids, queries and free text stay out of
    the sample on either the success or error path."""
    with caplog.at_level(logging.INFO, logger="precis.tools.mcp_calls"):
        _log_tool_call(
            verb="get",
            payload={"kind": "journal", "id": "journal:jo1", "q": "private query"},
            duration_ms=1.0,
            error=False,
        )
    args = caplog.records[-1].args
    assert isinstance(args, tuple)
    assert args[-1] == {"kind": "journal"}


def test_registered_kind_dispatches_privately_never_shared_ledger(
    journal_kind: PrivateKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    """me663455: a registered private kind routes through dispatch_private and
    never the shared dispatch — no tool-call ledger row, no search-feedback
    fold — with the handler resolved under its own kind name."""
    runtime = _runtime(monkeypatch)
    record = Mock(side_effect=AssertionError("private content entered shared ledger"))
    monkeypatch.setattr(runtime, "_record_tool_call", record)
    public = Mock(side_effect=AssertionError("private kind reached public dispatch"))
    resolved = Mock(return_value=object())
    monkeypatch.setattr(runtime, "_dispatch_status", public)
    monkeypatch.setattr(runtime, "_resolve_handler", resolved)
    monkeypatch.setattr(runtime, "_validate_mode", lambda *_a: None)
    monkeypatch.setattr(
        runtime,
        "_invoke_handler",
        lambda *_a, **_k: Response(body="private route"),
    )
    body, error = runtime.dispatch_with_status(
        "get", {"kind": "journal", "id": "jo1"}, fold=True
    )
    assert not error and body == "private route"
    public.assert_not_called()
    record.assert_not_called()
    assert resolved.call_args.args[0] == "journal"


def test_registered_kind_refusals_carry_its_hint(
    journal_kind: PrivateKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    """me663455: private-route refusals name the registered kind and its own
    next hint, never a leftover learning literal."""
    runtime = _runtime(monkeypatch)
    owner = Mock(return_value=7)
    resolve = Mock(side_effect=AssertionError("handler reached for unsupported verb"))
    monkeypatch.setattr("precis.user_context.require_user", owner)
    monkeypatch.setattr(runtime, "_resolve_handler", resolve)
    body, error = runtime.dispatch_with_status(
        "search", {"kind": "journal", "q": "private"}
    )
    assert error and "[error:Unsupported]" in body
    assert "journal does not support search" in body
    assert _JOURNAL.next_hint in body and "learning" not in body
    owner.assert_not_called()
    resolve.assert_not_called()


def _hub_of(**searches: str) -> Hub:
    """A hub of stub kinds: ``merged`` kinds a kind list accepts, ``solo`` kinds
    searched only on their own, ``none`` kinds without a search."""
    hub = Hub()
    for kind, search in searches.items():
        spec = KindSpec(
            kind=kind,
            title=kind,
            description=kind,
            supports_get=True,
            supports_search=search != "none",
            supports_search_hits=search == "merged",
        )
        hub.register_ability(kind, "get", None, lambda **_kw: Response(body=""))
        hub.register_handler(kind, SimpleNamespace(spec=spec))
    return hub


@pytest.mark.parametrize(
    ("kinds", "call", "note"),
    [
        (
            "todo, journal ,checklist",
            'search {"t": "todo", "q": "<the same words>"}',
            "# without journal; search checklist separately, one kind per call",
        ),
        (
            "todo,journal,memory,todo",
            'search {"t": "todo,memory", "q": "<the same words>"}',
            "# without journal\n",
        ),
        (
            "journal,checklist,tag,nosuch,calc",
            'search {"t": "checklist", "q": "<the same words>"}',
            "# without journal; search tag separately, one kind per call",
        ),
    ],
)
def test_anonymous_kind_list_names_the_private_kind_and_the_way_out(
    journal_kind: PrivateKind, kinds: str, call: str, note: str
) -> None:
    """A kind list with a private kind, sent without an identity: the refusal
    names the kind and gives a search for the rest that a kind list accepts.
    A kind searched only on its own is named beside the call, not put in it
    (T6 trial r3: the retry ``todo,checklist`` was refused in turn). It echoes
    none of the caller's words."""
    hub = _hub_of(
        todo="merged", memory="merged", checklist="solo", tag="solo", calc="none"
    )
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, is_error = runtime.dispatch_with_status(
        "search", {"kind": kinds, "q": "open tasks"}
    )
    assert is_error and "[error:Denied]" in body
    assert "journal is personal data and requires an authenticated user" in body
    assert "nothing was searched" in body
    assert f"{call}  {note}" in body + "\n"
    assert "open tasks" not in body
    assert "nosuch" not in body and "calc" not in body


def test_anonymous_kind_list_with_nothing_else_to_search(
    journal_kind: PrivateKind,
) -> None:
    runtime = PrecisRuntime(config=PrecisConfig(), hub=_hub_of(calc="none"))
    body, is_error = runtime.dispatch_with_status(
        "search", {"kind": "journal,calc,nosuch", "q": "open tasks"}
    )
    assert is_error and "[error:Denied]" in body
    assert "leave out journal: none of the other kinds named has a search" in body
    assert "search {" not in body


@pytest.mark.db
def test_anonymous_kind_list_retry_is_accepted(
    runtime_with_store: PrecisRuntime,
) -> None:
    """On the real kinds: the call the refusal advertises is itself accepted."""
    from tests.hintcheck import extract_hints, parse_hint

    body, is_error = runtime_with_store.dispatch_with_status(
        "search", {"kind": "todo,gtd,checklist", "q": "open tasks"}
    )
    assert is_error and "gtd is personal data" in body, body
    (hint,) = extract_hints(body, whole_body=True)
    verb, kwargs = parse_hint(hint)
    assert (verb, kwargs["kind"]) == ("search", "todo")
    retried, is_error = runtime_with_store.dispatch_with_status(
        verb, {**kwargs, "q": "open tasks"}
    )
    assert not is_error, retried
    assert "search checklist separately" in body
    alone, is_error = runtime_with_store.dispatch_with_status(
        "search", {"kind": "checklist", "q": "open tasks"}
    )
    assert not is_error, alone


def test_anonymous_single_private_kind_keeps_the_plain_refusal(
    journal_kind: PrivateKind,
) -> None:
    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub())
    alone, is_error = runtime.dispatch_with_status(
        "get", {"kind": "journal", "id": "/recent"}
    )
    assert is_error and "personal data requires an authenticated user" in alone
    assert "without journal" not in alone


def test_learning_and_gtd_are_the_registered_private_kinds() -> None:
    """me663455: the registry holds exactly learning and gtd today, and
    is_learning_call must agree with private_kind_of on
    every spelling tests/test_learning_dispatch.py exercises."""
    assert set(private_kinds.PRIVATE_KINDS) == {"learning", "gtd"}
    gtd = private_kinds.PRIVATE_KINDS["gtd"]
    assert gtd.handler == "precis.handlers.gtd:GtdHandler"
    assert (gtd.help_skill, gtd.oauth_scope) == ("precis-gtd-help", "gtd")
    entry = private_kinds.PRIVATE_KINDS["learning"]
    assert entry.help_skill == "precis-learning-help"
    assert entry.oauth_scope == "learning"
    assert entry.handler == "precis.handlers.learning:LearningHandler"
    for payload in (
        {"kind": "learning"},
        {"kind": "paper,learning"},
        {"kind": " LEARNING "},
        {"id": "learning:/activity"},
        {"id": ["learning:le1"]},
        {"kind": "paper", "id": "pa1"},
        {"kind": "memory"},
        {},
    ):
        assert is_learning_call(payload) == (private_kind_of(payload) == "learning")


def _stub_runtime(monkeypatch: pytest.MonkeyPatch, body: str) -> PrecisRuntime:
    runtime = _runtime(monkeypatch)
    monkeypatch.setattr(runtime, "_resolve_handler", lambda *_a, **_k: object())
    monkeypatch.setattr(runtime, "_validate_mode", lambda *_a: None)
    monkeypatch.setattr(
        runtime, "_invoke_handler", lambda *_a, **_k: Response(body=body)
    )
    return runtime


def test_private_response_bound_is_the_kinds_own(
    journal_kind: PrivateKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    """me663455: _bounded caps a private response at the kind's own
    max_body_bytes — a kind declaring a larger bound returns whole a body
    the 3500 default would refuse."""
    monkeypatch.setitem(
        private_kinds.PRIVATE_KINDS,
        "journal",
        replace(_JOURNAL, max_body_bytes=16000),
    )
    runtime = _stub_runtime(monkeypatch, "x" * 5000)
    body, error = runtime.dispatch_with_status("get", {"kind": "journal"})
    assert not error and body == "x" * 5000


def test_private_response_bound_defaults_to_3500(
    journal_kind: PrivateKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    """me663455: a kind declaring no max_body_bytes keeps the 3500-byte
    default — journal declares none and a body over it is refused."""
    assert _JOURNAL.max_body_bytes == 3500
    runtime = _stub_runtime(monkeypatch, "x" * 3600)
    body, error = runtime.dispatch_with_status("get", {"kind": "journal"})
    assert error and "[error:BadInput]" in body
    assert "too large" in body and "x" * 3600 not in body


def test_learning_private_bound_is_3500() -> None:
    """me663455: learning declares no bound and keeps the 3500 default —
    its oversized-response refusal stays exactly as before."""
    assert private_kinds.PRIVATE_KINDS["learning"].max_body_bytes == 3500
