# Architecture

AutoMod is a single Python process built on discord.py, with SQLite for storage. It has no web interface, no external AI, and no network access beyond Discord.

```mermaid
flowchart TB
    subgraph Discord
        GW["Gateway events<br/>messages, members, interactions"]
        API["REST API"]
    end
    subgraph Bot["AutoMod process"]
        EV["bot.py and events.py<br/>read what happens"] --> WF["workflow.py<br/>cases and actions"]
        WF --> DET["detection.py<br/>rule engine"]
        WF --> DB[("SQLite<br/>cases, counts, limits")]
        WF --> GG["guard.py<br/>the only route to Discord"]
        GG --> RL["ratelimit.py<br/>persisted caps"]
        RL --> DB
        GG --> DG["discord_gateway.py"]
        AD["admin.py and console.py<br/>menus in direct messages"] --> WF
    end
    GW --> EV
    DG --> API
```

## Layout

| Module | Responsibility |
|---|---|
| `text.py` | Keeps three separate forms of every message: raw evidence, normalized text for detection, and escaped text for display. |
| `detection.py` | The rule engine. Conditions over kinds of evidence, never word scores. Produces factors, phrases, and an explanation from templates. |
| `activity.py`, `scanner.py` | Counts how many messages each person has posted, from a one time history scan plus live counting. Only author ids are stored. |
| `cases.py`, `models.py`, `snowflake.py` | Case storage, evidence, restriction ownership, the operation journal, reminders, and reading creation times from Discord ids. |
| `workflow.py` | Turns detections into cases and actions, handles reviews, external moderation, rejoins, reminders, test cases and recovery. |
| `authority.py`, `exemptions.py` | Who may review, and who is never judged. |
| `breaker.py`, `health.py` | Per server circuit breaker and the permission and configuration checks. |
| `admin.py`, `admin_ui.py`, `modals.py` | Owner administration in direct messages: the panel, the settings pickers, the Test screen and the forms. |
| `console.py`, `console_ui.py` | The maintainer console: live rules and limits, logs, the audit trail and the Emergency Stop. |
| `ui.py`, `ids.py` | The review and details layouts, and the strict parsing of every component id. |
| `ratelimit.py`, `guard.py` | Hard, persisted limits on every action, and the single guarded route to Discord. See [Security](security.md). |
| `discord_gateway.py`, `events.py`, `bot.py` | The only places that talk to Discord. |
| `db.py`, `maintenance.py`, `logs.py`, `notices.py` | Migrations, backups and retention, safe logging, and maintainer notices. |

The moderation logic only talks to Discord through the protocols in `ports.py`. Tests use a scripted fake that can simulate failures and uncertain outcomes, so every path is exercised without a server.

## Sharing a bot token

The bot token can be shared with other bots on the same servers. Discord delivers interactions and events to every connection, so AutoMod is careful to touch only what is its own.

- Every component id starts with `luuna-automod:v1:`. Anything else is ignored and never answered.
- A namespaced id is only a claim. A click must also match a case in the same server, and the message it came from must be that case's review message.
- It never registers or syncs application commands, because that would overwrite the commands of other bots. A test fails the build if that code appears.
- It never sets a presence, and it never reacts to messages written by bots, including its own.
- Permissions belong to the bot account, so anything granted to the bot applies to every program that uses the same token.

## From message to resolution

```mermaid
sequenceDiagram
    participant U as Newcomer
    participant B as AutoMod
    participant L as Logs channel
    participant M as Moderator
    U->>B: posts "my commissions are open"
    B->>B: judge the message and save a case
    B-->>U: message deleted (clear seller offers only)
    B->>L: review message, pings the moderators
    M->>L: presses Review and picks an action
    L->>B: form submitted
    B->>B: check both permissions and claim the case
    B-->>U: short notice (optional)
    B->>U: kick or ban, and remove their messages
    B->>L: message updated as resolved
```

1. A message arrives. A cheap check using the strictest assumptions skips ordinary chat before any lookups happen.
2. Exemptions are applied: bots, the owner, staff, trusted users, protected roles, and exempt or promotional channels.
3. The engine decides. A newcomer is anyone with fewer than 25 known earlier messages. For a newcomer, any advertising or commission talk, or presenting their own art with a pointer to a profile or link, is reported. So is a first message that is only an image. Established members are only reported for a clear, strong advertisement. If history is not known yet, nobody is treated as new.
4. The case is stored first. If it cannot be stored, nothing destructive happens.
5. A review request is posted and the moderator role is pinged. If a newcomer is clearly offering commissions as the seller, such as saying their commissions are open, the message is also deleted, after permissions are verified just beforehand. Muting is not automatic unless the server chooses delete and mute. Someone saying they commissioned something, showing their art, or posting only an image is never deleted, only reported. Each step is journaled and recorded as succeeded, failed, or uncertain.
6. Reminders follow at one hour and twenty four hours, once each, and never for a resolved case.
7. A moderator chooses an action in a form. Their authority and the bot's own ability to perform the action are checked on open and again on submit, and actions the bot cannot do are not offered. One submission wins, using a compare and set. Anything uncertain is reconciled against Discord before it is retried.
8. A kick or ban also removes the person's messages: the flagged message and every message the bot saw them post while the case was open, plus Discord's own seven day removal for a ban. A failure to delete a message is recorded and never blocks the kick or ban.

The suggested action for a newcomer is KICK if the Discord account is at least 60 days old, otherwise BAN. Established members are only ever suggested a warning.

## Case states

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: detection
    pending --> resolving: a moderator submits
    resolving --> resolved: Discord confirms
    resolving --> pending: clean failure
    pending --> resolved: handled outside the bot
    resolved --> [*]
    note right of resolving
        An uncertain outcome stays here
        and is reconciled with Discord
    end note
```

A person has at most one open case per server, and further evidence is attached to it. The same message never creates two cases, even if Discord delivers an event twice.

## Muting

A mute is Discord's own timeout, so there is no role to create and no channel permissions to maintain. The bot records only that it applied one, so it lifts only its own and never a timeout that someone else applied.

## Test cases

The Test screen can run a real person's account age and message count through the engine. If the result would be flagged, it can post a real review for it, labelled as a test, for someone who is not in the server, such as a banned user. Resolving a test case takes no action and sends nothing to anyone. See [Configuration](configuration.md).

## Data

SQLite in WAL mode, with explicit transactions and bound parameters only. Migrations are additive by default, so an older version can keep running on a newer database. That is what makes rollback safe. A migration that is not backward compatible says so, and older code then refuses to start instead of guessing. See [Deployment](deployment.md) for backups and retention.

## Failure behavior

A failure in one server does not affect another. A failed check pauses destructive action for that server only. A tripped circuit breaker stays tripped across restarts and only a deliberate Recheck by the owner closes it. The maintainer's Emergency Stop is stored in the database, so a restart cannot quietly clear it. Unexpected errors are logged by type only, and never shown in Discord.
