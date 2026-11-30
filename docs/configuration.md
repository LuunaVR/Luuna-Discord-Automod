# Configuration

## Owner administration

All administration happens in a direct message with the bot. There are no slash commands, prefix commands, or in server controls.

1. The owner of a server sends the single word `automod`. Capitalization and surrounding spaces do not matter, anything else is ignored.
2. Only the actual owner gets a response. Administrator permission is not enough. Anyone else is ignored without any reply.
3. An owner of one server goes straight to that server's panel. An owner of several picks from a menu, with pages when there are more than 25.
4. The panel shows status, permissions, configuration, database, and case counts, with four buttons: Recheck, Configure, Test, and Rescan.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/diagrams/menus-dark.png">
  <img alt="Menus in the direct message with the bot: a server owner sees the Server Panel with Recheck, Configure, Test and Rescan, and the maintainer sees the Console with Status, Rules, Limits, Logs, Changes and Emergency Stop." src="assets/diagrams/menus-light.png">
</picture>

A session is tied to one owner and one server and lives in a single message. Everything happens in that message, with Back buttons, so there is no need to send `automod` again for each task. Sending `automod` again edits the same message back to the start. A session ends after about thirty minutes of inactivity. Ownership is checked again on every click and every submitted form, so a transfer of ownership takes effect immediately. Review buttons in the moderation logs channel are separate and do not expire.

There is no Enable or Disable control and no Switch Server button. A new server stays inactive until its configuration is complete and its checks pass. After that, monitoring starts by itself.

### Recheck

Runs every health check again. If the circuit breaker is open, it closes only when no critical check fails. This is the only way to resume after the breaker trips.

### Test

Opens a form for a sample message, the account age in days, the days since joining, and the number of previous messages. It runs the real detection engine and shows what would be detected, the factors, the automatic action, and the suggested action. It never deletes, mutes, warns, pings, creates a case, or changes any statistics.

The form also takes an optional **User ID**, such as someone you already banned. The account age comes from the id itself, which works even for people who left or were banned, and the message count comes from the history scan, so the three number fields are ignored. If that result would be flagged, a **Send to Moderators** button posts a real review for it in the moderation logs channel, pinging the moderator role, so you can see exactly what moderators see. The person must not be in the server, which guarantees a test can never touch a member. The case is labelled as a test, nothing is deleted, nothing is sent to anyone, and resolving it takes no action. The suggested action follows the real account age, so an old account gets KICK and a new one BAN.

### Rescan

Reads the last 24 hours of messages again and judges each one with the current rules, as it would have been judged when it was sent, and reports what would be reported now that is not already reported. Use it after a change to the rules or the settings, or to catch a post that slipped through. Each new candidate becomes a case and is posted to the moderators for review exactly like a live report, with the explanation, the evidence and the same actions. A rescan never deletes, mutes or bans anyone and never messages the person, whatever the automatic action setting is. It reports each person once, for their most recent matching message, oldest first, and at most 20 per rescan, and the screen says when it stopped there so it can be run again. It reports nothing while the Emergency Stop is on or monitoring is not active, and it does not count toward the circuit breaker. The screen lists up to six candidates with who posted, where, a link, the reason, the suggested action and whether it was reported, and says how many more there are. Messages that already belong to a case and people who already have an open case are counted but not reported again. Nothing it reads is stored except the cases it reports. A candidate for a rule that live reports are off for, such as the showcase signal while Showcase Reports is off, is listed as not reported. It reads at most 500 messages per channel under its own history limit, so it cannot starve the lookups moderators need, skips a channel the bot is not allowed to read, and waits a minute between runs. If a limit stops it early the screen says so and shows what it found. When a rescan finds less than expected, the screen also shows how many messages it skipped (staff, bots and exempt channels, and people whose history is not known yet) and warns when no Art Showcase Channel is set. Each rescan writes one summary line to the log, plus a line for each image post by a newcomer that did not match, with IDs and yes or no flags only and never the message text or a name.

### Configure

Each setting is listed with its current value and a Change button. Discord does not fill channel and role pickers in direct messages, so Change opens a normal menu of the server's channels or roles, 25 at a time with Previous and Next. Trusted Users are entered by user ID or mention in a form. The channel menus list every text and forum channel the bot can see, grouped by category in the order the server shows them, with forums marked. Posts inside a forum count as that forum. The menus for Art Showcase Channels and Promotional Channels first list only channels whose name or category looks right, such as art, pics, pictures, fan art and gallery, or promo and commissions, and their last option, Show All Channels, opens the full list a page at a time. Likely Only goes back. Choices made on either list are kept, including channels that are not listed at the moment. A server with no channel that looks right goes straight to the full list. Then Save. Optional settings can stay empty. Everything is validated before it is saved, and the selected channels and roles must belong to the same server. Two forms cover the numeric settings and the notification wording. Credentials and infrastructure secrets can never be set from Discord.

## Maintainer console

The person who runs the bot can change the rules and limits and read the logs from Discord, without a restart and without touching the machine. The maintainer is set by `AUTOMOD_MAINTAINER_ID` in the environment, so it cannot be changed from Discord, and it is a different role from a server owner. Server owners never see the console.

Send `automod` to the bot in a direct message. The maintainer gets the console instead of the owner panel. Unlike the owner panel, a console session stays open between clicks until it has been idle for about thirty minutes, then its controls are removed. Every click is checked against the maintainer ID again.

| Screen | What it does |
|---|---|
| Status | Version, uptime, servers, open circuit breakers, actions paused by limits, last backup, sizes, queued notices, and what the updater last did. |
| Rules | Add your own phrases to each detection category, or an Always Allow list that stops a false positive. They are added to the built in rules and apply to the very next message. |
| Limits | Change how many of each action are allowed in a window, and the circuit breaker thresholds. Applies immediately. |
| Logs | Recent log lines, newest first, with a filter for warnings and errors, paging, and a download of the log file. |
| Changes | A record of every setting changed through Discord, by owners and by the maintainer. |
| Servers | The usual owner panel for any server the maintainer owns. |

The home screen also has an **Emergency Stop** button. One click stops everything: nothing is judged, deleted, muted, banned, kicked, posted, or sent, and review buttons that would act are refused. The stop is saved, so a restart does not clear it. Reading the server, counting messages, and this console keep working, and the button becomes **Resume**. Both are recorded in the audit trail.

Phrases are plain words, at most 8 words and 60 characters, up to 100 per category. They are matched as whole words, ignoring case and styled letters, and are never treated as patterns. A bad line rejects the whole edit and tells you which line. Limits can be lowered freely and raised up to four times their default. A value of 0 switches that action off completely, which is the kill switch for it. The circuit breaker can be set from 1 to 100 flagged people per window. Nothing here can read or change the bot token, other credentials, or anything on the host.

## Settings and defaults

| Setting | Default | Notes |
|---|---|---|
| Moderation Logs Channel | none | Required. Where review requests and reminders are posted. |
| Moderator Role | none | Required. Pinged on new cases and allowed to review. |
| Exempt Roles | none | Their members are never judged and never moderated through a case. |
| Exempt Channels | none | Messages there are not judged. Threads inherit from their parent channel. |
| Promotional Channels | none | Places where commission advertising is allowed. |
| Art Showcase Channels | none | Where people post their own art. A newcomer's first message there is reported for review if it includes an image and talks about their own work, such as "one of my older pieces", or if their display name is made of stylized letters and decorations. It is never deleted automatically. A Rescan always shows what it would find, and new posts are only reported as they happen once Showcase Reports is on. |
| Showcase Reports | off | Turns the showcase signal on for new messages. While it is off, a Rescan lists showcase candidates but does not report them, so you can try the signal on the last 24 hours before it reaches the moderators. Turn it on and a Rescan reports them too. |
| Trusted Users | none | Never judged. |
| Established member messages | 5 | Fewer known earlier messages than this makes someone a newcomer. |
| Kick suggestion account age | 60 days | Newcomers with older accounts are suggested KICK, others BAN. |
| Recently created account | 30 days | Recorded as context. Never decides anything by itself. |
| Recently joined | 48 hours | Recorded as context. Never decides anything by itself. |
| Monitor edits | on | Edited messages are judged like new ones. |
| Monitor established members | on | Established members are still checked for clear, strong advertisements. |
| Automatic Action | delete | What happens at once to a message where a newcomer clearly offers commissions as the seller: none, delete, or delete and mute. Moderators are alerted either way. Someone saying they commissioned something, showing art, or posting only an image is never deleted. |
| Reminders | 1 hour and 24 hours | After detection, once each, never for resolved cases. |

The staff and protected rules always apply. The server owner, bots, this bot, people with moderation permissions, the moderator role, exempt roles, and trusted users are never judged.

### Muting

A mute is Discord's own timeout, so there is no role to create and no channel permissions to set. The person cannot send messages, react, or speak anywhere for up to 28 days, which is the most Discord allows, or until a moderator resolves the case. The bot needs the Timeout Members permission, and Discord does not let anyone time out the owner, an administrator, or a member whose highest role is above the bot's. If a person is already timed out, the bot leaves that alone and never lifts it. A timeout that this bot applied is lifted when the case is closed as a warning, a false positive, or no action, and it is applied again if the person leaves and rejoins while the case is open.

### Bot permissions

Manage Messages, Timeout Members, Ban Members, and Kick Members. View Audit Log lets it name the moderator after a manual ban or kick, and without it those cases are recorded as resolved externally. In the logs channel it needs View Channel, Send Messages, and Read Message History. Administrator is not required. The Message Content and Server Members intents must be enabled for the application.

### Notifications

People can be told about outcomes by direct message. Closed direct messages never block moderation, and the delivery result is recorded. The wording is short on purpose and can be changed in Configure, under Notifications. Leave a notice empty to send nothing.

| Notice | Sent by default | Default text |
|---|---|---|
| Ban | yes | You are being banned from the server for advertising. |
| Kick | yes | You are being removed from the server for advertising. |
| Warning | yes | Warning from the server: advertising is not allowed here. |
| Mute | yes | You have been muted in the server. |
| Flagged by mistake | yes | Your message was flagged by mistake. Sorry about that. |
| Under review | no | Your message in the server is being reviewed by moderators. |

The ban and kick notices are sent before the action, so they describe what is about to happen. The mistaken flag notice is only sent if the detection actually affected the person, meaning a message was deleted or a mute applied. Internal moderator reasons are never sent.

## Application settings

Read from the environment, or from a private file named by `AUTOMOD_ENV_FILE`. The real environment wins over the file.

| Variable | Default | Purpose |
|---|---|---|
| `AUTOMOD_DISCORD_TOKEN` | required | The bot token. Never logged, stored in the database, or shown in Discord. |
| `AUTOMOD_DATA_DIR` | `data` | Database, logs, backups, and the health file. A relative path stays relative. |
| `AUTOMOD_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `AUTOMOD_MAINTAINER_ID` | none | The maintainer, as a Discord user id. Receives update notices and is the only person who can use the maintainer console. Without it there is no console. |
| `AUTOMOD_RETENTION_DAYS` | `365` | Resolved cases and their evidence are deleted after this long. Open cases are never deleted. |
| `AUTOMOD_BACKUP_KEEP` | `14` | How many daily backups to keep. |

A placeholder file is in `deploy/config/env.example`.
