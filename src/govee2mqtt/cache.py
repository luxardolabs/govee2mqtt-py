"""SQLite cache with soft/hard TTL for API responses.

This is a lightweight placeholder for Phase 1. The Rust project uses a
full cache with soft/hard TTL and negative caching. For now we keep it
simple — Phase 2+ can add sophistication.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)


class Cache:
    """Async SQLite-backed key-value cache."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._db_path)
        await self._db.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            "  topic TEXT NOT NULL,"
            "  key TEXT NOT NULL,"
            "  value TEXT NOT NULL,"
            "  expires_at REAL NOT NULL,"
            "  PRIMARY KEY (topic, key)"
            ")"
        )
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    async def get(self, topic: str, key: str) -> str | None:
        if not self._db:
            return None
        cursor = await self._db.execute(
            "SELECT value, expires_at FROM cache WHERE topic = ? AND key = ?",
            (topic, key),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        value, expires_at = row
        if time.time() > expires_at:
            await self._db.execute(
                "DELETE FROM cache WHERE topic = ? AND key = ?", (topic, key)
            )
            await self._db.commit()
            return None
        return value

    async def set(
        self, topic: str, key: str, value: str, ttl_seconds: float = 900
    ) -> None:
        if not self._db:
            return
        expires_at = time.time() + ttl_seconds
        await self._db.execute(
            "INSERT OR REPLACE INTO cache (topic, key, value, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (topic, key, value, expires_at),
        )
        await self._db.commit()

    async def purge(self) -> None:
        """Remove all expired entries."""
        if not self._db:
            return
        await self._db.execute(
            "DELETE FROM cache WHERE expires_at < ?", (time.time(),)
        )
        await self._db.commit()
