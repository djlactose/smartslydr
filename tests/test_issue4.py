"""Regression tests for issue #4: cover state out of sync with the door.

Three integration-side faults fed that report:

- /operation answers HTTP 200 with a per-device ``status``, and a
  command the cloud refused (status other than "success") was treated
  as sent.
- A bogus auto-calibration (0.29s stored for a full traversal) made
  every move animate to its target in one second, so the card claimed
  "open" ~1.3s after any command; and each calibration write reloaded
  the whole entry, taking every entity unavailable.
- Position came only from /devices, the cloud's stored copy, which the
  report shows lagging the real door. After a command the live
  /operation/get position is now asked for and preferred.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientSession
from aioresponses import aioresponses
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr.api_client import (
    SmartSlydrApiClient,
    SmartSlydrCommandRejectedError,
)
from custom_components.smartslydr.const import (
    CALIBRATED_DURATION_OPTION_PREFIX,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_MOVE_DURATION,
    DOMAIN,
)

BASE = "https://test.example/prod"


def _rooms(position: int) -> list:
    return [
        {
            "device_list": [
                {
                    "device_id": "dev1",
                    "devicename": "Patio Door",
                    "petpass": "0",
                    "onebutton": "1",
                    "voicecontrol": "0",
                    "position": position,
                    "status": "device is online",
                }
            ]
        }
    ]


# ---------------------------------------------------------------------
# set_command response checking
# ---------------------------------------------------------------------


@pytest.fixture
async def session() -> ClientSession:
    s = ClientSession()
    try:
        yield s
    finally:
        await s.close()


def _client(session: ClientSession) -> SmartSlydrApiClient:
    client = SmartSlydrApiClient("u", "p", session, base_url=BASE)
    client._access_token = "tok"
    client._token_expires = datetime.now(timezone.utc) + timedelta(minutes=10)
    return client


@pytest.mark.asyncio
async def test_set_command_rejected_device_status_raises(session) -> None:
    client = _client(session)
    with aioresponses() as m:
        m.post(
            f"{BASE}/operation",
            payload={
                "statusCode": 200,
                "response": [{"device_id": "dev1", "status": "device is offline"}],
            },
        )
        with pytest.raises(SmartSlydrCommandRejectedError) as excinfo:
            await client.set_command([{"device_id": "dev1", "commands": []}])
    assert "device is offline" in str(excinfo.value)


@pytest.mark.asyncio
async def test_set_command_rejected_status_code_raises(session) -> None:
    client = _client(session)
    with aioresponses() as m:
        m.post(f"{BASE}/operation", payload={"statusCode": 500, "response": []})
        with pytest.raises(SmartSlydrCommandRejectedError):
            await client.set_command([{"device_id": "dev1", "commands": []}])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"statusCode": 200, "response": [{"device_id": "dev1", "status": "success"}]},
        {"statusCode": 200, "response": [{"device_id": "dev1", "status": "Success"}]},
        # A trimmed body without statuses is still accepted.
        {"response": [{"device_id": "dev1"}]},
        {},
    ],
)
async def test_set_command_accepted_bodies(session, body) -> None:
    client = _client(session)
    with aioresponses() as m:
        m.post(f"{BASE}/operation", payload=body)
        await client.set_command([{"device_id": "dev1", "commands": []}])


# ---------------------------------------------------------------------
# Entity-level behaviour
# ---------------------------------------------------------------------


class _Backend:
    """Mutable fake backend: /devices position and /operation/get answers."""

    def __init__(self, devices_position: int) -> None:
        self.devices_position = devices_position
        self.live_position: int | None = None
        self.get_devices = AsyncMock(side_effect=self._devices)
        self.get_status = AsyncMock(side_effect=self._status)

    async def _devices(self):
        return copy.deepcopy(_rooms(self.devices_position))

    async def _status(self, commands):
        out = []
        for cmd in commands:
            if cmd["command"] == "position" and self.live_position is not None:
                out.append(
                    {
                        "device_id": cmd["device_id"],
                        "position": self.live_position,
                        "status": "success",
                    }
                )
        return out


@asynccontextmanager
async def _setup(
    hass, backend: _Backend, set_command=None, options=None, pref_disable_polling=False
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="issue4@example.com",
        data={CONF_USERNAME: "issue4@example.com", CONF_PASSWORD: "pw"},
        options=options or {},
        pref_disable_polling=pref_disable_polling,
        version=2,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices",
        new=backend.get_devices,
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=backend.get_status,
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


def _entity_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("cover", DOMAIN, "dev1_cover")
    assert entity_id is not None
    return entity_id


def _entity(hass: HomeAssistant):
    return hass.data["entity_components"]["cover"].get_entity(_entity_id(hass))


def _coordinator(hass: HomeAssistant, entry):
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


@pytest.mark.asyncio
async def test_cover_rejected_command_raises_and_rolls_back(hass) -> None:
    backend = _Backend(devices_position=0)
    set_command = AsyncMock(
        side_effect=SmartSlydrCommandRejectedError(
            "SmartSlydr did not accept the command (failed)"
        )
    )
    async with _setup(hass, backend, set_command):
        entity_id = _entity_id(hass)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "cover",
                "set_cover_position",
                {"entity_id": entity_id, "position": 25},
                blocking=True,
            )
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state.state == "closed"
        assert state.attributes["current_position"] == 0


@pytest.mark.asyncio
async def test_idle_poll_does_not_ask_for_live_position(hass) -> None:
    """v0.5 idle polls still cost one request."""
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        await _coordinator(hass, entry).async_refresh()
        backend.get_status.assert_not_called()


@pytest.mark.asyncio
async def test_live_position_wins_after_command_until_devices_moves(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        entity_id = _entity_id(hass)

        # Door is really open; the cloud's /devices copy still says 0.
        backend.live_position = 25
        coordinator.fast_poll_active = True
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert backend.get_status.await_args.args[0] == [
            {"device_id": "dev1", "command": "position"}
        ]
        state = hass.states.get(entity_id)
        assert state.attributes["current_position"] == 25
        assert state.state == "open"

        # Fast window over: no more live reads, but /devices hasn't moved,
        # so the live reading is kept instead of flipping back to closed.
        coordinator.fast_poll_active = False
        calls = backend.get_status.await_count
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert backend.get_status.await_count == calls
        assert hass.states.get(entity_id).attributes["current_position"] == 25

        # /devices finally reports something new (door moved by hand):
        # it is newer than the live reading, so it wins.
        backend.devices_position = 50
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).attributes["current_position"] == 50


@pytest.mark.asyncio
async def test_failed_live_position_falls_back_to_devices(hass) -> None:
    backend = _Backend(devices_position=40)
    backend.get_status.side_effect = RuntimeError("Sandbox.Timedout")
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        coordinator.fast_poll_active = True
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.last_update_success
        assert hass.states.get(_entity_id(hass)).attributes["current_position"] == 40


@pytest.mark.asyncio
async def test_command_turns_on_live_position_reads(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        await hass.services.async_call(
            "cover",
            "set_cover_position",
            {"entity_id": _entity_id(hass), "position": 25},
            blocking=True,
        )
        coordinator = _coordinator(hass, entry)
        assert coordinator.fast_poll_active
        await coordinator.async_refresh()
        commands = backend.get_status.await_args.args[0]
        assert {"device_id": "dev1", "command": "position"} in commands


@pytest.mark.asyncio
async def test_bogus_stored_calibration_is_ignored(hass) -> None:
    """The 0.29s value from the report must not drive the animation."""
    backend = _Backend(devices_position=0)
    options = {f"{CALIBRATED_DURATION_OPTION_PREFIX}dev1": 0.29}
    async with _setup(hass, backend, options=options):
        assert _entity(hass)._move_duration_seconds() == DEFAULT_MOVE_DURATION


@pytest.mark.asyncio
async def test_plausible_stored_calibration_is_used(hass) -> None:
    backend = _Backend(devices_position=0)
    options = {f"{CALIBRATED_DURATION_OPTION_PREFIX}dev1": 14.5}
    async with _setup(hass, backend, options=options):
        assert _entity(hass)._move_duration_seconds() == 14.5


@pytest.mark.asyncio
async def test_too_short_calibration_sample_is_discarded(hass) -> None:
    backend = _Backend(devices_position=100)
    async with _setup(hass, backend) as entry:
        entity = _entity(hass)
        entity._start_calibration_if_full_traversal(0, 100)
        # The poll already says 100 (door was open, or the cloud echoed
        # the command): the start wasn't confirmed, nothing is tracked.
        assert entity._calibration_pending is None

        backend.devices_position = 0
        await _coordinator(hass, entry).async_refresh()
        entity._start_calibration_if_full_traversal(0, 100)
        assert entity._calibration_pending is not None
        # Target reached "instantly": not a real traversal.
        backend.devices_position = 100
        await _coordinator(hass, entry).async_refresh()
        await hass.async_block_till_done()
        assert entity._calibration_pending is None
        assert f"{CALIBRATED_DURATION_OPTION_PREFIX}dev1" not in entry.options


@pytest.mark.asyncio
async def test_calibration_write_does_not_reload_entry(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        _entity(hass)._persist_calibration(12.0)
        await hass.async_block_till_done()
        assert entry.options[f"{CALIBRATED_DURATION_OPTION_PREFIX}dev1"] == 12.0
        assert entry.state is ConfigEntryState.LOADED
        # A reload would have built a new coordinator.
        assert _coordinator(hass, entry) is coordinator


@pytest.mark.asyncio
async def test_real_options_change_still_reloads(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "scan_interval": 600}
        )
        await hass.async_block_till_done()
        assert _coordinator(hass, entry) is not coordinator


@pytest.mark.asyncio
async def test_poll_still_at_origin_does_not_snap_back(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend):
        entity = _entity(hass)
        now = hass.loop.time()
        entity._move_origin = (0, now)
        assert entity._still_at_origin(0)
        assert not entity._still_at_origin(60)
        # After a full move duration a door still at its start didn't move.
        entity._move_origin = (0, now - DEFAULT_MOVE_DURATION - 1)
        assert not entity._still_at_origin(0)


@pytest.mark.asyncio
async def test_live_position_expires(hass) -> None:
    """A carried reading doesn't outlive LIVE_POSITION_MAX_AGE_S."""
    from custom_components.smartslydr import LIVE_POSITION_MAX_AGE_S

    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        coordinator = _coordinator(hass, entry)
        backend.live_position = 25
        coordinator.fast_poll_active = True
        await coordinator.async_refresh()
        coordinator.fast_poll_active = False
        read_at = coordinator.data.live_positions["dev1"][2]
        with patch(
            "custom_components.smartslydr.time.monotonic",
            return_value=read_at + LIVE_POSITION_MAX_AGE_S + 1,
        ):
            await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert "dev1" not in coordinator.data.live_positions
        assert hass.states.get(_entity_id(hass)).attributes["current_position"] == 0


@pytest.mark.asyncio
async def test_polling_disabled_raises_repair_issue(hass) -> None:
    """The reporter's entry had polling off, so nothing ever polled."""
    from homeassistant.helpers import issue_registry as ir

    backend = _Backend(devices_position=0)
    async with _setup(hass, backend, pref_disable_polling=True) as entry:
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"polling_disabled_{entry.entry_id}"
        )
        assert issue is not None
        assert issue.translation_key == "polling_disabled"


@pytest.mark.asyncio
async def test_polling_enabled_has_no_repair_issue(hass) -> None:
    from homeassistant.helpers import issue_registry as ir

    backend = _Backend(devices_position=0)
    async with _setup(hass, backend) as entry:
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"polling_disabled_{entry.entry_id}"
            )
            is None
        )


# ---------------------------------------------------------------------
# Cloud accepts the command but the door never moves (Dec 2026 report).
# LycheeThings' advice: confirm each command with a status read ~10 s
# later, retry once the door has stopped, and space commands >= 10 s.
# ---------------------------------------------------------------------


def _command_issue(hass: HomeAssistant, entry):
    from homeassistant.helpers import issue_registry as ir

    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"command_not_executed_{entry.entry_id}_dev1"
    )


@pytest.fixture
def fast_checks(monkeypatch):
    """Run the status checks and command spacing without real waits."""
    monkeypatch.setattr(
        "custom_components.smartslydr.cover.COMMAND_VERIFY_DELAY_S", 0
    )
    monkeypatch.setattr("custom_components.smartslydr.cover.COMMAND_SPACING_S", 0)


def _sent_values(set_command: AsyncMock) -> list[int]:
    return [
        call.args[0][0]["commands"][0]["value"] for call in set_command.await_args_list
    ]


def _door(backend: _Backend, moves_on: set[int] | None = None) -> AsyncMock:
    """A set_command whose Nth send (1-based) in `moves_on` moves the door.

    With `moves_on` None every send moves it; an empty set means the
    cloud answers success but the door never moves.
    """
    sends = {"n": 0}

    async def _send(setcommands):
        sends["n"] += 1
        value = setcommands[0]["commands"][0]["value"]
        if moves_on is None or sends["n"] in moves_on:
            if value != 200:
                backend.live_position = value
        return []

    return AsyncMock(side_effect=_send)


async def _set_position(hass: HomeAssistant, position: int) -> None:
    await hass.services.async_call(
        "cover",
        "set_cover_position",
        {"entity_id": _entity_id(hass), "position": position},
        blocking=True,
    )


async def _finish_check(entity) -> None:
    task = entity._verify_task
    if task is not None:
        await task


@pytest.mark.asyncio
async def test_command_starts_check_and_stop_cancels_it(hass) -> None:
    backend = _Backend(devices_position=0)
    async with _setup(hass, backend):
        entity = _entity(hass)
        await _set_position(hass, 25)
        assert entity._verify_task is not None
        assert not entity._door_idle.is_set()
        await hass.services.async_call(
            "cover", "stop_cover", {"entity_id": _entity_id(hass)}, blocking=True
        )
        assert entity._verify_task is None
        assert entity._door_idle.is_set()


@pytest.mark.asyncio
async def test_tiny_move_is_not_checked(hass) -> None:
    backend = _Backend(devices_position=50)
    async with _setup(hass, backend):
        entity = _entity(hass)
        entity._start_verify(1, 50, 51)
        assert entity._verify_task is None


@pytest.mark.asyncio
async def test_door_that_moves_is_not_retried(hass, fast_checks) -> None:
    backend = _Backend(devices_position=0)
    backend.live_position = 0
    set_command = _door(backend)
    async with _setup(hass, backend, set_command) as entry:
        entity = _entity(hass)
        await _set_position(hass, 25)
        await _finish_check(entity)
        assert _sent_values(set_command) == [25]
        assert entity._command_misses == 0
        assert entity._door_idle.is_set()
        assert _command_issue(hass, entry) is None
        # The card follows the status read, not /devices (still 0).
        state = hass.states.get(_entity_id(hass))
        assert state.attributes["current_position"] == 25


@pytest.mark.asyncio
async def test_lost_command_is_retried_until_the_door_moves(
    hass, fast_checks, caplog
) -> None:
    backend = _Backend(devices_position=0)
    backend.live_position = 0
    set_command = _door(backend, moves_on={2})
    async with _setup(hass, backend, set_command) as entry:
        entity = _entity(hass)
        await _set_position(hass, 25)
        await _finish_check(entity)
        # The retry targets 25 again, which differs from where the door
        # is (0), so the door doesn't ignore it.
        assert _sent_values(set_command) == [25, 25]
        assert "retry 1 of 2" in caplog.text
        assert entity._command_misses == 0
        assert _command_issue(hass, entry) is None
        state = hass.states.get(_entity_id(hass))
        assert state.attributes["current_position"] == 25


@pytest.mark.asyncio
async def test_door_that_never_moves_retries_warns_then_raises_repair(
    hass, fast_checks, caplog
) -> None:
    """Every command got "success", the live position stayed at 0."""
    backend = _Backend(devices_position=0)
    backend.live_position = 0
    set_command = _door(backend, moves_on=set())
    async with _setup(hass, backend, set_command) as entry:
        entity = _entity(hass)
        await _set_position(hass, 25)
        await _finish_check(entity)
        # The first send plus two retries, then it gives up.
        assert _sent_values(set_command) == [25, 25, 25]
        assert entity._command_misses == 1
        assert "has not moved" in caplog.text
        assert _command_issue(hass, entry) is None
        # The card shows where the door really is.
        state = hass.states.get(_entity_id(hass))
        assert state.attributes["current_position"] == 0
        assert state.state == "closed"

        await _set_position(hass, 100)
        await _finish_check(entity)
        issue = _command_issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == "command_not_executed"
        assert issue.translation_placeholders["door"] == "Patio Door"
        assert not issue.is_fixable

        # A later command that moves the door clears the card.
        set_command.side_effect = _door(backend).side_effect
        await _set_position(hass, 50)
        await _finish_check(entity)
        assert entity._command_misses == 0
        assert _command_issue(hass, entry) is None


@pytest.mark.asyncio
async def test_failed_or_empty_read_concludes_nothing(hass, fast_checks) -> None:
    from custom_components.smartslydr.api_client import SmartSlydrApiError

    backend = _Backend(devices_position=0)
    set_command = _door(backend, moves_on=set())
    async with _setup(hass, backend, set_command) as entry:
        entity = _entity(hass)
        # No position in the answer: no retry, no miss.
        await _set_position(hass, 25)
        await _finish_check(entity)
        assert _sent_values(set_command) == [25]
        assert entity._command_misses == 0
        assert entity._door_idle.is_set()

        # The read itself fails.
        backend.get_status.side_effect = SmartSlydrApiError("Sandbox.Timedout")
        await _set_position(hass, 100)
        await _finish_check(entity)
        assert _sent_values(set_command) == [25, 100]
        assert entity._command_misses == 0
        assert _command_issue(hass, entry) is None


@pytest.mark.asyncio
async def test_unload_removes_command_repair(hass, fast_checks) -> None:
    backend = _Backend(devices_position=0)
    backend.live_position = 0
    set_command = _door(backend, moves_on=set())
    async with _setup(hass, backend, set_command) as entry:
        entity = _entity(hass)
        await _set_position(hass, 25)
        await _finish_check(entity)
        await _set_position(hass, 100)
        await _finish_check(entity)
        assert _command_issue(hass, entry) is not None
    assert _command_issue(hass, entry) is None


@pytest.mark.asyncio
async def test_commands_are_spaced(hass, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.smartslydr.cover.COMMAND_SPACING_S", 0.3)
    backend = _Backend(devices_position=50)
    sent_at: list[float] = []

    async def _send(_setcommands):
        sent_at.append(hass.loop.time())
        return []

    async with _setup(hass, backend, AsyncMock(side_effect=_send)):
        # Moves too small to be checked, so only the spacing applies.
        await _set_position(hass, 51)
        await _set_position(hass, 50)
        assert len(sent_at) == 2
        assert sent_at[1] - sent_at[0] >= 0.29


@pytest.mark.asyncio
async def test_next_command_waits_for_the_door_to_stop(hass, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.smartslydr.cover.COMMAND_SPACING_S", 0)
    monkeypatch.setattr(
        "custom_components.smartslydr.cover.COMMAND_VERIFY_DELAY_S", 0.2
    )
    backend = _Backend(devices_position=0)
    backend.live_position = 0
    events: list[str] = []
    door = _door(backend)

    async def _send(setcommands):
        events.append(f"send {setcommands[0]['commands'][0]['value']}")
        return await door(setcommands)

    status = backend.get_status.side_effect

    async def _status(commands):
        events.append("status")
        return await status(commands)

    backend.get_status.side_effect = _status
    async with _setup(hass, backend, AsyncMock(side_effect=_send)):
        entity = _entity(hass)
        await _set_position(hass, 100)
        # Sent while the door is (believed) moving: it has to wait.
        await _set_position(hass, 0)
        first_status = events.index("status")
        assert events.index("send 0") > first_status
        await _finish_check(entity)


@pytest.mark.asyncio
async def test_newer_command_replaces_one_waiting_its_turn(hass, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.smartslydr.cover.COMMAND_SPACING_S", 0)
    monkeypatch.setattr(
        "custom_components.smartslydr.cover.COMMAND_VERIFY_DELAY_S", 0.2
    )
    import asyncio

    backend = _Backend(devices_position=0)
    backend.live_position = 0
    set_command = _door(backend)
    async with _setup(hass, backend, set_command):
        entity = _entity(hass)
        await _set_position(hass, 100)
        # A bridge fanning one action out into several commands while
        # the door moves: only the last one goes out.
        await asyncio.gather(_set_position(hass, 0), _set_position(hass, 50))
        assert _sent_values(set_command) == [100, 50]
        await _finish_check(entity)
