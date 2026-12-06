"""Time constants shared by the scheduler and the players, in seconds
unless the name says otherwise."""
import calendar
import datetime

# "January" .. "December" (calendar.month_name[0] is an empty name).
MONTHS = [calendar.month_name[number] for number in range(1, 13)]

# A broadcast day runs from 6 AM to 6 AM, so that is the order the hours
# of a day's grid are walked in.
OPERATING_HOURS = list(range(6, 24)) + list(range(0, 6))

# Station configs key their week by these names; index = weekday().
DAYS = [
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
]

HOUR2 = 2 * 60 * 60
HOUR = 60 * 60
H_HOUR = 30 * 60
Q_HOUR = 15 * 60
MIN_10 = 10 * 60
MIN_5 = 5 * 60
MIN_3 = 3 * 60
MIN_2 = 2 * 60
MIN_1 = 1 * 60
MIN_0_5 = MIN_1 // 2

# How much programme fits in an hour or half-hour slot once the
# commercial breaks are taken out: 44 and 22 minutes.
HOUR_CONTENT_DURATION = 44 * 60
H_HOUR_CONTENT_DURATION = 22 * 60

_SEVEN_DAYS = datetime.timedelta(days=7)
_THIRTY_DAYS = datetime.timedelta(days=30)


def next_week(when: datetime.date) -> datetime.date:
    """`when` plus exactly seven days.

    The "+1 week" button means a week from the end of the schedule, not
    "up to next Monday": snapping to a calendar boundary once turned a
    Sunday-ending schedule into a single extra day. The generator works
    day by day from each weekday's grid, so any start day is fine."""
    return when + _SEVEN_DAYS


def next_month(when: datetime.date) -> datetime.date:
    """`when` plus thirty days: what people mean by "+1 month" when
    scheduling, without the jump to the first of a calendar month that
    added anything from one day to a month depending on the date."""
    return when + _THIRTY_DAYS
