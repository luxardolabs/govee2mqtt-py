"""Runs MQTT messages in order per device, and different devices' messages at the same time.

A command can wait up to a minute for the Govee cloud. In one queue for the whole bridge it would
hold back every later command, LAN lights included.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# Messages one device may have waiting. An automation that sends faster than the device answers
# reaches it, and then the oldest gives way: the latest command is the one that counts.
MAX_WAITING_PER_DEVICE = 64

# The entity kinds whose topics read gv2mqtt/<kind>/<device>/...; the others name the device first.
_ENTITY_KINDS = frozenset({"light", "switch", "number", "humidifier"})


def device_key(topic: str) -> str:
    """The part of `topic` that names its device, or the topic itself when none does."""
    levels = topic.split("/")
    if levels[0] != "gv2mqtt" or len(levels) < 3:
        return topic
    if levels[1] in _ENTITY_KINDS:
        return levels[2]
    return levels[1]


class CommandQueue:
    """One worker task per device that has messages waiting."""

    def __init__(self, handle: Callable[[str, str], Awaitable[None]]) -> None:
        self._handle = handle
        self._waiting: dict[str, deque[tuple[str, str]]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}

    def put(self, topic: str, payload: str) -> None:
        key = device_key(topic)
        waiting = self._waiting.setdefault(key, deque())
        if len(waiting) >= MAX_WAITING_PER_DEVICE:
            dropped, _ = waiting.popleft()
            logger.warning(
                "Dropping the oldest of %d waiting: %s", len(waiting), dropped
            )
        waiting.append((topic, payload))
        if key not in self._workers:
            self._workers[key] = asyncio.create_task(self._work(key, waiting))

    async def _work(self, key: str, waiting: deque[tuple[str, str]]) -> None:
        try:
            while waiting:
                topic, payload = waiting.popleft()
                try:
                    await self._handle(topic, payload)
                except Exception as exc:
                    logger.exception("Error dispatching %s: %s", topic, exc)
        finally:
            del self._workers[key], self._waiting[key]

    async def join(self) -> None:
        """Wait until every message put so far is handled."""
        while self._workers:
            await asyncio.gather(*self._workers.values(), return_exceptions=True)

    async def cancel(self) -> None:
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
