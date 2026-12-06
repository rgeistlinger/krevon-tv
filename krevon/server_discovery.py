"""Finding Krevon servers on the network with Bonjour (zeroconf).

The setup wizard's Browse button and the TV's Settings, Server picker both
use this. The picker used to call Linux's avahi-browse only, so on Windows
it said "avahi-browse not installed" and found nothing (2026-12-03). The
zeroconf package works everywhere the player runs.

``browse`` returns every Krevon service that answered, with its TXT role;
each caller decides which ones it offers.
"""
from __future__ import annotations

import logging
import time

_log = logging.getLogger("Krevon.server_discovery")

SERVICE = "_krevon._tcp.local."


def available() -> bool:
    try:
        import zeroconf  # noqa: F401
    except ImportError:
        return False
    return True


def browse(timeout: float = 2.5) -> list[dict]:
    """Listen for ``timeout`` seconds (0.5 to 5). Each answer:
    {name, host, ip, port, url, role, setup_required}. IPv4 only: the
    TVs need an http://ip:port they can use. Raises ImportError without
    the zeroconf package."""
    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

    found: list[dict] = []
    seen: set[str] = set()

    class _Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name, timeout=1500)
            except Exception:  # noqa: BLE001
                return
            if info is None:
                return
            try:
                props = {
                    k.decode("utf-8", "ignore"): (v.decode("utf-8", "ignore") if v else "")
                    for k, v in (info.properties or {}).items()
                }
                ip = next((a for a in (info.parsed_addresses() or []) if ":" not in a), "")
                if not ip:
                    return
                key = f"{ip}:{info.port}"
                if key in seen:
                    return
                seen.add(key)
                found.append({
                    "name": props.get("name") or name.split(".")[0],
                    "host": (info.server or "").rstrip("."),
                    "ip": ip,
                    "port": info.port,
                    "url": f"http://{ip}:{info.port}",
                    "role": (props.get("role") or "").strip().lower(),
                    "setup_required": (props.get("setup_required") or "").lower() == "true",
                })
            except Exception as e:  # noqa: BLE001
                _log.debug("discover: parse failed for %s: %s", name, e)

        def update_service(self, zc, type_, name):
            pass

        def remove_service(self, zc, type_, name):
            pass

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, SERVICE, _Listener())
        time.sleep(max(0.5, min(timeout, 5.0)))
    finally:
        zc.close()
    found.sort(key=lambda s: s["name"].lower())
    return found
