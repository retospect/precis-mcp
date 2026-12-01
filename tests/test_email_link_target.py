"""Lazy ``email:`` link anchors mint owner-private refs (gr702976)."""

from __future__ import annotations

import pytest

from precis.errors import BadInput, NotFound
from precis.store import Store, Tag
from precis.store.revision_context import revision_context
from precis.user_context import user_scope
from precis.users import hash_password
from precis.utils.link_target import (
    mint_lazy_link_target,
    parse_link_target,
    pending_lazy_link_target,
)

pytestmark = pytest.mark.db

ADDR = "alice@x.test"
SLUG = f"{ADDR}:INBOX/1717/42"
TARGET = f"email:{SLUG}"


def _owner(store: Store):
    return store.create_web_user(
        login="alice", abbrev="alice", password=hash_password("pw")
    )


def _seed(store: Store, owner_id: int, *, uidvalidity: int | None = 1717) -> None:
    store.upsert_email_account(
        ADDR,
        secret_name=f"user/{owner_id}/email/{ADDR}",
        config={"imap": {"host": "mail.x.test"}},
        owner_id=owner_id,
    )
    if uidvalidity is not None:
        store.set_email_account_highwater(ADDR, last_uid=100, uidvalidity=uidvalidity)


def test_mint_creates_owner_private_anchor(store: Store) -> None:
    alice = _owner(store)
    _seed(store, alice.id)
    with user_scope(alice.id), revision_context(actor="user:alice"):
        mint_lazy_link_target(TARGET, store=store)
        ref = store.get_ref(kind="email", id=SLUG)
    assert ref is not None
    assert ref.owner_login == "alice"
    assert Tag.open("user_secret:alice") in store.tags_for(ref.id)
    assert ref.meta["account"] == ADDR and ref.meta["uid"] == 42


def test_mint_is_idempotent(store: Store) -> None:
    alice = _owner(store)
    _seed(store, alice.id)
    with user_scope(alice.id):
        first = store.ensure_email_ref(
            account=ADDR,
            folder="INBOX",
            uidvalidity=1717,
            uid=42,
            owner_login="alice",
            owner_abbrev="alice",
        )
        mint_lazy_link_target(TARGET, store=store)
    assert store.email_ref_id(SLUG) == first


def test_pending_probe_reports_then_clears(store: Store) -> None:
    alice = _owner(store)
    _seed(store, alice.id)
    with user_scope(alice.id):
        probe = pending_lazy_link_target(TARGET, store=store)
        assert probe is not None and probe.pending and probe.kind == "email"
        assert store.email_ref_id(SLUG) is None
        mint_lazy_link_target(TARGET, store=store)
        assert pending_lazy_link_target(TARGET, store=store) is None


def test_stranger_cannot_mint_or_resolve(store: Store) -> None:
    alice = _owner(store)
    bob = store.create_web_user(login="bob", abbrev="bob", password=hash_password("pw"))
    _seed(store, alice.id)
    with user_scope(alice.id), revision_context(actor="user:alice"):
        mint_lazy_link_target(TARGET, store=store)
        assert parse_link_target(TARGET, store=store).kind == "email"
    with user_scope(bob.id), revision_context(actor="user:bob"):
        with pytest.raises(NotFound):
            parse_link_target(TARGET, store=store)
        with pytest.raises(NotFound):
            mint_lazy_link_target(TARGET, store=store)


def test_unowned_account_mints_nothing(store: Store) -> None:
    alice = _owner(store)
    store.upsert_email_account(
        "legacy@x.test",
        secret_name="legacy",
        config={},
    )
    with user_scope(alice.id):
        with pytest.raises(NotFound):
            mint_lazy_link_target("email:legacy@x.test:INBOX/1/1", store=store)


def test_anonymous_cannot_mint(store: Store) -> None:
    alice = _owner(store)
    _seed(store, alice.id)
    with pytest.raises(NotFound):
        mint_lazy_link_target(TARGET, store=store)


def test_malformed_target_refuses(store: Store) -> None:
    alice = _owner(store)
    _seed(store, alice.id)
    with user_scope(alice.id):
        for bad in (
            "email:alice@x.test:INBOX/notanint/42",
            "email:alice@x.test:INBOX/42",
            "email:alice@x.test",
            "email::INBOX/1717/42",
        ):
            with pytest.raises((BadInput, NotFound)):
                mint_lazy_link_target(bad, store=store)
