"""Owner and date resolution — spec.md §6, §7, and §13 tests 1 and 2.

Date resolution is a scored metric (≥90%), and it is pure Python with no API
call, so it is worth testing exhaustively rather than sampling. The anchor is
**Tuesday 4 August 2026** throughout — mid-week on purpose, because a Monday or
Friday anchor hides off-by-one errors in the weekday rules.

    Aug 2026   Mon  3   Tue  4 ← meeting   Wed  5   Thu  6   Fri  7
               Mon 10   Tue 11            Wed 12   Thu 13   Fri 14
               Mon 17   Tue 18            Wed 19   Thu 20   Fri 21
"""

from __future__ import annotations

from datetime import date

import pytest

from app.resolve import (
    UNRESOLVED,
    Person,
    Roster,
    resolve_due_date,
)

MEETING = date(2026, 8, 4)  # a Tuesday


def due(raw: str | None, anchor: date = MEETING) -> date | None:
    return resolve_due_date(raw, anchor).due_date


# ---------------------------------------------------------------------------
# §13 test 1 — every supported relative form (spec.md §7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        # The forms §7 names explicitly.
        ("next Friday", date(2026, 8, 14)),
        ("end of the quarter", date(2026, 9, 30)),
        ("EOD", MEETING),
        ("tomorrow", date(2026, 8, 5)),
        ("in two weeks", date(2026, 8, 18)),
        ("by the 15th", date(2026, 8, 15)),
        ("Monday", date(2026, 8, 10)),  # bare weekday
    ],
)
def test_the_forms_the_spec_names_explicitly(raw: str, expected: date):
    assert due(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        # Every relative form seeded into the gold transcript.
        ("EOD today", MEETING),
        ("this Friday", date(2026, 8, 7)),
        ("Tuesday next week", date(2026, 8, 11)),
        ("Thursday next week", date(2026, 8, 13)),
        ("by the fifteenth", date(2026, 8, 15)),
        ("end of the month", date(2026, 8, 31)),
        ("end of quarter", date(2026, 9, 30)),
    ],
)
def test_every_form_in_the_gold_transcript(raw: str, expected: date):
    assert due(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("today", MEETING),
        ("tonight", MEETING),
        ("COB", MEETING),
        ("end of day", MEETING),
        ("the day after tomorrow", date(2026, 8, 6)),
        ("end of the week", date(2026, 8, 7)),
        ("EOW", date(2026, 8, 7)),
        ("end of next week", date(2026, 8, 14)),
        ("next week", date(2026, 8, 14)),
        ("end of the year", date(2026, 12, 31)),
        ("next month", date(2026, 9, 30)),
        ("next quarter", date(2026, 12, 31)),
        ("in three days", date(2026, 8, 7)),
        ("in a week", date(2026, 8, 11)),
        ("in 10 days", date(2026, 8, 14)),
        ("in two months", date(2026, 10, 4)),
        ("in a couple of weeks", date(2026, 8, 18)),
    ],
)
def test_further_relative_forms(raw: str, expected: date):
    assert due(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-09-01", date(2026, 9, 1)),
        ("August 15", date(2026, 8, 15)),
        ("Aug 15", date(2026, 8, 15)),
        ("15 August", date(2026, 8, 15)),
        ("the 15th of August", date(2026, 8, 15)),
        ("September 3", date(2026, 9, 3)),
    ],
)
def test_absolute_dates(raw: str, expected: date):
    assert due(raw) == expected


@pytest.mark.parametrize(
    "prefix",
    ["by ", "before ", "due ", "no later than ", "on ", "by the deadline is ", "  BY  "],
)
def test_leading_deadline_words_are_stripped(prefix: str):
    """"by next Friday" and "next Friday" are the same deadline."""
    assert due(f"{prefix}next Friday") == date(2026, 8, 14)


# ---------------------------------------------------------------------------
# The weekday convention, stated once and applied consistently
# ---------------------------------------------------------------------------


def test_this_weekday_is_the_coming_one():
    assert due("this Thursday") == date(2026, 8, 6)


def test_next_weekday_is_a_week_past_the_coming_one():
    assert due("next Thursday") == date(2026, 8, 13)


def test_weekday_next_week_matches_next_weekday():
    assert due("Thursday next week") == due("next Thursday")


def test_a_bare_weekday_naming_today_means_the_one_ahead():
    """Committing to "Tuesday" during Tuesday's meeting means next Tuesday."""
    assert due("Tuesday") == date(2026, 8, 11)


def test_this_weekday_naming_today_means_today():
    assert due("this Tuesday") == MEETING


def test_the_convention_holds_from_a_friday_anchor():
    friday = date(2026, 8, 7)
    assert resolve_due_date("this Friday", friday).due_date == friday
    assert resolve_due_date("next Friday", friday).due_date == date(2026, 8, 14)
    assert resolve_due_date("Friday", friday).due_date == date(2026, 8, 14)


# ---------------------------------------------------------------------------
# Period ends land on real calendar boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "anchor, expected",
    [
        (date(2026, 1, 15), date(2026, 3, 31)),   # Q1
        (date(2026, 5, 2), date(2026, 6, 30)),    # Q2
        (date(2026, 8, 4), date(2026, 9, 30)),    # Q3
        (date(2026, 11, 30), date(2026, 12, 31)), # Q4
    ],
)
def test_end_of_quarter_from_each_quarter(anchor: date, expected: date):
    assert resolve_due_date("end of the quarter", anchor).due_date == expected


def test_end_of_quarter_from_q4_rolls_into_the_next_year():
    assert resolve_due_date("end of next quarter", date(2026, 11, 30)).due_date == date(
        2027, 3, 31
    )


@pytest.mark.parametrize(
    "anchor, expected",
    [
        (date(2026, 2, 3), date(2026, 2, 28)),   # non-leap February
        (date(2028, 2, 3), date(2028, 2, 29)),   # leap February
        (date(2026, 4, 10), date(2026, 4, 30)),  # 30-day month
        (date(2026, 12, 1), date(2026, 12, 31)), # year end
    ],
)
def test_end_of_month_respects_month_length(anchor: date, expected: date):
    assert resolve_due_date("end of the month", anchor).due_date == expected


def test_day_of_month_rolls_forward_when_it_has_passed():
    """The 3rd, said on the 4th, is next month's 3rd — not one already gone."""
    assert due("the 3rd") == date(2026, 9, 3)


def test_day_of_month_skips_a_month_that_is_too_short():
    assert resolve_due_date("the 31st", date(2026, 2, 5)).due_date == date(2026, 3, 31)


def test_a_month_name_already_past_rolls_to_next_year():
    assert resolve_due_date("January 10", date(2026, 8, 4)).due_date == date(2027, 1, 10)


# ---------------------------------------------------------------------------
# Unresolvable input degrades, never crashes (§7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [None, "", "   ", "soon", "when we get to it", "ASAP-ish", "eventually",
     "before the launch", "next sprint", "TBD", "🙂"],
)
def test_unresolvable_deadlines_return_none_rather_than_a_guess(raw):
    """A wrong due date on a real ticket is a missed commitment nobody notices."""
    result = resolve_due_date(raw, MEETING)
    assert result.due_date is None
    assert result.rule in {"no-deadline-stated", "empty", "unparsed"}


def test_no_deadline_stated_is_distinguishable_from_unparseable():
    assert resolve_due_date(None, MEETING).rule == "no-deadline-stated"
    assert resolve_due_date("sometime after the thing", MEETING).rule == "unparsed"


def test_every_resolution_records_the_rule_that_fired():
    assert resolve_due_date("next Friday", MEETING).rule == "next-weekday"
    assert resolve_due_date("end of the quarter", MEETING).rule == "end-of-quarter"
    assert resolve_due_date("tomorrow", MEETING).rule == "tomorrow"


def test_resolved_dates_are_never_before_the_meeting():
    """A deadline in the past is always a resolution bug."""
    forms = [
        "next Friday", "this Friday", "Monday", "tomorrow", "EOD", "in two weeks",
        "by the 15th", "end of the month", "end of the quarter", "the 3rd",
        "August 15", "next week", "next month", "Tuesday next week",
    ]
    for raw in forms:
        resolved = due(raw)
        assert resolved is not None and resolved >= MEETING, raw


# ---------------------------------------------------------------------------
# Owner resolution — spec.md §6
# ---------------------------------------------------------------------------

ROSTER = Roster.from_people(
    [
        {"name": "Priya Sharma", "aliases": ["Priya", "P"],
         "email": "priya@examplepay.test", "github_username": "priyash"},
        {"name": "Raj Menon", "aliases": ["Raj"],
         "email": "raj@examplepay.test", "github_username": "rajmenon"},
        {"name": "Meera Krishnan", "aliases": ["Meera", "Speaker 5"],
         "email": "meera@examplepay.test", "github_username": "meerak"},
    ]
)


@pytest.mark.parametrize(
    "raw, expected, rule",
    [
        ("Priya Sharma", "Priya Sharma", "exact-name"),
        ("priya sharma", "Priya Sharma", "exact-name"),
        ("  PRIYA SHARMA  ", "Priya Sharma", "exact-name"),
        ("Priya", "Priya Sharma", "alias"),
        ("P", "Priya Sharma", "alias"),
        ("Speaker 5", "Meera Krishnan", "alias"),
        ("Raj", "Raj Menon", "alias"),
    ],
)
def test_matching_order_exact_then_alias(raw: str, expected: str, rule: str):
    result = ROSTER.resolve(raw)
    assert result.resolved == expected
    assert result.rule == rule


def test_a_resolved_owner_carries_email_and_github_handle():
    result = ROSTER.resolve("Priya")
    assert result.email == "priya@examplepay.test"
    assert result.github_username == "priyash"
    assert result.is_resolved


def test_an_unambiguous_first_name_resolves():
    roster = Roster.from_people([{"name": "Ananya Iyer"}, {"name": "Raj Menon"}])
    assert roster.resolve("Ananya").rule == "first-name"
    assert roster.resolve("Ananya").resolved == "Ananya Iyer"


def test_an_ambiguous_first_name_fails_loudly_rather_than_guessing():
    """§6: first-name matching only when unambiguous within the roster.

    A coin flip here puts real work on the wrong person's desk.
    """
    roster = Roster.from_people([{"name": "Priya Sharma"}, {"name": "Priya Nair"}])
    result = roster.resolve("Priya")
    assert result.resolved == UNRESOLVED
    assert result.rule == "ambiguous-first-name"
    assert roster.ambiguous_first_names == frozenset({"priya"})


def test_an_alias_beats_an_ambiguous_first_name():
    """An explicit alias is a stated fact; a first name is an inference."""
    roster = Roster.from_people(
        [{"name": "Priya Sharma", "aliases": ["Priya"]}, {"name": "Priya Nair"}]
    )
    assert roster.resolve("Priya").resolved == "Priya Sharma"


def test_a_partial_name_matching_exactly_one_person_resolves():
    assert ROSTER.resolve("Sharma").resolved == "Priya Sharma"


# --- the loud failure the brief requires (must-have #5) --------------------


def test_an_owner_absent_from_the_roster_is_unresolved_not_a_crash():
    """brief.md must-have #5: "must fail loudly when it cannot"."""
    result = ROSTER.resolve("Vikram")
    assert result.resolved == UNRESOLVED
    assert result.rule == "not-on-roster"
    assert result.email is None
    assert result.raw == "Vikram"  # what was said is preserved, never dropped


@pytest.mark.parametrize("raw", ["Speaker 2", "Speaker 12", "participant 3", "unknown"])
def test_an_unattributed_generic_label_is_unresolved(raw: str):
    assert ROSTER.resolve(raw).resolved == UNRESOLVED


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_an_empty_owner_is_unresolved_not_a_crash(raw):
    assert ROSTER.resolve(raw).resolved == UNRESOLVED


def test_with_no_roster_everything_is_unresolved_and_nothing_raises():
    """§6: the system degrades rather than crashing."""
    empty = Roster.empty()
    assert not empty
    for name in ("Priya", "Raj", "anyone at all"):
        result = empty.resolve(name)
        assert result.resolved == UNRESOLVED
        assert result.rule == "no-roster"


# --- loading ---------------------------------------------------------------


def test_roster_loads_from_json(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text(
        '[{"name": "Priya Sharma", "aliases": ["Priya"], '
        '"email": "p@x.test", "github_username": "priyash"}]'
    )
    roster = Roster.load(path)
    assert roster.resolve("Priya").resolved == "Priya Sharma"
    assert roster.resolve("Priya").github_username == "priyash"


def test_roster_loads_from_csv_with_pipe_separated_aliases(tmp_path):
    """§6's stated CSV fallback shape."""
    path = tmp_path / "roster.csv"
    path.write_text(
        "name,aliases,email,github_username\n"
        "Priya Sharma,Priya|P,priya@example.com,priyash\n"
    )
    roster = Roster.load(path)
    assert roster.resolve("P").resolved == "Priya Sharma"
    assert roster.resolve("Priya").email == "priya@example.com"


def test_a_missing_roster_file_is_the_degraded_mode_not_an_error(tmp_path):
    roster = Roster.load(tmp_path / "nope.json")
    assert len(roster) == 0
    assert roster.resolve("Priya").resolved == UNRESOLVED


def test_roster_load_of_none_is_empty():
    assert len(Roster.load(None)) == 0
