"""Diagnostics download for the config entry and for a single device."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr.const import CONF_PASSWORD, CONF_USERNAME, DOMAIN
from custom_components.smartslydr.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)

ROOMS = [
    {
        "room_name": "Den",
        "device_list": [
            {
                "device_id": "D1",
                "devicename": "Door",
                "petpass": "1",
                "onebutton": "1",
                "wlanmac": "aa:bb:cc:dd:ee:ff",
                "position": 0,
                "status": "device is online",
            },
            {"device_id": "D2", "devicename": "Other", "position": 0},
        ],
    }
]


@pytest.mark.asyncio
async def test_diagnostics_entry_and_device(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="diag@example.com",
        data={CONF_USERNAME: "diag@example.com", CONF_PASSWORD: "pw"},
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices",
        new=AsyncMock(return_value=ROOMS),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=AsyncMock(return_value=[]),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.authenticate",
        new=AsyncMock(return_value=None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        diag = await async_get_config_entry_diagnostics(hass, entry)
        text = json.dumps(diag)  # must be JSON-serializable
        assert "diag@example.com" not in text
        assert "aa:bb:cc:dd:ee:ff" not in text
        assert "onebutton" in text

        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "D1")})
        assert device is not None
        dev_diag = await async_get_device_diagnostics(hass, entry, device)
        json.dumps(dev_diag)
        assert dev_diag["device"]["device_id"] == "D1"
        assert dev_diag["device"]["onebutton"] == "1"
        assert dev_diag["device"]["wlanmac"] == "**REDACTED**"
        assert dev_diag["flag_states"]["onebutton"] is True
        assert "D2" not in json.dumps(dev_diag)

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
