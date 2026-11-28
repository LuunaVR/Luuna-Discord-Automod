import subprocess

import pytest
import scan

BS = chr(92)
# Sample data is assembled at runtime so this file contains nothing the scanner would flag.
TOKEN = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
REAL_LOOKING_ID = "81274854" + "2748786709"
PRIVATE_IP = ".".join(["192", "168", "7", "9"])
PUBLIC_IP = ".".join(["8", "8", "4", "4"])
WIN_PATH = "C:" + BS + "Users" + BS + "SomePerson" + BS + "Repos"
UNIX_PATH = "/home/" + "somebody" + "/app"
EMAIL = "person" + "@" + "mail.test"


def rules_of(text, name="f.py", local=()):
    return {f.rule for f in scan.scan_text(text, name, local)}


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        (f"token = '{TOKEN}'", "discord bot token"),
        ("key = ghp_" + "a" * 36, "github token"),
        ("github_pat_" + "a" * 50, "github token"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private key block"),
        ("AKIA" + "A" * 16, "aws access key"),
        ("Authorization: Bot " + "z" * 30, "authorization header"),
        ("https://discord.com/api/webhooks/123456/" + "abc-DEF_ghi", "discord webhook"),
        ("join at discord" + ".gg/someServer", "discord invite"),
        ("https://discord.com/invite/someServer", "discord invite"),  # scan:allow synthetic sample
        ("https://discord.com/channels/1/2", "discord channel link"),  # scan:allow synthetic sample
        ("password = hunter2hunter2", "credential assignment"),  # scan:allow synthetic sample
        (f"host {PRIVATE_IP}", "ip address"),
        (f"host {PUBLIC_IP}", "ip address"),
        (f"path {WIN_PATH}", "absolute windows path"),
        ("path C:/Users/SomePerson/x", "absolute windows path"),  # scan:allow synthetic sample
        (f"path {UNIX_PATH}", "absolute unix home path"),
        (f"mail {EMAIL}", "email address"),
        ("mac aa:bb:cc:dd:ee:01", "mac address"),  # scan:allow synthetic sample
        (f"guild {REAL_LOOKING_ID}", "possible discord identifier"),
    ],
)
def test_each_detector_fires(text, rule):
    assert rule in rules_of(text)


@pytest.mark.parametrize(
    "text",
    [
        "ip 127.0.0.1 and 0.0.0.0 and 255.255.255.0", "docs 192.0.2.5 198.51.100.7 203.0.113.9",
        "pinned 'discord.py==2.7.1.0' and sqlite 3.46.1", "version 1.2.3",
        "mail user@example.com or a@example.org", "path C:" + BS + "Users" + BS + "Example" + BS + "x", "/home/user/app and /home/runner/work",
        "id 100000000000000001 and 799999999999999999 and 500000000000000002", "timestamp 1800000000 and 1800000000000",
        "token = os.environ['AUTOMOD_DISCORD_TOKEN']", "password = <your password>", "secret = ${SECRET}", "api_key = 'xxxxxxxx'",
        "discord.py>=2.7", "the Components V2 layout", "ordinary prose about moderation",
    ],
)
def test_ordinary_and_synthetic_content_is_not_flagged(text):
    assert rules_of(text) == set()


def test_allow_marker_skips_only_its_line():
    text = f"a = '{TOKEN}'  # scan:allow synthetic\nb = '{TOKEN}'"
    assert [f.line for f in scan.scan_text(text, "f.py")] == [2]


def test_findings_never_contain_the_matched_value(capsys):
    findings = scan.scan_text(f"x = '{TOKEN}' {PRIVATE_IP} {WIN_PATH} {EMAIL}", "f.py")
    printed = "\n".join(str(f) for f in findings)
    for secret in (TOKEN, PRIVATE_IP, WIN_PATH, EMAIL, "SomePerson"):
        assert secret not in printed


# Local private rules.
def make_root(tmp_path, env=None, rules=None):
    (tmp_path / ".local").mkdir()
    if env is not None:
        (tmp_path / ".local" / "env").write_text(env, encoding="utf-8")
    if rules is not None:
        (tmp_path / ".local" / "privacy-rules.txt").write_text(rules, encoding="utf-8")
    return tmp_path


def test_values_from_the_local_env_file_are_protected_automatically(tmp_path):
    root = make_root(tmp_path, env="SECRET_THING=correct-horse-battery\nSHORT=abc\n# C=comment-value-here\n")
    local = scan.load_local_rules(root)
    assert "private value from the local environment file" in rules_of("see correct-horse-battery here", local=local)
    assert rules_of("abc", local=local) == set()  # too short to be a meaningful secret


def test_local_literal_and_regex_rules(tmp_path):
    root = make_root(tmp_path, rules="# comment\nliteral:My-Host-Name\nregex:\\bproj-[a-z]{3}\\b\n\nnonsense line\n")
    local = scan.load_local_rules(root)
    assert "private literal rule" in rules_of("ssh my-host-name", local=local)  # case insensitive
    assert "private pattern rule" in rules_of("dir proj-abc", local=local)
    assert rules_of("proj-abcd", local=local) == set()


def test_tree_scan_ignores_private_and_generated_directories(tmp_path):
    root = make_root(tmp_path, env="PRIVATE=super-private-value\n")
    (root / "src").mkdir()
    (root / "src" / "ok.py").write_text("print('hello')\n")
    (root / "src" / "bad.py").write_text("x = 'super-private-value'\n")
    for hidden in (".venv", ".git", "dist", "__pycache__"):
        (root / hidden).mkdir()
        (root / hidden / "leak.py").write_text("x = 'super-private-value'\n")
    (root / ".local" / "notes.txt").write_text("super-private-value\n")
    findings = scan.scan_tree(root)
    assert [(f.path, f.line) for f in findings] == [("src/bad.py", 1)]


# Commit messages.
@pytest.mark.parametrize("message", ["feat: add art commission detection", "fix: permission validation", "docs: update moderation docs",
                                     "ci: add release updates\n", "chore: initial project files"])
def test_allowed_commit_messages(message):
    assert scan.check_message(message) == []


@pytest.mark.parametrize(
    ("message", "fragment"),
    [
        ("feat: Add detection", "lowercase"), ("feat: add a very long commit message goes", "at most 7"),
        ("feat: add detection\n\nmore detail", "single line"), ("add detection", "type: subject"),
        ("feature: add detection", "type: subject"), ("feat(core): add detection", "type: subject"), ("feat:add detection", "type: subject"),
        ("feat: add, detect", "commas"), ("feat: add detection\n\nCo-authored-by: someone", "single line"),
        ("feat: add claude detection", "attribution"), ("feat: generated by a tool", "attribution"), ("", "empty"),
        ("feat: add thing\nSigned-off-by: x", "single line"),
    ],
)
def test_rejected_commit_messages(message, fragment):
    problems = scan.check_message(message)
    assert problems and any(fragment in p for p in problems), problems


# Git integration, using a throwaway repository inside the pytest temp directory.
def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test Person")
    git(root, "config", "user.email", "12345+person@users.noreply.github.com")  # scan:allow synthetic sample
    git(root, "config", "commit.gpgsign", "false")
    return root


def test_staged_scan_reads_the_index_not_the_working_tree(repo):
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    (repo / "a.py").write_text(f"x = '{TOKEN}'\n")  # changed after staging, so it is not part of the commit
    assert scan.scan_staged(repo) == []
    git(repo, "add", "a.py")
    assert [f.rule for f in scan.scan_staged(repo)] == ["discord bot token"]


def test_outgoing_scan_checks_content_messages_and_author(repo):
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-q", "-m", "feat: add file")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "b.py").write_text(f"ip = '{PRIVATE_IP}'\n")
    git(repo, "add", "b.py")
    git(repo, "-c", f"user.email={EMAIL}", "commit", "-q", "-m", "Add Thing")
    rules = {(f.path.split(" ", 2)[-1], f.rule) for f in scan.scan_outgoing(repo, f"{base}..HEAD")}
    assert ("metadata", "email address") in rules
    assert ("content", "ip address") in rules
    assert any(r == "commit message must be entirely lowercase" for _, r in rules)


def test_identity_check_requires_a_private_github_address(repo):
    assert scan.check_identity(repo) == []
    git(repo, "config", "user.email", EMAIL)
    rules = {f.rule for f in scan.check_identity(repo)}
    assert "git author email is not a GitHub private address" in rules and "email address" in rules


def test_main_exit_codes(repo, capsys):
    (repo / "ok.py").write_text("x = 1\n")
    assert scan.main(["--root", str(repo), "--tree"]) == 0
    (repo / "bad.py").write_text(f"x = '{TOKEN}'\n")
    assert scan.main(["--root", str(repo), "--tree"]) == 1
    err = capsys.readouterr().err
    assert "bad.py:1: discord bot token" in err and TOKEN not in err
    message = repo / "msg.txt"
    message.write_text("Add Thing\n")
    assert scan.main(["--root", str(repo), "--commit-msg", str(message)]) == 1
    message.write_text("feat: add thing\n")
    assert scan.main(["--root", str(repo), "--commit-msg", str(message)]) == 0
