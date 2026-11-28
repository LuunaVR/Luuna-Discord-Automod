"""Discord snowflake helpers."""

from __future__ import annotations

from datetime import datetime

DISCORD_EPOCH_MS = 1_420_070_400_000


def snowflake_from_datetime(moment: datetime) -> int:
    """Smallest snowflake that could have been created at ``moment`` (UTC)."""
    if moment.tzinfo is None:
        raise ValueError("a timezone aware datetime is required")
    millis = int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS
    return max(millis, 0) << 22


def snowflake_seconds(snowflake: int) -> int:
    """When a Discord id was created. For a user id this is when the account was made, even if they left or were banned."""
    return ((snowflake >> 22) + DISCORD_EPOCH_MS) // 1000
