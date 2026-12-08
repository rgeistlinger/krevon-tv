"""Krevon."""

# The product version. Bump it when a release is tagged (CHANGELOG.md has
# the matching entry). Reported by GET /version, the API docs and the
# server's Bonjour record; "build" there still says which commit.
__version__ = "1.0.2"

# The project's public home. Services Krevon calls (weather, music and
# show databases) ask for a User-Agent that says who is calling and where
# to find out more; this is it. Never a personal address or account.
PROJECT_URL = "https://krevon.tv"
USER_AGENT = f"Krevon/{__version__} (+{PROJECT_URL})"

import datetime as _dt
import sqlite3 as _sqlite3

# Python 3.12 deprecated sqlite3's built-in date/datetime adapters (a
# DeprecationWarning each time a datetime is bound as a parameter). These
# are the same adapters, registered explicitly — identical stored text
# ("YYYY-MM-DD" / "YYYY-MM-DD HH:MM:SS[.ffffff]"), no warning.
_sqlite3.register_adapter(_dt.date, lambda d: d.isoformat())
_sqlite3.register_adapter(_dt.datetime, lambda d: d.isoformat(" "))
