"""Entities appear for devices/fields that show up after setup.

Previously entities were only created when the entry was set up, so a
door added in the LycheeThings app, or a firmware update that started
reporting a field, needed a restart or reload to appear.
"""

from __future__ import annotations

import copy
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr.const import CONF_PASSWORD, CONF_USERNAME, DOMAIN

DOOR_A = {
    "device_id": "A",
    "devicename": "Door A",
    "petpass": "0",
    "position": 0,
    "temperature": 20,
    "status": "device is online",
}
DOOR_B = {
    "device_id": "B",
    "devicename": "Door B",
    "petpass": "1",
    "onebutton": "1",
    "position": 50,
    "status": "device is online",
}


def _rooms(*devices):
    return [{"room_name": "Den", "device_list": [copy.deepcopy(d) for d in devices]}]


async def _refresh(hass: HomeAssistant, entry) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()


def _entity_id(hass, domain, unique_id):
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)


@pytest.mark.asyncio
async def test_new_devices_and_fields_are_added_and_removed_ones_go_unavailable(
    hass: HomeAssistant,
) -> None:
    get_devices = AsyncMock(return_value=_rooms(DOOR_A))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="disc@example.com",
        data={CONF_USERNAME: "disc@example.com", CONF_PASSWORD: "pw"},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices", new=get_devices
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=AsyncMock(return_value=[]),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.authenticate",
        new=AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert _entity_id(hass, "cover", "A_cover") is not None
        assert _entity_id(hass, "cover", "B_cover") is None
        assert _entity_id(hass, "switch", "A_onebutton") is None

        # Poll 2: a new door appears, and door A starts reporting
        # onebutton + operatedby (e.g. after a firmware update).
        door_a_v2 = {**DOOR_A, "onebutton": "0", "operatedby": "20"}
        get_devices.return_value = _rooms(door_a_v2, DOOR_B)
        await _refresh(hass, entry)

        for domain, uid in [
            ("cover", "B_cover"),
            ("switch", "B_petpass"),
            ("switch", "B_onebutton"),
            ("sensor", "B_status"),
            ("switch", "A_onebutton"),
            ("sensor", "A_operatedby"),
        ]:
            entity_id = _entity_id(hass, domain, uid)
            assert entity_id is not None, uid
            assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, uid
        assert hass.states.get(_entity_id(hass, "cover", "B_cover")).state == "open"
        assert (
            hass.states.get(_entity_id(hass, "sensor", "A_operatedby")).state
            == "Application"
        )

        # Nothing is added twice on a repeat poll.
        before = len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
        await _refresh(hass, entry)
        after = len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
        assert before == after

        # Poll 3: door B is removed from the account and door A stops
        # reporting temperature. Those entities go unavailable instead of
        # showing their last value forever.
        rooms = _rooms(door_a_v2)
        del rooms[0]["device_list"][0]["temperature"]
        get_devices.return_value = rooms
        await _refresh(hass, entry)

        for domain, uid in [
            ("cover", "B_cover"),
            ("switch", "B_petpass"),
            ("switch", "B_onebutton"),
            ("sensor", "B_status"),
            ("sensor", "A_temperature"),
        ]:
            assert (
                hass.states.get(_entity_id(hass, domain, uid)).state
                == STATE_UNAVAILABLE
            ), uid
        # Door A itself is still fine.
        assert hass.states.get(_entity_id(hass, "cover", "A_cover")).state == "closed"
        assert hass.states.get(_entity_id(hass, "switch", "A_petpass")).state == "off"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
