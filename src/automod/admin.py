"""Owner administration through direct messages.

Only the real owner of a server can manage its AutoMod. Administrator permission is
not enough. Ownership is looked up live on every interaction, so an ownership
transfer revokes the previous owner's access immediately, and a session is bound to
one owner and one server.

There are no in server commands, no enable or disable controls and no way to touch
credentials from here.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import db
from .activity import ActivityStore
from .breaker import CircuitBreaker
from .cases import CaseStore
from .config import ConfigError, ConfigStore, GuildConfig, parse_config, validate_for_guild
from .detection import MessageContext, evaluate, parse_simulation_inputs, simulate
from .health import GuildSnapshot, HealthStore, PanelSummary, Report, panel_summary, run_checks
from .models import Stats
from .snowflake import snowflake_seconds

TRIGGER = "automod"
SESSION_TTL_SECONDS = 1800
SECONDS_PER_DAY = 86400
_USER_ID = re.compile(r"(?:<@!?)?([0-9]{15,20})>?")
MAX_SERVERS_PER_PAGE = 25


@dataclass(frozen=True, slots=True)
class GuildStructure:
    role_ids: frozenset[int]
    channel_ids: frozenset[int]
    # Names for the pickers, in display order. Channel selects do not work in direct messages, so the bot lists them itself.
    roles: tuple[tuple[int, str], ...] = ()
    channels: tuple[tuple[int, str, str], ...] = ()  # id, name, category


class AdminGateway(Protocol):
    async def owned_guilds(self, user_id: int) -> list[tuple[int, str]]: ...
    async def owner_id(self, guild_id: int) -> int | None: ...
    async def guild_name(self, guild_id: int) -> str: ...
    async def guild_structure(self, guild_id: int) -> GuildStructure | None: ...
    async def snapshot(self, guild_id: int, cfg: GuildConfig) -> GuildSnapshot: ...


@dataclass(slots=True)
class Session:
    id: str
    owner_id: int
    created_at: int
    last_active: int
    server_ids: tuple[int, ...] = ()
    guild_id: int | None = None
    page: int = 0
    pending: dict[str, Any] = field(default_factory=dict)
    maintainer: bool = False  # the console session, which stays open until it expires
    pick: str | None = None  # the setting whose picker is open
    pick_page: int = 0
    pick_all: bool = False  # the picker shows every channel instead of only the likely ones
    pick_shown: frozenset[int] = frozenset()  # ids listed on the page being shown
    test_case: tuple[int, str] | None = None  # a tested user id and message that may be sent to moderators
    channel_id: int | None = None
    message_id: int | None = None


class AdminSessions:
    """In memory sessions. They are short lived by design and expire after inactivity."""

    def __init__(self, clock: Callable[[], float] = time.time, ttl: int = SESSION_TTL_SECONDS) -> None:
        self._clock = clock
        self._ttl = ttl
        self._by_id: dict[str, Session] = {}
        self._by_owner: dict[int, str] = {}

    def start(self, owner_id: int) -> Session:
        """Begin a fresh session. Any earlier session for this owner stops working."""
        previous = self._by_owner.pop(owner_id, None)
        if previous:
            self._by_id.pop(previous, None)
        now = int(self._clock())
        session = Session(secrets.token_hex(8), owner_id, now, now)
        self._by_id[session.id] = session
        self._by_owner[owner_id] = session.id
        return session

    def lookup(self, session_id: str, user_id: int) -> tuple[Session | None, str]:
        """Find a usable session. The reason is one of ok, unknown, foreign, expired."""
        session = self._by_id.get(session_id)
        if session is None:
            return None, "unknown"
        if session.owner_id != user_id:
            return None, "foreign"
        if int(self._clock()) - session.last_active > self._ttl:
            self.drop(session)
            return None, "expired"
        session.last_active = int(self._clock())
        return session, "ok"

    def menu_message(self, owner_id: int) -> int | None:
        """The menu message of this person's live session, so a new request can reuse it."""
        session = self._by_id.get(self._by_owner.get(owner_id, ""))
        if session is None or not session.message_id:
            return None
        if int(self._clock()) - session.last_active > self._ttl:
            return None
        return session.message_id

    def drop(self, session: Session) -> None:
        self._by_id.pop(session.id, None)
        if self._by_owner.get(session.owner_id) == session.id:
            self._by_owner.pop(session.owner_id, None)

    def expired(self) -> list[Session]:
        """Sessions past their inactivity limit, so their messages can have the controls disabled."""
        now = int(self._clock())
        return [s for s in self._by_id.values() if now - s.last_active > self._ttl]


@dataclass(frozen=True, slots=True)
class StartResult:
    kind: str  # ignore, select or panel
    session: Session | None = None
    servers: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class PanelData:
    guild_id: int
    name: str
    summary: PanelSummary
    stats: Stats
    checked_at: int | None


@dataclass(frozen=True, slots=True)
class SaveResult:
    ok: bool
    message: str
    report: Report | None = None


@dataclass(frozen=True, slots=True)
class SimulationOutcome:
    ok: bool
    errors: tuple[str, ...] = ()
    detected: str | None = None
    factors: tuple[str, ...] = ()
    automatic: str = "NONE"
    suggested: str | None = None
    notes: str = ""
    user_id: int | None = None  # set when the test used a real user id
    sendable: bool = False


def probe_database(conn: sqlite3.Connection) -> tuple[bool, bool]:
    """Non destructive database read and write check. Returns (usable, schema_current)."""
    try:
        conn.execute("SELECT COUNT(*) FROM guild_config").fetchone()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True, db.schema_ok(conn)
    except sqlite3.Error:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        return False, False


class AdminService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        gateway: AdminGateway,
        *,
        clock: Callable[[], float] = time.time,
        maintainer_id: int | None = None,
    ) -> None:
        self._conn = conn
        self.gateway = gateway
        self._clock = clock
        self.maintainer_id = maintainer_id  # from the environment, never changeable from Discord
        self.sessions = AdminSessions(clock)
        self.configs = ConfigStore(conn)
        self.cases = CaseStore(conn)
        self.health = HealthStore(conn)
        self.breaker = CircuitBreaker(conn)
        self.activity = ActivityStore(conn)

    def now(self) -> int:
        return int(self._clock())

    # Starting a session.
    async def handle_dm(self, user_id: int, content: str) -> StartResult:
        """React to a direct message. Only the exact trigger does anything, and only for real owners."""
        if content.strip().casefold() != TRIGGER:
            return StartResult("ignore")
        if self.maintainer_id is not None and user_id == self.maintainer_id:
            session = self.sessions.start(user_id)
            session.maintainer = True
            owned = await self._owned(user_id)
            session.server_ids = tuple(g for g, _ in owned)
            return StartResult("maintainer", session, tuple(owned))
        owned = await self._owned(user_id)
        if not owned:
            return StartResult("ignore")  # silent: nothing reveals whether the trigger exists
        session = self.sessions.start(user_id)
        session.server_ids = tuple(g for g, _ in owned)
        if len(owned) == 1:
            session.guild_id = owned[0][0]
            return StartResult("panel", session)
        return StartResult("select", session, tuple(owned))

    async def _owned(self, user_id: int) -> list[tuple[int, str]]:
        # Never trust the gateway's own list blindly: confirm ownership server by server.
        confirmed = []
        for guild_id, name in await self.gateway.owned_guilds(user_id):
            if await self.gateway.owner_id(guild_id) == user_id:
                confirmed.append((guild_id, name))
        return sorted(confirmed)

    def page_of_servers(self, session: Session, owned: list[tuple[int, str]]) -> tuple[list[tuple[int, str]], bool, bool]:
        """One page of at most 25 servers, plus whether there is a previous and a next page."""
        start = session.page * MAX_SERVERS_PER_PAGE
        chunk = owned[start : start + MAX_SERVERS_PER_PAGE]
        return chunk, session.page > 0, start + MAX_SERVERS_PER_PAGE < len(owned)

    # Every interaction goes through here.
    async def authorize(self, session_id: str, user_id: int) -> tuple[Session | None, str]:
        """Resolve a session and confirm the person is still the owner of its server right now."""
        session, reason = self.sessions.lookup(session_id, user_id)
        if session is None:
            return None, reason
        if session.guild_id is not None and await self.gateway.owner_id(session.guild_id) != user_id:
            self.sessions.drop(session)
            return None, "revoked"
        return session, "ok"

    async def choose_server(self, session: Session, value: str) -> int | None:
        """Select a server from the menu. Values from the client are checked against what was offered."""
        try:
            guild_id = int(value)
        except (TypeError, ValueError):
            return None
        if guild_id not in session.server_ids:
            return None
        if await self.gateway.owner_id(guild_id) != session.owner_id:
            return None
        session.guild_id = guild_id
        return guild_id

    # Panel and health.
    async def panel(self, session: Session) -> PanelData:
        guild_id = self._require_guild(session)
        report = self.health.report(guild_id)
        if report is None:
            report = await self.preflight(guild_id)
        stored = self.health.get(guild_id)
        return PanelData(
            guild_id=guild_id,
            name=await self.gateway.guild_name(guild_id),
            summary=panel_summary(report),
            stats=self.cases.stats(guild_id),
            checked_at=stored.checked_at if stored else None,
        )

    async def recheck(self, session: Session) -> tuple[Report, bool]:
        """The one deliberate recovery path. Returns the report and whether the circuit breaker was closed."""
        guild_id = self._require_guild(session)
        report = await self.preflight(guild_id)
        was_open = self.breaker.is_open(guild_id)
        closed = self.breaker.close_after_recheck(guild_id, healthy=not report.failed_critical) and was_open
        return report, closed

    async def preflight(self, guild_id: int) -> Report:
        """Run and store the non destructive health checks for one server."""
        cfg = self.configs.get(guild_id) or GuildConfig()
        database_ok, schema_ok = probe_database(self._conn)
        snapshot = await self.gateway.snapshot(guild_id, cfg)
        report = run_checks(snapshot, cfg, database_ok=database_ok, schema_ok=schema_ok)
        self.health.save(guild_id, report, self.now())
        return report

    # Configuration.
    async def structure(self, guild_id: int) -> GuildStructure | None:
        return await self.gateway.guild_structure(guild_id)

    def current_config(self, guild_id: int) -> GuildConfig:
        return self.configs.get(guild_id) or GuildConfig()

    async def save_config(self, session: Session, updates: Mapping[str, Any]) -> SaveResult:
        """Validate, save and activate a configuration change. Nothing is saved unless it all validates."""
        guild_id = self._require_guild(session)
        structure = await self.gateway.guild_structure(guild_id)
        if structure is None:
            return SaveResult(False, "This server is not available right now.")
        base = self.current_config(guild_id)
        try:
            merged = _merge(base, updates)
            validate_for_guild(merged, role_ids=structure.role_ids, channel_ids=structure.channel_ids)
        except ConfigError as exc:
            return SaveResult(False, str(exc))
        self.configs.save(guild_id, merged, self.now())
        from .console import record_audit  # local import: the console module imports this package's engine

        record_audit(self._conn, self.now(), session.owner_id, "Server Settings", "changed " + ", ".join(sorted(updates)), guild_id)
        report = await self.preflight(guild_id)  # revalidate immediately after a change
        return SaveResult(True, "Configuration saved.", report)

    # Test detection.
    def run_test(self, session: Session, message: str, account_age: str, days_joined: str, previous: str,
                 user_id: str = "") -> SimulationOutcome:
        guild_id = self._require_guild(session)
        settings = self.current_config(guild_id).detection
        raw_id = user_id.strip()
        if raw_id:
            return self._run_test_for_user(guild_id, message, raw_id)
        parsed = parse_simulation_inputs(message, account_age, days_joined, previous)
        if parsed.value is None:
            return SimulationOutcome(False, tuple(parsed.errors))
        detection = simulate(parsed.value, settings)
        if detection is None:
            return SimulationOutcome(True, detected=None)
        return SimulationOutcome(
            True,
            detected=detection.category,
            factors=tuple(f.label for f in detection.factors),
            automatic=" & ".join(a.upper() for a in detection.automatic_actions) or "NONE",
            suggested=detection.suggested_action.value,
        )

    def _run_test_for_user(self, guild_id: int, message: str, raw_id: str) -> SimulationOutcome:
        """Test with a real person. Their account age comes from the id itself, which works even for someone banned."""
        match = _USER_ID.fullmatch(raw_id)
        if match is None:
            return SimulationOutcome(False, ("User ID must be a Discord user ID or a mention.",))
        checked = parse_simulation_inputs(message, "0", "0", "0")  # only the message is validated here
        if checked.value is None:
            return SimulationOutcome(False, tuple(checked.errors))
        target = int(match.group(1))
        now = self.now()
        created = snowflake_seconds(target)
        if created > now + SECONDS_PER_DAY:
            return SimulationOutcome(False, ("That is not a valid user ID.",))
        settings = self.current_config(guild_id).detection
        known = self.activity.prior_count(guild_id, target, settings.established_message_count)
        age_days = max(0, now - created) / SECONDS_PER_DAY
        detection = evaluate(
            MessageContext(content=message, account_age_days=age_days, joined_age_hours=None, prior_message_count=known),
            settings,
        )
        counted = f"{known} known message{'s' if known != 1 else ''}" if known is not None else "an unknown number of messages"
        notes = f"Used the real account age ({age_days:.0f} days) and {counted} for that user."
        if detection is None:
            return SimulationOutcome(True, detected=None, notes=notes, user_id=target)
        return SimulationOutcome(
            True,
            detected=detection.category,
            factors=tuple(f.label for f in detection.factors),
            automatic=" & ".join(a.upper() for a in detection.automatic_actions) or "NONE",
            suggested=detection.suggested_action.value,
            notes=notes, user_id=target, sendable=True,
        )

    @staticmethod
    def _require_guild(session: Session) -> int:
        if session.guild_id is None:
            raise ValueError("no server selected")
        return session.guild_id


def _merge(base: GuildConfig, updates: Mapping[str, Any]) -> GuildConfig:
    """Apply selected changes on top of the stored configuration, re-validating through the parser."""
    data = json_roundtrip(base)
    allowed = {
        "log_channel_id", "moderator_role_id", "exempt_role_ids", "exempt_channel_ids",
        "promo_channel_ids", "showcase_channel_ids", "showcase_live", "trusted_user_ids", "detection", "reminder_offsets", "templates", "template_enabled",
    }
    for key, value in updates.items():
        if key not in allowed:
            raise ConfigError("unknown setting")
        if key in ("detection", "templates", "template_enabled"):
            data[key] = {**data.get(key, {}), **dict(value)}
        else:
            data[key] = value
    return parse_config(data)


def json_roundtrip(config: GuildConfig) -> dict[str, Any]:
    return json.loads(config.to_json())
