"""SQLite connection handling and schema migrations.

Every value that comes from Discord or a user is passed as a bound parameter.
Migration scripts are trusted code shipped with the application.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Final


class MigrationError(RuntimeError):
    pass


# Append only. Never edit a released migration, add a new one.
MIGRATIONS: Final[tuple[tuple[int, str], ...]] = (
    (
        1,
        """
        CREATE TABLE author_activity (
            guild_id      INTEGER NOT NULL,
            user_id       INTEGER NOT NULL,
            message_count INTEGER NOT NULL DEFAULT 0 CHECK (message_count >= 0),
            PRIMARY KEY (guild_id, user_id)
        ) WITHOUT ROWID;

        CREATE TABLE guild_scan (
            guild_id      INTEGER PRIMARY KEY,
            lookback_days INTEGER NOT NULL CHECK (lookback_days > 0),
            started_at    INTEGER NOT NULL,
            finished_at   INTEGER
        );

        CREATE TABLE scan_channels (
            guild_id    INTEGER NOT NULL,
            channel_id  INTEGER NOT NULL,
            status      TEXT    NOT NULL CHECK (status IN ('pending', 'running', 'done', 'skipped')),
            boundary_id INTEGER NOT NULL,
            cutoff_id   INTEGER NOT NULL,
            cursor_id   INTEGER,
            high_water  INTEGER NOT NULL,
            counted     INTEGER NOT NULL DEFAULT 0,
            skip_reason TEXT,
            updated_at  INTEGER NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        2,
        """
        CREATE TABLE guild_config (
            guild_id    INTEGER PRIMARY KEY,
            config_json TEXT    NOT NULL,
            updated_at  INTEGER NOT NULL
        );

        -- One row per detection that needed attention. case_id is a per guild sequence.
        CREATE TABLE cases (
            guild_id           INTEGER NOT NULL,
            case_id            INTEGER NOT NULL,
            user_id            INTEGER NOT NULL,
            channel_id         INTEGER NOT NULL,
            message_id         INTEGER NOT NULL,
            status             TEXT    NOT NULL CHECK (status IN ('pending', 'resolving', 'resolved')),
            category           TEXT    NOT NULL,
            rule               TEXT    NOT NULL,
            rules_version      TEXT    NOT NULL,
            detection_json     TEXT    NOT NULL,
            suggested_action   TEXT    NOT NULL,
            account_created_at INTEGER,
            joined_at          INTEGER,
            known_message_count INTEGER,
            original_content   TEXT    NOT NULL,
            attachments_json   TEXT    NOT NULL DEFAULT '[]',
            initial_actions_json TEXT  NOT NULL DEFAULT '[]',
            review_channel_id  INTEGER,
            review_message_id  INTEGER,
            detected_at        INTEGER NOT NULL,
            version            INTEGER NOT NULL DEFAULT 0,
            claimed_by         INTEGER,
            claimed_action     TEXT,
            claimed_reason     TEXT,
            claimed_at         INTEGER,
            resolved_at        INTEGER,
            action_taken       TEXT,
            resolution_method  TEXT,
            resolved_by        INTEGER,
            moderator_reason   TEXT,
            notification_json  TEXT,
            PRIMARY KEY (guild_id, case_id)
        ) WITHOUT ROWID;

        -- At most one open case per user per server. Further evidence attaches to it.
        CREATE UNIQUE INDEX cases_one_open_per_user ON cases (guild_id, user_id) WHERE status != 'resolved';
        -- A gateway event delivered twice can never create a second case for the same message.
        CREATE UNIQUE INDEX cases_one_per_message ON cases (guild_id, channel_id, message_id);
        CREATE UNIQUE INDEX cases_review_message ON cases (guild_id, review_message_id) WHERE review_message_id IS NOT NULL;

        CREATE TABLE case_evidence (
            guild_id        INTEGER NOT NULL,
            case_id         INTEGER NOT NULL,
            seq             INTEGER NOT NULL,
            channel_id      INTEGER NOT NULL,
            message_id      INTEGER NOT NULL,
            content         TEXT    NOT NULL,
            attachments_json TEXT   NOT NULL DEFAULT '[]',
            detection_json  TEXT    NOT NULL,
            added_at        INTEGER NOT NULL,
            PRIMARY KEY (guild_id, case_id, seq),
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        ) WITHOUT ROWID;

        CREATE TABLE case_events (
            event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            case_id     INTEGER NOT NULL,
            kind        TEXT    NOT NULL,
            detail_json TEXT    NOT NULL DEFAULT '{}',
            created_at  INTEGER NOT NULL,
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        );
        CREATE INDEX case_events_by_case ON case_events (guild_id, case_id);

        -- Which restrictions this system imposed, so only those are ever removed.
        CREATE TABLE restrictions (
            guild_id INTEGER NOT NULL,
            case_id  INTEGER NOT NULL,
            kind     TEXT    NOT NULL CHECK (kind IN ('mute')),
            role_id  INTEGER NOT NULL,
            state    TEXT    NOT NULL CHECK (state IN ('intended', 'applied', 'preexisting', 'removed', 'failed', 'uncertain')),
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (guild_id, case_id, kind),
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        ) WITHOUT ROWID;

        -- Intent journal for Discord side effects. Uncertain outcomes are reconciled before any retry.
        CREATE TABLE operations (
            op_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   INTEGER NOT NULL,
            case_id    INTEGER NOT NULL,
            kind       TEXT    NOT NULL,
            state      TEXT    NOT NULL CHECK (state IN ('intent', 'succeeded', 'failed', 'uncertain')),
            detail     TEXT    NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        );
        CREATE INDEX operations_open ON operations (guild_id, case_id) WHERE state IN ('intent', 'uncertain');

        CREATE TABLE reminders (
            guild_id INTEGER NOT NULL,
            case_id  INTEGER NOT NULL,
            slot     INTEGER NOT NULL,
            due_at   INTEGER NOT NULL,
            sent_at  INTEGER,
            PRIMARY KEY (guild_id, case_id, slot),
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        ) WITHOUT ROWID;

        -- Circuit breaker. Opening persists across restarts and only a deliberate recheck closes it.
        CREATE TABLE breaker (
            guild_id    INTEGER PRIMARY KEY,
            state       TEXT    NOT NULL CHECK (state IN ('closed', 'open')),
            reason      TEXT,
            opened_at   INTEGER,
            notified_at INTEGER
        );
        CREATE TABLE breaker_flags (
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            flagged_at INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id, flagged_at)
        ) WITHOUT ROWID;

        CREATE TABLE health (
            guild_id       INTEGER PRIMARY KEY,
            status         TEXT    NOT NULL CHECK (status IN ('healthy', 'degraded', 'unhealthy')),
            report_json    TEXT    NOT NULL,
            checked_at     INTEGER NOT NULL,
            notified_hash  TEXT,
            notified_at    INTEGER
        );
        """,
    ),
    (
        3,
        """
        -- Set the first time a server passes every critical check. Monitoring starts then, not before.
        ALTER TABLE health ADD COLUMN activated_at INTEGER;
        """,
    ),
    (
        4,
        """
        -- Messages a person posted while they had an open case, so they can be removed if they are kicked or banned.
        CREATE TABLE case_messages (
            guild_id   INTEGER NOT NULL,
            case_id    INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, case_id, message_id),
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        5,
        """
        -- Every outbound or destructive action is counted here before it happens, so limits survive restarts.
        CREATE TABLE action_log (
            kind     TEXT    NOT NULL,
            guild_id INTEGER NOT NULL,
            subject  INTEGER NOT NULL DEFAULT 0,
            at       INTEGER NOT NULL
        );
        CREATE INDEX action_log_by_kind ON action_log (kind, at);

        -- Refused actions and permission failures, used to escalate and to back off.
        CREATE TABLE action_denials (
            kind     TEXT    NOT NULL,
            guild_id INTEGER NOT NULL,
            at       INTEGER NOT NULL
        );
        CREATE INDEX action_denials_by_kind ON action_denials (kind, guild_id, at);

        -- A pause on one kind of action after Discord pushes back. The level grows with repeats.
        CREATE TABLE action_backoff (
            kind  TEXT    PRIMARY KEY,
            until INTEGER NOT NULL,
            level INTEGER NOT NULL DEFAULT 1
        );
        """,
    ),
    (
        6,
        """
        -- Messages already removed during a kick or ban cleanup, so a cleanup cut short by a limit can resume where it stopped.
        CREATE TABLE removed_messages (
            guild_id   INTEGER NOT NULL,
            case_id    INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, case_id, message_id),
            FOREIGN KEY (guild_id, case_id) REFERENCES cases (guild_id, case_id)
        ) WITHOUT ROWID;
        """,
    ),
    (
        7,
        """
        -- Limit values changed from the maintainer console. Absent rows mean the built in default applies.
        CREATE TABLE limit_overrides (
            kind  TEXT    NOT NULL,
            scope TEXT    NOT NULL CHECK (scope IN ('guild', 'overall', 'subject')),
            tier  INTEGER NOT NULL CHECK (tier >= 0),
            count INTEGER NOT NULL CHECK (count >= 0),
            PRIMARY KEY (kind, scope, tier)
        ) WITHOUT ROWID;

        -- Extra detection phrases added from the maintainer console, per category.
        CREATE TABLE custom_phrases (
            category TEXT NOT NULL,
            phrase   TEXT NOT NULL,
            PRIMARY KEY (category, phrase)
        ) WITHOUT ROWID;

        -- A record of every setting change made through Discord.
        CREATE TABLE admin_audit (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            at       INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL DEFAULT 0,
            area     TEXT    NOT NULL,
            summary  TEXT    NOT NULL
        );
        """,
    ),
    (
        8,
        """
        -- Application wide switches. The emergency stop lives here so it survives restarts.
        CREATE TABLE app_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        ) WITHOUT ROWID;
        """,
    ),
    (
        9,
        """
        -- A case created from the Test screen. Reviewing it changes nothing for anyone.
        ALTER TABLE cases ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0;
        """,
    ),
)

LATEST_VERSION: Final = MIGRATIONS[-1][0]


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection with durable, safe defaults. Transactions are explicit."""
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    return int(row["v"] or 0)


def min_compatible(conn: sqlite3.Connection) -> int:
    """The lowest application schema version that can safely run on this database."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT MAX(compatible_from) AS v FROM schema_migrations").fetchone()
    return int(row["v"] or 0)


def schema_ok(conn: sqlite3.Connection) -> bool:
    """True when this application can run on the database, whether it is current or newer but compatible."""
    version = current_version(conn)
    return version == LATEST_VERSION or (version > LATEST_VERSION and min_compatible(conn) <= LATEST_VERSION)


def backup(conn: sqlite3.Connection, destination: str | Path) -> None:
    """Consistent online backup. Safe with WAL and active transactions elsewhere."""
    target = sqlite3.connect(str(destination))
    try:
        conn.backup(target)
    finally:
        target.close()


def migrate(conn: sqlite3.Connection, *, backup_to: str | Path | None = None) -> int:
    """Apply pending migrations, each in its own transaction. Returns the new version.

    Migrations are additive by default, so an older application can keep running on a
    database that a newer one has already migrated. That is what makes rolling back a
    failed update safe without discarding any records. A migration that is not backward
    compatible says so with a third value, and an application older than that refuses
    to start rather than guess. If ``backup_to`` is given and a non empty database has
    pending migrations, it is backed up first.
    """
    version = current_version(conn)
    if version > LATEST_VERSION:
        if min_compatible(conn) > LATEST_VERSION:
            raise MigrationError(f"database schema {version} requires a newer application than {LATEST_VERSION}")
        return version  # a newer, backward compatible schema: nothing to do and nothing to undo
    pending = [_normalize(entry) for entry in MIGRATIONS if entry[0] > version]
    if not pending:
        return version
    if backup_to is not None and version > 0:
        backup(conn, backup_to)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now')), "
        "compatible_from INTEGER NOT NULL DEFAULT 0)"
    )
    for number, script, compatible_from in pending:
        try:
            conn.executescript(
                f"BEGIN IMMEDIATE;\n{script}\nINSERT INTO schema_migrations (version, compatible_from) "
                f"VALUES ({int(number)}, {int(compatible_from)});\nCOMMIT;"
            )
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MigrationError(f"migration {number} failed: {type(exc).__name__}") from exc
    return current_version(conn)


def _normalize(entry: tuple) -> tuple[int, str, int]:
    """(version, sql) means additive, so any application from the previous version on can run on it."""
    number, script, *rest = entry
    return number, script, rest[0] if rest else number - 1
