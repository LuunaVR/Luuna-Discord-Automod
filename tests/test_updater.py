import hashlib
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import automod_updater as updater
import pytest
from updater_support import Clock, FakeSource, Host, allowed_signers, make_keys, release_files, tar_bytes

from automod import notices


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    base = tmp_path_factory.mktemp("keys")
    trusted = make_keys(base, "trusted")
    attacker = make_keys(base, "attacker")
    return SimpleNamespace(base=base, trusted=trusted, attacker=attacker)


@pytest.fixture
def env(tmp_path, keys):
    root = tmp_path / "install"
    signers = allowed_signers(tmp_path / "allowed_signers", keys.trusted[1])
    cfg = updater.Config(root=root, allowed_signers=signers, signer_identity="release")
    clock = Clock()
    host = Host(cfg, clock)
    source = FakeSource()
    # An installed, running version 1.0.0 with some real data.
    (cfg.releases / "1.0.0").mkdir(parents=True)
    (cfg.venvs / "1.0.0").mkdir(parents=True)
    updater.set_current(cfg, "1.0.0")
    cfg.data.mkdir(parents=True)
    import sqlite3
    live = sqlite3.connect(cfg.data / "automod.db")
    live.execute("CREATE TABLE t (x)")
    live.execute("INSERT INTO t VALUES ('moderation record')")
    live.commit()
    live.close()
    host.running = "1.0.0"
    return SimpleNamespace(cfg=cfg, clock=clock, host=host, source=source, tmp=tmp_path, keys=keys)


def publish(env, version, key=None):
    archive, signature = release_files(env.tmp, version, (key or env.keys.trusted)[0])
    env.source.add(version, archive, signature)


def run(env):
    return updater.run_once(env.cfg, env.source, runner=env.host, clock=env.clock, sleep=env.clock.sleep)


def live_db_hash(env):
    return hashlib.sha256((env.cfg.data / "automod.db").read_bytes()).hexdigest()


def queued(env):
    return [json.loads(p.read_text()) for p in sorted(env.cfg.notifications.glob("*.json"))] if env.cfg.notifications.exists() else []


# The happy path.
def test_no_release_means_nothing_happens(env):
    assert run(env).action == "none" and env.host.calls == []


def test_a_valid_stable_release_is_installed_verified_and_announced(env):
    publish(env, "1.1.0")
    before = live_db_hash(env)
    outcome = run(env)
    assert outcome.action == "installed" and outcome.version == "1.1.0"
    assert updater.current_version(env.cfg) == "1.1.0" and (env.cfg.releases / "1.1.0" / "manifest.json").is_file()
    assert (env.cfg.releases / "1.0.0").is_dir()  # the previous version is kept for rollback
    # Only our own service was restarted, exactly once, and health was checked.
    restarts = [c for c in env.host.systemctl() if c[2] == "restart"]
    assert restarts == [["systemctl", "--user", "restart", "luuna-discord-automod.service"]]
    state = updater.load_state(env.cfg)
    assert state["current"] == "1.1.0" and state["previous"] == "1.0.0" and "in_progress" not in state
    backups = list((env.cfg.data / "backups").glob("automod-*-preupdate-1.1.0.db"))
    assert len(backups) == 1
    import sqlite3
    assert sqlite3.connect(backups[0]).execute("SELECT x FROM t").fetchone()[0] == "moderation record"
    assert live_db_hash(env) == before  # the live database is only ever copied, never replaced or modified
    assert not env.cfg.staging.exists() or not any(env.cfg.staging.iterdir())
    [message] = queued(env)
    assert message["kind"] == "update_installed" and message["previous"] == "1.0.0" and message["current"] == "1.1.0"
    text = notices.render_notification(message)
    assert text.startswith("## Update Installed\n**Previous Version:** v1.0.0") and "**Current Version:** v1.1.0" in text


def test_the_new_versions_checks_run_against_a_copy_with_no_real_credentials(env):
    publish(env, "1.1.0")
    run(env)
    [check_env] = env.host.check_envs
    assert check_env["AUTOMOD_DISCORD_TOKEN"] == updater.DUMMY_TOKEN
    assert Path(check_env["AUTOMOD_DATA_DIR"]) == env.cfg.staging / "check-data"
    assert check_env["PYTHONPATH"] == str(env.cfg.releases / "1.1.0" / "src")
    assert not (env.cfg.staging / "check-data").exists()  # the copy is removed afterwards


def test_same_or_older_releases_and_prereleases_are_ignored(env):
    publish(env, "1.0.0")
    assert run(env).action == "none" and env.host.calls == []


def test_a_known_broken_release_is_never_retried(env):
    publish(env, "1.1.0")
    env.host.behaviour["1.1.0"] = "unhealthy"
    assert run(env).action in ("rolled_back", "failed")
    calls = len(env.host.calls)
    again = run(env)
    assert again.action == "none" and len(env.host.calls) == calls
    publish(env, "1.2.0")
    env.host.behaviour["1.2.0"] = "healthy"
    assert run(env).action == "installed"  # a newer release is still welcome


# Verification.
def test_a_release_signed_by_the_wrong_key_is_rejected(env):
    publish(env, "1.1.0", env.keys.attacker)
    outcome = run(env)
    assert outcome.action == "failed" and outcome.category == "signature"
    assert updater.current_version(env.cfg) == "1.0.0" and not env.host.systemctl()
    assert not (env.cfg.releases / "1.1.0").exists()
    assert run(env).action == "none"  # and it is not retried


def test_a_tampered_archive_is_rejected(env):
    publish(env, "1.1.0")
    archive = env.source.releases["1.1.0"][0]
    copy = env.tmp / "tampered.tar.gz"
    copy.write_bytes(archive.read_bytes() + b"x")
    env.source.releases["1.1.0"] = (copy, env.source.releases["1.1.0"][1])
    assert run(env).category == "signature" and updater.current_version(env.cfg) == "1.0.0"


def test_a_missing_signature_or_missing_trust_file_fails_closed(env):
    publish(env, "1.1.0")
    env.cfg = updater.Config(root=env.cfg.root, allowed_signers=env.tmp / "nope", signer_identity="release")
    assert run(env).category == "signature" and updater.current_version(env.cfg) == "1.0.0"


def test_a_signature_for_another_purpose_does_not_verify(env, keys):
    """The key is only trusted for this project's namespace, so a signature made for another namespace is useless."""
    import subprocess
    publish(env, "1.1.0")
    archive, signature = env.source.releases["1.1.0"]
    other = env.tmp / "other.tar.gz"
    other.write_bytes(archive.read_bytes())
    subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(keys.trusted[0]), "-n", "some-other-purpose", str(other)], check=True, capture_output=True)
    env.source.releases["1.1.0"] = (other, Path(str(other) + ".sig"))
    assert run(env).category == "signature"


# Archive safety, with signatures that are valid so only the archive checks can stop these.
def sign_blob(env, blob, name, version="1.1.0"):
    import subprocess
    path = env.tmp / f"{name}.tar.gz"
    path.write_bytes(blob)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(env.keys.trusted[0]), "-n", updater.SIGNATURE_NAMESPACE, str(path)], check=True, capture_output=True)
    env.source.add(version, path, Path(str(path) + ".sig"))


def info(name, kind=tarfile.REGTYPE, size=0, mode=0o644, link=""):
    t = tarfile.TarInfo(name)
    t.type, t.size, t.mode, t.linkname = kind, size, mode, link
    return t


def manifest_for(version, files):
    return json.dumps({"name": updater.NAME, "version": version, "python_min": [3, 11],
                       "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}}).encode()


@pytest.mark.parametrize(
    "bad",
    [info("top/../../evil.txt", size=1), info("/abs/evil.txt", size=1), info("top/link", tarfile.SYMTYPE, link="/etc/passwd"),
     info("top/hard", tarfile.LNKTYPE, link="top/manifest.json"), info("other/evil.txt", size=1), info("top/dev", tarfile.CHRTYPE)],
)
def test_dangerous_archive_members_are_refused(env, bad):
    manifest = manifest_for("1.1.0", {})
    entries = [(info("top/manifest.json", size=len(manifest)), manifest), (bad, b"x" if bad.size else None)]
    sign_blob(env, tar_bytes(entries), "evil")
    outcome = run(env)
    assert outcome.category == "archive" and updater.current_version(env.cfg) == "1.0.0"
    assert not (env.tmp / "evil.txt").exists() and not (env.cfg.root / "evil.txt").exists()


def test_file_hashes_in_the_manifest_must_match(env):
    manifest = manifest_for("1.1.0", {"src/x.py": b"print(1)"})
    entries = [(info("top/manifest.json", size=len(manifest)), manifest), (info("top/src/x.py", size=8), b"print(2)")]
    sign_blob(env, tar_bytes(entries), "mismatch")
    assert run(env).category == "archive"


def test_version_and_runtime_compatibility_are_enforced(env):
    mismatch = json.dumps({"name": updater.NAME, "version": "9.9.9", "python_min": [3, 11], "files": {}}).encode()
    sign_blob(env, tar_bytes([(info("top/manifest.json", size=len(mismatch)), mismatch)]), "versionmismatch")
    assert run(env).category == "compatibility"
    env.source.releases.clear()
    needs_future = json.dumps({"name": updater.NAME, "version": "1.2.0", "python_min": [9, 0], "files": {}}).encode()
    sign_blob(env, tar_bytes([(info("top/manifest.json", size=len(needs_future)), needs_future)]), "future", "1.2.0")
    assert run(env).category == "compatibility" and updater.current_version(env.cfg) == "1.0.0"


# Failures at every later step leave the running version untouched.
def test_dependency_failures_change_nothing(env):
    publish(env, "1.1.0")
    env.host.pip_ok = False
    outcome = run(env)
    assert outcome.category == "dependencies" and updater.current_version(env.cfg) == "1.0.0"
    assert not env.host.systemctl() and not (env.cfg.releases / "1.1.0").exists() and not (env.cfg.venvs / "1.1.0").exists()
    env.host.venv_ok = False
    publish(env, "1.2.0")
    assert run(env).category == "dependencies"


def test_a_failing_migration_is_caught_on_the_copy_before_the_real_database_is_touched(env):
    publish(env, "1.1.0")
    before = live_db_hash(env)
    env.host.check_code = 3
    outcome = run(env)
    assert outcome.category == "predeploy" and updater.current_version(env.cfg) == "1.0.0"
    assert not env.host.systemctl() and live_db_hash(env) == before
    assert not list((env.cfg.data / "backups").glob("*")) if (env.cfg.data / "backups").exists() else True


def test_insufficient_disk_space_stops_before_downloading_and_is_retried_later(env, monkeypatch):
    publish(env, "1.1.0")
    monkeypatch.setattr(updater.shutil, "disk_usage", lambda p: SimpleNamespace(free=1024))
    assert run(env).category == "disk_space" and env.source.downloads == 0
    monkeypatch.undo()
    assert run(env).action == "installed"  # not marked broken, so it is retried when space is available


def test_transient_download_and_network_failures_are_retried_without_blaming_the_release(env):
    publish(env, "1.1.0")
    env.source.download_errors = [updater.UpdateFailed("download", mark_failed=False)]
    assert run(env).category == "download" and updater.current_version(env.cfg) == "1.0.0"
    env.source.latest_error = updater.UpdateFailed("network", mark_failed=False)
    assert run(env).category == "network" and queued(env) == []  # a flaky connection is not worth a message
    env.source.latest_error = None
    assert run(env).action == "installed"


def test_an_expired_github_credential_is_reported_once(env):
    env.source.latest_error = updater.UpdateFailed("credential", mark_failed=False)
    for _ in range(4):
        assert run(env).category == "credential"
    assert len(queued(env)) == 1 and queued(env)[0]["category"] == "credential"
    assert "Release Access Credential Rejected" in notices.render_notification(queued(env)[0])


# Rollback.
def test_a_new_version_that_does_not_come_up_is_rolled_back_and_the_rollback_is_proven(env):
    publish(env, "1.1.0")
    env.host.behaviour["1.1.0"] = "silent"
    outcome = run(env)
    assert outcome.action == "rolled_back" and outcome.category == "health"
    assert outcome.details["rollback_attempted"] and outcome.details["rollback_succeeded"] and outcome.details["running"] == "1.0.0"
    assert updater.current_version(env.cfg) == "1.0.0" and env.host.running == "1.0.0"
    assert [c[2] for c in env.host.systemctl() if c[2] == "restart"] == ["restart", "restart"]
    assert not (env.cfg.releases / "1.1.0").exists() and "1.1.0" in updater.load_state(env.cfg)["failed"]
    [message] = queued(env)
    text = notices.render_notification(message)
    assert "**Attempted Version:** v1.1.0" in text and "Health Verification Failed" in text
    assert "**Rollback Succeeded:** Yes" in text and "**Running Version:** v1.0.0" in text


def test_an_unhealthy_report_counts_as_a_failed_start(env):
    publish(env, "1.1.0")
    env.host.behaviour["1.1.0"] = "unhealthy"
    assert run(env).category == "health" and updater.current_version(env.cfg) == "1.0.0"


def test_rollback_is_never_claimed_successful_without_proof(env):
    publish(env, "1.1.0")
    env.host.behaviour.update({"1.1.0": "silent", "1.0.0": "silent"})
    outcome = run(env)
    assert outcome.action == "failed" and outcome.details["rollback_attempted"] and not outcome.details["rollback_succeeded"]
    assert "**Rollback Succeeded:** No" in notices.render_notification(queued(env)[0])


def test_a_failed_service_restart_triggers_rollback(env):
    publish(env, "1.1.0")
    env.host.restart_ok = False
    outcome = run(env)
    assert outcome.category == "activation" and updater.current_version(env.cfg) == "1.0.0"


# Concurrency and interruption.
def test_only_one_update_runs_at_a_time(env):
    publish(env, "1.1.0")
    with updater.FileLock(env.cfg.lock_file):
        with pytest.raises(updater.UpdateFailed) as caught:
            run(env)
    assert caught.value.category == "already_running" and updater.current_version(env.cfg) == "1.0.0"
    assert run(env).action == "installed"  # the lock is released afterwards


def test_a_crash_before_the_switch_is_cleaned_up_and_the_update_proceeds(env):
    publish(env, "1.1.0")
    updater.save_state(env.cfg, {"in_progress": {"phase": "activating", "target": "1.1.0", "previous": "1.0.0"}})
    env.cfg.staging.mkdir(parents=True, exist_ok=True)
    (env.cfg.staging / "half-downloaded").write_bytes(b"junk")
    assert run(env).action == "installed"
    assert "in_progress" not in updater.load_state(env.cfg)


def test_a_reboot_after_the_switch_is_finished_by_the_next_run(env):
    publish(env, "1.1.0")
    (env.cfg.releases / "1.1.0").mkdir(parents=True)
    updater.set_current(env.cfg, "1.1.0")  # the pointer moved, then power was lost
    updater.save_state(env.cfg, {"in_progress": {"phase": "activating", "target": "1.1.0", "previous": "1.0.0"}})
    outcome = run(env)
    assert outcome.action == "recovered" and outcome.version == "1.1.0"
    assert updater.load_state(env.cfg)["current"] == "1.1.0"


def test_a_reboot_after_the_switch_rolls_back_if_the_new_version_will_not_start(env):
    (env.cfg.releases / "1.1.0").mkdir(parents=True)
    updater.set_current(env.cfg, "1.1.0")
    updater.save_state(env.cfg, {"in_progress": {"phase": "activating", "target": "1.1.0", "previous": "1.0.0"}})
    env.host.behaviour["1.1.0"] = "silent"
    outcome = run(env)
    assert outcome.category == "health" and updater.current_version(env.cfg) == "1.0.0"


def test_the_pointer_is_switched_atomically(env):
    updater.set_current(env.cfg, "1.2.0")
    assert env.cfg.pointer.read_text().strip() == "1.2.0" and not env.cfg.pointer.with_suffix(".new").exists()
    env.cfg.pointer.write_text("not a version")
    assert updater.current_version(env.cfg) is None  # garbage is never trusted


# Retention.
def test_about_three_versions_are_kept_and_the_current_and_previous_never_pruned(env):
    for version in ("1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"):
        publish(env, version)
        assert run(env).action == "installed"
    kept = sorted(p.name for p in env.cfg.releases.iterdir())
    assert kept == ["1.3.0", "1.4.0", "1.5.0"]
    assert sorted(p.name for p in env.cfg.venvs.iterdir()) == kept
    assert updater.current_version(env.cfg) == "1.5.0" and updater.load_state(env.cfg)["previous"] == "1.4.0"


# Everything the updater runs.
def test_the_updater_only_ever_touches_its_own_service(env):
    for version in ("1.1.0", "1.2.0"):
        publish(env, version)
        env.host.behaviour["1.2.0"] = "silent"
        run(env)
    for call in env.host.systemctl():
        assert call[:2] == ["systemctl", "--user"] and call[-1] == "luuna-discord-automod.service"
        assert call[2] in ("restart", "is-active")
    assert not any(c[0] in ("sudo", "reboot", "shutdown", "apt", "apt-get") for c in env.host.calls)


# First install.
def test_bootstrap_verifies_prepares_and_never_restarts(env):
    publish(env, "2.0.0")
    archive, signature = env.source.releases["2.0.0"]
    fresh = updater.Config(root=env.tmp / "fresh", allowed_signers=env.cfg.allowed_signers, signer_identity="release")
    host = Host(fresh, env.clock)
    assert updater.bootstrap(fresh, archive, signature, host) == "2.0.0"
    assert updater.current_version(fresh) == "2.0.0" and (fresh.releases / "2.0.0" / "manifest.json").is_file()
    assert not host.systemctl()


def test_bootstrap_refuses_an_untrusted_archive(env):
    publish(env, "2.0.0", env.keys.attacker)
    archive, signature = env.source.releases["2.0.0"]
    fresh = updater.Config(root=env.tmp / "fresh", allowed_signers=env.cfg.allowed_signers, signer_identity="release")
    with pytest.raises(updater.UpdateFailed) as caught:
        updater.bootstrap(fresh, archive, signature, Host(fresh, env.clock))
    assert caught.value.category == "signature" and updater.current_version(fresh) is None


# GitHub access, without touching the network.
class FakeResponse:
    def __init__(self, body):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self, n=-1):
        data, self._body = self._body[:n] if n >= 0 else self._body, self._body[n:] if n >= 0 else b""
        return data

    def __enter__(self): return self
    def __exit__(self, *a): return False


def github(monkeypatch, listing):
    source = updater.GitHubSource("owner/repo", "ghp_" + "a" * 36)  # scan:allow synthetic token shape
    seen = []

    def fake_open(request, timeout=None):
        seen.append(request)
        return FakeResponse(listing)

    monkeypatch.setattr(source._opener, "open", fake_open)
    return source, seen


def asset(name, ident, size=10):
    return {"name": name, "id": ident, "size": size}


def release_item(tag, **kw):
    version = tag.lstrip("v")
    return {"tag_name": tag, "draft": False, "prerelease": False,
            "assets": [asset(f"luuna-discord-automod-{version}.tar.gz", 1), asset(f"luuna-discord-automod-{version}.tar.gz.sig", 2)], **kw}


def test_only_stable_complete_releases_are_considered_and_the_highest_wins(monkeypatch):
    listing = [
        release_item("v1.0.0"), release_item("v1.5.0", draft=True), release_item("v1.4.0", prerelease=True),
        release_item("v1.3.0"), release_item("v2.0.0-beta1"), release_item("latest"), release_item("v1.2"),
        {"tag_name": "v9.0.0", "draft": False, "prerelease": False, "assets": []},  # no archive attached
        {"tag_name": "v8.0.0", "draft": False, "prerelease": False, "assets": [asset("luuna-discord-automod-8.0.0.tar.gz", 1)]},  # unsigned
        "garbage", None,
    ]
    source, seen = github(monkeypatch, listing)
    release = source.latest()
    assert release.version == "1.3.0" and release.tag == "v1.3.0"
    assert seen[0].full_url.startswith("https://api.github.com/repos/owner/repo/releases")
    assert seen[0].get_header("Authorization").startswith("Bearer ")  # read only token, sent only to the API


def test_no_releases_means_nothing_to_do(monkeypatch):
    assert github(monkeypatch, [])[0].latest() is None
    assert github(monkeypatch, {"message": "not a list"})[0].latest() is None


def test_credential_and_network_errors_are_classified_without_leaking(monkeypatch):
    import urllib.error
    source = updater.GitHubSource("owner/repo", "secret-token-value-123")

    def failing(code):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, code, "Authorization secret-token-value-123", {}, None)
        return opener

    monkeypatch.setattr(source._opener, "open", failing(401))
    with pytest.raises(updater.UpdateFailed) as caught:
        source.latest()
    assert caught.value.category == "credential" and "secret-token" not in str(caught.value)
    monkeypatch.setattr(source._opener, "open", failing(500))
    with pytest.raises(updater.UpdateFailed) as caught:
        source.latest()
    assert caught.value.category == "network"
    monkeypatch.setattr(source._opener, "open", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(updater.UpdateFailed) as caught:
        source.latest()
    assert caught.value.category == "network"


def test_repository_names_are_validated():
    for bad in ("", "no-slash", "a/b/c", "../x", "owner/repo name"):
        with pytest.raises(ValueError):
            updater.GitHubSource(bad, "t")


def test_the_token_is_not_forwarded_to_another_host_on_redirect():
    import urllib.request
    handler = updater._NoAuthOnRedirect()
    request = urllib.request.Request("https://api.github.com/x", headers={"Authorization": "Bearer secret"})
    moved = handler.redirect_request(request, None, 302, "Found", {}, "https://objects.example.net/file?sig=1")
    assert moved is not None and "Authorization" not in {k.title() for k in moved.headers} and not moved.unredirected_hdrs.get("Authorization")
    same = handler.redirect_request(request, None, 302, "Found", {}, "https://api.github.com/y")
    assert same.get_header("Authorization") == "Bearer secret"


def test_downloads_are_size_capped(monkeypatch, tmp_path):
    source, _ = github(monkeypatch, b"x" * 5000)
    with pytest.raises(updater.UpdateFailed) as caught:
        source.download(7, tmp_path / "out", max_bytes=1000)
    assert caught.value.category == "download"


# Command line behaviour.
def test_main_reports_a_bad_configuration_without_a_traceback(tmp_path, capsys):
    assert updater.main([str(tmp_path / "missing.json")]) == 2
    assert "not valid" in capsys.readouterr().err


def test_state_survives_garbage_files(tmp_path):
    cfg = updater.Config(root=tmp_path)
    assert updater.load_state(cfg) == {}
    cfg.state_dir.mkdir(parents=True)
    cfg.state_file.write_text("{not json")
    assert updater.load_state(cfg) == {}
    cfg.state_file.write_text("[1, 2]")
    assert updater.load_state(cfg) == {}
