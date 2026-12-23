"""Whether the running daemon's web API answers.

The daemon always starts its aiohttp server on GOVEE_HTTP_PORT (app/main.py, `start_web_server`),
after the MQTT connection and device discovery have succeeded, so a 200 from `/api/devices` on
the loopback interface means the process is up and past startup. The heartbeat (heartbeat.py) asks
before each beat; `python -m app.health.check` asks by hand.
"""

import http.client
import secrets
import sys
import urllib.request

from app.config import _get_config

_TIMEOUT_SECONDS = 5

# How the web server's access log knows the daemon's own requests: no other client has the token.
PROBE_HEADER = "X-Govee2mqtt-Probe"
PROBE_TOKEN = secrets.token_hex(16)


def request_web_api(port: int) -> None:
    """Request the web API on local `port`; raise OSError or HTTPException when it does not answer 200."""
    # never through a proxy: HTTP_PROXY in the container would route this loopback probe away
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/devices", headers={PROBE_HEADER: PROBE_TOKEN}
    )
    with opener.open(request, timeout=_TIMEOUT_SECONDS) as resp:
        if resp.status != 200:
            raise http.client.HTTPException(f"status {resp.status}")


def main() -> int:
    """Probe the local web API; return the process exit code (0 healthy, 1 not)."""
    port = int(_get_config("GOVEE_HTTP_PORT", "8056") or "8056")
    try:
        request_web_api(port)
    except (OSError, http.client.HTTPException) as exc:
        sys.stderr.write(f"unhealthy: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
