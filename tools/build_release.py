#!/usr/bin/env python3
"""Build, scan and optionally sign a release archive.

Usage: python tools/build_release.py 1.2.3 [--sign PRIVATE_KEY_FILE] [--out DIR]

The archive is deterministic (sorted entries, fixed timestamps and ownership) and holds
only the application source, deployment templates, documentation, the hash pinned
dependency lock and a manifest of file hashes. Everything is scanned for secrets and
personal data first. Signing uses an SSH key that stays on the developer machine and is
never copied to the Raspberry Pi, which only holds the matching public key.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

NAME = "luuna-discord-automod"
SIGNATURE_NAMESPACE = NAME
INCLUDE_FILES = ("LICENSE.md", "README.md", "SECURITY.md", "CHANGELOG.md", "THIRD_PARTY_NOTICES.md", "requirements.lock")
INCLUDE_TREES = ("src/automod", "deploy", "docs")
EXECUTABLE_SUFFIXES = {".sh"}
SKIP_PARTS = {"__pycache__", ".pytest_cache"}
VERSION = re.compile(r"\d+\.\d+\.\d+")


class BuildError(Exception):
    pass


def collect(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for name in INCLUDE_FILES:
        path = root / name
        if path.is_file():
            files[name] = path
    for tree in INCLUDE_TREES:
        base = root / tree
        for path in sorted(base.rglob("*")) if base.is_dir() else []:
            if path.is_file() and not SKIP_PARTS & set(path.relative_to(root).parts) and path.suffix != ".pyc":
                files[path.relative_to(root).as_posix()] = path
    if "requirements.lock" not in files:
        raise BuildError("requirements.lock is missing, generate the hash pinned lock file first")
    return files


def stage(root: Path, version: str, destination: Path) -> dict[str, str]:
    """Copy the release files into ``destination`` and return their sha256 hashes."""
    hashes: dict[str, str] = {}
    for relative, source in collect(root).items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        if relative == "src/automod/__init__.py":
            data = re.sub(rb'__version__ = "[^"]*"', b'__version__ = "' + version.encode() + b'"', data, count=1)
        target.write_bytes(data)
        hashes[relative] = hashlib.sha256(data).hexdigest()
    return hashes


def scan_stage(stage_dir: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import scan  # the same scanner used for commits

    findings = scan.scan_tree(stage_dir)
    if findings:
        raise BuildError("the release contains data the privacy scan rejects:\n" + "\n".join(str(f) for f in findings))


def schema_info(stage_dir: Path) -> dict[str, int]:
    """Schema numbers read from the staged source in a clean interpreter, never from whatever is installed."""
    code = (
        f"import sys, json; sys.path.insert(0, {str(stage_dir / 'src')!r}); from automod import db; "
        "print(json.dumps({'schema': db.LATEST_VERSION, 'min_compatible_schema': db._normalize(db.MIGRATIONS[-1])[2]}))"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    if done.returncode != 0:
        raise BuildError("could not read the database schema version from the source")
    return json.loads(done.stdout)


def write_archive(stage_dir: Path, hashes: dict[str, str], version: str, destination: Path) -> None:
    manifest = {
        "name": NAME, "version": version, "python_min": [3, 11], **schema_info(stage_dir),
        "files": dict(sorted(hashes.items())),
    }
    members = {**{relative: (stage_dir / relative).read_bytes() for relative in hashes},
               "manifest.json": json.dumps(manifest, indent=1, sort_keys=True).encode()}
    top = f"{NAME}-{version}"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        directories = sorted({str(Path(name).parent.as_posix()) for name in members} - {"."})
        seen: set[str] = set()
        for directory in directories:
            parts = Path(directory).parts
            for i in range(1, len(parts) + 1):
                path = "/".join(parts[:i])
                if path not in seen:
                    seen.add(path)
                    info = tarfile.TarInfo(f"{top}/{path}")
                    info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
                    tar.addfile(info)
        for name in sorted(members):
            data = members[name]
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size, info.mtime, info.uid, info.gid, info.uname, info.gname = len(data), 0, 0, 0, "", ""
            info.mode = 0o755 if Path(name).suffix in EXECUTABLE_SUFFIXES else 0o644
            tar.addfile(info, io.BytesIO(data))
    with open(destination, "wb") as out, gzip.GzipFile(fileobj=out, mode="wb", mtime=0, filename="") as gz:
        gz.write(raw.getvalue())


def sign(key: Path, archive: Path) -> Path:
    """Detached SSH signature, written next to the archive as ``<archive>.sig``."""
    signature = archive.with_name(archive.name + ".sig")
    signature.unlink(missing_ok=True)
    done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", SIGNATURE_NAMESPACE, str(archive)],
                          capture_output=True, text=True)
    if done.returncode != 0 or not signature.is_file():
        raise BuildError("signing failed, check that the key file exists and has no passphrase prompt pending")
    return signature


def build(root: Path, version: str, out_dir: Path, key: Path | None = None) -> tuple[Path, Path | None]:
    if not VERSION.fullmatch(version):
        raise BuildError("version must look like 1.2.3")
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / f"{NAME}-{version}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="automod-stage-") as temp:
        stage_dir = Path(temp) / "stage"
        hashes = stage(root, version, stage_dir)
        scan_stage(stage_dir)
        write_archive(stage_dir, hashes, version, archive)
    return archive, sign(key, archive) if key else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version")
    parser.add_argument("--sign", type=Path, help="private key file used for the detached signature")
    parser.add_argument("--out", type=Path, default=Path("dist"))
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    try:
        archive, signature = build(root, args.version, args.out, args.sign)
    except BuildError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 1
    print(f"built {archive.name}" + (f" and {signature.name}" if signature else " (unsigned, do not publish)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
