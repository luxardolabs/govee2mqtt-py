"""Limits how often one kind of message is logged, for messages another host can cause at will."""

import time


class LogLimit:
    """Allows each kind of message once every `seconds`."""

    def __init__(self, seconds: float = 60.0) -> None:
        self._seconds = seconds
        self._next: dict[str, float] = {}

    def allows(self, kind: str) -> bool:
        """`kind` is a constant of the caller's, never text from the message."""
        now = time.monotonic()
        if now < self._next.get(kind, 0.0):
            return False
        self._next[kind] = now + self._seconds
        return True
