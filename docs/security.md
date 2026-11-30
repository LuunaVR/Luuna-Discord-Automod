# Security

Everything that comes from Discord is untrusted: message text, names, filenames, reasons, and interaction ids. This page explains how that is handled, and what protects the repository and the deployment. To report a vulnerability, see the [security policy](../SECURITY.md).

## Untrusted content

- **Three forms of a message.** The raw text is stored as evidence and never changed. A normalized copy, with stylized Unicode folded, invisible and directional characters removed, and common lookalikes mapped, is used only for detection. A third, escaped copy is the only thing ever displayed.
- **Escaping.** Markdown, headings, subtext, code fences, lists, links, and mention syntax are neutralized before anything is quoted, and every line is quoted separately. Link schemes are broken so links are not clickable, and nothing is ever fetched from a URL in a message.
- **Separate components.** Untrusted text always sits alone in its own Text Display, apart from trusted moderation fields, so it cannot imitate a status or a heading.
- **Mentions.** Mentions are disabled by default. Only the one moderator role ping in the review message and reminders is allowed. Evidence can never ping anyone.
- **Names and reasons.** Usernames, server names, filenames, and moderator reasons get the same treatment, and long values are truncated with an ellipsis.

## Injection and abuse

- Every database query uses bound parameters. No SQL is built from input, and nothing is passed to `eval`, `exec`, or a shell.
- Component and modal ids are parsed with strict patterns against a fixed list of actions. Case ids are checked against the database, in the same server, and against the message the click came from.
- Detection patterns are bounded and the input is length capped, and the test suite includes pathological inputs and fuzzing for both the sanitizer and the engine.
- Logs replace control characters, redact anything shaped like a token or authorization header, record exceptions by type only, and rotate so they cannot fill the disk.
- Attachments are never downloaded, opened or copied by the bot. It keeps the filename, size and type, and Discord's own link to an image when the link has the exact expected shape: https, Discord's file host, and nothing that could break out of a Markdown link. A moderator opens the link in their own browser from the private Details view, so the image never reaches the machine the bot runs on or the logs channel. The links are signed and expire within about a day, and Discord removes the file as soon as its message is deleted, so a link only works while the message is still in the server. That includes when the case ends in a kick or ban, which removes the person's messages, and when a message is deleted automatically. The Details view says so: before a case is resolved it tells the moderator to look at the image first, and afterwards that the image is no longer available. A test fails the build if any code fetches, saves or reads an attachment.
- The reason the bot gives Discord for a kick, ban or timeout is a short plain sentence of at most 14 words that fits what was detected, such as "Advertising art commissions here without permission" or "Unsolicited self-promotion of your own artwork", with "Unsolicited advertising" for anything else. It never contains a case number, a moderator ID or the moderator's note, because the audit log shows it and other bots, such as a moderation bot that tells people why they were removed, may pass it on to the person. The moderator's own note stays in the case.

## Authority and concurrency

- The review modal checks the moderator's own permissions and role hierarchy when it opens and again when it is submitted. Actions the person could not perform themselves are not offered.
- The owner, protected members, and people with moderation permissions cannot be moderated through a case.
- A resolution is claimed with a single compare and set, so simultaneous submissions and external actions cannot both win. Discord side effects are journaled first, and an uncertain outcome is reconciled with Discord before anything is retried.
- Only restrictions this system applied are ever removed. A mute that was already there is left alone.
- The circuit breaker pauses automatic action when many users are flagged in a short time, and it stays paused until the owner rechecks.

## Action limits

Everything that acts on Discord is rate limited by one guard that nothing can bypass. Each deletion, ban, kick, mute or unmute, direct message, and posted or edited message first reserves a slot, and the slots are counted in the database before the action happens.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/diagrams/safety-guard-dark.png">
  <img alt="Every bot action passes through the Safety Guard, which checks the Emergency Stop, the action limits and Discord pushback before anything reaches Discord, and refuses the action if any check blocks it." src="assets/diagrams/safety-guard-light.png">
</picture>

- **Hard caps, never queued.** When a limit is reached the action is refused and reported as a clean failure. It is not delayed, so a burst can never be released later. A tripped limit shows moderators a plain message with when to try again.
- **They survive restarts.** The counts live in the database, so a crash loop cannot reset them. Concurrent callers cannot exceed a cap, because checking and recording happen in one transaction.
- **Attempts count.** A slot is used even if Discord refuses the action, so errors cannot cause a flood of retries.
- **Three scopes.** Each action has an allowance per server and across all servers together. Direct messages are also limited per person, so nobody is messaged repeatedly.
- **Moderators are told before anyone else.** If the ban or kick limit is reached, the review does not offer that action and a submitted one is rejected before the person is notified or the case is claimed. Nobody is told about a ban that cannot happen.
- **Discord pushing back.** After a rate limit response, that kind of action pauses for 30 seconds, doubling on repeats up to 15 minutes. Five permission errors within five minutes pause it for 10 minutes.
- **Repeated refusals escalate.** Three refusals of the same kind within ten minutes notify the maintainer. For deletion and muting they also pause automatic action for that server until its owner uses Recheck. Moderators are still alerted.
- **Cleanups resume.** Removing a kicked or banned person's messages stops at the deletion limit without causing any refusals, then continues where it left off until it is finished.
- **Unknown means no.** An action that has no limit written for it is refused, and a lookup that is refused counts as unknown, which never leads to acting.
- **Fast clicking is ignored.** One person clicking far faster than a person can produces no work and no output.

| Action | Per server | All servers | Per person |
|---|---|---|---|
| Message deletion | 30 per minute, 200 per hour | 60 per minute, 400 per hour | none |
| Ban | 3 per 10 minutes, 10 per day | 5 per 10 minutes, 15 per day | none |
| Kick | 3 per 10 minutes, 10 per day | 5 per 10 minutes, 15 per day | none |
| Mute or unmute | 10 per minute, 60 per hour | 20 per minute, 120 per hour | none |
| Direct message | 6 per minute, 30 per hour | 10 per minute, 50 per hour | 2 per hour |
| Posted or edited message | 15 per minute, 120 per hour | 30 per minute, 240 per hour | none |
| Owner notice | 3 per hour | 6 per hour | none |
| Member and ban lookups | 90 per minute | 120 per minute | none |
| Message history reads for a rescan | 120 per minute | 200 per minute | none |
| Review submissions | 30 per minute | none | 10 per minute |
| Direct message replies | none | 30 per 10 minutes | 6 per 10 minutes |
| Button and form clicks | none | 300 per minute | 20 per minute |

The limits are deliberately low. A real incident needs a person to look at it, not a bot working faster. They are set in `src/automod/ratelimit.py`. A test fails the build if code calls Discord around the guard.

## The maintainer console

The console is for one person, set in the environment, and every click is checked against that setting again. A server owner gets nothing from it. Changes are bounded: limits cannot be raised more than four times their default, phrases are plain text and never patterns, and nothing in it touches credentials or the host. Every change is written to an audit trail with who made it. Log lines are redacted and cleaned when they are written, and are escaped again when shown.

It has one fast control, the Emergency Stop. It is saved in the database and checked by the same guard that limits every action, so nothing that acts on Discord can get around it, and a stop is never counted as a refusal, so it cannot escalate.

Because it controls rules and safety limits, treat the maintainer ID like a key. If the wrong person is set there, they can lower or switch off protections.

## Credentials

- The bot token comes from the environment or a private file, and is never stored in the database, logged, or shown in Discord. Health checks report whether something is configured, never its value.
- The updater uses a read only, repository restricted GitHub token kept in a private file on the host. It has no write access and cannot publish releases.
- Releases are signed with an SSH key that stays on the maintainer's computer. The host trusts only the matching public key, which was installed separately and is bound to this project's signing namespace. A key shipped inside a release is never trusted.
- Tokens are never forwarded to another host when a download is redirected.

## What is stored

Moderation cases hold the original message, detection factors, matched phrases, account and join times, attachment names, sizes, types and Discord's links, actions taken, the moderator and their reason, and notification results. Message counts hold only user ids and totals. The history scan keeps only author ids. Message text arrives from Discord as part of each response but is never stored or examined by the scan. Resolved cases are deleted after the retention period. The data directory is private to the account that runs the bot, backups are created with mode 0600, and nothing from a production database belongs in Git, a release, or a test.

## Keeping secrets and personal data out of the repository

Nothing private belongs in Git, and the project checks that at every step instead of trusting anyone to remember.

The same checks run on your own computer before a commit and a push, and again on GitHub. The steps are shown in [Workflows](workflows.md).

- **The project scanner** (`tools/scan.py`) looks for bot tokens, GitHub tokens, private keys, webhook and invite links, credential assignments, email addresses, IPv4 and IPv6 addresses, MAC addresses, absolute paths on Windows, macOS and Linux, network share paths, and Discord identifiers. It prints only the file, the line and the rule, never the value.
- **Private values stay private.** Every value in the untracked `.local/env` file, every rule in the untracked `.local/privacy-rules.txt`, and the account name and host name of the machine running the scan are forbidden everywhere. The project's own public names are removed from a line before the machine words are looked for.
- **Files that must never be published** are rejected by name: environment files, keys, certificates, databases, logs, archives, release signatures and SSH files.
- **Images are read too.** Documentation images are checked as bytes for embedded paths and names, and the renderer writes none.
- **The whole history is scanned, not only what a commit adds.** `python tools/scan.py --history` reads every file ever stored on every ref, including objects nothing points to any more, plus every path, commit message and author. Before a push the same scan runs on everything the pushed commit reaches.
- **Gitleaks repeats it in CI** with its maintained rules plus this project's own bot token and private key rules, on the files and on the history, from a download whose checksum is pinned.
- **Workflows pin every external action to a full commit SHA, use read only permissions, and use no secrets.** A test fails if that changes. See [Workflows](workflows.md).
- **Dependencies are installed only from lock files with hashes** and are audited weekly.
- **The commit author is GitHub's private address**, and a commit made with any other address is stopped.

## Known limits

- Discord does not let bots read a person's profile bio, so a review cannot show it. Moderators need to check it themselves.
- Other bots that share the token also receive the `automod` direct message. They should ignore it, but that depends on their own code.
- Detection is rule based and written for English. Phrase lists need tuning against real traffic, and false positives are expected. They only ever lead to a review request, never to a ban.
- Images are judged only as a first message with no real text. An image later in someone's history, or with a longer caption, is not reported.
- Live behavior in Discord is verified by hand, not by the automated tests. See [Development](development.md) for what has been checked.
