"""Hard limits on everything that acts on Discord.

Every kick, ban, deletion, role change, direct message, and posted message must first
reserve a slot here. Slots are counted in the database before the action happens, so the
limits hold across restarts and crash loops, and an attempt counts even when Discord
refuses it. When a limit is reached the action is refused, never delayed or queued, so a
burst can never be released later.

Limits apply per server, across all servers together, and for direct messages per
recipient. Discord pushing back (rate limit responses, repeated permission errors) pauses
that kind of action with growing delays. Repeated refusals are reported so they can be
escalated.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

ESCALATE_AFTER_DENIALS: Final = 3
# While the emergency stop is on, everything that acts or sends is refused. Lookups, the maintainer console and
# button handling stay available, so it can be switched back off.
PAUSABLE: Final = frozenset({"delete_message", "ban", "kick", "role_change", "dm", "post", "owner_notice"})
ESCALATE_WINDOW: Final = 600
BACKOFF_BASE: Final = 30
BACKOFF_MAX: Final = 900
BACKOFF_LEVEL_RESET: Final = 600
FORBIDDEN_STREAK: Final = (5, 300)  # this many permission errors within this many seconds pauses the kind
FORBIDDEN_PAUSE: Final = 600
_KEEP_SECONDS: Final = 2 * 86400


@dataclass(frozen=True, slots=True)
class Limit:
    count: int
    seconds: int


@dataclass(frozen=True, slots=True)
class Policy:
    per_guild: tuple[Limit, ...] = ()
    overall: tuple[Limit, ...] = ()  # across every server this process serves
    per_subject: tuple[Limit, ...] = ()  # for example per recipient of a direct message


# Conservative on purpose. A real incident needs a person to look at it, not a bot working faster.
DEFAULT_POLICIES: Final[dict[str, Policy]] = {
    "delete_message": Policy((Limit(30, 60), Limit(200, 3600)), (Limit(60, 60), Limit(400, 3600))),
    "ban": Policy((Limit(3, 600), Limit(10, 86400)), (Limit(5, 600), Limit(15, 86400))),
    "kick": Policy((Limit(3, 600), Limit(10, 86400)), (Limit(5, 600), Limit(15, 86400))),
    "role_change": Policy((Limit(10, 60), Limit(60, 3600)), (Limit(20, 60), Limit(120, 3600))),
    "dm": Policy((Limit(6, 60), Limit(30, 3600)), (Limit(10, 60), Limit(50, 3600)), (Limit(2, 3600),)),
    "post": Policy((Limit(15, 60), Limit(120, 3600)), (Limit(30, 60), Limit(240, 3600))),
    "owner_notice": Policy((Limit(3, 3600),), (Limit(6, 3600),)),
    "admin_reply": Policy((), (Limit(30, 600),), (Limit(6, 600),)),
    "lookup": Policy((Limit(90, 60),), (Limit(120, 60),)),
    "history": Policy((Limit(120, 60),), (Limit(200, 60),)),  # reading one channel for a rescan
    "review_submit": Policy((Limit(30, 60),), (), (Limit(10, 60),)),
    "interaction": Policy((), (Limit(300, 60),), (Limit(20, 60),)),  # button and form spam from one person
}


# Nothing edited from Discord can raise a limit above a multiple of its default. A value of 0 switches
# the action off completely, which is the kill switch for that kind.
CEILING_FACTOR: Final = 4
SCOPES: Final = ("guild", "overall", "subject")


def _tiers(policy: Policy, scope: str) -> tuple[Limit, ...]:
    return {"guild": policy.per_guild, "overall": policy.overall, "subject": policy.per_subject}[scope]


@dataclass(frozen=True, slots=True)
class LimitRow:
    """One editable number: how many of this action are allowed in a window."""

    scope: str
    tier: int
    count: int  # what applies now
    default: int
    ceiling: int
    seconds: int


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after: int = 0  # seconds until a slot is free
    reason: str = ""  # a fixed word: limit, backoff, unknown_kind
    escalate: bool = False  # this refusal is the one that crossed the escalation threshold


ALLOWED = Decision(True)


class ActionGuard:
    def __init__(
        self,
        conn: sqlite3.Connection,
        policies: dict[str, Policy] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._conn = conn
        self._base = DEFAULT_POLICIES if policies is None else policies
        self._policies: dict[str, Policy] = dict(self._base)
        self._clock = clock
        self._last_prune = 0
        self._paused = self._read_paused()
        self.reload()

    def _read_paused(self) -> bool:
        row = self._conn.execute("SELECT value FROM app_state WHERE key = 'emergency_stop'").fetchone()
        return row is not None and row["value"] == "on"

    def is_paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        """Switch the emergency stop on or off. Stored, so a restart cannot quietly turn it off."""
        self._conn.execute(
            "INSERT INTO app_state (key, value) VALUES ('emergency_stop', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            ("on" if paused else "off",),
        )
        self._paused = paused

    def reload(self) -> None:
        """Re-read edited limits from the database. Called after every edit, so changes apply at once."""
        overrides = {
            (r["kind"], r["scope"], r["tier"]): r["count"]
            for r in self._conn.execute("SELECT kind, scope, tier, count FROM limit_overrides")
        }
        effective: dict[str, Policy] = {}
        for kind, policy in self._base.items():
            scopes = {}
            for scope in SCOPES:
                scopes[scope] = tuple(
                    Limit(min(overrides.get((kind, scope, i), limit.count), limit.count * CEILING_FACTOR), limit.seconds)
                    for i, limit in enumerate(_tiers(policy, scope))
                )
            effective[kind] = Policy(scopes["guild"], scopes["overall"], scopes["subject"])
        self._policies = effective

    def kinds(self) -> list[str]:
        """Every kind of action that has a limit."""
        return list(self._base)

    def rows(self, kind: str) -> list[LimitRow]:
        """The editable numbers for one kind of action, with their defaults and ceilings."""
        base, now = self._base[kind], self._policies[kind]
        out = []
        for scope in SCOPES:
            for tier, (default, current) in enumerate(zip(_tiers(base, scope), _tiers(now, scope))):
                out.append(LimitRow(scope, tier, current.count, default.count, default.count * CEILING_FACTOR, default.seconds))
        return out

    def set_limits(self, kind: str, counts: list[int]) -> None:
        """Set every number for a kind, in the order of ``rows``. Raises ValueError for anything out of bounds."""
        if kind not in self._base:
            raise ValueError("unknown action")
        rows = self.rows(kind)
        if len(counts) != len(rows):
            raise ValueError("wrong number of values")
        for row, value in zip(rows, counts):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= row.ceiling:
                raise ValueError(f"values must be whole numbers from 0 to {row.ceiling}")
        for row, value in zip(rows, counts):
            if value == row.default:
                self._conn.execute("DELETE FROM limit_overrides WHERE kind = ? AND scope = ? AND tier = ?", (kind, row.scope, row.tier))
            else:
                self._conn.execute(
                    "INSERT INTO limit_overrides (kind, scope, tier, count) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (kind, scope, tier) DO UPDATE SET count = excluded.count",
                    (kind, row.scope, row.tier, value),
                )
        self.reload()

    def reset(self, kind: str) -> None:
        if kind not in self._base:
            raise ValueError("unknown action")
        self._conn.execute("DELETE FROM limit_overrides WHERE kind = ?", (kind,))
        self.reload()

    def now(self) -> int:
        return int(self._clock())

    def _count(self, kind: str, since: int, guild_id: int | None = None, subject: int | None = None) -> tuple[int, int | None]:
        clauses, args = ["kind = ?", "at > ?"], [kind, since]
        if guild_id is not None:
            clauses.append("guild_id = ?")
            args.append(guild_id)
        if subject is not None:
            clauses.append("subject = ?")
            args.append(subject)
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n, MIN(at) AS oldest FROM action_log WHERE {' AND '.join(clauses)}", args  # clauses are fixed text
        ).fetchone()
        return int(row["n"]), row["oldest"]

    def _blocked_for(self, kind: str, guild_id: int, subject: int, now: int) -> tuple[int, str]:
        """Seconds until this action would be allowed, and why. Zero means it is allowed now."""
        policy = self._policies[kind]
        wait, why = 0, ""
        paused = self._conn.execute("SELECT until FROM action_backoff WHERE kind = ?", (kind,)).fetchone()
        if paused and paused["until"] > now:
            wait, why = paused["until"] - now, "backoff"
        for scope, limits, args in (
            ("guild", policy.per_guild, dict(guild_id=guild_id)),
            ("overall", policy.overall, {}),
            ("subject", policy.per_subject, dict(subject=subject)),
        ):
            for limit in limits:
                if limit.count == 0:  # switched off
                    if limit.seconds > wait:
                        wait, why = limit.seconds, "limit"
                    continue
                count, oldest = self._count(kind, now - limit.seconds, **args)
                if count >= limit.count and oldest is not None:
                    free_in = max(1, oldest + limit.seconds - now)
                    if free_in > wait:
                        wait, why = free_in, "limit"
        return wait, why

    def status(self, kind: str, guild_id: int = 0, subject: int = 0) -> int:
        """Seconds until the action would be allowed, without using a slot. Zero means allowed."""
        if kind not in self._policies:
            return 1 << 30
        if self._paused and kind in PAUSABLE:
            return 3600  # shown to moderators as unavailable while stopped
        return self._blocked_for(kind, guild_id, subject, self.now())[0]

    def reserve(self, kind: str, guild_id: int = 0, subject: int = 0) -> Decision:
        """Take a slot, or refuse. Check and record happen in one transaction, so they cannot race."""
        if kind not in self._policies:
            return Decision(False, 1 << 30, "unknown_kind")  # an action nobody wrote a limit for is not allowed
        if self._paused and kind in PAUSABLE:
            return Decision(False, 3600, "paused")  # no denial is recorded, so a stop can never escalate into anything
        now = self.now()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._prune(now)
            wait, why = self._blocked_for(kind, guild_id, subject, now)
            if wait:
                self._conn.execute("INSERT INTO action_denials (kind, guild_id, at) VALUES (?, ?, ?)", (kind, guild_id, now))
                recent = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM action_denials WHERE kind = ? AND guild_id = ? AND at > ?",
                    (kind, guild_id, now - ESCALATE_WINDOW),
                ).fetchone()["n"]
                decision = Decision(False, wait, why, escalate=recent == ESCALATE_AFTER_DENIALS)
            else:
                self._conn.execute(
                    "INSERT INTO action_log (kind, guild_id, subject, at) VALUES (?, ?, ?, ?)", (kind, guild_id, subject, now)
                )
                decision = ALLOWED
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return decision

    def _prune(self, now: int) -> None:
        if now - self._last_prune < 60:
            return
        self._last_prune = now
        self._conn.execute("DELETE FROM action_log WHERE at < ?", (now - _KEEP_SECONDS,))
        self._conn.execute("DELETE FROM action_denials WHERE at < ?", (now - _KEEP_SECONDS,))

    # Discord pushing back.
    def penalize(self, kind: str, seconds: int | None = None) -> int:
        """Pause a kind of action. Without an explicit time the pause doubles on each repeat, up to a cap."""
        now = self.now()
        row = self._conn.execute("SELECT until, level FROM action_backoff WHERE kind = ?", (kind,)).fetchone()
        level = 1
        if row is not None and now <= row["until"] + BACKOFF_LEVEL_RESET:
            level = min(row["level"] + 1, 6)
        pause = seconds if seconds is not None else min(BACKOFF_BASE * 2 ** (level - 1), BACKOFF_MAX)
        until = max(now + pause, row["until"] if row else 0)
        self._conn.execute(
            "INSERT INTO action_backoff (kind, until, level) VALUES (?, ?, ?) "
            "ON CONFLICT (kind) DO UPDATE SET until = excluded.until, level = excluded.level",
            (kind, until, level),
        )
        return pause

    def note_result(self, kind: str, guild_id: int, detail: str) -> None:
        """Learn from what Discord said. Rate limit responses and repeated permission errors pause the kind."""
        now = self.now()
        if detail in ("http_429", "http_503"):
            self.penalize(kind)
        elif detail in ("forbidden", "http_401"):
            marker = f"{kind}:forbidden"
            self._conn.execute("INSERT INTO action_denials (kind, guild_id, at) VALUES (?, ?, ?)", (marker, guild_id, now))
            count, window = FORBIDDEN_STREAK
            seen = self._conn.execute(
                "SELECT COUNT(*) AS n FROM action_denials WHERE kind = ? AND at > ?", (marker, now - window)
            ).fetchone()["n"]
            if seen >= count:
                self.penalize(kind, FORBIDDEN_PAUSE)
