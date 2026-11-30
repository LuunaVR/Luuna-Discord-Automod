"""Layouts for owner administration in direct messages.

Native select menus are used for servers, channels, roles and users. Buttons sit
outside the container. After an operation completes the controls are removed or
disabled by the caller, so nothing here is reusable once its work is done.
"""

from __future__ import annotations

import discord
from discord import ui

from . import ids
from . import text as textlib
from .admin import GuildStructure, PanelData, SimulationOutcome
from .config import GuildConfig
from .health import Report
from .ui import ACCENT, category_label, preview
from .workflow import RescanReport

MAX_OPTION_LABEL = 100


def _box(*texts: str) -> ui.Container:
    box = ui.Container(accent_colour=ACCENT)
    for content in texts:
        box.add_item(ui.TextDisplay(content))
    return box


def _button(label: str, action: str, session: str, *, primary: bool = False, disabled: bool = False) -> ui.Button:
    return ui.Button(
        style=discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary,
        label=label,
        custom_id=ids.admin_custom_id(action, session),
        disabled=disabled,
    )


def server_select_view(session_id: str, servers: list[tuple[int, str]], *, has_prev: bool, has_next: bool,
                       disabled: bool = False, back: str | None = None) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(_box("## Automated Moderation\nSelect a server to continue."))
    options = [
        discord.SelectOption(
            label=textlib.truncate(textlib.sanitize_plain(name) or "Server", MAX_OPTION_LABEL), value=str(guild_id)
        )
        for guild_id, name in servers[:25]
    ]
    view.add_item(ui.ActionRow(ui.Select(
        custom_id=ids.admin_custom_id("server_select", session_id), placeholder="Select a Server",
        options=options, min_values=1, max_values=1, disabled=disabled,
    )))
    if has_prev or has_next or back:
        row = ui.ActionRow()
        if has_prev or has_next:
            row.add_item(_button("Previous", "page_prev", session_id, disabled=disabled or not has_prev))
            row.add_item(_button("Next", "page_next", session_id, disabled=disabled or not has_next))
        if back:
            row.add_item(_button("Back", back, session_id, disabled=disabled))
        view.add_item(row)
    return view


def panel_view(session_id: str, data: PanelData, *, disabled: bool = False, back: str | None = None) -> ui.LayoutView:
    s = data.summary
    stamp = f"<t:{data.checked_at}:R>" if data.checked_at else "Never"
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay(
                "## Automated Moderation\n"
                f"**Server:** {textlib.escape_inline(data.name)}\n\n"
                f"**Status:** {s.status}\n\n"
                f"**Permissions:** {s.permissions}\n\n"
                f"**Configuration:** {s.configuration}\n\n"
                f"**Database:** {s.database}"
            ),
            ui.Separator(),
            ui.TextDisplay(
                f"**Pending Reviews:** {data.stats.pending}\n\n"
                f"**Resolved Cases:** {data.stats.resolved}\n\n"
                f"**False Positives:** {data.stats.false_positives}\n"
                f"-# Last Checked: {stamp}"
            ),
            accent_colour=ACCENT,
        )
    )
    row = ui.ActionRow()
    row.add_item(_button("Recheck", "recheck", session_id, primary=True, disabled=disabled))
    row.add_item(_button("Configure", "configure", session_id, disabled=disabled))
    row.add_item(_button("Test", "test", session_id, disabled=disabled))
    row.add_item(_button("Rescan", "rescan", session_id, disabled=disabled))
    if back:
        row.add_item(_button("Back", back, session_id, disabled=disabled))
    view.add_item(row)
    return view


# The settings that can be changed, in display order. Channel, role and user selects cannot list a server's
# contents in a direct message, so the bot lists them itself in a normal menu.
SETTINGS: dict[str, tuple[str, str, bool, str]] = {
    "logs": ("Moderation Logs Channel", "log_channel_id", True, "channel"),
    "mod": ("Moderator Role", "moderator_role_id", True, "role"),
    "exempt_roles": ("Exempt Roles", "exempt_role_ids", False, "role"),
    "exempt_channels": ("Exempt Channels", "exempt_channel_ids", False, "channel"),
    "promo": ("Promotional Channels", "promo_channel_ids", False, "channel"),
    "showcase": ("Art Showcase Channels", "showcase_channel_ids", False, "channel"),
    "trusted": ("Trusted Users", "trusted_user_ids", False, "user"),
}
PICKER_PAGE = 25
PICKER_NOUN = {"channel": "Channel", "role": "Role"}


def effective(cfg: GuildConfig, pending: dict[str, object], key: str) -> list[int]:
    """The saved value with any unsaved choice laid over it, as a sorted list of ids."""
    value = pending[key] if key in pending else getattr(cfg, key)
    if value is None:
        return []
    if isinstance(value, int):
        return [value]
    return sorted(int(v) for v in value)  # type: ignore[attr-defined]


def _names(structure: GuildStructure | None, kind: str) -> dict[int, str]:
    if structure is None:
        return {}
    if kind == "role":
        return {i: n for i, n in structure.roles}
    if kind == "channel":
        return {i: n for i, n, _ in structure.channels}
    return {}


def describe(values: list[int], kind: str, names: dict[int, str]) -> str:
    if not values:
        return "Not set"
    shown = []
    for value in values[:4]:
        if kind == "user":
            shown.append(f"<@{value}>")
        elif value in names:
            name = textlib.escape_inline(names[value], 60)
            shown.append(f"#{name}" if kind == "channel" else name)
        else:
            shown.append(str(value))
    more = len(values) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def configure_view(session_id: str, cfg: GuildConfig, *, structure: GuildStructure | None = None,
                   pending: dict[str, object] | None = None, notice: str | None = None,
                   disabled: bool = False) -> ui.LayoutView:
    """Each setting and its current value, with a button to change it. Nothing is saved until Save."""
    pending = pending or {}
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(ui.TextDisplay(
        "## Configure Automated Moderation\nSelect Change next to a setting. Nothing is saved until you select Save."
    ))
    for short, (label, key, _single, kind) in SETTINGS.items():
        value = describe(effective(cfg, pending, key), kind, _names(structure, kind))
        action = "trusted" if kind == "user" else f"pick_{short}"
        box.add_item(ui.Section(
            ui.TextDisplay(f"**{label}**\n{value}"), accessory=_button("Change", action, session_id, disabled=disabled)
        ))
    live = bool(pending["showcase_live"]) if "showcase_live" in pending else cfg.showcase_live
    box.add_item(ui.Section(
        ui.TextDisplay("**Showcase Reports**\n" + ("On. New posts are reported as they happen." if live else "Off. Only a Rescan shows them.")),
        accessory=_button("Turn Off" if live else "Turn On", "toggle_live", session_id, disabled=disabled),
    ))
    if pending:
        box.add_item(ui.TextDisplay("-# You have unsaved changes. Select Save to apply them."))
    if notice:
        box.add_item(ui.TextDisplay(f"-# {textlib.sanitize_plain(notice)}"))
    view = ui.LayoutView(timeout=None)
    view.add_item(box)
    buttons = ui.ActionRow()
    buttons.add_item(_button("Save", "save", session_id, primary=True, disabled=disabled))
    buttons.add_item(_button("Detection Settings", "detection", session_id, disabled=disabled))
    buttons.add_item(_button("Notifications", "notifications", session_id, disabled=disabled))
    buttons.add_item(_button("Back", "back_panel", session_id, disabled=disabled))
    view.add_item(buttons)
    return view


def picker_items(structure: GuildStructure | None, kind: str) -> list[tuple[int, str, str]]:
    """(id, label, description) for every choice, in the order they should be listed."""
    if structure is None:
        return []
    if kind == "channel":
        return [(i, "#" + n, c) for i, n, c in structure.channels]
    return [(i, n, "") for i, n in structure.roles]


def picker_pages(total: int) -> int:
    return max(1, -(-total // PICKER_PAGE))


def picker_view(session_id: str, short: str, cfg: GuildConfig, structure: GuildStructure | None,
                pending: dict[str, object], page: int, notice: str | None = None) -> tuple[ui.LayoutView, frozenset[int]]:
    """A normal menu of one page of channels or roles. Returns the view and the ids it offers."""
    label, key, single, kind = SETTINGS[short]
    items = picker_items(structure, kind)
    pages = picker_pages(len(items))
    page = min(max(0, page), pages - 1)
    chunk = items[page * PICKER_PAGE : (page + 1) * PICKER_PAGE]
    chosen = effective(cfg, pending, key)
    head = f"## {label}\n**Current:** {describe(chosen, kind, _names(structure, kind))}"
    if pages > 1:
        head += f"\n-# Page {page + 1} of {pages}"
    if notice:
        head += f"\n-# {textlib.sanitize_plain(notice)}"
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(ui.TextDisplay(head))
    view = ui.LayoutView(timeout=None)
    view.add_item(box)
    noun = PICKER_NOUN[kind]
    if chunk:
        options = [
            discord.SelectOption(
                label=textlib.truncate(textlib.sanitize_plain(name) or str(item_id), MAX_OPTION_LABEL), value=str(item_id),
                description=textlib.truncate(textlib.sanitize_plain(note), MAX_OPTION_LABEL) or None, default=item_id in chosen,
            )
            for item_id, name, note in chunk
        ]
        view.add_item(ui.ActionRow(ui.Select(
            custom_id=ids.admin_custom_id(f"cfg_{short}", session_id), options=options,
            placeholder=f"Select a {noun}" if single else f"Select {noun}s", min_values=0, max_values=1 if single else len(options),
        )))
    else:
        box.add_item(ui.TextDisplay(f"No {noun.lower()}s are available in this server."))
    row = ui.ActionRow()
    row.add_item(_button("Previous", "pick_prev", session_id, disabled=page == 0))
    row.add_item(_button("Next", "pick_next", session_id, disabled=page >= pages - 1))
    row.add_item(_button("Clear", "pick_clear", session_id, disabled=not chosen))
    row.add_item(_button("Done", "pick_back", session_id, primary=True))
    view.add_item(row)
    return view, frozenset(item_id for item_id, _, _ in chunk)


def with_buttons(view: ui.LayoutView, *buttons: ui.Button) -> ui.LayoutView:
    """Add a row of navigation buttons under a finished result, so the same message can carry on."""
    row = ui.ActionRow()
    for button in buttons:
        row.add_item(button)
    view.add_item(row)
    return view


def back_button(session_id: str, action: str = "back_panel", label: str = "Back") -> ui.Button:
    return _button(label, action, session_id)


def message_view(*lines: str) -> ui.LayoutView:
    """A finished result or error message with no controls."""
    view = ui.LayoutView(timeout=None)
    view.add_item(_box("\n\n".join(lines)))
    return view


RESCAN_SHOWN = 6


def rescan_progress_view() -> ui.LayoutView:
    return message_view("## Rescan", "Reading the last 24 hours of messages. This can take a minute.",
                        "-# It only reads. Nothing is saved, deleted or reported.")


def rescan_view(session_id: str, guild_id: int, report: RescanReport) -> ui.LayoutView:
    """What the current rules would report from the last 24 hours, beyond what is already reported."""
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=ACCENT)
    if report.problem:
        box.add_item(ui.TextDisplay(f"## Rescan\n{textlib.sanitize_plain(report.problem)}"))
    else:
        count = len(report.candidates)
        lines = [
            "## Rescan Of The Last 24 Hours",
            f"**Checked:** {report.messages} messages in {report.channels} channels",
            f"**Already Reported:** {report.already_reported}",
            f"**New Candidates:** {count}" + ("" if count < 50 else " or more"),
        ]
        if report.stopped_early:
            lines.append("-# A limit stopped the rescan early. Run it again in a minute for the rest.")
        box.add_item(ui.TextDisplay("\n\n".join(lines)))
        for candidate in report.candidates[:RESCAN_SHOWN]:
            box.add_item(ui.Separator())
            link = f"https://discord.com/channels/{guild_id}/{candidate.channel_id}/{candidate.message_id}"
            factors = "; ".join(textlib.sanitize_plain(f).rstrip(".") for f in candidate.factors[:6])
            held = "" if candidate.live else "\n-# Not reported as it happens yet. Turn on Showcase Reports in Configure."
            box.add_item(ui.TextDisplay(
                f"<@{candidate.user_id}> in <#{candidate.channel_id}>\n"
                f"**Suggested:** {candidate.suggested}  [Open Message]({link})\n-# {factors}{held}"
            ))
            box.add_item(ui.TextDisplay(preview(candidate.content)))  # untrusted text sits alone in its own component
        if count > RESCAN_SHOWN:
            box.add_item(ui.TextDisplay(f"-# And {count - RESCAN_SHOWN} more."))
        if not count:
            box.add_item(ui.TextDisplay("Nothing new would be reported."))
        box.add_item(ui.TextDisplay("-# Nothing was saved, deleted or reported."))
    view.add_item(box)
    return with_buttons(view, _button("Rescan Again", "rescan", session_id, primary=True), back_button(session_id))


def recheck_view(report: Report, breaker_closed: bool, title: str = "Recheck Complete",
                 session_id: str | None = None) -> ui.LayoutView:
    failed = [c for c in report.failed]
    lines = [f"## {title}", f"**Status:** {report.status.title()}"]
    if breaker_closed:
        lines.append("Automatic moderation has resumed.")
    if failed:
        listing = "\n".join(f"- {textlib.sanitize_plain(c.label)}" + (f" ({textlib.sanitize_plain(c.detail)})" if c.detail else "") + "." for c in failed[:12])
        lines.append(f"**Needs Attention**\n{listing}")
    else:
        lines.append("All checks passed.")
    view = message_view(*lines)
    return with_buttons(view, back_button(session_id)) if session_id else view


def simulation_result_view(outcome: SimulationOutcome, session_id: str | None = None) -> ui.LayoutView:
    view = _simulation_result(outcome)
    if session_id is None:
        return view
    buttons = [_button("Test Again", "test", session_id, primary=not outcome.sendable), back_button(session_id)]
    if outcome.sendable:
        buttons.insert(0, _button("Send to Moderators", "test_send", session_id, primary=True))
    return with_buttons(view, *buttons)


def _simulation_result(outcome: SimulationOutcome) -> ui.LayoutView:
    if not outcome.ok:
        listing = "\n".join(f"- {textlib.sanitize_plain(e)}" for e in outcome.errors)
        return message_view("## Test Detection", f"The test could not run.\n{listing}")
    if outcome.detected is None:
        return message_view("## Detection Test Result",
                            *([f"**User:** <@{outcome.user_id}> ({outcome.user_id})"] if outcome.user_id else []),
                            "**Detected:** Nothing",
                            *([f"-# {textlib.sanitize_plain(outcome.notes)}"] if outcome.notes else []),
                            "-# Simulation Only. No Actions Performed.")
    factors = "\n".join(f"- {textlib.sanitize_plain(label).title()}" for label in outcome.factors)
    return message_view(
        "## Detection Test Result",
        *([f"**User:** <@{outcome.user_id}> ({outcome.user_id})"] if outcome.user_id else []),
        f"**Detected:** {category_label(outcome.detected)}",
        f"**Detection Factors**\n{factors}",
        f"**Automatic Action:** {outcome.automatic}\n\n**Suggested Action:** {outcome.suggested}",
        *([f"-# {textlib.sanitize_plain(outcome.notes)}"] if outcome.notes else []),
        "-# Simulation Only. No Actions Performed.",
    )
