"""Regression tests for defects found reviewing `resolve.py` against §6 and §7.

Every case here silently produced a *confident wrong answer* — not a crash, not
a visible gap. That is the failure this project is least able to catch on its
own: a date that resolves to `None` shows as "no date" and a human fixes it,
whereas a date that resolves to the wrong day ships to a real ticket.

The 88 cases in ``test_resolve.py`` all passed while every bug below was live,
which is the point: they were written by the same person who wrote the code and
cover the forms that person thought of.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.resolve import UNRESOLVED, Roster, resolve_due_date

MEETING = date(2026, 8, 4)  # Tuesday. Wed 8-05, Fri 8-07, Mon 8-10, Fri+1 8-14


def due(raw, anchor: date = MEETING):
    return resolve_due_date(raw, anchor).due_date


# ---------------------------------------------------------------------------
# "EOD Friday" resolved to today — the worst of the batch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Friday EOD", date(2026, 8, 7)),
        ("EOD Friday", date(2026, 8, 7)),
        ("by Friday EOD", date(2026, 8, 7)),
        ("Monday EOD", date(2026, 8, 10)),
        ("by end of day Wednesday", date(2026, 8, 5)),
        ("by close of business Friday", date(2026, 8, 7)),
        ("COB Thursday", date(2026, 8, 6)),
        ("end of day next Friday", date(2026, 8, 14)),
    ],
)
def test_end_of_day_plus_a_weekday_uses_the_weekday(raw: str, expected: date):
    """`_rule_end_of_period` ran before `_rule_weekday`, matched the bare "eod"
    branch, and returned the anchor — silently answering "today" for one of the
    commonest ways a deadline is stated out loud."""
    assert due(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("EOD", MEETING),
        ("EOD today", MEETING),
        ("COB", MEETING),
        ("end of day", MEETING),
        ("end of the week", date(2026, 8, 7)),
        ("EOW", date(2026, 8, 7)),
        ("end of next week", date(2026, 8, 14)),
        ("end of the month", date(2026, 8, 31)),
        ("end of the quarter", date(2026, 9, 30)),
    ],
)
def test_the_deferral_does_not_break_bare_period_ends(raw: str, expected: date):
    assert due(raw) == expected


# ---------------------------------------------------------------------------
# Qualifiers were silently dropped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("a week from Friday", date(2026, 8, 14)),
        ("two weeks from Monday", date(2026, 8, 24)),
        ("the Friday after next", date(2026, 8, 21)),
    ],
)
def test_counted_weekday_offsets(raw: str, expected: date):
    """These returned the *coming* weekday, a week or two early."""
    assert due(raw) == expected


@pytest.mark.parametrize(
    "raw", ["early next week", "mid next month", "beginning of next month",
            "the first half of next quarter", "middle of next week"]
)
def test_part_of_a_period_refuses_rather_than_answering_with_its_end(raw: str):
    """These returned the period's *end* — a fortnight late, stated confidently.

    We do not model "early" or "mid", so the honest answer is no date: it shows
    as "no date", stays approvable, and asks the human (§7).
    """
    assert due(raw) is None


# ---------------------------------------------------------------------------
# Dates must never run off the calendar (§7: degrade, never crash)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["in 99999 months", "in 7974 years", "in 3000000 days", "in 500000 weeks",
     "in 999999999 years"],
)
def test_absurd_horizons_return_none_instead_of_raising(raw: str):
    assert due(raw) is None


def test_a_plausible_far_horizon_still_resolves():
    assert due("in 12 months") == date(2027, 8, 4)


@pytest.mark.parametrize("raw", [123, 4.5, True, ["Friday"], {"due": "Friday"}])
def test_resolve_due_date_never_raises_on_a_non_string(raw):
    """The docstring promises this unconditionally, so honour it for callers
    outside the Pydantic-validated pipeline."""
    assert resolve_due_date(raw, MEETING).due_date is None


# ---------------------------------------------------------------------------
# An unknown person must never inherit a colleague's identity
# ---------------------------------------------------------------------------

ROSTER = Roster.from_people(
    [
        {"name": "Priya Sharma", "email": "priya@x.test"},
        {"name": "Raj Menon", "email": "raj@x.test"},
    ]
)


@pytest.mark.parametrize("raw", ["Priya Nair", "Priya Verma", "Raj Kapoor", "Raj Patel"])
def test_a_shared_first_name_with_a_different_surname_is_unresolved(raw: str):
    """The first-name rule read only tokens[0], so "Priya Nair" — not on the
    roster at all — was silently attributed to Priya Sharma, with her email.

    Note the code was previously *more* careful with less information: a bare
    ambiguous "Priya" correctly returned UNRESOLVED.
    """
    result = ROSTER.resolve(raw)
    assert result.resolved == UNRESOLVED
    assert result.rule == "first-name-conflicts-with-surname"
    assert result.email is None


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Priya", "Priya Sharma"),
        ("Priya Sharma", "Priya Sharma"),
        ("Sharma", "Priya Sharma"),
        ("Raj", "Raj Menon"),
    ],
)
def test_genuine_matches_still_resolve(raw: str, expected: str):
    assert ROSTER.resolve(raw).resolved == expected


def test_an_alias_shared_by_two_people_is_unresolved():
    """First names had an ambiguity guard; aliases did not, so the second
    person's alias was silently unreachable and their work misrouted."""
    roster = Roster.from_people(
        [
            {"name": "Priya Sharma", "aliases": ["PS"]},
            {"name": "Preeti Singh", "aliases": ["PS"]},
        ]
    )
    result = roster.resolve("PS")
    assert result.resolved == UNRESOLVED
    assert result.rule == "ambiguous-alias"


def test_one_person_holding_several_aliases_is_not_ambiguous():
    roster = Roster.from_people([{"name": "Priya Sharma", "aliases": ["P", "PS", "Priya"]}])
    for alias in ("P", "PS", "Priya"):
        assert roster.resolve(alias).resolved == "Priya Sharma"


def test_the_same_alias_listed_twice_for_one_person_is_not_ambiguous():
    roster = Roster.from_people([{"name": "Priya Sharma", "aliases": ["PS", "ps", " PS "]}])
    assert roster.resolve("PS").resolved == "Priya Sharma"


# ---------------------------------------------------------------------------
# A malformed roster degrades; it does not crash or invent people
# ---------------------------------------------------------------------------


def test_a_null_name_does_not_become_a_person_called_none():
    """``str(None)`` is "None" — a truthy string — so the row survived the
    empty-name check and became a phantom identity carrying a real email."""
    roster = Roster.from_people(
        [{"name": None, "email": "ghost@x.test"}, {"name": "Priya Sharma"}]
    )
    assert len(roster) == 1
    result = roster.resolve("none")
    assert result.resolved == UNRESOLVED
    assert result.email is None


@pytest.mark.parametrize("name", [None, "", "   ", "none", "null", "N/A", "-"])
def test_placeholder_names_are_skipped(name):
    roster = Roster.from_people([{"name": name}, {"name": "Priya Sharma"}])
    assert len(roster) == 1


@pytest.mark.parametrize(
    "content",
    [
        "{not valid json",
        '{"people": "not a list"}',
        '["Priya", "Raj"]',
        "[1, 2, 3]",
        "null",
        "",
    ],
)
def test_a_malformed_roster_file_degrades_to_empty(tmp_path, content: str):
    """§6: the roster is a file a human uploads, so malformed input is expected.
    Everything resolves to UNRESOLVED and the UI asks for a better roster —
    never a stack trace mid-upload."""
    path = tmp_path / "roster.json"
    path.write_text(content)
    roster = Roster.load(path)
    assert len(roster) == 0
    assert roster.resolve("Priya").resolved == UNRESOLVED


def test_a_roster_with_some_bad_rows_keeps_the_good_ones(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text(
        json.dumps(
            [
                {"name": "Priya Sharma", "aliases": ["Priya"]},
                "a bare string",
                {"name": None},
                {"nome": "typo'd key"},
                {"name": "Raj Menon", "aliases": None},
            ]
        )
    )
    roster = Roster.load(path)
    assert len(roster) == 2
    assert roster.resolve("Priya").resolved == "Priya Sharma"
    assert roster.resolve("Raj Menon").resolved == "Raj Menon"


@pytest.mark.parametrize("raw", [123, 4.5, True, ["Priya"], {"name": "Priya"}])
def test_roster_resolve_never_raises_on_a_non_string(raw):
    assert ROSTER.resolve(raw).resolved == UNRESOLVED
