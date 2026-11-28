"""Shared scaffolding for updater and release tests."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from pathlib import Path

import automod_updater as updater
import build_release

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def make_keys(directory: Path, name: str = "release") -> tuple[Path, Path]:
    key = directory / f"{name}_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)], check=True, capture_output=True)
    return key, Path(str(key) + ".pub")


def allowed_signers(path: Path, public_key: Path, namespaces: bool = True) -> Path:
    option = f' namespaces="{updater.SIGNATURE_NAMESPACE}"' if namespaces else ""
    path.write_text(f"release{option} {public_key.read_text().strip()}\n", encoding="utf-8")
    return path


_built: dict[tuple[str, str], tuple[Path, Path]] = {}


def release_files(tmp_root: Path, version: str, key: Path) -> tuple[Path, Path]:
    """A real signed release built from this repository. Built once per key and version."""
    cache_key = (version, str(key))
    if cache_key not in _built:
        out = tmp_root / f"dist-{version}-{abs(hash(str(key)))}"
        archive, signature = build_release.build(ROOT, version, out, key)
        _built[cache_key] = (archive, signature)
    return _built[cache_key]


class FakeSource:
    def __init__(self) -> None:
        self.releases: dict[str, tuple[Path, Path]] = {}
        self.latest_error: updater.UpdateFailed | None = None
        self.download_errors: list[updater.UpdateFailed] = []
        self.downloads = 0

    def add(self, version: str, archive: Path, signature: Path) -> None:
        self.releases[version] = (archive, signature)

    def latest(self) -> updater.Release | None:
        if self.latest_error:
            raise self.latest_error
        if not self.releases:
            return None
        version = max(self.releases, key=updater.version_key)
        archive, signature = self.releases[version]
        return updater.Release(f"v{version}", version, archive, signature, archive.stat().st_size)

    def download(self, asset, destination: Path, max_bytes: int) -> None:
        self.downloads += 1
        if self.download_errors:
            raise self.download_errors.pop(0)
        data = Path(asset).read_bytes()
        assert len(data) <= max_bytes
        destination.write_bytes(data)


class Host:
    """Stands in for pip, venv, the application's own check, systemd and the app's heartbeat."""

    def __init__(self, cfg: updater.Config, clock: Clock) -> None:
        self.cfg, self.clock = cfg, clock
        self.calls: list[list[str]] = []
        self.venv_ok = self.pip_ok = self.restart_ok = True
        self.check_code = 0
        self.behaviour: dict[str, str] = {}  # version -> healthy, unhealthy or silent
        self.running: str | None = None
        self.check_envs: list[dict[str, str]] = []

    def systemctl(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "systemctl"]

    def __call__(self, args, *, timeout=300, env=None, input=None, cwd=None):
        self.calls.append(list(args))
        exe = args[0]
        if exe == "ssh-keygen":
            return updater.run_command(args, input=input, timeout=timeout)
        if args[1:3] == ["-m", "venv"]:
            if not self.venv_ok:
                return 1, "", "failed"
            python = Path(args[3]) / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("#!/bin/sh\n")
            return 0, "", ""
        if "pip" in args:
            return (0, "", "") if self.pip_ok else (1, "", "failed")
        if args[1:4] == ["-m", "automod", "--check"]:
            self.check_envs.append(dict(env or {}))
            return self.check_code, "ok", ""
        if exe == "systemctl":
            assert args[1] == "--user" and args[-1] == self.cfg.service, f"unexpected systemctl call {args}"
            if args[2] == "restart":
                if not self.restart_ok:
                    return 1, "", "failed"
                version = updater.current_version(self.cfg)
                self.running = version
                mode = self.behaviour.get(version, "healthy")
                if mode in ("healthy", "unhealthy"):
                    self.cfg.data.mkdir(parents=True, exist_ok=True)
                    self.cfg.health_file.write_text(json.dumps(
                        {"version": version, "ready_at": self.clock() + 1, "healthy": mode == "healthy"}), encoding="utf-8")
                return 0, "", ""
            if args[2] == "is-active":
                return 0, "active\n", ""
        raise AssertionError(f"unexpected command {args}")


def tar_bytes(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return raw.getvalue()
