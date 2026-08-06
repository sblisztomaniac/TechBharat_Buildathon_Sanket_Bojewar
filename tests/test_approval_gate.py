"""The approval gate — spec.md §13 test 4, and §5's three layers.

**Only layer 2 is testable today.** ``github.py`` and the approval handler are
Phase 3, so the runtime checks on ``create_issue`` — rejecting an
``ApprovedItem`` whose ``audit_id`` is missing, whose row's action is not
``approved``, or whose ``item_id`` does not match the payload — have nothing to
run against yet. Those tests get written alongside that code.

What *is* testable now is the import boundary, and it is worth having early
precisely because it currently passes vacuously: no module imports ``github``
because none exists. Writing it now means the day ``github.py`` lands, the very
first module that reaches for it outside the approval handler fails the suite —
rather than the drift being noticed at demo time, against the one metric
(brief.md §B.3, "unapproved actions: exactly zero") that has no partial credit.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

APPROVAL_HANDLER = "app/approval.py"
"""The one module allowed to import ``github`` (spec.md §5). Phase 3 creates it."""

GITHUB_MODULE = "app/github.py"


def python_files() -> list[Path]:
    return [
        path
        for path in REPO_ROOT.rglob("*.py")
        if ".venv" not in path.parts and "__pycache__" not in path.parts
    ]


def imports_github(path: Path) -> bool:
    """Whether this module imports the project's own ``github`` module.

    Parsed rather than grepped, so a mention in a docstring or a comment — this
    file is full of them — does not trip the check.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in ("app.github", "github") or module.endswith(".github"):
                return True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("app.github", "github"):
                    return True
    return False


def test_only_the_approval_handler_imports_github():
    """spec.md §5 layer 2: catches drift at commit time, not at runtime.

    Passes vacuously until Phase 3. That is the point — it is a tripwire laid
    before the thing it guards exists.
    """
    offenders = sorted(
        str(path.relative_to(REPO_ROOT))
        for path in python_files()
        if imports_github(path)
        and str(path.relative_to(REPO_ROOT)) not in (APPROVAL_HANDLER, GITHUB_MODULE)
    )
    assert not offenders, (
        "These modules import the GitHub client directly, bypassing the approval "
        f"gate: {offenders}. Only {APPROVAL_HANDLER} may import it (spec.md §5)."
    )


def test_nothing_outside_the_approval_handler_calls_create_issue():
    """A direct call is the same bypass as a direct import, one layer down."""
    offenders = []
    for path in python_files():
        relative = str(path.relative_to(REPO_ROOT))
        if relative in (APPROVAL_HANDLER, GITHUB_MODULE) or relative.startswith("tests/"):
            continue
        source = path.read_text(encoding="utf-8")
        # Strip docstrings and comments so prose about the gate does not trip it.
        code = re.sub(r'"""(?:.|\n)*?"""', "", source)
        code = re.sub(r"#.*", "", code)
        if re.search(r"\bcreate_issue\s*\(", code):
            offenders.append(relative)
    assert not offenders, f"create_issue() called outside the approval handler: {offenders}"


def test_no_module_reaches_the_github_api_by_url():
    """The seam is the module, not the transport — a raw HTTP call to the API
    would satisfy both checks above while creating an issue anyway."""
    offenders = []
    for path in python_files():
        relative = str(path.relative_to(REPO_ROOT))
        if relative in (APPROVAL_HANDLER, GITHUB_MODULE) or relative.startswith("tests/"):
            continue
        source = re.sub(r'"""(?:.|\n)*?"""', "", path.read_text(encoding="utf-8"))
        source = re.sub(r"#.*", "", source)
        if "api.github.com" in source:
            offenders.append(relative)
    assert not offenders, f"GitHub API reached directly, outside the gate: {offenders}"


@pytest.mark.skipif(
    (REPO_ROOT / GITHUB_MODULE).exists(),
    reason="github.py exists — the Phase 3 runtime-gate tests supersede this",
)
def test_the_runtime_gate_tests_are_still_owed():
    """A standing reminder, not a real assertion.

    spec.md §13 test 4 has three runtime clauses that cannot be written until
    ``create_issue`` exists. This test disappears the moment ``github.py``
    lands, at which point those three must replace it.
    """
    assert not (REPO_ROOT / GITHUB_MODULE).exists()
