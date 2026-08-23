"""Regression tests: Discord article-card reaction seeding must not be silent.

Guard-rails for the politics-news cron fix:
* ``_add_reaction`` retries a Discord rate limit (HTTP 429) once with a
  bounded ``retry_after`` sleep instead of dropping the reaction.
* A genuinely failed reaction is logged at WARNING and recorded in the
  send result's ``raw_response["reaction_failures"]`` instead of being
  discarded as a bare ``False`` (previously cron reported ``ok`` with no
  trace that the 評価 buttons never appeared).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform

_repo = str(Path(__file__).resolve().parents[2])
if _repo not in sys.path:
    sys.path.insert(0, _repo)


# ---------------------------------------------------------------------------
# discord.py is an optional dep; mock it so the adapter imports
# (same shim as test_discord_platform_events).
# ---------------------------------------------------------------------------
def _ensure_discord_mock():
    if "discord" in sys.modules and hasattr(sys.modules["discord"], "__file__"):
        return
    discord_mod = MagicMock()
    discord_mod.Intents.default.return_value = MagicMock()
    discord_mod.Client = MagicMock
    discord_mod.File = MagicMock
    discord_mod.DMChannel = type("DMChannel", (), {})
    discord_mod.Thread = type("Thread", (), {})
    discord_mod.ForumChannel = type("ForumChannel", (), {})
    discord_mod.ui = SimpleNamespace(
        View=object, button=lambda *a, **k: (lambda fn: fn), Button=object,
    )
    discord_mod.ButtonStyle = SimpleNamespace(
        success=1, primary=2, secondary=2, danger=3, green=1, grey=2, blurple=2, red=3,
    )
    discord_mod.Color = SimpleNamespace(
        orange=lambda: 1, green=lambda: 2, blue=lambda: 3, red=lambda: 4, purple=lambda: 5,
    )
    discord_mod.Interaction = object
    discord_mod.Embed = MagicMock
    discord_mod.app_commands = SimpleNamespace(
        describe=lambda **kwargs: (lambda fn: fn),
        choices=lambda **kwargs: (lambda fn: fn),
        Choice=lambda **kwargs: SimpleNamespace(**kwargs),
    )
    ext_mod = MagicMock()
    commands_mod = MagicMock()
    commands_mod.Bot = MagicMock
    ext_mod.commands = commands_mod
    sys.modules.setdefault("discord", discord_mod)
    sys.modules.setdefault("discord.ext", ext_mod)
    sys.modules.setdefault("discord.ext.commands", commands_mod)


_ensure_discord_mock()

from plugins.platforms.discord.adapter import DiscordAdapter  # noqa: E402
from cron.reaction_feedback import REACTION_SCORES  # noqa: E402

pytestmark = pytest.mark.asyncio


class _DiscordLikeError(Exception):
    """Stand-in for a discord.py HTTPException / RateLimited."""

    def __init__(self, status=None, retry_after=None):
        super().__init__(f"status={status}")
        self.status = status
        self.retry_after = retry_after


class _Msg:
    def __init__(self, message_id: int, reactor):
        self.id = message_id
        self.reactor = reactor
        self.reactions: list[str] = []

    async def add_reaction(self, emoji: str):
        if self.reactor is not None:
            self.reactor(emoji)
        self.reactions.append(emoji)


class _Channel:
    def __init__(self, channel_id: int, reactor):
        self.cid = channel_id
        self.reactor = reactor
        self.sent: list[tuple[str, object]] = []
        self.messages: list[_Msg] = []

    async def send(self, content=None, reference=None):
        msg = _Msg(1000 + len(self.messages), self.reactor)
        self.sent.append((content, reference))
        self.messages.append(msg)
        return msg


def _adapter(channel: _Channel) -> DiscordAdapter:
    a = object.__new__(DiscordAdapter)
    a.platform = Platform.DISCORD  # drives the read-only ``name`` property
    client = MagicMock()
    client.user = SimpleNamespace(id="360", bot=True)
    client.get_channel.return_value = channel
    client.fetch_channel.return_value = channel
    a._client = client
    a._reply_to_mode = "first"
    a.MAX_MESSAGE_LENGTH = 2000
    a.MAX_SPLIT_MESSAGES = 20
    a._is_forum_parent = lambda ch: False
    a._reply_reference_for_send = lambda reply_to, channel_obj: None
    a._last_self_message_id = {}
    a._nonconversational_messages = SimpleNamespace(mark_many=lambda ids: None)
    a._record_discord_response = MagicMock(return_value=None)
    return a


DIGEST = (
    "## 今回の結論\n- ざっくり説明\n\n"
    "## 記事 — [POL-20260820-01]\n"
    "- タイトル: テスト記事\n"
    "- 出典URL: https://example.com/1\n"
)
METADATA = {"reaction_feedback": {"enabled": True, "prefixes": ["POL", "LOC"]}}


# ---------------------------------------------------------------------------
# _add_reaction — retry + visible failure
# ---------------------------------------------------------------------------
class TestAddReaction:
    async def test_success_returns_true(self):
        a = _adapter(_Channel(1, None))
        msg = _Msg(5, None)
        assert await a._add_reaction(msg, "👍") is True
        assert msg.reactions == ["👍"]

    async def test_rate_limited_retries_then_succeeds(self, caplog):
        a = _adapter(_Channel(1, None))
        msg = _Msg(5, None)
        calls = []

        async def add_reaction(emoji):
            calls.append(emoji)
            if len(calls) == 1:
                raise _DiscordLikeError(status=429, retry_after=0.001)
            return None

        msg.add_reaction = add_reaction  # type: ignore[method-assign]
        with caplog.at_level("WARNING", logger="plugins.platforms.discord.adapter"):
            assert await a._add_reaction(msg, "⭐") is True
        assert len(calls) == 2  # retried once
        assert any("rate-limited" in r.message for r in caplog.records)

    async def test_persistent_failure_returns_false_and_warns(self, caplog):
        a = _adapter(_Channel(1, None))
        msg = _Msg(5, None)

        async def add_reaction(emoji):
            raise _DiscordLikeError(status=403)  # missing 'Add Reactions' perm

        msg.add_reaction = add_reaction  # type: ignore[method-assign]
        with caplog.at_level("WARNING", logger="plugins.platforms.discord.adapter"):
            assert await a._add_reaction(msg, "🚫") is False
        assert any("add_reaction failed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# send() — reaction seeds on article cards; failures surfaced, not discarded
# ---------------------------------------------------------------------------
class TestSendReactionSeeding:
    async def test_cards_get_all_reactions_when_supported(self):
        channel = _Channel(1534960841412313128, None)
        a = _adapter(channel)
        result = await a.send("1534960841412313128", DIGEST, metadata=METADATA)
        assert result.success is True
        # summary (1) + card (1) → 2 messages sent
        assert len(channel.sent) == 2
        card_sent = channel.sent[1][0]
        assert "評価:" in card_sent  # rating hint rides on the card
        assert channel.messages[1].reactions == list(REACTION_SCORES.keys())
        raw = result.raw_response
        assert "reaction_failures" not in raw

    async def test_reaction_failures_are_surfaced_not_discarded(self, caplog):
        def fail_on(emoji):
            raise _DiscordLikeError(status=403)

        channel = _Channel(1534960841412313128, fail_on)
        a = _adapter(channel)
        with caplog.at_level("WARNING", logger="plugins.platforms.discord.adapter"):
            result = await a.send("1534960841412313128", DIGEST, metadata=METADATA)
        assert result.success is True  # message still delivered
        raw = result.raw_response
        failures = raw.get("reaction_failures")
        assert failures is not None
        assert len(failures) == len(REACTION_SCORES)
        for entry in failures:
            assert entry["article_id"] == "POL-20260820-01"
        assert {entry["emoji"] for entry in failures} == set(REACTION_SCORES.keys())
        assert any(
            "reactions incomplete" in r.message for r in caplog.records
        )

    async def test_plain_message_sends_without_reaction_tracking(self):
        channel = _Channel(1, None)
        a = _adapter(channel)
        result = await a.send("1", "普通のメッセージ", metadata={})
        assert result.success is True
        raw = result.raw_response
        assert "reaction_failures" not in raw
        assert channel.messages[0].reactions == []
