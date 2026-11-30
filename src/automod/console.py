"""Maintainer console: settings that can be changed without restarting, and the logs.

This is the logic only. The Discord screens live in ``console_ui``. Everything here is
for the application maintainer, who is set in the environment and is not the same
person as a server owner. Nothing here can read or change credentials, and every change
is bounded and recorded in the audit trail.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db, detection
from .breaker import DEFAULT_THRESHOLDS, CircuitBreaker
from .config import ConfigStore
from .detection import CUSTOM_CATEGORIES, MAX_CUSTOM_PHRASES, normalize_phrase, validate_phrase
from .health import HealthStore
from .ratelimit import ActionGuard

LOG_TAIL_BYTES = 512 * 1024
LOG_LINE_CHARS = 150
LOG_PAGE_LINES = 10
LOG_LEVELS = {"all": None, "warnings": {"WARNING", "ERROR", "CRITICAL"}, "errors": {"ERROR", "CRITICAL"}}
MAX_PHRASE_INPUT = 4000

CATEGORY_LABELS = {
    "offer": "Commission Offers",
    "promo": "Promotions and Discounts",
    "pricing": "Pricing",
    "dm": "Direct Message Requests",
    "prompt": "Questions Aimed at Readers",
    "showcase": "Showing Their Own Art",
    "pointer": "Profile and Link Pointers",
    "asset": "Art Terms",
    "request": "Asking for Art (Not an Ad)",
    "discussion": "Talking About Art They Received",
    "report": "Reporting or Quoting Spam",
    "allow": "Always Allow",
}
CATEGORY_HELP = {
    "offer": "The author is selling or booking commissions, for example my commissions are open. Newcomers matching this are reported and deleted.",
    "promo": "Discounts and offers, for example black friday sale.",
    "pricing": "Prices, for example prices start at.",
    "dm": "Asking people to message them, for example dm me.",
    "prompt": "Rhetorical questions aimed at readers, for example need a new avatar.",
    "showcase": "Presenting their own artwork, for example check out my new art.",
    "pointer": "Sending people to a profile or link, for example link in my bio.",
    "asset": "Art related words that make a message about art services.",
    "request": "Wording that means the author wants art, not sells it. Stops a detection.",
    "discussion": "Wording about art someone already received. Stops a detection.",
    "report": "Wording from someone reporting spam. Limits a detection to a review.",
    "allow": "Any message containing one of these is never judged. Use it to stop a false positive.",
}
KIND_LABELS = {
    "delete_message": "Message Deletion", "ban": "Ban", "kick": "Kick", "role_change": "Mute and Unmute",
    "dm": "Direct Message", "post": "Posted or Edited Message", "owner_notice": "Owner Notice",
    "lookup": "Member and Ban Lookups", "history": "Message History Reads", "review_submit": "Review Submissions", "admin_reply": "Direct Message Replies",
    "interaction": "Button and Form Clicks", "breaker": "Flag Breaker",
}
SCOPE_LABELS = {"guild": "Per Server", "overall": "All Servers", "subject": "Per Person"}
WINDOWS = {300: "5 minutes", 60: "minute", 600: "10 minutes", 3600: "hour", 86400: "day"}


@dataclass(frozen=True, slots=True)
class Outcome:
    ok: bool
    message: str


@dataclass(frozen=True, slots=True)
class LimitLine:
    label: str  # for example "Per Server, per 10 minutes"
    count: int
    default: int
    low: int
    high: int


@dataclass(frozen=True, slots=True)
class LogPage:
    lines: list[str]
    page: int
    has_older: bool
    has_newer: bool


@dataclass(frozen=True, slots=True)
class AuditEntry:
    at: int
    actor_id: int
    guild_id: int
    area: str
    summary: str


@dataclass(frozen=True, slots=True)
class Status:
    version: str
    schema: int
    uptime_seconds: int
    configured_servers: int
    active_servers: int
    breaker_open: int
    paused: list[tuple[str, int]]
    backups: int
    newest_backup_age: int | None
    log_bytes: int
    database_bytes: int
    queued_notices: int
    updater: dict[str, Any] | None
    stopped: bool = False


def record_audit(conn: sqlite3.Connection, now: int, actor_id: int, area: str, summary: str, guild_id: int = 0) -> None:
    conn.execute(
        "INSERT INTO admin_audit (at, actor_id, guild_id, area, summary) VALUES (?, ?, ?, ?, ?)",
        (now, actor_id, guild_id, area[:40], summary[:300]),
    )


class Console:
    def __init__(
        self,
        conn: sqlite3.Connection,
        guard: ActionGuard,
        breaker: CircuitBreaker,
        *,
        data_dir: Path,
        version: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._conn = conn
        self._guard = guard
        self._breaker = breaker
        self._data_dir = Path(data_dir)
        self._version = version
        self._clock = clock
        self._started = int(clock())

    def now(self) -> int:
        return int(self._clock())

    # Detection phrases.
    def load_phrases(self) -> None:
        """Apply the stored phrases to the live engine. Called at startup."""
        detection.set_custom_phrases(self._all_phrases())

    def _all_phrases(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for row in self._conn.execute("SELECT category, phrase FROM custom_phrases ORDER BY category, phrase"):
            out.setdefault(row["category"], []).append(row["phrase"])
        return out

    def phrase_counts(self) -> dict[str, int]:
        return {category: len(phrases) for category, phrases in self._all_phrases().items()}

    def phrases(self, category: str) -> list[str]:
        if category not in CUSTOM_CATEGORIES:
            raise ValueError("unknown category")
        return self._all_phrases().get(category, [])

    def save_phrases(self, actor_id: int, category: str, raw: str) -> Outcome:
        """Replace one category's phrases from text with one phrase per line. All or nothing."""
        if category not in CUSTOM_CATEGORIES:
            return Outcome(False, "That category is not available.")
        if len(raw) > MAX_PHRASE_INPUT:
            return Outcome(False, f"Keep it under {MAX_PHRASE_INPUT} characters.")
        phrases: list[str] = []
        problems: list[str] = []
        for number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            error = validate_phrase(line)
            if error:
                problems.append(f"Line {number}: {error}")
                continue
            phrase = normalize_phrase(line)
            if phrase not in phrases:
                phrases.append(phrase)
        if len(phrases) > MAX_CUSTOM_PHRASES:
            problems.append(f"At most {MAX_CUSTOM_PHRASES} phrases per category.")
        if problems:
            return Outcome(False, " ".join(problems[:4]) + (f" And {len(problems) - 4} more." if len(problems) > 4 else ""))
        before = set(self.phrases(category))
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM custom_phrases WHERE category = ?", (category,))
            for phrase in phrases:
                self._conn.execute("INSERT INTO custom_phrases (category, phrase) VALUES (?, ?)", (category, phrase))
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        detection.set_custom_phrases(self._all_phrases())  # live at once, no restart
        added, removed = len(set(phrases) - before), len(before - set(phrases))
        record_audit(self._conn, self.now(), actor_id, "Rules", f"{CATEGORY_LABELS[category]}: {added} added, {removed} removed")
        return Outcome(True, f"Saved {len(phrases)} phrase{'s' if len(phrases) != 1 else ''}. It applies immediately.")

    # Limits.
    def limit_kinds(self) -> list[str]:
        return [*self._guard.kinds(), "breaker"]

    def limit_lines(self, kind: str) -> list[LimitLine]:
        if kind == "breaker":
            return [
                LimitLine(f"People flagged within {WINDOWS[seconds]}", users, default, 1, 100)
                for (users, seconds), (default, _) in zip(self._breaker.thresholds(), DEFAULT_THRESHOLDS)
            ]
        return [
            LimitLine(f"{SCOPE_LABELS[row.scope]}, per {WINDOWS.get(row.seconds, str(row.seconds) + ' seconds')}",
                      row.count, row.default, 0, row.ceiling)
            for row in self._guard.rows(kind)
        ]

    def save_limits(self, actor_id: int, kind: str, raw: list[str]) -> Outcome:
        if kind not in self.limit_kinds():
            return Outcome(False, "That action is not available.")
        values: list[int] = []
        for text in raw:
            text = text.strip()
            if not text.isdigit() or len(text) > 6:
                return Outcome(False, "Every value must be a whole number.")
            values.append(int(text))
        before = [line.count for line in self.limit_lines(kind)]
        try:
            if kind == "breaker":
                self._breaker.set_thresholds(values)
            else:
                self._guard.set_limits(kind, values)
        except ValueError as exc:
            return Outcome(False, str(exc).capitalize() + ".")
        if values != before:
            record_audit(self._conn, self.now(), actor_id, "Limits", f"{KIND_LABELS[kind]}: {before} to {values}")
        return Outcome(True, "Saved. It applies immediately.")

    def reset_limits(self, actor_id: int, kind: str) -> Outcome:
        if kind not in self.limit_kinds():
            return Outcome(False, "That action is not available.")
        if kind == "breaker":
            self._breaker.reset_thresholds()
        else:
            self._guard.reset(kind)
        record_audit(self._conn, self.now(), actor_id, "Limits", f"{KIND_LABELS[kind]}: reset to defaults")
        return Outcome(True, "Reset to the defaults. It applies immediately.")

    # Emergency stop.
    def stopped(self) -> bool:
        return self._guard.is_paused()

    def set_stopped(self, actor_id: int, stopped: bool) -> Outcome:
        """Halt, or resume, everything the bot does. Reading messages and this console keep working."""
        if stopped == self._guard.is_paused():
            return Outcome(True, "Already stopped." if stopped else "Already running.")
        self._guard.set_paused(stopped)
        record_audit(self._conn, self.now(), actor_id, "Emergency Stop", "Stopped" if stopped else "Resumed")
        return Outcome(True, "Stopped. Nothing is judged, deleted, posted, or sent until you resume." if stopped else "Resumed.")

    # Logs and history.
    def _log_files(self) -> list[Path]:
        folder = self._data_dir / "logs"
        return [folder / "automod.log", folder / "automod.log.1"]

    def log_path(self) -> Path:
        return self._log_files()[0]

    def read_log(self, level: str = "all", page: int = 0) -> LogPage:
        """Recent log lines, newest first. Lines are already redacted and cleaned when written."""
        wanted = LOG_LEVELS.get(level)
        lines: list[str] = []
        for path in self._log_files():
            try:
                size = path.stat().st_size
                with open(path, "rb") as handle:
                    handle.seek(max(0, size - LOG_TAIL_BYTES))
                    chunk = handle.read().decode("utf-8", "replace")
            except OSError:
                continue
            found = chunk.splitlines()[1:] if size > LOG_TAIL_BYTES else chunk.splitlines()
            lines = found + lines
            if len(lines) >= 1000:
                break
        if wanted is not None:
            lines = [line for line in lines if len(line.split(" ", 4)) > 3 and line.split(" ", 4)[2] in wanted]
        lines.reverse()
        page = max(0, page)
        start = page * LOG_PAGE_LINES
        chunk_lines = [line[:LOG_LINE_CHARS] + ("…" if len(line) > LOG_LINE_CHARS else "") for line in lines[start : start + LOG_PAGE_LINES]]
        return LogPage(chunk_lines, page, start + LOG_PAGE_LINES < len(lines), page > 0)

    def audit(self, limit: int = 12) -> list[AuditEntry]:
        rows = self._conn.execute(
            "SELECT at, actor_id, guild_id, area, summary FROM admin_audit ORDER BY audit_id DESC LIMIT ?", (limit,)
        )
        return [AuditEntry(r["at"], r["actor_id"], r["guild_id"], r["area"], r["summary"]) for r in rows]

    # Status.
    def status(self, health: HealthStore, configs: ConfigStore) -> Status:
        guilds = configs.guild_ids()
        paused: dict[str, int] = {}
        for guild_id in guilds or [0]:
            for kind in ("ban", "kick", "delete_message", "role_change", "dm", "post"):
                wait = self._guard.status(kind, guild_id)
                if wait:
                    paused[kind] = max(paused.get(kind, 0), wait)
        backups = sorted((self._data_dir / "backups").glob("automod-*.db")) if (self._data_dir / "backups").is_dir() else []
        newest = None
        if backups:
            try:
                newest = max(0, self.now() - int(backups[-1].stat().st_mtime))
            except OSError:
                newest = None

        def size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0

        notices_dir = self._data_dir / "notifications"
        return Status(
            version=self._version,
            schema=db.current_version(self._conn),
            uptime_seconds=self.now() - self._started,
            configured_servers=len(guilds),
            active_servers=sum(1 for g in guilds if health.monitoring_active(g)),
            breaker_open=sum(1 for g in guilds if self._breaker.is_open(g)),
            paused=sorted((KIND_LABELS.get(k, k), w) for k, w in paused.items()),
            backups=len(backups),
            newest_backup_age=newest,
            log_bytes=size(self.log_path()),
            database_bytes=size(self._data_dir / "automod.db"),
            queued_notices=len(list(notices_dir.glob("*.json"))) if notices_dir.is_dir() else 0,
            updater=self._updater_state(),
            stopped=self._guard.is_paused(),
        )

    def _updater_state(self) -> dict[str, Any] | None:
        """What the updater last recorded, if it is installed next to this data folder. Read only."""
        path = self._data_dir.parent / "state" / "updater.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return {
            "current": str(data.get("current", ""))[:20],
            "previous": str(data.get("previous", ""))[:20],
            "failed": [str(v)[:20] for v in data.get("failed", [])][:10] if isinstance(data.get("failed"), list) else [],
            "last_failure": str(data.get("last_failure", ""))[:60],
            "last_success": data.get("last_success") if isinstance(data.get("last_success"), int) else None,
        }
