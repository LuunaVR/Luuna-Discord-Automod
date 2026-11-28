"""Who may never be moderated by the automatic system, and where advertising is allowed.

Exemptions only decide whether a message is judged. They are never consulted for
permission, hierarchy or safety checks on a moderator's own actions.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import GuildConfig


@dataclass(frozen=True, slots=True)
class AuthorView:
    user_id: int
    is_bot: bool = False
    is_webhook_or_system: bool = False
    role_ids: frozenset[int] = frozenset()
    is_staff: bool = False  # holds moderation permissions, computed from Discord permissions


def exempt_reason(
    author: AuthorView,
    channel_id: int,
    cfg: GuildConfig,
    *,
    owner_id: int,
    own_user_id: int,
    parent_channel_id: int | None = None,
) -> str | None:
    """Return why this message must not be judged, or None.

    ``parent_channel_id`` lets a thread inherit the exemptions of the channel it belongs to.
    """
    if author.user_id == own_user_id:
        return "self"
    if author.is_bot or author.is_webhook_or_system:
        return "bot"
    if author.user_id == owner_id:
        return "owner"
    if author.is_staff or (cfg.moderator_role_id is not None and cfg.moderator_role_id in author.role_ids):
        return "staff"
    if author.user_id in cfg.trusted_user_ids:
        return "trusted_user"
    if author.role_ids & cfg.exempt_role_ids:
        return "protected_role"
    channels = {channel_id} | ({parent_channel_id} if parent_channel_id is not None else set())
    if channels & cfg.exempt_channel_ids:
        return "exempt_channel"
    if channels & cfg.promo_channel_ids:
        return "promotional_channel"
    return None
