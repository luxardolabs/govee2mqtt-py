"""The Platform API client only hands callers a JSON object (no network: httpx.MockTransport)."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.platform_api.client import GoveeApiClient
from app.platform_api.models import HttpDeviceInfo

FIXTURES = Path(__file__).parent / "test_data"


def _client_answering(body: object) -> GoveeApiClient:
    client = GoveeApiClient("test-key")
    client._client = httpx.AsyncClient(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(
            # explicit bytes: httpx reads json=None as "no body", not the JSON literal null
            lambda _req: httpx.Response(
                200,
                content=json.dumps(body).encode(),
                headers={"content-type": "application/json"},
            )
        ),
    )
    return client


async def test_object_body_is_returned() -> None:
    client = _client_answering({"code": 200, "data": []})
    try:
        assert await client._get("/x") == {"code": 200, "data": []}
    finally:
        await client.close()


@pytest.mark.parametrize(
    "body", [[1, 2], "text", 3, None], ids=["list", "str", "int", "null"]
)
async def test_non_object_body_is_refused(body: object) -> None:
    client = _client_answering(body)
    try:
        with pytest.raises(ValueError, match="not a JSON object"):
            await client._post("/x", {"a": 1})
    finally:
        await client.close()


async def test_target_temperature_is_sent_as_the_capability_struct() -> None:
    """TEMPERATURE_SETTING is a STRUCT whose required fields are temperature and unit."""
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"code": 200})

    listing = json.loads((FIXTURES / "list_devices_issue4.json").read_text())
    heater = HttpDeviceInfo.model_validate(
        next(d for d in listing["data"] if d["sku"] == "H7131")
    )
    client = GoveeApiClient("test-key")
    client._client = httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    )
    try:
        await client.set_target_temperature(heater, "targetTemperature", 70, "F")
    finally:
        await client.close()
    assert sent[0]["payload"]["capability"]["value"] == {
        "temperature": 70,
        "unit": "Fahrenheit",
    }
