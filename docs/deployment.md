# Deployment

This describes running AutoMod on a Raspberry Pi, or any Linux machine with systemd and Python 3.11 or newer. It runs as an ordinary user, never as root, and needs no packages beyond Python with `venv` support. It does not touch other services on the machine, and its service has CPU and memory limits so it shares the machine politely.

It is small. There is no AI model, web server or separate database, so a Raspberry Pi Zero 2 W with 512 MB of memory has room to spare. Keep only the current and previous versions of the virtual environments, which the updater does for you, because each one is a few tens of megabytes.

Everything lives in one folder, `~/luuna-discord-automod`:

| Folder | Holds |
|---|---|
| `releases/<version>` | The extracted source of each installed version. |
| `venvs/<version>` | A separate virtual environment per version. |
| `state/current` | A one line pointer to the active version. |
| `data` | The database, logs, backups, the health file, and queued notices. |
| `config` | The private environment file, the updater settings, and the trusted signing key. |
| `updater` | The updater script. It lives outside the releases so a bad release cannot break it. |

## Installing

On your own computer, build and sign a release (see [Development](development.md)), then copy the archive, its signature, and the public signing key to the machine and run the installer from the extracted archive:

```
tar -xzf luuna-discord-automod-1.2.3.tar.gz
sh luuna-discord-automod-1.2.3/deploy/install.sh archive.tar.gz archive.tar.gz.sig release_key.pub
```

It creates the folders, trusts the public key you gave it, verifies the archive, builds the virtual environment from the hash pinned lock file, runs the new version's startup check, and installs the systemd user units. It does not start anything.

Then create `config/env` from `deploy/config/env.example`, with mode `0600`, and put the bot token in it. Start the bot deliberately:

```
systemctl --user enable --now luuna-discord-automod.service
```

User services keep running after you log out when linger is enabled for the account. A new server remains inactive until its owner configures it with a direct message, see [Configuration](configuration.md).

## Automatic updates

A systemd timer runs the updater every five minutes. To turn it on, put a fine grained GitHub token in `config/github-token` with mode `0600`, and set the repository in `config/updater.json`. The token should be limited to this one repository with read only access to its contents. The updater cannot publish releases or change code.

```
systemctl --user enable --now luuna-discord-automod-update.timer
```

```mermaid
flowchart TD
    A["Newer stable release?"] -->|no| Z["Wait for the next pass"]
    A -->|yes| B["Download to a staging folder"]
    B --> C["Verify the signature<br/>and every file hash"]
    C --> D["Build a new virtual environment"]
    D --> E["Run the startup check<br/>on a copy of the database"]
    E --> F["Back up, then switch the<br/>version pointer atomically"]
    F --> G["Restart only the bot's service"]
    G --> H{"Reports healthy<br/>on the new version?"}
    H -->|yes| I["Keep it and tell the maintainer"]
    H -->|no| J["Switch back, confirm the old<br/>version runs, tell the maintainer"]
    C -->|fails| K["Discard it and never<br/>retry that release"]
    D -->|fails| K
    E -->|fails| K
```

For each pass, the updater:

1. Looks for a newer stable release. Drafts, prereleases, and tags that are not plain versions are ignored.
2. Downloads into a staging folder, after checking disk space.
3. Verifies the signature against the trusted public key. A key inside the release is never trusted.
4. Checks the archive for unsafe paths and links, verifies every file hash, and checks the version and Python requirement.
5. Builds a new virtual environment and installs the pinned dependencies.
6. Runs the new version's startup check against a copy of the database, with a dummy token. This proves the migrations work before the real database is touched.
7. Backs up the database, switches the version pointer in one atomic step, and restarts only its own service.
8. Waits for the application to report that it is running this version and is healthy.
9. If anything fails, switches back, restarts, and confirms the old version is running again.

The updater only allows one run at a time, cleans up after an interrupted run, and finishes or undoes an update that was cut short by a reboot. A release that failed is not tried again, and about three versions are kept. It never restarts other services, reboots the machine, or changes anything outside its own folder.

The maintainer is told by direct message about installs and failures when `AUTOMOD_MAINTAINER_ID` is set. Brief network problems are not reported, and an identical failure is reported once. If the bot cannot start, the messages wait in `data/notifications` until it does.

## Migrations

The database schema changes through numbered migrations that run in a transaction and are backed up first. They are additive by default, so the previous version keeps working on a newer database. That is what makes rollback safe without losing records. A migration that is not backward compatible is marked, and an older version then refuses to start with a clear error instead of guessing.

## Backups and recovery

The bot writes a consistent backup once a day into `data/backups` and keeps the newest 14. The updater makes another before every update, and the bot makes one at startup before it migrates an existing database. The files are private to the account. Resolved cases are deleted after the retention period, 365 days by default.

To restore, stop the service, replace `data/automod.db` with a backup (remove any `automod.db-wal` and `automod.db-shm` files next to it), and start the service again. A restored database from an older schema is migrated on the next start.

## Rolling back

An update that does not come up is rolled back automatically. To go back by hand:

```
echo 1.2.2 > ~/luuna-discord-automod/state/current
systemctl --user restart luuna-discord-automod.service
```

Use a version that is still in `releases`. If a newer release should not be retried, it is listed under `failed` in `state/updater.json`.

## Troubleshooting

| Symptom | What to check |
|---|---|
| The service stops at once | `journalctl --user -u luuna-discord-automod`. Exit 2 means the configuration is invalid, 3 the database is unusable, 4 Discord rejected the token, 5 a privileged intent is not enabled. |
| The bot is online but does nothing in a server | Send `automod` to it in a direct message and read the panel. A server stays inactive until its checks pass. Use Recheck after fixing what it lists. |
| Automatic actions stopped | The circuit breaker may have tripped, or a critical check failed. The owner gets a message. Fix the cause and use Recheck. |
| Review buttons say the control is not valid | The case or message no longer matches. Check that the review message was not deleted or reposted. |
| An update did not install | `state/updater.json` shows the last failure and the failed versions. Run the updater by hand with `python3 updater/automod_updater.py config/updater.json`. |
| Nothing is logged | Logs are in `data/logs/automod.log` and rotate at about 1 MB. `AUTOMOD_LOG_LEVEL=DEBUG` adds detail. |

The application writes `data/health.json` at startup and every five minutes. The updater reads it to confirm a new version is running, and you can read it to see the running version.

## Removing

```
systemctl --user disable --now luuna-discord-automod.service luuna-discord-automod-update.timer
rm ~/.config/systemd/user/luuna-discord-automod*
systemctl --user daemon-reload
rm -r ~/luuna-discord-automod
```

Keep a copy of `data/backups` first if you want to keep the moderation history.
