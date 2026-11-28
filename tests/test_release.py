import hashlib
import json
import posixpath
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import build_release
import pytest
from updater_support import ROOT, make_keys

from automod import db, notices

T = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def key(tmp_path_factory):
    return make_keys(tmp_path_factory.mktemp("releasekeys"))


def names(archive: Path) -> list[str]:
    with tarfile.open(archive) as tar:
        return tar.getnames()


def mini_root(tmp_path, **extra):
    """A tiny project tree for testing the builder's refusals without touching the real repository."""
    root = tmp_path / "mini"
    (root / "src" / "automod").mkdir(parents=True)
    (root / "src" / "automod" / "__init__.py").write_text('__version__ = "0.0.0"\n')
    shutil.copy(ROOT / "src" / "automod" / "db.py", root / "src" / "automod" / "db.py")
    (root / "deploy").mkdir()
    (root / "deploy" / "note.txt").write_text("hello\n")
    (root / "requirements.lock").write_text("pkg==1.0.0 \\\n    --hash=sha256:" + "a" * 64 + "\n")
    for relative, content in extra.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


# Building.
def test_release_contains_only_what_belongs_in_it(tmp_path):
    archive, _ = build_release.build(ROOT, "1.2.3", tmp_path / "out")
    listing = names(archive)
    top = "luuna-discord-automod-1.2.3"
    assert all(n == top or n.startswith(top + "/") for n in listing)
    inner = {n[len(top) + 1:] for n in listing if n != top}
    assert {"manifest.json", "requirements.lock", "src/automod/__init__.py", "src/automod/workflow.py",
            "deploy/updater/automod_updater.py", "deploy/bin/run.sh", "deploy/install.sh"} <= inner
    forbidden = ("tests", "tools", ".local", ".venv", ".git", "dist", "data", "__pycache__")
    assert not any(part in forbidden for n in inner for part in n.split("/"))
    assert not any(n.endswith((".pyc", ".db", ".env", ".key")) for n in inner)


def test_build_is_reproducible(tmp_path):
    first, _ = build_release.build(ROOT, "1.2.3", tmp_path / "a")
    second, _ = build_release.build(ROOT, "1.2.3", tmp_path / "b")
    assert first.read_bytes() == second.read_bytes()
    assert hashlib.sha256(first.read_bytes()).hexdigest() == hashlib.sha256(second.read_bytes()).hexdigest()


def test_manifest_describes_every_file_and_the_schema(tmp_path):
    archive, _ = build_release.build(ROOT, "1.2.3", tmp_path / "out")
    with tarfile.open(archive) as tar:
        top = "luuna-discord-automod-1.2.3/"
        manifest = json.load(tar.extractfile(top + "manifest.json"))
        assert manifest["name"] == "luuna-discord-automod" and manifest["version"] == "1.2.3"
        assert manifest["schema"] == db.LATEST_VERSION and manifest["min_compatible_schema"] == db.LATEST_VERSION - 1
        assert manifest["python_min"] == [3, 11]
        for relative, digest in manifest["files"].items():
            assert hashlib.sha256(tar.extractfile(top + relative).read()).hexdigest() == digest, relative
        files = {m.name[len(top):] for m in tar.getmembers() if m.isfile()} - {"manifest.json"}
        assert files == set(manifest["files"])  # nothing unlisted


def test_documents_inside_a_release_have_no_broken_links(tmp_path):
    import re
    archive, _ = build_release.build(ROOT, "1.2.3", tmp_path / "out")
    top = "luuna-discord-automod-1.2.3/"
    with tarfile.open(archive) as tar:
        files = {m.name[len(top):] for m in tar.getmembers() if m.isfile()}
        documents = [n for n in files if n.endswith(".md")]
        assert {"README.md", "LICENSE.md", "docs/deployment.md"} <= set(documents)
        for name in documents:
            base = Path(name).parent
            for target in re.findall(r"\]\(([^)\s]+)\)", tar.extractfile(top + name).read().decode()):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                resolved = posixpath.normpath((base / target.split("#")[0]).as_posix())
                assert resolved in files, f"{name} links to {target}, which is not in the release"


def test_the_version_is_stamped_into_the_released_source_only(tmp_path):
    archive, _ = build_release.build(ROOT, "1.2.3", tmp_path / "out")
    with tarfile.open(archive) as tar:
        init = tar.extractfile("luuna-discord-automod-1.2.3/src/automod/__init__.py").read().decode()
    assert '__version__ = "1.2.3"' in init
    assert '__version__ = "0.0.0"' in (ROOT / "src" / "automod" / "__init__.py").read_text()  # the working tree is untouched


def test_members_have_fixed_ownership_modes_and_timestamps(tmp_path):
    archive, _ = build_release.build(ROOT, "1.2.3", tmp_path / "out")
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            assert member.mtime == 0 and member.uid == 0 and member.gid == 0
            assert member.mode in (0o644, 0o755)
        modes = {m.name.split("/", 1)[1]: m.mode for m in tar.getmembers() if m.isfile()}
    assert modes["deploy/bin/run.sh"] == 0o755 and modes["src/automod/workflow.py"] == 0o644


@pytest.mark.parametrize("bad", ["1.2", "v1.2.3", "1.2.3-beta", "1.2.3.4", "", "../1.2.3", "1.2.x"])  # scan:allow version string sample
def test_invalid_versions_are_refused(tmp_path, bad):
    with pytest.raises(build_release.BuildError):
        build_release.build(ROOT, bad, tmp_path / "out")


def test_a_missing_dependency_lock_is_refused(tmp_path):
    root = mini_root(tmp_path)
    (root / "requirements.lock").unlink()
    with pytest.raises(build_release.BuildError, match="requirements.lock"):
        build_release.build(root, "1.0.0", tmp_path / "out")


def test_a_release_containing_private_data_is_never_built(tmp_path):
    token = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
    root = mini_root(tmp_path, **{"src/automod/leak.py": f"TOKEN = '{token}'\n"})
    out = tmp_path / "out"
    with pytest.raises(build_release.BuildError) as caught:
        build_release.build(root, "1.0.0", out)
    assert "discord bot token" in str(caught.value) and token not in str(caught.value)
    assert not list(out.glob("*.tar.gz"))


def test_the_private_key_never_ends_up_in_the_archive(tmp_path, key):
    root = mini_root(tmp_path)
    shutil.copy(key[0], root / "deploy" / "stray_key")  # a private key left in a packaged directory
    with pytest.raises(build_release.BuildError, match="private key"):
        build_release.build(root, "1.0.0", tmp_path / "out")


# Signing.
def test_signature_verifies_with_the_public_key_and_fails_after_any_change(tmp_path, key):
    archive, signature = build_release.build(ROOT, "1.2.3", tmp_path / "out", key[0])
    assert signature.name == archive.name + ".sig"
    signers = tmp_path / "allowed"
    signers.write_text(f'release namespaces="luuna-discord-automod" {key[1].read_text().strip()}\n')

    def verify(data: bytes) -> int:
        return subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "release", "-n", "luuna-discord-automod",
                               "-s", str(signature)], input=data, capture_output=True).returncode

    assert verify(archive.read_bytes()) == 0
    assert verify(archive.read_bytes() + b"\0") != 0


def test_signing_with_a_missing_key_fails_cleanly(tmp_path):
    with pytest.raises(build_release.BuildError, match="signing failed"):
        build_release.build(ROOT, "1.2.3", tmp_path / "out", tmp_path / "no-such-key")


def test_unsigned_builds_say_so_on_the_command_line(tmp_path, capsys):
    assert build_release.main(["1.2.3", "--out", str(tmp_path / "out")]) == 0
    assert "unsigned, do not publish" in capsys.readouterr().out
    assert build_release.main(["not-a-version", "--out", str(tmp_path / "out")]) == 1


# Maintainer notices and the heartbeat.
def test_update_messages_match_the_specified_wording():
    installed = notices.render_notification({"kind": "update_installed", "previous": "1.2.0", "current": "1.3.0",
                                             "status": "Healthy", "database": "Good", "modules": "Good"})
    assert installed == ("## Update Installed\n**Previous Version:** v1.2.0\n\n**Current Version:** v1.3.0\n\n**Status:** Healthy\n\n"
                         "**Database:** Good\n\n**Modules:** Good\n-# Updated just now")
    failed = notices.render_notification({"kind": "update_failed", "attempted": "1.3.0", "category": "health",
                                          "rollback_attempted": True, "rollback_succeeded": True, "running": "1.2.0"})
    for expected in ("## Update Failed", "**Attempted Version:** v1.3.0", "**Failure Category:** Health Verification Failed",
                     "**Rollback:** Rollback Attempted", "**Rollback Succeeded:** Yes", "**Running Version:** v1.2.0"):
        assert expected in failed
    no_rollback = notices.render_notification({"kind": "update_failed", "attempted": "1.3.0", "category": "signature",
                                               "rollback_attempted": False, "running": "1.2.0"})
    assert "No Rollback Needed" in no_rollback and "**Rollback Succeeded:** Not Applicable" in no_rollback


def test_queued_messages_cannot_inject_formatting_or_secrets():
    text = notices.render_notification({"kind": "update_installed", "previous": "1.0.0\n## Fake", "current": "<@1>",
                                        "status": "Healthy\n# x", "database": "*" * 500, "modules": "ok"})
    assert "Unknown" in text and "<@1>" not in text and "## Fake" not in text and "\n# x" not in text
    assert notices.render_notification({"kind": "something else"}) is None
    for junk in (None, [], "x", 5, {"kind": None}):
        assert notices.render_notification(junk) is None


def test_the_notification_queue_is_bounded_keeping_the_newest(tmp_path):
    folder = tmp_path / "notifications"
    folder.mkdir()
    good = {"kind": "update_installed", "previous": "1.0.0", "current": "1.1.0"}
    for i in range(60):
        (folder / f"{i:03d}.json").write_text(json.dumps(good))
    pending = notices.pending_notifications(folder)
    assert len(pending) == notices.MAX_QUEUE
    assert [p.name for p, _ in pending][0] == "010.json" and [p.name for p, _ in pending][-1] == "059.json"
    assert sorted(p.name for p in folder.glob("*.json"))[0] == "010.json"  # the 10 oldest were dropped from disk
    assert notices.pending_notifications(tmp_path / "missing") == []


def test_unreadable_oversized_and_unknown_queue_files_are_discarded(tmp_path):
    folder = tmp_path / "notifications"
    folder.mkdir()
    good = {"kind": "update_installed", "previous": "1.0.0", "current": "1.1.0"}
    (folder / "a-good.json").write_text(json.dumps(good))
    (folder / "bad.json").write_text("{not json")
    (folder / "unknown.json").write_text(json.dumps({"kind": "x"}))
    (folder / "huge.json").write_text(json.dumps({**good, "pad": "x" * 20000}))
    (folder / "note.txt").write_text("ignored")
    pending = notices.pending_notifications(folder)
    assert [p.name for p, _ in pending] == ["a-good.json"] and pending[0][1].startswith("## Update Installed")
    assert not (folder / "bad.json").exists() and not (folder / "unknown.json").exists() and not (folder / "huge.json").exists()
    assert (folder / "note.txt").exists()  # files that are not ours are left alone


def test_heartbeat_reports_version_and_health_atomically(tmp_path):
    notices.write_health_file(tmp_path / "data", "1.2.3", 3, True, T)
    data = json.loads((tmp_path / "data" / "health.json").read_text())
    assert data == {"version": "1.2.3", "schema": 3, "healthy": True, "ready_at": T.timestamp()}
    notices.write_health_file(tmp_path / "data", "1.2.3", 3, False, T)
    assert json.loads((tmp_path / "data" / "health.json").read_text())["healthy"] is False
    assert not list((tmp_path / "data").glob("*.tmp"))
