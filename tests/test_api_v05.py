"""Coordinator and entity behavior for the SmartSlydr REST API v0.5 fields.

v0.5 reports petpass / onebutton / voicecontrol as "0"/"1" strings in
/devices, adds onebutton and voicecontrol as settable flags, and adds an
``operatedby`` source code to /devices.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr.const import CONF_PASSWORD, CONF_USERNAME, DOMAIN

V05_ROOMS = [
    {
        "room_name": "Family Room",
        "device_list": [
            {
                "device_id": "010006D2",
                "devicename": "Patio Door",
                "petpass": "1",
                "room_name": "Family Room",
                "wlansignal": -48,
                "temperature": 17,
                "humidity": 55,
                "onebutton": "1",
                "voicecontrol": "0",
                "position": 0,
                "error": "002",
                "operatedby": "506",
                "status": "device is online",
            }
        ],
    }
]

LEGACY_ROOMS = [
    {
        "device_list": [
            {
                "device_id": "legacy1",
                "devicename": "Old Door",
                "petpass": [{"slot": "1", "name": "Charlie"}],
                "position": 0,
                "status": "device is online",
            }
        ]
    }
]


@asynccontextmanager
async def _setup(hass, rooms, get_status, set_command=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="v05@example.com",
        data={CONF_USERNAME: "v05@example.com", CONF_PASSWORD: "pw"},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices",
        new=AsyncMock(return_value=rooms),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=get_status,
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.authenticate",
        new=AsyncMock(return_value=None),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.set_command",
        new=set_command or AsyncMock(return_value=[]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        try:
            yield entry
        finally:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


def _state(hass: HomeAssistant, domain: str, unique_id: str):
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    assert entity_id is not None, f"{unique_id} was not registered"
    return hass.states.get(entity_id)


@pytest.mark.asyncio
async def test_v05_flags_come_from_devices_without_operation_get(
    hass: HomeAssistant,
) -> None:
    """With v0.5 data, no extra /operation/get request is spent per poll."""
    get_status = AsyncMock(return_value=[])
    async with _setup(hass, V05_ROOMS, get_status):
        get_status.assert_not_called()
        assert _state(hass, "switch", "010006D2_petpass").state == "on"
        assert _state(hass, "switch", "010006D2_onebutton").state == "on"
        assert _state(hass, "switch", "010006D2_voicecontrol").state == "off"
        # v0.5 petpass is a flag, not a slot list.
        assert "allowed_pets" not in _state(
            hass, "switch", "010006D2_petpass"
        ).attributes


@pytest.mark.asyncio
async def test_operatedby_sensor_decodes_source(hass: HomeAssistant) -> None:
    async with _setup(hass, V05_ROOMS, AsyncMock(return_value=[])):
        state = _state(hass, "sensor", "010006D2_operatedby")
        assert state.state == "RelayTag 5 via Hub 6"
        assert state.attributes["code"] == "506"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["onebutton", "voicecontrol"])
async def test_new_flag_switches_send_their_own_key(
    hass: HomeAssistant, flag: str
) -> None:
    set_command = AsyncMock(return_value=[])
    async with _setup(hass, V05_ROOMS, AsyncMock(return_value=[]), set_command):
        entity_id = er.async_get(hass).async_get_entity_id(
            "switch", DOMAIN, f"010006D2_{flag}"
        )
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": entity_id}, blocking=True
        )
        set_command.assert_awaited_once_with(
            [{"device_id": "010006D2", "commands": [{"key": flag, "value": 0}]}]
        )
        assert hass.states.get(entity_id).state == "off"


@pytest.mark.asyncio
async def test_legacy_slot_list_falls_back_to_operation_get(
    hass: HomeAssistant,
) -> None:
    """Pre-v0.5 backends: petpass state still comes from /operation/get."""
    get_status = AsyncMock(return_value=[{"device_id": "legacy1", "petpass": "on"}])
    async with _setup(hass, LEGACY_ROOMS, get_status):
        get_status.assert_awaited()
        assert get_status.await_args.args[0] == [
            {"device_id": "legacy1", "command": "petpass"}
        ]
        state = _state(hass, "switch", "legacy1_petpass")
        assert state.state == "on"
        assert state.attributes["allowed_pets"] == ["Charlie"]
        # No onebutton/voicecontrol in /devices -> no switches for them.
        reg = er.async_get(hass)
        assert reg.async_get_entity_id("switch", DOMAIN, "legacy1_onebutton") is None
        assert reg.async_get_entity_id("switch", DOMAIN, "legacy1_voicecontrol") is None
