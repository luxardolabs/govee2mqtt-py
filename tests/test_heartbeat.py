"""The container healthcheck passes while the daemon's event loop beats, and fails when it stops."""

import asyncio
import contextlib
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.main as main_mod
from app.health import heartbeat as heartbeat_mod
from app.health.heartbeat import HEARTBEAT_FILE, HEARTBEAT_INTERVAL, heartbeat
from tests.test_shutdown_and_read_ordering import _patch_run

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "healthcheck.py"


def _probe(path: Path, max_age: str = "60") -> int:
    """Run the probe as the HEALTHCHECK does; return its exit code."""
    return subprocess.run(
        [sys.executable, "-I", "-S", str(_SCRIPT), "alive", str(path), max_age],
        check=False,
        capture_output=True,
    ).returncode


@pytest.fixture(autouse=True)
def web_api(monkeypatch: pytest.MonkeyPatch) -> dict[str, Exception | None]:
    """The web API as the heartbeat sees it: it answers until a test sets a failure."""
    state: dict[str, Exception | None] = {"failure": None}

    def request(_port: int) -> None:
        if state["failure"] is not None:
            raise state["failure"]

    monkeypatch.setattr(heartbeat_mod, "request_web_api", request)
    return state


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _touched_since(path: Path, moment: float) -> bool:
    return path.exists() and path.stat().st_mtime > moment


async def _until_touched(path: Path, since: float = 0) -> None:
    async with asyncio.timeout(5):
        while not _touched_since(path, since):
            await asyncio.sleep(0.01)


async def test_a_beating_daemon_is_healthy(tmp_path: Path) -> None:
    alive = tmp_path / "alive"
    task = asyncio.create_task(heartbeat(alive, 8056, interval=0.01))
    try:
        await _until_touched(alive)
        assert await asyncio.to_thread(_probe, alive) == 0
    finally:
        await _stop(task)


async def test_each_beat_renews_the_file(tmp_path: Path) -> None:
    alive = tmp_path / "alive"
    alive.touch()
    stale = time.time() - 3600
    os.utime(alive, (stale, stale))
    assert await asyncio.to_thread(_probe, alive) == 1
    task = asyncio.create_task(heartbeat(alive, 8056, interval=0.01))
    try:
        await _until_touched(alive, since=stale + 1)
        assert await asyncio.to_thread(_probe, alive) == 0
    finally:
        await _stop(task)


def test_a_daemon_that_never_finished_startup_is_unhealthy(tmp_path: Path) -> None:
    assert _probe(tmp_path / "alive") == 1


async def test_an_unwritable_heartbeat_is_logged_and_retried(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    alive = tmp_path / "missing" / "alive"
    with caplog.at_level(logging.WARNING, logger="app.health.heartbeat"):
        task = asyncio.create_task(heartbeat(alive, 8056, interval=0.01))
        try:
            async with asyncio.timeout(5):
                while not caplog.records:
                    await asyncio.sleep(0.01)
            assert str(alive) in caplog.records[0].getMessage()
            alive.parent.mkdir()
            await _until_touched(alive)
        finally:
            await _stop(task)


def test_the_healthcheck_allows_several_missed_beats() -> None:
    # the image's HEALTHCHECK reads HEARTBEAT_FILE with a limit of 60 seconds
    assert str(HEARTBEAT_FILE) == "/tmp/alive"
    assert HEARTBEAT_INTERVAL * 3 < 60


def test_the_daemon_beats_once_its_web_server_is_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, sigterm=False)
    started: list[str] = []

    async def web_server(*_args: object) -> AsyncMock:
        started.append("web server")
        return AsyncMock()

    async def beat(_path: Path, _port: int) -> None:
        started.append("heartbeat")

    monkeypatch.setattr(main_mod, "start_web_server", web_server)
    monkeypatch.setattr(main_mod, "heartbeat", beat)
    main_mod.main()
    assert started == ["web server", "heartbeat"]


async def test_no_beat_while_the_web_api_does_not_answer(
    tmp_path: Path,
    web_api: dict[str, Exception | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    alive = tmp_path / "alive"
    web_api["failure"] = OSError(24, "too many open files")
    with caplog.at_level(logging.WARNING, logger="app.health.heartbeat"):
        task = asyncio.create_task(heartbeat(alive, 8056, interval=0.01))
        try:
            async with asyncio.timeout(5):
                while len(caplog.records) < 3:
                    await asyncio.sleep(0.01)
            assert await asyncio.to_thread(_probe, alive) == 1
            assert "too many open files" in caplog.records[0].getMessage()
            web_api["failure"] = None
            await _until_touched(alive)
        finally:
            await _stop(task)


async def test_an_unexpected_error_costs_one_beat_not_the_heartbeat(
    tmp_path: Path, web_api: dict[str, Exception | None]
) -> None:
    alive = tmp_path / "alive"
    web_api["failure"] = RuntimeError("can't start new thread")
    task = asyncio.create_task(heartbeat(alive, 8056, interval=0.01))
    try:
        await asyncio.sleep(0.1)
        assert not task.done()
        web_api["failure"] = None
        await _until_touched(alive)
    finally:
        await _stop(task)


@pytest.mark.parametrize("left_by_last_run", [True, False])
def test_a_restarted_daemon_is_unhealthy_until_startup_completes(
    left_by_last_run: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # /tmp/alive outlives `docker restart` and a restart policy's restart
    alive = tmp_path / "alive"
    if left_by_last_run:
        alive.touch()
    _patch_run(monkeypatch, sigterm=False)
    monkeypatch.setattr(main_mod, "HEARTBEAT_FILE", alive)
    verdicts: list[int] = []

    async def connect() -> None:
        verdicts.append(await asyncio.to_thread(_probe, alive))
        raise ConnectionError("broker down")

    mqtt = MagicMock()
    mqtt.connect = connect
    mqtt.disconnect = AsyncMock()
    monkeypatch.setattr(main_mod, "MqttClient", lambda **_k: mqtt)
    with pytest.raises(SystemExit):
        main_mod.main()
    assert verdicts == [1]
