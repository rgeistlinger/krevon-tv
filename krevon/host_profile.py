"""What kind of machine the master runs on, and the "light" settings a
small one gets when it is first set up (2026-11-28: a light Synology
profile ships in 1.0).

A NAS or a small machine (a Synology DS-series box, a 4-core Celeron,
4-8 GB of memory, no GPU) plays to the TVs without trouble: the TVs
stream the files directly. What hurts it is work that re-encodes video
or reads whole files in the background. So when such a server is first
set up, a few of those jobs start limited:

    Live TV in a browser      1 channel at a time, 960x540 (this also
                              limits browser playback of shows and
                              movies to one at a time: they share the cap)
    subtitle text from        off
      pictures (OCR)
    intro and credits         overnight only
      detection
    episode check             overnight only
    chapter detection         overnight only
    transcripts               off

Only at first setup (the wizard's save), only for settings the config
does not already have, never on upgrade. What was set is recorded under
``profile`` in main_config.json, with the reasons, so the Features page
can say on each card why it is limited — and the owner can switch any of
it back on there.

The machine is "light" when it has no working hardware video encoder
AND at least one of: 4 cores or fewer, less than 8 GB of memory, or it
is a NAS. Inside the container a Synology's /etc/synoinfo.conf is not
visible, so the installer tells us: it writes KREVON_HOST=synology into
.env and docker-compose.yml passes it in.
"""

from __future__ import annotations

import copy
import datetime
import functools
import logging
import os
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.host_profile")

# The thresholds. A machine at or under LIGHT_MAX_CORES, or with less
# than 8 GB of RAM installed, without a hardware encoder, is light. The
# kernel never reports all of the memory installed (an 8 GB machine says
# 7.5-7.8 GB), so "less than 8 GB installed" is a reported total under
# LIGHT_RAM_REPORTED_GB — the next size down, 6 GB, reports about 5.7.
LIGHT_MAX_CORES = 4
LIGHT_RAM_REPORTED_GB = 7.0

# KREVON_HOST values that mean "this is a NAS".
NAS_HOSTS = {"synology": "Synology NAS", "qnap": "QNAP NAS", "nas": "NAS"}

# Live TV values of the light profile (and of the standard size, which
# switching the card back on restores). The standard ones are the
# schema's defaults.
LIGHT_LIVETV = {"livetv_max_concurrent_channels": 1,
                "livetv_video_width": 960, "livetv_video_height": 540}
STANDARD_LIVETV = {"livetv_max_concurrent_channels": 2,
                   "livetv_video_width": 1280, "livetv_video_height": 720}

# Settings that only make sense together: if the config has either,
# the profile writes neither (a width of the owner's with a height of
# ours would be a picture of the wrong shape).
_TOGETHER = ({"livetv_video_width", "livetv_video_height"},)

# Every setting the light profile writes: (block or None, key, value).
# A block entry is one key inside a config block (subtitle_ocr.enabled).
LIGHT_SETTINGS = (
    (None, "livetv_max_concurrent_channels", 1),
    (None, "livetv_video_width", 960),
    (None, "livetv_video_height", 540),
    ("subtitle_ocr", "enabled", False),
    ("media_segments", "overnight_only", True),
    ("content_verify", "overnight_only", True),
    ("chapter_detection", "overnight_only", True),
    ("transcripts", "enabled", False),
)


# ----------------------------------------------------------------------
# Reading the machine
# ----------------------------------------------------------------------

def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def cpu_cores() -> int:
    """Cores this process may use: the CPUs it is pinned to, lowered by
    a cgroup CPU limit (docker --cpus) when there is one."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    quota = _read("/sys/fs/cgroup/cpu.max")
    if quota:
        parts = quota.split()
        try:
            if len(parts) == 2 and parts[0] != "max":
                limit = int(parts[0]) / int(parts[1])
                if limit > 0:
                    n = min(n, max(1, int(limit + 0.999)))
        except (ValueError, ZeroDivisionError):
            pass
    return max(1, n)


def ram_bytes() -> int:
    """Memory of the machine, lowered by a cgroup memory limit when
    there is one. 0 when it cannot be read."""
    total = 0
    meminfo = _read("/proc/meminfo") or ""
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            try:
                total = int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                total = 0
            break
    if not total:
        # The Mac and Windows servers have no /proc (2026-11-30: the
        # health page said "None GB" on both).
        total = _ram_bytes_without_proc()
    limit = (_read("/sys/fs/cgroup/memory.max") or "").strip()
    if limit.isdigit() and int(limit) > 0:
        total = min(total, int(limit)) if total else int(limit)
    return total


def _ram_bytes_without_proc() -> int:
    """The machine's memory where there is no /proc/meminfo: sysconf on
    the Mac, GlobalMemoryStatusEx on Windows. 0 when neither answers."""
    try:
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):
        pass
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = _MemStatus()
            st.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullTotalPhys)
        except Exception:  # noqa: BLE001
            pass
    return 0


def hardware_encoder() -> Optional[str]:
    """The hardware video encoder this server actually uses, or None.
    The same check the transcode paths make (krevon/video_encoder.py):
    KREVON_VIDEO_ENCODER names one, ffmpeg has it and a test frame
    encodes."""
    try:
        from krevon import video_encoder
        enc = video_encoder.configured_encoder()
    except Exception as e:  # noqa: BLE001
        _log.info("could not check the video encoder: %s", e)
        return None
    return None if enc == video_encoder.CPU_ENCODER else enc


# ----------------------------------------------------------------------
# The profile
# ----------------------------------------------------------------------

def _ram_text(gb: float) -> str:
    return f"{gb:.0f} GB" if abs(gb - round(gb)) < 0.05 else f"{gb:.1f} GB"


def detect(*, cores: Optional[int] = None, ram: Optional[int] = None,
           encoder: Any = ..., env: Optional[Dict[str, str]] = None
           ) -> Dict[str, Any]:
    """The host profile. Each input can be given (tests); otherwise it
    is read from this machine. ``encoder`` None means "no hardware
    encoder"."""
    env = os.environ if env is None else env
    cores = cpu_cores() if cores is None else int(cores)
    ram = ram_bytes() if ram is None else int(ram)
    enc = hardware_encoder() if encoder is ... else encoder
    host = (env.get("KREVON_HOST") or "").strip().lower()
    network = (env.get("KREVON_NETWORK") or "").strip().lower() or "unknown"
    ram_gb = round(ram / (1024 ** 3), 1) if ram else None

    small = []
    if cores <= LIGHT_MAX_CORES:
        small.append(f"{cores} core" if cores == 1 else f"{cores} cores")
    if ram_gb is not None and ram_gb < LIGHT_RAM_REPORTED_GB:
        small.append(f"{_ram_text(ram_gb)} RAM")
    if host in NAS_HOSTS:
        small.append(NAS_HOSTS[host])
    light = enc is None and bool(small)
    reasons = (["no hardware encoder"] + small) if light else []

    return {
        "cores": cores,
        "ram_gb": ram_gb,
        "hardware_encoder": enc,
        "host": host or None,
        "nas": host in NAS_HOSTS,
        "network": network,
        "light": light,
        "reasons": reasons,
    }


@functools.lru_cache(maxsize=1)
def current() -> Dict[str, Any]:
    """This server's profile, read once per process (the machine does
    not change while the server runs)."""
    p = detect()
    _log.info("host: %s cores, %s GB memory, hardware encoder %s, "
              "host %s, network %s%s", p["cores"], p["ram_gb"],
              p["hardware_encoder"] or "none", p["host"] or "-",
              p["network"],
              (" — light profile: " + ", ".join(p["reasons"]))
              if p["light"] else "")
    return p


# ----------------------------------------------------------------------
# The light defaults at first setup
# ----------------------------------------------------------------------

def setting_path(block: Optional[str], key: str) -> str:
    return f"{block}.{key}" if block else key


def light_setup_keys(existing: Dict[str, Any],
                     profile: Dict[str, Any],
                     today: Optional[datetime.date] = None
                     ) -> Dict[str, Any]:
    """The keys the wizard's save adds to a new master's config on a
    light host — {} on any other host. ``existing`` is the config as it
    is now (often empty). Nothing already in it is changed: a top-level
    key that is there stays; a block that is there keeps every key it
    has and only gains the missing ones. A config that already records
    a profile gets nothing (the owner has had it before).

    Returns whole top-level values (a block is returned merged with what
    it already had), ready to lay over the file's top level."""
    if not profile.get("light"):
        return {}
    if not isinstance(existing, dict):
        existing = {}
    if "profile" in existing:
        return {}
    out: Dict[str, Any] = {}
    written: List[str] = []
    for block, key, value in LIGHT_SETTINGS:
        if block is None:
            if key in existing:
                continue
            if any(key in group and group & set(existing)
                   for group in _TOGETHER):
                continue
            out[key] = value
        else:
            have = existing.get(block)
            if have is not None and not isinstance(have, dict):
                continue
            merged = out.get(block)
            if merged is None:
                merged = copy.deepcopy(have) if isinstance(have, dict) else {}
            if key in merged:
                continue
            merged[key] = value
            out[block] = merged
        written.append(setting_path(block, key))
    if not written:
        return {}
    out["profile"] = {
        "name": "light",
        "reasons": list(profile.get("reasons") or []),
        "settings": written,
        "applied": (today or datetime.date.today()).isoformat(),
    }
    return out


def recorded(cfg: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The profile block a config records, or None."""
    p = cfg.get("profile") if isinstance(cfg, dict) else None
    if not isinstance(p, dict) or not p.get("name"):
        return None
    return p


def _value(cfg: Dict[str, Any], path: str) -> Any:
    if "." in path:
        block, key = path.split(".", 1)
        b = cfg.get(block)
        return b.get(key, ...) if isinstance(b, dict) else ...
    return cfg.get(path, ...)


def _light_value(path: str) -> Any:
    for block, key, value in LIGHT_SETTINGS:
        if setting_path(block, key) == path:
            return value
    return ...


def still_limited(cfg: Dict[str, Any], paths) -> bool:
    """True when the profile set at least one of ``paths`` and each one
    it set still has the value it gave (the owner has not changed it).
    Paths the profile did not set are the owner's and do not count."""
    p = recorded(cfg)
    if not p:
        return False
    settings = set(p.get("settings") or [])
    ours = [path for path in paths if path in settings]
    if not ours:
        return False
    return all(_value(cfg, path) == _light_value(path) for path in ours)


# What the Features page says, per kind of limit. One short line, the
# reasons the profile recorded after the colon.
_NOTE_LEAD = {
    "off": "Off by default on this server",
    "overnight": "Overnight only by default on this server",
    "limited": "Limited by default on this server",
}


def note(cfg: Dict[str, Any], kind: str, paths) -> Optional[str]:
    """The status line for a card the profile switched off or limited,
    e.g. "Off by default on this server: no hardware encoder, 4 cores".
    None when the card is as the owner wants it."""
    if not still_limited(cfg, paths):
        return None
    reasons = (recorded(cfg) or {}).get("reasons") or []
    lead = _NOTE_LEAD[kind]
    return f"{lead}: {', '.join(reasons)}" if reasons else lead


def forget(cfg: Dict[str, Any], paths) -> None:
    """The owner chose a value for these settings: they are no longer
    the profile's (so their card stops saying why it is limited). Works
    on the config dict in place."""
    p = recorded(cfg)
    if not p:
        return
    drop = set(paths)
    p["settings"] = [s for s in (p.get("settings") or []) if s not in drop]
