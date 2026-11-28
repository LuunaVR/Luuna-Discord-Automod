"""Draws the bot's real Discord Components V2 layouts as HTML, for the README images.

These are renders, not screenshots. The structure comes from the real views the bot builds
(``LayoutView.to_components()`` and ``Modal.to_dict()``), filled with fictional sample data. The
look is an original dark theme written for this project, it is close to a chat client but it is not
one, and it uses no logos, no fonts beyond generic system ones, and no assets from anywhere else.

Standard library only.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from datetime import datetime, timezone

CSS = """
* { box-sizing: border-box; }
body { margin: 0; background: #313338; color: #dbdee1; font-family: "Segoe UI", Arial, Helvetica, sans-serif; font-size: 16px; line-height: 1.375; }
.wrap { width: %(width)dpx; padding: 18px 20px 22px 20px; }
.row { display: flex; gap: 14px; position: relative; }
.avatar { flex: none; width: 40px; height: 40px; border-radius: 50%%; display: flex; align-items: center; justify-content: center; font-weight: 700; color: #fff; font-size: 18px; margin-top: 2px; }
.col { min-width: 0; flex: 1; }
.head { display: flex; align-items: center; gap: 8px; margin-bottom: 4px; }
.name { font-weight: 600; color: #fff; }
.tag { background: #5865f2; color: #fff; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 1px 5px; letter-spacing: .3px; }
.time { color: #949ba4; font-size: 12px; }
.plain { color: #dbdee1; white-space: pre-wrap; }
.box { background: #2b2d31; border-radius: 8px; border-left: 4px solid #5865f2; padding: 14px 16px; margin-top: 6px; max-width: 520px; }
.box > * + * { margin-top: 8px; }
.sep { height: 1px; background: #3f4147; margin: 12px 0 !important; }
.h1 { font-size: 24px; font-weight: 700; color: #fff; }
.h2 { font-size: 20px; font-weight: 700; color: #fff; }
.h3 { font-size: 17px; font-weight: 700; color: #fff; }
.sub { font-size: 12px; color: #949ba4; }
.p { margin: 0; }
.p + .p { margin-top: 4px; }
.quote { border-left: 4px solid #4e5058; padding: 0 0 0 10px; border-radius: 2px; }
.li { padding-left: 18px; position: relative; }
.li:before { content: ""; position: absolute; left: 6px; top: 10px; width: 5px; height: 5px; border-radius: 50%%; background: #dbdee1; }
code { background: #1e1f22; border-radius: 4px; padding: 0 4px; font-family: Consolas, "Courier New", monospace; font-size: 14px; }
.chip { background: rgba(88,101,242,.3); color: #c9cdfb; border-radius: 4px; padding: 0 3px; font-weight: 500; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; max-width: 520px; }
.btn { font-size: 14px; font-weight: 500; color: #fff; border-radius: 4px; padding: 7px 16px; min-height: 32px; line-height: 18px; }
.b1 { background: #5865f2; } .b2 { background: #4e5058; } .b3 { background: #248046; } .b4 { background: #da373c; }
.btn.off { opacity: .5; }
.btn.hot { box-shadow: 0 0 0 3px #ffffff55, 0 0 0 5px #5865f2; position: relative; }
.select { background: #1e1f22; border: 1px solid #1e1f22; border-radius: 4px; padding: 9px 12px; font-size: 14px; color: #949ba4; display: flex; justify-content: space-between; margin-top: 8px; max-width: 520px; }
.select.has { color: #dbdee1; }
.section { display: flex; gap: 12px; align-items: center; justify-content: space-between; }
.section > .txt { flex: 1; min-width: 0; }
.chan { color: #fff; font-weight: 600; padding: 10px 20px; border-bottom: 1px solid #1f2023; background: #313338; font-size: 16px; }
.chan b { color: #80848e; font-weight: 400; margin-right: 6px; }
.note { color: #949ba4; font-style: italic; font-size: 14px; padding: 6px 0 6px 54px; }
.dim { position: absolute; inset: 0; background: rgba(0,0,0,.62); }
.modal { background: #313338; border-radius: 6px; width: 440px; box-shadow: 0 8px 30px rgba(0,0,0,.5); }
.modal .mh { padding: 18px 20px 4px 20px; font-size: 20px; font-weight: 700; color: #fff; }
.modal .mb { padding: 8px 20px 12px 20px; }
.modal .lab { font-size: 12px; font-weight: 700; color: #b5bac1; text-transform: uppercase; letter-spacing: .3px; margin-top: 14px; }
.modal .desc { font-size: 13px; color: #949ba4; margin-top: 2px; }
.field { background: #1e1f22; border-radius: 4px; padding: 10px 12px; min-height: 40px; margin-top: 8px; color: #dbdee1; font-size: 15px; }
.field.ph { color: #6d6f78; }
.field.tall { min-height: 84px; }
.modal .mf { background: #2b2d31; padding: 14px 20px; display: flex; justify-content: flex-end; gap: 10px; border-radius: 0 0 6px 6px; }
.cursor { position: absolute; width: 0; height: 0; border-left: 9px solid transparent; border-right: 9px solid transparent; border-bottom: 20px solid #fff; transform: rotate(-30deg); filter: drop-shadow(0 1px 1px #000); }
"""

STYLES = {1: "b1", 2: "b2", 3: "b3", 4: "b4"}
AVATAR_COLOURS = ("#5865f2", "#3ba55d", "#eb459e", "#f0b232", "#9b59b6")
_ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>~@:/\"'$&])")


class Names:
    """Display names for the mentions that appear in a layout, all fictional."""

    def __init__(self, users: Mapping[int, str] | None = None, roles: Mapping[int, str] | None = None,
                 channels: Mapping[int, str] | None = None, now: int = 1_800_000_000) -> None:
        self.users = dict(users or {})
        self.roles = dict(roles or {})
        self.channels = dict(channels or {})
        self.now = now


def _relative(delta: int) -> str:
    if delta < 60:
        return "a few seconds ago"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if delta >= size:
            n = delta // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def _time(ts: int, style: str, names: Names) -> str:
    if style == "R":
        return _relative(max(0, names.now - ts))
    moment = datetime.fromtimestamp(ts, tz=timezone.utc)
    return moment.strftime("%B %d, %Y %I:%M %p").replace(" 0", " ")


def inline(raw: str, names: Names) -> str:
    """The markdown the bot uses inside one line, as HTML."""
    parts: list[str] = []
    stash: list[str] = []

    def hold(value: str) -> str:
        stash.append(value)
        return f"\x00{len(stash) - 1}\x00"

    text = _ESCAPED.sub(lambda m: hold(html.escape(m.group(1))), raw)
    text = re.sub(r"`([^`]+)`", lambda m: hold(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = re.sub(r"<@&(\d+)>", lambda m: hold(f'<span class="chip">@{html.escape(names.roles.get(int(m.group(1)), "role"))}</span>'), text)
    text = re.sub(r"<@!?(\d+)>", lambda m: hold(f'<span class="chip">@{html.escape(names.users.get(int(m.group(1)), "user"))}</span>'), text)
    text = re.sub(r"<#(\d+)>", lambda m: hold(f'<span class="chip">#{html.escape(names.channels.get(int(m.group(1)), "channel"))}</span>'), text)
    text = re.sub(r"<t:(\d+)(?::([a-zA-Z]))?>", lambda m: hold(html.escape(_time(int(m.group(1)), m.group(2) or "f", names))), text)
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    text = re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text)
    parts.append(text)
    return "".join(parts)


def markdown(raw: str, names: Names) -> str:
    """Headings, subtext, quotes, lists and paragraphs, which is all the bot ever writes."""
    out: list[str] = []
    for line in raw.split("\n"):
        if line.startswith("-# "):
            out.append(f'<div class="sub">{inline(line[3:], names)}</div>')
        elif line.startswith("### "):
            out.append(f'<div class="h3">{inline(line[4:], names)}</div>')
        elif line.startswith("## "):
            out.append(f'<div class="h2">{inline(line[3:], names)}</div>')
        elif line.startswith("# "):
            out.append(f'<div class="h1">{inline(line[2:], names)}</div>')
        elif line.startswith("> "):
            out.append(f'<div class="p quote">{inline(line[2:], names) or "&nbsp;"}</div>')
        elif line.startswith("- "):
            out.append(f'<div class="p li">{inline(line[2:], names)}</div>')
        elif line.strip() == "":
            out.append('<div style="height:6px"></div>')
        else:
            out.append(f'<div class="p">{inline(line, names)}</div>')
    return "".join(out)


def _button(item: Mapping, hot: set[str]) -> str:
    cls = STYLES.get(item.get("style", 2), "b2")
    off = " off" if item.get("disabled") else ""
    label = html.escape(str(item.get("label", "")))
    on = " hot" if str(item.get("label", "")) in hot else ""
    return f'<div class="btn {cls}{off}{on}">{label}</div>'


def _select(item: Mapping, chosen: str | None = None) -> str:
    shown = chosen or item.get("placeholder") or "Select"
    cls = " has" if chosen else ""
    return f'<div class="select{cls}"><span>{html.escape(str(shown))}</span><span>&#9662;</span></div>'


def render_item(item: Mapping, names: Names, hot: set[str]) -> str:
    kind = item.get("type")
    if kind == 10:
        return markdown(item["content"], names)
    if kind == 14:
        return '<div class="sep"></div>'
    if kind == 1:
        pieces = []
        for child in item.get("components", []):
            pieces.append(_select(child) if child.get("type") == 3 else _button(child, hot))
        buttons = "".join(p for p in pieces if "btn" in p)
        selects = "".join(p for p in pieces if "select" in p)
        return (f'<div class="actions">{buttons}</div>' if buttons else "") + selects
    if kind == 9:
        body = "".join(render_item(c, names, hot) for c in item.get("components", []))
        accessory = item.get("accessory")
        side = _button(accessory, hot) if accessory else ""
        return f'<div class="section"><div class="txt">{body}</div>{side}</div>'
    if kind == 17:
        colour = item.get("accent_color")
        style = f' style="border-left-color:#{colour:06x}"' if isinstance(colour, int) else ""
        inner = "".join(render_item(c, names, hot) for c in item.get("components", []))
        return f'<div class="box"{style}>{inner}</div>'
    return ""


def message(components: list[Mapping], names: Names, *, author: str = "AutoMod", app: bool = True,
            when: str = "Today at 4:12 PM", colour: int = 0, hot: set[str] | None = None) -> str:
    """One bot message: avatar, name, APP tag and the rendered components."""
    hot = hot or set()
    body = "".join(render_item(c, names, hot) for c in components)
    tag = '<span class="tag">APP</span>' if app else ""
    return (f'<div class="row"><div class="avatar" style="background:{AVATAR_COLOURS[colour]}">{html.escape(author[:1])}</div>'
            f'<div class="col"><div class="head"><span class="name">{html.escape(author)}</span>{tag}'
            f'<span class="time">{html.escape(when)}</span></div>{body}</div></div>')


def chat(author: str, text: str, names: Names, *, when: str = "Today at 4:11 PM", colour: int = 1) -> str:
    """A plain message from a person."""
    return (f'<div class="row"><div class="avatar" style="background:{AVATAR_COLOURS[colour]}">{html.escape(author[:1])}</div>'
            f'<div class="col"><div class="head"><span class="name">{html.escape(author)}</span>'
            f'<span class="time">{html.escape(when)}</span></div><div class="plain">{inline(text, names)}</div></div></div>')


def modal(payload: Mapping, names: Names, values: Mapping[str, str] | None = None) -> str:
    """A modal card from ``Modal.to_dict()``. ``values`` fills fields or picks a select option by custom id."""
    values = values or {}
    parts = [f'<div class="modal"><div class="mh">{html.escape(payload["title"])}</div><div class="mb">']
    for label in payload.get("components", []):
        inner = label.get("component", {})
        parts.append(f'<div class="lab">{html.escape(label.get("label", ""))}</div>')
        if label.get("description"):
            parts.append(f'<div class="desc">{html.escape(label["description"])}</div>')
        cid = inner.get("custom_id", "")
        if inner.get("type") == 3:
            chosen = values.get(cid)
            options = {o["value"]: o["label"] for o in inner.get("options", [])}
            parts.append(_select(inner, options.get(chosen, chosen) if chosen else None))
        else:
            value = values.get(cid) or inner.get("value")
            tall = " tall" if inner.get("style") == 2 else ""
            if value:
                parts.append(f'<div class="field{tall}">{html.escape(value)}</div>')
            else:
                parts.append(f'<div class="field ph{tall}">{html.escape(inner.get("placeholder", ""))}</div>')
    parts.append('</div><div class="mf"><div class="btn b2">Cancel</div><div class="btn b1">Submit</div></div></div>')
    return "".join(parts)


def page(body: str, width: int = 620) -> str:
    return f'<!doctype html><html><head><meta charset="utf-8"><style>{CSS % {"width": width}}</style></head><body><div class="wrap">{body}</div></body></html>'
