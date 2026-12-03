"""asa_slack.bot — the dispatch seam.

Only `_dispatch_warm` for now: the runtime warm-up MUST precede `route`,
else `live_config.chain_override` reads dark in the storeless asa-slack
process and every turn falls back to the default (claude) chain.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

bot = pytest.importorskip("asa_slack.bot")


def test_dispatch_warm_binds_runtime_before_dispatch(monkeypatch):
    calls: list[str] = []
    sentinel_req = object()
    sentinel_result = object()

    def fake_warm() -> None:
        calls.append("warm")

    def fake_dispatch(req):
        assert req is sentinel_req
        calls.append("dispatch")
        return sentinel_result

    monkeypatch.setattr(bot, "warm_runtime", fake_warm)
    monkeypatch.setattr(bot, "route", fake_dispatch)

    assert bot._dispatch_warm(sentinel_req) is sentinel_result
    assert calls == ["warm", "dispatch"]


def test_addressed_default_on():
    from asa_slack.config import SlackConfig

    cfg = SlackConfig()
    assert cfg.respond_only_when_addressed is True


def _addressed(text: str, **overrides) -> bool:
    kwargs = dict(text=text, own_user_id="U0ASA", is_dm=False)
    kwargs.update(overrides)
    return bot._is_addressed(**kwargs)


def test_addressed_by_mention():
    assert _addressed("hey <@U0ASA> what do you think?")
    assert _addressed("hey <@U0ASA|asa> what do you think?")
    assert not _addressed("hey <@U0ROCKY> what do you think?")


def test_bare_name_is_not_a_hail():
    assert not _addressed("Asa, log that for me")
    assert not _addressed("thanks asa!")


def test_addressed_in_dm():
    assert _addressed("anything at all", is_dm=True)


def test_not_addressed_plain_channel_chatter():
    assert not _addressed("morning everyone")


class _FakeApp:
    """Just enough AsyncApp: accepts the message handler registration."""

    def event(self, _name):
        def register(fn):
            return fn

        return register


class _FakeClient:
    def __init__(self):
        self.posted: list[dict] = []
        self.updated: list[dict] = []

    async def users_info(self, user):
        return {"user": {"real_name": "Rocky", "is_bot": False}}

    async def conversations_info(self, channel):
        return {"channel": {"name": "rockyandfriends"}}

    async def chat_postMessage(self, **kw):
        self.posted.append(kw)
        return {"ts": f"ph-{len(self.posted)}"}

    async def chat_update(self, **kw):
        self.updated.append(kw)
        return {"ok": True}


def _make_bot(monkeypatch, tmp_path):
    from asa_slack.config import Config

    cfg = Config.load(path="/nonexistent-asa-slack-config.yaml")
    base = tmp_path / "mcp.json"
    base.write_text(
        json.dumps(
            {"mcpServers": {"precis": {"command": "precis", "args": ["serve"]}}}
        ),
        encoding="utf-8",
    )
    cfg = dataclasses.replace(
        cfg,
        mcp_config_path=str(base),
        slack=dataclasses.replace(cfg.slack, user_accounts={"T1:U1ROCKY": "rk"}),
    )
    instance = bot.AsaSlack(cfg=cfg, precis=object(), app=_FakeApp())
    instance._team_id = "T1"
    instance._own_user_id = "U0ASA"
    captures: list[dict] = []

    async def fake_capture(**kw):
        captures.append(kw)

    monkeypatch.setattr(instance, "_capture", fake_capture)

    async def fake_prompt(**kw):
        return "system"

    monkeypatch.setattr(instance, "_build_system_prompt", fake_prompt)
    result = bot.LlmResult(
        text="hi!", cost_usd=None, turns_used=None, model="test", tier=bot.Tier.BIG
    )
    monkeypatch.setattr(bot, "_dispatch_warm", lambda req: result)
    return instance, captures


def _event(text, **extra):
    ev = {"channel": "C123", "ts": "1.0", "text": text, "user": "U1ROCKY"}
    ev.update(extra)
    return ev


def test_gate_unaddressed_captures_but_stays_quiet(monkeypatch, tmp_path):
    import asyncio

    instance, captures = _make_bot(monkeypatch, tmp_path)
    client = _FakeClient()
    asyncio.run(instance._handle_message(_event("morning everyone"), client))
    assert len(captures) == 1  # observed turn still lands in the transcript
    assert client.posted == []  # no placeholder, no reply


def test_gate_hail_replies_once_and_follow_ups_need_a_fresh_hail(monkeypatch, tmp_path):
    import asyncio

    instance, captures = _make_bot(monkeypatch, tmp_path)
    client = _FakeClient()
    asyncio.run(instance._handle_message(_event("<@U0ASA> what do you think?"), client))
    assert len(client.posted) == 1  # placeholder
    assert client.updated and client.updated[0]["text"] == "hi!"
    assert len(captures) == 2  # observed turn + asa's reply
    # A follow-up in the same thread is captured, not answered.
    asyncio.run(
        instance._handle_message(
            _event("and a follow-up", ts="2.0", thread_ts="1.0"), client
        )
    )
    assert len(client.posted) == 1
    assert len(captures) == 3
    # A reply on a thread rooted on asa's own message is no hail either.
    asyncio.run(
        instance._handle_message(
            _event("re: your note", ts="3.0", thread_ts="1.0", parent_user_id="U0ASA"),
            client,
        )
    )
    assert len(client.posted) == 1
    # A fresh hail in the thread gets a reply.
    asyncio.run(
        instance._handle_message(
            _event("<@U0ASA> one more?", ts="4.0", thread_ts="1.0"), client
        )
    )
    assert len(client.posted) == 2


def test_gate_dm_always_replies(monkeypatch, tmp_path):
    import asyncio

    # A D-prefixed channel id alone marks a DM (no channel_type in the
    # event), and an im channel_type alone does too — each signal must
    # suffice by itself.
    instance, _captures = _make_bot(monkeypatch, tmp_path)
    client = _FakeClient()
    asyncio.run(
        instance._handle_message(_event("anything at all", channel="D0DMCHAN"), client)
    )
    assert len(client.posted) == 1
    instance2, _captures2 = _make_bot(monkeypatch, tmp_path)
    client2 = _FakeClient()
    asyncio.run(
        instance2._handle_message(_event("anything at all", channel_type="im"), client2)
    )
    assert len(client2.posted) == 1


def test_self_mention_renders_as_asa_for_the_model(monkeypatch, tmp_path):
    """gr518352: the wire ``<@U0ASA>`` form is an opaque id — asa read its
    own mention as third-party chatter about "Asa" and declined. The
    model-facing text (and the captured turn) must carry ``@asa``."""
    import asyncio

    instance, captures = _make_bot(monkeypatch, tmp_path)
    client = _FakeClient()
    asyncio.run(
        instance._handle_message(_event("<@U0ASA> can you look at this?"), client)
    )
    assert captures[0]["text"] == "@asa can you look at this?"


def test_rewrite_self_mention_only_touches_asas_own(monkeypatch, tmp_path):
    """gr518352 review: only asa's own ``<@U…>`` becomes ``@asa`` — every
    other user's wire form stays verbatim, so a reply quoting it still
    produces a real Slack mention and a person named "asa" can't read as
    Asa."""
    instance, _captures = _make_bot(monkeypatch, tmp_path)
    out = instance._rewrite_self_mention("hi <@U0ASA> and <@U1ROCKY>")
    assert out == "hi @asa and <@U1ROCKY>"
    # Legacy ``<@U…|name>`` form: self still rewrites; another user's
    # whole wire span keeps its verbatim form.
    assert instance._rewrite_self_mention("hi <@U0ASA|asa>") == "hi @asa"
    assert (
        instance._rewrite_self_mention("hi <@U1ROCKY|Rocky>") == "hi <@U1ROCKY|Rocky>"
    )
    assert instance._rewrite_self_mention("no mention") == "no mention"


def test_gate_off_restores_reply_to_everything(monkeypatch, tmp_path):
    import asyncio

    instance, _captures = _make_bot(monkeypatch, tmp_path)
    slack_cfg = dataclasses.replace(
        instance._cfg.slack, respond_only_when_addressed=False
    )
    instance._cfg = dataclasses.replace(instance._cfg, slack=slack_cfg)
    client = _FakeClient()
    asyncio.run(instance._handle_message(_event("morning everyone"), client))
    assert len(client.posted) == 1


def test_error_result_posts_neutral_status_and_logs_detail(
    monkeypatch, caplog, tmp_path
):
    """gr552866 review: same rule as Discord — the transport's error
    string can carry raw stream-json (tool_use inputs, tool_result
    payloads) from a failed run. Chat gets a neutral status; the detail
    is logged server-side, never posted verbatim."""
    import asyncio
    import logging

    instance, _captures = _make_bot(monkeypatch, tmp_path)
    raw = (
        'claude -p exited 1: {"type":"assistant","message":{"content":'
        '[{"type":"tool_use","name":"Agent",'
        '"input":{"prompt":"INTERNAL-DISPATCH"}}]}}\n'
        '{"type":"user","message":{"content":'
        '[{"type":"tool_result","content":"INTERNAL-RESULT"}]}}'
    )
    err = bot.LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model="t",
        tier=bot.Tier.BIG,
        error=raw,
    )
    monkeypatch.setattr(bot, "_dispatch_warm", lambda req: err)
    client = _FakeClient()
    with caplog.at_level(logging.ERROR, logger="asa_slack.bot"):
        asyncio.run(
            instance._handle_message(_event("<@U0ASA> what do you think?"), client)
        )
    assert client.updated
    body = client.updated[0]["text"]
    assert body == "(sorry — something went wrong; logged)"
    for marker in ("tool_use", "tool_result", "INTERNAL-DISPATCH", "INTERNAL-RESULT"):
        assert marker not in body
    # The detail still lands server-side.
    assert "INTERNAL-DISPATCH" in caplog.text
    assert "turn failed" in caplog.text


@pytest.mark.parametrize(
    ("event_fields", "thread_ts"),
    [
        ({"user": "UUNKNOWN"}, "1.0"),
        ({"user": "UUNKNOWN", "thread_ts": "0.5"}, "0.5"),
        ({"bot_id": "BOTHER"}, None),
    ],
)
def test_unmapped_and_bot_senders_cannot_start_a_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_fields: dict[str, str],
    thread_ts: str | None,
) -> None:
    import asyncio

    instance, captures = _make_bot(monkeypatch, tmp_path)
    client = _FakeClient()
    asyncio.run(
        instance._handle_message(_event("<@U0ASA> hello", **event_fields), client)
    )
    assert len(captures) == 1
    assert client.updated == []
    assert client.posted == (
        [
            {
                "channel": "C123",
                "thread_ts": thread_ts,
                "text": "Your Slack account is not linked to a precis account.",
            }
        ]
        if thread_ts is not None
        else []
    )


def test_turn_passes_policy_in_the_child_mcp_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    from precis.utils.llm.router import LlmRequest, LlmResult

    instance, captures = _make_bot(monkeypatch, tmp_path)

    def scoped_dispatch(req: LlmRequest) -> LlmResult:
        assert req.permission_mode == "dontAsk"
        assert req.require_transport is bot.Transport.CLAUDE_AGENT
        assert not req.allow_agent_container
        assert req.extra_args[req.extra_args.index("--tools") + 1] == ""
        assert req.extra_args[req.extra_args.index("--allowedTools") + 1] == (
            "mcp__precis__get,mcp__precis__search"
        )
        assert isinstance(req.mcp_config, Path)
        configured = json.loads(req.mcp_config.read_text(encoding="utf-8"))[
            "mcpServers"
        ]
        assert set(configured) == {"precis"}
        server = configured["precis"]
        assert server["args"] == ["serve", "--transport", "stdio", "--read-only"]
        assert server["env"]["PRECIS_ACTING_USER"] == "rk"
        assert server["env"]["PRECIS_CONV_READ_SCOPE"] == captures[0]["slug"]
        assert "paper" in server["env"]["PRECIS_BRIDGE_READ_KINDS"].split(",")
        assert "job:" in server["env"]["PRECIS_KINDS_DISABLED"]
        return bot.LlmResult(
            text="hi!", cost_usd=None, turns_used=None, model="test", tier=bot.Tier.BIG
        )

    monkeypatch.setattr(bot, "_dispatch_warm", scoped_dispatch)
    client = _FakeClient()
    asyncio.run(instance._handle_message(_event("<@U0ASA> hello"), client))
    assert client.updated[0]["text"] == "hi!"
