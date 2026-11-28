"""Messages for the application maintainer, and the heartbeat the updater relies on.

The updater runs separately and cannot talk to Discord. It leaves small JSON files in a
queue directory, and the running bot turns them into direct messages. If the bot cannot
start, the files simply wait, so nothing is lost.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from . import text as textlib

MAX_QUEUE = 50
MAX_FILE_BYTES = 8192

CATEGORY_LABELS = {
    "network": "Network Unavailable",
    "credential": "Release Access Credential Rejected",
    "download": "Download Failed",
    "signature": "Signature Verification Failed",
    "archive": "Invalid Release Archive",
    "compatibility": "Compatibility Check Failed",
    "disk_space": "Insufficient Disk Space",
    "dependencies": "Dependency Installation Failed",
    "predeploy": "Predeployment Checks Failed",
    "activation": "Service Restart Failed",
    "health": "Health Verification Failed",
}

_VERSION_CHARS = set("0123456789.")
_ACTION_LABELS = {
    "delete_message": "Message Deletion", "ban": "Ban", "kick": "Kick", "role_change": "Role Change",
    "dm": "Direct Message", "post": "Posted Message", "owner_notice": "Owner Notice", "lookup": "Lookup",
}


def _version(value: Any) -> str:
    text = str(value or "")
    return f"v{text}" if text and set(text) <= _VERSION_CHARS else "Unknown"


def render_notification(payload: Any) -> str | None:
    """Turn a queued update message into text, or None when it is not a recognised message."""
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    if kind == "update_installed":
        return (
            "## Update Installed\n"
            f"**Previous Version:** {_version(payload.get('previous'))}\n\n"
            f"**Current Version:** {_version(payload.get('current'))}\n\n"
            f"**Status:** {textlib.escape_inline(str(payload.get('status', 'Healthy')), 20)}\n\n"
            f"**Database:** {textlib.escape_inline(str(payload.get('database', 'Good')), 20)}\n\n"
            f"**Modules:** {textlib.escape_inline(str(payload.get('modules', 'Good')), 20)}\n"
            "-# Updated just now"
        )
    if kind == "update_failed":
        category = CATEGORY_LABELS.get(str(payload.get("category")), "Update Failed")
        attempted = "Rollback Attempted" if payload.get("rollback_attempted") else "No Rollback Needed"
        succeeded = payload.get("rollback_succeeded")
        outcome = "Yes" if succeeded else ("No" if payload.get("rollback_attempted") else "Not Applicable")
        return (
            "## Update Failed\n"
            f"**Attempted Version:** {_version(payload.get('attempted'))}\n\n"
            f"**Failure Category:** {category}\n\n"
            f"**Rollback:** {attempted}\n\n"
            f"**Rollback Succeeded:** {outcome}\n\n"
            f"**Running Version:** {_version(payload.get('running'))}\n"
            "-# No further attempts will be made for this release."
        )
    if kind == "rate_limit":
        action = _ACTION_LABELS.get(str(payload.get("action")), "Action")
        refused = payload.get("refused")
        count = refused if isinstance(refused, int) and not isinstance(refused, bool) and 0 <= refused < 10**6 else 0
        return (
            "## Action Limit Reached\n"
            f"**Action:** {action}\n\n"
            f"**Times Refused:** {count}\n"
            "-# Further attempts are refused until the limit clears."
        )
    return None


def queue_notification(directory: Path, payload: dict[str, Any], now: datetime) -> None:
    """Leave a message for the maintainer. The running bot delivers it, so nothing here talks to Discord."""
    directory.mkdir(parents=True, exist_ok=True)
    # A random suffix, so two notices created in the same instant can never overwrite each other.
    name = f"{now.strftime('%Y%m%d-%H%M%S-%f')}-{secrets.token_hex(3)}-limit.json"
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def pending_notifications(directory: Path) -> list[tuple[Path, str]]:
    """Queued messages, oldest first, each as (file, text). Unreadable or unknown files are dropped."""
    if not directory.is_dir():
        return []
    files = sorted(p for p in directory.glob("*.json") if p.is_file())
    for stale in files[:-MAX_QUEUE]:  # a runaway queue must not grow without bound
        stale.unlink(missing_ok=True)
    result: list[tuple[Path, str]] = []
    for path in files[-MAX_QUEUE:]:
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("too large")
            text = render_notification(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            continue
        if text is None:
            path.unlink(missing_ok=True)
        else:
            result.append((path, text))
    return result


def write_health_file(data_dir: Path, version: str, schema: int, healthy: bool, now: datetime) -> None:
    """Heartbeat for the updater: which version is running, and that it came up healthy."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / "health.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(
        json.dumps({"version": version, "schema": schema, "healthy": healthy, "ready_at": now.timestamp()}),
        encoding="utf-8",
    )
    os.replace(temp, target)
