import re
from pathlib import Path

import pytest

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.yml"))


def text(path):
    return path.read_text(encoding="utf-8")


def test_workflows_exist():
    assert {p.name for p in WORKFLOWS} >= {"ci.yml", "release-candidate.yml", "security.yml", "commit-format.yml"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_external_action_is_pinned_to_a_full_commit_sha(path):
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", text(path), re.M)
    assert uses
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), reference


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_permissions_are_declared_and_minimal(path):
    body = text(path)
    top = re.search(r"^permissions:\n((?:[ ]{2}.*\n)+)", body, re.M)
    assert top, "workflow must declare permissions at the top level"
    assert [line.strip() for line in top.group(1).splitlines()] == ["contents: read"]
    granted = re.findall(r"^\s+(\w[\w-]*): write", body, re.M)
    # The one write permission anywhere is code scanning results, for CodeQL, on public repositories.
    assert granted == (["security-events"] if path.name == "security.yml" else [])


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_secrets_and_no_dangerous_triggers(path):
    body = text(path)
    assert "secrets." not in body and "${{ secrets" not in body
    assert "pull_request_target" not in body and "workflow_run" not in body
    assert "persist-credentials: false" in body  # checkouts do not leave a token behind


def test_the_release_workflow_only_builds_and_is_manual():
    body = text(next(p for p in WORKFLOWS if p.name == "release-candidate.yml"))
    triggers = re.search(r"^on:\n((?:[ ]{2}.*\n)+)", body, re.M).group(1)
    assert "workflow_dispatch" in triggers and "push" not in triggers and "schedule" not in triggers
    for publishing in ("gh release", "create-release", "action-gh-release", "git push", "git tag", "twine", "pypi"):
        assert publishing not in body
    assert "needs: [validate]" in body  # a failed check stops a candidate from being built


def test_ci_gates_the_build_on_tests_and_scans_secrets():
    body = text(next(p for p in WORKFLOWS if p.name == "ci.yml"))
    assert "needs: [test]" in body and "tools/scan.py --tree" in body and "gitleaks" in body and "pip-audit" in body
    assert "--require-hashes" in body  # dependencies are installed only from hash pinned lock files


def test_downloaded_tools_are_checksum_verified():
    body = text(next(p for p in WORKFLOWS if p.name == "ci.yml"))
    assert re.search(r"sha256sum -c", body) and re.search(r"[0-9a-f]{64}  gitleaks", body)



def test_security_workflow_audits_dependencies_and_runs_codeql_only_on_public_repositories():
    body = text(next(p for p in WORKFLOWS if p.name == "security.yml"))
    assert "schedule:" in body and "pip-audit" in body and "--require-hashes" in body
    assert "github.event.repository.private == false" in body  # code scanning on a private repository needs a paid plan


def test_ci_scans_the_whole_history_and_lints_the_workflows():
    body = text(next(p for p in WORKFLOWS if p.name == "ci.yml"))
    assert "tools/scan.py --history" in body and "-c .gitleaks.toml" in body
    assert "actionlint" in body and re.search(r"[0-9a-f]{64}  actionlint", body)


def test_every_download_in_a_workflow_is_checksum_verified():
    for path in WORKFLOWS:
        body = text(path)
        assert body.count("curl ") == body.count("sha256sum -c"), path.name


def test_commit_format_only_checks_messages_on_main():
    body = text(next(p for p in WORKFLOWS if p.name == "commit-format.yml"))
    assert "--messages-only" in body and "pull_request" not in body
