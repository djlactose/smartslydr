# config/custom_components/smartslydr/diagnostics.py
"""Diagnostics download for the SmartSlydr integration."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .const import DOMAIN
from .helpers import TOGGLE_FLAGS, iter_devices

# Keys whose values get replaced with REDACTED before the JSON is shown
# to the user. Account email and credentials are obvious; tokens are
# defense-in-depth (api_client._log_response already redacts them in
# the normal log path, but coordinator_data could still surface them
# if a future change widens what's stored there).
TO_REDACT = {
    "username",
    "password",
    "access_token",
    "refresh_token",
    "email",
    "wlanmac",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return a redacted snapshot of entry + coordinator state."""
    bucket = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = bucket.get("coordinator")

    snapshot: Any = None
    if coordinator is not None and coordinator.data is not None:
        if is_dataclass(coordinator.data):
            snapshot = asdict(coordinator.data)
        else:
            snapshot = coordinator.data

    return {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "pref_disable_polling": entry.pref_disable_polling,
            "options": async_redact_data(dict(entry.options), TO_REDACT),
            "data": async_redact_data(dict(entry.data), TO_REDACT),
        },
        "coordinator_data": async_redact_data(snapshot or {}, TO_REDACT),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return a redacted snapshot of one device's raw /devices entry.

    Without this handler Home Assistant offers no "Download diagnostics"
    on the device page at all - only on the integration entry - which is
    where users naturally look when one door is missing an entity.
    """
    device_id = next(
        (ident for domain, ident in device.identifiers if domain == DOMAIN), None
    )
    bucket = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = bucket.get("coordinator")
    data = coordinator.data if coordinator is not None else None

    raw = next(
        (dev for dev in iter_devices(data) if dev.get("device_id") == device_id),
        None,
    )
    flag_states = {
        flag: data.flag_states(flag).get(device_id) if data is not None else None
        for flag in TOGGLE_FLAGS
    }
    return {
        "device_id": device_id,
        # The device exactly as /devices last reported it. A field missing
        # here (e.g. onebutton) is why its entity wasn't created.
        "device": async_redact_data(raw, TO_REDACT) if raw is not None else None,
        "flag_states": flag_states,
        "last_update_success": (
            coordinator.last_update_success if coordinator is not None else None
        ),
    }
