# Changelog

All notable changes are listed here. The project follows semantic versioning.

## Unreleased

The first public release. Nothing has been published yet.

### Added

- Rule based detection of unsolicited art commission advertising, with an explanation built from the exact rules and phrases that matched.
- Stricter handling of newcomers, meaning people with fewer than 25 known earlier messages from a one time history scan. Account age alone never triggers anything.
- Reporting of a first message that is only an image.
- Custom phrases and an Always Allow list that apply to the next message, with no restart.
- Moderator alerts with the evidence and a suggested action: KICK for an account at least 60 days old, otherwise BAN.
- Deletion of a message where a newcomer clearly offers commissions as the seller. Someone saying they commissioned something, showing their art, or posting only an image is reported but never deleted.
- Review in a native Discord form with a private Details view. Ban, kick, mute, warn, no action and false positive. Kicking or banning also removes that person's messages.
- Muting with Discord's own timeout, so there is no mute role to set up.
- Handling of manual bans and kicks, rejoins, restarts, reminders and uncertain Discord outcomes, with persistent cases, evidence and an operation journal.
- Owner configuration in a private direct message, with Back buttons and one message that is reused. Settings are picked from the server's own channels and roles.
- A Test screen that runs the real engine, can use a real user's account age and message count, and can send a labelled test case to moderators that takes no action on anyone.
- A maintainer console to edit rules and limits live, read and download logs, see an audit trail, and press an Emergency Stop that halts every action and survives restarts.
- Hard, persisted rate limits on every deletion, ban, kick, mute, direct message and post, with backoff and escalation.
- A per server circuit breaker, health checks and a one time history scan that resume after restarts.
- Signed releases, an automatic updater with health verification and rollback, systemd units, daily backups and retention.
- A secret and privacy scanner for commits, pushes and the whole history, git hooks, gitleaks, and GitHub Actions workflows with pinned actions.
- Documentation with diagrams, and pictures rendered from the bot's real message layouts.

### Updated

- Documentation diagrams are pre-rendered light and dark images, kept with their Mermaid sources, instead of Mermaid blocks.
- Every documentation image is re-encoded without metadata.

### Removed

- Mermaid blocks in the README and the documents.
