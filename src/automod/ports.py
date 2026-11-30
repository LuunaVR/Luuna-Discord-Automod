"""The boundary between moderation logic and Discord.

The workflow only talks to Discord through this protocol. The real implementation
lives in the Discord adapter, and tests use a fake that can simulate failures and
uncertain outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from .authority import MemberView
from .models import Case


class Outcome(str, Enum):
    OK = "ok"
    FAILED = "failed"  # Discord definitely did not perform it
    UNCERTAIN = "uncertain"  # timeout or unknown: it may or may not have happened


@dataclass(frozen=True, slots=True)
class Result:
    outcome: Outcome
    detail: str = ""  # short safe code, never an exception message

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.OK


OK = Result(Outcome.OK)


@dataclass(frozen=True, slots=True)
class MemberLookup:
    status: str  # present, absent or unknown
    view: MemberView | None = None


@dataclass(frozen=True, slots=True)
class ActCheck:
    """Result of a fresh, non destructive permission check made right before acting."""

    can_log: bool
    can_delete: bool
    can_mute: bool
    can_ban: bool = True
    can_kick: bool = True


class Gateway(Protocol):
    async def owner_id(self, guild_id: int) -> int | None: ...
    async def guild_name(self, guild_id: int) -> str: ...
    async def get_member(self, guild_id: int, user_id: int) -> MemberLookup: ...
    async def can_act(self, guild_id: int, channel_id: int, log_channel_id: int) -> ActCheck: ...
    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> Result: ...
    async def timeout_member(self, guild_id: int, user_id: int, reason: str) -> Result: ...
    async def clear_timeout(self, guild_id: int, user_id: int, reason: str) -> Result: ...
    async def is_banned(self, guild_id: int, user_id: int) -> bool | None: ...
    async def ban(self, guild_id: int, user_id: int, reason: str, delete_message_seconds: int = 0) -> Result: ...
    async def kick(self, guild_id: int, user_id: int, reason: str) -> Result: ...
    async def send_dm(self, user_id: int, text: str) -> Result: ...
    async def post_review(self, case: Case, *, ping: bool) -> tuple[Result, int | None]: ...
    async def update_review(self, case: Case) -> Result: ...
    async def post_reminder(self, case: Case, slot: int) -> Result: ...
    async def notify_owner(self, guild_id: int, kind: str, text: str) -> Result: ...
    async def text_channel_ids(self, guild_id: int) -> list[int]:
        """Text channels where the bot can read the history."""
    async def messages_since(self, guild_id: int, channel_id: int, since: int) -> list[Any] | None:
        """Messages from people in one channel since a unix time, or None when a limit or Discord refused. Read only."""
    async def throttle_status(self, guild_id: int) -> dict[str, int]:
        """Kinds of action that are paused by a rate limit right now, with seconds until each is free."""


class Health(Protocol):
    """What the workflow needs to know about server health, persisted by the health module."""

    def monitoring_active(self, guild_id: int) -> bool: ...
    def destructive_allowed(self, guild_id: int) -> bool: ...
