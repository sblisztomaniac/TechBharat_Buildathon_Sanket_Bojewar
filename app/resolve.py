"""Owner and date resolution — spec.md §6 and §7.

Runs *after* extraction, in Python. The model's job is reading the transcript;
this file's job is turning what it read into identities and calendar dates.
Keeping them apart is what makes both independently testable — a date bug is a
date bug, not a mysterious drop in extraction quality.

Two scored metrics land here: owner accuracy (≥85%) and date resolution (≥90%).
Neither involves an API call, so both are cheap to iterate on.

Nothing here is allowed to raise on bad input. An owner who is not on the
roster resolves to :data:`UNRESOLVED` and a deadline nobody can parse resolves
to ``None`` — loudly visible, never a crash and never a silent drop.
"""

from __future__ import annotations

import calendar
import csv
import io
import json
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

UNRESOLVED = "UNRESOLVED"
"""Sentinel for an owner the roster cannot identify. brief.md must-have #5
requires failing loudly here; §6 disables that item's approve control rather
than dropping it or guessing."""


# ---------------------------------------------------------------------------
# Roster — spec.md §6
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    name: str
    aliases: tuple[str, ...] = ()
    email: str | None = None
    github_username: str | None = None


@dataclass(frozen=True)
class OwnerResolution:
    """The outcome of looking one spoken name up in the roster."""

    raw: str
    resolved: str
    """Full name, or :data:`UNRESOLVED`."""
    email: str | None = None
    github_username: str | None = None
    rule: str = "unresolved"
    """Which matching rule fired — useful in the audit log and when a metric moves."""

    @property
    def is_resolved(self) -> bool:
        return self.resolved != UNRESOLVED


def _norm(text: str | None) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    cleaned = "".join(c if c.isalnum() or c.isspace() else " " for c in (text or "").lower())
    return " ".join(cleaned.split())


class Roster:
    """The people in the meeting, and how to find them from a spoken name.

    Matching order is spec.md §6, strictest first: exact name → alias →
    case-insensitive first name, **only if unambiguous within the roster**.
    That last qualifier is the whole point of building an index rather than
    scanning: "Priya" identifies someone only when there is one Priya.
    """

    def __init__(self, people: Iterable[Person]) -> None:
        self.people: tuple[Person, ...] = tuple(people)

        self._by_name: dict[str, Person] = {}
        self._by_alias: dict[str, Person] = {}
        self._alias_counts: dict[str, int] = {}
        self._first_name_counts: dict[str, int] = {}
        self._by_first_name: dict[str, Person] = {}

        for person in self.people:
            self._by_name.setdefault(_norm(person.name), person)

        # Aliases get the same ambiguity guard as first names. Without it,
        # two people sharing "PS" resolved to whichever was listed first and
        # the other was silently unreachable — the same wrong-desk failure the
        # first-name guard exists to prevent, one rule further down.
        for person in self.people:
            for alias in {_norm(a) for a in person.aliases if _norm(a)}:
                if self._by_alias.get(alias) is not person:
                    self._alias_counts[alias] = self._alias_counts.get(alias, 0) + 1
                self._by_alias.setdefault(alias, person)

        # First-name index counts *people*, not spellings, so someone listed
        # with both "Priya" and "P" does not look like two Priyas.
        for person in self.people:
            tokens = _norm(person.name).split()
            if not tokens:
                continue
            first = tokens[0]
            self._first_name_counts[first] = self._first_name_counts.get(first, 0) + 1
            self._by_first_name.setdefault(first, person)

    def __len__(self) -> int:
        return len(self.people)

    def __bool__(self) -> bool:
        return bool(self.people)

    @property
    def ambiguous_first_names(self) -> frozenset[str]:
        return frozenset(n for n, count in self._first_name_counts.items() if count > 1)

    def resolve(self, owner_raw: str | None) -> OwnerResolution:
        """Map a spoken name onto a person. Never raises."""
        if owner_raw is None:
            raw = ""
        elif isinstance(owner_raw, str):
            raw = owner_raw.strip()
        else:
            # Pydantic types this str, but the docstring promises unconditionally
            # and callers outside the validated pipeline exist. Refuse rather
            # than coerce: str(["Priya"]) normalises to "priya" and would
            # resolve a list to a real person, which is worse than not raising.
            return OwnerResolution(raw=str(owner_raw), resolved=UNRESOLVED, rule="not-a-name")
        key = _norm(raw)

        if not key:
            return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="empty")
        if not self.people:
            # §6: with no roster supplied everything is UNRESOLVED and the UI
            # asks for one. The system degrades; it does not crash.
            return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="no-roster")

        person = self._by_name.get(key)
        if person is not None:
            return self._hit(raw, person, "exact-name")

        person = self._by_alias.get(key)
        if person is not None:
            if self._alias_counts.get(key, 0) > 1:
                return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="ambiguous-alias")
            return self._hit(raw, person, "alias")

        # A generic label the model failed to attribute to anyone.
        if re.fullmatch(r"(speaker|participant|attendee|unknown)\s*\d*", key):
            return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="generic-label")

        tokens = key.split()
        if tokens:
            first = tokens[0]
            count = self._first_name_counts.get(first, 0)
            if count > 1:
                # Two people answer to it, so it identifies nobody. Failing here
                # is the point — a coin flip would put work on the wrong desk.
                return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="ambiguous-first-name")
            if count == 1:
                candidate = self._by_first_name[first]
                # The spoken form must not contradict the person it matched.
                # Checking only tokens[0] resolved "Priya Nair" — someone not on
                # the roster at all — to "Priya Sharma", silently assigning her
                # a stranger's work. Every token said has to belong to that
                # person's name; anything extra means this is someone else.
                if set(tokens) <= set(_norm(candidate.name).split()):
                    return self._hit(raw, candidate, "first-name")
                return OwnerResolution(
                    raw=raw, resolved=UNRESOLVED, rule="first-name-conflicts-with-surname"
                )

        # "Priya S", "Ms Priya Sharma" — the spoken form is a subset of exactly
        # one roster name and matches nobody else.
        spoken = set(tokens)
        subset_hits = [
            p for p in self.people if spoken and spoken <= set(_norm(p.name).split())
        ]
        if len(subset_hits) == 1:
            return self._hit(raw, subset_hits[0], "partial-name")

        return OwnerResolution(raw=raw, resolved=UNRESOLVED, rule="not-on-roster")

    def _hit(self, raw: str, person: Person, rule: str) -> OwnerResolution:
        return OwnerResolution(
            raw=raw,
            resolved=person.name,
            email=person.email,
            github_username=person.github_username,
            rule=rule,
        )

    # -- loading ------------------------------------------------------------

    @classmethod
    def from_people(cls, rows: Sequence[dict[str, Any]]) -> "Roster":
        people = []
        for row in rows:
            if not isinstance(row, dict):
                # A roster of bare strings, or a stray value. Skip rather than
                # crash: §6 says the system degrades when the roster is bad.
                continue
            raw_name = row.get("name")
            if raw_name is None:
                continue  # str(None) is "None", a truthy phantom identity
            name = str(raw_name).strip()
            if not name or name.lower() in {"none", "null", "n/a", "-"}:
                continue
            aliases = row.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [a.strip() for a in aliases.split("|") if a.strip()]
            elif not isinstance(aliases, (list, tuple, set)):
                aliases = []
            people.append(
                Person(
                    name=name,
                    aliases=tuple(
                        str(a).strip() for a in aliases if a is not None and str(a).strip()
                    ),
                    email=(row.get("email") or None),
                    github_username=(row.get("github_username") or None),
                )
            )
        return cls(people)

    @classmethod
    def empty(cls) -> "Roster":
        return cls(())

    @classmethod
    def load(cls, path: str | Path | None) -> "Roster":
        """Read a roster from JSON (canonical) or CSV (fallback), per §6.

        A missing path is not an error — it is the documented degraded mode.
        """
        if path is None:
            return cls.empty()
        path = Path(path)
        if not path.exists():
            return cls.empty()

        # The roster is a file a human uploads, so malformed input is expected
        # rather than exceptional. §6 requires degrading to UNRESOLVED-for-all,
        # which the UI then prompts to fix — never a stack trace mid-upload.
        try:
            text = path.read_text(encoding="utf-8")
            if path.suffix.lower() == ".csv" or not text.lstrip().startswith(("[", "{")):
                rows: Any = list(csv.DictReader(io.StringIO(text)))
            else:
                data = json.loads(text)
                rows = data.get("people", data) if isinstance(data, dict) else data
            if not isinstance(rows, (list, tuple)):
                return cls.empty()
            return cls.from_people(rows)
        except (json.JSONDecodeError, csv.Error, OSError, UnicodeDecodeError, TypeError):
            return cls.empty()


# ---------------------------------------------------------------------------
# Dates — spec.md §7
# ---------------------------------------------------------------------------

WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}

_ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15,
    "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
    "twentieth": 20, "twenty-first": 21, "twenty first": 21,
    "twenty-second": 22, "twenty second": 22, "twenty-third": 23,
    "twenty third": 23, "twenty-fourth": 24, "twenty fourth": 24,
    "twenty-fifth": 25, "twenty fifth": 25, "twenty-sixth": 26,
    "twenty sixth": 26, "twenty-seventh": 27, "twenty seventh": 27,
    "twenty-eighth": 28, "twenty eighth": 28, "twenty-ninth": 29,
    "twenty ninth": 29, "thirtieth": 30, "thirty-first": 31, "thirty first": 31,
}

_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "couple": 2, "few": 3,
}

# Stripped from the front: they mark a deadline but carry no date information.
_LEADING_NOISE = re.compile(
    r"^(?:due|by|before|on|at|no\s+later\s+than|not\s+later\s+than|latest|"
    r"sometime|ideally|target|deadline|until|till|til|the\s+deadline\s+is)\b[\s:,-]*"
)


@dataclass(frozen=True)
class DateResolution:
    raw: str | None
    due_date: date | None
    rule: str
    """Which rule fired, or ``unparsed``. Recorded so a wrong date is traceable
    to the rule that produced it rather than to the model."""

    @property
    def is_resolved(self) -> bool:
        return self.due_date is not None


def _end_of_month(anchor: date) -> date:
    return anchor.replace(day=calendar.monthrange(anchor.year, anchor.month)[1])


def _add_months(anchor: date, months: int) -> date:
    month_index = anchor.month - 1 + months
    year = anchor.year + month_index // 12
    month = month_index % 12 + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _end_of_quarter(anchor: date, quarters_ahead: int = 0) -> date:
    quarter = (anchor.month - 1) // 3 + quarters_ahead
    year = anchor.year + quarter // 4
    last_month = (quarter % 4) * 3 + 3
    return date(year, last_month, calendar.monthrange(year, last_month)[1])


def _weekday_on_or_after(anchor: date, weekday: int, *, include_today: bool) -> date:
    """Next occurrence of ``weekday``, optionally counting the anchor itself."""
    delta = (weekday - anchor.weekday()) % 7
    if delta == 0 and not include_today:
        delta = 7
    return anchor + timedelta(days=delta)


def _day_of_month_on_or_after(anchor: date, day: int) -> date | None:
    """"the 15th" — this month if it is still ahead, otherwise next month."""
    for offset in range(0, 3):
        candidate_month = _add_months(anchor.replace(day=1), offset)
        last = calendar.monthrange(candidate_month.year, candidate_month.month)[1]
        if day > last:
            continue
        candidate = candidate_month.replace(day=day)
        if candidate >= anchor:
            return candidate
    return None


def _count(word: str | None) -> int:
    if not word:
        return 1
    word = word.strip().lower()
    if word.isdigit():
        return int(word)
    return _NUMBER_WORDS.get(word, 1)


# Wrapped in (?:...) at construction. An unwrapped alternation composes
# wrongly the moment it is concatenated with anything — "mon|tue\s+next week"
# binds the suffix to the last branch only.
_WEEKDAY_RE = "(?:" + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + ")"
_MONTH_RE = "(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + ")"
_COUNT_RE_G = r"(\d+|" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + ")"


MAX_HORIZON_DAYS = 366 * 5
"""Beyond five years is not a meeting deadline. Rules that would overflow
``date`` — "in 99999 months" — return None instead of raising, and a date this
far out is far more likely a parse error than a real commitment."""


def _sane(candidate: date | None, anchor: date) -> date | None:
    """Reject a resolved date that cannot be a real deadline."""
    if candidate is None:
        return None
    if candidate < anchor:
        return None
    return candidate if (candidate - anchor).days <= MAX_HORIZON_DAYS else None


def resolve_due_date(raw: str | None, meeting_date: date) -> DateResolution:
    """Turn a spoken deadline into a calendar date, anchored to the meeting.

    Unparseable input returns ``due_date=None`` — shown as "no date" and still
    approvable (§7). Guessing would be worse than admitting ignorance: a wrong
    due date on a real ticket is a missed commitment nobody notices.

    Weekday convention, applied consistently and worth stating because English
    genuinely is ambiguous here:

    * ``Friday`` / ``this Friday`` — the coming Friday, counting today
    * ``next Friday`` / ``Friday next week`` — that same Friday plus a week
    """
    if raw is None:
        return DateResolution(raw, None, "no-deadline-stated")
    if not isinstance(raw, str):
        # Refuse rather than coerce: str({"due": "Friday"}) contains "Friday"
        # and would resolve a dict to a confident date.
        return DateResolution(str(raw), None, "not-a-date")

    text = _norm_date_text(raw)
    if not text:
        return DateResolution(raw, None, "empty")

    for rule in _RULES:
        try:
            result = rule(text, meeting_date)
        except (ValueError, OverflowError):
            # Arithmetic that ran off the end of the calendar — "in 7974 years".
            # No rule is allowed to take the whole resolution down with it.
            continue
        if result is None:
            continue
        candidate = _sane(result[0], meeting_date)
        if candidate is not None:
            return DateResolution(raw, candidate, result[1])
        # The rule matched but produced something impossible. Keep trying the
        # remaining rules rather than returning a date nobody could meet.

    return DateResolution(raw, None, "unparsed")


def _norm_date_text(raw: str) -> str:
    text = raw.strip().lower()
    text = text.replace("’", "'")
    text = re.sub(r"[.,;!?]+$", "", text)
    text = re.sub(r"\s+", " ", text)
    # Collapse multi-word quantities to a digit up front, so the "in N units"
    # rule stays a single pattern instead of growing a branch per phrasing.
    text = re.sub(r"\b(?:a\s+)?couple\s+of\b", "2", text)
    text = re.sub(r"\b(?:a\s+)?couple\b", "2", text)
    text = re.sub(r"\b(?:a\s+)?few\b", "3", text)
    text = re.sub(r"\bfortnight\b", "2 weeks", text)
    previous = None
    while previous != text:
        previous = text
        text = _LEADING_NOISE.sub("", text).strip()
    return text


# -- individual rules, tried in order ---------------------------------------
# Each returns (date, rule_name) or None. Order matters: the most specific
# patterns run first so "end of next week" is not eaten by "next week".


def _rule_iso(text: str, anchor: date):
    match = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if not match:
        return None
    try:
        return date(*(int(g) for g in match.groups())), "iso-date"
    except ValueError:
        return None


def _rule_month_name(text: str, anchor: date):
    """"August 15", "15 August", "the 15th of August"."""
    pattern_md = rf"\b({_MONTH_RE})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b"
    pattern_dm = rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_RE})\b"
    match = re.search(pattern_md, text)
    if match:
        month, day = MONTHS[match.group(1)], int(match.group(2))
    else:
        match = re.search(pattern_dm, text)
        if not match:
            return None
        day, month = int(match.group(1)), MONTHS[match.group(2)]

    for year in (anchor.year, anchor.year + 1):
        if day > calendar.monthrange(year, month)[1]:
            continue
        candidate = date(year, month, day)
        if candidate >= anchor:
            return candidate, "month-name"
    return None


def _rule_end_of_period(text: str, anchor: date):
    match = re.search(
        r"\b(?:end|eod|eow|eom|close|cob)\b(?:\s+of)?(?:\s+the)?\s*"
        r"(this |next |the )?(day|today|week|month|quarter|year|sprint)?\b",
        text,
    )
    if not match:
        return None
    modifier = (match.group(1) or "").strip()
    period = match.group(2)
    ahead = 1 if modifier == "next" else 0

    if period in (None, "day", "today"):
        # Bare "EOD"/"COB", or "end of day" with nothing after it.
        if re.search(r"\b(eow)\b", text):
            period = "week"
        elif re.search(r"\b(eom)\b", text):
            period = "month"
        elif re.search(rf"\b{_WEEKDAY_RE}\b", text):
            # "EOD Friday", "by end of day Wednesday", "Friday EOD" — the
            # deadline is the named day, and "end of day" only says *when* on
            # that day. Returning the anchor here would silently answer "today"
            # for one of the commonest ways people state a deadline out loud,
            # so defer and let the weekday rule handle it.
            return None
        else:
            return anchor + timedelta(days=7 * ahead), "end-of-day"

    if period == "week":
        friday = _weekday_on_or_after(anchor, WEEKDAYS["friday"], include_today=True)
        return friday + timedelta(days=7 * ahead), "end-of-week"
    if period == "month":
        return _end_of_month(_add_months(anchor, ahead)), "end-of-month"
    if period == "quarter":
        return _end_of_quarter(anchor, ahead), "end-of-quarter"
    if period == "year":
        return date(anchor.year + ahead, 12, 31), "end-of-year"
    if period == "sprint":
        # No sprint calendar exists; refusing beats inventing one.
        return None
    return None


def _rule_named_day(text: str, anchor: date):
    # Longest form first: "day after tomorrow" contains "tomorrow".
    if re.search(r"\bday after tomorrow\b", text):
        return anchor + timedelta(days=2), "day-after-tomorrow"
    if re.search(r"\btomorrow\b", text):
        return anchor + timedelta(days=1), "tomorrow"
    if re.search(r"\b(today|tonight|end of play)\b", text):
        return anchor, "today"
    # "asap", "now", "immediately" are urgency, not dates. Treating them as
    # today invents a deadline nobody agreed to; §8 has priority for urgency.
    return None


def _rule_weekday(text: str, anchor: date):
    match = re.search(rf"\b(this|next|coming|following)?\s*({_WEEKDAY_RE})\b", text)
    if not match:
        return None
    weekday = WEEKDAYS[match.group(2)]
    modifier = (match.group(1) or "").strip()

    # "a week from Friday" and "the Friday after next" both name a weekday and
    # then move it. Silently ignoring the qualifier produced a confident date a
    # week or two early — worse than admitting the phrasing is unhandled.
    # Counted from the coming occurrence of that weekday: "a week from Friday"
    # is the Friday after the next one.
    weeks_out, label = 0, ""
    n_weeks = re.search(
        rf"\b(?:({_COUNT_RE_G})\s+weeks?)\s+(?:from|after)\s+(?:this\s+|next\s+)?{_WEEKDAY_RE}\b",
        text,
    )
    if n_weeks:
        weeks_out, label = _count(n_weeks.group(1)), "week-from-weekday"
    elif re.search(rf"\b{_WEEKDAY_RE}\s+after\s+next\b", text):
        weeks_out, label = 2, "weekday-after-next"

    if weeks_out:
        base = _weekday_on_or_after(anchor, weekday, include_today=False)
        return base + timedelta(weeks=weeks_out), label
    next_week = bool(re.search(rf"\b{_WEEKDAY_RE}\b\s+next week", text)) or modifier in (
        "next",
        "following",
    )

    base = _weekday_on_or_after(anchor, weekday, include_today=True)
    if next_week:
        return base + timedelta(days=7), "next-weekday"
    if modifier in ("this", "coming"):
        return base, "this-weekday"
    # Bare weekday: the next one that has not happened yet. Saying "Monday" on
    # a Monday means the Monday ahead, not the meeting itself.
    return _weekday_on_or_after(anchor, weekday, include_today=False), "bare-weekday"


def _rule_in_n(text: str, anchor: date):
    match = re.search(
        rf"\b(?:in|within|after)\s+{_COUNT_RE_G}\s+(?:of\s+)?(day|week|month|year)s?\b", text
    )
    if not match:
        return None
    n = _count(match.group(1))
    unit = match.group(2)
    if unit == "day":
        return anchor + timedelta(days=n), "in-n-days"
    if unit == "week":
        return anchor + timedelta(weeks=n), "in-n-weeks"
    if unit == "month":
        return _add_months(anchor, n), "in-n-months"
    return _add_months(anchor, 12 * n), "in-n-years"


def _rule_next_period(text: str, anchor: date):
    match = re.search(r"\b(this|next)\s+(week|month|quarter|year)\b", text)
    if not match:
        return None

    # "early next week", "mid next month", "beginning of next month" name a
    # part of the period, not the whole of it. This rule answers with the
    # period's *end*, so applying it to those would be confidently a fortnight
    # late. Refuse and let it fall through to `unparsed`, which shows as
    # "no date" and asks the human — the honest outcome for a phrase we do not
    # actually model.
    if re.search(
        r"\b(early|earlier|beginning|start|middle|mid|first half|second half)\b", text
    ):
        return None

    ahead = 1 if match.group(1) == "next" else 0
    period = match.group(2)
    if period == "week":
        # A bare "next week" is a week, not a day; its Friday is the useful
        # commitment date and matches how "end of next week" resolves.
        friday = _weekday_on_or_after(anchor, WEEKDAYS["friday"], include_today=True)
        return friday + timedelta(days=7 * ahead), "next-week"
    if period == "month":
        return _end_of_month(_add_months(anchor, ahead)), "next-month"
    if period == "quarter":
        return _end_of_quarter(anchor, ahead), "next-quarter"
    return date(anchor.year + ahead, 12, 31), "next-year"


def _rule_day_of_month(text: str, anchor: date):
    """"the 15th", "the fifteenth"."""
    match = re.search(r"\bthe\s+(\d{1,2})(?:st|nd|rd|th)\b", text) or re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)\b", text
    )
    if match:
        day = int(match.group(1))
    else:
        words = "|".join(sorted(_ORDINAL_WORDS, key=len, reverse=True))
        # Not followed by a period word: "the first half of next quarter" and
        # "the second week" name a portion of a period, not the 1st or the 2nd.
        match = re.search(
            rf"\bthe\s+({words})\b(?!\s+(?:half|quarter|week|month|year|part))", text
        )
        if not match:
            return None
        day = _ORDINAL_WORDS[match.group(1)]
    if not 1 <= day <= 31:
        return None
    resolved = _day_of_month_on_or_after(anchor, day)
    return (resolved, "day-of-month") if resolved else None


_RULES = (
    _rule_iso,
    _rule_month_name,
    _rule_end_of_period,
    _rule_named_day,
    _rule_in_n,
    _rule_weekday,
    _rule_next_period,
    _rule_day_of_month,
)


# ---------------------------------------------------------------------------
# Applying resolution to a record
# ---------------------------------------------------------------------------


def resolve_record(record, roster: Roster, meeting_date: date):
    """Attach ``owner_resolved`` and ``due_date`` to every item in a record.

    Returns a :class:`app.models.ResolvedRecord`. Imported lazily so that
    ``resolve.py`` stays importable from tests without dragging the model
    layer in.
    """
    from app.models import ResolvedItem, ResolvedRecord

    resolved_items = []
    for item in record.action_items:
        owner = roster.resolve(item.owner_raw)
        due = resolve_due_date(item.due_date_raw, meeting_date)
        resolved_items.append(
            ResolvedItem(
                **item.model_dump(),
                owner_resolved=owner.resolved,
                owner_email=owner.email,
                owner_github=owner.github_username,
                owner_rule=owner.rule,
                due_date=due.due_date,
                date_rule=due.rule,
            )
        )
    return ResolvedRecord(
        executive_summary=record.executive_summary,
        decisions=record.decisions,
        open_questions=record.open_questions,
        risks=record.risks,
        action_items=resolved_items,
    )
