"""Guard: no real credential may sit in a tracked file.

`.env.example` is committed and `.env` is not, and the two look almost
identical — which is exactly how a key ends up in the wrong one. This test is
the cheap mechanical check that catches it before a push does.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Prefixes that are unambiguously live credentials, not placeholders.
SECRET_PATTERNS = [
    ("GitHub PAT", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained PAT", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("Google API key", re.compile(r"AIza[A-Za-z0-9_\-]{30,}")),
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI API key", re.compile(r"sk-[A-Za-z0-9]{40,}")),
]

# Text files git tracks are the ones a push would publish.
TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".example", ".sh"}


def tracked_text_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    paths = []
    for name in result.stdout.split("\0"):
        if not name:
            continue
        path = REPO_ROOT / name
        if path.suffix.lower() in TEXT_SUFFIXES or path.name.startswith(".env"):
            paths.append(path)
    return paths


def test_no_live_credentials_in_tracked_files():
    offenders = []
    for path in tracked_text_files():
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(content):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: looks like a {label}")
    assert not offenders, (
        "Live credentials found in tracked files:\n  "
        + "\n  ".join(offenders)
        + "\n\nMove them to .env (gitignored) and revoke the exposed credential."
    )


def test_env_example_keys_are_empty():
    """Every secret-bearing variable in the template ships blank."""
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    secret_vars = ["GEMINI_API_KEY", "GITHUB_TOKEN", "GITHUB_REPO"]
    filled = [
        var
        for var in secret_vars
        if (match := re.search(rf"^{var}=(.*)$", example, re.M)) and match.group(1).strip()
    ]
    assert not filled, (
        f"{filled} have values in the tracked .env.example. "
        "That file is a template — real values belong in .env."
    )


def test_env_is_gitignored():
    result = subprocess.run(
        ["git", "check-ignore", ".env"], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, ".env is not gitignored"


@pytest.mark.parametrize("db_glob", ["*.db", "*.sqlite3"])
def test_databases_are_gitignored(db_glob):
    tracked = subprocess.run(
        ["git", "ls-files", db_glob], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert not tracked.stdout.strip(), f"{db_glob} files are tracked: {tracked.stdout}"
