# Development

## Setup

Python 3.11 or newer. Keep everything inside the project folder:

```
python -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
```

Use `.venv/Scripts/python` on Windows. Dependencies are installed only from hash pinned lock files. To regenerate them after changing `pyproject.toml`, use `uv`, which is installed into the same environment:

```
uv pip compile pyproject.toml --universal --generate-hashes --python-version 3.11 -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --generate-hashes --python-version 3.11 -o requirements-dev.lock
```

The runtime lock is universal, so it includes the packages that only some Python versions need, such as `audioop-lts` on 3.13.

## Tests

```
python -m pytest -q
```

The suite needs no network and no Discord. Temporary files go under `.local/`, which is not tracked. It covers detection against many phrasings and against legitimate talk, hostile input and fuzzing, the whole moderation workflow with failures and uncertain outcomes, simultaneous reviews, the layouts as rendered payloads, owner administration, the updater with real signatures, the release builder, the commit scanner, and the git hooks end to end in throwaway repositories.

`tests/fakes.py` holds a scriptable fake of the Discord gateway. Use it to add a scenario. It can return failures, uncertain results, and exceptions for any call.

## Private files

Everything personal stays in `.local/`, which is ignored by Git:

- `.local/env` holds the real token and identifiers used for live checks. The scanner treats every value in it as forbidden anywhere in the repository.
- `.local/privacy-rules.txt` holds extra scan rules such as real hostnames and real Discord identifiers. One rule per line, written as `literal:text` or `regex:pattern`. The account name and host name of the machine are added automatically.
- `.local/signing/` holds the release signing key.

A line that has to contain scanner shaped text, such as a synthetic test fixture, can carry the marker `scan:allow`. Use it only for values that are clearly fake.

## Commit safeguards

Install the hooks once after cloning:

```
python tools/install_hooks.py
```

They scan what is staged, check the commit message and author address, and scan everything in a push, including the full history it reaches. Do not bypass them. Commit messages are a conventional `type: subject`, one lowercase line of at most seven words, with no commas, body, or trailer. Run the scan by hand with `python tools/scan.py --tree` or `--history`. See [Workflows](workflows.md).

## Workflows and releases

The GitHub workflows, the hooks, the publication gate, the release procedure and the checklist for making the repository public are in [Workflows](workflows.md).

`requirements-ci.in` is the source of `requirements-ci.lock`, the hash pinned lock file for the tools that CI installs, which is currently only `pip-audit`.

## Diagrams and images

Everything under `docs/assets` is a published file. Diagrams and pictures are pre-rendered images, never Mermaid blocks or text art, because GitHub puts an intrusive pan and zoom overlay on Mermaid and renders it badly in its mobile app.

- **Diagrams** are high-level overviews. Their sources are the `.mmd` files in `docs/assets/diagrams`, and each one has a `-light.png` and a `-dark.png` next to it. The documents embed them with a `<picture>` tag that picks the dark version on a dark page, and the text after each diagram carries the detail. Labels are one to four words in Title Case, name things as a reader sees them, group parts by where they run, and highlight the product with the `core` class. Never put addresses, host names, paths or keys in a diagram. A test checks the labels, the alt text and that every source has both images.
- **Screenshots and the demo clip** are renders of the bot's real message layouts with made up names and ids, never captures of a live system.
- **Metadata** is stripped from every PNG and GIF by re-encoding it with ffmpeg, and a test parses the files and fails if anything but the basic image blocks remains.

To render again, install the tools in git-ignored folders under `.local`. They can stay there for the next time, and deleting `.local/diagram-venv`, `.local/render-venv` and `.local/diagram-tools` removes them completely:

```
python -m venv .local/diagram-venv
.local/diagram-venv/bin/python -m pip install playwright
.local/diagram-venv/bin/python tools/render_docs/diagrams.py
python -m venv .local/render-venv
.local/render-venv/bin/python -m pip install pillow
.local/render-venv/bin/python tools/render_docs/build.py
.local/render-venv/bin/python tools/render_docs/media.py
.local/render-venv/bin/python tools/render_docs/preview.py
```

Use `Scripts` instead of `bin` on Windows. The diagram script draws with Mermaid in the installed Microsoft Edge and downloads Mermaid once, checking it against a pinned SHA-256 value. Give it names to draw only some diagrams, for example `diagrams.py menus`. `preview.py` puts each image on a white or a dark page so it can be checked by eye. The screenshot script also needs Edge, and the metadata script needs ffmpeg on the PATH. Playwright and Pillow are not project dependencies.

## Live testing

Automated tests cannot show how Discord renders things. Before trusting a build, use a dedicated test server and check:

- the review message layout, accent color, button placement, native timestamps, and mention suppression
- the modal dropdown, the required and optional fields, and the retry message after a validation error
- that review buttons still work after a restart, and that Details is private
- a timeout applied, kept, and lifted, and what the person sees
- manual bans, kicks, lifted timeouts, and rejoins against a pending case
- the owner administration flow in a direct message

Do not test destructive moderation in a production server.

## Verification status

| Area | Implemented | Tested automatically | Verified in Discord | Verified on the Raspberry Pi |
|---|---|---|---|---|
| Detection and policy | yes | yes | through the Test screen | running as a service |
| Case workflow and recovery | yes | yes | not yet confirmed | not applicable |
| Review and Details layouts | yes | rendered payloads only | not yet confirmed | not applicable |
| Owner administration and Test | yes | simulated interactions | yes, on a real server | not applicable |
| Maintainer console and Emergency Stop | yes | simulated interactions | yes, on a real server | not applicable |
| History scan | yes | against a fake source | yes, on a real server | not applicable |
| Health checks | yes | on snapshots | yes, on a real server | not applicable |
| Updater, signing, rollback | yes | yes, with real signatures | not applicable | installed and prepared, not yet run as a service |
| Installation and service | yes | yes | not applicable | yes |

Known limitations: the rules are English only, bios cannot be read, and image only posts are not judged.
