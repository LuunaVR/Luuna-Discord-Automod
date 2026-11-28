#!/usr/bin/env python3
"""Automatic updater for Luuna Discord AutoMod.

Standalone and standard library only, on purpose: it lives outside the releases it
installs, so a broken release cannot break the thing that would roll it back.

For each stable release it: downloads into a staging area, verifies the signature
against a separately trusted key, checks the archive and compatibility, builds an
isolated environment, runs the new version's checks against a COPY of the database,
backs up the real database, switches an atomic pointer, restarts only its own
service, verifies health, and rolls back if anything fails.

Failure categories are fixed words. Credentials and exception text never leave here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

NAME = "luuna-discord-automod"
SIGNATURE_NAMESPACE = NAME
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_EXTRACTED_BYTES = 400 * 1024 * 1024
MAX_MEMBERS = 5000
MIN_FREE_BYTES = 400 * 1024 * 1024
KEEP_VERSIONS = 3
HEALTH_TIMEOUT = 90
HEALTH_POLL = 3
DUMMY_TOKEN = "update-check-not-a-real-token-" + "x" * 30  # the predeploy check never connects to Discord


class UpdateFailed(Exception):
    """A step failed. ``category`` is one of a fixed set of words, ``mark_failed`` stops retrying that release."""

    def __init__(self, category: str, *, mark_failed: bool = True) -> None:
        super().__init__(category)
        self.category = category
        self.mark_failed = mark_failed


@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    version: str
    tarball: Any  # an opaque asset reference for the source
    signature: Any
    size: int


@dataclass(frozen=True, slots=True)
class Config:
    root: Path  # install root: releases, venvs, state, data
    service: str = f"{NAME}.service"
    allowed_signers: Path | None = None
    signer_identity: str = "release"
    system_python: str = sys.executable

    @property
    def releases(self) -> Path: return self.root / "releases"
    @property
    def venvs(self) -> Path: return self.root / "venvs"
    @property
    def staging(self) -> Path: return self.root / "staging"
    @property
    def state_dir(self) -> Path: return self.root / "state"
    @property
    def data(self) -> Path: return self.root / "data"
    @property
    def pointer(self) -> Path: return self.state_dir / "current"
    @property
    def state_file(self) -> Path: return self.state_dir / "updater.json"
    @property
    def lock_file(self) -> Path: return self.state_dir / "update.lock"
    @property
    def health_file(self) -> Path: return self.data / "health.json"
    @property
    def notifications(self) -> Path: return self.data / "notifications"


class ReleaseSource(Protocol):
    def latest(self) -> Release | None: ...
    def download(self, asset: Any, destination: Path, max_bytes: int) -> None: ...


Runner = Callable[..., "tuple[int, str, str]"]


def run_command(args: list[str], *, timeout: float = 300, env: dict[str, str] | None = None,
                input: bytes | None = None, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        done = subprocess.run(args, capture_output=True, timeout=timeout, input=input, cwd=cwd,
                              env={**os.environ, **(env or {})})
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError:
        return 127, "", "not runnable"
    return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")


# Versions.
def parse_tag(tag: str) -> tuple[int, int, int] | None:
    match = TAG.match(tag or "")
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


# State.
def load_state(cfg: Config) -> dict[str, Any]:
    try:
        data = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(cfg: Config, state: dict[str, Any]) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    temp = cfg.state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(temp, cfg.state_file)


def current_version(cfg: Config) -> str | None:
    try:
        value = cfg.pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if re.fullmatch(r"\d+\.\d+\.\d+", value) else None


def set_current(cfg: Config, version: str) -> None:
    """Atomic activation: a single rename of a small pointer file."""
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    temp = cfg.pointer.with_suffix(".new")
    temp.write_text(version + "\n", encoding="utf-8")
    os.replace(temp, cfg.pointer)


class FileLock:
    """One update at a time. The lock is released by the operating system if the process dies."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._handle: Any = None

    def __enter__(self) -> "FileLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self._path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            raise UpdateFailed("already_running", mark_failed=False) from None
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._handle.close()


# GitHub release source.
class _NoAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward the access token to another host. Download redirects go to a storage service."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(newurl).netloc != urlparse(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


class GitHubSource:
    """Stable releases of one private repository, read only."""

    def __init__(self, repo: str, token: str, *, timeout: float = 30) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", repo):
            raise ValueError("repository must look like owner/name")
        self._repo, self._token, self._timeout = repo, token, timeout
        self._opener = urllib.request.build_opener(_NoAuthOnRedirect)

    def _request(self, url: str, accept: str) -> urllib.request.Request:
        return urllib.request.Request(url, headers={
            "Accept": accept, "Authorization": f"Bearer {self._token}", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": NAME + "-updater",
        })

    def latest(self) -> Release | None:
        url = f"https://api.github.com/repos/{self._repo}/releases?per_page=20"
        try:
            with self._opener.open(self._request(url, "application/vnd.github+json"), timeout=self._timeout) as response:
                releases = json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as exc:
            raise UpdateFailed("credential" if exc.code in (401, 403) else "network", mark_failed=False) from None
        except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
            raise UpdateFailed("network", mark_failed=False) from None
        best: Release | None = None
        for item in releases if isinstance(releases, list) else []:
            if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
                continue  # drafts and prereleases are never installed
            parsed = parse_tag(str(item.get("tag_name", "")))
            if parsed is None:
                continue
            version = ".".join(map(str, parsed))
            assets = {a.get("name"): a for a in item.get("assets", []) if isinstance(a, dict)}
            tar, sig = assets.get(f"{NAME}-{version}.tar.gz"), assets.get(f"{NAME}-{version}.tar.gz.sig")
            if tar and sig and (best is None or version_key(version) > version_key(best.version)):
                best = Release(item["tag_name"], version, tar.get("id"), sig.get("id"), int(tar.get("size", 0)))
        return best

    def download(self, asset: Any, destination: Path, max_bytes: int) -> None:
        url = f"https://api.github.com/repos/{self._repo}/releases/assets/{int(asset)}"
        try:
            with self._opener.open(self._request(url, "application/octet-stream"), timeout=self._timeout) as response, \
                    open(destination, "wb") as out:
                total = 0
                while chunk := response.read(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise UpdateFailed("download", mark_failed=True)
                    out.write(chunk)
        except UpdateFailed:
            raise
        except urllib.error.HTTPError as exc:
            raise UpdateFailed("credential" if exc.code in (401, 403) else "download", mark_failed=False) from None
        except (urllib.error.URLError, OSError, TimeoutError):
            raise UpdateFailed("download", mark_failed=False) from None


# Update steps.
def verify_signature(cfg: Config, archive: Path, signature: Path, runner: Runner) -> None:
    """Verify against a key that was installed separately. A key shipped inside the release is never trusted."""
    if cfg.allowed_signers is None or not cfg.allowed_signers.is_file():
        raise UpdateFailed("signature")
    code, _, _ = runner(
        ["ssh-keygen", "-Y", "verify", "-f", str(cfg.allowed_signers), "-I", cfg.signer_identity,
         "-n", SIGNATURE_NAMESPACE, "-s", str(signature)],
        input=archive.read_bytes(), timeout=60,
    )
    if code != 0:
        raise UpdateFailed("signature")


def safe_extract(archive: Path, destination: Path) -> dict[str, Any]:
    """Extract a verified archive, refusing anything that could write outside it."""
    destination.mkdir(parents=True, exist_ok=True)
    total = 0
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > MAX_MEMBERS:
            raise UpdateFailed("archive")
        prefix = members[0].name.split("/")[0] if members else ""
        for member in members:
            name = member.name
            parts = name.split("/")
            if (not (member.isfile() or member.isdir()) or name.startswith(("/", "\\")) or ".." in parts
                    or ":" in parts[0] or parts[0] != prefix or "\\" in name):
                raise UpdateFailed("archive")
            total += member.size
            if total > MAX_EXTRACTED_BYTES:
                raise UpdateFailed("archive")
        for member in members:
            relative = "/".join(member.name.split("/")[1:])
            if not relative:
                continue
            target = destination / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            assert source is not None
            target.write_bytes(source.read())
            target.chmod(0o755 if member.mode & 0o100 else 0o644)  # ignore anything else the archive claims
    try:
        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise UpdateFailed("archive") from None
    for relative, digest in dict(manifest.get("files", {})).items():
        path = destination / relative
        if ".." in Path(relative).parts or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise UpdateFailed("archive")
    return manifest


def check_compatibility(manifest: dict[str, Any], release: Release) -> None:
    if manifest.get("name") != NAME or manifest.get("version") != release.version:
        raise UpdateFailed("compatibility")
    minimum = tuple(manifest.get("python_min", [3, 11]))
    if sys.version_info[:2] < minimum:
        raise UpdateFailed("compatibility")


def build_environment(cfg: Config, version: str, runner: Runner) -> Path:
    """An isolated virtual environment per version, installed from the hash pinned lock file."""
    env_dir = cfg.venvs / version
    shutil.rmtree(env_dir, ignore_errors=True)
    code, _, _ = runner([cfg.system_python, "-m", "venv", str(env_dir)], timeout=300)
    if code != 0:
        raise UpdateFailed("dependencies")
    python = env_dir / "bin" / "python"
    code, _, _ = runner(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--require-hashes",
         "-r", str(cfg.releases / version / "requirements.lock")], timeout=1200,
    )
    if code != 0:
        raise UpdateFailed("dependencies")
    return python


def predeploy_check(cfg: Config, version: str, python: Path, runner: Runner) -> None:
    """Run the new version's checks against a copy of the real database, never the real one."""
    check_dir = cfg.staging / "check-data"
    shutil.rmtree(check_dir, ignore_errors=True)
    check_dir.mkdir(parents=True)
    live = cfg.data / "automod.db"
    if live.exists():
        source = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
        target = sqlite3.connect(check_dir / "automod.db")
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
    code, _, _ = runner(
        [str(python), "-m", "automod", "--check"],
        env={"AUTOMOD_DISCORD_TOKEN": DUMMY_TOKEN, "AUTOMOD_DATA_DIR": str(check_dir),
             "PYTHONPATH": str(cfg.releases / version / "src")},
        timeout=120,
    )
    shutil.rmtree(check_dir, ignore_errors=True)
    if code != 0:
        raise UpdateFailed("predeploy")


def backup_database(cfg: Config, label: str, now: datetime) -> Path | None:
    live = cfg.data / "automod.db"
    if not live.exists():
        return None
    folder = cfg.data / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"automod-{now.strftime('%Y%m%d-%H%M%S')}-{label}.db"
    source = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    target.chmod(0o600)
    return target


def wait_for_health(cfg: Config, version: str, runner: Runner, started: float, clock: Callable[[], float],
                    sleep: Callable[[float], None]) -> bool:
    """The service must be active AND the application must report this version as ready after the restart."""
    deadline = clock() + HEALTH_TIMEOUT
    while True:
        code, out, _ = runner(["systemctl", "--user", "is-active", cfg.service], timeout=20)
        if code == 0 and out.strip() == "active":
            try:
                health = json.loads(cfg.health_file.read_text(encoding="utf-8"))
                if health.get("version") == version and float(health.get("ready_at", 0)) >= started and health.get("healthy", True):
                    return True
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        if clock() >= deadline:
            return False
        sleep(HEALTH_POLL)


def restart_service(cfg: Config, runner: Runner) -> None:
    code, _, _ = runner(["systemctl", "--user", "restart", cfg.service], timeout=120)  # only our own service
    if code != 0:
        raise UpdateFailed("activation")


def notify(cfg: Config, payload: dict[str, Any], now: datetime) -> None:
    """Queue a message for the maintainer. The running bot delivers it, or it waits here."""
    cfg.notifications.mkdir(parents=True, exist_ok=True)
    path = cfg.notifications / f"{now.strftime('%Y%m%d-%H%M%S-%f')}-{secrets.token_hex(3)}.json"
    path.write_text(json.dumps({**payload, "created": now.isoformat()}), encoding="utf-8")


def prune(cfg: Config, keep_extra: set[str]) -> None:
    """Keep about three successful versions. The current and previous ones are never removed."""
    versions = sorted(
        (p.name for p in cfg.releases.iterdir() if p.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+", p.name)),
        key=version_key, reverse=True,
    ) if cfg.releases.is_dir() else []
    for version in versions[KEEP_VERSIONS:]:
        if version in keep_extra:
            continue
        shutil.rmtree(cfg.releases / version, ignore_errors=True)
        shutil.rmtree(cfg.venvs / version, ignore_errors=True)


@dataclass(slots=True)
class Outcome:
    action: str  # none, installed, failed, rolled_back, recovered
    version: str | None = None
    category: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def run_once(
    cfg: Config,
    source: ReleaseSource,
    *,
    runner: Runner = run_command,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    """One pass of the updater. Safe to run every few minutes."""
    now = lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)  # noqa: E731
    with FileLock(cfg.lock_file):
        state = load_state(cfg)
        shutil.rmtree(cfg.staging, ignore_errors=True)  # leftovers from an interrupted run
        cfg.staging.mkdir(parents=True, exist_ok=True)

        recovered = _recover_interrupted(cfg, state, runner, clock, sleep, now)
        if recovered is not None:
            return recovered

        try:
            release = source.latest()
        except UpdateFailed as exc:
            return _failure(cfg, state, None, exc.category, None, now(), notify_owner=exc.category == "credential")
        installed = current_version(cfg)
        if release is None or (installed and version_key(release.version) <= version_key(installed)):
            return Outcome("none", installed)
        if release.version in state.get("failed", []):
            return Outcome("none", installed)  # a known broken release is not retried

        previous = installed
        try:
            _install(cfg, source, release, previous, runner, clock, sleep, now, state)
        except UpdateFailed as exc:
            return _failure(cfg, state, release.version, exc.category, previous, now(), mark=exc.mark_failed,
                            runner=runner, clock=clock, sleep=sleep, cleanup=True)
        shutil.rmtree(cfg.staging, ignore_errors=True)
        return Outcome("installed", release.version, details={"previous": previous})


def _install(cfg, source, release, previous, runner, clock, sleep, now, state) -> None:
    free = shutil.disk_usage(cfg.root).free
    if free < max(MIN_FREE_BYTES, 4 * max(release.size, 1)):
        raise UpdateFailed("disk_space", mark_failed=False)
    if release.size > MAX_ARCHIVE_BYTES:
        raise UpdateFailed("archive")
    archive, signature = cfg.staging / "release.tar.gz", cfg.staging / "release.tar.gz.sig"
    source.download(release.tarball, archive, MAX_ARCHIVE_BYTES)
    source.download(release.signature, signature, 64 * 1024)
    verify_signature(cfg, archive, signature, runner)
    manifest = safe_extract(archive, cfg.releases / release.version)
    check_compatibility(manifest, release)
    python = build_environment(cfg, release.version, runner)
    predeploy_check(cfg, release.version, python, runner)
    backup_database(cfg, f"preupdate-{release.version}", now())

    # Recorded before the switch, so a crash or reboot at any point can be recovered on the next run.
    state["in_progress"] = {"phase": "activating", "target": release.version, "previous": previous, "since": int(clock())}
    save_state(cfg, state)
    started = clock()
    set_current(cfg, release.version)
    restart_service(cfg, runner)
    if not wait_for_health(cfg, release.version, runner, started, clock, sleep):
        raise UpdateFailed("health")

    state.pop("in_progress", None)
    state["previous"], state["current"] = previous, release.version
    state["last_success"] = int(clock())
    state.pop("last_failure", None)
    save_state(cfg, state)
    prune(cfg, {release.version, previous or ""})
    notify(cfg, {"kind": "update_installed", "previous": previous, "current": release.version,
                 "status": "Healthy", "database": "Good", "modules": "Good"}, now())


def _failure(cfg, state, attempted, category, previous, moment, *, mark=True, notify_owner=True,
             runner=None, clock=None, sleep=None, cleanup=False) -> Outcome:
    rollback_attempted = rollback_ok = False
    if cleanup and attempted:
        # A failed release is never kept, so it cannot crowd good versions out of the retained set.
        shutil.rmtree(cfg.releases / attempted, ignore_errors=True)
        shutil.rmtree(cfg.venvs / attempted, ignore_errors=True)
    if previous and current_version(cfg) != previous and runner is not None:
        # The pointer moved before the failure (activation or health). Put the old version back and prove it runs.
        rollback_attempted = True
        started = clock()
        set_current(cfg, previous)
        try:
            restart_service(cfg, runner)
            rollback_ok = wait_for_health(cfg, previous, runner, started, clock, sleep)
        except UpdateFailed:
            rollback_ok = False
    if mark and attempted:
        state.setdefault("failed", [])
        if attempted not in state["failed"]:
            state["failed"].append(attempted)
    state.pop("in_progress", None)
    signature = f"{attempted}:{category}"
    repeat = state.get("last_failure") == signature
    state["last_failure"] = signature
    save_state(cfg, state)
    running = current_version(cfg)
    # Brief network and download problems fix themselves, so they are never worth a message.
    # Everything else is announced once, and an identical repeat is not announced again.
    if notify_owner and category not in ("network", "download") and not repeat:
        notify(cfg, {"kind": "update_failed", "attempted": attempted, "category": category,
                     "rollback_attempted": rollback_attempted, "rollback_succeeded": rollback_ok, "running": running}, moment)
    action = "rolled_back" if rollback_attempted and rollback_ok else "failed"
    return Outcome(action, attempted, category, {"rollback_attempted": rollback_attempted, "rollback_succeeded": rollback_ok,
                                                "running": running})


def _recover_interrupted(cfg, state, runner, clock, sleep, now) -> Outcome | None:
    """A previous run died (for example the Pi lost power) after switching versions. Finish or undo it."""
    progress = state.get("in_progress")
    if not progress:
        return None
    target, previous = progress.get("target"), progress.get("previous")
    if current_version(cfg) == target:
        started = clock()
        restart_service(cfg, runner)
        if wait_for_health(cfg, target, runner, started, clock, sleep):
            state.pop("in_progress", None)
            state["previous"], state["current"] = previous, target
            save_state(cfg, state)
            return Outcome("recovered", target)
        return _failure(cfg, state, target, "health", previous, now(), runner=runner, clock=clock, sleep=sleep)
    state.pop("in_progress", None)  # the pointer never moved, so there is nothing to undo
    save_state(cfg, state)
    return None


def bootstrap(cfg: Config, archive: Path, signature: Path, runner: Runner = run_command) -> str:
    """First install from a locally supplied, signed archive. Verifies and prepares, never restarts anything."""
    shutil.rmtree(cfg.staging, ignore_errors=True)
    cfg.staging.mkdir(parents=True, exist_ok=True)
    verify_signature(cfg, archive, signature, runner)
    probe = cfg.staging / "extract"
    manifest = safe_extract(archive, probe)
    version = str(manifest.get("version", ""))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise UpdateFailed("archive")
    check_compatibility(manifest, Release(f"v{version}", version, None, None, archive.stat().st_size))
    destination = cfg.releases / version
    shutil.rmtree(destination, ignore_errors=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(probe), str(destination))
    python = build_environment(cfg, version, runner)
    predeploy_check(cfg, version, python, runner)
    set_current(cfg, version)
    state = load_state(cfg)
    state.update({"current": version})
    save_state(cfg, state)
    shutil.rmtree(cfg.staging, ignore_errors=True)
    return version


def load_config(path: Path) -> tuple[Config, str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    root = Path(data["root"]).expanduser()
    signers = data.get("allowed_signers")
    cfg = Config(
        root=root,
        service=data.get("service", f"{NAME}.service"),
        allowed_signers=Path(signers).expanduser() if signers else None,
        signer_identity=data.get("signer_identity", "release"),
    )
    token = Path(data["token_file"]).expanduser().read_text(encoding="utf-8").strip()
    return cfg, data["repo"], token


def _config_only(path: Path) -> Config:
    data = json.loads(path.read_text(encoding="utf-8"))
    signers = data.get("allowed_signers")
    return Config(
        root=Path(data["root"]).expanduser(),
        service=data.get("service", f"{NAME}.service"),
        allowed_signers=Path(signers).expanduser() if signers else None,
        signer_identity=data.get("signer_identity", "release"),
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--bootstrap"] and len(args) >= 4:
        try:
            version = bootstrap(_config_only(Path(args[3])), Path(args[1]), Path(args[2]))
        except UpdateFailed as exc:
            print(f"bootstrap failed: {exc.category}", file=sys.stderr)
            return 1
        except (OSError, KeyError, ValueError):
            print("bootstrap configuration is not valid", file=sys.stderr)
            return 2
        print(f"prepared {version}")
        return 0
    config_path = Path(args[0]) if args else Path(os.environ.get("AUTOMOD_UPDATER_CONFIG", "updater.json"))
    try:
        cfg, repo, token = load_config(config_path)
        outcome = run_once(cfg, GitHubSource(repo, token))
    except UpdateFailed as exc:
        print(f"update skipped: {exc.category}")
        return 0 if exc.category == "already_running" else 1
    except (OSError, KeyError, ValueError):
        print("update configuration is not valid", file=sys.stderr)
        return 2
    print(f"{outcome.action}" + (f" {outcome.version}" if outcome.version else "") + (f" ({outcome.category})" if outcome.category else ""))
    return 0 if outcome.action in ("none", "installed", "recovered") else 1


if __name__ == "__main__":
    raise SystemExit(main())
