"""Regression tests for four bugs found in a code review.

1. The cover's 2s debounce dropped any position command in the window,
   so Close right after Open (or a retry after a failure) was ignored.
2. A token refresh that answered 200 without a token raised a bare
   KeyError/TypeError and kept the bad refresh token, so every later
   call failed the same way until a reload.
3. A token the backend rejected early (401/403) was reused until its
   local expiry instead of signing in again.
4. A door /devices reports as offline stayed available with its last
   position shown as current.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp import ClientSession
from aioresponses import aioresponses
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr.api_client import (
    SmartSlydrApiClient,
    SmartSlydrRateLimitError,
)
from custom_components.smartslydr.const import CONF_PASSWORD, CONF_USERNAME, DOMAIN
from custom_components.smartslydr.helpers import device_is_offline

BASE = "https://test.example/prod"


@pytest.fixture
async def session() -> ClientSession:
    s = ClientSession()
    try:
        yield s
    finally:
        await s.close()


def _rooms(status: str = "device is online") -> list:
    return [
        {
            "device_list": [
                {
                    "device_id": "dev1",
                    "devicename": "Patio Door",
                    "position": 100,
                    "petpass": "0",
                    "status": status,
                }
            ]
        }
    ]


@asynccontextmanager
async def _setup(hass: HomeAssistant, set_command: AsyncMock, rooms: list):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="fix@example.com",
        data={CONF_USERNAME: "fix@example.com", CONF_PASSWORD: "pw"},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices",
        new=AsyncMock(return_value=rooms),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=AsyncMock(return_value=[]),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.authenticate",
        new=AsyncMock(return_value=None),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.set_command",
        new=set_command,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        try:
            yield entry
        finally:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, domain: str, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


def _sent_positions(set_command: AsyncMock) -> list[int]:
    return [
        call.args[0][0]["commands"][0]["value"] for call in set_command.call_args_list
    ]


# ---------------------------------------------------------------------
# 1. Debounce
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_right_after_open_is_sent(hass: HomeAssistant) -> None:
    set_command = AsyncMock(return_value=[])
    async with _setup(hass, set_command, _rooms()):
        entity_id = _entity_id(hass, "cover", "dev1_cover")
        await hass.services.async_call(
            "cover", "close_cover", {"entity_id": entity_id}, blocking=True
        )
        await hass.services.async_call(
            "cover", "open_cover", {"entity_id": entity_id}, blocking=True
        )
        assert _sent_positions(set_command) == [0, 100]


@pytest.mark.asyncio
async def test_repeat_of_same_target_is_still_debounced(hass: HomeAssistant) -> None:
    set_command = AsyncMock(return_value=[])
    async with _setup(hass, set_command, _rooms()):
        entity_id = _entity_id(hass, "cover", "dev1_cover")
        for _ in range(2):
            await hass.services.async_call(
                "cover",
                "set_cover_position",
                {"entity_id": entity_id, "position": 40},
                blocking=True,
            )
        assert _sent_positions(set_command) == [40]


@pytest.mark.asyncio
async def test_retry_after_failed_command_is_sent(hass: HomeAssistant) -> None:
    set_command = AsyncMock(side_effect=[SmartSlydrRateLimitError("HTTP 429"), []])
    async with _setup(hass, set_command, _rooms()):
        entity_id = _entity_id(hass, "cover", "dev1_cover")
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "cover", "close_cover", {"entity_id": entity_id}, blocking=True
            )
        await hass.services.async_call(
            "cover", "close_cover", {"entity_id": entity_id}, blocking=True
        )
        assert _sent_positions(set_command) == [0, 0]


# ---------------------------------------------------------------------
# 2. Token refresh without a token
# ---------------------------------------------------------------------


def _expire(client: SmartSlydrApiClient) -> None:
    client._token_expires = datetime.now(timezone.utc) - timedelta(seconds=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refresh_reply",
    [
        {"payload": {"statusCode": 400, "message": "bad token"}},
        {"payload": {"errorType": "Error", "errorMessage": "boom"}},
        {"body": "<html>oops</html>", "content_type": "text/html"},
    ],
)
async def test_refresh_without_token_falls_back_to_sign_in(
    session: ClientSession, refresh_reply: dict
) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.post(f"{BASE}/token", status=200, **refresh_reply)
        m.post(f"{BASE}/auth", payload={"access_token": "tok2", "refresh_token": "r2"})
        m.get(f"{BASE}/devices", payload={"room_lists": []}, repeat=True)

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        await client.get_devices()
        _expire(client)
        assert await client.get_devices() == []
        assert client._access_token == "tok2"
        assert client._refresh_token_value == "r2"


@pytest.mark.asyncio
async def test_refresh_keeps_rotated_refresh_token(session: ClientSession) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.post(f"{BASE}/token", payload={"access_token": "tok2", "refresh_token": "r2"})
        m.get(f"{BASE}/devices", payload={"room_lists": []}, repeat=True)

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        await client.get_devices()
        _expire(client)
        await client.get_devices()
        assert client._access_token == "tok2"
        assert client._refresh_token_value == "r2"


@pytest.mark.asyncio
async def test_refresh_rate_limit_still_propagates(session: ClientSession) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.post(f"{BASE}/token", status=429)
        m.get(f"{BASE}/devices", payload={"room_lists": []}, repeat=True)

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        await client.get_devices()
        _expire(client)
        with pytest.raises(SmartSlydrRateLimitError):
            await client.get_devices()
        # Not a sign the refresh token is bad - kept for the next try.
        assert client._refresh_token_value == "r1"


# ---------------------------------------------------------------------
# 3. Sign in again on 401/403
# ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_token_signs_in_again_for_reads(
    session: ClientSession, status: int
) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.get(f"{BASE}/devices", status=status)
        m.post(f"{BASE}/token", payload={"access_token": "tok2"})
        m.get(f"{BASE}/devices", payload={"room_lists": [{"device_list": []}]})

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        assert await client.get_devices() == [{"device_list": []}]
        assert client._access_token == "tok2"

        sent = [
            call.kwargs["headers"]["Authorization"]
            for (method, url), calls in m.requests.items()
            if method == "GET"
            for call in calls
        ]
        assert sent == ["tok1", "tok2"]


@pytest.mark.asyncio
async def test_rejected_token_signs_in_again_for_commands(
    session: ClientSession,
) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.post(f"{BASE}/operation", status=401)
        m.post(f"{BASE}/token", payload={"access_token": "tok2"})
        m.post(
            f"{BASE}/operation",
            payload={"statusCode": 200, "response": [{"device_id": "d", "status": "success"}]},
        )

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        result = await client.set_command(
            [{"device_id": "d", "commands": [{"key": "position", "value": 0}]}]
        )
        assert result == [{"device_id": "d", "status": "success"}]


@pytest.mark.asyncio
async def test_second_rejection_is_raised_not_looped(session: ClientSession) -> None:
    with aioresponses() as m:
        m.post(f"{BASE}/auth", payload={"access_token": "tok1", "refresh_token": "r1"})
        m.post(f"{BASE}/token", payload={"access_token": "tok2"})
        m.get(f"{BASE}/devices", status=401, repeat=True)

        client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
        with pytest.raises(aiohttp.ClientResponseError) as excinfo:
            await client.get_devices()
        assert excinfo.value.status == 401
        devices_calls = sum(
            len(calls) for (method, _url), calls in m.requests.items() if method == "GET"
        )
        assert devices_calls == 2


# ---------------------------------------------------------------------
# 4. Offline doors
# ---------------------------------------------------------------------


def test_device_is_offline() -> None:
    assert device_is_offline({"status": "device is offline"})
    assert device_is_offline({"status": "Offline"})
    assert not device_is_offline({"status": "device is online"})
    assert not device_is_offline({})
    assert not device_is_offline({"status": None})
    assert not device_is_offline(None)


@pytest.mark.asyncio
async def test_offline_door_is_unavailable(hass: HomeAssistant) -> None:
    async with _setup(hass, AsyncMock(return_value=[]), _rooms("device is offline")):
        cover = hass.states.get(_entity_id(hass, "cover", "dev1_cover"))
        petpass = hass.states.get(_entity_id(hass, "switch", "dev1_petpass"))
        status = hass.states.get(_entity_id(hass, "sensor", "dev1_status"))
        assert cover.state == STATE_UNAVAILABLE
        assert petpass.state == STATE_UNAVAILABLE
        # The status sensor stays up - it is what says the door is offline.
        assert status.state == "device is offline"


@pytest.mark.asyncio
async def test_online_door_is_available(hass: HomeAssistant) -> None:
    async with _setup(hass, AsyncMock(return_value=[]), _rooms()):
        cover = hass.states.get(_entity_id(hass, "cover", "dev1_cover"))
        assert cover.state != STATE_UNAVAILABLE
