"""The start-up check of the Guide station's settings on a TV.

A TV checks its Guide station once while the station list loads
(StationManager). Only one thing can stop the TV from starting: a Guide
that is not full screen and has no window size, which cannot be drawn.
Pictures and music the settings name but that are not on this TV (yet)
are only reported: they often arrive with the next sync, and the Guide
already skips whatever is missing while it runs.
"""
import glob
import os


def check_guide_settings(station_conf):
    """Return ``(fatal, warnings)``: two lists of messages for the Guide
    station's settings ``station_conf``. ``fatal`` non-empty means the
    TV should not start."""
    warnings = []
    paths = list(station_conf.get("images") or [])

    music = station_conf.get("sound_to_play")
    if station_conf.get("play_sound", False) and music:
        if isinstance(music, list):
            paths.extend(music)
        elif isinstance(music, str):
            if not os.path.isdir(music):
                paths.append(music)
            elif not glob.glob(os.path.join(music, "*.mp3")):
                warnings.append(
                    f"Guide channel sound directory {music} exists but "
                    "contains no .mp3 files — guide will play silently")

    for path in paths:
        if not os.path.exists(path):
            warnings.append(
                f"Guide channel config references a file named {path} "
                "but it does not exist on disk — will be skipped at runtime")

    fatal = []
    windowed = not station_conf.get("fullscreen", True)
    if windowed and not (station_conf.get("width", 720)
                         and station_conf.get("height", 480)):
        fatal.append(
            "Guide channel fullscreen is set to false, but width or height "
            "is not specified. If fullscreen is not set to true, please set "
            "both width and height in pixels.")
    return fatal, warnings
