"""This computer's addresses, for a player's Settings (This Player →
Address): the local network address, and the Tailscale one when Tailscale
is up (2026-12-07). Read-only; cached for a short while because Settings
rebuilds its rows often."""
from __future__ import annotations

import ipaddress
import socket
import subprocess
import sys
import time
from typing import List, Optional, Tuple

# Tailscale gives every device an address in 100.64.0.0/10 (CGNAT space).
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_CACHE_SECONDS = 30.0
_cache: Tuple[float, Tuple[Optional[str], Optional[str]]] = (0.0, (None, None))


def _primary_lan_ip() -> Optional[str]:
    """The address the computer would use to reach the internet (no
    packet is sent): almost always the local network one."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") else ip


def _all_ipv4() -> List[str]:
    """Every IPv4 address on the computer, best effort."""
    try:
        import psutil  # the Mac and Windows bundles have it
        return [a.address for addrs in psutil.net_if_addrs().values()
                for a in addrs if a.family == socket.AF_INET]
    except Exception:  # noqa: BLE001
        pass
    if sys.platform.startswith("linux"):
        try:
            out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                                 text=True, timeout=2).stdout
            return [line.split()[3].split("/")[0] for line in out.splitlines() if len(line.split()) > 3]
        except Exception:  # noqa: BLE001
            pass
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)})
    except OSError:
        return []


def _is_tailscale(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in _TAILSCALE_NET
    except ValueError:
        return False


def addresses() -> Tuple[Optional[str], Optional[str]]:
    """(local network address, Tailscale address); either may be None."""
    global _cache
    now = time.monotonic()
    if now - _cache[0] < _CACHE_SECONDS:
        return _cache[1]
    every = _all_ipv4()
    tailscale = next((ip for ip in every if _is_tailscale(ip)), None)
    lan = _primary_lan_ip()
    if lan is None or _is_tailscale(lan):
        lan = next((ip for ip in every if not ip.startswith("127.") and not _is_tailscale(ip)
                    and not ip.startswith("169.254.")), None)
    _cache = (now, (lan, tailscale))
    return _cache[1]


def describe() -> str:
    """One line for Settings: "192.168.0.159  ·  Tailscale 100.64.0.1"."""
    lan, tailscale = addresses()
    parts = [lan or "No network"]
    if tailscale:
        parts.append(f"Tailscale {tailscale}")
    return "  ·  ".join(parts)
