"""Persistence for moderation cases.

Every query is scoped by guild id and uses bound parameters. State changes that must
not race (claiming a resolution, sending a reminder) are single compare and set
statements, so exactly one caller wins.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from typing import Any

from .detection import Detection
from .models import (
    Action,
    Case,
    CaseStatus,
    Evidence,
    OpState,
    Recorded,
    RestrictionState,
    Stats,
)


@contextmanager
def _transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _case(row: sqlite3.Row) -> Case:
    def action(value: str | None) -> Action | None:
        return Action(value) if value else None

    return Case(
        guild_id=row["guild_id"],
        case_id=row["case_id"],
        user_id=row["user_id"],
        channel_id=row["channel_id"],
        message_id=row["message_id"],
        status=CaseStatus(row["status"]),
        category=row["category"],
        rule=row["rule"],
        rules_version=row["rules_version"],
        detection=json.loads(row["detection_json"]),
        suggested_action=Action(row["suggested_action"]),
        account_created_at=row["account_created_at"],
        joined_at=row["joined_at"],
        known_message_count=row["known_message_count"],
        original_content=row["original_content"],
        attachments=json.loads(row["attachments_json"]),
        initial_actions=json.loads(row["initial_actions_json"]),
        review_channel_id=row["review_channel_id"],
        review_message_id=row["review_message_id"],
        detected_at=row["detected_at"],
        version=row["version"],
        claimed_by=row["claimed_by"],
        claimed_action=action(row["claimed_action"]),
        claimed_reason=row["claimed_reason"],
        claimed_at=row["claimed_at"],
        resolved_at=row["resolved_at"],
        action_taken=action(row["action_taken"]),
        resolution_method=row["resolution_method"],
        resolved_by=row["resolved_by"],
        moderator_reason=row["moderator_reason"],
        notification=json.loads(row["notification_json"]) if row["notification_json"] else None,
        is_test=bool(row["is_test"]),
    )


class CaseStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # Reads. Every lookup takes the guild id, so one server can never read another's cases.
    def get(self, guild_id: int, case_id: int) -> Case | None:
        row = self._conn.execute(
            "SELECT * FROM cases WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
        ).fetchone()
        return _case(row) if row else None

    def reported_since(self, guild_id: int, min_message_id: int) -> set[tuple[int, int]]:
        """(channel id, message id) of every message that already belongs to a case, from a message id onward."""
        rows = self._conn.execute(
            "SELECT channel_id, message_id FROM case_evidence WHERE guild_id = ? AND message_id >= ?", (guild_id, min_message_id)
        )
        return {(r["channel_id"], r["message_id"]) for r in rows}

    def open_case_user_ids(self, guild_id: int) -> set[int]:
        rows = self._conn.execute("SELECT DISTINCT user_id FROM cases WHERE guild_id = ? AND status != 'resolved'", (guild_id,))
        return {r["user_id"] for r in rows}

    def open_case_for_user(self, guild_id: int, user_id: int) -> Case | None:
        row = self._conn.execute(
            "SELECT * FROM cases WHERE guild_id = ? AND user_id = ? AND status != 'resolved'", (guild_id, user_id)
        ).fetchone()
        return _case(row) if row else None

    def list_open(self, guild_id: int) -> list[Case]:
        rows = self._conn.execute(
            "SELECT * FROM cases WHERE guild_id = ? AND status != 'resolved' ORDER BY detected_at", (guild_id,)
        )
        return [_case(r) for r in rows]

    def stalled_resolutions(self, older_than: int) -> list[Case]:
        """Cases whose claimed resolution never finished, for recovery after a crash."""
        rows = self._conn.execute(
            "SELECT * FROM cases WHERE status = 'resolving' AND claimed_at <= ?", (older_than,)
        )
        return [_case(r) for r in rows]

    def evidence(self, guild_id: int, case_id: int) -> list[Evidence]:
        rows = self._conn.execute(
            "SELECT * FROM case_evidence WHERE guild_id = ? AND case_id = ? ORDER BY seq", (guild_id, case_id)
        )
        return [
            Evidence(
                r["seq"], r["channel_id"], r["message_id"], r["content"],
                json.loads(r["attachments_json"]), json.loads(r["detection_json"]), r["added_at"],
            )
            for r in rows
        ]

    def stats(self, guild_id: int) -> Stats:
        row = self._conn.execute(
            "SELECT SUM(status != 'resolved') AS pending, SUM(status = 'resolved') AS resolved, "
            "SUM(action_taken = 'FALSE POSITIVE') AS fp FROM cases WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()
        return Stats(int(row["pending"] or 0), int(row["resolved"] or 0), int(row["fp"] or 0))

    # Creating cases.
    def record_detection(
        self,
        *,
        guild_id: int,
        user_id: int,
        channel_id: int,
        message_id: int,
        detection: Detection,
        content: str,
        attachments: list[dict[str, Any]],
        account_created_at: int | None,
        joined_at: int | None,
        known_message_count: int | None,
        now: int,
        is_test: bool = False,
    ) -> Recorded:
        """Create a case, or attach the evidence to the case it belongs to.

        The same message never creates two cases, and a user never has two open cases.
        """
        detection_json = _dumps(detection.to_dict())
        with _transaction(self._conn):
            same_message = self._conn.execute(
                "SELECT case_id FROM cases WHERE guild_id = ? AND channel_id = ? AND message_id = ?",
                (guild_id, channel_id, message_id),
            ).fetchone()
            if same_message:
                case_id = same_message["case_id"]
                if self._has_content(guild_id, case_id, message_id, content):
                    return Recorded(self._require(guild_id, case_id), "duplicate")
                self._add_evidence(guild_id, case_id, channel_id, message_id, content, attachments, detection_json, now)
                self._event(guild_id, case_id, "edited", {"message_id": message_id}, now)
                return Recorded(self._require(guild_id, case_id), "attached")

            open_case = self._conn.execute(
                "SELECT case_id FROM cases WHERE guild_id = ? AND user_id = ? AND status != 'resolved'",
                (guild_id, user_id),
            ).fetchone()
            if open_case:
                case_id = open_case["case_id"]
                self._add_evidence(guild_id, case_id, channel_id, message_id, content, attachments, detection_json, now)
                self._event(guild_id, case_id, "evidence_added", {"message_id": message_id}, now)
                return Recorded(self._require(guild_id, case_id), "attached")

            case_id = self._conn.execute(
                "SELECT COALESCE(MAX(case_id), 0) + 1 AS n FROM cases WHERE guild_id = ?", (guild_id,)
            ).fetchone()["n"]
            self._conn.execute(
                "INSERT INTO cases (guild_id, case_id, user_id, channel_id, message_id, status, category, rule, "
                "rules_version, detection_json, suggested_action, account_created_at, joined_at, known_message_count, "
                "original_content, attachments_json, detected_at, is_test) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    guild_id, case_id, user_id, channel_id, message_id, detection.category, detection.rule,
                    detection.rules_version, detection_json, detection.suggested_action.value,
                    account_created_at, joined_at, known_message_count, content, _dumps(attachments), now, int(is_test),
                ),
            )
            self._add_evidence(guild_id, case_id, channel_id, message_id, content, attachments, detection_json, now)
            self._event(guild_id, case_id, "created", {"rule": detection.rule}, now)
            return Recorded(self._require(guild_id, case_id), "created")

    def _require(self, guild_id: int, case_id: int) -> Case:
        case = self.get(guild_id, case_id)
        assert case is not None
        return case

    def _has_content(self, guild_id: int, case_id: int, message_id: int, content: str) -> bool:
        row = self._conn.execute(
            "SELECT content FROM case_evidence WHERE guild_id = ? AND case_id = ? AND message_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (guild_id, case_id, message_id),
        ).fetchone()
        return row is not None and row["content"] == content

    def _add_evidence(self, guild_id, case_id, channel_id, message_id, content, attachments, detection_json, now) -> None:
        seq = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM case_evidence WHERE guild_id = ? AND case_id = ?",
            (guild_id, case_id),
        ).fetchone()["n"]
        self._conn.execute(
            "INSERT INTO case_evidence (guild_id, case_id, seq, channel_id, message_id, content, attachments_json, "
            "detection_json, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, case_id, seq, channel_id, message_id, content, _dumps(attachments), detection_json, now),
        )

    def _event(self, guild_id: int, case_id: int, kind: str, detail: Mapping[str, Any], now: int) -> None:
        self._conn.execute(
            "INSERT INTO case_events (guild_id, case_id, kind, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, case_id, kind, _dumps(dict(detail)), now),
        )

    def add_event(self, guild_id: int, case_id: int, kind: str, detail: Mapping[str, Any], now: int) -> None:
        self._event(guild_id, case_id, kind, detail, now)

    MAX_TRACKED_MESSAGES = 200

    def track_message(self, guild_id: int, case_id: int, channel_id: int, message_id: int) -> None:
        """Remember a message from someone with an open case, so it can be removed if they are kicked or banned."""
        count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM case_messages WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
        ).fetchone()["n"]
        if count < self.MAX_TRACKED_MESSAGES:
            self._conn.execute(
                "INSERT OR IGNORE INTO case_messages (guild_id, case_id, channel_id, message_id) VALUES (?, ?, ?, ?)",
                (guild_id, case_id, channel_id, message_id),
            )

    def incomplete_cleanups(self) -> list[tuple[int, int]]:
        """Resolved cases whose message removal was cut short by a rate limit and has not finished since."""
        rows = self._conn.execute(
            "SELECT DISTINCT e.guild_id, e.case_id FROM case_events e WHERE e.kind = 'messages_removal_incomplete' "
            "AND NOT EXISTS (SELECT 1 FROM case_events f WHERE f.guild_id = e.guild_id AND f.case_id = e.case_id "
            "AND f.kind = 'messages_removal_complete' AND f.event_id > e.event_id)"
        )
        return [(r["guild_id"], r["case_id"]) for r in rows]

    def mark_removed(self, guild_id: int, case_id: int, message_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO removed_messages (guild_id, case_id, message_id) VALUES (?, ?, ?)",
            (guild_id, case_id, message_id),
        )

    def unremoved_messages(self, guild_id: int, case_id: int) -> list[tuple[int, int]]:
        """Tracked messages that have not been removed yet, so a limited cleanup resumes instead of starting over."""
        done = {
            r["message_id"]
            for r in self._conn.execute(
                "SELECT message_id FROM removed_messages WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
            )
        }
        return [(c, m) for c, m in self.tracked_messages(guild_id, case_id) if m not in done]

    def tracked_messages(self, guild_id: int, case_id: int) -> list[tuple[int, int]]:
        """(channel id, message id) of the evidence and every tracked message for a case, without duplicates."""
        rows = self._conn.execute(
            "SELECT channel_id, message_id FROM case_messages WHERE guild_id = ? AND case_id = ? "
            "UNION SELECT channel_id, message_id FROM case_evidence WHERE guild_id = ? AND case_id = ? "
            "ORDER BY 2",
            (guild_id, case_id, guild_id, case_id),
        )
        return [(r["channel_id"], r["message_id"]) for r in rows]

    def events(self, guild_id: int, case_id: int) -> list[tuple[str, dict[str, Any]]]:
        rows = self._conn.execute(
            "SELECT kind, detail_json FROM case_events WHERE guild_id = ? AND case_id = ? ORDER BY event_id",
            (guild_id, case_id),
        )
        return [(r["kind"], json.loads(r["detail_json"])) for r in rows]

    def record_initial_actions(self, guild_id: int, case_id: int, actions: list[dict[str, Any]]) -> None:
        self._conn.execute(
            "UPDATE cases SET initial_actions_json = ? WHERE guild_id = ? AND case_id = ?",
            (_dumps(actions), guild_id, case_id),
        )

    def set_review_message(self, guild_id: int, case_id: int, channel_id: int, message_id: int) -> None:
        self._conn.execute(
            "UPDATE cases SET review_channel_id = ?, review_message_id = ? WHERE guild_id = ? AND case_id = ?",
            (channel_id, message_id, guild_id, case_id),
        )

    # Resolution. A case moves pending -> resolving -> resolved, or back to pending on a clean failure.
    def claim_resolution(
        self, guild_id: int, case_id: int, moderator_id: int, action: Action, reason: str | None, now: int
    ) -> bool:
        """Claim the right to resolve. Exactly one concurrent caller gets True."""
        cursor = self._conn.execute(
            "UPDATE cases SET status = 'resolving', claimed_by = ?, claimed_action = ?, claimed_reason = ?, "
            "claimed_at = ?, version = version + 1 WHERE guild_id = ? AND case_id = ? AND status = 'pending'",
            (moderator_id, action.value, reason, now, guild_id, case_id),
        )
        return cursor.rowcount == 1

    def finalize_resolution(
        self,
        guild_id: int,
        case_id: int,
        *,
        action_taken: Action,
        method: str,
        resolved_by: int | None,
        reason: str | None,
        notification: Mapping[str, Any] | None,
        now: int,
    ) -> bool:
        cursor = self._conn.execute(
            "UPDATE cases SET status = 'resolved', action_taken = ?, resolution_method = ?, resolved_by = ?, "
            "moderator_reason = ?, notification_json = ?, resolved_at = ?, version = version + 1 "
            "WHERE guild_id = ? AND case_id = ? AND status = 'resolving'",
            (
                action_taken.value, method, resolved_by, reason,
                _dumps(dict(notification)) if notification is not None else None, now, guild_id, case_id,
            ),
        )
        return cursor.rowcount == 1

    def abort_resolution(self, guild_id: int, case_id: int) -> bool:
        """Return a claimed case to pending after a clean failure so it can be reviewed again."""
        cursor = self._conn.execute(
            "UPDATE cases SET status = 'pending', claimed_by = NULL, claimed_action = NULL, claimed_reason = NULL, "
            "claimed_at = NULL, version = version + 1 WHERE guild_id = ? AND case_id = ? AND status = 'resolving'",
            (guild_id, case_id),
        )
        return cursor.rowcount == 1

    def resolve_external(
        self,
        guild_id: int,
        case_id: int,
        *,
        action_taken: Action,
        resolved_by: int | None,
        reason: str | None,
        method: str,
        now: int,
    ) -> bool:
        """Resolve a pending case for an action that happened outside the review interface."""
        cursor = self._conn.execute(
            "UPDATE cases SET status = 'resolved', action_taken = ?, resolution_method = ?, resolved_by = ?, "
            "moderator_reason = ?, resolved_at = ?, version = version + 1 "
            "WHERE guild_id = ? AND case_id = ? AND status = 'pending'",
            (action_taken.value, method, resolved_by, reason, now, guild_id, case_id),
        )
        return cursor.rowcount == 1

    # Restrictions we imposed.
    def set_restriction(self, guild_id: int, case_id: int, role_id: int, state: RestrictionState, now: int) -> None:
        self._conn.execute(
            "INSERT INTO restrictions (guild_id, case_id, kind, role_id, state, updated_at) VALUES (?, ?, 'mute', ?, ?, ?) "
            "ON CONFLICT (guild_id, case_id, kind) DO UPDATE SET role_id = excluded.role_id, state = excluded.state, "
            "updated_at = excluded.updated_at",
            (guild_id, case_id, role_id, state.value, now),
        )

    def restriction(self, guild_id: int, case_id: int) -> tuple[int, RestrictionState] | None:
        row = self._conn.execute(
            "SELECT role_id, state FROM restrictions WHERE guild_id = ? AND case_id = ? AND kind = 'mute'",
            (guild_id, case_id),
        ).fetchone()
        return (row["role_id"], RestrictionState(row["state"])) if row else None

    def users_with_applied_restriction(self, guild_id: int, user_id: int) -> list[tuple[int, int]]:
        """(case_id, role_id) for open cases where we hold a mute on this user, used when they rejoin."""
        rows = self._conn.execute(
            "SELECT c.case_id, r.role_id FROM cases c JOIN restrictions r ON r.guild_id = c.guild_id AND r.case_id = c.case_id "
            "WHERE c.guild_id = ? AND c.user_id = ? AND c.status != 'resolved' AND r.state IN ('intended', 'applied', 'uncertain')",
            (guild_id, user_id),
        )
        return [(r["case_id"], r["role_id"]) for r in rows]

    # Operation journal.
    def begin_op(self, guild_id: int, case_id: int, kind: str, detail: str, now: int) -> int:
        cursor = self._conn.execute(
            "INSERT INTO operations (guild_id, case_id, kind, state, detail, created_at, updated_at) "
            "VALUES (?, ?, ?, 'intent', ?, ?, ?)",
            (guild_id, case_id, kind, detail[:200], now, now),
        )
        return int(cursor.lastrowid)

    def finish_op(self, op_id: int, state: OpState, detail: str, now: int) -> None:
        self._conn.execute(
            "UPDATE operations SET state = ?, detail = ?, updated_at = ? WHERE op_id = ?",
            (state.value, detail[:200], now, op_id),
        )

    def open_ops(self, guild_id: int, case_id: int) -> list[tuple[int, str, OpState]]:
        rows = self._conn.execute(
            "SELECT op_id, kind, state FROM operations WHERE guild_id = ? AND case_id = ? "
            "AND state IN ('intent', 'uncertain') ORDER BY op_id",
            (guild_id, case_id),
        )
        return [(r["op_id"], r["kind"], OpState(r["state"])) for r in rows]

    def ops(self, guild_id: int, case_id: int) -> list[tuple[str, OpState]]:
        rows = self._conn.execute(
            "SELECT kind, state FROM operations WHERE guild_id = ? AND case_id = ? ORDER BY op_id",
            (guild_id, case_id),
        )
        return [(r["kind"], OpState(r["state"])) for r in rows]

    # Reminders. The slot is claimed before sending, so a restart can skip but never repeat one.
    def schedule_reminders(self, guild_id: int, case_id: int, detected_at: int, offsets: Iterable[int]) -> None:
        for slot, offset in enumerate(offsets, start=1):
            self._conn.execute(
                "INSERT OR IGNORE INTO reminders (guild_id, case_id, slot, due_at) VALUES (?, ?, ?, ?)",
                (guild_id, case_id, slot, detected_at + int(offset)),
            )

    def due_reminders(self, now: int) -> list[tuple[int, int, int]]:
        rows = self._conn.execute(
            "SELECT r.guild_id, r.case_id, r.slot FROM reminders r JOIN cases c "
            "ON c.guild_id = r.guild_id AND c.case_id = r.case_id "
            "WHERE r.sent_at IS NULL AND r.due_at <= ? AND c.status != 'resolved' ORDER BY r.due_at",
            (now,),
        )
        return [(r["guild_id"], r["case_id"], r["slot"]) for r in rows]

    def claim_reminder(self, guild_id: int, case_id: int, slot: int, now: int) -> bool:
        cursor = self._conn.execute(
            "UPDATE reminders SET sent_at = ? WHERE guild_id = ? AND case_id = ? AND slot = ? AND sent_at IS NULL",
            (now, guild_id, case_id, slot),
        )
        return cursor.rowcount == 1
