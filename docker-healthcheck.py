"""Container health check: ask the server's own health endpoint.

The Dockerfile's HEALTHCHECK runs this. It used to ask port 7979 no
matter what, so a server moved to another port (the setup wizard offers
that) was reported "unhealthy" for as long as it ran. This asks the port
the server listens on: `server_port` in confs/main_config.json — the
same key headless_server.py reads — or 7979 when there is no config yet
(setup mode) or it can't be read.

KREVON_HEALTHCHECK_PORT overrides both, for an install that starts the
server with `--port`.

Standard library only: it runs every 30 seconds.
"""
import json
import os
import sys
import urllib.request

DEFAULT_PORT = 7979
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "confs", "main_config.json")


def _as_port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def served_port(config_path=CONFIG_PATH, environ=None):
    """The port to ask, by the rules above."""
    environ = os.environ if environ is None else environ
    override = _as_port(environ.get("KREVON_HEALTHCHECK_PORT"))
    if override:
        return override
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
        port = _as_port(config.get("server_port")) if isinstance(config, dict) else None
    except (OSError, ValueError):
        port = None
    return port or DEFAULT_PORT


def main():
    url = "http://localhost:%d/system/health" % served_port()
    try:
        # 28s: just inside the HEALTHCHECK's own 30s timeout.
        ok = urllib.request.urlopen(url, timeout=28).status == 200
    except Exception:  # noqa: BLE001 — any failure is "unhealthy"
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
