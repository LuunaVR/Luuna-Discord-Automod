"""Native Discord modals and parsing of their submissions.

Submissions are read from the raw interaction payload and matched by our own
namespaced ids, so they keep working after a restart and modals that belong to other
bots sharing the token are never touched.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import discord
from discord import ui

from . import ids
from .config import DEFAULT_TEMPLATES, MAX_TEMPLATE_LENGTH, GuildConfig
from .models import Action

MAX_FIELDS = 60
_ACTION_WORDS = {"none": "none", "delete": "delete", "delete_and_mute": "delete and mute"}
_ACTION_BY_WORDS = {v: k for k, v in _ACTION_WORDS.items()}
MAX_VALUE_LENGTH = 4000
_ACTION_ORDER = (Action.BAN, Action.KICK, Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE)


# Review.
def review_options(actions: list[Action], recommended: Action | None) -> list[discord.SelectOption]:
    """Options for the review dropdown. The recommended action leads and is never repeated."""
    offered = [a for a in _ACTION_ORDER if a in actions]
    options: list[discord.SelectOption] = []
    if recommended is not None and recommended in offered:
        options.append(discord.SelectOption(label=f"{recommended.label} (Recommended)", value=recommended.value))
    options += [discord.SelectOption(label=a.label, value=a.value) for a in offered if a != recommended]
    return options  # nothing is preselected


def review_modal(guild_id: int, case_id: int, actions: list[Action], recommended: Action | None) -> ui.Modal:
    modal = ui.Modal(title="Moderation Review", custom_id=ids.case_custom_id("review_modal", guild_id, case_id))
    modal.add_item(
        ui.Label(
            text="Moderation Action",
            component=ui.Select(
                custom_id="action", placeholder="Select an Action", options=review_options(actions, recommended),
                min_values=1, max_values=1, required=True,
            ),
        )
    )
    modal.add_item(
        ui.Label(
            text="Reason",
            description="Provide a reason if selecting an alternative action.",
            component=ui.TextInput(custom_id="reason", style=discord.TextStyle.paragraph, required=False, max_length=500),
        )
    )
    return modal


# Test detection.
def simulation_modal(session_id: str) -> ui.Modal:
    modal = ui.Modal(title="Test Detection", custom_id=ids.admin_custom_id("test_modal", session_id))
    modal.add_item(ui.Label(text="Message", description="Enter a sample message.",
                            component=ui.TextInput(custom_id="message", style=discord.TextStyle.paragraph, required=True, max_length=4000)))
    modal.add_item(ui.Label(
        text="User ID (Optional)", description="For example a banned user. Their real account age is used, so the fields below are ignored.",
        component=ui.TextInput(custom_id="user_id", required=False, max_length=30, placeholder="For example a banned user's ID")))
    for custom_id, label, placeholder in (
        ("account_age", "Account Age (Days)", "For example 3"),
        ("days_joined", "Days Since Joining", "For example 0"),
        ("previous", "Previous Messages", "For example 0"),
    ):
        modal.add_item(ui.Label(text=label, component=ui.TextInput(custom_id=custom_id, required=False, max_length=7, placeholder=placeholder)))
    return modal


# Detection settings.
def detection_modal(session_id: str, cfg: GuildConfig) -> ui.Modal:
    d = cfg.detection
    modal = ui.Modal(title="Detection Settings", custom_id=ids.admin_custom_id("detection_modal", session_id))
    rows = (
        ("established", "Established Member Messages", str(d.established_message_count), "Members with this many messages are not suggested for removal."),
        ("kick_days", "Kick Suggestion Account Age (Days)", f"{d.kick_suggestion_account_days:g}", "Older accounts get a kick suggestion, newer ones a ban."),
        ("account_days", "Recently Created Account (Days)", f"{d.recent_account_days:g}", None),
        ("auto_action", "Automatic Action", _ACTION_WORDS[d.automatic_action],
         "none, delete, or delete and mute. Applies when a newcomer clearly offers commissions."),
        ("reminders", "Reminder Hours", ", ".join(f"{s / 3600:g}" for s in cfg.reminder_offsets), "Separate with commas. Leave empty for none."),
    )
    for custom_id, label, default, description in rows:
        modal.add_item(ui.Label(text=label, description=description,
                                component=ui.TextInput(custom_id=custom_id, default=default or None, required=(custom_id != "reminders"), max_length=60)))
    return modal


def _number(raw: str, label: str, low: float, high: float, *, whole: bool = False) -> tuple[float | None, str | None]:
    text = raw.strip()
    pattern = r"[0-9]{1,7}" if whole else r"[0-9]{1,7}(?:\.[0-9]{1,3})?"
    if not re.fullmatch(pattern, text) or not low <= float(text) <= high:
        kind = "a whole number" if whole else "a number"
        return None, f"{label} must be {kind} from {low:g} to {high:g}."
    return float(text), None


def parse_detection_values(values: Mapping[str, list[str]]) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []

    def one(key: str) -> str:
        return (values.get(key) or [""])[0]

    established, e1 = _number(one("established"), "Established Member Messages", 1, 10000, whole=True)
    kick, e2 = _number(one("kick_days"), "Kick Suggestion Account Age", 0, 3650)
    account, e3 = _number(one("account_days"), "Recently Created Account", 0, 3650)
    errors += [e for e in (e1, e2, e3) if e]
    choice = " ".join(one("auto_action").strip().lower().replace("_", " ").split())
    if choice not in _ACTION_BY_WORDS:
        errors.append("Automatic Action must be none, delete, or delete and mute.")

    offsets: list[int] = []
    raw = one("reminders").strip()
    if raw:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) > 5:
            errors.append("Reminder Hours can have at most 5 entries.")
        for part in parts[:5]:
            hours, err = _number(part, "Each reminder", 0.02, 720)
            if err:
                errors.append("Each reminder must be a number of hours from 0.02 to 720.")
                break
            offsets.append(int(round(hours * 3600)))  # type: ignore[operator]
        if offsets != sorted(set(offsets)):
            errors.append("Reminder hours must be increasing.")
    if errors:
        return None, errors
    return (
        {
            "detection": {
                "established_message_count": int(established),  # type: ignore[arg-type]
                "kick_suggestion_account_days": kick,
                "recent_account_days": account,
                "automatic_action": _ACTION_BY_WORDS.get(choice, "delete"),
            },
            "reminder_offsets": offsets,
        },
        [],
    )


# Notifications.
NOTIFICATION_FIELDS = (
    ("ban", "Ban Notice"), ("kick", "Kick Notice"), ("warn", "Warning Notice"),
    ("mute", "Mute Notice"), ("false_positive", "False Positive Notice"),
)


def notifications_modal(session_id: str, cfg: GuildConfig) -> ui.Modal:
    modal = ui.Modal(title="Notifications", custom_id=ids.admin_custom_id("notifications_modal", session_id))
    for key, label in NOTIFICATION_FIELDS:
        current = cfg.templates.get(key, DEFAULT_TEMPLATES[key]) if cfg.template_enabled.get(key) else None
        modal.add_item(ui.Label(
            text=label, description="Use {server} for the server name. Leave empty to send nothing.",
            component=ui.TextInput(custom_id=key, style=discord.TextStyle.paragraph, default=current, required=False, max_length=MAX_TEMPLATE_LENGTH),
        ))
    return modal


def parse_notification_values(values: Mapping[str, list[str]]) -> dict[str, Any]:
    templates: dict[str, str] = {}
    enabled: dict[str, bool] = {}
    for key, _ in NOTIFICATION_FIELDS:
        text = (values.get(key) or [""])[0].strip()
        enabled[key] = bool(text)
        if text:
            templates[key] = text[:MAX_TEMPLATE_LENGTH]
    return {"templates": templates, "template_enabled": enabled}


# Raw submission parsing.
def modal_values(data: Mapping[str, Any]) -> dict[str, list[str]]:
    """Collect submitted values by field id from a raw modal submit payload, defensively and bounded."""
    found: dict[str, list[str]] = {}
    budget = [MAX_FIELDS]

    def walk(node: Any, depth: int) -> None:
        if depth > 6 or budget[0] <= 0:
            return
        if isinstance(node, list):
            for child in node:
                walk(child, depth + 1)
        elif isinstance(node, dict):
            custom_id = node.get("custom_id")
            if isinstance(custom_id, str) and len(custom_id) <= 100:
                budget[0] -= 1
                raw = node.get("values")
                if isinstance(raw, list):
                    found[custom_id] = [v[:MAX_VALUE_LENGTH] for v in raw if isinstance(v, str)][:25]
                elif isinstance(node.get("value"), str):
                    found[custom_id] = [node["value"][:MAX_VALUE_LENGTH]]
            for key in ("components", "component"):
                if key in node:
                    walk(node[key], depth + 1)

    walk(data.get("components", []), 0)
    return found


def parse_review_submission(data: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """(action value, reason) from a review modal submission. Validation happens in the workflow."""
    values = modal_values(data)
    action = (values.get("action") or [None])[0]
    reason = (values.get("reason") or [None])[0]
    return action, reason


# Trusted users. A user select cannot list server members in a direct message, so people are entered by id.
MAX_TRUSTED = 25
_USER_TOKEN = re.compile(r"^(?:<@!?([0-9]{15,20})>|([0-9]{15,20}))$")


def trusted_modal(session_id: str, current: list[int]) -> ui.Modal:
    modal = ui.Modal(title="Trusted Users", custom_id=ids.admin_custom_id("trusted_modal", session_id))
    modal.add_item(
        ui.Label(
            text="User IDs",
            description="One per line, or separated by spaces. Mentions work too. Leave empty for none.",
            component=ui.TextInput(
                custom_id="users", style=discord.TextStyle.paragraph, required=False, max_length=2000,
                default="\n".join(str(v) for v in current[:MAX_TRUSTED]) or None,
            ),
        )
    )
    return modal


def parse_trusted_values(values: Mapping[str, list[str]]) -> tuple[list[int] | None, list[str]]:
    """User ids from the Trusted Users form. Anything that is not an id or a mention rejects the whole entry."""
    raw = (values.get("users") or [""])[0]
    found: list[int] = []
    for token in re.split(r"[\s,;]+", raw.strip()):
        if not token:
            continue
        match = _USER_TOKEN.match(token)
        if match is None:
            shown = token[:20] + ("…" if len(token) > 20 else "")
            return None, [f"'{shown}' is not a user ID. Copy a user's ID or mention them."]
        user_id = int(match.group(1) or match.group(2))
        if user_id not in found:
            found.append(user_id)
    if len(found) > MAX_TRUSTED:
        return None, [f"At most {MAX_TRUSTED} trusted users are supported."]
    return found, []
