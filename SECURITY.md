# Security policy

## Reporting a vulnerability

Please report security problems **privately** with GitHub's "Report a vulnerability" button on this repository's
Security tab. Do not open a public issue for a security problem, and do not include real bot tokens, server or user
IDs, or other personal data in a report.

This is a personal project. There is no guaranteed response time and no bug bounty. Reports that explain how to
reproduce the problem on a test server are the most useful.

## Supported versions

Only the latest release receives fixes.

## What the project does about security

- **No secrets in the repository.** The bot token lives only in a private file or the environment on the machine that
  runs the bot. It is never stored in the database, logged, or shown in Discord.
- **A publication gate on every commit and push.** The project's own scanner (`tools/scan.py`) checks every staged
  file, every pushed commit and the full history for tokens, keys, personal addresses, local paths, machine names,
  network addresses and real Discord identifiers. Gitleaks repeats the check in CI. See
  [docs/workflows.md](docs/workflows.md).
- **The bot never bans or kicks on its own.** Those actions only happen after a moderator confirms them in a review,
  and every action the bot takes on Discord is rate limited by one guard that nothing can bypass.
- **Signed releases.** Updates are verified against a signature before they are installed, and a release that fails
  its health check is rolled back automatically.
- **Pinned dependencies.** Python packages are installed only from hash-pinned lock files and are audited weekly.
  GitHub Actions are pinned to exact commits, and every workflow has read-only permissions and uses no secrets.

See [docs/security.md](docs/security.md) for the threat model and [docs/deployment.md](docs/deployment.md) for how the
updater verifies a release.
