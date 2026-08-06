"""Environment settings — spec.md §10, §14.

One place that reads ``.env``, so that "is this a dry run?" has exactly one
answer and the web layer never has to parse a boolean out of a string itself.

``DRY_RUN`` defaults to **true**. A missing or misspelled variable therefore
fails toward creating nothing, which is the right direction for the one metric
with no partial credit (brief.md §B.3, *unapproved actions: exactly zero*).
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FALSEY = {"0", "false", "no", "off"}
"""Only the *off* values are enumerated, deliberately. ``dry_run()`` treats
everything else — including a typo, and including unset — as on."""


def load_env() -> None:
    """Read ``.env`` if python-dotenv is installed. Real env vars always win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(REPO_ROOT / ".env", override=False)


def dry_run() -> bool:
    """Whether side effects are simulated. Anything unrecognised means yes."""
    load_env()
    value = (os.environ.get("DRY_RUN") or "").strip().lower()
    return value not in FALSEY


def github_repo() -> str | None:
    load_env()
    return (os.environ.get("GITHUB_REPO") or "").strip() or None


def github_token() -> str | None:
    load_env()
    return (os.environ.get("GITHUB_TOKEN") or "").strip() or None


def live_credentials_missing() -> list[str]:
    """Which variables a live (non-dry) run still needs. Empty when ready."""
    missing = []
    if not github_token():
        missing.append("GITHUB_TOKEN")
    if not github_repo():
        missing.append("GITHUB_REPO")
    return missing


def uploads_dir() -> Path:
    """Where uploaded transcripts land so a background thread can re-read them."""
    path = Path(os.environ.get("UPLOADS_DIR", REPO_ROOT / ".uploads"))
    if not path.is_absolute():
        path = REPO_ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path
