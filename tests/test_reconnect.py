"""A door that comes back online gets its position read again (issue #4)."""

from __future__ import annotations

import copy
from datetime import timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant

from custom_components.smartslydr import (
    FAST_POLL_INTERVAL_S,
    RECONNECT_FAST_POLL_COOLDOWN_S,
)
from custom_components.smartslydr.api_client import SmartSlydrRateLimitError

from .test_issue4 import _Backend, _coordinator, _entity_id, _rooms, _setup

FAST = timedelta(seconds=FAST_POLL_INTERVAL_S)


class _FlappingBackend(_Backend):
    """A backend whose /devices status, or the door itself, can go away."""

    def __init__(self, devices_position: int) -> None:
        super().__init__(devices_position)
        self.status = "device is online"
        self.listed = True

    async def _devices(self):
        rooms = copy.deepcopy(_rooms(self.devices_position))
        rooms[0]["device_list"][0]["status"] = self.status
        if not self.listed:
            rooms[0]["device_list"] = []
        return rooms


def _position_reads(backend: _Backend) -> int:
    return sum(
        any(cmd["command"] == "position" for cmd in call.args[0])
        for call in backend.get_status.await_args_list
    )


def _position(hass: HomeAssistant):
    return hass.states.get(_entity_id(hass)).attributes.get("current_position")


async def _poll(hass: HomeAssistant, coordinator) -> None:
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def _drop_and_return(hass, backend, coordinator) -> None:
    backend.status = "device is offline"
    await _poll(hass, coordinator)
    backend.status = "device is online"
    await _poll(hass, coordinator)


async def test_reconnect_reads_the_position_again(hass) -> None:
    backend = _FlappingBackend(devices_position=0)
    set_command = AsyncMock(return_value=[])
    async with _setup(hass, backend, set_command) as entry:
        coordinator = _coordinator(hass, entry)
        assert coordinator.update_interval != FAST
        assert _position_reads(backend) == 0

        backend.status = "device is offline"
        await _poll(hass, coordinator)
        assert hass.states.get(_entity_id(hass)).state == "unavailable"
        assert _position_reads(backend) == 0

        backend.status = "device is online"
        backend.live_position = 70
        await _poll(hass, coordinator)
        assert _position_reads(backend) == 1
        assert _position(hass) == 70
        assert coordinator.fast_poll_active
        assert coordinator.update_interval == FAST
        # It only reads. Nothing here may move a door.
        set_command.assert_not_awaited()


async def test_reading_from_before_the_drop_is_discarded(hass) -> None:
    """Without the drop the old reading would be kept for 15 minutes."""
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        backend.live_position = 25
        coordinator.fast_poll_active = True
        await _poll(hass, coordinator)
        coordinator.fast_poll_active = False
        assert _position(hass) == 25

        backend.live_position = None  # /operation/get has no answer
        await _poll(hass, coordinator)
        assert _position(hass) == 25
        await _drop_and_return(hass, backend, coordinator)
        assert _position(hass) == 0


async def test_door_missing_from_devices_counts_as_a_drop(hass) -> None:
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        backend.listed = False
        await _poll(hass, coordinator)
        await _poll(hass, coordinator)
        backend.listed = True
        backend.live_position = 40
        await _poll(hass, coordinator)
        assert _position(hass) == 40


async def test_steady_door_costs_no_extra_requests(hass) -> None:
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        for _ in range(3):
            await _poll(hass, coordinator)
        assert _position_reads(backend) == 0
        assert not coordinator.fast_poll_active


async def test_flapping_door_does_not_keep_fast_polling(hass) -> None:
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        await _drop_and_return(hass, backend, coordinator)
        assert coordinator.fast_poll_active
        coordinator._restore_handle()
        coordinator._restore_default_interval(None)

        # Back again within the cooldown: one read, no new window.
        reads = _position_reads(backend)
        await _drop_and_return(hass, backend, coordinator)
        assert _position_reads(backend) == reads + 1
        assert not coordinator.fast_poll_active

        coordinator.next_reconnect_fast_poll -= RECONNECT_FAST_POLL_COOLDOWN_S
        await _drop_and_return(hass, backend, coordinator)
        assert coordinator.fast_poll_active


async def test_rate_limited_reconnect_starts_no_fast_polling(hass) -> None:
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        backend.get_status.side_effect = SmartSlydrRateLimitError("429")
        await _drop_and_return(hass, backend, coordinator)
        assert not coordinator.fast_poll_active


async def test_cloud_that_never_says_offline_triggers_nothing(hass) -> None:
    """The reported door: the app showed it offline, the API did not."""
    backend = _FlappingBackend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        backend.live_position = 70  # nobody asks for it
        await _poll(hass, coordinator)
        await _poll(hass, coordinator)
        assert _position_reads(backend) == 0
        assert _position(hass) == 0
