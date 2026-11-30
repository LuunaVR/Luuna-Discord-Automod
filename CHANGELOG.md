# Changelog

All notable changes are listed here. The project follows semantic versioning.

## Unreleased

The first public release. Nothing has been published yet.

### Added

- Rule based detection of unsolicited art commission advertising, with an explanation built from the exact rules and phrases that matched.
- Stricter handling of newcomers, meaning people with fewer than 5 known earlier messages from a one time history scan. Account age alone never triggers anything.
- Reporting of a first message that is only an image.
- Custom phrases and an Always Allow list that apply to the next message, with no restart.
- Moderator alerts with the evidence and a suggested action: KICK for an account at least 60 days old, otherwise BAN.
- Deletion of a message where a newcomer clearly offers commissions as the seller. Someone saying they commissioned something, showing their art, or posting only an image is reported but never deleted.
- Review in a native Discord form with a private Details view. Ban, kick, mute, warn, no action and false positive. Kicking or banning also removes that person's messages.
- Muting with Discord's own timeout, so there is no mute role to set up.
- The moderator who resolved a case is shown by the display name they chose, not by the nickname a server gave them.
- Short plain reasons for kicks, bans and timeouts in Discord's audit log, worded for what was detected and at most 14 words, with no case number, moderator ID or note, because other bots may pass the reason on to the person.
- Handling of manual bans and kicks, rejoins, restarts, reminders and uncertain Discord outcomes, with persistent cases, evidence and an operation journal.
- Owner configuration in a private direct message, with Back buttons and one message that is reused. Settings are picked from the server's own channels and roles.
- A Test screen that runs the real engine, can use a real user's account age and message count, and can send a labelled test case to moderators that takes no action on anyone.
- A maintainer console to edit rules and limits live, read and download logs, see an audit trail, and press an Emergency Stop that halts every action and survives restarts.
- Hard, persisted rate limits on every deletion, ban, kick, mute, direct message and post, with backoff and escalation.
- A per server circuit breaker, health checks and a one time history scan that resume after restarts.
- Signed releases, an automatic updater with health verification and rollback, systemd units, daily backups and retention.
- A secret and privacy scanner for commits, pushes and the whole history, git hooks, gitleaks, and GitHub Actions workflows with pinned actions.
- Documentation with diagrams, and pictures rendered from the bot's real message layouts.
- A Rescan button that re-judges the last 24 hours of messages with the current rules and reports anything new to the moderators like a live report. It never deletes, mutes or bans anyone, reports each person once and at most 20 per rescan, and does nothing during the Emergency Stop.
- An Art Showcase Channels setting. A newcomer's first message with an image there is reported for review when it talks about their own work or their display name is made of stylized letters. It is never deleted automatically, and it stays off, for new messages and for a Rescan's reports, until Showcase Reports is turned on. A Rescan still lists it.
- An Open Image link for each image in the private Details view, using Discord's own link, so moderators can look at an image during review. The link only works while the message is still in the server, because Discord removes the file when the message is deleted. The bot never downloads or copies images.
- Wider own-work wording such as "my older pieces" and "one of my earlier works", and a stylized display name shown as context on reports.

### Updated

- Documentation diagrams are pre-rendered light and dark images, kept with their Mermaid sources, instead of Mermaid blocks.
- Every documentation image is re-encoded without metadata.
- Code scanning uses GitHub's default CodeQL setup instead of a workflow.

### Removed

- Mermaid blocks in the README and the documents.
- The CodeQL job in the security workflow.
