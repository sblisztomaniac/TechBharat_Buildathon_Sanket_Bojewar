"""``python -m app`` — the web app on :8000. spec.md §14.

A judge runs this locally after ``pip install -r requirements.txt``. With
``DRY_RUN=true`` and no GitHub token the whole flow still works end to end,
which is the point: the review screen, the approval gate and the audit log are
all demonstrable with a single Gemini key.
"""

from __future__ import annotations

import os
import sys

from app import config


def main() -> int:
    import uvicorn

    config.load_env()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))

    mode = "DRY RUN — nothing will be created" if config.dry_run() else "LIVE"
    repo = config.github_repo() or "(GITHUB_REPO unset)"
    print(f"Agentic AI Meeting Assistant  ·  {mode}  ·  target {repo}")
    print(f"http://{host}:{port}")
    if not config.dry_run() and config.live_credentials_missing():
        print(
            f"  ⚠ DRY_RUN=false but {', '.join(config.live_credentials_missing())} "
            f"unset — approvals will be recorded and creation will fail."
        )

    uvicorn.run("app.web:app", host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
