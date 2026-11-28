"""Discord screens for the maintainer console.

Same layout rules as the rest of the project: a blurple container, buttons and menus
outside it, and anything that came from a log or a user in its own escaped component.
"""

from __future__ import annotations

import discord
from discord import ui

from . import ids
from . import text as textlib
from .console import (
    CATEGORY_HELP, CATEGORY_LABELS, KIND_LABELS, AuditEntry, LimitLine, LogPage, Status,
)
from .detection import CUSTOM_CATEGORIES
from .ui import ACCENT

LEVEL_LABELS = {"all": "Everything", "warnings": "Warnings and Errors", "errors": "Errors Only"}


def age(seconds: int | None) -> str:
    if seconds is None:
        return "Never"
    if seconds < 90:
        return "Just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "Just now"


def size_label(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _button(
    label: str, action: str, session: str, *, primary: bool = False, danger: bool = False, disabled: bool = False
) -> ui.Button:
    style = discord.ButtonStyle.danger if danger else discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
    return ui.Button(
        style=style,
        label=label, custom_id=ids.admin_custom_id(action, session), disabled=disabled,
    )


def _screen(*blocks: str | ui.Item, rows: tuple[ui.ActionRow, ...] = ()) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=ACCENT)
    for block in blocks:
        box.add_item(ui.TextDisplay(block) if isinstance(block, str) else block)
    view.add_item(box)
    for row in rows:
        view.add_item(row)
    return view


def _row(*buttons: ui.Button) -> ui.ActionRow:
    row = ui.ActionRow()
    for button in buttons:
        row.add_item(button)
    return row


def _notice(text: str | None) -> list[str]:
    return [f"-# {textlib.sanitize_plain(text)}"] if text else []


def home_view(session: str, status: Status, *, owns_servers: bool, notice: str | None = None) -> ui.LayoutView:
    return _screen(
        "## Automated Moderation\n**Maintainer Console**\n\n"
        + ("**STOPPED.** Nothing is judged, deleted, posted, or sent.\n\n" if status.stopped else "")
        + f"**Version:** {textlib.sanitize_plain(status.version)}\n\n"
        f"**Servers:** {status.configured_servers} Configured, {status.active_servers} Active\n\n"
        f"**Running For:** {age(status.uptime_seconds)}",
        "-# Changes made here apply immediately. No restart is needed.",
        *_notice(notice),
        rows=(
            _row(_button("Status", "m_status", session, primary=True), _button("Rules", "m_rules", session),
                 _button("Limits", "m_limits", session), _button("Logs", "m_logs", session)),
            _row(
                *((_button("Servers", "m_servers", session),) if owns_servers else ()),
                _button("Resume", "m_resume", session, primary=True) if status.stopped
                else _button("Emergency Stop", "m_stop", session, danger=True),
            ),
        ),
    )


def status_view(session: str, status: Status) -> ui.LayoutView:
    paused = ", ".join(f"{name} ({age(wait)})" for name, wait in status.paused) or "None"
    lines = [
        "## Status",
        f"**Version:** {textlib.sanitize_plain(status.version)}\n\n**Database Schema:** {status.schema}\n\n**Running For:** {age(status.uptime_seconds)}",
    ]
    detail = (
        f"**Servers:** {status.configured_servers} Configured, {status.active_servers} Active\n\n"
        f"**Circuit Breakers Open:** {status.breaker_open}\n\n"
        f"**Actions Paused By Limits:** {paused}\n\n"
        f"**Last Backup:** {age(status.newest_backup_age)}{' ago' if status.newest_backup_age else ''} ({status.backups} Kept)\n\n"
        f"**Database Size:** {size_label(status.database_bytes)}\n\n"
        f"**Log Size:** {size_label(status.log_bytes)}\n\n"
        f"**Queued Notices:** {status.queued_notices}"
    )
    blocks: list[str] = [lines[0] + "\n" + lines[1], detail]
    if status.stopped:
        blocks.insert(0, "**STOPPED.** Nothing is judged, deleted, posted, or sent. Resume from the home screen.")
    if status.updater is not None:
        u = status.updater
        failed = ", ".join(f"v{textlib.sanitize_plain(v)}" for v in u["failed"]) or "None"
        blocks.append(
            f"**Updates**\n**Installed:** v{textlib.sanitize_plain(u['current'])}\n\n**Previous:** v{textlib.sanitize_plain(u['previous'] or '?')}\n\n"
            f"**Releases Skipped After Failing:** {failed}"
            + (f"\n\n**Last Failure:** {textlib.sanitize_plain(u['last_failure'])}" if u["last_failure"] else "")
        )
    return _screen(*blocks, rows=(_row(_button("Back", "m_home", session)),))


# Rules.
def rules_view(session: str, counts: dict[str, int], *, notice: str | None = None) -> ui.LayoutView:
    options = [
        discord.SelectOption(
            label=CATEGORY_LABELS[c], value=c,
            description=f"{counts.get(c, 0)} custom phrase{'s' if counts.get(c, 0) != 1 else ''}",
        )
        for c in CUSTOM_CATEGORIES
    ]
    return _screen(
        "## Rules\nAdd your own phrases to each category. The built in rules stay in place, and your phrases are added to them. "
        "Changes apply to the next message.",
        *_notice(notice),
        rows=(
            ui.ActionRow(ui.Select(custom_id=ids.admin_custom_id("m_rule_class", session), placeholder="Select a Category",
                                   options=options, min_values=1, max_values=1)),
            _row(_button("Back", "m_home", session)),
        ),
    )


def rule_category_view(session: str, category: str, phrases: list[str], *, notice: str | None = None) -> ui.LayoutView:
    shown = phrases[:20]
    listing = "\n".join(f"- {textlib.escape_inline(p, 60)}" for p in shown) or "- None yet."
    more = f"\n-# And {len(phrases) - len(shown)} more." if len(phrases) > len(shown) else ""
    return _screen(
        f"## {CATEGORY_LABELS[category]}\n{CATEGORY_HELP[category]}",
        f"**Custom Phrases:** {len(phrases)}",
        listing + more,  # escaped one line items, apart from the trusted text above
        *_notice(notice),
        rows=(_row(_button("Edit Phrases", "m_rule_edit", session, primary=True), _button("Back", "m_rules", session)),),
    )


def rule_modal(session: str, category: str, phrases: list[str]) -> ui.Modal:
    modal = ui.Modal(title=textlib.truncate(CATEGORY_LABELS[category], 45), custom_id=ids.admin_custom_id("m_rule_modal", session))
    modal.add_item(ui.Label(
        text="Phrases", description="One per line. This replaces the whole list for the category.",
        component=ui.TextInput(custom_id="phrases", style=discord.TextStyle.paragraph, required=False,
                               default="\n".join(phrases)[:4000] or None, max_length=4000),
    ))
    return modal


# Limits.
def limits_view(session: str, *, notice: str | None = None) -> ui.LayoutView:
    options = [discord.SelectOption(label=label, value=kind) for kind, label in KIND_LABELS.items()]
    return _screen(
        "## Limits\nHow many of each action are allowed in a window. Lower numbers are safer, and 0 switches an action off. "
        "Each number has a ceiling that cannot be exceeded from Discord.",
        *_notice(notice),
        rows=(
            ui.ActionRow(ui.Select(custom_id=ids.admin_custom_id("m_limit_kind", session), placeholder="Select an Action",
                                   options=options, min_values=1, max_values=1)),
            _row(_button("Back", "m_home", session)),
        ),
    )


def limit_kind_view(session: str, kind: str, lines: list[LimitLine], *, notice: str | None = None) -> ui.LayoutView:
    body = "\n\n".join(
        f"**{line.label}:** {line.count}" + (f" (Default {line.default})" if line.count != line.default else "") + f"\n-# From {line.low} to {line.high}"
        for line in lines
    )
    return _screen(
        f"## {KIND_LABELS[kind]}",
        body,
        *_notice(notice),
        rows=(_row(_button("Edit", "m_limit_edit", session, primary=True), _button("Reset to Defaults", "m_limit_reset", session),
                   _button("Back", "m_limits", session)),),
    )


def limit_modal(session: str, kind: str, lines: list[LimitLine]) -> ui.Modal:
    modal = ui.Modal(title=textlib.truncate(KIND_LABELS[kind], 45), custom_id=ids.admin_custom_id("m_limit_modal", session))
    for index, line in enumerate(lines[:5]):
        modal.add_item(ui.Label(
            text=textlib.truncate(line.label, 45), description=f"From {line.low} to {line.high}. Default {line.default}.",
            component=ui.TextInput(custom_id=f"v{index}", default=str(line.count), required=True, max_length=6),
        ))
    return modal


# Logs.
def logs_view(session: str, page: LogPage, level: str, *, notice: str | None = None) -> ui.LayoutView:
    body = textlib.display_quote("\n".join(page.lines)) if page.lines else "No log lines for this filter."
    options = [discord.SelectOption(label=label, value=key, default=key == level) for key, label in LEVEL_LABELS.items()]
    return _screen(
        f"## Logs\n**Showing:** {LEVEL_LABELS.get(level, 'Everything')}, Newest First\n-# Page {page.page + 1}",
        body,  # log text is cleaned when written, and is still escaped and quoted here
        *_notice(notice),
        rows=(
            ui.ActionRow(ui.Select(custom_id=ids.admin_custom_id("m_log_level", session), placeholder="Filter",
                                   options=options, min_values=1, max_values=1)),
            _row(_button("Newer", "m_log_newer", session, disabled=not page.has_newer),
                 _button("Older", "m_log_older", session, disabled=not page.has_older),
                 _button("Refresh", "m_log_refresh", session, primary=True)),
            _row(_button("Changes", "m_audit", session), _button("Download Log", "m_log_file", session),
                 _button("Back", "m_home", session)),
        ),
    )


def audit_view(session: str, entries: list[AuditEntry]) -> ui.LayoutView:
    lines = "\n".join(
        f"- <t:{e.at}:R> <@{e.actor_id}> {textlib.escape_inline(e.area, 30)}: {textlib.escape_inline(e.summary, 120)}"
        for e in entries
    ) or "- Nothing has been changed yet."
    return _screen(
        "## Changes\nEvery setting changed through Discord, newest first.",
        lines,
        rows=(_row(_button("Back to Logs", "m_logs", session)),),
    )
