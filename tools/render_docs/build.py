"""Builds the README images and the demo GIF from the bot's real message layouts.

These are renders with fictional sample data, not screenshots of a live server. The views and the
modal are built by the same functions the bot uses, and ``renderer.py`` draws their Components V2
payloads in an original dark theme.

Run from the repository root with an interpreter that has the bot's dependencies and Pillow:

    python tools/render_docs/build.py

Needs Microsoft Edge (it takes the screenshots in headless mode). Output goes to ``docs/assets``,
intermediate HTML to ``.local/render-out``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image, ImageChops  # noqa: E402

import renderer as r  # noqa: E402
from automod import admin_ui, console_ui, db, modals, ui  # noqa: E402
from automod.admin import GuildStructure, SimulationOutcome  # noqa: E402
from automod.cases import CaseStore  # noqa: E402
from automod.config import GuildConfig  # noqa: E402
from automod.console import Status  # noqa: E402
from automod.detection import MessageContext, evaluate  # noqa: E402
from automod.models import Action  # noqa: E402
from automod.workflow import describe_initial_actions  # noqa: E402

ASSETS = ROOT / "docs" / "assets"
WORK = ROOT / ".local" / "render-out"
BG = (0x31, 0x33, 0x38)

# Fictional sample data. The ids are made up and obviously synthetic.
T = 1_800_000_000
GUILD, MODERATORS, LOGS, GENERAL, PROMO = 100000000000000001, 100000000000000003, 100000000000000004, 100000000000000005, 100000000000000008
ARTISTS_ROLE, MOD_USER, ARTIST_USER, SPEC = 100000000000000009, 100000000000000002, 100000000000000007, 100000000000000006
SESSION = "0123456789abcdef"
NAMES = r.Names(
    users={ARTIST_USER: "Example Artist", MOD_USER: "Moderator Sam"},
    roles={MODERATORS: "Moderators", ARTISTS_ROLE: "Artists"},
    channels={LOGS: "mod-logs", GENERAL: "general", PROMO: "promo-corner"},
    now=T,
)
AD = ("[Test of the new AutoMod system] Hey everyone! I am an artist and my commissions are open! "
      "I do VTuber models, emotes and character art. Prices start at $25, DM me to book your slot!")


def edge() -> str:
    bases = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), "C:/Program Files (x86)", "C:/Program Files"]
    for base in bases:
        if base:
            candidate = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.is_file():
                return str(candidate)
    raise SystemExit("Microsoft Edge was not found")


def screenshot(body: str, name: str, width: int, scale: int = 2, height: int = 1500, pad: int = 18) -> Image.Image:
    """Render an HTML body to an image, cropped to its content."""
    WORK.mkdir(parents=True, exist_ok=True)
    source = WORK / f"{name}.html"
    source.write_text(r.page(body, width), encoding="utf-8")
    raw = WORK / f"{name}.raw.png"
    subprocess.run(
        [edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run", "--disable-extensions",
         f"--user-data-dir={WORK / 'profile'}", f"--screenshot={raw}", f"--window-size={width},{height}",
         f"--force-device-scale-factor={scale}", source.as_uri()],
        check=True, capture_output=True, timeout=120,
    )
    image = Image.open(raw).convert("RGB")
    background = Image.new("RGB", image.size, BG)
    box = ImageChops.difference(image, background).getbbox()
    if box is None:
        raise SystemExit(f"{name}: nothing was drawn")
    bottom = min(image.height, box[3] + pad * scale)
    if bottom >= image.height - 2:
        raise SystemExit(f"{name}: content is taller than the window")
    return image.crop((0, 0, image.width, bottom))


def save_png(image: Image.Image, name: str, colours: int = 128) -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    small = image.quantize(colors=colours, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    path = ASSETS / f"{name}.png"
    small.save(path, format="PNG", optimize=True)  # no metadata chunks are written
    print(f"{path.name}: {path.stat().st_size // 1024} KB")


# Real objects from the bot.
def case(*, resolved: bool = False, action: Action = Action.KICK):
    conn = db.connect(":memory:")
    db.migrate(conn)
    store = CaseStore(conn)
    detection = evaluate(MessageContext(content=AD, account_age_days=90, joined_age_hours=2, prior_message_count=0))
    assert detection is not None
    recorded = store.record_detection(
        guild_id=GUILD, user_id=ARTIST_USER, channel_id=GENERAL, message_id=SPEC, detection=detection, content=AD,
        attachments=[], account_created_at=T - 90 * 86400, joined_at=T - 2 * 3600, known_message_count=0, now=T,
    )
    store.record_initial_actions(GUILD, recorded.case.case_id, [{"action": "delete_message", "state": "succeeded"}])
    if resolved:
        store.claim_resolution(GUILD, recorded.case.case_id, MOD_USER, action, None, T)
        store.finalize_resolution(
            GUILD, recorded.case.case_id, action_taken=action, method="Moderation Review", resolved_by=MOD_USER,
            reason=None, notification={"state": "delivered"}, now=T + 240,
        )
    return store.get(GUILD, recorded.case.case_id)


def review_message(*, resolved: bool = False, hot: set[str] | None = None) -> str:
    current = case(resolved=resolved)
    view = ui.build_review_view(
        current, action_summary=describe_initial_actions(current.initial_actions),
        ping_role_id=None if resolved else MODERATORS, resolver_name="Moderator Sam" if resolved else None,
    )
    return r.message(view.to_components(), NAMES, when="Today at 4:12 PM", hot=hot)


def review_modal_payload() -> dict:
    return modals.review_modal(GUILD, 1, [Action.BAN, Action.KICK, Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE], Action.KICK).to_dict()


def structure() -> GuildStructure:
    names = dict(
        roles=((MODERATORS, "Moderators"), (ARTISTS_ROLE, "Artists")),
        channels=((LOGS, "mod-logs", "Staff"), (GENERAL, "general", "Chat"), (PROMO, "promo-corner", "Chat")),
    )
    try:
        return GuildStructure(frozenset(), frozenset(), **names)
    except TypeError:  # an older layout of the class also carried the everyone role id
        return GuildStructure(frozenset(), frozenset(), 1, **names)


def static_images() -> None:
    wide = 640
    save_png(screenshot(review_message(), "review-pending", wide), "review-pending")
    save_png(screenshot(review_message(resolved=True), "review-resolved", wide), "review-resolved")

    payload = review_modal_payload()
    card = r.modal(payload, NAMES, {"action": "KICK", "reason": ""})
    save_png(screenshot(f'<div style="display:flex;justify-content:center;padding:26px 0;background:#1b1c20;border-radius:8px">{card}</div>',
                        "review-modal", wide), "review-modal")

    cfg = GuildConfig(log_channel_id=LOGS, moderator_role_id=MODERATORS, exempt_role_ids=frozenset({ARTISTS_ROLE}),
                      promo_channel_ids=frozenset({PROMO}))
    view = admin_ui.configure_view(SESSION, cfg, structure=structure(), pending={}, notice=None)
    save_png(screenshot(r.message(view.to_components(), NAMES, when="Today at 4:20 PM"), "owner-configure", wide), "owner-configure")

    detection = evaluate(MessageContext(content=AD, account_age_days=90, joined_age_hours=None, prior_message_count=0))
    assert detection is not None
    outcome = SimulationOutcome(
        True, detected=detection.category, factors=tuple(f.label for f in detection.factors), automatic="DELETE",
        suggested=detection.suggested_action.value, notes="Used the real account age (90 days) and 0 known messages for that user.",
        user_id=ARTIST_USER, sendable=True,
    )
    shown = admin_ui.simulation_result_view(outcome, SESSION)
    save_png(screenshot(r.message(shown.to_components(), NAMES, when="Today at 4:21 PM"), "test-result", wide), "test-result")

    status = Status(version="1.0.0", schema=9, uptime_seconds=3 * 86400 + 5400, configured_servers=2, active_servers=2, breaker_open=0,
                    paused=[], backups=14, newest_backup_age=7200, log_bytes=40960, database_bytes=4 * 1024 * 1024,
                    queued_notices=0, updater=None, stopped=False)
    home = console_ui.home_view(SESSION, status, owns_servers=True)
    save_png(screenshot(r.message(home.to_components(), NAMES, when="Today at 4:22 PM"), "console-home", wide), "console-home")


# The demo GIF.
GIF_WIDTH = 700
CAPTION_CSS = ('position:absolute;left:0;right:0;bottom:0;background:#1e1f22;color:#dbdee1;font-size:15px;'
               'padding:10px 20px;border-top:1px solid #3f4147')


def scene(channel: str, inner: str, caption: str, *, overlay: str = "") -> str:
    head = f'<div class="chan" style="margin:-18px -20px 14px -20px"><b>#</b>{channel}</div>'
    return (f'<div style="position:relative;min-height:{SCENE_HEIGHT}px">{head}{inner}{overlay}'
            f'<div style="{CAPTION_CSS}"><strong>{caption}</strong></div></div>')


SCENE_HEIGHT = 610
CONTEXT = (r.chat("Casey", "anyone up for a game tonight?", NAMES, when="Today at 4:09 PM", colour=3)
           + '<div style="height:12px"></div>'
           + r.chat("Riley", "count me in!", NAMES, when="Today at 4:10 PM", colour=4)
           + '<div style="height:12px"></div>')


def gif() -> None:
    advert = r.chat("Example Artist", AD, NAMES)
    frames = [
        (scene("general", CONTEXT + advert, "1. A newcomer posts a commission ad"), 2800),
        (scene("general", CONTEXT + '<div class="note">1 message was removed by AutoMod</div>', "2. AutoMod deletes it at once"), 2200),
        (scene("mod-logs", review_message(), "3. Moderators are pinged with the evidence and a suggestion"), 3800),
        (scene("mod-logs", review_message(hot={"Review"}), "4. A moderator selects Review"), 1600),
        (scene("mod-logs", review_message(), "5. They choose an action",
               overlay='<div class="dim" style="margin:-18px -20px 0 -20px;bottom:0"></div>'
                       '<div style="position:absolute;left:50%;top:6px;transform:translateX(-50%)">'
                       + r.modal(review_modal_payload(), NAMES, {"action": "KICK"}) + "</div>"), 3400),
        (scene("mod-logs", review_message(resolved=True), "6. The case is closed and the message shows what happened"), 3400),
    ]
    images = [screenshot(body, f"demo-{i}", GIF_WIDTH, scale=1, height=900) for i, (body, _) in enumerate(frames)]
    height = max(image.height for image in images)
    padded = []
    for image in images:
        canvas = Image.new("RGB", (image.width, height), BG)
        canvas.paste(image, (0, 0))
        padded.append(canvas)
    sheet = Image.new("RGB", (padded[0].width, height * len(padded)))
    for i, image in enumerate(padded):
        sheet.paste(image, (0, i * height))
    palette = sheet.quantize(colors=96, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    frames_p = [image.quantize(palette=palette, dither=Image.Dither.NONE) for image in padded]
    out = ASSETS / "demo.gif"
    frames_p[0].save(out, save_all=True, append_images=frames_p[1:], duration=[d for _, d in frames], loop=0, optimize=True, disposal=1)
    print(f"demo.gif: {out.stat().st_size // 1024} KB, {len(frames)} frames, {sum(d for _, d in frames) / 1000:.1f} s")


if __name__ == "__main__":
    static_images()
    gif()
