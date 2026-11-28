"""Logging that cannot leak credentials or be forged.

Discord content and names are untrusted, so control characters are replaced to stop
log injection, and anything that looks like a bot token or an authorization header is
redacted. Files rotate so logs cannot fill the disk.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
from collections.abc import Iterable
from pathlib import Path

MAX_LINE = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}")
_AUTH_HEADER = re.compile(r"(?i)\b(authorization|bearer|bot)[:=\s]+[A-Za-z0-9._~+/=-]{16,}")
_QUERY_SECRET = re.compile(r"(?i)([?&](?:token|sig|signature|key)=)[^&\s]+")
REDACTED = "<redacted>"


def sanitize(text: str, secrets: Iterable[str] = ()) -> str:
    """Make one log line safe: redact secrets and neutralise control characters."""
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTED)
    text = _TOKEN_SHAPE.sub(REDACTED, text)
    text = _AUTH_HEADER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _QUERY_SECRET.sub(lambda m: m.group(1) + REDACTED, text)
    text = _CONTROL.sub("?", text.replace("\r", "\\r").replace("\n", "\\n"))
    return text if len(text) <= MAX_LINE else text[: MAX_LINE - 1] + "…"


class SafeFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        self._secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        # Exceptions are logged as their type only: tracebacks can quote request data.
        original = (record.exc_info, record.exc_text)
        if record.exc_info:
            record.exc_text = f"exception type: {record.exc_info[0].__name__ if record.exc_info[0] else 'unknown'}"
            record.exc_info = None
        try:
            return sanitize(super().format(record), self._secrets)
        finally:
            record.exc_info, record.exc_text = original


def setup_logging(level: str, log_dir: str | Path | None, secrets: Iterable[str] = ()) -> logging.Logger:
    """Configure the application logger. Files rotate at 1 MB and keep five generations."""
    logger = logging.getLogger("automod")
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = SafeFormatter(secrets)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir is not None:
        directory = Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(directory / "automod.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        )
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    # discord.py logs through its own logger. Route it through the same safe formatter at a quieter level.
    library = logging.getLogger("discord")
    library.setLevel(logging.WARNING)
    for handler in list(library.handlers):
        library.removeHandler(handler)
    for handler in handlers:
        library.addHandler(handler)
    return logger
