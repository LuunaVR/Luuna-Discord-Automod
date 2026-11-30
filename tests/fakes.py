"""A scriptable fake of the Discord gateway for workflow tests."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from automod.authority import MemberView
from automod.models import Case
from automod.ports import OK, ActCheck, MemberLookup, Outcome, Result

FAILED = Result(Outcome.FAILED, "forbidden")
UNCERTAIN = Result(Outcome.UNCERTAIN, "timeout")


class Clock:
    def __init__(self, start: int) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: int) -> None:
        self.t += seconds


class FakeGateway:
    def __init__(self, owner: int, own_id: int) -> None:
        self.owner = owner
        self.own_id = own_id
        self.members: dict[tuple[int, int], MemberView] = {}
        self.present: dict[tuple[int, int], bool] = {}
        self.banned: set[tuple[int, int]] = set()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.reasons: list[tuple[str, str]] = []  # what was sent to Discord as the reason for each action
        self.script: dict[str, list[Result | Exception]] = defaultdict(list)
        self.act = ActCheck(can_log=True, can_delete=True, can_mute=True)
        self.reviews: list[tuple[Case, bool]] = []
        self.updates: list[Case] = []
        self.reminders: list[tuple[Case, int]] = []
        self.dms: list[tuple[int, str]] = []
        self.owner_notices: list[tuple[int, str, str]] = []
        self.ban_status_unknown = False
        self._next_message_id = 900000000000000000
        self.lookup_unknown: set[tuple[int, int]] = set()
        self.throttled: dict[str, int] = {}
        self.readable_channels: list[int] = []
        self.history: dict[int, list[Any]] = {}
        self.history_refused: set[int] = set()

    # Test setup helpers.
    def add_member(self, guild: int, user: int, *, roles=(), position: int = 0, **perms: bool) -> MemberView:
        view = MemberView(user_id=user, role_ids=frozenset(roles), top_role_position=position, **perms)
        self.members[(guild, user)] = view
        self.present[(guild, user)] = True
        return view

    def names(self, *kinds: str) -> list[str]:
        return [name for name, _ in self.calls if not kinds or name in kinds]

    def _next(self, name: str, args: tuple[Any, ...]) -> Result:
        self.calls.append((name, args))
        queue = self.script[name]
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return OK

    # Gateway protocol.
    async def owner_id(self, guild_id: int) -> int | None:
        return self.owner

    async def guild_name(self, guild_id: int) -> str:
        return "Test Server"

    async def get_member(self, guild_id: int, user_id: int) -> MemberLookup:
        await asyncio.sleep(0)  # a real suspension point, so concurrent callers genuinely interleave
        key = (guild_id, user_id)
        if key in self.lookup_unknown:
            return MemberLookup("unknown")
        if self.present.get(key):
            return MemberLookup("present", self.members[key])
        return MemberLookup("absent")

    async def text_channel_ids(self, guild_id) -> list[int]:
        return list(self.readable_channels)

    async def messages_since(self, guild_id, channel_id, since):
        self.calls.append(("messages_since", (guild_id, channel_id)))
        if channel_id in self.history_refused:
            return None
        return list(self.history.get(channel_id, []))

    async def can_act(self, guild_id, channel_id, log_channel_id) -> ActCheck:
        self.calls.append(("can_act", (guild_id,)))
        return self.act

    async def delete_message(self, guild_id, channel_id, message_id) -> Result:
        return self._next("delete_message", (guild_id, channel_id, message_id))

    async def timeout_member(self, guild_id, user_id, reason) -> Result:
        result = self._next("timeout_member", (guild_id, user_id))
        self.reasons.append(("timeout_member", reason))
        key = (guild_id, user_id)
        if result.ok and key in self.members:
            self.members[key] = MemberView(**{**_asdict(self.members[key]), "timed_out": True})
        return result

    async def clear_timeout(self, guild_id, user_id, reason) -> Result:
        result = self._next("clear_timeout", (guild_id, user_id))
        self.reasons.append(("clear_timeout", reason))
        key = (guild_id, user_id)
        if result.ok and key in self.members:
            self.members[key] = MemberView(**{**_asdict(self.members[key]), "timed_out": False})
        return result

    async def is_banned(self, guild_id, user_id) -> bool | None:
        self.calls.append(("is_banned", (guild_id, user_id)))
        return None if self.ban_status_unknown else (guild_id, user_id) in self.banned

    async def ban(self, guild_id, user_id, reason, delete_message_seconds=0) -> Result:
        result = self._next("ban", (guild_id, user_id, delete_message_seconds))
        self.reasons.append(("ban", reason))
        if result.ok:
            self.banned.add((guild_id, user_id))
            self.present[(guild_id, user_id)] = False
        return result

    async def kick(self, guild_id, user_id, reason) -> Result:
        result = self._next("kick", (guild_id, user_id))
        self.reasons.append(("kick", reason))
        if result.ok:
            self.present[(guild_id, user_id)] = False
        return result

    async def send_dm(self, user_id, text) -> Result:
        result = self._next("send_dm", (user_id,))
        self.dms.append((user_id, text))
        return result

    async def post_review(self, case, *, ping):
        result = self._next("post_review", (case.case_id, ping))
        self.reviews.append((case, ping))
        if not result.ok:
            return result, None
        self._next_message_id += 1
        return OK, self._next_message_id

    async def update_review(self, case) -> Result:
        result = self._next("update_review", (case.case_id,))
        self.updates.append(case)
        return result

    async def post_reminder(self, case, slot) -> Result:
        result = self._next("post_reminder", (case.case_id, slot))
        self.reminders.append((case, slot))
        return result

    async def throttle_status(self, guild_id) -> dict[str, int]:
        return dict(self.throttled)

    async def notify_owner(self, guild_id, kind, text) -> Result:
        result = self._next("notify_owner", (guild_id, kind))
        self.owner_notices.append((guild_id, kind, text))
        return result


def _asdict(view: MemberView) -> dict[str, Any]:
    return {name: getattr(view, name) for name in view.__slots__}
