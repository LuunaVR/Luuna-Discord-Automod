"""Scheduled data upkeep: backups and evidence retention."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import db

BACKUP_PREFIX = "automod-"
BACKUP_SUFFIX = ".db"


def create_backup(conn: sqlite3.Connection, directory: str | Path, now: datetime | None = None, label: str = "") -> Path:
    """A consistent online backup. Safe while the application is writing, WAL included."""
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    moment = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    safe_label = "".join(ch for ch in label if ch.isalnum() or ch in "-_")[:30]
    target = folder / f"{BACKUP_PREFIX}{moment}{('-' + safe_label) if safe_label else ''}{BACKUP_SUFFIX}"
    db.backup(conn, target)
    try:
        os.chmod(target, 0o600)  # moderation evidence is private
    except OSError:
        pass
    return target


def rotate_backups(directory: str | Path, keep: int) -> list[Path]:
    """Delete the oldest backups beyond ``keep``. Only files this module created are ever removed."""
    folder = Path(directory)
    if not folder.is_dir():
        return []
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.name.startswith(BACKUP_PREFIX) and p.name.endswith(BACKUP_SUFFIX))
    doomed = files[: max(0, len(files) - keep)]
    for path in doomed:
        path.unlink()
    return doomed


def purge_resolved_cases(conn: sqlite3.Connection, older_than: int) -> int:
    """Delete resolved cases and everything attached to them once past the retention window.

    Open cases are never touched, however old. Returns how many cases were removed.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        doomed = "SELECT guild_id, case_id FROM cases WHERE status = 'resolved' AND resolved_at < ?"
        for table in ("case_evidence", "case_events", "case_messages", "removed_messages", "restrictions", "operations", "reminders"):
            conn.execute(
                f"DELETE FROM {table} WHERE (guild_id, case_id) IN ({doomed})", (older_than,)  # table names are fixed above
            )
        removed = conn.execute("DELETE FROM cases WHERE status = 'resolved' AND resolved_at < ?", (older_than,)).rowcount
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return removed
