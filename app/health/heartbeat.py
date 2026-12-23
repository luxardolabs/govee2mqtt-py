"""The daemon's heartbeat: the file the container healthcheck reads.

The Dockerfile HEALTHCHECK runs `scripts/healthcheck.py alive /tmp/alive 60`, which passes while
the file was touched within the last 60 seconds. The daemon's event loop touches it only after its
own web API answers, so a stopped loop or an unreachable web server reads as unhealthy.
"""

import asyncio
import logging
from pathlib import Path

from app.health.check import web_api_failure

logger = logging.getLogger(__name__)

HEARTBEAT_FILE = Path("/tmp/alive")
HEARTBEAT_INTERVAL = 15.0  # seconds; the healthcheck allows several missed beats


async def clear_heartbeat(path: Path) -> None:
    """Remove a heartbeat an earlier run left: the file outlives a container restart."""
    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove the heartbeat file %s: %s", path, exc)


async def heartbeat(path: Path, interval: float = HEARTBEAT_INTERVAL) -> None:
    """Every `interval` seconds until cancelled, touch `path` if the web API answers."""
    while True:
        failure = await asyncio.to_thread(web_api_failure)
        if failure is not None:
            logger.warning("No heartbeat: the web API did not answer: %s", failure)
        else:
            try:
                await asyncio.to_thread(path.touch)
            except OSError as exc:
                logger.warning("Could not touch the heartbeat file %s: %s", path, exc)
        await asyncio.sleep(interval)
