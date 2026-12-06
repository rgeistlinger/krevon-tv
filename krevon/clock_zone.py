"""Whether the TZ the server was given names a zone it can use.

A TZ the system has no zone file for does not fail: the C library
silently keeps time in UTC, and every schedule is off by the zone's
offset. That happened on the first Synology install (2026-11-29): DSM
reports US/Eastern, a name Debian 13 only ships in tzdata-legacy."""
import os
import re
import zoneinfo


def unknown_zone(tz=None):
    """The TZ value when no zone file answers to it, else None. A POSIX
    rule such as EST5EDT,M3.2.0,M11.1.0 is not a file name and counts as
    known (it has a digit in it; zone names in /usr/share/zoneinfo that
    do, like Etc/GMT+5, are found as files first)."""
    tz = (os.environ.get("TZ") if tz is None else tz) or ""
    name = tz.strip().lstrip(":")
    if not name:
        return None
    if os.path.isabs(name):
        return None if os.path.isfile(name) else tz.strip()
    for base in zoneinfo.TZPATH:
        if os.path.isfile(os.path.join(base, name)):
            return None
    if re.search(r"\d", name):
        return None
    return tz.strip()


def local_zone_name(now=None):
    """The name of the zone this process keeps time in, as the IANA name
    where it can be found ("America/New_York"): TZ when set, else the
    zone file /etc/localtime points at (Linux, the Mac), else tzlocal's
    answer on Windows (the Windows server app brings it), else what the
    system calls it ("EST", "Eastern Standard Time"). The native Mac and
    Windows servers showed "EST" and "Eastern Standard Time" in the
    setup wizard (2026-11-30)."""
    tz = (os.environ.get("TZ") or "").strip()
    if tz:
        return tz
    try:
        target = os.path.realpath("/etc/localtime")
        marker = os.sep + "zoneinfo" + os.sep
        if marker in target:
            return target.split(marker, 1)[1].replace(os.sep, "/")
    except (OSError, ValueError):
        pass
    if os.name == "nt":
        try:
            import tzlocal
            name = tzlocal.get_localzone_name()
            if name:
                return name
        except Exception:  # noqa: BLE001 — not installed, or no answer
            pass
    import datetime
    now = now or datetime.datetime.now().astimezone()
    return now.tzname() or "UTC"
