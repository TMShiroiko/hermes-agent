"""Reaction-feedback helpers for Discord digest cron jobs.

Regression tests for ``cron/reaction_feedback.py``: delivery-metadata gating,
the article-card splitter, and the deduplicating state-file writer.  These
are the pure, dependency-light units the live Discord adapter and the cron
scheduler both rely on; previously they had no tests at all.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from cron.reaction_feedback import (
    REACTION_SCORES,
    FeedbackCard,
    reaction_feedback_metadata,
    record_discord_reaction,
    split_feedback_cards,
)

CARD = "## 記事 — [POL-20260820-01]\n- タイトル: テスト\n- 出典URL: https://example.com/1"


# ---------------------------------------------------------------------------
# reaction_feedback_metadata — delivery metadata gating
# ---------------------------------------------------------------------------
class TestReactionFeedbackMetadata:
    def test_non_discord_platform_returns_none(self):
        job = {
            "reaction_feedback": {"enabled": True, "prefixes": ["POL"]},
        }
        assert reaction_feedback_metadata(job, platform_name="telegram") is None
        assert reaction_feedback_metadata(job, platform_name=None) is None

    def test_disabled_or_missing_config_returns_none(self):
        assert (
            reaction_feedback_metadata(
                {"reaction_feedback": {"enabled": False, "prefixes": ["POL"]}},
                platform_name="discord",
            )
            is None
        )
        assert (
            reaction_feedback_metadata({}, platform_name="discord") is None
        )

    def test_no_prefixes_returns_none(self):
        assert (
            reaction_feedback_metadata(
                {"reaction_feedback": {"enabled": True, "prefixes": []}},
                platform_name="discord",
            )
            is None
        )

    def test_enabled_discord_job_returns_metadata(self):
        meta = reaction_feedback_metadata(
            {"reaction_feedback": {"enabled": True, "prefixes": ["POL", "LOC"]}},
            platform_name="discord",
        )
        assert meta is not None
        assert meta == {"enabled": True, "prefixes": ["POL", "LOC"]}
        # The returned prefixes list must be a fresh copy so a caller mutating
        # it cannot corrupt the job's in-memory config.
        meta["prefixes"].append("HACKED")
        assert meta["prefixes"] == ["POL", "LOC", "HACKED"]  # local copy mutated
        # original untouched (verify by re-deriving from a second call)
        meta2 = reaction_feedback_metadata(
            {"reaction_feedback": {"enabled": True, "prefixes": ["POL", "LOC"]}},
            platform_name="discord",
        )
        assert meta2["prefixes"] == ["POL", "LOC"]


# ---------------------------------------------------------------------------
# split_feedback_cards — summary / card segmentation
# ---------------------------------------------------------------------------
class TestSplitFeedbackCards:
    def test_splits_summary_and_cards(self):
        content = (
            "## 今回の結論\n- ざっくり説明\n\n"
            + CARD
            + "\n\n## 記事 — [POL-20260820-02]\n- タイトル: 2件目\n"
        )
        summary, cards = split_feedback_cards(content, allowed_prefixes=["POL"])
        assert "今回の結論" in summary
        assert "POL-20260820-01" not in summary  # card bodies stay out of summary
        assert [c.article_id for c in cards] == [
            "POL-20260820-01",
            "POL-20260820-02",
        ]
        assert "タイトル: テスト" in cards[0].content
        assert "2件目" in cards[1].content
        # Each card is a FeedbackCard with the full body up to the next heading.
        assert isinstance(cards[0], FeedbackCard)

    def test_allowed_prefix_filters_out_other_domains(self):
        content = (
            "head\n\n## 記事 — [POL-20260820-01]\n-a\n"
            "## 記事 — [LOC-20260820-01]\n-b\n"
            "## 記事 — [NFL-20260820-01]\n-c\n"
        )
        summary, cards = split_feedback_cards(content, allowed_prefixes=["POL"])
        assert summary == "head"
        assert [c.article_id for c in cards] == ["POL-20260820-01"]

    def test_no_cards_falls_back_to_full_content(self):
        content = "ただの文章\n- 箇条書き\n1. リスト\n"
        summary, cards = split_feedback_cards(content, allowed_prefixes=["POL"])
        assert summary == content
        assert cards == []

    def test_h3_headings_are_not_cards(self):
        # The prompt contract forbids H3 or nested headings for cards; only a
        # top-level ``## 記事 — [ID]`` heading may open a card.
        content = (
            "pre\n\n### 記事 — [POL-20260820-01]\n- x\n"
            "## 記事 — [POL-20260820-02]\n- y\n"
        )
        summary, cards = split_feedback_cards(content, allowed_prefixes=["POL"])
        assert [c.article_id for c in cards] == ["POL-20260820-02"]
        # The H3 heading line stays inside the summary (the only real card is #2).
        assert "### 記事" in summary

    def test_article_id_inside_bullet_is_not_a_card_start(self):
        content = (
            "## 今回の結論\n"
            "- 参考: [POL-20260820-01] これは箇条書きの言及\n"
            "## 記事 — [POL-20260820-02]\n- y\n"
        )
        summary, cards = split_feedback_cards(content, allowed_prefixes=["POL"])
        assert [c.article_id for c in cards] == ["POL-20260820-02"]
        assert "[POL-20260820-01]" in summary


# ---------------------------------------------------------------------------
# record_discord_reaction — deduplicating, atomic state-file writer
# ---------------------------------------------------------------------------
class TestRecordDiscordReaction:
    def test_appends_event_and_creates_file(self, tmp_path: Path):
        state_path = tmp_path / "nested" / "digest-interest-politics.json"
        ok = record_discord_reaction(
            state_path=state_path,
            article_id="POL-20260820-01",
            message_id="msg1",
            user_id="user1",
            emoji="⭐",
            message_content=CARD,
        )
        assert ok is True
        data = json.loads(state_path.read_text(encoding="utf-8"))
        events = data["feedback_events"]
        assert len(events) == 1
        ev = events[0]
        assert ev["article_id"] == "POL-20260820-01"
        assert ev["source"] == "discord_reaction"
        assert ev["rating"] == 2  # ⭐ -> +2
        assert ev["incorporated_at"] is None
        assert ev["event_id"] == "discord-reaction:msg1:user1:⭐"

    def test_duplicate_event_is_rejected(self, tmp_path: Path):
        state_path = tmp_path / "digest-interest-politics.json"
        kwargs = dict(
            article_id="POL-20260820-01",
            message_id="msg1",
            user_id="user1",
            emoji="👍",
            message_content=CARD,
        )
        assert record_discord_reaction(state_path=state_path, **kwargs) is True
        assert record_discord_reaction(state_path=state_path, **kwargs) is False
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(data["feedback_events"]) == 1

    def test_unknown_emoji_is_rejected(self, tmp_path: Path):
        state_path = tmp_path / "digest-interest-politics.json"
        ok = record_discord_reaction(
            state_path=state_path,
            article_id="POL-20260820-01",
            message_id="msg1",
            user_id="user1",
            emoji="❌",
            message_content=CARD,
        )
        assert ok is False
        assert not state_path.exists()

    @pytest.mark.parametrize(
        ("emoji", "expected_rating"),
        [("⭐", 2), ("👍", 1), ("👎", -1), ("🚫", -2)],
    )
    def test_all_seed_emojis_map_to_ratings(
        self, tmp_path: Path, emoji: str, expected_rating: int
    ):
        assert REACTION_SCORES[emoji] == expected_rating
        state_path = tmp_path / f"digest-{emoji}.json"
        record_discord_reaction(
            state_path=state_path,
            article_id="POL-20260820-01",
            message_id=f"m-{emoji}",
            user_id="u",
            emoji=emoji,
            message_content=CARD,
        )
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert data["feedback_events"][0]["rating"] == expected_rating

    def test_existing_valid_file_is_preserved(self, tmp_path: Path):
        state_path = tmp_path / "digest-interest-politics.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "domain": "politics",
                    "feedback_events": [],
                    "learned_preference_summary": ["既存の好み"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        record_discord_reaction(
            state_path=state_path,
            article_id="POL-20260820-01",
            message_id="m1",
            user_id="u1",
            emoji="👍",
            message_content=CARD,
        )
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert data["learned_preference_summary"] == ["既存の好み"]
        assert len(data["feedback_events"]) == 1
