"""Domain types for moderation cases."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class CaseStatus(str, Enum):
    PENDING = "pending"
    RESOLVING = "resolving"  # a resolution has been claimed and its Discord actions are in flight
    RESOLVED = "resolved"


class Action(str, Enum):
    """Moderator actions. Values are the exact strings shown in the interface."""

    BAN = "BAN"
    KICK = "KICK"
    MUTE = "MUTE"
    WARN = "WARN"
    NO_ACTION = "NO ACTION"
    FALSE_POSITIVE = "FALSE POSITIVE"

    @property
    def label(self) -> str:
        """Title Case label for dropdown options."""
        return self.value.title()


class OpState(str, Enum):
    INTENT = "intent"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class RestrictionState(str, Enum):
    INTENDED = "intended"
    APPLIED = "applied"  # we added the role, so we may remove it
    PREEXISTING = "preexisting"  # the user already had it, so it is not ours to remove
    REMOVED = "removed"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class ResolutionMethod(str, Enum):
    REVIEW = "Moderation Review"
    EXTERNAL = "External Moderation Action"


@dataclass(frozen=True, slots=True)
class Case:
    guild_id: int
    case_id: int
    user_id: int
    channel_id: int
    message_id: int
    status: CaseStatus
    category: str
    rule: str
    rules_version: str
    detection: dict[str, Any]
    suggested_action: Action
    account_created_at: int | None
    joined_at: int | None
    known_message_count: int | None
    original_content: str
    attachments: list[dict[str, Any]]
    initial_actions: list[dict[str, Any]]
    review_channel_id: int | None
    review_message_id: int | None
    detected_at: int
    version: int
    claimed_by: int | None = None
    claimed_action: Action | None = None
    claimed_reason: str | None = None
    claimed_at: int | None = None
    resolved_at: int | None = None
    action_taken: Action | None = None
    resolution_method: str | None = None
    resolved_by: int | None = None
    moderator_reason: str | None = None
    notification: dict[str, Any] | None = None
    is_test: bool = False

    @property
    def is_open(self) -> bool:
        return self.status is not CaseStatus.RESOLVED


@dataclass(frozen=True, slots=True)
class Recorded:
    case: Case
    outcome: str  # created, attached, duplicate


@dataclass(frozen=True, slots=True)
class Stats:
    pending: int
    resolved: int
    false_positives: int


@dataclass(slots=True)
class Evidence:
    seq: int
    channel_id: int
    message_id: int
    content: str
    attachments: list[dict[str, Any]] = field(default_factory=list)
    detection: dict[str, Any] = field(default_factory=dict)
    added_at: int = 0
