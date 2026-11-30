"""Application settings and per server configuration.

Application settings (credentials, data location) come from the environment and are
never written to the database or shown in Discord. Server configuration is stored as
validated JSON and can only reference roles and channels of its own server.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from .detection import AUTOMATIC_ACTIONS, DetectionSettings

MAX_SNOWFLAKE = (1 << 63) - 1
MAX_TEMPLATE_LENGTH = 1000
MAX_REMINDERS = 5
MAX_LISTED_IDS = 100

DEFAULT_REMINDER_OFFSETS = (3600, 86400)  # one hour and twenty four hours after detection

TEMPLATE_KEYS = ("ban", "kick", "warn", "mute", "false_positive", "restricted")

# Proposed defaults. Wording and which notices are sent are configurable and pending review.
DEFAULT_TEMPLATES: dict[str, str] = {
    "ban": "## Moderation Notice\nYou are being banned from {server} for advertising.",
    "kick": "## Moderation Notice\nYou are being removed from {server} for advertising.",
    "warn": "## Moderation Notice\nWarning from {server}: advertising is not allowed here.",
    "mute": "## Moderation Notice\nYou have been muted in {server}.",
    "false_positive": "## Moderation Notice\nYour message was flagged by mistake. Sorry about that.",
    "restricted": "## Moderation Notice\nYour message in {server} is being reviewed by moderators.",
}
DEFAULT_TEMPLATE_ENABLED: dict[str, bool] = {
    "ban": True, "kick": True, "warn": True, "mute": True, "false_positive": True, "restricted": False,
}


class ConfigError(ValueError):
    """A configuration value is invalid. The message is safe to show to the server owner."""


@dataclass(frozen=True, slots=True)
class AppSettings:
    token: str = field(repr=False)  # never printed
    data_dir: Path
    log_level: str = "INFO"
    maintainer_id: int | None = None
    retention_days: int = 365  # resolved cases and their evidence are deleted after this long
    backup_keep: int = 14  # daily backups kept

    def __repr__(self) -> str:
        return f"AppSettings(data_dir={self.data_dir!s}, log_level={self.log_level!r}, token=<redacted>)"


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. No expansion, no command substitution, nothing is executed."""
    values: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.replace("_", "").isalnum() and key.isupper():
            values[key] = value.strip().strip('"').strip("'")
    return values


def load_settings(environ: Mapping[str, str] | None = None) -> AppSettings:
    env = os.environ if environ is None else environ
    token = env.get("AUTOMOD_DISCORD_TOKEN", "").strip()
    if not token:
        raise ConfigError("AUTOMOD_DISCORD_TOKEN is not set")
    level = env.get("AUTOMOD_LOG_LEVEL", "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError("AUTOMOD_LOG_LEVEL is not valid")
    maintainer = env.get("AUTOMOD_MAINTAINER_ID", "").strip()
    return AppSettings(
        token=token,
        data_dir=Path(env.get("AUTOMOD_DATA_DIR", "data")),
        log_level=level,
        maintainer_id=_snowflake(maintainer, "maintainer id") if maintainer else None,
        retention_days=_bounded_int(env.get("AUTOMOD_RETENTION_DAYS", "365"), "retention days", 30, 3650),
        backup_keep=_bounded_int(env.get("AUTOMOD_BACKUP_KEEP", "14"), "backups kept", 1, 365),
    )


def _bounded_int(value: str, label: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{label} is not valid") from None
    if not low <= number <= high:
        raise ConfigError(f"{label} must be between {low} and {high}")
    return number


def _snowflake(value: Any, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{label} is not valid") from None
    if isinstance(value, bool) or not 0 < number <= MAX_SNOWFLAKE:
        raise ConfigError(f"{label} is not valid")
    return number


def _id_set(values: Iterable[Any], label: str) -> frozenset[int]:
    items = list(values)
    if len(items) > MAX_LISTED_IDS:
        raise ConfigError(f"{label} has too many entries")
    return frozenset(_snowflake(v, label) for v in items)


@dataclass(frozen=True, slots=True)
class GuildConfig:
    log_channel_id: int | None = None
    moderator_role_id: int | None = None
    exempt_role_ids: frozenset[int] = frozenset()
    exempt_channel_ids: frozenset[int] = frozenset()
    trusted_user_ids: frozenset[int] = frozenset()
    promo_channel_ids: frozenset[int] = frozenset()  # commission advertising is allowed here
    showcase_live: bool = False  # off: the showcase signal only shows in a rescan. On: new posts are reported as they happen
    showcase_channel_ids: frozenset[int] = frozenset()  # where people post their own art; a newcomer's first image here is reviewed
    detection: DetectionSettings = DetectionSettings()
    reminder_offsets: tuple[int, ...] = DEFAULT_REMINDER_OFFSETS
    templates: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_TEMPLATES))
    template_enabled: Mapping[str, bool] = field(default_factory=lambda: dict(DEFAULT_TEMPLATE_ENABLED))

    def missing_required(self) -> list[str]:
        required = {
            "Moderation Logs Channel": self.log_channel_id,
            "Moderator Role": self.moderator_role_id,
        }
        return [label for label, value in required.items() if value is None]

    def to_json(self) -> str:
        data: dict[str, Any] = {
            "log_channel_id": self.log_channel_id,
            "moderator_role_id": self.moderator_role_id,
            "exempt_role_ids": sorted(self.exempt_role_ids),
            "exempt_channel_ids": sorted(self.exempt_channel_ids),
            "trusted_user_ids": sorted(self.trusted_user_ids),
            "promo_channel_ids": sorted(self.promo_channel_ids),
            "showcase_channel_ids": sorted(self.showcase_channel_ids),
            "showcase_live": self.showcase_live,
            "detection": {f.name: getattr(self.detection, f.name) for f in fields(DetectionSettings)},
            "reminder_offsets": list(self.reminder_offsets),
            "templates": dict(self.templates),
            "template_enabled": dict(self.template_enabled),
        }
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "GuildConfig":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ConfigError("stored configuration is not valid") from None
        if not isinstance(data, dict):
            raise ConfigError("stored configuration is not valid")
        return parse_config(data)


def _number(value: Any, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ConfigError(f"{label} must be between {low:g} and {high:g}")
    return value


def parse_config(data: Mapping[str, Any]) -> GuildConfig:
    """Build and validate a configuration from untrusted data."""
    base = GuildConfig()

    def optional_id(key: str, label: str) -> int | None:
        value = data.get(key)
        return None if value is None else _snowflake(value, label)

    detection = base.detection
    det_in = data.get("detection", {})
    if not isinstance(det_in, Mapping):
        raise ConfigError("detection settings are not valid")
    updates: dict[str, Any] = {}
    limits = {
        "recent_account_days": (0, 3650), "recent_join_hours": (0, 87600), "established_message_count": (1, 10000),
        "kick_suggestion_account_days": (0, 3650),
    }
    for name, (low, high) in limits.items():
        if name in det_in:
            value = _number(det_in[name], name.replace("_", " "), low, high)
            updates[name] = int(value) if name == "established_message_count" else value
    if "automatic_action" in det_in:
        if det_in["automatic_action"] not in AUTOMATIC_ACTIONS:
            raise ConfigError("automatic action must be none, delete, or delete_and_mute")
        updates["automatic_action"] = det_in["automatic_action"]
    for name in ("monitor_edits", "monitor_established"):
        if name in det_in:
            if not isinstance(det_in[name], bool):
                raise ConfigError(f"{name.replace('_', ' ')} must be on or off")
            updates[name] = det_in[name]
    detection = replace(detection, **updates)

    offsets_in = data.get("reminder_offsets", list(DEFAULT_REMINDER_OFFSETS))
    if not isinstance(offsets_in, (list, tuple)) or len(offsets_in) > MAX_REMINDERS:
        raise ConfigError("reminder settings are not valid")
    offsets = tuple(int(_number(v, "reminder delay", 60, 30 * 86400)) for v in offsets_in)
    if list(offsets) != sorted(set(offsets)):
        raise ConfigError("reminder delays must be increasing")

    templates = dict(DEFAULT_TEMPLATES)
    enabled = dict(DEFAULT_TEMPLATE_ENABLED)
    for key, value in (data.get("templates") or {}).items():
        if key not in TEMPLATE_KEYS or not isinstance(value, str) or not 1 <= len(value) <= MAX_TEMPLATE_LENGTH:
            raise ConfigError("notification templates are not valid")
        templates[key] = value
    for key, value in (data.get("template_enabled") or {}).items():
        if key not in TEMPLATE_KEYS or not isinstance(value, bool):
            raise ConfigError("notification settings are not valid")
        enabled[key] = value

    live = data.get("showcase_live", False)
    if not isinstance(live, bool):
        raise ConfigError("showcase reports must be on or off")

    return GuildConfig(
        log_channel_id=optional_id("log_channel_id", "moderation logs channel"),
        moderator_role_id=optional_id("moderator_role_id", "moderator role"),
        exempt_role_ids=_id_set(data.get("exempt_role_ids", ()), "exempt role"),
        exempt_channel_ids=_id_set(data.get("exempt_channel_ids", ()), "exempt channel"),
        trusted_user_ids=_id_set(data.get("trusted_user_ids", ()), "trusted user"),
        promo_channel_ids=_id_set(data.get("promo_channel_ids", ()), "promotional channel"),
        showcase_channel_ids=_id_set(data.get("showcase_channel_ids", ()), "showcase channel"),
        showcase_live=live,
        detection=detection,
        reminder_offsets=offsets,
        templates=templates,
        template_enabled=enabled,
    )


def validate_for_guild(config: GuildConfig, *, role_ids: frozenset[int], channel_ids: frozenset[int]) -> None:
    """Reject configuration that points at roles or channels from another server."""
    if config.moderator_role_id is not None and config.moderator_role_id not in role_ids:
        raise ConfigError("Moderator Role does not belong to this server")
    if config.log_channel_id is not None and config.log_channel_id not in channel_ids:
        raise ConfigError("Moderation Logs Channel does not belong to this server")
    if not config.exempt_role_ids <= role_ids:
        raise ConfigError("An exempt role does not belong to this server")
    if not (config.exempt_channel_ids | config.promo_channel_ids | config.showcase_channel_ids) <= channel_ids:
        raise ConfigError("An exempt channel does not belong to this server")


class ConfigStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get(self, guild_id: int) -> GuildConfig | None:
        row = self._conn.execute("SELECT config_json FROM guild_config WHERE guild_id = ?", (guild_id,)).fetchone()
        return GuildConfig.from_json(row["config_json"]) if row else None

    def save(self, guild_id: int, config: GuildConfig, now: int) -> None:
        self._conn.execute(
            "INSERT INTO guild_config (guild_id, config_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id) DO UPDATE SET config_json = excluded.config_json, updated_at = excluded.updated_at",
            (guild_id, config.to_json(), now),
        )

    def guild_ids(self) -> list[int]:
        return [r["guild_id"] for r in self._conn.execute("SELECT guild_id FROM guild_config ORDER BY guild_id")]


def render_template(template: str, server_name: str) -> str:
    """Fill the only supported placeholder. Plain replacement, never format strings."""
    return template.replace("{server}", server_name)
