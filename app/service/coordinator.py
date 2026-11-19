"""Per-device coordinator ensuring serialized control access."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.device.device import Device
    from app.service.state_manager import StateManager

logger = logging.getLogger(__name__)


class Coordinator:
    """Ensures only one control operation runs at a time per device.

    When the context manager exits, it triggers a post-control poll so that
    the device state is refreshed after commands are sent.
    """

    def __init__(
        self,
        device: Device,
        permit: asyncio.Lock,
        state_manager: StateManager,
    ) -> None:
        self.device = device
        self._permit = permit
        self._state_manager = state_manager

    @asynccontextmanager
    @staticmethod
    async def acquire(
        device: Device,
        lock: asyncio.Lock,
        state_manager: StateManager,
    ) -> AsyncGenerator[Coordinator]:
        async with lock:
            coord = Coordinator(device, lock, state_manager)
            try:
                yield coord
            finally:
                # Trigger post-control poll
                try:
                    await state_manager.poll_device(device, after_command=True)
                except Exception as exc:
                    logger.warning("Post-control poll failed for %s: %s", device, exc)
