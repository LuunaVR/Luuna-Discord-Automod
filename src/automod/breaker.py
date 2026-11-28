"""Per server circuit breaker for unusual detection activity.

A burst of newly flagged users suggests a detection problem or an attack on the rules,
so destructive automatic intervention is suspended for that server. The breaker state
is stored in the database, survives restarts, and never closes just because the time
window passed. Only a deliberate recheck, after the owner has looked, closes it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Final

# (distinct users flagged, within this many seconds)
DEFAULT_THRESHOLDS: Final[tuple[tuple[int, int], ...]] = ((3, 300), (5, 3600), (10, 86400))
_KEEP_SECONDS = 2 * 86400


@dataclass(frozen=True, slots=True)
class BreakerState:
    is_open: bool
    reason: str | None = None
    opened_at: int | None = None
    owner_notified: bool = False


class CircuitBreaker:
    def __init__(self, conn: sqlite3.Connection, thresholds: tuple[tuple[int, int], ...] = DEFAULT_THRESHOLDS) -> None:
        self._conn = conn
        self._explicit = thresholds != DEFAULT_THRESHOLDS  # a caller that passes its own tiers is not overridden
        self._thresholds = thresholds
        self.reload()

    BOUNDS: Final = (1, 100)  # how many people may be flagged in a window before it trips

    def reload(self) -> None:
        """Re-read thresholds edited from the maintainer console. Applies immediately."""
        if self._explicit:
            return
        overrides = {
            r["tier"]: r["count"]
            for r in self._conn.execute("SELECT tier, count FROM limit_overrides WHERE kind = 'breaker' AND scope = 'guild'")
        }
        self._thresholds = tuple(
            (min(max(overrides.get(i, users), self.BOUNDS[0]), self.BOUNDS[1]), seconds)
            for i, (users, seconds) in enumerate(DEFAULT_THRESHOLDS)
        )

    def thresholds(self) -> tuple[tuple[int, int], ...]:
        return self._thresholds

    def set_thresholds(self, counts: list[int]) -> None:
        if len(counts) != len(DEFAULT_THRESHOLDS):
            raise ValueError("wrong number of values")
        low, high = self.BOUNDS
        for value in counts:
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"values must be whole numbers from {low} to {high}")
        for i, ((default, _), value) in enumerate(zip(DEFAULT_THRESHOLDS, counts)):
            if value == default:
                self._conn.execute("DELETE FROM limit_overrides WHERE kind = 'breaker' AND scope = 'guild' AND tier = ?", (i,))
            else:
                self._conn.execute(
                    "INSERT INTO limit_overrides (kind, scope, tier, count) VALUES ('breaker', 'guild', ?, ?) "
                    "ON CONFLICT (kind, scope, tier) DO UPDATE SET count = excluded.count",
                    (i, value),
                )
        self.reload()

    def reset_thresholds(self) -> None:
        self._conn.execute("DELETE FROM limit_overrides WHERE kind = 'breaker'")
        self.reload()

    def state(self, guild_id: int) -> BreakerState:
        row = self._conn.execute("SELECT * FROM breaker WHERE guild_id = ?", (guild_id,)).fetchone()
        if row is None or row["state"] != "open":
            return BreakerState(False)
        return BreakerState(True, row["reason"], row["opened_at"], row["notified_at"] is not None)

    def is_open(self, guild_id: int) -> bool:
        return self.state(guild_id).is_open

    def record_flag(self, guild_id: int, user_id: int, now: int) -> BreakerState:
        """Record a newly flagged user. Opens the breaker if a threshold is reached.

        Called before any destructive action, so the flag that crosses a threshold is
        itself held back for review.
        """
        self._conn.execute(
            "INSERT OR IGNORE INTO breaker_flags (guild_id, user_id, flagged_at) VALUES (?, ?, ?)",
            (guild_id, user_id, now),
        )
        self._conn.execute("DELETE FROM breaker_flags WHERE guild_id = ? AND flagged_at < ?", (guild_id, now - _KEEP_SECONDS))
        current = self.state(guild_id)
        if current.is_open:
            return current
        for users, seconds in self._thresholds:
            count = self._conn.execute(
                "SELECT COUNT(DISTINCT user_id) AS n FROM breaker_flags WHERE guild_id = ? AND flagged_at > ?",
                (guild_id, now - seconds),
            ).fetchone()["n"]
            if count >= users:
                reason = f"{count} users flagged within {_describe(seconds)}"
                self._conn.execute(
                    "INSERT INTO breaker (guild_id, state, reason, opened_at) VALUES (?, 'open', ?, ?) "
                    "ON CONFLICT (guild_id) DO UPDATE SET state = 'open', reason = excluded.reason, "
                    "opened_at = excluded.opened_at, notified_at = NULL",
                    (guild_id, reason, now),
                )
                return self.state(guild_id)
        return BreakerState(False)

    def trip(self, guild_id: int, reason: str, now: int) -> bool:
        """Open the breaker for a stated reason, for example when an action limit keeps being hit.

        Returns True if this opened it. An already open breaker keeps its original reason.
        """
        if self.is_open(guild_id):
            return False
        self._conn.execute(
            "INSERT INTO breaker (guild_id, state, reason, opened_at) VALUES (?, 'open', ?, ?) "
            "ON CONFLICT (guild_id) DO UPDATE SET state = 'open', reason = excluded.reason, "
            "opened_at = excluded.opened_at, notified_at = NULL",
            (guild_id, reason[:200], now),
        )
        return True

    def mark_owner_notified(self, guild_id: int, now: int) -> bool:
        """Returns True once, so the owner is told about a trip a single time."""
        cursor = self._conn.execute(
            "UPDATE breaker SET notified_at = ? WHERE guild_id = ? AND state = 'open' AND notified_at IS NULL",
            (now, guild_id),
        )
        return cursor.rowcount == 1

    def close_after_recheck(self, guild_id: int, *, healthy: bool) -> bool:
        """Close the breaker. Only the deliberate Recheck workflow calls this, and only when checks pass."""
        if not healthy:
            return False
        self._conn.execute(
            "UPDATE breaker SET state = 'closed', reason = NULL, opened_at = NULL WHERE guild_id = ?", (guild_id,)
        )
        # Start counting from zero so the same burst cannot immediately trip it again.
        self._conn.execute("DELETE FROM breaker_flags WHERE guild_id = ?", (guild_id,))
        return True


def _describe(seconds: int) -> str:
    if seconds % 86400 == 0:
        n = seconds // 86400
        return f"{n} day" + ("s" if n != 1 else "")
    if seconds % 3600 == 0:
        n = seconds // 3600
        return f"{n} hour" + ("s" if n != 1 else "")
    return f"{seconds // 60} minutes"
