"""Test session setup.

Temporary files are kept inside the project, under the ignored ``.local`` folder, so that
nothing is scattered across the machine. pytest will not create the parent of its base
temporary directory, and a fresh checkout does not have it yet.
"""

from pathlib import Path

(Path(__file__).resolve().parent / ".local").mkdir(exist_ok=True)
