"""Authority checks for moderators acting through the review interface.

The bot has more permissions than most moderators. A moderator must never be able to
use the bot to do something they could not do themselves, so the reviewer's own
permissions and role hierarchy are checked both when the review opens and again when
it is submitted.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import GuildConfig
from .models import Action


@dataclass(frozen=True, slots=True)
class MemberView:
    user_id: int
    role_ids: frozenset[int] = frozenset()
    top_role_position: int = 0
    is_owner: bool = False
    administrator: bool = False
    ban_members: bool = False
    kick_members: bool = False
    manage_messages: bool = False
    manage_roles: bool = False
    moderate_members: bool = False
    timed_out: bool = False  # Discord's own timeout is active


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str = ""  # safe to show to the reviewing moderator


ALLOWED = Decision(True)


def is_reviewer(member: MemberView, cfg: GuildConfig) -> bool:
    """May this person see and open reviews at all."""
    if member.is_owner or member.administrator:
        return True
    if cfg.moderator_role_id is not None and cfg.moderator_role_id in member.role_ids:
        return True
    return False


def can_open_review(member: MemberView, cfg: GuildConfig) -> Decision:
    if not is_reviewer(member, cfg):
        return Decision(False, "You do not have permission to review this case.")
    return ALLOWED


def available_actions(member: MemberView, cfg: GuildConfig) -> list[Action]:
    """Only offer actions this moderator is actually entitled to perform."""
    if not is_reviewer(member, cfg):
        return []
    broad = member.is_owner or member.administrator
    actions = []
    if broad or member.ban_members:
        actions.append(Action.BAN)
    if broad or member.kick_members:
        actions.append(Action.KICK)
    actions += [Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE]
    return actions


def can_perform(
    action: Action,
    reviewer: MemberView,
    cfg: GuildConfig,
    *,
    target: MemberView | None,
    target_is_owner: bool = False,
    target_protected: bool = False,
) -> Decision:
    """Check one action against one target. ``target`` is None when they have left the server."""
    if not is_reviewer(reviewer, cfg):
        return Decision(False, "You do not have permission to review this case.")
    if action not in available_actions(reviewer, cfg):
        return Decision(False, "You do not have permission to perform that action.")
    if target_is_owner:
        return Decision(False, "The server owner cannot be moderated.")
    if target_protected:
        return Decision(False, "This member is protected and cannot be moderated here.")
    if action in (Action.BAN, Action.KICK, Action.MUTE) and target is not None:
        if not reviewer.is_owner and target.top_role_position >= reviewer.top_role_position:
            return Decision(False, "You cannot moderate a member whose highest role is equal to or above yours.")
    if action is Action.KICK and target is None:
        return Decision(False, "This user is no longer in the server.")
    return ALLOWED
