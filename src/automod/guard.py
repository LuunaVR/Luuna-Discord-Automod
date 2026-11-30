"""The only route from moderation logic to Discord.

Every method that deletes, bans, kicks, changes roles, sends a direct message, or posts
a message reserves a slot from the persisted ``ActionGuard`` first. A refused action
returns a normal failed result with the detail ``rate_limited`` and never reaches Discord,
so callers handle it like any other clean failure.

There is deliberately no catch all delegation. A method that is not written out here is
not reachable through this class, so a new action cannot slip past the limits.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .admin import GuildStructure
from .config import GuildConfig
from .health import GuildSnapshot
from .models import Case
from .ports import ActCheck, Gateway, MemberLookup, Outcome, Result
from .ratelimit import ActionGuard

log = logging.getLogger("automod.guard")

RATE_LIMITED = Result(Outcome.FAILED, "rate_limited")
# What the workflow asks about before it tells a person that something is about to happen.
STATUS_KINDS = ("ban", "kick", "delete_message", "role_change", "dm", "post")

Escalation = Callable[[str, int], Awaitable[None]]


class GuardedGateway:
    def __init__(self, inner: Gateway, limiter: ActionGuard, on_escalate: Escalation | None = None) -> None:
        self._inner = inner
        self._limiter = limiter
        self._on_escalate = on_escalate

    @property
    def limiter(self) -> ActionGuard:
        return self._limiter

    async def _gate(self, kind: str, guild_id: int = 0, subject: int = 0) -> Result | None:
        decision = self._limiter.reserve(kind, guild_id, subject)
        if decision.allowed:
            return None
        log.warning("%s refused for guild %s (%s), allowed again in %ss", kind, guild_id, decision.reason, decision.retry_after)
        if decision.escalate and self._on_escalate is not None:
            try:
                await self._on_escalate(kind, guild_id)
            except Exception as exc:  # escalation must never break the refusal itself
                log.error("escalation for %s failed: %s", kind, type(exc).__name__)
        return RATE_LIMITED

    def _learn(self, kind: str, guild_id: int, result: Result) -> Result:
        self._limiter.note_result(kind, guild_id, result.detail)
        return result

    # Reads that never act on anyone. Member and ban lookups can hit the network, so they are limited too.
    async def owner_id(self, guild_id: int) -> int | None:
        return await self._inner.owner_id(guild_id)

    async def guild_name(self, guild_id: int) -> str:
        return await self._inner.guild_name(guild_id)

    async def get_member(self, guild_id: int, user_id: int) -> MemberLookup:
        if await self._gate("lookup", guild_id):
            return MemberLookup("unknown")  # unknown is always treated as "do not act"
        return await self._inner.get_member(guild_id, user_id)

    async def is_banned(self, guild_id: int, user_id: int) -> bool | None:
        if await self._gate("lookup", guild_id):
            return None
        return await self._inner.is_banned(guild_id, user_id)

    async def text_channel_ids(self, guild_id: int) -> list[int]:
        return await self._inner.text_channel_ids(guild_id)

    async def messages_since(self, guild_id: int, channel_id: int, since: int) -> list[Any] | None:
        if await self._gate("history", guild_id):
            return None  # reading history has its own limit, so it can never starve the lookups a moderator needs
        return await self._inner.messages_since(guild_id, channel_id, since)

    async def can_act(self, guild_id: int, channel_id: int, log_channel_id: int) -> ActCheck:
        return await self._inner.can_act(guild_id, channel_id, log_channel_id)

    # Actions on people and messages.
    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> Result:
        return await self._gate("delete_message", guild_id) or self._learn(
            "delete_message", guild_id, await self._inner.delete_message(guild_id, channel_id, message_id)
        )

    async def timeout_member(self, guild_id: int, user_id: int, reason: str) -> Result:
        return await self._gate("role_change", guild_id) or self._learn(
            "role_change", guild_id, await self._inner.timeout_member(guild_id, user_id, reason)
        )

    async def clear_timeout(self, guild_id: int, user_id: int, reason: str) -> Result:
        return await self._gate("role_change", guild_id) or self._learn(
            "role_change", guild_id, await self._inner.clear_timeout(guild_id, user_id, reason)
        )

    async def ban(self, guild_id: int, user_id: int, reason: str, delete_message_seconds: int = 0) -> Result:
        return await self._gate("ban", guild_id) or self._learn(
            "ban", guild_id, await self._inner.ban(guild_id, user_id, reason, delete_message_seconds)
        )

    async def kick(self, guild_id: int, user_id: int, reason: str) -> Result:
        return await self._gate("kick", guild_id) or self._learn(
            "kick", guild_id, await self._inner.kick(guild_id, user_id, reason)
        )

    async def send_dm(self, user_id: int, text: str) -> Result:
        # Limited per recipient as well, so one person can never be messaged repeatedly.
        return await self._gate("dm", 0, user_id) or self._learn("dm", 0, await self._inner.send_dm(user_id, text))

    # Messages in the moderation logs channel.
    async def post_review(self, case: Case, *, ping: bool) -> tuple[Result, int | None]:
        denied = await self._gate("post", case.guild_id)
        if denied:
            return denied, None
        result, message_id = await self._inner.post_review(case, ping=ping)
        return self._learn("post", case.guild_id, result), message_id

    async def update_review(self, case: Case) -> Result:
        return await self._gate("post", case.guild_id) or self._learn("post", case.guild_id, await self._inner.update_review(case))

    async def post_reminder(self, case: Case, slot: int) -> Result:
        return await self._gate("post", case.guild_id) or self._learn(
            "post", case.guild_id, await self._inner.post_reminder(case, slot)
        )

    async def notify_owner(self, guild_id: int, kind: str, text: str) -> Result:
        return await self._gate("owner_notice", guild_id) or self._learn(
            "owner_notice", guild_id, await self._inner.notify_owner(guild_id, kind, text)
        )

    async def throttle_status(self, guild_id: int) -> dict[str, int]:
        """Kinds of action that are paused right now, with the seconds until each is free. Uses no slot."""
        waits = {kind: self._limiter.status(kind, guild_id) for kind in STATUS_KINDS}
        return {kind: wait for kind, wait in waits.items() if wait > 0}

    # Administration. These only read from what the bot already knows.
    async def owned_guilds(self, user_id: int) -> list[tuple[int, str]]:
        return await self._inner.owned_guilds(user_id)  # type: ignore[attr-defined]

    async def guild_structure(self, guild_id: int) -> GuildStructure | None:
        return await self._inner.guild_structure(guild_id)  # type: ignore[attr-defined]

    async def snapshot(self, guild_id: int, cfg: GuildConfig) -> GuildSnapshot:
        return await self._inner.snapshot(guild_id, cfg)  # type: ignore[attr-defined]


__all__ = ["GuardedGateway", "RATE_LIMITED"]
