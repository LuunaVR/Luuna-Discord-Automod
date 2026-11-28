"""Command line entry point: ``python -m automod``."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

import discord

from . import __version__, db, maintenance
from .admin import probe_database
from .bot import AutoModClient, database_path
from .config import ConfigError, load_settings, read_env_file
from .logs import setup_logging


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print(__version__)
        return 0

    env = dict(os.environ)
    env_file = env.get("AUTOMOD_ENV_FILE")
    if env_file:
        env = {**read_env_file(env_file), **env}  # real environment variables win over the file
    try:
        settings = load_settings(env)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(settings.data_dir, 0o700)
    except OSError:
        pass
    logger = setup_logging(settings.log_level, settings.data_dir / "logs", secrets=[settings.token])

    conn = db.connect(database_path(settings))
    try:
        if 0 < db.current_version(conn) < db.LATEST_VERSION:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            maintenance.create_backup(conn, settings.data_dir / "backups", label="premigrate")
            logger.info("backed up the database before migrating (%s)", stamp)
        version = db.migrate(conn)
        usable, current = probe_database(conn)
    except db.MigrationError as exc:
        logger.error("database migration failed: %s", exc)
        return 3
    if not (usable and current):
        logger.error("database is not usable")
        return 3
    if "--check" in args:
        print(f"ok version={__version__} schema={version}")
        return 0

    logger.info("starting version %s with schema %d", __version__, version)
    client = AutoModClient(settings, conn)
    try:
        asyncio.run(client.start(settings.token))
    except discord.LoginFailure:
        logger.error("Discord rejected the configured token")
        return 4
    except discord.PrivilegedIntentsRequired:
        logger.error("Message Content and Server Members intents must be enabled for this application")
        return 5
    except KeyboardInterrupt:
        logger.info("stopping")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
