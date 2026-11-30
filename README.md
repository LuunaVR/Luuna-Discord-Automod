# Luuna Discord AutoMod

Art spammers and bots are annoying, and they make up the vast majority of the people we remove from my community. A "my commissions are open, DM me" post could sit unnoticed for hours before a moderator saw it. I made this auto detection to catch them the moment they post, delete the obvious ones, and put everything my mods need in one message so they can get rid of the account in a click.

It never bans or kicks anyone on its own, it runs on a Raspberry Pi, and it uses no external AI service.

![A commission ad is deleted at once, moderators get the evidence and a suggestion, and one review closes the case.](docs/assets/demo.gif)

*The bot's real message layouts, rendered with sample data. They are renders, not live screenshots, and every name and ID in them is made up.*

## Why

My server welcomes artists, so it attracts a steady stream of drive-by advertisers: new accounts that post one polite-looking ad for their commissions and never talk about anything else. Other bots catch most of the obvious spam, but these slip through, and they used to stay up until someone noticed and pinged a mod.

Now the ad is deleted right away, and the moderators get a single message with who it was, what they said, what the bot already did, and what it suggests. Making the call takes one click, so these accounts are gone in minutes instead of hours, and my mods spend their time on the community instead of cleaning up after spammers.

## What it does

- **Notices advertising as it happens.** New and edited messages are judged by explainable rules, not scores. Every report lists the exact phrases and factors that matched.
- **Treats newcomers more strictly than regulars.** A newcomer is someone with fewer than 5 known earlier messages, counted from a one-time history scan. Account age alone never triggers anything.
- **Deletes only what is clear.** A newcomer who plainly offers commissions as the seller has the message removed. Someone saying they *commissioned* something, showing their art, or posting only an image is reported but never deleted.
- **Alerts moderators with the evidence.** The review message pings the moderator role and shows who, when, what was said, what the bot already did, and a suggested action: KICK for an account at least 60 days old, otherwise BAN.
- **Can look again on demand.** After the rules change, a Rescan re-judges the last 24 hours and reports anything new to the moderators like any other case, without deleting, muting or banning anyone.
- **Lets a moderator decide in one step.** Ban, kick, mute, warn, no action or false positive, from a native Discord form. Bans and kicks also remove the person's messages.
- **Is careful by design.** Every action the bot takes is rate limited with persisted caps, a circuit breaker pauses automatic deletes during a flood, and a maintainer can press **Emergency Stop** from Discord.
- **Needs no web dashboard.** Server owners configure it in a private direct message. The maintainer has a console for editing rules and limits live and reading logs.

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/diagrams/overview-dark.png">
  <img alt="Overview: a member posts an ad in the public channels, Luuna Discord AutoMod running on a Raspberry Pi reads and deletes it, and sends a review request to the moderator channels where moderators decide." src="docs/assets/diagrams/overview-light.png">
</picture>

AutoMod reads each message in your public channels and deletes a clear seller offer from a newcomer. It then posts a review request in your moderation logs channel, where a moderator decides with one click: kick, ban, mute, warn or no action. The bot runs on one small machine such as a Raspberry Pi.

## See it

| | |
|---|---|
| ![The review request in the moderation logs channel](docs/assets/review-pending.png) | ![The review form](docs/assets/review-modal.png) |
| The review request in the moderation logs channel: who, when, what they said, what was done and what is suggested. | The review form: pick an action, and add a reason if it is not the recommended one. |
| ![The same message after review](docs/assets/review-resolved.png) | ![The Test screen](docs/assets/test-result.png) |
| After review, the same message shows who resolved it and what was done. | The Test screen shows exactly what would be detected and why, and can send a labelled test case to moderators. |
| ![Owner configuration](docs/assets/owner-configure.png) | ![Maintainer console](docs/assets/console-home.png) |
| Server owners configure everything in a private direct message, one setting at a time. | The maintainer console edits rules and limits live, and has an Emergency Stop. |

## Getting started

You need Python 3.11 or newer and a Discord bot application with the **Message Content** and **Server Members** intents enabled. Invite the bot with the Ban Members, Kick Members, Timeout Members, Manage Messages and View Audit Log permissions, plus View Channel, Send Messages and Read Message History in your moderation logs channel.

```
python -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m pytest -q
```

To run it, copy `deploy/config/env.example` to a private file, put the bot token in it, and start the bot:

```
AUTOMOD_ENV_FILE=path/to/private/env PYTHONPATH=src .venv/bin/python -m automod
```

A new server stays inactive until its owner sends `automod` to the bot in a direct message and picks a moderation logs channel and a moderator role. Monitoring starts on its own once the checks pass. To run it as a service on a Raspberry Pi with signed, automatic updates, see [Deployment](docs/deployment.md).

## Light on resources

There is no AI model, no web server and no separate database. Running on a Raspberry Pi with a server of about 900 members it uses a small fraction of the memory and almost no CPU, so even the smallest Pi has room to spare. The limits that matter when running many servers are Discord's own rate limits and the bot's built-in safety caps, not the hardware.

## Documentation

| Topic | File |
|---|---|
| How it works, with diagrams | [Architecture](docs/architecture.md) |
| Settings, defaults, owner administration and the maintainer console | [Configuration](docs/configuration.md) |
| Threat model, input safety, rate limits and credentials | [Security](docs/security.md) |
| Installing on a Raspberry Pi, updates, backups and rollback | [Deployment](docs/deployment.md) |
| Local development, tests and releases | [Development](docs/development.md) |
| GitHub workflows, git hooks and the publication gate | [Workflows](docs/workflows.md) |
| Reporting a vulnerability | [Security policy](SECURITY.md) |
| Recent changes | [Changelog](CHANGELOG.md) |
| Dependency licenses | [Third party notices](THIRD_PARTY_NOTICES.md) |

## Limits

- The rules are written for English.
- Discord does not let bots read a profile bio, so a review cannot show it. Moderators need to check it themselves.
- Detection is rule based. Expect false positives, which only ever lead to a review request, never a ban.
- A bot token shared with other bots shares their permissions, because permissions belong to the bot account. See [Architecture](docs/architecture.md).

## Contributing

This is a personal project and contributions are welcome in the form of issues and pull requests. Please run the test suite and `python tools/scan.py --tree` before opening a pull request. Do not include real tokens, Discord identifiers, addresses, or personal information in anything you submit.

## License

You're welcome to use, modify, and share this project. However, selling or commercially distributing it, including modified versions and derivative works, requires my prior written permission.

The intention is to encourage collaboration and community development, not to provide others with free work to repackage and sell.

This software is provided as is, without warranties or guarantees. You are responsible for how you use it.

See the [full license and legal terms](LICENSE.md) for details.

## AI Assisted Development

Claude Sonnet 5.5 and Opus 5.5 were the primary AI agents used to assist with implementation, debugging, testing, and documentation throughout this project.

AI was used as a development tool, with the project's direction, design decisions, and oversight remaining my own.

If you have an issue with the use of AI in development, simply don't use the project. Nobody is forcing you to, and I'm not interested in debating it.
