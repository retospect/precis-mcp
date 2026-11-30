"""Per-user mailbox credentials (gr690227): owner column, vault scope, retire."""

from __future__ import annotations

import psycopg
import pytest

from precis import secrets as vault
from precis.mail.account import Account, default_secret_name
from precis.users import hash_password
from tests.conftest import _active_dsn, _provision_vault_key

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _vault_key(store) -> None:
    dsn = _active_dsn()
    with psycopg.connect(dsn, autocommit=True) as admin:
        try:
            admin.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        except psycopg.errors.InsufficientPrivilege:
            pytest.skip("pgcrypto not installed and not creatable")
    _provision_vault_key(dsn, "test-vault-key-0123456789")


def _user(store, login: str):
    return store.create_web_user(
        login=login, abbrev=login[:3], password=hash_password("pw")
    )


def _seed(store, address: str, owner, secret_name: str | None = None) -> None:
    store.upsert_email_account(
        address,
        secret_name=secret_name or default_secret_name(address, owner.id),
        config={"imap": {"host": "mail.x.test"}},
        owner_id=owner.id,
    )


def test_default_secret_name_is_in_the_owners_scope() -> None:
    assert default_secret_name("a@x.test", 7) == "user/7/email/a@x.test"


def test_add_rejects_foreign_secret_without_password_stdin(store) -> None:
    import argparse

    from precis.cli.email import _add, add_parser

    _user(store, "alice")
    bob = _user(store, "bob")
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(
        [
            "email",
            "add",
            "a@gmail.com",
            "--owner",
            "alice",
            "--secret-name",
            default_secret_name("b@gmail.com", bob.id),
        ]
    )
    with pytest.raises(SystemExit, match="--secret-name must start with"):
        _add(args, store)
    assert store.get_email_account("a@gmail.com") is None


def test_resolve_secret_reveals_only_the_owners(store) -> None:
    alice, bob = _user(store, "alice"), _user(store, "bob")
    _seed(store, "a@x.test", alice)
    vault.set_user_secret(
        default_secret_name("a@x.test", alice.id),
        "pw-alice-1234567890",
        user_id=alice.id,
        store=store,
    )
    row = store.get_email_account("a@x.test")
    assert row is not None
    assert Account.from_row(row).resolve_secret(store=store) == "pw-alice-1234567890"
    # A row claiming bob as owner but pointing at alice's secret reveals nothing.
    _seed(store, "b@x.test", bob, secret_name=default_secret_name("a@x.test", alice.id))
    row = store.get_email_account("b@x.test")
    assert row is not None
    with pytest.raises(vault.UserScopeError):
        Account.from_row(row).resolve_secret(store=store)


def test_unowned_row_resolves_nothing(store) -> None:
    store.upsert_email_account(
        "o@x.test",
        secret_name="email.o@x.test.password",
        config={"imap": {"host": "h"}},
    )
    row = store.get_email_account("o@x.test")
    assert row is not None
    with pytest.raises(PermissionError, match="no owner"):
        Account.from_row(row).resolve_secret(store=store)


def test_user_secret_helpers_refuse_a_foreign_scope(store) -> None:
    with pytest.raises(vault.UserScopeError):
        vault.set_user_secret("user/2/email/x", "v-1234567890", user_id=1, store=store)
    with pytest.raises(vault.UserScopeError):
        vault.reveal_user_secret("email.a@x.test.password", user_id=1, store=store)


def test_cannot_reown_another_users_account(store) -> None:
    alice, bob = _user(store, "alice"), _user(store, "bob")
    _seed(store, "a@x.test", alice)
    with pytest.raises(PermissionError):
        _seed(store, "a@x.test", bob)


def test_list_filters_by_owner(store) -> None:
    alice, bob = _user(store, "alice"), _user(store, "bob")
    _seed(store, "a@x.test", alice)
    _seed(store, "b@x.test", bob)
    assert [r.account for r in store.list_email_accounts(owner_id=alice.id)] == [
        "a@x.test"
    ]


def test_removing_a_user_disables_mailboxes_and_deletes_scope(store) -> None:
    alice, bob = _user(store, "alice"), _user(store, "bob")
    _seed(store, "a@x.test", alice)
    _seed(store, "b@x.test", bob)
    for u, a in ((alice, "a@x.test"), (bob, "b@x.test")):
        vault.set_user_secret(
            default_secret_name(a, u.id), "v-1234567890", user_id=u.id, store=store
        )
    assert store.delete_web_user("alice")
    assert vault.delete_user_scope(alice.id, store=store) == 1
    row = store.get_email_account("a@x.test")
    assert row is not None and row.enabled is False and row.owner_id is None
    other = store.get_email_account("b@x.test")
    assert other is not None and other.enabled is True
    names = {str(r["name"]) for r in vault.list_secrets(store=store)}
    assert default_secret_name("b@x.test", bob.id) in names
    assert default_secret_name("a@x.test", alice.id) not in names
