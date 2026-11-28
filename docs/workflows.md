# Workflows, Hooks and Releases

This page covers the GitHub workflows, the local git hooks, the commit message rule, the publication gate and how a release is made.

## GitHub workflows

The workflows are in `.github/workflows`. Every external action is pinned to a full commit SHA and every workflow has read-only permissions and no secrets. A test fails the build if that changes.

```mermaid
flowchart LR
    E["Push to main or<br/>pull request"] --> T["Tests<br/>Python 3.11 to 3.13"]
    E --> S["Secret and privacy checks<br/>scanner on files and history,<br/>gitleaks, dependency audit"]
    E --> L["Lint workflows"]
    E --> D["Security workflow<br/>dependency audit, CodeQL"]
    T --> B["Build validation<br/>install the archive and<br/>run the startup check"]
    W["Every week"] --> S
    W --> D
    M["Started by hand"] --> RC["Release candidate<br/>test, scan and build<br/>an unsigned archive"]
```

| Workflow | Runs on | What it does |
|---|---|---|
| CI | Every push to `main` and every pull request | Runs the tests on Python 3.11, 3.12 and 3.13. Runs the project scanner on the files and on the full history, and gitleaks on both. Audits the pinned runtime dependencies. Lints the workflows with actionlint. Builds an unsigned validation archive and installs it the way the updater does. |
| Security | Push to `main`, pull requests (not for documentation only changes), weekly, manual | Audits the runtime and development dependencies against known vulnerabilities. Runs CodeQL for Python on public repositories only, because code scanning on a private repository needs a paid GitHub plan. |
| Commit format | Push to `main`, manual | Checks that every commit message follows the commit message rule. Only the message is checked, because other people's commit addresses are theirs to publish. |
| Release candidate | Manual | Runs the tests and the scan, then builds an unsigned archive and keeps it for seven days. It never publishes anything. |

Downloaded tools (gitleaks and actionlint) are installed from a pinned release and verified against a SHA-256 value written in the workflow, so a swapped download fails the build.

Dependabot proposes weekly updates for the pinned actions. It does not manage the Python lock files, because their hashes are regenerated with `uv`, see [Development](development.md). Its commit messages do not follow the commit message rule, so edit the message when merging one of its pull requests.

## Git hooks

Install them once after cloning:

```
python tools/install_hooks.py
```

The installer never overwrites a different hook that is already there.

| Hook | What it does |
|---|---|
| `pre-commit` | Scans the exact staged content, including images and file names, and checks that the author address is GitHub's private address. |
| `commit-msg` | Enforces the commit message rule and scans the message. |
| `pre-push` | Scans every commit about to be pushed, then everything those commits reach: every file ever stored, every path, every message and every author. |

Do not bypass the hooks. CI runs the same checks.

### The commit message rule

A commit message is a conventional `type: subject`, one lowercase line of at most seven words counting the type, with no commas, body, trailer or attribution. The types are `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore` and `revert`. For example: `feat: add art commission detection`.

## The publication gate

`tools/scan.py` is the scanner behind the hooks and CI. It prints the file, the line and the rule, and never the value it found. It can be run by hand:

| Command | Scans |
|---|---|
| `python tools/scan.py --tree` | Every file in the working tree that Git would track. |
| `python tools/scan.py --staged` | The staged content. |
| `python tools/scan.py --history` | Every object on every ref, including ones nothing points to. |
| `python tools/scan.py --history --revs HEAD` | Only what a push of `HEAD` would publish. |
| `python tools/scan.py --range <revisions>` | The commits in a range: added lines, messages and authors. |
| `python tools/scan.py --identity` | The configured author name and address. |

What it looks for, and how private values are kept out of the repository, is described in [Security](security.md).

Some coding tools keep their own snapshot refs, such as `refs/agents/...`, in the local repository. They are not branches or tags, so a normal `git push origin main` never sends them. Never push with `--mirror` or with a refspec that matches every ref.

## Releases

```mermaid
flowchart LR
    A["Update the changelog,<br/>tests and scans pass"] --> B["Build and sign on the<br/>maintainer's own computer"]
    B --> C["Create a GitHub release<br/>with the archive and signature"]
    C --> D["The updater on the host<br/>verifies and installs it"]
    D --> E{"Healthy?"}
    E -- yes --> F["Done"]
    E -- no --> G["Rolled back automatically"]
```

Releases use semantic versions and are published by hand. To make one:

1. Update `CHANGELOG.md` and make sure the tests, the scan and CI pass.
2. Build and sign on your own computer: `python tools/build_release.py 1.2.3 --sign path/to/release_key`. The archive is reproducible, contains only the source, deployment files, documents and the dependency lock, and is scanned before it is written.
3. Create a GitHub release with the tag `v1.2.3`, attach the `.tar.gz` and its `.sig`, and publish it as a stable release. Drafts and prereleases are never installed.

The signing key is created once with `ssh-keygen -t ed25519 -f release_key`. The private half stays off the Raspberry Pi and out of the repository. Only the public key goes to the host. See [Deployment](deployment.md).

## Making the repository public

Do these in order, and stop at the first problem:

1. `python tools/scan.py --tree`, `python tools/scan.py --history` and `python tools/scan.py --identity` all report clean.
2. Run gitleaks over the files and the history with `.gitleaks.toml`.
3. Confirm `LICENSE.md` names the copyright holder and says nothing is still to be confirmed.
4. Make the first commit on `main` and push only that branch: `git push -u origin main`.
5. In the repository settings, turn on private vulnerability reporting, secret scanning with push protection, and Dependabot alerts.
6. Protect `main`: require the CI checks, block force pushes and deletion, and allow no second reviewer for solo work.
