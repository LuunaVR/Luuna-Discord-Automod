"""The running bot: gateway events, interactions and background upkeep.

Everything that decides what is allowed lives in the workflow, admin and health
modules. This file only connects Discord events to them. The token is shared with other
bots, so an interaction is acted on only when its id is in our namespace and, for cases,
when it matches a case in this server and the message it came from.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import discord

from . import __version__, admin_ui, console_ui, db, ids, maintenance, modals, notices
from . import ui as case_ui
from .activity import ActivityStore
from .admin import AdminService, Session, probe_database
from .config import AppSettings, ConfigStore
from .console import LOG_LEVELS, Console
from .detection import CUSTOM_CATEGORIES
from .discord_gateway import DiscordGateway, DiscordHistorySource, classify
from .guard import GuardedGateway
from .ratelimit import ActionGuard
from .events import could_be_flagged, image_count, incoming_from_message, is_user_message, preferred_name
from .health import HealthStore
from .models import CaseStatus
from .scanner import HistoryScanner
from .workflow import ModerationService, RescanReport, describe_initial_actions

log = logging.getLogger("automod.bot")

HEALTH_INTERVAL = 300
REMINDER_INTERVAL = 60
RECONCILE_INTERVAL = 120
SESSION_INTERVAL = 60
SCAN_INTERVAL = 600
MAINTENANCE_INTERVAL = 6 * 3600
RECHECK_DEBOUNCE = 5
AUDIT_LOOKBACK_SECONDS = 30

SESSION_ENDED = "This session has ended. Send automod again to continue."
CONFIG_KEYS = {
    "cfg_logs": ("log_channel_id", True),
    "cfg_mod": ("moderator_role_id", True),
    "cfg_exempt_roles": ("exempt_role_ids", False),
    "cfg_exempt_channels": ("exempt_channel_ids", False),
    "cfg_promo": ("promo_channel_ids", False),
    "cfg_showcase": ("showcase_channel_ids", False),
}


def build_intents() -> discord.Intents:
    """Only what moderation needs. No presences, no voice, no reactions."""
    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True  # privileged: joins, member lookups for exemptions
    intents.guild_messages = True
    intents.dm_messages = True  # the owner administration trigger
    intents.message_content = True  # privileged: required to read advertisements
    intents.moderation = True  # bans and audit log events
    return intents


def _name_of(message: discord.Message) -> str:
    """The name the author shows in the server, for the cheap check before any lookups."""
    return str(getattr(message.author, "display_name", "") or "")


class AutoModClient(discord.Client):
    """Deliberately has no command tree, never syncs commands and never sets a presence."""

    def __init__(self, settings: AppSettings, conn: sqlite3.Connection) -> None:
        super().__init__(intents=build_intents(), chunk_guilds_at_startup=False, max_messages=None)
        self.settings = settings
        self.conn = conn
        self.configs = ConfigStore(conn)
        self.counts = ActivityStore(conn)
        self.health = HealthStore(conn)
        self.limiter = ActionGuard(conn)
        # The only route to Discord for anything that acts. Nothing may call the adapter directly.
        self.gateway = GuardedGateway(DiscordGateway(self, self.configs), self.limiter, on_escalate=self._on_rate_escalation)
        self.service = ModerationService(
            conn, self.gateway, own_user_id=0, health=self.health, stopped=self.limiter.is_paused
        )
        self.admin = AdminService(conn, self.gateway, maintainer_id=settings.maintainer_id)
        # The maintainer console edits limits and phrases live. It shares this process's limiter and breaker.
        self.console = Console(conn, self.limiter, self.service.breaker, data_dir=settings.data_dir, version=__version__)
        self.console.load_phrases()
        self.history = DiscordHistorySource(self, self.counts)
        self.scanner = HistoryScanner(self.counts, self.history, max_concurrency=2, requests_per_second=4.0)
        self._started = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._scan_lock = asyncio.Lock()
        self._recheck_tasks: dict[int, asyncio.Task[Any]] = {}
        self._known_channels: dict[int, set[int]] = {}
        self._last_backup = 0.0

    # Lifecycle.
    async def on_ready(self) -> None:
        assert self.user is not None
        self.service.own_user_id = self.user.id
        log.info("connected to %d servers", len(self.guilds))
        await self._recheck_all("startup")
        self._write_heartbeat()
        if self._started:
            return  # a reconnect: checks above are enough
        self._started = True
        for loop in (self._health_loop, self._reminder_loop, self._reconcile_loop, self._session_loop,
                     self._scan_loop, self._maintenance_loop, self._notice_loop):
            self._tasks.append(asyncio.create_task(self._guard(loop)))

    async def on_resumed(self) -> None:
        await self._recheck_all("reconnect")

    async def close(self) -> None:
        for task in [*self._tasks, *self._recheck_tasks.values()]:
            task.cancel()
        await super().close()

    async def _guard(self, loop) -> None:
        """Run a background loop forever. A failure is logged and retried, never fatal."""
        while True:
            try:
                await loop()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("background task %s failed: %s", loop.__name__, type(exc).__name__)
                await asyncio.sleep(30)

    # Messages.
    async def on_message(self, message: discord.Message) -> None:
        if self.user is not None and message.author.id == self.user.id:
            return
        if message.guild is None:
            await self._on_direct_message(message)
            return
        await self._on_guild_message(message, is_edit=False)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        message = payload.message
        if message.guild is None or not is_user_message(message) or not self.configs.get(message.guild.id):
            return
        if not could_be_flagged(message.content or "", image_count(message), _name_of(message)):
            return
        await self._on_guild_message(message, is_edit=True)

    async def _on_guild_message(self, message: discord.Message, *, is_edit: bool) -> None:
        guild_id = message.guild.id  # type: ignore[union-attr]
        counted = False
        try:
            if could_be_flagged(message.content or "", image_count(message), _name_of(message)) and self.configs.get(guild_id) is not None:
                member = await self._member_for(message) if isinstance(message.author, discord.User) else None
                incoming = incoming_from_message(message, is_edit=is_edit, member=member)
                if incoming is not None:
                    await self.service.handle_message(incoming)
            counted = not is_edit and is_user_message(message)
        except Exception as exc:
            log.error("message handling failed in guild %s: %s", guild_id, type(exc).__name__)
        finally:
            # Counted after detection, so "prior messages" never includes the message being judged.
            if counted:
                self._count_live(message)
                self.service.note_message(guild_id, message.author.id, message.channel.id, message.id)

    async def _preferred_name(self, user_id: int) -> str | None:
        """A person's own display name, never the nickname a server gave them."""
        user = self.get_user(user_id)
        if user is None:
            try:
                user = await self.fetch_user(user_id)
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
                return None
        return preferred_name(user) or None

    def _count_live(self, message: discord.Message) -> None:
        guild_id = message.guild.id  # type: ignore[union-attr]
        known = self._known_channels.setdefault(guild_id, self.counts.known_channels(guild_id))
        if message.channel.id not in known and self.counts.has_scan(guild_id):
            self.counts.ensure_channels(guild_id, [message.channel.id], datetime.now(timezone.utc))
            known.add(message.channel.id)
        self.counts.record_live(guild_id, message.channel.id, message.id, message.author.id)

    async def _member_for(self, message: discord.Message) -> discord.Member | None:
        guild = message.guild
        assert guild is not None
        member = guild.get_member(message.author.id)
        if member is None:
            with contextlib.suppress(discord.HTTPException):
                member = await guild.fetch_member(message.author.id)
        return member

    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._register_channel(channel.guild.id, channel.id)
        self._schedule_recheck(channel.guild.id)

    async def on_thread_create(self, thread: discord.Thread) -> None:
        await self._register_channel(thread.guild.id, thread.id)

    async def _register_channel(self, guild_id: int, channel_id: int) -> None:
        if self.counts.has_scan(guild_id):
            self.counts.ensure_channels(guild_id, [channel_id], datetime.now(timezone.utc))
            self._known_channels.setdefault(guild_id, set()).add(channel_id)

    # Direct messages: owner administration.
    async def _on_direct_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        try:
            # The menu message already on screen is reused, so asking again does not pile up new ones.
            earlier = self.admin.sessions.menu_message(message.author.id)
            result = await self.admin.handle_dm(message.author.id, message.content or "")
            if result.kind == "ignore" or result.session is None:
                return
            session = result.session
            if result.kind == "maintainer":
                status = self.console.status(self.health, self.configs)
                view = console_ui.home_view(session.id, status, owns_servers=bool(result.servers))
            elif result.kind == "panel":
                data = await self.admin.panel(session)
                view = admin_ui.panel_view(session.id, data)
            else:
                chunk, has_prev, has_next = self.admin.page_of_servers(session, list(result.servers))
                view = admin_ui.server_select_view(session.id, chunk, has_prev=has_prev, has_next=has_next)
            sent = await self._present(message.channel, message.author.id, earlier, view)
            if sent is not REFUSED:
                session.channel_id, session.message_id = sent.channel.id, sent.id
        except Exception as exc:
            log.error("administration request failed: %s", type(exc).__name__)

    async def _present(self, channel: Any, user_id: int, earlier: int | None, view: discord.ui.LayoutView) -> Any:
        """Edit the earlier menu message when there is one, and send a new one only when there is not."""
        partial = getattr(channel, "get_partial_message", None)
        if earlier is not None and partial is not None:
            try:
                edited = await self._edit(partial(earlier), view=view)
                if edited is not REFUSED and edited is not None:
                    return edited
            except discord.HTTPException:
                pass  # the message was deleted, so a new one is sent
        return await self._send(channel, "admin_reply", subject=user_id, view=view)

    # Members and moderation events.
    async def on_member_join(self, member: discord.Member) -> None:
        if self.configs.get(member.guild.id) is not None:
            await self.service.on_member_join(member.guild.id, member.id)

    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        if self.service.cases.open_case_for_user(guild.id, user.id) is None:
            return  # no pending case: nothing to reconcile, and no audit log query
        actor, reason = await self._audit_actor(guild, discord.AuditLogAction.ban, user.id)
        await self.service.on_external_ban(guild.id, user.id, moderator_id=actor, reason=reason)

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        guild = self.get_guild(payload.guild_id)
        if guild is None or self.service.cases.open_case_for_user(guild.id, payload.user.id) is None:
            return
        actor, reason = await self._audit_actor(guild, discord.AuditLogAction.kick, payload.user.id, found_required=True)
        if actor is not _NOT_FOUND:
            await self.service.on_external_kick(guild.id, payload.user.id, moderator_id=actor, reason=reason)
        # Otherwise it was a voluntary departure. The case simply stays pending.

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if self.configs.get(after.guild.id) is None:
            return
        if before.is_timed_out() and not after.is_timed_out():
            await self.service.on_mute_removed(after.guild.id, after.id)

    async def _audit_actor(self, guild: discord.Guild, action: discord.AuditLogAction, target_id: int,
                           found_required: bool = False) -> tuple[Any, str | None]:
        """Who performed a ban or kick, when it can be reliably identified.

        Returns (moderator id or None, reason). Because the token is shared, actions taken by
        this bot account cannot be attributed to a person and are reported as unidentified.
        With ``found_required`` the first value is a sentinel when no matching entry exists,
        which is how a voluntary leave is told apart from a kick.
        """
        for delay in (2, 3):
            await asyncio.sleep(delay)  # audit log entries lag behind the gateway event
            try:
                async for entry in guild.audit_logs(limit=10, action=action):
                    target = getattr(entry, "target", None)
                    if target is None or target.id != target_id:
                        continue
                    age = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
                    if age > AUDIT_LOOKBACK_SECONDS:
                        continue
                    actor = entry.user.id if entry.user else None
                    if actor == (self.user.id if self.user else None):
                        actor = None
                    return actor, entry.reason
            except (discord.Forbidden, discord.HTTPException):
                break
        return (_NOT_FOUND if found_required else None), None

    # Server structure changes trigger a debounced health check.
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        self._schedule_recheck(after.guild.id)

    async def on_guild_role_delete(self, role: discord.Role) -> None:
        self._schedule_recheck(role.guild.id)

    async def on_guild_channel_update(self, before: Any, after: Any) -> None:
        self._schedule_recheck(after.guild.id)

    async def on_guild_channel_delete(self, channel: Any) -> None:
        self._schedule_recheck(channel.guild.id)

    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        self._schedule_recheck(after.id)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        self._schedule_recheck(guild.id)

    def _schedule_recheck(self, guild_id: int) -> None:
        if self.configs.get(guild_id) is None:
            return
        previous = self._recheck_tasks.pop(guild_id, None)
        if previous:
            previous.cancel()

        async def later() -> None:
            await asyncio.sleep(RECHECK_DEBOUNCE)
            await self._check_guild(guild_id)

        self._recheck_tasks[guild_id] = asyncio.create_task(later())

    # Interactions.
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type not in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            return
        data: dict[str, Any] = interaction.data or {}  # type: ignore[assignment]
        custom_id = data.get("custom_id")
        if not ids.is_ours(custom_id):
            return  # another bot's control: never answered, never touched
        who = getattr(interaction.user, "id", 0)
        if not self.limiter.reserve("interaction", interaction.guild_id or 0, who).allowed:
            return  # someone is clicking far faster than a person can. Ignored, so spam cannot cause work or output.
        try:
            if (ref := ids.parse_case(custom_id)) is not None:
                await self._case_interaction(interaction, ref, data)
            elif (admin_ref := ids.parse_admin(custom_id)) is not None:
                await self._admin_interaction(interaction, admin_ref, data)
            else:
                await self._say(interaction, "This control is not valid.")
        except Exception as exc:
            log.error("interaction failed: %s", type(exc).__name__)
            with contextlib.suppress(Exception):
                await self._say(interaction, "Something went wrong. Please try again.")

    # Everything the bot itself sends or edits passes through the limiter, just like moderation actions.
    async def _send(self, target: Any, kind: str, *, guild_id: int = 0, subject: int = 0, **kwargs: Any) -> Any:
        """Send a message if the limit allows. Returns REFUSED when a limit applies."""
        decision = self.limiter.reserve(kind, guild_id, subject)
        if not decision.allowed:
            log.warning("%s refused (%s), allowed again in %ss", kind, decision.reason, decision.retry_after)
            return REFUSED
        try:
            return await target.send(**kwargs)
        except discord.HTTPException as exc:
            self.limiter.note_result(kind, guild_id, classify(exc).detail)
            raise

    async def _edit(self, message: Any, *, guild_id: int = 0, **kwargs: Any) -> Any:
        """Edit a message if the limit allows. Returns REFUSED when a limit applies."""
        decision = self.limiter.reserve("post", guild_id)
        if not decision.allowed:
            log.warning("message edit refused (%s), allowed again in %ss", decision.reason, decision.retry_after)
            return REFUSED
        try:
            return await message.edit(**kwargs)
        except discord.HTTPException as exc:
            self.limiter.note_result("post", guild_id, classify(exc).detail)
            raise

    async def _on_rate_escalation(self, kind: str, guild_id: int) -> None:
        """A limit was hit repeatedly. Pause automatic action for that server and tell the people responsible."""
        now = self.service.now()
        log.error("action limit for %s reached repeatedly in guild %s", kind, guild_id)
        notices.queue_notification(
            self.settings.data_dir / "notifications", {"kind": "rate_limit", "action": kind, "refused": 3},
            datetime.now(timezone.utc),
        )
        if guild_id and kind in ("delete_message", "role_change"):
            # Automatic deletion and muting stop until the owner rechecks. Moderators are still alerted.
            if self.service.breaker.trip(guild_id, f"the {kind.replace('_', ' ')} limit was reached repeatedly", now):
                await self.gateway.notify_owner(
                    guild_id, "rate_limit",
                    "Automatic moderation is paused because an action limit was reached repeatedly. "
                    "Send automod to me in a direct message and use Recheck once you have looked into it.",
                )

    @staticmethod
    async def _say(interaction: discord.Interaction, text: str, *, view: discord.ui.LayoutView | None = None) -> None:
        mentions = discord.AllowedMentions.none()
        if interaction.response.is_done():
            if view is not None:
                await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=mentions)
            else:
                await interaction.followup.send(content=text, ephemeral=True, allowed_mentions=mentions)
        elif view is not None:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=mentions)
        else:
            await interaction.response.send_message(content=text, ephemeral=True, allowed_mentions=mentions)

    async def _case_interaction(self, interaction: discord.Interaction, ref: ids.CaseRef, data: dict[str, Any]) -> None:
        if interaction.guild_id != ref.guild_id or interaction.user is None:
            await self._say(interaction, "This control is not available here.")
            return
        case = self.service.cases.get(ref.guild_id, ref.case_id)
        if case is None:
            await self._say(interaction, "This case could not be found.")
            return
        if interaction.type is discord.InteractionType.component:
            message = interaction.message
            ephemeral = bool(message and message.flags.ephemeral)
            if message is None or self.user is None or message.author.id != self.user.id or (
                not ephemeral and message.id != case.review_message_id
            ):
                await self._say(interaction, "This control is not valid.")
                return

        user_id = interaction.user.id
        if ref.action == "review":
            opened = await self.service.open_review(ref.guild_id, ref.case_id, user_id)
            if not opened.allowed:
                await self._say(interaction, opened.message)
                return
            await interaction.response.send_modal(
                modals.review_modal(ref.guild_id, ref.case_id, list(opened.actions), opened.recommended)
            )
        elif ref.action == "details":
            if not await self.service.can_view_details(ref.guild_id, user_id):
                await self._say(interaction, "You do not have permission to view this case.")
                return
            views = case_ui.build_details_views(
                case, action_summary=describe_initial_actions(case.initial_actions),
                attachments_note=_attachments_note(case.attachments, resolved=case.status is CaseStatus.RESOLVED),
                resolver_name=await self._preferred_name(case.resolved_by) if case.resolved_by else None,
            )
            none = discord.AllowedMentions.none()
            await interaction.response.send_message(view=views[0], ephemeral=True, allowed_mentions=none)
            for extra in views[1:]:
                await interaction.followup.send(view=extra, ephemeral=True, allowed_mentions=none)
        elif ref.action == "review_modal":
            if not self.limiter.reserve("review_submit", ref.guild_id, user_id).allowed:
                await self._say(interaction, "You are submitting reviews too quickly. Wait a moment and try again.")
                return
            action, reason = modals.parse_review_submission(data)
            await interaction.response.defer(ephemeral=True)
            outcome = await self.service.submit_review(ref.guild_id, ref.case_id, user_id, action or "", reason)
            if outcome.status == "resolved":
                await self._say(interaction, outcome.message)
            elif outcome.status == "invalid":
                await self._say(interaction, outcome.message, view=case_ui.retry_view(case, outcome.message))
            else:
                await self._say(interaction, outcome.message)
        # The resolved button is disabled, so a click on it never arrives.

    async def _admin_interaction(self, interaction: discord.Interaction, ref: ids.AdminRef, data: dict[str, Any]) -> None:
        if interaction.guild_id is not None or interaction.user is None:
            await self._say(interaction, "Administration is only available in direct messages.")
            return
        session, reason = await self.admin.authorize(ref.session, interaction.user.id)
        if session is None:
            await self._say(interaction, SESSION_ENDED if reason != "foreign" else "This control is not available.")
            return
        values = [v for v in data.get("values", []) if isinstance(v, str)]
        if ref.action.startswith("m_"):
            await self._console_interaction(interaction, session, ref.action, values, data)
            return
        action = ref.action
        maintainer_back = "m_home" if session.maintainer else ("panel_back" if len(session.server_ids) > 1 else None)

        async def show(view: discord.ui.LayoutView) -> None:
            await interaction.response.edit_message(view=view)

        async def show_panel() -> None:
            session.pick = None
            await show(admin_ui.panel_view(session.id, await self.admin.panel(session), back=maintainer_back))

        async def show_configure(notice: str | None = None) -> None:
            session.pick = None
            guild_id = session.guild_id or 0
            await show(admin_ui.configure_view(
                session.id, self.admin.current_config(guild_id), structure=await self.admin.structure(guild_id),
                pending=session.pending, notice=notice,
            ))

        async def show_picker(short: str, notice: str | None = None) -> None:
            guild_id = session.guild_id or 0
            view, shown = admin_ui.picker_view(
                session.id, short, self.admin.current_config(guild_id), await self.admin.structure(guild_id),
                session.pending, session.pick_page, notice, show_all=session.pick_all,
            )
            session.pick, session.pick_shown = short, shown
            await show(view)

        if action == "server_select":
            guild_id = await self.admin.choose_server(session, values[0] if values else "")
            if guild_id is None:
                await self._say(interaction, "That server is not available.")
                return
            session.pending.clear()
            await show_panel()
        elif action in ("page_prev", "page_next"):
            session.page = max(0, session.page + (1 if action == "page_next" else -1))
            owned = await self.admin._owned(interaction.user.id)  # revalidated ownership list
            chunk, has_prev, has_next = self.admin.page_of_servers(session, owned)
            await show(admin_ui.server_select_view(
                session.id, chunk, has_prev=has_prev, has_next=has_next, back="m_home" if session.maintainer else None))
        elif action == "panel_back":
            session.guild_id, session.page, session.pick = None, 0, None
            session.pending.clear()
            owned = await self.admin._owned(interaction.user.id)
            chunk, has_prev, has_next = self.admin.page_of_servers(session, owned)
            await show(admin_ui.server_select_view(session.id, chunk, has_prev=has_prev, has_next=has_next))
        elif action == "back_panel":
            await show_panel()
        elif action == "recheck":
            report, closed = await self.admin.recheck(session)
            await show(admin_ui.recheck_view(report, closed, session_id=session.id))
        elif action == "configure":
            await show_configure()
        elif action.startswith("pick_") and action[5:] in admin_ui.SETTINGS and admin_ui.SETTINGS[action[5:]][3] != "user":
            session.pick_page, session.pick_all = 0, False
            await show_picker(action[5:])
        elif action == "pick_suggested":
            if session.pick is None:
                await self._say(interaction, "Open a setting first.")
                return
            session.pick_page, session.pick_all = 0, False
            await show_picker(session.pick)
        elif action in ("pick_prev", "pick_next"):
            if session.pick is None:
                await self._say(interaction, "Open a setting first.")
                return
            session.pick_page = max(0, session.pick_page + (1 if action == "pick_next" else -1))
            await show_picker(session.pick)
        elif action == "pick_clear":
            if session.pick is None:
                await self._say(interaction, "Open a setting first.")
                return
            _, key, single, _ = admin_ui.SETTINGS[session.pick]
            session.pending[key] = None if single else []
            await show_picker(session.pick, "Cleared.")
        elif action == "pick_back":
            await show_configure()
        elif action in CONFIG_KEYS:
            short = action[4:]
            if session.pick != short:
                await self._say(interaction, "Open that setting first.")
                return
            key, single = CONFIG_KEYS[action]
            # Only what the menu offered is accepted, so a forged value cannot reach the configuration.
            chosen = {int(v) for v in values if v.isdigit() and int(v) in session.pick_shown}
            if single:
                session.pending[key] = next(iter(chosen), None)
            else:
                current = set(admin_ui.effective(self.admin.current_config(session.guild_id or 0), session.pending, key))
                session.pending[key] = sorted((current - session.pick_shown) | chosen)
            if admin_ui.SHOW_ALL in values and short in admin_ui.SUGGESTIONS:
                session.pick_page, session.pick_all = 0, True  # the choices made so far are kept
            await show_picker(short)
        elif action == "trusted":
            current = admin_ui.effective(self.admin.current_config(session.guild_id or 0), session.pending, "trusted_user_ids")
            await interaction.response.send_modal(modals.trusted_modal(session.id, current))
        elif action == "trusted_modal":
            found, errors = modals.parse_trusted_values(modals.modal_values(data))
            if found is None:
                await self._say(interaction, " ".join(errors))
                return
            session.pending["trusted_user_ids"] = found
            await show_configure("Trusted users are ready. Select Save to apply them.")
        elif action == "save":
            if not session.pending:
                await self._say(interaction, "There is nothing to save yet.")
                return
            result = await self.admin.save_config(session, session.pending)
            if not result.ok:
                await self._say(interaction, result.message)  # the screen stays open so it can be corrected
                return
            assert result.report is not None
            session.pending.clear()
            await show(admin_ui.recheck_view(result.report, False, "Configuration Saved", session_id=session.id))
        elif action == "detection":
            await interaction.response.send_modal(modals.detection_modal(session.id, self.admin.current_config(session.guild_id or 0)))
        elif action == "detection_modal":
            updates, errors = modals.parse_detection_values(modals.modal_values(data))
            if updates is None:
                await self._say(interaction, " ".join(errors))
                return
            session.pending["detection"] = {**session.pending.get("detection", {}), **updates["detection"]}
            session.pending["reminder_offsets"] = updates["reminder_offsets"]
            await show_configure("Detection settings are ready. Select Save to apply them.")
        elif action == "notifications":
            await interaction.response.send_modal(modals.notifications_modal(session.id, self.admin.current_config(session.guild_id or 0)))
        elif action == "notifications_modal":
            updates = modals.parse_notification_values(modals.modal_values(data))
            session.pending["templates"] = {**session.pending.get("templates", {}), **updates["templates"]}
            session.pending["template_enabled"] = {**session.pending.get("template_enabled", {}), **updates["template_enabled"]}
            await show_configure("Notification settings are ready. Select Save to apply them.")
        elif action == "toggle_live":
            current = bool(session.pending["showcase_live"]) if "showcase_live" in session.pending else \
                self.admin.current_config(session.guild_id or 0).showcase_live
            session.pending["showcase_live"] = not current
            await show_configure()
        elif action == "rescan":
            guild_id = session.guild_id or 0
            await show(admin_ui.rescan_progress_view())
            try:
                report = await self.service.rescan_recent(guild_id)
            except Exception as exc:
                log.error("rescan failed in guild %s: %s", guild_id, type(exc).__name__)
                report = RescanReport(problem="The rescan could not finish. Try again in a minute.")
            await interaction.edit_original_response(view=admin_ui.rescan_view(session.id, guild_id, report))
        elif action == "test":
            await interaction.response.send_modal(modals.simulation_modal(session.id))
        elif action == "test_modal":
            v = modals.modal_values(data)
            first = lambda key: (v.get(key) or [""])[0]  # noqa: E731
            outcome = self.admin.run_test(
                session, first("message"), first("account_age"), first("days_joined"), first("previous"), first("user_id"))
            log.info(
                "detection test: ok=%s detected=%s message_chars=%d account_age=%r days_joined=%r previous=%r",
                outcome.ok, outcome.detected, len(first("message")), first("account_age")[:8], first("days_joined")[:8], first("previous")[:8],
            )
            if not outcome.ok:
                await self._say(interaction, "; ".join(outcome.errors))  # nothing was simulated, so the screen stays open
                return
            session.test_case = (outcome.user_id, first("message")) if outcome.sendable and outcome.user_id else None
            await show(admin_ui.simulation_result_view(outcome, session.id))
        elif action == "test_send":
            pending_case, session.test_case = session.test_case, None
            if pending_case is None:
                await self._say(interaction, "Run a test with a user ID first.")
                return
            _, text = await self.service.send_test_case(session.guild_id or 0, pending_case[0], pending_case[1])
            await show(admin_ui.with_buttons(
                admin_ui.message_view("## Test Case", text,
                                      "-# Resolving it takes no action on anyone and sends nothing to them."),
                admin_ui._button("Test Again", "test", session.id, primary=True), admin_ui.back_button(session.id)))

    async def _console_interaction(self, interaction: discord.Interaction, session: Session, action: str,
                                   values: list[str], data: dict[str, Any]) -> None:
        """The maintainer console. Only the maintainer set in the environment, in their own session, gets any of this."""
        actor = interaction.user.id if interaction.user else 0
        if not session.maintainer or self.settings.maintainer_id is None or actor != self.settings.maintainer_id:
            await self._say(interaction, "This control is not available.")
            return
        console = self.console
        pending = session.pending
        first = values[0] if values else ""

        async def show(view: discord.ui.LayoutView) -> None:
            await interaction.response.edit_message(view=view)

        async def home(notice: str | None = None) -> None:
            owned = await self.admin._owned(actor)
            await show(console_ui.home_view(session.id, console.status(self.health, self.configs), owns_servers=bool(owned), notice=notice))

        def category() -> str | None:
            value = pending.get("m_category")
            return value if value in CUSTOM_CATEGORIES else None

        def kind() -> str | None:
            value = pending.get("m_kind")
            return value if value in console.limit_kinds() else None

        async def logs(notice: str | None = None) -> None:
            level = pending.get("m_level", "all")
            await show(console_ui.logs_view(session.id, console.read_log(level, pending.get("m_page", 0)), level, notice=notice))

        if action == "m_home":
            await home()
        elif action == "m_status":
            await show(console_ui.status_view(session.id, console.status(self.health, self.configs)))
        elif action in ("m_stop", "m_resume"):
            outcome = console.set_stopped(actor, action == "m_stop")
            await home(outcome.message)
        elif action == "m_servers":
            owned = await self.admin._owned(actor)
            session.server_ids = tuple(g for g, _ in owned)
            if not owned:
                await home("You do not own any servers.")
            elif len(owned) == 1:
                session.guild_id = owned[0][0]
                await show(admin_ui.panel_view(session.id, await self.admin.panel(session), back="m_home"))
            else:
                chunk, has_prev, has_next = self.admin.page_of_servers(session, owned)
                await show(admin_ui.server_select_view(session.id, chunk, has_prev=has_prev, has_next=has_next, back="m_home"))
        # Rules.
        elif action == "m_rules":
            await show(console_ui.rules_view(session.id, console.phrase_counts()))
        elif action == "m_rule_class":
            if first not in CUSTOM_CATEGORIES:
                await self._say(interaction, "That category is not available.")
                return
            pending["m_category"] = first
            await show(console_ui.rule_category_view(session.id, first, console.phrases(first)))
        elif action == "m_rule_edit":
            chosen = category()
            if chosen is None:
                await self._say(interaction, "Select a category first.")
                return
            await interaction.response.send_modal(console_ui.rule_modal(session.id, chosen, console.phrases(chosen)))
        elif action == "m_rule_modal":
            chosen = category()
            if chosen is None:
                await self._say(interaction, "Select a category first.")
                return
            text = (modals.modal_values(data).get("phrases") or [""])[0]
            outcome = console.save_phrases(actor, chosen, text)
            await show(console_ui.rule_category_view(session.id, chosen, console.phrases(chosen), notice=outcome.message))
        # Limits.
        elif action == "m_limits":
            await show(console_ui.limits_view(session.id))
        elif action == "m_limit_kind":
            if first not in console.limit_kinds():
                await self._say(interaction, "That action is not available.")
                return
            pending["m_kind"] = first
            await show(console_ui.limit_kind_view(session.id, first, console.limit_lines(first)))
        elif action == "m_limit_edit":
            chosen = kind()
            if chosen is None:
                await self._say(interaction, "Select an action first.")
                return
            await interaction.response.send_modal(console_ui.limit_modal(session.id, chosen, console.limit_lines(chosen)))
        elif action == "m_limit_modal":
            chosen = kind()
            if chosen is None:
                await self._say(interaction, "Select an action first.")
                return
            submitted = modals.modal_values(data)
            raw = [(submitted.get(f"v{i}") or [""])[0] for i in range(len(console.limit_lines(chosen)))]
            outcome = console.save_limits(actor, chosen, raw)
            await show(console_ui.limit_kind_view(session.id, chosen, console.limit_lines(chosen), notice=outcome.message))
        elif action == "m_limit_reset":
            chosen = kind()
            if chosen is None:
                await self._say(interaction, "Select an action first.")
                return
            outcome = console.reset_limits(actor, chosen)
            await show(console_ui.limit_kind_view(session.id, chosen, console.limit_lines(chosen), notice=outcome.message))
        # Logs.
        elif action == "m_logs":
            pending["m_page"] = 0
            await logs()
        elif action == "m_log_level":
            if first in LOG_LEVELS:
                pending["m_level"], pending["m_page"] = first, 0
            await logs()
        elif action in ("m_log_older", "m_log_newer"):
            pending["m_page"] = max(0, pending.get("m_page", 0) + (1 if action == "m_log_older" else -1))
            await logs()
        elif action == "m_log_refresh":
            await logs("Refreshed.")
        elif action == "m_audit":
            await show(console_ui.audit_view(session.id, console.audit()))
        elif action == "m_log_file":
            path = console.log_path()
            try:
                content = path.read_bytes()[-1_000_000:]
            except OSError:
                content = b""
            if not content:
                await self._say(interaction, "There is no log file yet.")
                return
            await interaction.response.send_message(file=discord.File(io.BytesIO(content), filename="automod-log.txt"))

    # Background work.
    async def _recheck_all(self, reason: str) -> None:
        for guild_id in self.configs.guild_ids():
            if self.get_guild(guild_id) is not None:
                await self._check_guild(guild_id)

    async def _check_guild(self, guild_id: int) -> None:
        report = await self.admin.preflight(guild_id)
        kind = self.health.notification_due(guild_id, report, int(time.time()))
        if kind == "failure":
            problems = "\n".join(f"- {c.label}" for c in report.failed_critical[:10])
            await self.gateway.notify_owner(
                guild_id, "health",
                f"Automatic moderation is paused until these are fixed:\n{problems}\n\nSend automod to me in a direct message and use Recheck afterwards.",
            )
        elif kind == "recovered":
            await self.gateway.notify_owner(guild_id, "health", "All checks pass again and automatic moderation is working.")

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(HEALTH_INTERVAL)
            await self._recheck_all("periodic")
            self._write_heartbeat()

    def _write_heartbeat(self) -> None:
        """Tell the updater which version is running and that it is up. Server health is not part of this."""
        usable, current = probe_database(self.conn)
        notices.write_health_file(
            self.settings.data_dir, __version__, db.current_version(self.conn),
            usable and current and self.is_ready(), datetime.now(timezone.utc),
        )

    async def _notice_loop(self) -> None:
        """Deliver update messages the separate updater queued for the maintainer."""
        while True:
            await asyncio.sleep(REMINDER_INTERVAL)
            maintainer = self.settings.maintainer_id
            if maintainer is None:
                continue
            for path, text in notices.pending_notifications(self.settings.data_dir / "notifications"):
                try:
                    user = self.get_user(maintainer) or await self.fetch_user(maintainer)
                    sent = await self._send(user, "dm", subject=maintainer, view=admin_ui.message_view(text),
                                            allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, AttributeError):
                    break  # try again on the next pass, the message stays queued
                if sent is REFUSED:
                    break  # a limit applies right now, so it stays queued
                path.unlink(missing_ok=True)

    async def _reminder_loop(self) -> None:
        while True:
            await asyncio.sleep(REMINDER_INTERVAL)
            await self.service.send_due_reminders()

    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(RECONCILE_INTERVAL)
            await self.service.reconcile()
            await self._check_manual_mute_removals()

    async def _check_manual_mute_removals(self) -> None:
        """Notice timeouts lifted by hand. Needed because member updates are not always delivered."""
        for guild_id in self.configs.guild_ids():
            for case in self.service.cases.list_open(guild_id):
                if case.status is not CaseStatus.PENDING:
                    continue
                restriction = self.service.cases.restriction(guild_id, case.case_id)
                if restriction is None or restriction[1].value != "applied":
                    continue
                lookup = await self.gateway.get_member(guild_id, case.user_id)
                if lookup.status == "present" and lookup.view is not None and not lookup.view.timed_out:
                    await self.service.on_mute_removed(guild_id, case.user_id)

    async def _session_loop(self) -> None:
        while True:
            await asyncio.sleep(SESSION_INTERVAL)
            for session in self.admin.sessions.expired():
                self.admin.sessions.drop(session)
                if session.channel_id and session.message_id:
                    with contextlib.suppress(discord.HTTPException):
                        channel = self.get_partial_messageable(session.channel_id)
                        await self._edit(channel.get_partial_message(session.message_id),
                                         view=admin_ui.message_view("## Automated Moderation", SESSION_ENDED))

    async def _scan_loop(self) -> None:
        """Count who has posted, once per server. Resumes after restarts and catches up after downtime."""
        while True:
            for guild_id in self.configs.guild_ids():
                if self.get_guild(guild_id) is None or not self.health.monitoring_active(guild_id):
                    continue
                async with self._scan_lock:
                    await self.scanner.run(guild_id, datetime.now(timezone.utc))
                    await self._catch_up(guild_id)
            await asyncio.sleep(SCAN_INTERVAL)

    async def _catch_up(self, guild_id: int) -> None:
        """Count messages sent while the bot was offline, using each channel's high water mark."""
        if not self.counts.is_complete(guild_id):
            return
        for channel_id, high_water in self.counts.registered_channels(guild_id):
            channel = self.get_channel(channel_id)
            if channel is None:
                continue
            try:
                async for message in channel.history(limit=5000, after=discord.Object(id=high_water), oldest_first=True):
                    if is_user_message(message):
                        self.counts.record_live(guild_id, channel_id, message.id, message.author.id)
                    await asyncio.sleep(0.01)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                continue
            await asyncio.sleep(0.5)

    async def _maintenance_loop(self) -> None:
        backups = self.settings.data_dir / "backups"
        while True:
            if time.time() - self._last_backup >= 24 * 3600:
                maintenance.create_backup(self.conn, backups)
                maintenance.rotate_backups(backups, self.settings.backup_keep)
                cutoff = int(time.time()) - self.settings.retention_days * 86400
                removed = maintenance.purge_resolved_cases(self.conn, cutoff)
                self._last_backup = time.time()
                log.info("daily backup written, %d expired cases removed", removed)
            await asyncio.sleep(MAINTENANCE_INTERVAL)


_NOT_FOUND = object()
REFUSED = object()  # returned instead of a message when a rate limit refused to send it


def _attachments_note(attachments: list[dict[str, Any]], *, resolved: bool = False) -> str | None:
    """The attachments of a case. Images get an Open link to Discord's own file, which the bot itself never fetches."""
    if not attachments:
        return None
    from . import text as textlib
    lines = []
    any_link = False
    for a in attachments[:10]:
        label = f"{textlib.escape_inline(a.get('name', ''), 80)} ({textlib.file_size_label(int(a.get('size', 0)))})"
        link = textlib.discord_file_url(str(a.get("url", "")))  # checked again here, whatever was stored
        if link is not None and str(a.get("content_type") or "").lower().startswith("image/"):
            lines.append(f"- [Open Image]({link}) {label}")
            any_link = True
        else:
            lines.append(f"- {label}")
    note = "**Attachments**\n" + "\n".join(lines)
    if any_link:
        if resolved:
            note += ("\n**The image is no longer available** if the message was deleted, which a kick or ban does. "
                     "Discord removes the file with the message, so these links stop working once a case is resolved.")
        else:
            note += ("\n**Look at the image before you resolve this case.** A kick or ban deletes the message, "
                     "and Discord removes the image with it for good, so the link stops working once the case is resolved.")
        note += "\n-# The bot never downloads or keeps images. These links come straight from Discord."
    return note


def database_path(settings: AppSettings) -> Path:
    return settings.data_dir / "automod.db"
