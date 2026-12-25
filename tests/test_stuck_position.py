"""The cloud's reported position is stuck, so matching commands are ignored.

From issue #4 (Dec 24, 2026): the cloud kept reporting 0 while the door
stood open. Commands to other positions moved the door, every close was
dropped, and all of them were answered "success". A power cycle fixed it.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.smartslydr.const import DOMAIN

from .test_issue4 import (
    _Backend,
    _coordinator,
    _door,
    _entity,
    _entity_id,
    _finish_check,
    _set_position,
    _setup,
)


class _StuckCloud:
    """A real door behind a cloud that may stop updating its position."""

    def __init__(self, backend: _Backend) -> None:
        self.backend = backend
        self.door = backend.live_position
        self.stuck = True

    async def send(self, setcommands):
        value = setcommands[0]["commands"][0]["value"]
        # The cloud drops a command matching the position it reports.
        if value != 200 and value != self.backend.live_position:
            self.door = value
            if not self.stuck:
                self.backend.live_position = value
        return []


@pytest.fixture
def fast(monkeypatch):
    """Run the checks without real waits."""
    for name in (
        "COMMAND_VERIFY_DELAY_S",
        "COMMAND_SPACING_S",
        "POSITION_STUCK_MIN_AGE_S",
    ):
        monkeypatch.setattr(f"custom_components.smartslydr.cover.{name}", 0)


def _stuck_issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"position_stuck_{entry.entry_id}_dev1"
    )


def _backend(position: int = 0) -> _Backend:
    backend = _Backend(devices_position=position)
    backend.live_position = position
    return backend


async def _finish_stuck_check(entity) -> None:
    if entity._stuck_task is not None:
        await entity._stuck_task


async def _stop(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "cover", "stop_cover", {"entity_id": _entity_id(hass)}, blocking=True
    )


async def test_close_ignored_by_a_stuck_cloud_raises_repair(
    hass, fast, caplog
) -> None:
    """The reported sequence: the open works, the close is dropped."""
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        assert cloud.door == 70
        assert _stuck_issue(hass, entry) is None

        await _set_position(hass, 0)
        await _finish_stuck_check(entity)
        assert cloud.door == 70  # still open
        issue = _stuck_issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == "position_stuck"
        assert issue.translation_placeholders["door"] == "Patio Door"
        assert issue.translation_placeholders["position"] == "0"
        assert not issue.is_fixable
        assert "looks stuck at 0%" in caplog.text

        # Another ignored close keeps the one card and logs nothing new.
        await _set_position(hass, 0)
        await _finish_stuck_check(entity)
        assert caplog.text.count("looks stuck") == 1

        # After a power cycle the position is reported again.
        cloud.stuck = False
        await _set_position(hass, 50)
        await _finish_check(entity)
        assert _stuck_issue(hass, entry) is None
        assert entity._unreported_move is None


async def test_a_poll_with_a_new_position_clears_the_repair(hass, fast) -> None:
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        await _set_position(hass, 0)
        await _finish_stuck_check(entity)
        assert _stuck_issue(hass, entry) is not None

        backend.live_position = None
        backend.devices_position = 70
        await _coordinator(hass, entry).async_refresh()
        await hass.async_block_till_done()
        assert _stuck_issue(hass, entry) is None


async def test_close_on_a_closed_door_is_not_flagged(hass, fast) -> None:
    """A repeated close is normal when nothing suggests a stuck position."""
    backend = _backend()
    async with _setup(hass, backend, _door(backend)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 0)
        assert entity._stuck_task is None
        assert _stuck_issue(hass, entry) is None


async def test_working_door_is_not_flagged(hass, fast) -> None:
    """Open, close, close again: the reported position followed the door."""
    backend = _backend()
    async with _setup(hass, backend, _door(backend)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 100)
        await _finish_check(entity)
        assert entity._unreported_move is None
        await _set_position(hass, 0)
        await _finish_check(entity)
        await _set_position(hass, 0)
        assert entity._stuck_task is None
        assert _stuck_issue(hass, entry) is None


async def test_slow_cloud_is_not_flagged(hass, monkeypatch) -> None:
    """The move shows up while the check is still waiting."""
    base = "custom_components.smartslydr.cover."
    monkeypatch.setattr(base + "COMMAND_VERIFY_DELAY_S", 0)
    monkeypatch.setattr(base + "COMMAND_SPACING_S", 0)
    monkeypatch.setattr(base + "POSITION_STUCK_MIN_AGE_S", 0.5)
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        await _set_position(hass, 0)
        task = entity._stuck_task
        assert task is not None
        await asyncio.sleep(0.05)
        assert not task.done()
        backend.live_position = 70
        await task
        assert _stuck_issue(hass, entry) is None
        state = hass.states.get(_entity_id(hass))
        assert state.attributes["current_position"] == 70


async def test_unreadable_position_concludes_nothing(hass, fast) -> None:
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        await _set_position(hass, 0)
        task = entity._stuck_task
        backend.live_position = None
        await task
        assert _stuck_issue(hass, entry) is None


async def test_open_cut_short_by_a_stop_is_not_flagged(hass, fast) -> None:
    """Stopped at once, the door can rightly still report 0."""
    backend = _backend()
    async with _setup(hass, backend, _door(backend, moves_on=set())) as entry:
        entity = _entity(hass)
        await _set_position(hass, 100)
        await _stop(hass)
        assert entity._unreported_move is None
        await _set_position(hass, 0)
        assert entity._stuck_task is None
        assert _stuck_issue(hass, entry) is None


async def test_stop_long_after_the_move_keeps_the_sign(hass, fast) -> None:
    """The report's stop-then-close attempts still count."""
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        reported, moved_at = entity._unreported_move
        entity._unreported_move = (reported, moved_at - 60)
        await _stop(hass)
        await _set_position(hass, 0)
        await _finish_stuck_check(entity)
        assert _stuck_issue(hass, entry) is not None


async def test_newer_command_cancels_the_check(hass, monkeypatch) -> None:
    base = "custom_components.smartslydr.cover."
    monkeypatch.setattr(base + "COMMAND_VERIFY_DELAY_S", 0)
    monkeypatch.setattr(base + "COMMAND_SPACING_S", 0)
    monkeypatch.setattr(base + "POSITION_STUCK_MIN_AGE_S", 60)
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        await _set_position(hass, 0)
        task = entity._stuck_task
        assert task is not None and not task.done()
        await _set_position(hass, 5)
        await _finish_check(entity)
        assert task.cancelled()
        assert _stuck_issue(hass, entry) is None


async def test_unload_removes_the_repair(hass, fast) -> None:
    backend = _backend()
    cloud = _StuckCloud(backend)
    async with _setup(hass, backend, AsyncMock(side_effect=cloud.send)) as entry:
        entity = _entity(hass)
        await _set_position(hass, 70)
        await _finish_check(entity)
        await _set_position(hass, 0)
        await _finish_stuck_check(entity)
        assert _stuck_issue(hass, entry) is not None
    assert _stuck_issue(hass, entry) is None
