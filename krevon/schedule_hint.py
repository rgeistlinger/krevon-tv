"""Schedule hints: folder names that limit when the clips inside may air.

A clip in ".../December/" airs only in December, one in
".../December 1 - December 25/" only in that stretch of the year, one in
".../prime/" only in the hours main_config's day_parts gives "prime", and
so on. A bump in ".../pre/" or ".../post/" is placed before or after the
break instead. MediaProcessor reads the folder names while building a
catalog; the scheduler asks each hint ``hint(when)`` before using a clip.

Each hint's ``toJSON()`` is stored in catalog_entries.hints and read back
by CatalogEntry.from_db_row, so its keys (and their order) are a stored
format: {"type": <kind>, <key>: <the folder name>}.
"""
from __future__ import annotations

import re
from datetime import datetime

from krevon.timings import DAYS, MONTHS
# The module, not the class: station_manager imports modules that import
# this one, and the day parts are looked up only when a hint is used.
from krevon import station_manager


class _FolderHint:
    """What every hint shares: the folder name it came from, kept in the
    attribute named by ``_holder``, and its stored form."""

    _kind = ""      # the stored "type"
    _key = ""       # the stored key that holds the folder name
    _holder = ""    # the attribute that holds it

    def __init__(self, name: str):
        setattr(self, self._holder, name)
        self.type = self._kind

    def toJSON(self) -> dict:
        return {"type": self.type, self._key: getattr(self, self._holder)}


def _day_parts() -> dict:
    return station_manager.StationManager().get_day_parts()


class DayofWeekHint(_FolderHint):
    """A weekday folder: "monday" … "sunday", in small letters."""

    _kind, _key, _holder = "day_of_week", "day", "day_name"

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        return to_test in DAYS

    def hint(self, when: datetime) -> bool:
        return self.day_name == when.strftime("%A").lower()


class DayPartHint(_FolderHint):
    """A folder named after one of main_config's day_parts."""

    _kind, _key, _holder = "day_part", "part", "part_name"

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        return to_test in _day_parts()

    def hint(self, when: datetime) -> bool:
        return when.hour in _day_parts()[self.part_name]

    def __str__(self) -> str:
        return self.part_name


class BumpHint(_FolderHint):
    """Where a bump goes in a break: "pre" (before) or "post" (after).
    It says nothing about the time, so it never stops a bump airing."""

    pre, post = "pre", "post"
    _kind, _key, _holder = "bump", "where", "where"

    def __init__(self, where: str = "pre"):
        super().__init__(where)

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        return to_test in (BumpHint.pre, BumpHint.post)

    def hint(self, when: datetime) -> bool:
        return True

    def __str__(self) -> str:
        return "bump:" + self.where


_MONTH_NUMBERS = {name: number for number, name in enumerate(MONTHS, start=1)}


class MonthHint(_FolderHint):
    """A month folder: "January" … "December"."""

    _kind, _key, _holder = "month", "month", "month_name"

    def __init__(self, month_name: str):
        # The usual spelling is looked up (every catalog row with a month
        # hint makes one, and strptime is slow); any other spelling strptime
        # accepts ("december") still works. A bad name fails here, before
        # anything is set.
        number = _MONTH_NUMBERS.get(month_name)
        if number is None:
            number = datetime.strptime(month_name, "%B").month
        super().__init__(month_name)
        self.month_number = number

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        return to_test in MONTHS

    def hint(self, when: datetime) -> bool:
        return self.month_number == when.month

    def __str__(self) -> str:
        return self.month_name


class QuarterHint(_FolderHint):
    """A quarter folder: "q1" … "q4" (either case). Kept in small letters."""

    pattern = re.compile("^[qQ][1-4]$")
    _kind, _key, _holder = "quarter", "quarter", "quarter_name"

    def __init__(self, quarter_name: str):
        lowered = quarter_name.lower()
        if not QuarterHint.test_pattern(quarter_name):
            raise ValueError(
                f"Quarter name not valid: {quarter_name} - should be one of Q1-Q4 or q1-q4")
        super().__init__(lowered)
        self.quarter = int(lowered[1])

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        return QuarterHint.pattern.match(to_test) is not None

    def hint(self, when: datetime) -> bool:
        return self.quarter == (when.month + 2) // 3

    def __str__(self) -> str:
        return self.quarter_name


_ANY_MONTH = "(" + "|".join(MONTHS) + ")"
_DAY = "([0-3]?[0-9])"


class RangeHint(_FolderHint):
    """A stretch of the year: "December 1 - December 25". It may run over
    the new year ("December 1 - January 31"). Month names in any case;
    the dash and the spaces are optional. Each day starts at midnight, so
    the last day itself is in only at its first moment."""

    pattern = re.compile(f"^ *{_ANY_MONTH} *{_DAY} *-? *{_ANY_MONTH} *{_DAY} *$", re.IGNORECASE)
    _kind, _key, _holder = "range", "range_string", "range_string"

    def __init__(self, range_string: str):
        # A name that is not a range keeps no dates (and is not an error).
        found = RangeHint.pattern.match(range_string)
        try:
            self.start_date, self.end_date = _range_dates(found) if found else (None, None)
        except ValueError:
            self.start_date = self.end_date = None
        super().__init__(range_string)

    @staticmethod
    def test_pattern(to_test: str) -> bool:
        found = RangeHint.pattern.match(to_test)
        if found is None:
            return False
        # The shape fits; the days must also exist ("February 30" does not).
        try:
            _range_dates(found)
        except ValueError:
            return False
        return True

    def hint(self, when: datetime) -> bool:
        first, last = self.start_date, self.end_date
        this_year = when.year
        if first <= last:
            first, last = first.replace(year=this_year), last.replace(year=this_year)
        elif first.replace(year=this_year) <= when:
            # Over the new year, and the stretch began this year …
            first, last = first.replace(year=this_year), last.replace(year=this_year + 1)
        else:
            # … or it began last year.
            first, last = first.replace(year=this_year - 1), last.replace(year=this_year)
        return first <= when <= last

    def __str__(self) -> str:
        return "range_hint"


def _range_dates(found: re.Match) -> tuple:
    """Both ends of a matched range as datetimes in the year 1900 (only the
    month and day count). ValueError for a day the month does not have."""
    def one(month: str, day: str) -> datetime:
        return datetime.strptime(f"{month.capitalize()} {day:0>2}", "%B %d")
    return one(found.group(1), found.group(2)), one(found.group(3), found.group(4))
