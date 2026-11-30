"""Message activity counts and history scan state.

Only author identifiers are counted. Message content is never read or stored here.

Counting is exactly once by construction. Each channel has a ``boundary_id`` taken
when its scan was set up. The backwards history scan counts messages at or below the
boundary, and live gateway events count messages above it. Scan progress (the counts
and the cursor) is committed in a single transaction, so a restart resumes without
losing or repeating a page.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from .snowflake import snowflake_from_datetime

_REASON = re.compile(r"[a-z_]{1,40}")


@dataclass(frozen=True, slots=True)
class ChannelScan:
    guild_id: int
    channel_id: int
    boundary_id: int
    cutoff_id: int
    cursor_id: int | None  # oldest message id already counted, None before the first page


@dataclass(frozen=True, slots=True)
class Progress:
    pending: int
    running: int
    done: int
    skipped: int
    counted: int
    complete: bool


@contextmanager
def _transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _add(conn: sqlite3.Connection, guild_id: int, user_id: int, amount: int) -> None:
    conn.execute(
        "INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (?, ?, ?) "
        "ON CONFLICT (guild_id, user_id) DO UPDATE SET message_count = message_count + excluded.message_count",
        (guild_id, user_id, amount),
    )


class ActivityStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def ensure_channels(
        self, guild_id: int, channel_ids: Iterable[int], now: datetime, lookback_days: int = 365
    ) -> int:
        """Register channels for scanning. Returns how many were newly added.

        Channels already registered are left alone, so this is safe to call again after
        a restart or when new channels become visible. Adding a channel to a scan that
        had finished reopens it.
        """
        if lookback_days < 1:
            raise ValueError("lookback_days must be positive")
        boundary = snowflake_from_datetime(now)
        cutoff = snowflake_from_datetime(now - timedelta(days=lookback_days))
        stamp = int(now.timestamp())
        added = 0
        with _transaction(self._conn):
            self._conn.execute(
                "INSERT OR IGNORE INTO guild_scan (guild_id, lookback_days, started_at) VALUES (?, ?, ?)",
                (guild_id, lookback_days, stamp),
            )
            for channel_id in channel_ids:
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO scan_channels "
                    "(guild_id, channel_id, status, boundary_id, cutoff_id, high_water, updated_at) "
                    "VALUES (?, ?, 'pending', ?, ?, ?, ?)",
                    (guild_id, channel_id, boundary, cutoff, boundary, stamp),
                )
                added += cursor.rowcount
            if added:
                self._conn.execute("UPDATE guild_scan SET finished_at = NULL WHERE guild_id = ?", (guild_id,))
        return added

    def claim_next(self, guild_id: int, exclude: Iterable[int] = ()) -> ChannelScan | None:
        """Take the next unfinished channel. Channels left running by a crash are resumed."""
        skip = list(exclude)
        marks = ",".join("?" * len(skip))
        clause = f"AND channel_id NOT IN ({marks})" if skip else ""
        with _transaction(self._conn):
            row = self._conn.execute(
                "SELECT channel_id, boundary_id, cutoff_id, cursor_id FROM scan_channels "
                f"WHERE guild_id = ? AND status IN ('pending', 'running') {clause} "
                "ORDER BY channel_id LIMIT 1",
                (guild_id, *skip),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE scan_channels SET status = 'running' WHERE guild_id = ? AND channel_id = ?",
                (guild_id, row["channel_id"]),
            )
        return ChannelScan(guild_id, row["channel_id"], row["boundary_id"], row["cutoff_id"], row["cursor_id"])

    def apply_page(
        self,
        guild_id: int,
        channel_id: int,
        counts: Mapping[int, int],
        oldest_id: int | None,
        finished: bool,
        now: datetime,
    ) -> None:
        """Atomically add a page of author counts, advance the cursor and optionally finish the channel."""
        with _transaction(self._conn):
            row = self._conn.execute(
                "SELECT status, cursor_id FROM scan_channels WHERE guild_id = ? AND channel_id = ?",
                (guild_id, channel_id),
            ).fetchone()
            if row is None or row["status"] not in ("pending", "running"):
                raise ValueError("channel is not being scanned")
            if oldest_id is not None and row["cursor_id"] is not None and oldest_id >= row["cursor_id"]:
                raise ValueError("page does not advance the cursor")
            total = 0
            for user_id, amount in counts.items():
                if amount > 0:
                    _add(self._conn, guild_id, user_id, amount)
                    total += amount
            self._conn.execute(
                "UPDATE scan_channels SET status = ?, cursor_id = COALESCE(?, cursor_id), "
                "counted = counted + ?, updated_at = ? WHERE guild_id = ? AND channel_id = ?",
                ("done" if finished else "running", oldest_id, total, int(now.timestamp()), guild_id, channel_id),
            )

    def mark_skipped(self, guild_id: int, channel_id: int, reason: str, now: datetime) -> None:
        if not _REASON.fullmatch(reason):
            raise ValueError("invalid skip reason")
        self._conn.execute(
            "UPDATE scan_channels SET status = 'skipped', skip_reason = ?, updated_at = ? "
            "WHERE guild_id = ? AND channel_id = ? AND status IN ('pending', 'running')",
            (reason, int(now.timestamp()), guild_id, channel_id),
        )

    def requeue_skipped(self, guild_id: int, reason: str) -> int:
        """Give channels skipped for one reason another turn, after the cause was fixed. Returns how many.

        The scan stays finished while they are counted, because their messages only add to what is already known.
        """
        if not _REASON.fullmatch(reason):
            raise ValueError("invalid skip reason")
        with _transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE scan_channels SET status = 'pending', skip_reason = NULL WHERE guild_id = ? AND status = 'skipped' AND skip_reason = ?",
                (guild_id, reason),
            )
        return cursor.rowcount

    def release(self, guild_id: int, channel_id: int) -> None:
        """Return a claimed channel to the queue after a transient failure."""
        self._conn.execute(
            "UPDATE scan_channels SET status = 'pending' WHERE guild_id = ? AND channel_id = ? AND status = 'running'",
            (guild_id, channel_id),
        )

    def record_live(self, guild_id: int, channel_id: int, message_id: int, user_id: int) -> bool:
        """Count one live message. Returns False if it was ignored.

        A message is counted only when its channel is registered and its id is above the
        channel's high water mark. That makes duplicate gateway deliveries harmless and
        keeps live counting disjoint from the scan, which only covers ids at or below the boundary.
        """
        with _transaction(self._conn):
            row = self._conn.execute(
                "SELECT high_water FROM scan_channels WHERE guild_id = ? AND channel_id = ?",
                (guild_id, channel_id),
            ).fetchone()
            if row is None or message_id <= row["high_water"]:
                return False
            self._conn.execute(
                "UPDATE scan_channels SET high_water = ? WHERE guild_id = ? AND channel_id = ?",
                (message_id, guild_id, channel_id),
            )
            _add(self._conn, guild_id, user_id, 1)
        return True

    def finish_if_complete(self, guild_id: int, now: datetime) -> bool:
        """Mark the guild scan finished once every channel is done or skipped."""
        with _transaction(self._conn):
            row = self._conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(status IN ('pending', 'running')) AS open FROM scan_channels WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            if row["total"] == 0 or row["open"]:
                return False
            self._conn.execute(
                "UPDATE guild_scan SET finished_at = COALESCE(finished_at, ?) WHERE guild_id = ?",
                (int(now.timestamp()), guild_id),
            )
        return True

    def is_complete(self, guild_id: int) -> bool:
        row = self._conn.execute(
            "SELECT finished_at FROM guild_scan WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        return row is not None and row["finished_at"] is not None

    def prior_count(self, guild_id: int, user_id: int, established_at: int) -> int | None:
        """Messages this user is known to have sent, or None when that is not yet known.

        Before the scan finishes, a count is only trusted when it already proves the user
        is established, because the true number could still be higher. A low partial count
        is reported as unknown, never as a new member.
        """
        row = self._conn.execute(
            "SELECT message_count FROM author_activity WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
        count = int(row["message_count"]) if row else 0
        if self.is_complete(guild_id) or count >= established_at:
            return count
        return None

    def registered_channels(self, guild_id: int) -> list[tuple[int, int]]:
        """(channel id, high water mark) for channels whose history scan has finished, for catching up after downtime."""
        rows = self._conn.execute(
            "SELECT channel_id, high_water FROM scan_channels WHERE guild_id = ? AND status = 'done' ORDER BY channel_id",
            (guild_id,),
        )
        return [(r["channel_id"], r["high_water"]) for r in rows]

    def has_scan(self, guild_id: int) -> bool:
        return self._conn.execute("SELECT 1 FROM guild_scan WHERE guild_id = ?", (guild_id,)).fetchone() is not None

    def known_channels(self, guild_id: int) -> set[int]:
        rows = self._conn.execute("SELECT channel_id FROM scan_channels WHERE guild_id = ?", (guild_id,))
        return {r["channel_id"] for r in rows}

    def progress(self, guild_id: int) -> Progress:
        rows = {
            r["status"]: (r["n"], r["c"])
            for r in self._conn.execute(
                "SELECT status, COUNT(*) AS n, SUM(counted) AS c FROM scan_channels WHERE guild_id = ? GROUP BY status",
                (guild_id,),
            )
        }
        return Progress(
            pending=rows.get("pending", (0, 0))[0],
            running=rows.get("running", (0, 0))[0],
            done=rows.get("done", (0, 0))[0],
            skipped=rows.get("skipped", (0, 0))[0],
            counted=sum(int(c or 0) for _, c in rows.values()),
            complete=self.is_complete(guild_id),
        )
