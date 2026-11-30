"""Discord Components V2 layouts for moderation review.

Layout rules from the specification:

* The moderator role ping is its own top level component, outside the container.
* Untrusted content (the user's message, moderator reasons) always lives in its own
  Text Display, escaped and quoted line by line. Trusted moderation fields are never
  mixed into the same component.
* Action buttons sit outside the container. Blurple accent. Native timestamps.
* Nothing here sends anything. These functions only build views.
"""

from __future__ import annotations

import discord
from discord import ui

from . import ids
from . import text as textlib
from .models import Case, CaseStatus

ACCENT = discord.Colour.blurple()
PREVIEW_CHARS = 200
PREVIEW_LINES = 6
DETAIL_CHUNK_CHARS = 1500  # raw characters per Text Display, so escaped output stays far below Discord's limits
MAX_BUTTON_LABEL = 80

CATEGORY_LABELS = {"art_commission_spam": "Art Commission Spam"}


def category_label(category: str) -> str:
    return CATEGORY_LABELS.get(category, textlib.escape_inline(category.replace("_", " ").title(), 60))


def _stamp(value: int | None, style: str = "R") -> str:
    return f"<t:{int(value)}:{style}>" if value else "Unknown"


def preview(raw: str) -> str:
    """Compact preview: at most a few lines and about 200 characters, truncated only with an ellipsis."""
    lines = raw.replace("\r", "").split("\n")
    shown = "\n".join(lines[:PREVIEW_LINES]).rstrip()
    if len(lines) > PREVIEW_LINES:
        shown += textlib.ELLIPSIS
    return textlib.display_quote(shown, PREVIEW_CHARS)


def _fields(case: Case) -> str:
    who = f"<@{case.user_id}> ({case.user_id})" if case.is_test else f"<@{case.user_id}>"  # a test person has left, so show the id
    return (
        f"**Detected:** {category_label(case.category)}\n"
        f"**User:** {who}\n"
        f"**Account Created:** {_stamp(case.account_created_at)}\n"
        f"**Joined:** {_stamp(case.joined_at)}\n"
        f"**Channel:** <#{case.channel_id}>"
    )


def resolver_button_label(case: Case, resolver_name: str | None) -> str:
    if case.resolved_by is None:
        return "Resolved Externally"
    name = textlib.sanitize_plain(resolver_name or "") or "Moderator"
    return textlib.truncate(f"Resolved by {name}", MAX_BUTTON_LABEL)


def _resolver_text(case: Case, resolver_name: str | None) -> str:
    """The resolving moderator by their own display name. A mention would show the nickname a server gave them."""
    if case.resolved_by is None:
        return "Not Identified"
    name = textlib.escape_inline(resolver_name or "", 80)
    return name or f"<@{case.resolved_by}>"


def _case_buttons(case: Case, resolver_name: str | None) -> ui.ActionRow:
    row = ui.ActionRow()
    if case.status is CaseStatus.RESOLVED:
        row.add_item(
            ui.Button(
                style=discord.ButtonStyle.primary,
                label=resolver_button_label(case, resolver_name),
                custom_id=ids.case_custom_id("resolved", case.guild_id, case.case_id),
                disabled=True,
            )
        )
    else:
        row.add_item(
            ui.Button(
                style=discord.ButtonStyle.primary,
                label="Review",
                custom_id=ids.case_custom_id("review", case.guild_id, case.case_id),
            )
        )
    row.add_item(
        ui.Button(
            style=discord.ButtonStyle.secondary,
            label="Details",
            custom_id=ids.case_custom_id("details", case.guild_id, case.case_id),
        )
    )
    return row


def build_review_view(
    case: Case,
    *,
    action_summary: str | None = None,
    ping_role_id: int | None = None,
    resolver_name: str | None = None,
) -> ui.LayoutView:
    """The message in the moderation logs channel. Pending while open, resolved afterwards."""
    resolved = case.status is CaseStatus.RESOLVED
    view = ui.LayoutView(timeout=None)
    if ping_role_id is not None and not resolved:
        view.add_item(ui.TextDisplay(f"<@&{ping_role_id}>"))

    heading = "## Moderation Review" if resolved else "## Moderation Review Required"
    container = ui.Container(accent_colour=ACCENT)
    container.add_item(ui.TextDisplay(f"{heading}\n{_fields(case)}"))
    if case.is_test:
        container.add_item(ui.TextDisplay("**Test case.** It was sent from the Test screen. Resolving it takes no action on anyone."))
    container.add_item(ui.Separator())
    container.add_item(ui.TextDisplay("**Message**"))
    container.add_item(ui.TextDisplay(preview(case.original_content)))  # untrusted, alone in its component
    container.add_item(ui.Separator())

    footer = []
    if resolved:
        footer.append(f"**Suggested Action:** {case.suggested_action.value}")
        footer.append(f"**Action Taken:** {case.action_taken.value if case.action_taken else 'Unknown'}")
        footer.append(f"-# {_stamp(case.resolved_at, 'f')}")
    else:
        if action_summary:
            footer.append(action_summary)
        footer.append(f"**Suggested Action:** {case.suggested_action.value}")
        footer.append("-# Awaiting Moderator Review")
    container.add_item(ui.TextDisplay("\n".join(footer)))
    view.add_item(container)
    view.add_item(_case_buttons(case, resolver_name))
    return view


def _chunks(raw: str, size: int) -> list[str]:
    return [raw[i : i + size] for i in range(0, len(raw), size)] or [""]


def _factor_lines(case: Case) -> str:
    # Labels come from the engine's own templates, stored at detection time, so they are not escaped,
    # only stripped of control characters in case the stored data was ever altered.
    factors = case.detection.get("factors", [])
    return "\n".join(f"- {textlib.sanitize_plain(str(f.get('label', '')))[:120]}" for f in factors) or "- None recorded."


def _phrases(case: Case) -> str:
    phrases = case.detection.get("matched_phrases", [])
    return "\n".join(f"`{_code_safe(p)}`" for p in phrases) or "None recorded."


def _code_safe(phrase: str) -> str:
    """Make text safe inside a single backtick span."""
    return textlib.sanitize_plain(phrase).replace("`", "'")[:80]


def _notification_label(case: Case) -> str:
    state = (case.notification or {}).get("state")
    return {
        "delivered": "Delivered", "failed": "Failed", "unknown": "Unconfirmed",
        "disabled": "Not Sent", "not_sent": "Not Sent",
    }.get(state or "", "Not Sent")


def build_details_views(
    case: Case,
    *,
    action_summary: str | None,
    attachments_note: str | None = None,
    resolver_name: str | None = None,
) -> list[ui.LayoutView]:
    """Ephemeral details. The first view holds the case, any further views carry the rest of the evidence.

    The complete original message is never dropped. Long messages continue in follow up
    ephemeral views, so nothing is exposed in a public channel.
    """
    # The messages they sent before this one, so a first message shows 0 and says so.
    count = "Unknown" if case.known_message_count is None else str(case.known_message_count)
    if case.known_message_count == 0:
        count = "0 (this was their first message)"
    head = f"## Moderation Details\n{_fields(case)}\n**Earlier Messages:** {count}"
    pieces = _chunks(case.original_content, DETAIL_CHUNK_CHARS)

    def container(*items: ui.Item) -> ui.Container:
        box = ui.Container(accent_colour=ACCENT)
        for item in items:
            box.add_item(item)
        return box

    summary = [f"**Detection Summary**\n{textlib.sanitize_plain(str(case.detection.get('explanation', '')))[:900]}"]
    if action_summary:
        summary.append(f"**Initial Action:** {action_summary}")
    summary.append(f"**Suggested Action:** {case.suggested_action.value}")

    first_items: list[ui.Item] = [
        ui.TextDisplay(head),
        ui.Separator(),
        ui.TextDisplay(f"**Detection Factors**\n{_factor_lines(case)}"),
        ui.TextDisplay(f"**Matched Phrases**\n{_phrases(case)}"),
        ui.Separator(),
        ui.TextDisplay("**Original Message**"),
        ui.TextDisplay(textlib.display_quote(pieces[0])),  # untrusted, alone in its component
    ]
    views: list[ui.LayoutView] = []
    first = ui.LayoutView(timeout=None)
    pending_items = first_items
    extra_pieces = pieces[1:]
    tail: list[ui.Item] = []
    if attachments_note:
        tail.append(ui.TextDisplay(attachments_note))
    tail += [ui.Separator(), ui.TextDisplay("\n\n".join(summary))]
    if case.status is CaseStatus.RESOLVED:
        reason = case.moderator_reason
        resolved_lines = [
            "**Resolution**",
            f"**Action Taken:** {case.action_taken.value if case.action_taken else 'Unknown'}",
            f"**Resolved By:** {_resolver_text(case, resolver_name)}",
            f"**Resolution Method:** {case.resolution_method or 'Unknown'}",
        ]
        tail += [ui.Separator(), ui.TextDisplay("\n".join(resolved_lines))]
        if reason:
            tail.append(ui.TextDisplay("**Reason**\n" + textlib.display_quote(reason, 500)))  # untrusted, own component
        tail.append(ui.TextDisplay(f"**Notification:** {_notification_label(case)}"))
    stamps = [f"-# Detected on {_stamp(case.detected_at, 'f')}"]
    if case.status is CaseStatus.RESOLVED:
        stamps.append(f"-# Resolved on {_stamp(case.resolved_at, 'f')}")
    tail.append(ui.TextDisplay("\n\n".join(stamps)))

    if not extra_pieces:
        first.add_item(container(*pending_items, *tail))
        views.append(first)
    else:
        first.add_item(container(*pending_items, ui.TextDisplay("-# The message continues below.")))
        views.append(first)
        for index, piece in enumerate(extra_pieces):
            nxt = ui.LayoutView(timeout=None)
            is_last = index == len(extra_pieces) - 1
            items: list[ui.Item] = [ui.TextDisplay("**Original Message (Continued)**"), ui.TextDisplay(textlib.display_quote(piece))]
            if is_last:
                items += [ui.Separator(), *tail]
            nxt.add_item(container(*items))
            views.append(nxt)
    return views


def review_allowed_mentions(ping_role_id: int | None) -> discord.AllowedMentions:
    """Mentions are off by default. Only the one intended moderator role may ever be notified."""
    if ping_role_id is None:
        return discord.AllowedMentions.none()
    return discord.AllowedMentions(everyone=False, users=False, roles=[discord.Object(id=ping_role_id)], replied_user=False)


def retry_view(case: Case, message: str) -> ui.LayoutView:
    """Private response after a failed review submission, with a Review button to reopen the modal."""
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(ui.TextDisplay(textlib.sanitize_plain(message)))
    view.add_item(box)
    row = ui.ActionRow()
    row.add_item(
        ui.Button(
            style=discord.ButtonStyle.primary,
            label="Review",
            custom_id=ids.case_custom_id("review", case.guild_id, case.case_id),
        )
    )
    view.add_item(row)
    return view


def reminder_view(case: Case, ping_role_id: int | None) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    if ping_role_id is not None:
        view.add_item(ui.TextDisplay(f"<@&{ping_role_id}>"))
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(
        ui.TextDisplay(
            f"## Moderation Review Pending\n**User:** <@{case.user_id}>\n**Detected:** {_stamp(case.detected_at)}\n"
            "-# This case is still waiting for a moderator."
        )
    )
    view.add_item(box)
    return view

