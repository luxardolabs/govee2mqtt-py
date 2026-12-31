"""Whether the running daemon's web API answers.

The daemon always starts its aiohttp server on GOVEE_HTTP_PORT (app/main.py, `start_web_server`),
after the MQTT connection and device discovery have succeeded, so a 200 from `/api/devices` on
the loopback interface means the process is up and past startup. The heartbeat (heartbeat.py) asks
before each beat; `python -m app.health.check` asks by hand.
"""

import http.client
import secrets
import sys

from app.config import _get_config

_TIMEOUT_SECONDS = 5

# How the web server's access log knows the daemon's own requests: no other client has the token.
PROBE_HEADER = "X-Govee2mqtt-Probe"
PROBE_TOKEN = secrets.token_hex(16)

# The probe's own loopback address: the web server limits what one address holds, and a reverse
# proxy on this machine fills the limit of 127.0.0.1 with its clients' connections.
_PROBE_ADDRESS = "127.0.0.2"


def request_web_api(port: int) -> None:
    """Request the web API on local `port`; raise OSError or HTTPException when it does not answer 200."""
    # http.client connects straight to the port: HTTP_PROXY in the container does not divert it
    connection = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=_TIMEOUT_SECONDS, source_address=(_PROBE_ADDRESS, 0)
    )
    try:
        headers = {PROBE_HEADER: PROBE_TOKEN, "Connection": "close"}
        connection.request("GET", "/api/devices", headers=headers)
        status = connection.getresponse().status
    finally:
        connection.close()
    if status != 200:
        raise http.client.HTTPException(f"status {status}")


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
