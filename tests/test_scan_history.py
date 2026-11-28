import subprocess

import pytest
import scan

BS = chr(92)
# Sample data is assembled at runtime so this file contains nothing the scanner would flag.
TOKEN = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
WIN_PATH = "C:" + BS + "Users" + BS + "SomePerson" + BS + "Repos"
BASH_PATH = "/c/Users/" + "SomePerson" + "/Repos"
UNC = BS * 2 + "fileserver" + BS + "share"
IPV6 = ":".join(["2001", "db9", "1", "2", "3", "4", "5", "6"])
EMAIL = "person" + "@" + "mail.test"


def rules_of(text, name="f.py", local=()):
    return {f.rule for f in scan.scan_text(text, name, local)}


def git(root, *args, **kw):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, **kw).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Test Person")
    git(root, "config", "user.email", "12345+person@users.noreply.github.com")  # scan:allow synthetic sample
    git(root, "config", "commit.gpgsign", "false")
    return root


def commit(root, name, content, message="add file"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content) if isinstance(content, str) else path.write_bytes(content)
    git(root, "add", name)
    git(root, "commit", "-q", "-m", message)


# More kinds of private data.
@pytest.mark.parametrize(
    ("text", "rule"),
    [
        (f"path {BASH_PATH}", "git bash drive path"),
        (f"share {UNC}", "unc path"),
        (f"addr {IPV6}", "ipv6 address"),
        (f"path {WIN_PATH}", "absolute windows path"),
    ],
)
def test_more_private_shapes_are_found(text, rule):
    assert rule in rules_of(text)


def test_loopback_and_times_are_not_taken_for_addresses():
    assert "ipv6 address" not in rules_of("listen on ::1 at 10:30:15 and 12:34")
    assert "git bash drive path" not in rules_of("see /c/Users/you/example")


def test_counting_sequence_ids_are_treated_as_made_up():
    assert "possible discord identifier" not in rules_of("id = 123456789012345678")


# The machine's own names.
def test_the_account_and_host_name_are_private_but_the_project_names_are_not(monkeypatch):
    monkeypatch.setattr(scan.getpass, "getuser", lambda: "Somebody")
    monkeypatch.setattr(scan.socket, "gethostname", lambda: "WORKSTATION-7")
    rules = scan.machine_words()
    assert rules_of("hello somebody", local=rules) == {"machine account or host name"}
    assert rules_of("host workstation-7 here", local=rules) == {"machine account or host name"}
    assert rules_of("Luuna-Discord-Automod by LuunaVR", local=scan.machine_words()) == set()
    monkeypatch.setattr(scan.getpass, "getuser", lambda: "luunavr")
    assert rules_of("github.com/LuunaVR/Luuna-Discord-Automod", local=scan.machine_words()) == set()  # approved names are removed first
    monkeypatch.setattr(scan.getpass, "getuser", lambda: "runner")
    assert all(not pattern.search("runner") for _, pattern in scan.machine_words())  # a CI runner name is not personal


# Files that must never be published.
@pytest.mark.parametrize("name", [
    "data/automod.db", "backup.sqlite", "release.tar.gz", "private.pem", "id_ed25519", "luuna_ed25519", ".env", ".env.local",
    "known_hosts", "x.log", "build.zip", "release.tar.gz.sig",
])
def test_unpublishable_files_are_rejected_by_name(name):
    assert [f.rule for f in scan.check_path(name)] == ["file type that must not be published"]


@pytest.mark.parametrize("name", [".env.example", "docs/assets/demo.gif", "src/automod/db.py", "requirements.lock"])
def test_ordinary_files_are_allowed(name):
    assert scan.check_path(name) == []


def test_the_tree_scan_rejects_a_stray_database_and_reads_images_as_bytes(tmp_path):
    (tmp_path / "automod.db").write_bytes(b"SQLite format 3")
    (tmp_path / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"IHDR" + b"\x00" * 20)
    (tmp_path / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\ntEXtComment\x00" + WIN_PATH.encode() + b"\x00")
    found = {(f.path, f.rule) for f in scan.scan_tree(tmp_path)}
    assert ("automod.db", "file type that must not be published") in found
    assert ("leak.png", "absolute windows path") in found
    assert not any(path == "ok.png" for path, _ in found)


# The whole history.
def test_history_scan_reads_every_file_ever_stored_not_only_the_latest(repo):
    commit(repo, "a.py", f"token = '{TOKEN}'\n")
    commit(repo, "a.py", "token = None\n", message="remove it")  # gone from the latest commit, still in history
    assert scan.scan_tree(repo) == []
    findings, counts = scan.scan_history(repo)
    assert [(f.rule) for f in findings] == ["discord bot token"]
    assert counts["commits"] == 2 and counts["blobs"] >= 2


def test_history_scan_covers_other_refs_and_unreachable_objects(repo):
    commit(repo, "ok.py", "x = 1\n")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "leak.py", f"p = '{WIN_PATH}'\n", message="side work")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "side")  # the commit is now unreachable but still on disk
    findings, _ = scan.scan_history(repo)
    assert any(f.rule == "absolute windows path" for f in findings)
    only_main, _ = scan.scan_history(repo, ["HEAD"])
    assert only_main == []  # a push of main would not publish it


def test_history_scan_checks_paths_messages_and_authors(repo):
    commit(repo, ".env", "A=1\n")
    git(repo, "-c", f"user.email={EMAIL}", "commit", "-q", "--allow-empty", "-m", "note")
    findings, _ = scan.scan_history(repo)
    rules = {f.rule for f in findings}
    assert "file type that must not be published" in rules and "email address" in rules
    assert not any(f.rule == "email address" and "ok" in f.path for f in findings)


def test_the_private_noreply_address_is_the_approved_identity_in_history(repo):
    commit(repo, "a.py", "x = 1\n")
    assert scan.scan_history(repo)[0] == []


def test_the_cli_reports_history_findings_without_the_value(repo, capsys):
    commit(repo, "a.py", f"token = '{TOKEN}'\n")
    commit(repo, "a.py", "x = 1\n", message="clean it")
    assert scan.main(["--root", str(repo), "--history"]) == 1
    err = capsys.readouterr().err
    assert "discord bot token" in err and TOKEN not in err and "history:" in err


# Commit messages only, for commits that other people wrote.
def test_messages_only_ignores_addresses_but_still_checks_the_message(repo):
    commit(repo, "a.py", "x = 1\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "b.py").write_text("y = 1\n")
    git(repo, "add", "b.py")
    git(repo, "-c", f"user.email={EMAIL}", "commit", "-q", "-m", "feat: Add Thing")
    found = [f.rule for f in scan.scan_outgoing(repo, f"{base}..HEAD", messages_only=True)]
    assert found == ["commit message must be entirely lowercase"]
    (repo / "c.py").write_text("z = 1\n")
    git(repo, "add", "c.py")
    git(repo, "-c", f"user.email={EMAIL}", "commit", "-q", "-m", "feat: add thing")
    assert scan.scan_outgoing(repo, f"{base}..HEAD~1", messages_only=True) != [] and \
        scan.scan_outgoing(repo, "HEAD~1..HEAD", messages_only=True) == []


def test_the_tree_scan_skips_git_ignored_files_but_not_untracked_ones(repo):
    (repo / ".gitignore").write_text(".tool-state/\n")
    (repo / ".tool-state").mkdir()
    (repo / ".tool-state" / "lock").write_text(f"token = '{TOKEN}'\n")  # ignored, so never published
    (repo / "new.py").write_text(f"token = '{TOKEN}'\n")  # untracked but not ignored, so it would be published
    assert [(f.path, f.rule) for f in scan.scan_tree(repo)] == [("new.py", "discord bot token")]
