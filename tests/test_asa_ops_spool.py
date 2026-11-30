"""``asa_bot.ops_spool`` — the DB-free ops-alert lane's drain (gr814304).

File-level contract: the receiver tmp-renames ``<key>.json`` drops onto the
shared dir when the ops-message DB write fails; ``drain_once`` posts each
to Discord and unlinks it, retires hopeless drops to ``*.dead``, and treats
transient send failures as retryable for a bounded count.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from asa_bot import ops_spool


def _drop(spool: Path, name: str, **over: Any) -> Path:
    payload: dict[str, Any] = {
        "v": 1,
        "key": name,
        "title": "🔥 FIRING: PgBackupLegFailed (1)",
        "body": "─" * 24 + "\n<t:1:f>\n\nbackup leg pg-dump-dir failed",
        "target": "discord/1/2/2",
        "queued_at": 1.0,
    }
    payload.update(over)
    p = spool / f"{name}.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _recorder(
    posted: list[tuple[str, str]],
) -> Callable[[str, str], Awaitable[None]]:
    async def post(target: str, body: str) -> None:
        posted.append((target, body))

    return post


async def _noop(target: str, body: str) -> None:
    return None


def test_spool_dir_env_then_staging_then_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ops_spool.OPS_SPOOL_DIR_ENV, raising=False)
    monkeypatch.delenv("PRECIS_UPLOAD_STAGING", raising=False)
    assert ops_spool.spool_dir() is None
    monkeypatch.setenv("PRECIS_UPLOAD_STAGING", str(tmp_path / "papers" / "staging"))
    assert ops_spool.spool_dir() == tmp_path / "papers" / "ops-alert-spool"
    monkeypatch.setenv(ops_spool.OPS_SPOOL_DIR_ENV, str(tmp_path / "elsewhere"))
    assert ops_spool.spool_dir() == tmp_path / "elsewhere"


def test_drain_posts_and_deletes(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    _drop(spool, "a")
    _drop(spool, "b")
    posted: list[tuple[str, str]] = []

    assert asyncio.run(ops_spool.drain_once(spool, _recorder(posted))) == 2
    assert [t for t, _ in posted] == ["discord/1/2/2"] * 2
    assert "pg-dump-dir" in posted[0][1]
    assert list(spool.iterdir()) == []


def test_drain_ignores_non_drops_and_dotfiles(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "note.txt").write_text("x", encoding="utf-8")
    (spool / ".abc.json.tmp").write_text("{}", encoding="utf-8")
    (spool / "old.dead").write_text("{}", encoding="utf-8")
    posted: list = []
    assert asyncio.run(ops_spool.drain_once(spool, _recorder(posted))) == 0
    assert {p.name for p in spool.iterdir()} == {
        "note.txt",
        ".abc.json.tmp",
        "old.dead",
    }


def test_drain_missing_dir_is_a_quiet_noop(tmp_path: Path) -> None:
    assert asyncio.run(ops_spool.drain_once(tmp_path / "gone", _noop)) == 0


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", '{"target": "discord/1/2/2"}', '{"body": "x"}'],
    ids=["bad-json", "not-object", "no-body", "no-target"],
)
def test_drain_retires_a_malformed_drop(tmp_path: Path, content: str) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "bad.json").write_text(content, encoding="utf-8")
    posted: list = []
    assert asyncio.run(ops_spool.drain_once(spool, _recorder(posted))) == 0
    assert posted == []
    assert [p.name for p in spool.iterdir()] == ["bad.dead"]


def test_drain_retires_an_oversized_drop(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    big = spool / "big.json"
    big.write_bytes(b"x" * (ops_spool.MAX_FILE_BYTES + 1))
    assert asyncio.run(ops_spool.drain_once(spool, _noop)) == 0
    assert [p.name for p in spool.iterdir()] == ["big.dead"]


def test_drain_undeliverable_retires_without_retry(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    _drop(spool, "gone")

    async def post(target: str, body: str) -> None:
        raise ops_spool.Undeliverable("no channel")

    assert asyncio.run(ops_spool.drain_once(spool, post)) == 0
    assert [p.name for p in spool.iterdir()] == ["gone.dead"]


def test_drain_retries_a_transient_failure_then_retires(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    _drop(spool, "flaky")
    attempts: dict[str, int] = {}

    async def post(target: str, body: str) -> None:
        raise OSError("discord unreachable")

    for _ in range(ops_spool.MAX_ATTEMPTS - 1):
        assert asyncio.run(ops_spool.drain_once(spool, post, attempts=attempts)) == 0
        assert (spool / "flaky.json").exists()
    asyncio.run(ops_spool.drain_once(spool, post, attempts=attempts))
    assert [p.name for p in spool.iterdir()] == ["flaky.dead"]


def test_drain_transient_failure_recovers_on_the_next_pass(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    _drop(spool, "flaky")
    attempts: dict[str, int] = {}
    calls = [0]

    async def post(target: str, body: str) -> None:
        calls[0] += 1
        if calls[0] == 1:
            raise TimeoutError("boom")

    asyncio.run(ops_spool.drain_once(spool, post, attempts=attempts))
    assert asyncio.run(ops_spool.drain_once(spool, post, attempts=attempts)) == 1
    assert list(spool.iterdir()) == []


def test_drain_caps_one_pass(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    for i in range(ops_spool.MAX_FILES_PER_PASS + 3):
        _drop(spool, f"g{i:02d}")
    posted: list = []
    asyncio.run(ops_spool.drain_once(spool, _recorder(posted)))
    assert len(posted) == ops_spool.MAX_FILES_PER_PASS
    assert len(list(spool.iterdir())) == 3


def test_drain_runs_filesystem_work_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loop_thread = threading.get_ident()
    _drop(tmp_path, "good")
    _drop(tmp_path, "bad", target="")
    real_iterdir = Path.iterdir
    real_load = ops_spool._load
    real_retire = ops_spool._retire
    real_unlink = Path.unlink

    def iterdir(path: Path) -> Iterator[Path]:
        assert threading.get_ident() != loop_thread
        return real_iterdir(path)

    def load(path: Path) -> dict[str, Any]:
        assert threading.get_ident() != loop_thread
        return real_load(path)

    def retire(path: Path) -> None:
        assert threading.get_ident() != loop_thread
        real_retire(path)

    def unlink(path: Path, *, missing_ok: bool = False) -> None:
        assert threading.get_ident() != loop_thread
        real_unlink(path, missing_ok=missing_ok)

    async def post(target: str, body: str) -> None:
        assert threading.get_ident() == loop_thread

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(ops_spool, "_load", load)
    monkeypatch.setattr(ops_spool, "_retire", retire)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert asyncio.run(ops_spool.drain_once(tmp_path, post)) == 1
    assert sorted(p.name for p in real_iterdir(tmp_path)) == ["bad.dead"]


def test_spool_poster_enforces_the_configured_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("discord")
    from asa_bot.bot import AsaBot

    looked_up: list[str] = []
    posted: list[str] = []

    async def send(*, content: str, allowed_mentions: Any) -> None:
        assert not allowed_mentions.everyone
        posted.append(content)

    def get_channel(channel_id: int) -> SimpleNamespace:
        looked_up.append(str(channel_id))
        return SimpleNamespace(send=send)

    class FakeBot:
        _channel_from_slug = AsaBot._channel_from_slug
        _cfg = SimpleNamespace(discord=SimpleNamespace(max_message_chars=2000))

        def get_channel(self, channel_id: int) -> SimpleNamespace:
            return get_channel(channel_id)

    bot = cast(AsaBot, FakeBot())
    monkeypatch.delenv("PRECIS_OPS_ALERT_TARGET", raising=False)
    with pytest.raises(ops_spool.Undeliverable):
        asyncio.run(AsaBot._post_spooled(bot, "discord/1/2", "hello"))

    monkeypatch.setenv("PRECIS_OPS_ALERT_TARGET", "discord/1/2")
    with pytest.raises(ops_spool.Undeliverable):
        asyncio.run(AsaBot._post_spooled(bot, "discord/1/3", "hello"))
    assert looked_up == posted == []

    asyncio.run(AsaBot._post_spooled(bot, "discord/1/2", "hello"))
    assert looked_up == ["2"]
    assert posted == ["hello"]
