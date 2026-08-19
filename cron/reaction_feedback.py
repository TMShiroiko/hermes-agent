"""Reaction feedback for information digests delivered to Discord.

The scheduler injects ``reaction_feedback`` delivery metadata only for
explicitly enabled Discord jobs; the Discord adapter splits marked article
sections into per-item cards, seeds each card with the allowed reactions, and
persists authorized user reactions into the domain preference-state file via
:func:`record_discord_reaction`.  The next domain digest run incorporates
pending events (``incorporated_at`` is null) before candidate selection.

This module stays small and dependency-light so both the scheduler (cron/..)
and the platform adapter can import it without loading the gateway.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Reaction -> numeric rating.  Dict order is also the seed order on each card.
REACTION_SCORES = {
    "⭐": 2,
    "👍": 1,
    "👎": -1,
    "🚫": -2,
}

# Article-ID prefix -> preference-state file suffix.
_DOMAIN_BY_PREFIX = {
    "AI": "ai",
    "NFL": "nfl",
    "POL": "politics",
    "LOC": "local",
    "FOOD": "food",
}

_ARTICLE_ID_PATTERN = r"(?:AI|NFL|POL|LOC|FOOD)-\d{8}-\d{2}"
_ARTICLE_ID_RE = re.compile(r"\[(" + _ARTICLE_ID_PATTERN + r")\]")
_CARD_HEADING_RE = re.compile(r"^##\s+.*\[(" + _ARTICLE_ID_PATTERN + r")\]")


def reaction_feedback_metadata(
    job: dict, platform_name: Optional[str] = None
) -> Optional[dict]:
    """Return delivery metadata for reaction feedback on Discord digest jobs.

    Returns ``None`` unless the platform is Discord and the job carries
    ``reaction_feedback.enabled: true`` with at least one prefix.  Cron agents
    themselves stay non-interactive: this metadata is consumed only by the
    live platform adapter.
    """
    if not platform_name or str(platform_name).lower() != "discord":
        return None
    rf = job.get("reaction_feedback")
    if not isinstance(rf, dict) or not rf.get("enabled"):
        return None
    prefixes = rf.get("prefixes") or []
    if not prefixes:
        return None
    return {"enabled": True, "prefixes": list(prefixes)}


class FeedbackCard:
    """One split article card: its stable ID plus the card's markdown body."""

    __slots__ = ("article_id", "content")

    def __init__(self, article_id: str, content: str):
        self.article_id = article_id
        self.content = content


def split_feedback_cards(
    content: str, allowed_prefixes: Optional[list] = None
) -> tuple[str, list[FeedbackCard]]:
    """Split a digest body into ``(summary, cards)``.

    A card is a top-level ``##`` heading whose line contains a recognized
    ``[DOMAIN-YYYYMMDD-NN]`` article ID and whose domain prefix is in
    ``allowed_prefixes``.  Everything before the first card is the summary.
    When no valid card exists, returns ``(content, [])`` so the caller can
    fall back to normal delivery.
    """
    allowed = {str(p).upper() for p in (allowed_prefixes or [])}
    lines = (content or "").splitlines()
    starts: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        m = _CARD_HEADING_RE.match(line.strip())
        if not m:
            continue
        article_id = m.group(1)
        prefix = article_id.split("-", 1)[0]
        if not allowed or prefix in allowed:
            starts.append((idx, article_id))
    if not starts:
        return content or "", []
    summary = "\n".join(lines[: starts[0][0]]).strip() if starts[0][0] else ""
    cards: list[FeedbackCard] = []
    for i, (start, article_id) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(lines)
        body = "\n".join(lines[start:end]).strip()
        cards.append(FeedbackCard(article_id=article_id, content=body))
    return summary, cards


def _load_state(state_path: Path, article_id: str) -> dict:
    """Load the domain state file, creating a valid empty skeleton if needed."""
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    prefix = article_id.split("-", 1)[0].upper()
    domain = _DOMAIN_BY_PREFIX.get(prefix, "unknown")
    return {
        "schema_version": 1,
        "domain": domain,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "base_preferences": [],
        "learned_preference_summary": [],
        "negative_signals": [],
        "feedback_events": [],
    }


def record_discord_reaction(
    state_path: Any,
    article_id: str,
    message_id: Any,
    user_id: Any,
    emoji: str,
    message_content: str,
) -> bool:
    """Append one deduplicated reaction event to the domain state file.

    Returns ``False`` when the emoji is not in the approved mapping or the
    event (same message + user + emoji) is already recorded.  Writes are
    atomic (temp file + ``os.replace``).  The event stays
    ``incorporated_at: null`` until the next domain digest run incorporates it
    into learned preferences.
    """
    rating = REACTION_SCORES.get(emoji)
    if rating is None:
        return False
    state_path = Path(state_path)
    state = _load_state(state_path, article_id)
    events = state.setdefault("feedback_events", [])
    if not isinstance(events, list):
        events = []
        state["feedback_events"] = events
    event_id = f"discord-reaction:{message_id}:{user_id}:{emoji}"
    if any(
        isinstance(e, dict) and e.get("event_id") == event_id for e in events
    ):
        return False
    now = datetime.now(timezone.utc).isoformat()
    events.append(
        {
            "event_id": event_id,
            "source": "discord_reaction",
            "article_id": article_id,
            "message_id": str(message_id),
            "user_id": str(user_id),
            "emoji": emoji,
            "rating": rating,
            "message_content": str(message_content or ""),
            "occurred_at": now,
            "incorporated_at": None,
        }
    )
    state["updated_at"] = now
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, state_path)
    return True
