# Third Party Notices

Luuna Discord AutoMod depends on the open source packages below. Each one remains under its own license, which is not changed by the license of this project. The license text of every package is included in the package itself when it is installed. Licenses were read from each package's own metadata.

All runtime packages use permissive licenses (MIT, BSD, Apache 2.0, or the Python Software Foundation license). They allow redistribution as part of other software as long as their notices are kept, which is why this file ships with every release. The review of compatibility with this project's license is the author's to confirm.

## Runtime dependencies

These are installed from `requirements.lock`, with exact versions and hashes.

| Package | Version | License |
|---|---|---|
| discord.py | 2.7.1 | MIT |
| aiohttp | 3.14.5 | Apache 2.0 and MIT |
| aiosignal | 1.4.0 | Apache 2.0 |
| aiohappyeyeballs | 2.7.1 | PSF 2.0 |
| attrs | 26.1.0 | MIT |
| frozenlist | 1.8.0 | Apache 2.0 |
| idna | 3.20 | BSD 3 Clause |
| multidict | 7.2.1 | Apache 2.0 |
| propcache | 0.5.4 | Apache 2.0 |
| yarl | 1.25.1 | Apache 2.0 |
| typing_extensions | 4.16.0 | PSF 2.0 (Python before 3.13) |
| audioop-lts | 0.2.2 | PSF 2.0 (Python 3.13 and newer) |

## Development and test dependencies

These are used only to develop and test the project. They are not included in a release.

| Package | License |
|---|---|
| pytest | MIT |
| pytest-asyncio | Apache 2.0 |
| Hypothesis | MPL 2.0 |
| pluggy, iniconfig | MIT |
| Pygments | BSD 2 Clause |
| packaging | Apache 2.0 or BSD 2 Clause |
| sortedcontainers | Apache 2.0 |
| colorama | BSD |

## Tools used in automation

gitleaks (MIT), actionlint (MIT) and pip-audit (Apache 2.0) run in continuous integration only. CodeQL (MIT for its queries) runs on GitHub. The documentation pictures are rendered locally with Pillow (HPND) and Microsoft Edge, which are not part of the project. Nothing from any of them is distributed.
