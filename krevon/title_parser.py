"""Show titles from file names.

When schedule blocks are loaded, each block's title is a file name; the
guide wants the programme's name instead ("Buffy the Vampire Slayer", not
"Buffy.the.Vampire.Slayer.S06E07.Once.More.With.Feeling"). parse_title
tries a list of name shapes in order and keeps the part before the
episode markings. The shapes, their order and the clean-up are what
tests/test_behaviour_title_parser.py pins: changing any of them renames
programmes in every guide.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Sequence

# The characters that sit between words in file names.
_GAP = r"[\s._-]+"
# The same, as few as possible (one at least). Used between "S01" and
# "E02" so that "S01 E02", "s01-e02" and "S01.E02" all count.
_SHORT_GAP = _GAP + "?"
# Whatever follows the episode marking: a gap, then anything.
_REST = "(?:" + _GAP + ".*)?$"

_SEASON_EPISODE = (
    "(?:"
    r"[sS]\d+(?:" + _SHORT_GAP + r"[eE]\d+)+"   # s6-e7, S01 E02, S01.E02.E03
    r"|[sS]\d+[eE]\d+(?:[eE]\d+)*"              # S06E07, s01e03e03
    r"|\d+[xX]\d+"                              # 06x7
    ")"
)
_SEASON_EPISODE_SINGLE = (
    "(?:"
    r"[sS]\d+" + _SHORT_GAP + r"[eE]\d+"
    r"|[sS]\d+[eE]\d+"
    r"|\d+[xX]\d+"
    ")"
)

# Tried top to bottom; the first that matches gives the title (group 1).
_BUILT_IN = [re.compile(p) for p in (
    # "Show - Title1", "Show.TITLE10": numbered titles from disc rips.
    r"^(.+?)" + _GAP + r"[tT][iI][tT][lL][eE]\d+$",
    # "[Group] Show - 6": a release group in front.
    r"^\[.+?\]" + _GAP + r"(.+?)" + _GAP + r"\d+.*$",
    # "Jaws 2 (1976)": a film and its year.
    r"^(.+?)\s*\(\d{4}\)$",
    # "Show - S06E07 - Name" and the other season/episode spellings.
    r"^(.+?)" + _GAP + _SEASON_EPISODE + _REST,
    # "Show (2005) S01E01 - Name": a year between title and episode.
    r"^(.+?)(?:\s\(\d{4}\))" + _GAP + _SEASON_EPISODE_SINGLE + _REST,
    # "show_title_V1-0003": volume and part numbers.
    r"^(.+?)[\s._-]+V\d+[\s._-]+\d+$",
    # "Show e2", "Show ep3", "Show Episode 4".
    r"^(.+?)" + _GAP + r"(?:[eE](?:p(?:isode)?)?(?:" + _GAP + r")?\d+|[eE]\d+)" + _REST,
    # "Show - 07 - Name": a short episode number with more after it (a
    # four-digit year on its own does not count as "more").
    r"^(.+?)" + _GAP + r"\d{1,3}(?:" + _GAP + r"(?!\d{4}(?:\s|$)).+)+$",
    # Anything else: the whole name.
    r"^(.+)$",
)]

_JOINERS = re.compile(r"[._-]")
_SPACES = re.compile(r"\s+")


class TitleParser:
    @staticmethod
    def parse_title(in_str: str, custom_patterns: Optional[Sequence[Sequence]] = None) -> str:
        """The show title in ``in_str`` (a file name or path).

        ``custom_patterns`` are (pattern, group) pairs from main_config's
        title_patterns; they are tried before the built-in shapes.
        """
        if not in_str:
            return ""
        name = Path(in_str.strip()).stem
        # Unpacked one at a time, as they are tried: a malformed entry after
        # the one that matches is never looked at.
        for pattern, group in custom_patterns or ():
            found = re.match(pattern, name)
            if found:
                return _tidy(found.group(group), in_str)
        for shape in _BUILT_IN:
            found = shape.match(name)
            if found:
                return _tidy(found.group(1), in_str)
        # Only a name no shape can match (a line break inside it) gets here.
        return _tidy(name, in_str)


def _tidy(raw: str, source: str) -> str:
    words = _SPACES.sub(" ", _JOINERS.sub(" ", raw)).strip()
    return _normalise_case(words, source=source)


def _normalise_case(title: str, *, source: str) -> str:
    """Title-case a name written all in capitals or all in small letters
    ("THE.MATRIX.1999" -> "The Matrix 1999"); leave any other name as it
    is written. Enriched titles arrive already cased on purpose ("The X
    Files: I Want to Believe" keeps its small "to"), and the web guide
    compares titles case-sensitively, so forcing title case there would
    add a needless subtitle. The same rule as
    ``krevon.programming.title_resolver._clean_basename``."""
    letters = [c for c in title if c.isalpha()]
    if not letters:
        return title
    joined = "".join(letters)
    if joined.isupper() or joined.islower():
        return " ".join(word.capitalize() for word in title.split())
    return title
