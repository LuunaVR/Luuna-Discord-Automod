import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BS = chr(92)
TOKEN = "A" * 24 + "." + "B" * 6 + "." + "C" * 27  # assembled at runtime so this file holds no token shaped text


def run(cwd, *args, check=True, env=None):
    result = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, env={**os.environ, **(env or {})})
    if check and result.returncode:
        raise AssertionError(f"{args} failed: {result.stderr}")
    return result


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work"
    (root / "tools").mkdir(parents=True)
    shutil.copy(ROOT / "tools" / "scan.py", root / "tools" / "scan.py")
    shutil.copy(ROOT / "tools" / "install_hooks.py", root / "tools" / "install_hooks.py")
    shutil.copytree(ROOT / "tools" / "hooks", root / "tools" / "hooks")
    run(root, "git", "init", "-q", "-b", "main")
    for key, value in (("user.name", "Test Person"), ("user.email", "1+person@users.noreply.github.com"), ("commit.gpgsign", "false")):  # scan:allow synthetic noreply address
        run(root, "git", "config", key, value)
    run(root, sys.executable, "tools/install_hooks.py", env={"AUTOMOD_REPO_ROOT": str(root)})
    return root


def commit(root, message, *extra):
    return run(root, "git", "commit", "-q", "-m", message, *extra, check=False)


def test_hooks_are_installed_executable_and_not_overwritten(repo):
    hooks = repo / ".git" / "hooks"
    for name in ("pre-commit", "commit-msg", "pre-push"):
        assert (hooks / name).is_file() and os.access(hooks / name, os.X_OK)
    (hooks / "pre-commit").write_text("#!/bin/sh\n# my own hook\n")
    again = run(repo, sys.executable, "tools/install_hooks.py", check=False, env={"AUTOMOD_REPO_ROOT": str(repo)})
    assert again.returncode == 1 and "not overwriting" in again.stderr
    assert "my own hook" in (hooks / "pre-commit").read_text()


def test_installer_refuses_outside_a_repository(tmp_path):
    (tmp_path / "tools").mkdir()
    shutil.copytree(ROOT / "tools" / "hooks", tmp_path / "tools" / "hooks")
    result = run(tmp_path, sys.executable, str(ROOT / "tools" / "install_hooks.py"), check=False, env={"AUTOMOD_REPO_ROOT": str(tmp_path)})
    assert result.returncode == 1 and "not a git repository" in result.stderr


def test_a_commit_with_a_secret_is_blocked_and_the_value_is_not_echoed(repo):
    (repo / "a.py").write_text(f"x = '{TOKEN}'\n")
    run(repo, "git", "add", "a.py")
    result = commit(repo, "feat: add file")
    assert result.returncode != 0
    assert "a.py:1: discord bot token" in result.stderr and TOKEN not in result.stderr + result.stdout
    assert run(repo, "git", "log", "--oneline", check=False).returncode != 0  # nothing was committed


def test_a_clean_commit_with_a_good_message_succeeds(repo):
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    assert commit(repo, "feat: add file").returncode == 0
    assert run(repo, "git", "log", "--format=%s").stdout.strip() == "feat: add file"


@pytest.mark.parametrize("message", ["Add file", "feat: Add file", "add file", "feat(core): add file", "feat: add file\n\nCo-authored-by: x",
                                     "feat: add the file with a very long message"])
def test_bad_commit_messages_are_blocked(repo, message):
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    assert commit(repo, message).returncode != 0


def test_a_personal_git_identity_is_blocked(repo):
    run(repo, "git", "config", "user.email", "person" + "@" + "mail.test")
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    result = commit(repo, "feat: add file")
    assert result.returncode != 0 and "not a GitHub private address" in result.stderr


def test_the_staged_content_is_what_is_checked(repo):
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    (repo / "a.py").write_text(f"x = '{TOKEN}'\n")  # unstaged change
    assert commit(repo, "feat: add file").returncode == 0  # the commit only contains what was staged


def test_push_is_blocked_when_an_earlier_commit_contains_a_secret(repo, tmp_path):
    remote = tmp_path / "remote.git"
    run(tmp_path, "git", "init", "-q", "--bare", str(remote))
    run(repo, "git", "remote", "add", "origin", str(remote))
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    assert commit(repo, "feat: add file").returncode == 0
    (repo / "b.py").write_text(f"x = '{TOKEN}'\n")
    run(repo, "git", "add", "b.py")
    # The commit hook would stop this, so it is forced past here only to prove the push hook is a second barrier.
    assert commit(repo, "feat: add other", "--no-verify").returncode == 0
    blocked = run(repo, "git", "push", "origin", "main", check=False)
    assert blocked.returncode != 0 and "b.py" not in blocked.stdout
    assert run(remote, "git", "branch", "--list", check=False).stdout.strip() == ""  # nothing reached the remote
    assert "discord bot token" in blocked.stderr and TOKEN not in blocked.stderr


def test_push_of_clean_commits_succeeds(repo, tmp_path):
    remote = tmp_path / "remote.git"
    run(tmp_path, "git", "init", "-q", "--bare", str(remote))
    run(repo, "git", "remote", "add", "origin", str(remote))
    (repo / "a.py").write_text("x = 1\n")
    run(repo, "git", "add", "a.py")
    assert commit(repo, "feat: add file").returncode == 0
    assert run(repo, "git", "push", "origin", "main", check=False).returncode == 0
    (repo / "c.py").write_text("y = 2\n")
    run(repo, "git", "add", "c.py")
    assert commit(repo, "feat: add more").returncode == 0
    assert run(repo, "git", "push", "origin", "main", check=False).returncode == 0  # an update to an existing branch
