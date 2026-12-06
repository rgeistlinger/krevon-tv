"""Folder matching for slot fills: does a file sit under one of a list of
folders, counted from a base folder? Paths are compared part by part, so
"Show" matches "Show/Season 1" but not "Showtime"."""
from pathlib import Path
from typing import Iterable, Optional


class PathQuery:

    @staticmethod
    def get_dir_from_base(full_path, base_dir) -> Optional[Path]:
        """The folder holding `full_path`, relative to `base_dir`, or None
        when the file is not under it."""
        folder, base = Path(full_path).parent, Path(base_dir)
        return folder.relative_to(base) if folder.is_relative_to(base) else None

    @staticmethod
    def path_starts_with(path, pattern) -> bool:
        """True when `pattern`'s parts are the first parts of `path`. An
        empty pattern matches every path; a missing path matches none."""
        if path is not None:
            leading = Path(pattern).parts
            return Path(path).parts[:len(leading)] == leading
        return False

    @staticmethod
    def match_any_from_base(full_path, base_dir, patterns: Iterable):
        """The first of `patterns` (as given) that the file's folder,
        relative to `base_dir`, starts with; None when none does."""
        folder = PathQuery.get_dir_from_base(full_path, base_dir)
        return next((p for p in patterns if PathQuery.path_starts_with(folder, p)), None)
