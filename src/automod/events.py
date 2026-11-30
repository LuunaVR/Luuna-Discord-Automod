"""Converting discord.py objects into the plain types the moderation workflow uses."""

from __future__ import annotations

from typing import Any

import discord

from .detection import MessageContext, evaluate
from .discord_gateway import attachment_metadata, is_staff
from .exemptions import AuthorView
from .workflow import IncomingMessage, is_image

COUNTED_TYPES = (discord.MessageType.default, discord.MessageType.reply)


def is_user_message(message: Any) -> bool:
    """A normal message written by a person. Bots, webhooks and system messages are not."""
    author = message.author
    return (
        not getattr(author, "bot", False)
        and not getattr(author, "system", False)
        and message.webhook_id is None
        and message.type in COUNTED_TYPES
    )


def image_count(message: Any) -> int:
    """Image attachments on a discord.py message."""
    return sum(1 for a in message.attachments if is_image(getattr(a, "content_type", None), getattr(a, "filename", None)))


def could_be_flagged(content: str, images: int = 0, display_name: str = "") -> bool:
    """Cheap check using the strictest assumptions (a brand new member).

    Anyone who could be flagged at all is flagged under these assumptions, so a message
    that fails here needs no member lookups and no further work.
    """
    if not content and not images:
        return False
    ctx = MessageContext(
        content=content, account_age_days=0, joined_age_hours=0, prior_message_count=0, image_count=images,
        display_name=display_name, in_showcase_channel=True,
    )
    return evaluate(ctx) is not None


def preferred_name(user: Any) -> str:
    """The name a person chose for themselves: their display name, or their username. Never a nickname from one server."""
    return str(getattr(user, "global_name", None) or getattr(user, "name", "") or "")


def author_view(author: Any, *, member: Any | None = None) -> AuthorView:
    who = member if member is not None else author
    roles = getattr(who, "roles", None) or []
    return AuthorView(
        user_id=author.id,
        is_bot=bool(getattr(author, "bot", False)),
        is_webhook_or_system=bool(getattr(author, "system", False)),
        role_ids=frozenset(r.id for r in roles if not r.is_default()),
        is_staff=is_staff(who) if isinstance(who, discord.Member) else False,
    )


def _unix(moment: Any) -> int | None:
    return int(moment.timestamp()) if moment is not None else None


def incoming_from_message(message: Any, *, is_edit: bool = False, member: Any | None = None) -> IncomingMessage | None:
    """Build the workflow input, or None for anything that is not a guild message from a person."""
    if message.guild is None or not is_user_message(message):
        return None
    who = member if member is not None else message.author
    channel = message.channel
    return IncomingMessage(
        guild_id=message.guild.id,
        channel_id=channel.id,
        message_id=message.id,
        author=author_view(message.author, member=who if isinstance(who, discord.Member) else None),
        content=message.content or "",
        attachments=tuple(attachment_metadata(message)),
        account_created_at=_unix(message.author.created_at),
        joined_at=_unix(getattr(who, "joined_at", None)),
        is_edit=is_edit,
        parent_channel_id=getattr(channel, "parent_id", None),
        display_name=str(getattr(who, "display_name", "") or ""),
    )
