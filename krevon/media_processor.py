"""Reading media files: their kind, length, chapters and tags, and finding
them in a folder.

Everything about a file's contents comes from ffprobe, the program that
ships with ffmpeg in the image and on every player. Lengths read here
are stored (catalog entries, the file_meta cache, chapter_points) and
end up in schedules, so each function keeps returning exactly the value
it always has: changing a duration by a millisecond moves every block
that follows it.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import subprocess
from typing import Iterable, Optional

from krevon import timings
from krevon.fluid_objects import FileRepoEntry

try:
    import mutagen
except ImportError:  # music tags are optional; files still play
    mutagen = None

from krevon.schedule_hint import MonthHint, QuarterHint, RangeHint, BumpHint, DayPartHint, DayofWeekHint
from krevon.catalog_entry import CatalogEntry

_log = logging.getLogger("MEDIA")

# The folder-name hints a media folder can carry, in the order they are
# looked for. BumpHint ("pre"/"post") only counts inside bump folders.
_FOLDER_HINTS = (MonthHint, QuarterHint, RangeHint, DayPartHint, DayofWeekHint)

# Where each audio tag lives in the three tag systems mutagen hands back:
# ID3 frames (MP3), MP4 atoms (M4A) and Vorbis comments (FLAC/Ogg). The
# first key that has a value wins.
_AUDIO_TAG_KEYS = (
    ("title", ("TIT2", "title", "\xa9nam")),
    ("artist", ("TPE1", "artist", "\xa9ART")),
    ("album", ("TALB", "album", "\xa9alb")),
    ("date", ("TDRC", "date", "\xa9day", "year")),
    ("genre", ("TCON", "genre", "\xa9gen")),
)


class ProbeError(Exception):
    """ffprobe could not read the file (or is not installed)."""


def _ffprobe(path: str) -> dict:
    """ffprobe's description of a file's container and streams, as JSON."""
    try:
        done = subprocess.run(
            ["ffprobe", "-show_format", "-show_streams", "-of", "json", path],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        # Every file would be skipped without a word in the log
        # (2026-11-30, a Windows PC without ffmpeg).
        from krevon import programs
        programs.say_missing("ffprobe", "the library can't read any video")
        raise ProbeError("ffprobe isn't installed")
    if done.returncode != 0:
        raise ProbeError(done.stderr.decode("utf-8", "replace").strip()
                         or f"ffprobe exited with {done.returncode}")
    return json.loads(done.stdout.decode("utf-8"))


def _first_stream_then_container(probed: dict) -> float:
    """The length a probe reports: the first stream's own duration when
    it has one (even a zero), else the container's, else -1."""
    streams = probed.get("streams")
    if streams and "duration" in streams[0]:
        return float(streams[0]["duration"])
    container = probed.get("format")
    if container and "duration" in container:
        return float(container["duration"])
    return -1


def _as_printed_by_ffmpeg(seconds: float) -> float:
    """A container duration rounded the way ffmpeg prints it on its
    "Duration: HH:MM:SS.cc" line, and read back from that text.

    Durations used to come from a library that parsed that line, so a
    sign-off clip of 7.374033 s has always counted as 7.37 s. ffmpeg holds
    the length in whole microseconds, adds 5000 and truncates to
    hundredths; the text is then summed seconds-first, which this repeats
    step for step so the float comes out identical."""
    micros = round(seconds * 1_000_000) + 5000
    whole, part = divmod(micros, 1_000_000)
    minutes, secs = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    shown = (float(f"{secs:02d}.{part * 100 // 1_000_000:02d}"), float(minutes), float(hours))
    return sum(factor * value for factor, value in zip((1, 60, 3600), shown))


def _formats_for(media_filter: str) -> list[str]:
    if media_filter == "audio":
        return MediaProcessor.AUDIO_FORMATS
    if media_filter == "video":
        return MediaProcessor.VIDEO_FORMATS
    return MediaProcessor.supported_formats  # "mixed", or anything else


def _glob_by_extension(pattern_root: str, formats: Iterable[str], recursive: bool) -> list[str]:
    """Files under a folder, one extension after another in the order of
    `formats` (within an extension, in the order the folder lists them).

    A legacy content-folder sequence is built in this order, so it must
    not be sorted or merged here. Matching is case sensitive and skips
    hidden files, as glob does. (Glob ignores case on Windows, where
    "c.MKV" came in too, 2026-11-30: the suffix is checked as well.)"""
    found: list[str] = []
    for ext in formats:
        found += [p for p in glob.glob(f"{pattern_root}*.{ext}", recursive=recursive)
                  if p.endswith("." + ext)]
    if os.sep != "/":
        # "content/ShowA\\ep1.mp4" on Windows: one spelling, as realpath
        # and pathlib give it, so a lookup by path finds the file.
        found = [os.path.normpath(p) for p in found]
    return found


class MediaProcessor:
    VIDEO_FORMATS = ["mp4", "mpg", "mpeg", "avi", "mov", "mkv", "ts", "m4v", "webm", "wmv", "flv", "3gp"]
    AUDIO_FORMATS = ["mp3", "m4a", "flac", "wav", "aac", "ogg", "opus", "wma"]
    # What a "mixed" station (and any unknown filter) looks for.
    supported_formats = VIDEO_FORMATS + AUDIO_FORMATS

    # ------------------------------------------------------------------
    # What a file is
    # ------------------------------------------------------------------

    @staticmethod
    def get_media_type(file_path: str) -> str:
        """'audio' for an audio extension, 'video' for everything else."""
        ext = os.path.splitext(file_path)[1].lower().lstrip(".")
        return "audio" if ext in MediaProcessor.AUDIO_FORMATS else "video"

    @staticmethod
    def extract_audio_metadata(file_path: str) -> dict:
        """Title, artist, album, date and genre from an audio file's tags.

        The title falls back to the file name. A file mutagen does not
        recognise gives {}. Any error while reading gives just the
        file-name title: that includes a Vorbis-comment file (FLAC/Ogg)
        missing one of the fields, where the MP4-style key is refused."""
        if mutagen is None:
            _log.warning("mutagen library not available, skipping audio metadata extraction")
            return {}
        name_title = os.path.splitext(os.path.basename(file_path))[0]
        try:
            parsed = mutagen.File(file_path)
            if parsed is None:  # not a format mutagen knows
                return {}
            found = {}
            tags = getattr(parsed, "tags", None)
            if tags:
                for field, keys in _AUDIO_TAG_KEYS:
                    for key in keys:
                        value = tags.get(key)
                        if not value:
                            continue
                        found[field] = str(value[0]) if isinstance(value, list) else str(value)
                        break
            found.setdefault("title", name_title)
            return found
        except Exception as e:
            _log.debug("Could not extract metadata from %s: %s", file_path, e)
            return {"title": name_title}

    # ------------------------------------------------------------------
    # How long it runs
    # ------------------------------------------------------------------

    @staticmethod
    def _get_duration(file_name) -> float:
        """Seconds, from the first stream or else the container; -1 when
        the file cannot be probed."""
        try:
            return _first_stream_then_container(_ffprobe(file_name))
        except ProbeError as e:
            _log.debug("FFmpeg error probing %s: %s", file_name, e)
        except Exception as e:
            _log.debug("Unexpected error probing %s: %s", file_name, e)
        return -1

    @staticmethod
    def probe_duration_subs(file_name) -> tuple:
        """(duration, has_embedded_sub) from one probe — the library scan
        wants both and should pay for a single ffprobe.

        The duration is the first stream's, or the container's when that
        is missing, zero or unreadable; -1 when neither is there.
        has_embedded_sub is 1 or 0, and None with duration -1 when the
        probe itself failed."""
        try:
            probed = _ffprobe(file_name)
        except Exception as e:  # noqa: BLE001
            _log.debug("probe_duration_subs failed for %s: %s", file_name, e)
            return (-1, None)

        def seconds(source):
            try:
                return float(source["duration"])
            except (TypeError, ValueError):
                return -1.0

        streams = probed.get("streams") or []
        duration = -1.0
        if streams and "duration" in streams[0]:
            duration = seconds(streams[0])
        container = probed.get("format")
        if duration <= 0 and container and "duration" in container:
            duration = seconds(container)
        has_sub = 1 if any(s.get("codec_type") == "subtitle" for s in streams) else 0
        return (duration, has_sub)

    @staticmethod
    def read_clip_duration(file_name) -> float:
        """The container's length to the hundredth of a second, the value
        sign-off and off-air clips have always been measured with (see
        _as_printed_by_ffmpeg). Raises when the file has no readable
        container duration, so callers can fall back or skip the clip."""
        container = _ffprobe(file_name).get("format") or {}
        if "duration" not in container:
            raise ProbeError(f"no container duration in {file_name}")
        return _as_printed_by_ffmpeg(float(container["duration"]))

    # ------------------------------------------------------------------
    # Catalog entries
    # ------------------------------------------------------------------

    @staticmethod
    def process_one(fname, tag, hints, fluid=None, content_type="feature") -> Optional[CatalogEntry]:
        """A CatalogEntry for one file, or None when it has no length.

        With a file cache (`fluid`), a cached duration is used instead of
        probing and the entry's realpath is filled in; without one,
        realpath stays False."""
        _log.debug("--process_one is working on %s", fname)
        try:
            realpath = os.path.realpath(fname) if fluid else False
            known = fluid.check_file_cache(realpath) if fluid else None
            # A cached length of 0 (or none) means "probe it after all".
            duration = (known.duration if known else 0.0) or MediaProcessor._get_duration(fname)
            if duration <= 0:
                # The first stream said zero (or nothing): the container's
                # own length is the last word.
                try:
                    duration = MediaProcessor.read_clip_duration(fname)
                except Exception as e:  # noqa: BLE001
                    _log.error("Could not read a container duration for %s: %s", fname, e)
            if duration <= 0:
                _log.warning("Could not get a duration for tag: %s  file: %s", tag, fname)
                _log.warning("Files with 0 length can't be added to the catalog.")
                return None
            entry = CatalogEntry(fname, duration, tag, hints, content_type=content_type,
                                 media_type=MediaProcessor.get_media_type(fname))
            entry.realpath = realpath
            _log.debug("--_process_media is done with %s: %s", fname, entry)
            return entry
        except Exception as e:
            _log.exception(e)
            _log.error("Error processing media file %s", fname)
            return None

    @staticmethod
    def _process_media(file_list, tag, hints=[], fluid=None, content_type="feature") -> list[CatalogEntry]:
        """Catalog entries for the files that have a length, in order; the
        others are named in the log (the first ten)."""
        _log.debug("_process_media starting processing for tag=%s on %s files", tag, len(file_list))
        entries = []
        unreadable = []
        for name in file_list:
            _log.debug("--_process_media is working on %s", name)
            entry = MediaProcessor.process_one(name, tag, hints, fluid, content_type)
            if entry:
                entries.append(entry)
            else:
                unreadable.append(name)
        _log.debug("_process_media completed processing for tag=%s on %s files", tag, len(file_list))
        if unreadable:
            _log.warning("Errors were encountered during processing - error count: %s", len(unreadable))
            for name in unreadable[:10]:
                _log.warning("%s", name)
            if len(unreadable) > 10:
                _log.warning("and %s more...", len(unreadable) - 10)
        return entries

    # ------------------------------------------------------------------
    # Finding files
    # ------------------------------------------------------------------

    @staticmethod
    def _find_media(path, media_filter="video") -> list[str]:
        """Media files directly in `path` (not in its sub-folders)."""
        _log.debug("_find_media scanning for media in %s with filter=%s", path, media_filter)
        found = _glob_by_extension(f"{path}/", _formats_for(media_filter), recursive=False)
        _log.debug("_find_media done scanning %s %s", path, len(found))
        return found

    @staticmethod
    def _rfind_media(path, media_filter="video") -> list[str]:
        """Media files in `path` and every folder below it."""
        _log.debug("_rfind_media scanning for media in %s with filter=%s", path, media_filter)
        found = _glob_by_extension(f"{path}/**/", _formats_for(media_filter), recursive=True)
        _log.debug("_rfind_media done scanning %s %s", path, len(found))
        return found

    @staticmethod
    def rich_find_media(path: str, media_filter="video") -> list[FileRepoEntry]:
        """_rfind_media's files as file-cache entries: resolved path, size
        and modification time (of the file a link points at)."""
        entries = []
        for found in MediaProcessor._rfind_media(path, media_filter):
            facts = os.stat(found)
            entry = FileRepoEntry()
            entry.path = os.path.realpath(found)
            entry.size, entry.last_mod = facts.st_size, facts.st_mtime
            entries.append(entry)
        return entries

    # ------------------------------------------------------------------
    # Hints from folder names
    # ------------------------------------------------------------------

    @staticmethod
    def _process_hints(path, tag, bumpdir=False):
        """The scheduling hints a folder's name gives ("December", "q4",
        "friday", "December 1 - December 25", a day part, and "pre"/"post"
        in a bump folder)."""
        name = os.path.basename(path)
        hints = [kind(name) for kind in _FOLDER_HINTS if kind.test_pattern(name)]
        if bumpdir and BumpHint.test_pattern(name):
            hints.append(BumpHint(name))
        return hints

    @staticmethod
    def _process_subs(dir_path, tag, bumpdir=False, fluid=None, content_type="feature", media_filter="video"):
        """Catalog entries for every media file under `dir_path`, each
        carrying the hints of all the folders between dir_path and it."""
        by_folder: dict[str, list[str]] = {}
        for found in MediaProcessor._rfind_media(dir_path, media_filter):
            by_folder.setdefault(os.path.dirname(found), []).append(found)

        entries = []
        for folder, files in by_folder.items():
            hints = []
            relative = os.path.relpath(folder, dir_path)
            if relative != ".":
                for part in relative.split(os.sep):
                    hints.extend(MediaProcessor._process_hints(part, tag, bumpdir))
            # One hint list per folder, shared by its files.
            entries += MediaProcessor._process_media(files, tag, hints=hints, fluid=fluid,
                                                     content_type=content_type)
        return entries

    @staticmethod
    def _test_candidate_hints(hint_list, when):
        """True when every hint allows `when` (and for no hints at all)."""
        # A plain loop: this runs for every candidate of every slot.
        for rule in hint_list:
            if not rule.hint(when):
                return False
        return True

    @staticmethod
    def _by_position(bumps, pre_tag, post_tag):
        """Split bumps into (openers, the rest, closers) by their pre/post
        hints, re-tagging openers and closers. A bump marked both ways is
        in both lists and keeps the closer's tag."""
        openers, rest, closers = [], [], []
        for clip in bumps:
            placed = False
            for marker in clip.hints:
                if type(marker) is not BumpHint:
                    continue
                if marker.where == BumpHint.pre:
                    clip.tag = pre_tag
                    openers.append(clip)
                    placed = True
                elif marker.where == BumpHint.post:
                    clip.tag = post_tag
                    closers.append(clip)
                    placed = True
            if not placed:
                rest.append(clip)
        return (openers, rest, closers)

    # ------------------------------------------------------------------
    # Segments and chapters
    # ------------------------------------------------------------------

    @staticmethod
    def calc_black_segments(break_points, content_duration):
        """The segments in time order, covering the file from 0.

        Returns a new list, but of the same dicts: each gets its
        segment_duration (up to the next segment's start, the last one up
        to content_duration) and a chapter_end when it had none. A
        segment from 0 is added in front when the first starts later
        (MKV chapters need not start at 0)."""
        segments = sorted(break_points, key=lambda seg: seg["chapter_start"])
        if segments and segments[0]["chapter_start"] > 0:
            segments.insert(0, {"chapter_start": 0.0, "chapter_end": segments[0]["chapter_start"]})
        last = len(segments) - 1
        for i, seg in enumerate(segments):
            ends_at = segments[i + 1]["chapter_start"] if i < last else content_duration
            seg["segment_duration"] = ends_at - seg["chapter_start"]
            if "chapter_end" not in seg:
                seg["chapter_end"] = ends_at
        return segments

    @staticmethod
    def chapter_detect(fname, base_duration):
        """The chapters a file's container declares, as segments.

        None for files under five minutes (not worth breaking) and when
        ffprobe's answer cannot be read; [] when there are no chapters.
        Each chapter is {chapter_start, chapter_end[, title],
        segment_duration}; a chapter from 0 is added in front when the
        first starts later, and the last runs to base_duration."""
        too_short = base_duration < timings.MIN_5
        if too_short:
            _log.info("Skipping chapter markers in less than 5 minutes: %s", fname)
            return None

        _log.info("Detecting chapter markers in %s", fname)
        try:
            done = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json",
                 "-show_chapters", fname],
                capture_output=True, text=True)
            declared = json.loads(done.stdout).get("chapters") or []
            if not declared:
                _log.info("No chapter markers found in %s", fname)
                return []

            chapters = []
            for chapter in declared:
                found = {"chapter_start": float(chapter["start_time"]),
                         "chapter_end": float(chapter["end_time"])}
                if "title" in chapter.get("tags", {}):
                    found["title"] = chapter["tags"]["title"]
                chapters.append(found)
            _log.info("Found %s chapter markers in %s", len(chapters), fname)

            if chapters[0]["chapter_start"] > 0:
                chapters.insert(0, {"chapter_start": 0.0, "chapter_end": chapters[0]["chapter_start"]})
            for here, after in zip(chapters, chapters[1:]):
                here["segment_duration"] = after["chapter_start"] - here["chapter_start"]
            chapters[-1]["segment_duration"] = base_duration - chapters[-1]["chapter_start"]
            return chapters
        except Exception as e:
            _log.error("Error detecting chapter markers in %s", fname)
            _log.exception(e)
            return None
