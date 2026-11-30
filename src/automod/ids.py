"""Ownership of Discord components.

The bot token is shared with other bots on the same servers, so every
interaction event reaches this process even when it belongs to someone else.
Only identifiers in our namespace are ours, and even those are only a claim:
handlers must still verify the case in the database for the same guild and the
same message before acting.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

NAMESPACE: Final = "luuna-automod"
VERSION: Final = "v1"
PREFIX: Final = f"{NAMESPACE}:{VERSION}:"
MAX_CUSTOM_ID_LENGTH: Final = 100  # Discord limit

# Trusted internal mapping. Client supplied text never selects an action.
CASE_ACTIONS: Final = frozenset({"review", "details", "resolved", "review_modal"})
ADMIN_ACTIONS: Final = frozenset({
    "server_select", "page_prev", "page_next", "recheck", "configure", "test", "test_modal",
    "save", "detection", "detection_modal", "notifications", "notifications_modal",
    "cfg_logs", "cfg_mod", "cfg_exempt_roles", "cfg_exempt_channels", "cfg_promo", "cfg_showcase",
    "back_panel", "panel_back", "test_send", "rescan", "toggle_live",
    "pick_logs", "pick_mod", "pick_exempt_roles", "pick_exempt_channels", "pick_promo", "pick_showcase",
    "pick_prev", "pick_next", "pick_clear", "pick_suggested", "pick_back", "trusted", "trusted_modal",
    # Maintainer console. Only the configured maintainer can use these.
    "m_home", "m_status", "m_rules", "m_rule_class", "m_rule_edit", "m_rule_modal",
    "m_limits", "m_limit_kind", "m_limit_edit", "m_limit_modal", "m_limit_reset",
    "m_logs", "m_log_level", "m_log_older", "m_log_newer", "m_log_refresh", "m_audit", "m_log_file", "m_servers",
    "m_stop", "m_resume",
})

_SNOWFLAKE = r"[1-9][0-9]{4,19}"
_SESSION = r"[0-9a-f]{16}"
_CASE = re.compile(rf"^(?P<action>[a-z_]{{1,20}}):(?P<guild>{_SNOWFLAKE}):(?P<case>[1-9][0-9]{{0,12}})$")
_ADMIN = re.compile(rf"^(?P<action>[a-z_]{{1,20}}):(?P<session>{_SESSION})$")


@dataclass(frozen=True, slots=True)
class CaseRef:
    action: str
    guild_id: int
    case_id: int


@dataclass(frozen=True, slots=True)
class AdminRef:
    action: str
    session: str


def case_custom_id(action: str, guild_id: int, case_id: int) -> str:
    if action not in CASE_ACTIONS:
        raise ValueError("unknown case action")
    if guild_id < 1 or case_id < 1:
        raise ValueError("identifiers must be positive")
    value = f"{PREFIX}{action}:{guild_id}:{case_id}"
    if len(value) > MAX_CUSTOM_ID_LENGTH:
        raise ValueError("custom id too long")
    return value


def admin_custom_id(action: str, session: str) -> str:
    if action not in ADMIN_ACTIONS:
        raise ValueError("unknown admin action")
    if not re.fullmatch(_SESSION, session):
        raise ValueError("invalid session token")
    return f"{PREFIX}{action}:{session}"


def is_ours(custom_id: object) -> bool:
    """True only for identifiers in our namespace. Everything else must be ignored silently."""
    return isinstance(custom_id, str) and custom_id.startswith(PREFIX)


def parse_case(custom_id: object) -> CaseRef | None:
    """Parse a case component id. Returns None for foreign, malformed or tampered ids."""
    if not is_ours(custom_id) or len(custom_id) > MAX_CUSTOM_ID_LENGTH:
        return None
    match = _CASE.fullmatch(custom_id[len(PREFIX):])
    if match is None or match["action"] not in CASE_ACTIONS:
        return None
    return CaseRef(match["action"], int(match["guild"]), int(match["case"]))


def parse_admin(custom_id: object) -> AdminRef | None:
    """Parse an administration session component id."""
    if not is_ours(custom_id) or len(custom_id) > MAX_CUSTOM_ID_LENGTH:
        return None
    match = _ADMIN.fullmatch(custom_id[len(PREFIX):])
    if match is None or match["action"] not in ADMIN_ACTIONS:
        return None
    return AdminRef(match["action"], match["session"])
