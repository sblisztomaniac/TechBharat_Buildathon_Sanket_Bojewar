"""Adapter for the gold labels — spec.md §12.

The gold label format is not ours to choose; it arrives at kickoff in whatever
shape the organisers picked. Everything downstream of this file speaks one
shape and one only::

    [{"title": str, "owner": str, "due_date": str | None}, ...]

So when the real gold set lands, this is the only file that changes. It reads
JSON, CSV and markdown tables, and is deliberately generous about key names,
because guessing the exact spelling of "due_date" in advance is not a good use
of buildathon hours.
"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any

# Key spellings seen in the wild, mapped to ours.
_TITLE_KEYS = ("title", "action_item", "action", "task", "item", "summary", "what")
_OWNER_KEYS = ("owner", "assignee", "who", "person", "responsible", "owner_name")
_DUE_KEYS = ("due_date", "due", "deadline", "by", "when", "date", "due_by")


class GoldFormatError(ValueError):
    """The gold file could not be read. Raised loudly — never guessed around."""


def _pick(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """First present, non-empty value among ``keys``, matched case-insensitively."""
    lowered = {str(k).strip().lower().replace(" ", "_"): v for k, v in row.items()}
    for key in keys:
        value = lowered.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _clean_due(value: Any) -> str | None:
    """Normalise the many ways a gold file says 'no deadline'."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in {"", "none", "null", "n/a", "na", "-", "—", "no date", "tbd"}:
        return None
    return text


def _normalise_rows(rows: list[dict[str, Any]], origin: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        title = _pick(row, _TITLE_KEYS)
        if title is None:
            raise GoldFormatError(
                f"{origin}: row {index} has no recognisable title column. "
                f"Saw keys: {sorted(row)}. Add the spelling to _TITLE_KEYS."
            )
        owner = _pick(row, _OWNER_KEYS)
        if owner is None:
            raise GoldFormatError(
                f"{origin}: row {index} ({title!r}) has no recognisable owner column. "
                f"Saw keys: {sorted(row)}. Add the spelling to _OWNER_KEYS."
            )
        items.append(
            {
                "title": str(title).strip(),
                "owner": str(owner).strip(),
                "due_date": _clean_due(_pick(row, _DUE_KEYS)),
            }
        )
    if not items:
        raise GoldFormatError(f"{origin}: parsed zero gold items.")
    return items


def _from_json(text: str, origin: str) -> list[dict[str, Any]]:
    data = json.loads(text)
    if isinstance(data, dict):
        # Tolerate a wrapper object: {"action_items": [...]} or {"items": [...]}.
        for key in ("action_items", "items", "gold", "labels", "actions"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            raise GoldFormatError(
                f"{origin}: top-level object has no list under any of "
                f"action_items/items/gold/labels/actions. Saw keys: {sorted(data)}."
            )
    if not isinstance(data, list):
        raise GoldFormatError(f"{origin}: expected a list of items, got {type(data).__name__}.")
    return _normalise_rows(data, origin)


def _from_csv(text: str, origin: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise GoldFormatError(f"{origin}: CSV has no header row.")
    return _normalise_rows([dict(r) for r in reader], origin)


def _from_markdown(text: str, origin: str) -> list[dict[str, Any]]:
    """Parse the first pipe table in a markdown document."""
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("|")]
    if len(lines) < 3:
        raise GoldFormatError(f"{origin}: no markdown table found (need header, rule, rows).")

    def cells(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    header = cells(lines[0])
    rows = []
    for line in lines[1:]:
        values = cells(line)
        # Skip the |---|---| separator rule.
        if all(set(v) <= set("-: ") for v in values):
            continue
        if len(values) != len(header):
            continue
        rows.append(dict(zip(header, values)))
    return _normalise_rows(rows, origin)


def load_gold(path: str | Path) -> list[dict[str, Any]]:
    """Read gold labels from ``path`` into the canonical shape.

    Dispatches on file extension, then falls back to sniffing content, so a
    ``.txt`` holding JSON still works.
    """
    path = Path(path)
    if not path.exists():
        raise GoldFormatError(
            f"Gold labels not found at {path}. "
            "Point --gold at the labels released at kickoff."
        )
    text = path.read_text(encoding="utf-8")
    origin = path.name
    suffix = path.suffix.lower()

    if suffix == ".json":
        return _from_json(text, origin)
    if suffix == ".csv":
        return _from_csv(text, origin)
    if suffix in {".md", ".markdown"}:
        return _from_markdown(text, origin)

    # Unknown extension — sniff.
    stripped = text.lstrip()
    if stripped.startswith(("[", "{")):
        return _from_json(text, origin)
    if re.search(r"^\s*\|", text, re.MULTILINE):
        return _from_markdown(text, origin)
    return _from_csv(text, origin)
