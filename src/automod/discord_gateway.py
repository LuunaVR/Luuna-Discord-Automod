"""The real Discord side of the gateway ports, built on discord.py.

Nothing in here makes moderation decisions. Every method performs one Discord call,
maps the outcome to succeeded, failed or uncertain, and never lets an exception message
(which could contain request details) travel any further than its type name.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import discord

from . import text as textlib
from . import ui
from .activity import ActivityStore
from .admin import GuildStructure
from .authority import MemberView
from .config import GuildConfig
from .health import ChannelAccess, GuildSnapshot
from .models import Case, CaseStatus
from .ports import OK, ActCheck, MemberLookup, Outcome, Result
from .scanner import PageMessage, ScanBlocked
from .workflow import describe_initial_actions

log = logging.getLogger("automod.discord")

# The most recent messages one channel can contribute to a rescan.
RESCAN_LIMIT_PER_CHANNEL = 500

# Discord's longest timeout. A mute lasts until a moderator resolves the case or this runs out.
TIMEOUT_DAYS = 28


def classify(exc: BaseException) -> Result:
    """Map a discord.py exception to a Result. Only the exception type or HTTP status is kept."""
    if isinstance(exc, discord.NotFound):
        return Result(Outcome.FAILED, "not_found")
    if isinstance(exc, discord.Forbidden):
        return Result(Outcome.FAILED, "forbidden")
    if isinstance(exc, discord.HTTPException):
        status = exc.status
        if 400 <= status < 500 and status != 429:
            return Result(Outcome.FAILED, f"http_{status}")
        return Result(Outcome.UNCERTAIN, f"http_{status}")
    if isinstance(exc, (asyncio.TimeoutError, aiohttp.ClientError, OSError)):
        return Result(Outcome.UNCERTAIN, "network")
    return Result(Outcome.UNCERTAIN, type(exc).__name__)


def member_view(member: discord.Member) -> MemberView:
    perms = member.guild_permissions
    return MemberView(
        user_id=member.id,
        role_ids=frozenset(r.id for r in member.roles if not r.is_default()),
        top_role_position=member.top_role.position,
        is_owner=member.guild.owner_id == member.id,
        administrator=perms.administrator,
        ban_members=perms.ban_members,
        kick_members=perms.kick_members,
        manage_messages=perms.manage_messages,
        manage_roles=perms.manage_roles,
        moderate_members=perms.moderate_members,
        timed_out=member.is_timed_out(),
    )


def is_staff(member: discord.Member) -> bool:
    """Anyone who holds moderation powers is never judged by the automatic system."""
    p = member.guild_permissions
    return p.administrator or p.manage_messages or p.ban_members or p.kick_members or p.manage_guild


def attachment_metadata(message: discord.Message) -> list[dict[str, Any]]:
    """Filename, size and type, plus Discord's own link when it has the expected shape.

    The bot never downloads or opens an attachment. The link is kept only so a moderator can look at an image
    in their own browser while the message is still in the server. Discord removes the file when the message is deleted,
    and the link is signed and expires within about a day anyway.
    """
    found: list[dict[str, Any]] = []
    for a in message.attachments[:20]:
        item: dict[str, Any] = {"name": a.filename[:200], "size": a.size, "content_type": (a.content_type or "")[:100]}
        link = textlib.discord_file_url(getattr(a, "url", "") or "")
        if link is not None:
            item["url"] = link
        found.append(item)
    return found


class DiscordGateway:
    """Implements both the moderation Gateway and the AdminGateway protocols."""

    def __init__(self, client: discord.Client, configs: Any) -> None:
        self.client = client
        self._configs = configs  # ConfigStore, read only

    # Lookups.
    def _guild(self, guild_id: int) -> discord.Guild | None:
        return self.client.get_guild(guild_id)

    async def owner_id(self, guild_id: int) -> int | None:
        guild = self._guild(guild_id)
        return guild.owner_id if guild else None

    async def guild_name(self, guild_id: int) -> str:
        guild = self._guild(guild_id)
        return guild.name if guild else "this server"

    async def get_member(self, guild_id: int, user_id: int) -> MemberLookup:
        guild = self._guild(guild_id)
        if guild is None:
            return MemberLookup("unknown")
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return MemberLookup("absent")
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
                return MemberLookup("unknown")
        return MemberLookup("present", member_view(member))

    async def text_channel_ids(self, guild_id: int) -> list[int]:
        guild = self._guild(guild_id)
        if guild is None:
            return []
        me = guild.me
        found = []
        for channel in guild.text_channels:
            allowed = channel.permissions_for(me)
            if allowed.view_channel and allowed.read_message_history:
                found.append(channel.id)
        return found

    async def messages_since(self, guild_id: int, channel_id: int, since: int) -> list[Any] | None:
        """Read only. People who have left the server are skipped, because nothing can be done about them."""
        from .events import incoming_from_message  # imported here because events itself needs this module

        guild = self._guild(guild_id)
        channel = guild.get_channel(channel_id) if guild is not None else None
        if guild is None or not isinstance(channel, discord.TextChannel):
            return []
        after = datetime.fromtimestamp(since, tz=timezone.utc)
        read: list[Any] = []
        try:
            async for message in channel.history(limit=RESCAN_LIMIT_PER_CHANNEL, after=after, oldest_first=True):
                read.append(message)
            # Members are not all kept in memory, and history only carries users, so the ones not known yet
            # are asked for in groups. Asking also remembers them for the next channel. Anyone Discord does
            # not return has left the server.
            unknown = sorted({m.author.id for m in read if not m.author.bot and guild.get_member(m.author.id) is None})
            for start in range(0, len(unknown), 100):
                await guild.query_members(user_ids=unknown[start:start + 100], limit=100, cache=True)
        except (discord.Forbidden, discord.NotFound):
            return []  # this channel cannot be read after all, which says nothing about the others
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
            return None
        found: list[Any] = []
        for message in read:
            member = guild.get_member(message.author.id)
            if member is None:
                continue
            incoming = incoming_from_message(message, member=member)
            if incoming is not None:
                found.append(incoming)
        await asyncio.sleep(0.2)  # a gentle pace between channels
        return found

    async def can_act(self, guild_id: int, channel_id: int, log_channel_id: int) -> ActCheck:
        """A fresh, non destructive permission check made immediately before acting."""
        guild = self._guild(guild_id)
        if guild is None:
            return ActCheck(False, False, False, False, False)
        me = guild.me
        gp = me.guild_permissions
        log_channel = guild.get_channel(log_channel_id)
        can_log = False
        if isinstance(log_channel, (discord.TextChannel, discord.Thread)):
            p = log_channel.permissions_for(me)
            can_log = p.view_channel and p.send_messages and p.read_message_history
        channel = guild.get_channel_or_thread(channel_id)
        can_delete = bool(channel) and channel.permissions_for(me).manage_messages
        can_mute = gp.moderate_members or gp.administrator
        return ActCheck(can_log, can_delete, can_mute, gp.ban_members or gp.administrator, gp.kick_members or gp.administrator)

    # Moderation actions. Each one is a single Discord call.
    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> Result:
        channel = self.client.get_channel(channel_id)
        if channel is None or not hasattr(channel, "get_partial_message"):
            return Result(Outcome.FAILED, "no_channel")
        try:
            await channel.get_partial_message(message_id).delete()
            return OK
        except discord.NotFound:
            return Result(Outcome.OK, "already_gone")  # reliably reconciled: the message no longer exists
        except Exception as exc:
            return classify(exc)

    async def _member_for_role(self, guild_id: int, user_id: int) -> discord.Member | Result:
        guild = self._guild(guild_id)
        if guild is None:
            return Result(Outcome.FAILED, "no_guild")
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return Result(Outcome.FAILED, "member_gone")
            except Exception as exc:
                return classify(exc)
        return member

    async def timeout_member(self, guild_id: int, user_id: int, reason: str) -> Result:
        """Mute with Discord's own timeout. It is lifted by the same call with no duration."""
        member = await self._member_for_role(guild_id, user_id)
        if isinstance(member, Result):
            return member
        try:
            await member.timeout(timedelta(days=TIMEOUT_DAYS), reason=reason[:400])
            return OK
        except Exception as exc:
            return classify(exc)

    async def clear_timeout(self, guild_id: int, user_id: int, reason: str) -> Result:
        member = await self._member_for_role(guild_id, user_id)
        if isinstance(member, Result):
            return member
        try:
            await member.timeout(None, reason=reason[:400])
            return OK
        except Exception as exc:
            return classify(exc)

    async def is_banned(self, guild_id: int, user_id: int) -> bool | None:
        guild = self._guild(guild_id)
        if guild is None:
            return None
        try:
            await guild.fetch_ban(discord.Object(id=user_id))
            return True
        except discord.NotFound:
            return False
        except Exception:
            return None

    async def ban(self, guild_id: int, user_id: int, reason: str, delete_message_seconds: int = 0) -> Result:
        guild = self._guild(guild_id)
        if guild is None:
            return Result(Outcome.FAILED, "no_guild")
        try:
            await guild.ban(
                discord.Object(id=user_id), reason=reason[:400],
                delete_message_seconds=max(0, min(int(delete_message_seconds), 604800)),  # Discord allows up to 7 days
            )
            return OK
        except Exception as exc:
            return classify(exc)

    async def kick(self, guild_id: int, user_id: int, reason: str) -> Result:
        guild = self._guild(guild_id)
        if guild is None:
            return Result(Outcome.FAILED, "no_guild")
        try:
            await guild.kick(discord.Object(id=user_id), reason=reason[:400])
            return OK
        except Exception as exc:
            return classify(exc)

    async def send_dm(self, user_id: int, text: str) -> Result:
        try:
            user = self.client.get_user(user_id) or await self.client.fetch_user(user_id)
            await user.send(content=text[:2000], allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            return OK
        except Exception as exc:
            return classify(exc)

    # Messages in the moderation logs channel.
    def _log_channel(self, case: Case) -> discord.abc.Messageable | None:
        cfg = self._configs.get(case.guild_id)
        guild = self._guild(case.guild_id)
        if cfg is None or guild is None or cfg.log_channel_id is None:
            return None
        return guild.get_channel(cfg.log_channel_id)

    async def _resolver_name(self, case: Case) -> str | None:
        if case.resolved_by is None:
            return None
        from .events import preferred_name  # imported here because events itself needs this module

        user = self.client.get_user(case.resolved_by)
        if user is None:
            try:
                user = await self.client.fetch_user(case.resolved_by)
            except Exception:
                return None
        return preferred_name(user) or None  # the person's own display name, not the nickname a server gave them

    async def post_review(self, case: Case, *, ping: bool) -> tuple[Result, int | None]:
        channel = self._log_channel(case)
        cfg = self._configs.get(case.guild_id)
        if channel is None or cfg is None:
            return Result(Outcome.FAILED, "no_log_channel"), None
        role_id = cfg.moderator_role_id if ping else None
        view = ui.build_review_view(case, action_summary=describe_initial_actions(case.initial_actions), ping_role_id=role_id)
        try:
            message = await channel.send(view=view, allowed_mentions=ui.review_allowed_mentions(role_id))
            return OK, message.id
        except Exception as exc:
            return classify(exc), None

    async def update_review(self, case: Case) -> Result:
        channel = self._log_channel(case)
        if channel is None or case.review_message_id is None:
            return Result(Outcome.FAILED, "no_review_message")
        view = ui.build_review_view(
            case, action_summary=describe_initial_actions(case.initial_actions),
            resolver_name=await self._resolver_name(case) if case.status is CaseStatus.RESOLVED else None,
        )
        try:
            await channel.get_partial_message(case.review_message_id).edit(view=view, allowed_mentions=discord.AllowedMentions.none())
            return OK
        except Exception as exc:
            return classify(exc)

    async def post_reminder(self, case: Case, slot: int) -> Result:
        channel = self._log_channel(case)
        cfg = self._configs.get(case.guild_id)
        if channel is None or cfg is None:
            return Result(Outcome.FAILED, "no_log_channel")
        reference = None
        if case.review_message_id is not None:
            reference = discord.MessageReference(
                message_id=case.review_message_id, channel_id=channel.id, guild_id=case.guild_id, fail_if_not_exists=False
            )
        try:
            await channel.send(
                view=ui.reminder_view(case, cfg.moderator_role_id), reference=reference,
                allowed_mentions=ui.review_allowed_mentions(cfg.moderator_role_id),
            )
            return OK
        except Exception as exc:
            return classify(exc)

    async def notify_owner(self, guild_id: int, kind: str, text: str) -> Result:
        guild = self._guild(guild_id)
        if guild is None:
            return Result(Outcome.FAILED, "no_guild")
        from .admin_ui import message_view

        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            await owner.send(
                view=message_view("## Automated Moderation Notice", f"**Server:** {_plain(guild.name)}", text),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return OK
        except Exception as exc:
            log.warning("could not notify the owner of guild %s: %s", guild_id, type(exc).__name__)
            return classify(exc)

    # Administration.
    async def owned_guilds(self, user_id: int) -> list[tuple[int, str]]:
        return [(g.id, g.name) for g in self.client.guilds if g.owner_id == user_id]

    async def guild_structure(self, guild_id: int) -> GuildStructure | None:
        guild = self._guild(guild_id)
        if guild is None:
            return None
        return GuildStructure(
            frozenset(r.id for r in guild.roles), frozenset(c.id for c in guild.channels),
            roles=tuple((r.id, r.name) for r in sorted(guild.roles, key=lambda r: -r.position) if not r.is_default() and not r.managed),
            channels=pickable_channels(guild),
        )

    async def snapshot(self, guild_id: int, cfg: GuildConfig) -> GuildSnapshot:
        client = self.client
        intents = client.intents
        intents_ok = bool(intents.guilds and intents.members and intents.guild_messages and intents.message_content and intents.dm_messages)
        guild = self._guild(guild_id)
        if guild is None:
            return GuildSnapshot(connected=client.is_ready(), guild_available=False, intents_ok=intents_ok)
        me = guild.me
        gp = me.guild_permissions
        names = frozenset(name for name, value in gp if value)

        mod = guild.get_role(cfg.moderator_role_id) if cfg.moderator_role_id else None
        log_channel = guild.get_channel(cfg.log_channel_id) if cfg.log_channel_id else None
        log_perms = log_channel.permissions_for(me) if isinstance(log_channel, (discord.TextChannel, discord.Thread)) else None

        monitored = [*guild.text_channels, *guild.voice_channels, *guild.forums]
        access = tuple(
            ChannelAccess(c.id, (p := c.permissions_for(me)).view_channel, p.read_message_history, p.manage_messages)
            for c in monitored
        )
        return GuildSnapshot(
            connected=client.is_ready() and not client.is_closed(),
            guild_available=not guild.unavailable,
            intents_ok=intents_ok,
            bot_permissions=names,
            moderator_role_exists=mod is not None,
            moderator_role_pingable=bool(mod) and (mod.mentionable or gp.mention_everyone or gp.administrator),
            log_channel_exists=log_channel is not None,
            log_can_view=bool(log_perms and log_perms.view_channel),
            log_can_send=bool(log_perms and log_perms.send_messages),
            log_can_read_history=bool(log_perms and log_perms.read_message_history),
            channels=access,
        )


def pickable_channels(guild: Any) -> tuple[tuple[int, str, str], ...]:
    """Text and forum channels in the order the server shows them, grouped by category. Forum posts belong to their forum."""
    found = []
    for category, channels in guild.by_category():
        for channel in channels:
            if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                kind = "Forum" if isinstance(channel, discord.ForumChannel) else ""
                where = category.name if category else ""
                found.append((channel.id, channel.name, " in ".join(p for p in (kind, where) if p)))
    return tuple(found)


def _plain(value: str) -> str:
    from .text import escape_inline

    return escape_inline(value)


# History scanning.
class DiscordHistorySource:
    """Feeds channel history to the scanner. Only author ids and message ids leave this class."""

    def __init__(self, client: discord.Client, activity: ActivityStore) -> None:
        self.client = client
        self.activity = activity

    async def channels(self, guild_id: int) -> list[int]:
        guild = self.client.get_guild(guild_id)
        if guild is None:
            return []
        me = guild.me
        found: dict[int, Any] = {}
        for channel in [*guild.text_channels, *guild.voice_channels, *guild.threads]:
            found[channel.id] = channel
        for channel in [*guild.text_channels, *guild.forums]:
            try:
                async for thread in channel.archived_threads(limit=None):
                    found[thread.id] = thread
            except (discord.Forbidden, discord.HTTPException):
                continue
        readable = []
        for channel_id, channel in found.items():
            p = channel.permissions_for(me)
            if p.view_channel and p.read_message_history:
                readable.append(channel_id)
        return readable

    async def page(self, channel_id: int, before_id: int, limit: int) -> list[PageMessage]:
        channel = self.client.get_channel(channel_id)
        if channel is None:
            # An archived thread is not kept in memory, but it still has history to count, so ask Discord for it.
            try:
                channel = await self.client.fetch_channel(channel_id)
            except discord.NotFound:
                raise ScanBlocked("gone") from None
            except discord.Forbidden:
                raise ScanBlocked("no_access") from None
        out: list[PageMessage] = []
        try:
            async for message in channel.history(limit=limit, before=discord.Object(id=before_id)):
                countable = (
                    not message.author.bot
                    and message.webhook_id is None
                    and message.type in (discord.MessageType.default, discord.MessageType.reply)
                )
                out.append(PageMessage(message.id, message.author.id, countable))
        except (discord.Forbidden, discord.NotFound):
            raise ScanBlocked("no_access") from None
        return out
