"""Server health: proactive preflight checks and continuous validation.

The checks are pure functions over a snapshot of the server that the Discord adapter
collects from non destructive reads (permissions, roles, overwrites). Nothing here
bans, mutes or changes anything to see whether it would work.

A server starts out inactive. Monitoring begins automatically the first time every
critical check passes, and automatic destructive action is suspended whenever a
critical check fails.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Final

from .config import GuildConfig

HEALTHY: Final = "healthy"
DEGRADED: Final = "degraded"
UNHEALTHY: Final = "unhealthy"
RENOTIFY_AFTER_SECONDS: Final = 24 * 3600


@dataclass(frozen=True, slots=True)
class ChannelAccess:
    channel_id: int
    can_view: bool
    can_read_history: bool
    can_delete: bool  # Manage Messages as effective in this channel, overrides included


@dataclass(frozen=True, slots=True)
class GuildSnapshot:
    connected: bool = True
    guild_available: bool = True
    intents_ok: bool = True
    bot_permissions: frozenset[str] = frozenset()
    moderator_role_exists: bool = True
    moderator_role_pingable: bool = True
    log_channel_exists: bool = True
    log_can_view: bool = True
    log_can_send: bool = True
    log_can_read_history: bool = True
    channels: tuple[ChannelAccess, ...] = ()


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    label: str
    ok: bool
    critical: bool
    detail: str = ""  # short, safe, no identifiers of other servers


@dataclass(frozen=True, slots=True)
class Report:
    status: str
    checks: tuple[Check, ...] = field(default_factory=tuple)

    @property
    def failed_critical(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if not c.ok and c.critical)

    @property
    def failed(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if not c.ok)

    def to_json(self) -> str:
        return json.dumps(
            {"status": self.status, "checks": [[c.id, c.label, c.ok, c.critical, c.detail] for c in self.checks]},
            separators=(",", ":"),
        )


def run_checks(
    snapshot: GuildSnapshot, cfg: GuildConfig, *, database_ok: bool = True, schema_ok: bool = True
) -> Report:
    s = snapshot
    perms = s.bot_permissions
    admin = "administrator" in perms

    def has(name: str) -> bool:
        return admin or name in perms

    readable = [c for c in s.channels if c.can_view and c.can_read_history]
    deletable = [c for c in readable if c.can_delete]

    checks = [
        Check("discord", "Discord Connection", s.connected and s.guild_available, True),
        Check("intents", "Required Gateway Intents", s.intents_ok, True),
        Check("database", "Database Access", database_ok, True),
        Check("schema", "Database Schema", schema_ok, True),
        Check("config", "Required Configuration", not cfg.missing_required(), True, ", ".join(cfg.missing_required())),
        Check("log_exists", "Moderation Logs Channel Exists", s.log_channel_exists, True),
        Check("log_access", "Moderation Logs Channel Access",
              s.log_channel_exists and s.log_can_view and s.log_can_send and s.log_can_read_history, True),
        Check("manage_messages", "Manage Messages Permission", has("manage_messages"), True),
        Check("moderator_role", "Moderator Role Exists", s.moderator_role_exists, True),
        Check("monitored", "Message Access in Monitored Channels", bool(readable), True,
              "" if readable else "no readable channels"),
        Check("ban", "Ban Members Permission", has("ban_members"), False),
        Check("kick", "Kick Members Permission", has("kick_members"), False),
        Check("timeout", "Timeout Members Permission", has("moderate_members"), False),
        Check("audit_log", "Audit Log Access", has("view_audit_log"), False),
        Check("moderator_ping", "Moderator Role Can Be Pinged", s.moderator_role_pingable, False),
        Check("channel_coverage", "All Monitored Channels Readable", len(readable) == len(s.channels), False,
              f"{len(s.channels) - len(readable)} of {len(s.channels)} not readable" if len(readable) != len(s.channels) else ""),
        Check("delete_coverage", "Message Deletion Works in Monitored Channels", len(deletable) == len(readable), False,
              f"{len(readable) - len(deletable)} of {len(readable)} cannot delete" if len(deletable) != len(readable) else ""),
    ]
    if any(not c.ok and c.critical for c in checks):
        status = UNHEALTHY
    elif any(not c.ok for c in checks):
        status = DEGRADED
    else:
        status = HEALTHY
    return Report(status, tuple(checks))


@dataclass(frozen=True, slots=True)
class PanelSummary:
    status: str  # Healthy, Degraded or Unhealthy
    permissions: str  # Good or Needs Attention
    configuration: str  # Good or Incomplete
    database: str  # Connected or Unavailable


_PERMISSION_IDS = frozenset({
    "log_access", "manage_messages", "monitored", "ban", "kick", "timeout", "audit_log", "channel_coverage", "delete_coverage",
})


def panel_summary(report: Report) -> PanelSummary:
    failed = {c.id for c in report.failed}
    return PanelSummary(
        status=report.status.title(),
        permissions="Needs Attention" if failed & _PERMISSION_IDS else "Good",
        configuration="Incomplete" if "config" in failed or "moderator_role" in failed or "log_exists" in failed else "Good",
        database="Unavailable" if failed & {"database", "schema"} else "Connected",
    )


@dataclass(frozen=True, slots=True)
class StoredHealth:
    status: str
    report_json: str
    checked_at: int
    activated_at: int | None


class HealthStore:
    """Persists the latest report per server and answers the workflow's health questions."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, guild_id: int, report: Report, now: int) -> None:
        activate = not report.failed_critical
        self._conn.execute(
            "INSERT INTO health (guild_id, status, report_json, checked_at, activated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id) DO UPDATE SET status = excluded.status, report_json = excluded.report_json, "
            "checked_at = excluded.checked_at, "
            "activated_at = COALESCE(health.activated_at, excluded.activated_at)",
            (guild_id, report.status, report.to_json(), now, now if activate else None),
        )

    def get(self, guild_id: int) -> StoredHealth | None:
        row = self._conn.execute("SELECT * FROM health WHERE guild_id = ?", (guild_id,)).fetchone()
        if row is None:
            return None
        return StoredHealth(row["status"], row["report_json"], row["checked_at"], row["activated_at"])

    def report(self, guild_id: int) -> Report | None:
        stored = self.get(guild_id)
        if stored is None:
            return None
        data = json.loads(stored.report_json)
        return Report(data["status"], tuple(Check(i, l, ok, crit, d) for i, l, ok, crit, d in data["checks"]))

    # The Health protocol used by the workflow.
    def monitoring_active(self, guild_id: int) -> bool:
        """Monitoring starts once every critical check has passed at least once."""
        stored = self.get(guild_id)
        return stored is not None and stored.activated_at is not None

    def destructive_allowed(self, guild_id: int) -> bool:
        stored = self.get(guild_id)
        return stored is not None and stored.activated_at is not None and stored.status in (HEALTHY, DEGRADED)

    def notification_due(self, guild_id: int, report: Report, now: int) -> str | None:
        """Decide whether the owner needs to hear about this report: 'failure', 'recovered' or None.

        An identical failure is not repeated more than once a day, and recovery is announced once.
        """
        signature = _signature(report)
        row = self._conn.execute("SELECT notified_hash, notified_at FROM health WHERE guild_id = ?", (guild_id,)).fetchone()
        previous = row["notified_hash"] if row else None
        notified_at = row["notified_at"] if row else None
        if signature:
            if previous == signature and notified_at is not None and now - notified_at < RENOTIFY_AFTER_SECONDS:
                return None
            kind = "failure"
        else:
            if not previous:
                return None
            kind = "recovered"
        self._conn.execute(
            "UPDATE health SET notified_hash = ?, notified_at = ? WHERE guild_id = ?", (signature, now, guild_id)
        )
        return kind


def _signature(report: Report) -> str:
    failed = sorted(c.id for c in report.failed_critical)
    return hashlib.sha256(",".join(failed).encode()).hexdigest()[:16] if failed else ""
