"""Interim: no new-layout kind takes a user_secret:<handle> tag (gr8888969).

The new layout does not enforce the tag yet (nothing hides a record for it),
so every kind stored through Content refuses to add it, on tag and on put,
until the fence lands (lane core-user-secret-fence). The guard fails for a
registered kind, or the job door, that does not carry the rule; the database
cases prove each kind's doors refuse it in every spelling and store nothing,
that the system writer is refused too, and that a refused gripe put logs none
of the caller's prose.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.content import gate, registry
from precis.content.handler import ConnectionSource, ContentHandler
from precis.content.user_secret import is_user_secret, refuse_user_secret
from precis.errors import BadInput
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.jobrun import seed_actor
from tests._issue_fixture import IssueFixture
from tests._issue_fixture import issue_registry as issue_registry

#: Spellings every door accepts as a tag name's shape: refused by the rule.
_SPELLINGS = (
    "user_secret:alice",
    "USER_SECRET:alice",
    "User_Secret:alice",
    "user-secret:alice",
)
#: Spellings only a record put keeps verbatim (tag and comment puts refuse
#: their shape first): refused before the put does anything.
_PADDED = (
    " user_secret:alice",
    "user_secret :alice",
    "user secret:alice",
    "\tuser_secret:alice",
    "user__secret:alice",
    "OPEN:user_secret:alice",
    "open: user-secret:alice",
    "user_secret:alice:extra",
)
_NOT_SECRET = (
    "user_secret",
    "secret:alice",
    "topic:user_secret",
    "my_user_secret:x",
    "user:alice",
    "user_pref:x",
    "OPEN:topic:x",
    "OPEN:user_secret",
)
_REFUSED = "not enforced on the new layout"


def _kinds() -> list[type[ContentHandler]]:
    classes = {registry.handler_class(kind) for kind in registry.entries()}
    return sorted(classes, key=lambda cls: cls.__qualname__)


# ── the guard ────────────────────────────────────────────────────────────────


def test_the_registry_is_whole() -> None:
    """A kind left out of the registry would also be left out of the guard."""
    assert not registry.broken()
    assert registry.entries()


@pytest.mark.parametrize("cls", _kinds(), ids=lambda cls: cls.__qualname__)
def test_every_registered_kind_carries_the_rule(cls: type[ContentHandler]) -> None:
    assert refuse_user_secret in cls.tag_rules, (
        f"{cls.__qualname__}.tag_rules does not carry "
        "precis.content.user_secret.refuse_user_secret: list it in the kind's "
        "tag_rules until the user_secret fence lands (gr8888969)"
    )


@pytest.mark.parametrize("system", [False, True], ids=["caller", "system"])
def test_the_job_door_carries_the_rule(system: bool) -> None:
    from precis.handlers.job import _JOB_DOOR

    assert refuse_user_secret in _JOB_DOOR.tag_rules
    for verb in ("put", "tag"):
        with pytest.raises(BadInput, match=_REFUSED):
            gate.check_write(
                gate.Principal(system=system),
                gate.Write(verb, add=["user_secret:alice"]),
                door=_JOB_DOOR,
                content=cast(Content, None),
            )


# ── the rule ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", [*_SPELLINGS, *_PADDED])
def test_every_spelling_is_a_user_secret_tag(name: str) -> None:
    assert is_user_secret(name)


@pytest.mark.parametrize("name", _NOT_SECRET)
def test_other_names_are_not(name: str) -> None:
    assert not is_user_secret(name)


def _write(verb: str, add: list[str]) -> gate.Write:
    return gate.Write(verb, add=add)


@pytest.mark.parametrize("verb", ["put", "tag", "edit"])
def test_the_rule_refuses_adding_and_says_why(verb: str) -> None:
    door = cast(ContentHandler, SimpleNamespace(type="memory"))
    names = ["topic:x", *_SPELLINGS, *_PADDED]
    with pytest.raises(BadInput) as refused:
        refuse_user_secret(
            gate.Principal(), cast(Content, None), _write(verb, names), door
        )
    message = str(refused.value)
    assert "user_secret tag is not enforced on the new layout yet" in message
    for name in [*_SPELLINGS, *_PADDED]:
        assert repr(name) in message
    assert "topic:x" not in message


def test_the_rule_lets_a_removal_and_other_tags_pass() -> None:
    door = cast(ContentHandler, SimpleNamespace(type="memory"))
    write = gate.Write("tag", add=["topic:x", *_NOT_SECRET], remove=["user_secret:a"])
    refuse_user_secret(gate.Principal(), cast(Content, None), write, door)


def test_check_write_refuses_the_owner_like_anyone_else() -> None:
    door = cast(
        ContentHandler,
        SimpleNamespace(type="memory", tag_rules=(refuse_user_secret,)),
    )
    with pytest.raises(BadInput, match=_REFUSED):
        gate.check_write(
            gate.Principal(owner=True),
            _write("tag", ["user_secret:alice"]),
            door=door,
            content=cast(Content, None),
        )


@pytest.mark.parametrize("verb", ["put", "tag", "edit"])
def test_check_write_refuses_the_system_writer(verb: str) -> None:
    """The system principal returns before the tag rules; the refusal does not
    wait for them, even on a door that declares no rule at all."""
    door = cast(ContentHandler, SimpleNamespace(type="memory", tag_rules=()))
    for name in [*_SPELLINGS, *_PADDED]:
        with pytest.raises(BadInput, match=_REFUSED):
            gate.check_write(
                gate.Principal(system=True),
                _write(verb, ["topic:fine", name]),
                door=door,
                content=cast(Content, None),
            )
    granted = gate.check_write(
        gate.Principal(system=True),
        gate.Write(verb, add=["topic:fine"], remove=["user_secret:alice"]),
        door=door,
        content=cast(Content, None),
    )
    assert granted.add == ["topic:fine"]


# ── every kind's doors, on a database ────────────────────────────────────────


def _door(
    content_db: psycopg.Connection[Any], cls: type[ContentHandler]
) -> tuple[ContentHandler, Content]:
    known = registry_rows(content_db)
    for slug, code in ((cls.type, cls.code), (cls.comment_type, None)):
        if slug is not None and slug not in known:
            register_type(content_db, type=slug, code=code or f"{cls.code}x")
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    return cls(cast(ConnectionSource, pool), actor=ACTOR), Content(
        content_db, actor=ACTOR
    )


def _secret_aliases(content_db: psycopg.Connection[Any]) -> set[str]:
    """Tag and namespace names stored in any secret spelling, OPEN: included."""
    rows = content_db.execute(
        "SELECT value FROM core.alias WHERE scheme = 'tag' "
        "AND lower(value) ~ '^\\s*(open\\s*:\\s*)*user[\\s_-]*secret\\s*:'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _stored_secret_tags(content_db: psycopg.Connection[Any]) -> int:
    return len(_secret_aliases(content_db))


def _records(content_db: psycopg.Connection[Any], cls: type[ContentHandler]) -> int:
    """Records of the kind and its comments: a refused put stores none."""
    types = [slug for slug in (cls.type, cls.comment_type) if slug is not None]
    row = content_db.execute(
        "SELECT count(*) FROM core.record WHERE type = ANY(%s)", (types,)
    ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)


@pytest.mark.db
def test_the_stored_tag_check_sees_every_spelling(
    content_db: psycopg.Connection[Any],
) -> None:
    """The no-store assertions below would be vacuous if this query missed one."""
    content = Content(content_db, actor=ACTOR)
    names = [*_SPELLINGS, *_PADDED]
    assert not _secret_aliases(content_db) & set(names)
    target = content.put("memory", title="probe", text="probe")
    content.tag([target.id], add=names)
    assert set(names) <= _secret_aliases(content_db)


@pytest.mark.db
@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("system", [False, True], ids=["caller", "system"])
@pytest.mark.parametrize("cls", _kinds(), ids=lambda cls: cls.__qualname__)
def test_no_door_of_a_kind_adds_a_user_secret_tag(
    content_db: psycopg.Connection[Any], cls: type[ContentHandler], system: bool
) -> None:
    """Every tag-adding verb (tag, the alert lifecycle, put, a comment put),
    for an ordinary caller and for the system principal, which check_write
    lets past the kind's tag rules."""
    door, content = _door(content_db, cls)
    door._system = system
    assert door._principal().system is system
    open_tags = ["alert-state:open"] if cls.type == "alert" else []
    record = content.put(
        cls.type, title="Secret target", text="secret target", tags=open_tags
    )
    before = (_stored_secret_tags(content_db), _records(content_db, cls))
    for name in _SPELLINGS:
        with pytest.raises(BadInput, match=_REFUSED):
            door.tag(id=record.handle, add=["topic:fine", name])
        if cls.type == "alert":
            # The lifecycle path runs the alert's own operations first; the
            # refusal still undoes them with the rest of the call.
            with pytest.raises(BadInput, match=_REFUSED):
                door.tag(id=record.handle, add=["alert-state:resolved", name])
    if cls.spec.supports_put:
        for name in [*_SPELLINGS, *_PADDED]:
            with pytest.raises(BadInput, match=_REFUSED):
                door.put(text=f"a new {cls.type}", tags=["topic:fine", name])
            if cls.comment_type is not None:
                with pytest.raises(BadInput, match=_REFUSED):
                    door.put(id=record.handle, text="a comment", tags=[name])
        for name in _PADDED:
            # The system writer skips the gate's tag rules: refused all the same.
            with pytest.raises(BadInput, match=_REFUSED):
                door.put_system(f"a system {cls.type}", tags=[name])
    after = content.get([record.id], follow=False)[0]
    assert not any(is_user_secret(tag) for tag in after.tags), after.tags
    assert "topic:fine" not in after.tags
    if cls.type == "alert":
        assert "alert-state:open" in after.tags
    assert (_stored_secret_tags(content_db), _records(content_db, cls)) == before


@pytest.mark.db
@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("name", ["user_secret:alice", "OPEN:user_secret:alice"])
def test_the_system_writer_stores_nothing(
    content_db: psycopg.Connection[Any], name: str
) -> None:
    door, _ = _door(content_db, IssueFixture)
    # Production's copy holds the system actor; this minimal fixture does not.
    seed_actor(content_db, "system")
    before = (_stored_secret_tags(content_db), _records(content_db, IssueFixture))
    with pytest.raises(BadInput, match=_REFUSED):
        door.put_system("a digest", title="digest", tags=["topic:fine", name])
    assert (_stored_secret_tags(content_db), _records(content_db, IssueFixture)) == (
        before
    )
    # The same writer still stores an ordinary record.
    assert door.put_system("a digest", title="digest", tags=["topic:fine"])


@pytest.mark.db
@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("name", ["user_secret:alice", " user_secret:alice"])
def test_a_refused_gripe_put_logs_none_of_its_prose(
    content_db: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    """Gripe logs every put's payload before the gate; a log line outlives the
    rollback, so a secret put is refused before it (new record and comment)."""
    assert IssueFixture.log_puts
    door, content = _door(content_db, IssueFixture)
    parent = content.put("gripe", title="parent", text="parent", tags=["STATUS:open"])
    caplog.set_level(logging.DEBUG)
    with pytest.raises(BadInput, match=_REFUSED):
        door.put(
            text="PRIVATE-BODY-quokka",
            title="PRIVATE-TITLE-quokka",
            tags=[name],
            meta={"note": "PRIVATE-META-quokka"},
        )
    with pytest.raises(BadInput, match=_REFUSED):
        door.put(id=parent.handle, text="PRIVATE-COMMENT-quokka", tags=[name])
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "quokka" not in logged, logged
    # A put that is not refused still logs its payload, as gripe opts in to.
    door.put(text="ordinary-quokka", tags=["topic:fine"])
    assert "ordinary-quokka" in "\n".join(r.getMessage() for r in caplog.records)
