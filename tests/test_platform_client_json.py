"""The Platform API client only hands callers a JSON object (no network: httpx.MockTransport)."""

import json

import httpx
import pytest

from app.platform_api.client import GoveeApiClient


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
