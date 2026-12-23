"""Manual probe: exits 0 when the running daemon's web API answers.

The daemon always starts its aiohttp server on GOVEE_HTTP_PORT (app/main.py, `start_web_server`),
after the MQTT connection and device discovery have succeeded, so a 200 from `/api/devices` on
the loopback interface means the process is up and past startup. Run by hand as
`python -m app.health.check`; the Dockerfile HEALTHCHECK reads the heartbeat (heartbeat.py) instead.
"""

import sys
import urllib.error
import urllib.request

from app.config import _get_config

_TIMEOUT_SECONDS = 5


def main() -> int:
    """Probe the local web API; return the process exit code (0 healthy, 1 not)."""
    port = int(_get_config("GOVEE_HTTP_PORT", "8056") or "8056")
    url = f"http://127.0.0.1:{port}/api/devices"
    try:
        # never through a proxy: HTTP_PROXY in the container would route this loopback probe away
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=_TIMEOUT_SECONDS) as resp:
            return 0 if resp.status == 200 else 1
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        sys.stderr.write(f"unhealthy: {url}: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
