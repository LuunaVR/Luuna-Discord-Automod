import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BINARY = (".png", ".gif", ".jpg", ".ico")


def publishable_files():
    out = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True, text=True, check=True,
    ).stdout
    return [ROOT / name for name in out.splitlines() if name and not name.endswith(BINARY) and (ROOT / name).is_file()]


FILES = publishable_files()


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_text_files_use_unix_line_endings_and_end_with_a_newline(path):
    data = path.read_bytes()
    assert b"\r" not in data, "contains a carriage return: shell scripts and units must never gain one"
    assert not data or data.endswith(b"\n"), "does not end with a newline"
