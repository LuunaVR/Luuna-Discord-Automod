#!/usr/bin/env python3
"""Secret and privacy scanner for commits, pushes and CI.

It looks for credentials and for personal or infrastructure identifiers that must never
reach the repository. Findings name the file, the line and the rule. The matched value is
never printed, so a failing scan does not itself leak anything into logs.

Local rules stay local. Real identifiers are read from untracked files:

* ``.local/env``: every value in it is treated as a literal that must not appear anywhere.
* ``.local/privacy-rules.txt``: extra ``literal:`` and ``regex:`` rules, one per line.

The account name and host name of the machine running the scan are private too, and are matched as
whole words once the approved public names below have been removed.

A line containing the marker ``scan:allow`` is skipped. Use it only for reviewed,
synthetic fixtures.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import re
import shlex
import socket
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ALLOW_MARKER = "scan:allow"
MAX_FILE_BYTES = 2_000_000
SKIP_DIRS = {".git", ".venv", "venv", ".local", "dist", "build", "__pycache__", ".pytest_cache", ".hypothesis", "node_modules", ".mypy_cache", ".ruff_cache"}
SKIP_SUFFIXES = {".pyc"}
# Images are published on purpose (documentation), so they are read as bytes and checked for private strings.
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp"}
# Files that are never reviewable or never belong in a public repository.
FORBIDDEN_SUFFIXES = {
    ".zip", ".tar", ".gz", ".tgz", ".xz", ".7z", ".rar", ".whl", ".exe", ".dll", ".so", ".dylib", ".pdb", ".dmp",
    ".db", ".sqlite", ".sqlite3", ".pcap", ".pem", ".key", ".p12", ".pfx", ".ppk", ".kdbx", ".sig", ".log",
}
FORBIDDEN_NAMES = re.compile(r"(?i)^(?:\.env(?:\..*)?|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|.*_ed25519(?:\.pub)?|known_hosts|authorized_keys)$")
ALLOWED_NAMES = {".env.example"}
# Names that are public on purpose. They are removed from a line before the private words are looked for.
APPROVED_PUBLIC = (
    "github.com/LuunaVR/Luuna-Discord-Automod", "LuunaVR/Luuna-Discord-Automod", "Luuna-Discord-Automod",
    "Luuna Discord AutoMod", "luuna-discord-automod", "luuna_discord_automod", "LuunaVR", "luunavr",
)
APPROVED_RE = re.compile("|".join(re.escape(name) for name in APPROVED_PUBLIC), re.I)

PLACEHOLDER_USERS = {"example", "user", "username", "you", "your-name", "name", "runner", "me", "foo", "bar", "luuna-discord-automod", "automod"}
DOC_NETWORKS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
SAFE_ADDRESSES = {"0.0.0.0", "127.0.0.1", "255.255.255.255", "255.255.255.0"}

TOKEN_SHAPES = (
    ("discord bot token", re.compile(r"[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("authorization header", re.compile(r"(?i)\b(?:authorization|bearer)\b[:=\s]+(?:bot\s+)?[A-Za-z0-9._~+/=-]{24,}")),
    ("discord webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")),
    ("discord invite", re.compile(r"discord(?:app)?\.com/invite/[\w-]+|\bdiscord\.gg/[\w-]+", re.I)),
    ("discord channel link", re.compile(r"discord(?:app)?\.com/channels/\d+/\d+")),
    ("credential assignment", re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*['\"]?(?!\s|['\"]|<|\$|\{|%|x{4,}|\*{3,}|changeme|placeholder|example|your)[^\s'\"]{8,}")),
)
PATH_PATTERNS = (
    ("absolute windows path", re.compile(r"\b[A-Za-z]:[\\/]+(?:Users|Documents and Settings)[\\/]+([^\\/\s\"'<>:*?|]+)")),
    ("absolute unix home path", re.compile(r"(?<![\w.-])/(?:home|Users)/([A-Za-z0-9_.-]+)")),
    ("git bash drive path", re.compile(r"(?<![\w.-])/[a-z]/Users/([A-Za-z0-9_.-]+)")),
)
UNC_PATH = re.compile(r"\\\\[A-Za-z0-9._-]{2,}\\[A-Za-z0-9$._-]+")
IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{1,4}(?![\w:])|(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){1,6}:(?:[0-9A-Fa-f]{1,4})?(?![\w:])")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
SAFE_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "localhost"}
IPV4 = re.compile(r"(?<![\d.])(?<![=<>~!]=)(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
SNOWFLAKE = re.compile(r"(?<![\w.])\d{17,20}(?![\w.])")  # not part of a longer word or hex string


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    rule: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}"


def _synthetic_id(digits: str) -> bool:
    """Obviously made up identifiers: long runs of one digit, or the counting sequence 1234567890..."""
    return max(Counter(digits).values()) >= 12 or digits in "1234567890" * 3


def load_local_rules(root: Path) -> list[tuple[str, re.Pattern[str]]]:
    """Private rules from untracked files. Nothing here is ever printed back."""
    rules: list[tuple[str, re.Pattern[str]]] = machine_words()
    env = root / ".local" / "env"
    if env.is_file():
        for raw in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in raw and not raw.lstrip().startswith("#"):
                value = raw.partition("=")[2].strip().strip("\"'")
                if len(value) >= 8:
                    rules.append(("private value from the local environment file", re.compile(re.escape(value))))
    extra = root / ".local" / "privacy-rules.txt"
    if extra.is_file():
        for raw in extra.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            kind, _, body = line.partition(":")
            if kind == "literal" and body:
                rules.append(("private literal rule", re.compile(re.escape(body), re.I)))
            elif kind == "regex" and body:
                rules.append(("private pattern rule", re.compile(body, re.I)))
    return rules


def machine_words() -> list[tuple[str, re.Pattern[str]]]:
    """The account name and host name of this machine, as whole word rules."""
    words: set[str] = set()
    try:
        words.add(getpass.getuser())
    except Exception:  # noqa: BLE001  no account name is available in some containers
        pass
    for candidate in (socket.gethostname(), socket.gethostname().split(".")[0]):
        words.add(candidate)
    return [
        ("machine account or host name", re.compile(rf"(?i)(?<![\w-]){re.escape(word)}(?![\w-])"))
        for word in sorted(words) if len(word) >= 3 and word.lower() not in PLACEHOLDER_USERS
    ]


def scan_text(text: str, name: str, local_rules: Iterable[tuple[str, re.Pattern[str]]] = ()) -> list[Finding]:
    findings: list[Finding] = []
    rules = list(local_rules)
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        hits: set[str] = set()
        stripped = APPROVED_RE.sub(" ", line)
        for rule, pattern in TOKEN_SHAPES:
            if pattern.search(line):
                hits.add(rule)
        for rule, pattern in rules:
            if pattern.search(stripped if rule == "machine account or host name" else line):
                hits.add(rule)
        for rule, pattern in PATH_PATTERNS:
            for match in pattern.finditer(line):
                if match.group(1).lower() not in PLACEHOLDER_USERS:
                    hits.add(rule)
        for match in EMAIL.finditer(line):
            if match.group(1).lower() not in SAFE_EMAIL_DOMAINS:
                hits.add("email address")
        for match in IPV4.finditer(line):
            try:
                address = ipaddress.ip_address(match.group())
            except ValueError:
                continue
            text_form = match.group()
            if text_form in SAFE_ADDRESSES or any(address in net for net in DOC_NETWORKS):
                continue
            hits.add("ip address")
        if MAC.search(line):
            hits.add("mac address")
        if UNC_PATH.search(line):
            hits.add("unc path")
        for match in IPV6.finditer(line):
            try:
                address = ipaddress.ip_address(match.group())
            except ValueError:
                continue
            if not (address.is_loopback or address.is_unspecified):
                hits.add("ipv6 address")
        for match in SNOWFLAKE.finditer(line):
            if "sha256:" in line or "sha512:" in line:
                break  # dependency hashes are long digit and letter strings, not identifiers
            if not _synthetic_id(match.group()):
                hits.add("possible discord identifier")
        findings.extend(Finding(name, number, rule) for rule in sorted(hits))
    return findings


def _git_candidates(root: Path) -> list[Path] | None:
    """The files Git would track, when ``root`` is itself a repository. Ignored files are never published."""
    try:
        top = Path(_git(root, "rev-parse", "--show-toplevel").strip()).resolve()
        if top != root.resolve():
            return None  # a folder inside some other repository, such as a temporary test tree
        listing = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    except (subprocess.CalledProcessError, OSError):
        return None
    return [root / name for name in listing.split("\0") if name]


def iter_files(root: Path) -> Iterator[Path]:
    candidates = _git_candidates(root)
    if candidates is None:
        candidates = sorted(root.rglob("*"))
    for path in sorted(candidates):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        yield path


def check_path(name: str) -> list[Finding]:
    """Files that must never be published, judged by name alone."""
    base = Path(name).name
    suffix = Path(name).suffix.lower()
    if base in ALLOWED_NAMES:
        return []
    if suffix in FORBIDDEN_SUFFIXES or FORBIDDEN_NAMES.match(base):
        return [Finding(name, 0, "file type that must not be published")]
    return []


def scan_bytes(data: bytes, name: str, rules: Iterable[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    """Images and other binary files are read as text: embedded metadata can carry paths and names."""
    text = data.decode("latin-1")
    # Only rules about private strings apply here. Digit runs and hashes in compressed data would be noise.
    wanted = {"absolute windows path", "absolute unix home path", "git bash drive path", "email address", "unc path"}
    found = scan_text(text.replace("\x00", "\n"), name, rules)
    return [f for f in found if f.rule in wanted or f.rule.startswith("private") or f.rule == "machine account or host name"]


def scan_content(data: bytes, name: str, rules: list[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    if Path(name).suffix.lower() in IMAGE_SUFFIXES:
        return scan_bytes(data, name, rules)
    try:
        return scan_text(data.decode("utf-8"), name, rules)
    except UnicodeDecodeError:
        return scan_bytes(data, name, rules)


def scan_tree(root: Path) -> list[Finding]:
    rules = load_local_rules(root)
    findings: list[Finding] = []
    for path in iter_files(root):
        name = path.relative_to(root).as_posix()
        findings += check_path(name)
        if path.stat().st_size > MAX_FILE_BYTES:
            findings.append(Finding(name, 0, "file too large to review"))
            continue
        try:
            findings += scan_content(path.read_bytes(), name, rules)
        except OSError:
            continue
    return findings


# Git integration.
def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def scan_staged(root: Path) -> list[Finding]:
    """Scan the exact content about to be committed, read from the index and not the working tree."""
    rules = load_local_rules(root)
    findings: list[Finding] = []
    for name in _git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines():
        if Path(name).suffix.lower() in SKIP_SUFFIXES or any(part in SKIP_DIRS for part in Path(name).parts):
            continue
        findings += check_path(name)
        try:
            blob = subprocess.run(["git", "-C", str(root), "show", f":{name}"], check=True, capture_output=True).stdout
        except subprocess.CalledProcessError:
            continue
        findings += scan_content(blob, name, rules)
    return findings


def _blob_objects(root: Path, revs: list[str] | None = None) -> dict[str, set[str]]:
    """Every blob in the repository and the paths it was stored under.

    By default that is every object reachable from any ref, including unusual ones such as the local
    snapshot refs of coding tools, plus objects that nothing points to any more but that are still on
    disk. With ``revs`` it is only what those revisions reach, which is what a push publishes.
    """
    objects: dict[str, set[str]] = {}
    for line in _git(root, "rev-list", "--objects", *(revs or ["--all"])).splitlines():
        sha, _, path = line.partition(" ")
        objects.setdefault(sha, set())
        if path:
            objects[sha].add(path)
    try:
        lost = "" if revs else _git(root, "fsck", "--unreachable", "--no-reflogs", "--no-progress", "--no-dangling")
    except subprocess.CalledProcessError:
        lost = ""
    for line in lost.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "unreachable":
            objects.setdefault(parts[2], set())
    return objects


def _read_objects(root: Path, shas: list[str]) -> Iterator[tuple[str, str, bytes]]:
    """(sha, type, content) for each object, read through one long running git process."""
    proc = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None
    try:
        for sha in shas:
            proc.stdin.write(sha.encode() + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3:
                continue  # missing object
            size = int(header[2])
            yield sha, header[1].decode(), proc.stdout.read(size + 1)[:size]
    finally:
        proc.stdin.close()
        proc.wait()


def scan_history(root: Path, revs: list[str] | None = None) -> tuple[list[Finding], dict[str, int]]:
    """Scan everything ever stored: every blob in full, every path, every commit and tag message and identity."""
    rules = load_local_rules(root)
    findings: list[Finding] = []
    objects = _blob_objects(root, revs)
    counts = {"objects": len(objects), "blobs": 0, "commits": 0, "tags": 0, "paths": 0}
    paths = {path for names in objects.values() for path in names}
    counts["paths"] = len(paths)
    for path in sorted(paths):
        findings += check_path(path)
        if any(part in SKIP_DIRS for part in Path(path).parts):
            findings.append(Finding(path, 0, "path that must never be published"))
        findings += scan_text(path, f"path {path}", rules)
    for sha, kind, data in _read_objects(root, sorted(objects)):
        label = sorted(objects[sha])[0] if objects[sha] else "unreferenced"
        where = f"{kind} {sha[:8]} ({label})"
        if kind == "blob":
            counts["blobs"] += 1
            if len(data) > MAX_FILE_BYTES:
                findings.append(Finding(where, 0, "file too large to review"))
                continue
            if Path(label).suffix.lower() in SKIP_SUFFIXES:
                continue
            findings += scan_content(data, where, rules)
        elif kind in ("commit", "tag"):
            counts["commits" if kind == "commit" else "tags"] += 1
            raw = data.decode("utf-8", "replace")
            head, _, message = raw.partition("\n\n")
            identities = "\n".join(line.split(" ", 1)[1] if " " in line else line
                                   for line in head.splitlines() if line.split(" ", 1)[0] in ("author", "committer", "tagger"))
            blanked = "\n".join(_without_noreply_identity(line) for line in identities.splitlines())
            findings += scan_text(blanked + "\n" + message, f"{kind} {sha[:8]} metadata", rules)
    return findings, counts


def _without_noreply_identity(line: str) -> str:
    """An author or committer line with GitHub's private address blanked, since that address is the approved identity."""
    return re.sub(r"<[^<>]*@users\.noreply\.github\.com>", "<>", line)


NOREPLY = "@users.noreply.github.com"


def _without_private_addresses(meta: str) -> str:
    """Blank the author and committer emails when they are GitHub's approved private address.

    ``meta`` is ``name, email, name, email`` on four lines followed by the message.
    """
    parts = (meta.split("\n", 4) + [""] * 5)[:5]
    for index in (1, 3):
        if parts[index].strip().lower().endswith(NOREPLY):
            parts[index] = ""
    return "\n".join(parts)


def scan_outgoing(root: Path, revision_range: str, *, messages_only: bool = False) -> list[Finding]:
    """Scan every commit in a push: added lines, messages and author metadata.

    With ``messages_only`` only the commit message rules are checked, which is what CI does for commits
    that other people wrote: their own addresses are theirs to publish.
    """
    rules = load_local_rules(root)
    findings: list[Finding] = []
    # The range may be several arguments, for example "<sha> --not --remotes" for a new branch.
    for commit in _git(root, "rev-list", *shlex.split(revision_range)).split():
        if messages_only:
            findings += [Finding(f"commit {commit[:8]} message", 1, problem)
                         for problem in check_message(_git(root, "show", "-s", "--format=%B", commit))]
            continue
        meta = _git(root, "show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", commit)
        findings += scan_text(_without_private_addresses(meta), f"commit {commit[:8]} metadata", rules)
        for problem in check_message(_git(root, "show", "-s", "--format=%B", commit)):
            findings.append(Finding(f"commit {commit[:8]} message", 1, problem))
        patch = _git(root, "show", "--format=", "--unified=0", commit)
        added = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
        findings += scan_text(added, f"commit {commit[:8]} content", rules)
    return findings


MAX_MESSAGE_WORDS = 7
CONVENTIONAL_TYPES = ("feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert")
CONVENTIONAL = re.compile(rf"^(?:{'|'.join(CONVENTIONAL_TYPES)}): \S")
AI_NAMES = re.compile(r"(?i)\b(claude|anthropic|copilot|chatgpt|openai|gpt-?\d|gemini|llm|generated by|ai assisted)\b")


def check_message(message: str) -> list[str]:
    """The commit message rules: a conventional ``type: subject``, one short lowercase line, no commas,
    no trailers and no attribution. The seven words include the type."""
    text = message.strip("\n")
    problems: list[str] = []
    if not text.strip():
        return ["empty commit message"]
    lines = text.splitlines()
    if len(lines) != 1:
        problems.append("commit message must be a single line with no body or trailers")
    subject = lines[0]
    if not CONVENTIONAL.match(subject):
        problems.append(f"commit message must look like 'type: subject' with a type from {', '.join(CONVENTIONAL_TYPES)}")
    if len(subject.split()) > MAX_MESSAGE_WORDS:
        problems.append(f"commit message must have at most {MAX_MESSAGE_WORDS} words")
    if subject != subject.lower():
        problems.append("commit message must be entirely lowercase")
    if "," in subject:
        problems.append("commit message must not contain commas")
    if re.search(r"(?i)co-authored-by|signed-off-by", message):
        problems.append("commit message must not contain trailers")
    if AI_NAMES.search(message):
        problems.append("commit message must not contain attribution")
    return problems


def check_identity(root: Path) -> list[Finding]:
    """The configured author must not disclose personal information."""
    findings: list[Finding] = []
    try:
        name = _git(root, "config", "user.name").strip()
        email = _git(root, "config", "user.email").strip()
    except subprocess.CalledProcessError:
        return [Finding("git config", 1, "no git identity configured")]
    if not email:
        findings.append(Finding("git config", 1, "no git email configured"))
    elif not email.lower().endswith("@users.noreply.github.com"):
        findings.append(Finding("git config", 1, "git author email is not a GitHub private address"))
    extra = scan_text(f"{name}\n{email}", "git config", load_local_rules(root))
    if email.lower().endswith("@users.noreply.github.com"):
        # GitHub's private address is the approved identity. It is only acceptable as the author, never in files.
        extra = [f for f in extra if f.rule != "email address"]
    return findings + extra


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".", help="repository root")
    parser.add_argument("--tree", action="store_true", help="scan every file in the working tree")
    parser.add_argument("--staged", action="store_true", help="scan the staged content")
    parser.add_argument("--range", dest="revision_range", help="scan commits in a revision range, for pushes")
    parser.add_argument("--commit-msg", help="validate a commit message file")
    parser.add_argument("--messages-only", action="store_true", help="with --range: check only the commit message rules")
    parser.add_argument("--identity", action="store_true", help="check the configured git author")
    parser.add_argument("--history", action="store_true", help="scan every object ever stored, on every ref")
    parser.add_argument("--revs", nargs="+", help="with --history: only what these revisions reach, as a push would publish")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    findings: list[Finding] = []
    if args.commit_msg:
        message = Path(args.commit_msg).read_text(encoding="utf-8")
        findings += [Finding("commit message", 1, p) for p in check_message(message)]
        findings += scan_text(message, "commit message", load_local_rules(root))
    if args.tree:
        findings += scan_tree(root)
    if args.staged:
        findings += scan_staged(root)
    if args.revision_range:
        findings += scan_outgoing(root, args.revision_range, messages_only=args.messages_only)
    if args.identity:
        findings += check_identity(root)
    if args.history:
        history, counts = scan_history(root, args.revs)
        findings += history
        print("history: " + ", ".join(f"{n} {k}" for k, n in counts.items()), file=sys.stderr)
    if not any((args.commit_msg, args.tree, args.staged, args.revision_range, args.identity, args.history)):
        parser.error("nothing to scan")

    for finding in findings:
        print(finding, file=sys.stderr)
    if findings:
        print(f"\n{len(findings)} finding(s). Nothing was printed beyond the location and rule. Fix or remove the data, "
              "then try again. Do not bypass this check.", file=sys.stderr)
        return 1
    print("scan clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
