"""Whether the running daemon's web API answers.

The daemon always starts its aiohttp server on GOVEE_HTTP_PORT (app/main.py, `start_web_server`),
after the MQTT connection and device discovery have succeeded, so a 200 from `/api/devices` on
the loopback interface means the process is up and past startup. The heartbeat (heartbeat.py) asks
before each beat; `python -m app.health.check` asks by hand.
"""

import http.client
import sys
import urllib.request

from app.config import _get_config

_TIMEOUT_SECONDS = 5


def web_api_failure() -> str | None:
    """Request the local web API; return why it did not answer, or None when it did."""
    port = int(_get_config("GOVEE_HTTP_PORT", "8056") or "8056")
    url = f"http://127.0.0.1:{port}/api/devices"
    try:
        # never through a proxy: HTTP_PROXY in the container would route this loopback probe away
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=_TIMEOUT_SECONDS) as resp:
            return None if resp.status == 200 else f"{url}: status {resp.status}"
    except (OSError, http.client.HTTPException) as exc:
        return f"{url}: {exc}"


def main() -> int:
    """Probe the local web API; return the process exit code (0 healthy, 1 not)."""
    failure = web_api_failure()
    if failure is None:
        return 0
    sys.stderr.write(f"unhealthy: {failure}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
