"""Sequences: a show a station plays in order instead of at random.

A slot in a station's day plan that names a "sequence" plays its tag's
episodes one after the other. The episode list and the place in it are
kept in the database (named_sequence and sequence_entries, see
sequence_io); this module builds and refreshes those lists from the
station's slots and hands episodes to schedule generation.

The place in a show moves only when an episode really airs (the airtime
credit agent does that). Generation reads it but never writes it, so
building the same days twice gives the same episodes.
"""
import logging
from krevon.timings import DAYS
from krevon.sequence_io import SequenceIO
from krevon.media_processor import MediaProcessor
from krevon.sequence import NamedSequence, SequenceEntry

_log = logging.getLogger("SEQUENCE")


def _tag_name(tag, sequence_name):
    """A slot's tag may be a global tag's UUID; sequences are stored and
    looked up by the tag's name. A UUID that names nothing is kept as it
    is (the sequence then has no episodes) and said once."""
    try:
        from krevon.tag_resolver import is_uuid, to_name
        if is_uuid(tag):
            name = to_name(tag)
            if name:
                return name
            _log.warning("sequence %s: tag %r is a UUID but doesn't resolve to "
                         "any global_tag — sequence will have an empty "
                         "episode list", sequence_name, tag)
    except Exception as e:  # noqa: BLE001
        _log.debug("sequence: tag_resolver unavailable (%s)", e)
    return tag


def _episode_files(station_config, tag):
    """The tag's episodes in play order.

    A library station takes the library's shows carrying that tag, in
    broadcast order (specials where they aired), leaving out rows with no
    file. Any other station walks content_dir/<tag>.
    """
    if not station_config.get("uses_library"):
        return MediaProcessor._rfind_media(f"{station_config['content_dir']}/{tag}")
    from krevon.library_io import LibraryIO
    from krevon.episode_order import broadcast_order
    shows = [row for row in LibraryIO().list_entries(category="shows", limit=0)
             if (row.get("derived_tag") or "") == tag]
    return [row["realpath"] for row in broadcast_order(shows) if row.get("realpath")]


def _in_stored_order(station_config, stored, files):
    """The new episode list as it should be stored over `stored`: in the
    order given, except that a library sequence the owner started mid-show
    keeps starting there."""
    files = [str(f) for f in files]
    if station_config.get("uses_library"):
        from krevon.episode_order import keep_start
        files = keep_start([e.fpath for e in stored.episodes], files)
    return files


def _now_at(seq):
    """The file at the sequence's place, or None when the place is past
    the end of its list."""
    if seq.current_index < len(seq.episodes):
        return seq.episodes[seq.current_index].fpath
    return None


class SequenceAPI:
    @staticmethod
    def make_sequence_key(station_config, sequence_name, tag_path) -> dict:
        return {"station_name": station_config["network_name"],
                "sequence_name": sequence_name, "tag_path": tag_path}

    @staticmethod
    def get_sequences_for_station(station_config):
        return SequenceIO().get_all_sequences_for_station(station_config["network_name"])

    @staticmethod
    def get_sequence(station_config, sequence_name, tag_path) -> NamedSequence:
        """The stored sequence, or None."""
        station = station_config["network_name"]
        found = SequenceIO().get_sequence(station, sequence_name, tag_path)
        if not found:
            _log.debug("Sequence %s for %s not found.", sequence_name, station)
            return None
        return found

    @staticmethod
    def peek_next_for_generation(station_config, sequence_name, tag_path,
                                  gen_cursors) -> SequenceEntry:
        """The next episode for the schedule being generated, without
        touching the database.

        `gen_cursors` belongs to one generation pass and is shared by all
        its slots: (station, sequence name, tag) -> the next position to
        hand out. A sequence the pass has not met yet starts at its stored
        place (the next episode to air); a sequence never played yet
        (place 0) with a configured start begins at that start. Running
        off the end wraps to the start position, or to 0 when there is
        none, so a sequence over part of a show loops within that part.
        """
        station = station_config["network_name"]
        seq = SequenceIO().get_sequence(station, sequence_name, tag_path)
        if not seq:
            _log.error("Sequence %s for %s not found (generation).", sequence_name, station)
            return None
        if not seq.episodes:
            _log.warning("Sequence %s for %s has no episodes.", sequence_name, station)
            return None
        key = (station, sequence_name, tag_path)
        position = gen_cursors.get(key)
        if position is None:
            position = seq.current_index
            if position == 0 and seq.start_index > 0:
                position = seq.start_index
        if position >= seq.end_index:
            position = max(seq.start_index, 0)
        episode = seq.episodes[position]
        gen_cursors[key] = position + 1
        return episode

    @staticmethod
    def reset_by_episode_path(station_config, sequence_name, tag_path, episode_path):
        """Put the sequence's place back on one episode (used when a
        schedule is rebuilt from a block that has not aired)."""
        moved = SequenceIO().update_sequence_index_by_path(
            station_config["network_name"], sequence_name, tag_path, episode_path)
        if moved:
            _log.info("Reset sequence %s to episode %s.", sequence_name, episode_path)
            return True
        # Not worth more than DEBUG: it is nearly always an old block that
        # names an episode no longer in the list (a file removed since, or
        # a block that once held another show), nobody can act on it, and
        # the place is corrected anyway when the next episode airs.
        _log.debug("Episode path %s not found in sequence %s.", episode_path, sequence_name)
        return False

    @staticmethod
    def delete_sequences(station_config):
        station = station_config["network_name"]
        _log.debug("Deleting sequences for %s", station)
        SequenceIO().delete_sequences_for_station(station)
        _log.debug("Deleted sequences for %s", station)

    @staticmethod
    def rebuild_sequences(station_config):
        """Forget the station's sequences (and their places) and build
        them again from its slots."""
        station = station_config["network_name"]
        _log.debug("Rebuilding sequences for %s", station)
        SequenceAPI.delete_sequences(station_config)
        SequenceAPI.scan_sequences(station_config)
        _log.debug("Rebuilt sequences for %s", station)

    @staticmethod
    def scan_sequences(station_config):
        """Build or refresh every sequence the station's slots declare, day
        by day from Monday; a slot with several tags has one sequence per
        tag under the same name."""
        for day in DAYS:
            if day not in station_config:
                continue
            slots = station_config[day]
            for hour in slots:
                slot = slots[hour]
                if "sequence" not in slot:
                    continue
                tags = slot["tags"]
                for tag in (tags if isinstance(tags, list) else [tags]):
                    SequenceAPI._build_sequence(station_config, tag, slot)

    @staticmethod
    def rescan_sequence(station_config, sequence_name: str, tag_path: str) -> bool:
        """Read one stored sequence's episodes again and store them,
        keeping the place in the show (update_sequence_entries finds the
        current file in the new list).

        False when no such sequence is stored: without its slot there is
        no start or end to build it with, so the caller rebuilds the
        whole catalog instead.
        """
        stored = SequenceIO().get_sequence(station_config["network_name"], sequence_name, tag_path)
        if not stored:
            _log.warning("rescan_sequence: no existing sequence named '%s' for tag "
                         "'%s' - nothing to rescan", sequence_name, tag_path)
            return False
        files = _in_stored_order(station_config, stored,
                                 _episode_files(station_config, tag_path))
        SequenceIO().update_sequence_entries(
            station_config["network_name"], sequence_name, tag_path,
            files, _now_at(stored), stored.current_index)
        _log.info("Rescanned sequence '%s' (%s): %s files on disk (was %s)",
                  sequence_name, tag_path, len(files), len(stored.episodes))
        return True

    @staticmethod
    def _build_sequence(station_config, this_tag, slot):
        """Store a new sequence for one slot and tag, or bring a stored one
        up to date when its set of episodes changed.

        A new sequence starts at place 0 and covers the slot's
        sequence_start..sequence_end share of the show (0..1 when not set).
        A stored one keeps its start, end and place; its list is replaced
        only when files came or went, never merely reordered.
        """
        station = station_config["network_name"]
        name = slot["sequence"]
        tag = _tag_name(this_tag, name)
        stored = SequenceIO().get_sequence(station, name, tag)
        files = _episode_files(station_config, tag)

        if not stored:
            fresh = NamedSequence(station, name, tag,
                                  slot.get("sequence_start", 0),
                                  slot.get("sequence_end", 1), 0, files)
            SequenceIO().put_sequence(station, fresh)
            return

        # The list keeps its play order; sets are only for spotting a
        # change (handing on a set's order once shuffled whole shows).
        files = _in_stored_order(station_config, stored, files)
        on_disk = set(files)
        known = {e.fpath for e in stored.episodes}
        if on_disk == known:
            return
        _log.info("Content changed for sequence %s: +%s new, -%s removed.",
                  name, len(on_disk - known), len(known - on_disk))
        current = _now_at(stored)
        if current is None:
            _log.debug("Sequence %s: current_index=%s is out of bounds for %s stored episodes",
                       name, stored.current_index, len(stored.episodes))
        else:
            _log.debug("Sequence %s: current_index=%s, current_file=%s",
                       name, stored.current_index, current)
        SequenceIO().update_sequence_entries(
            station, name, tag, files, current, stored.current_index)
