"""Scene lists are cached per device, so no caller can turn page loads into Govee cloud calls."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.platform_api import client as client_mod
from app.platform_api.client import GoveeApiClient
from app.platform_api.models import DeviceCapabilityKind


def _device(device_id: str) -> MagicMock:
    dev = MagicMock()
    dev.device = device_id
    dev.capabilities = []
    dev.capability_by_instance.return_value = None
    return dev


def _client(
    monkeypatch: pytest.MonkeyPatch, scenes: AsyncMock, diy: AsyncMock
) -> GoveeApiClient:
    api = GoveeApiClient("test-key")
    monkeypatch.setattr(api, "get_device_scenes", scenes)
    monkeypatch.setattr(api, "get_device_diy_scenes", diy)
    return api


async def test_repeat_listing_spends_one_round_of_cloud_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenes, diy = AsyncMock(return_value=[]), AsyncMock(return_value=[])
    api = _client(monkeypatch, scenes, diy)
    dev = _device("AA:01")
    for _ in range(25):  # a page reloading an <img> in a loop
        await api.list_scene_names(dev)
    assert scenes.await_count == 1
    assert diy.await_count == 1
    await api.close()


async def test_cache_is_per_device_and_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod, "_clock", lambda: now[0])
    scenes, diy = AsyncMock(return_value=[]), AsyncMock(return_value=[])
    api = _client(monkeypatch, scenes, diy)
    await api.list_scene_names(_device("AA:01"))
    await api.list_scene_names(_device("AA:02"))
    assert scenes.await_count == 2
    now[0] += client_mod.SCENE_CACHE_SECONDS + 1
    await api.list_scene_names(_device("AA:01"))
    assert scenes.await_count == 3
    await api.close()


async def test_a_failed_fetch_is_retried_sooner_but_still_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod, "_clock", lambda: now[0])
    scenes = AsyncMock(side_effect=OSError("cloud down"))
    api = _client(monkeypatch, scenes, AsyncMock(return_value=[]))
    for _ in range(10):
        await api.list_scene_names(_device("AA:01"))
    assert scenes.await_count == 1  # an outage does not unbound the calls
    now[0] += client_mod.SCENE_RETRY_SECONDS + 1
    await api.list_scene_names(_device("AA:01"))
    assert scenes.await_count == 2
    await api.close()


async def test_listing_keeps_the_leading_no_scene_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opt = MagicMock()
    opt.name = "Sunrise"
    cap = MagicMock()
    cap.kind = DeviceCapabilityKind.DYNAMIC_SCENE
    cap.parameters.options = [opt]
    api = _client(
        monkeypatch, AsyncMock(return_value=[cap]), AsyncMock(return_value=[])
    )
    first = await api.list_scene_names(_device("AA:01"))
    again = await api.list_scene_names(_device("AA:01"))  # served from the cache
    assert first == ["", "Sunrise"]
    assert again == ["", "Sunrise"]
    await api.close()


async def test_concurrent_listings_share_one_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def slow_scenes(_dev: object) -> list[object]:
        await release.wait()
        return []

    scenes = AsyncMock(side_effect=slow_scenes)
    diy = AsyncMock(return_value=[])
    api = _client(monkeypatch, scenes, diy)
    dev = _device("AA:01")
    tasks = [asyncio.create_task(api.list_scene_names(dev)) for _ in range(6)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*tasks)
    assert scenes.await_count == 1
    assert diy.await_count == 1
    await api.close()


async def test_retry_window_starts_when_the_fetch_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod, "_clock", lambda: now[0])

    async def hanging_then_failing(_dev: object) -> list[object]:
        now[0] += 2 * client_mod.TIMEOUT  # the cloud hangs to the timeout, then fails
        raise OSError("cloud down")

    scenes = AsyncMock(side_effect=hanging_then_failing)
    api = _client(monkeypatch, scenes, AsyncMock(return_value=[]))
    await api.list_scene_names(_device("AA:01"))
    now[0] += 1
    await api.list_scene_names(_device("AA:01"))
    assert scenes.await_count == 1  # still inside the retry window
    now[0] += client_mod.SCENE_RETRY_SECONDS
    await api.list_scene_names(_device("AA:01"))
    assert scenes.await_count == 2
    await api.close()
