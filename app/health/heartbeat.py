"""The daemon's heartbeat: the file the container healthcheck reads.

The Dockerfile HEALTHCHECK runs `scripts/healthcheck.py alive /tmp/alive 60`, which passes while
the file was touched within the last 60 seconds. The event loop that serves MQTT and the web UI
touches it, so a stopped or blocked loop reads as unhealthy.
"""

import asyncio
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

HEARTBEAT_FILE = Path("/tmp/alive")
HEARTBEAT_INTERVAL = 15.0  # seconds; the healthcheck allows four missed beats


async def heartbeat(
    path: Path = HEARTBEAT_FILE, interval: float = HEARTBEAT_INTERVAL
) -> None:
    """Touch `path` every `interval` seconds until cancelled."""
    while True:
        try:
            await asyncio.to_thread(path.touch)
        except OSError as exc:
            logger.warning("Could not touch the heartbeat file %s: %s", path, exc)
        await asyncio.sleep(interval)
