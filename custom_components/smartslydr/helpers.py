# config/custom_components/smartslydr/helpers.py
"""Shared utilities and types for the SmartSlydr integration."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .api_client import SmartSlydrRateLimitError
from .const import DOMAIN

# Repair issue raised by a cover when the cloud accepted its commands but
# the door never moved (issue #4). One card per door, so the id carries
# both the entry and the device.
ISSUE_COMMAND_NOT_EXECUTED = "command_not_executed"

# Repair issue raised by a cover when the cloud's reported position looks
# stuck, so commands matching it are ignored (issue #4). Also per door.
ISSUE_POSITION_STUCK = "position_stuck"


def command_issue_id(entry_id: str, device_id: str) -> str:
    """Repair issue id for a door whose commands are not being carried out."""
    return f"{ISSUE_COMMAND_NOT_EXECUTED}_{entry_id}_{device_id}"


def stuck_issue_id(entry_id: str, device_id: str) -> str:
    """Repair issue id for a door whose reported position looks stuck."""
    return f"{ISSUE_POSITION_STUCK}_{entry_id}_{device_id}"


@callback
def delete_command_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Drop every door's command and stuck-position cards for one entry."""
    prefixes = (
        f"{ISSUE_COMMAND_NOT_EXECUTED}_{entry_id}_",
        f"{ISSUE_POSITION_STUCK}_{entry_id}_",
    )
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefixes):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@dataclass(frozen=True)
class SmartSlydrCoordinatorData:
    """Snapshot of one coordinator update.

    ``rooms`` is the raw ``room_lists`` list returned by ``/devices``;
    individual rooms may still be malformed (a non-dict slips through),
    which is why entity platforms iterate via ``iter_devices``.

    ``petpass_states``, ``onebutton_states`` and ``voicecontrol_states``
    map device_id -> on/off. API v0.5 reports all three flags directly in
    the ``/devices`` payload as "0"/"1"; for any device where it doesn't
    (older backends sent ``petpass`` as a list of pet slots), the
    coordinator falls back to an ``/operation/get`` call.
    """

    rooms: list = field(default_factory=list)
    petpass_states: dict[str, bool] = field(default_factory=dict)
    onebutton_states: dict[str, bool] = field(default_factory=dict)
    voicecontrol_states: dict[str, bool] = field(default_factory=dict)
    # device_id -> (position from /operation/get, /devices position at the
    # time it was read, monotonic read time). Only filled after a
    # command; see LIVE_POSITION_COMMAND in __init__.py.
    live_positions: dict[str, tuple[int, int | None, float]] = field(
        default_factory=dict
    )

    def flag_states(self, flag: str) -> dict[str, bool]:
        """Return the device_id -> on/off map for one of TOGGLE_FLAGS."""
        return getattr(self, f"{flag}_states", {})


# On/off device flags documented by API v0.5. Each is readable from
# /devices and /operation/get, and settable via /operation with value
# 0 (off) or 1 (on).
TOGGLE_FLAGS = ("petpass", "onebutton", "voicecontrol")


_TRUTHY_STRINGS = frozenset({"true", "1", "on", "yes", "enabled"})
# "ff" is what the SmartSlydr backend actually returns for the off
# state (observed in the wild on /operation/get) - looks like it's a
# truncation of "off". Keep "off" in here too in case it varies by
# firmware version.
_FALSY_STRINGS = frozenset({"false", "0", "off", "ff", "no", "disabled", ""})


def coerce_flag_bool(value) -> bool | None:
    """Interpret a petpass / onebutton / voicecontrol field as a clean bool.

    The SmartSlydr backend has been observed returning the petpass
    state as either a JSON bool, an int (0/1), or a string ("on"/"off",
    "0"/"1", etc.). Python's plain bool() coercion is dangerous on
    strings because every non-empty string is truthy, so bool("off")
    and bool("0") both return True - which is exactly the bug that
    made the switch stick at "on" regardless of the actual device
    state.

    Returns None if the value is missing or in an unrecognized shape,
    so callers can decide whether to ignore it or fall back to the
    previous polled value.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in _TRUTHY_STRINGS:
            return True
        if s in _FALSY_STRINGS:
            return False
        return None
    return None


# Kept for callers written before onebutton/voicecontrol existed.
coerce_petpass_bool = coerce_flag_bool


def coerce_position(value) -> int | None:
    """Return a 0..100 position as an int, or None if it isn't one."""
    if isinstance(value, bool):
        return None
    try:
        pos = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return pos if 0 <= pos <= 100 else None


def describe_operated_by(value) -> str | None:
    """Decode an API v0.5 ``operatedby`` code into a readable source.

    Per the spec, the code is read as three decimal digits (left-padded
    with zeros, so "20" becomes "020"):

    - "020": the LycheeThings application.
    - hundreds digit 0, units digit 1-6: PetPass / Hub / OneButton slot
      identified by the units digit.
    - hundreds digit nonzero, units digit 1-6: the hundreds digit is the
      RelayTag and the units digit is the Hub ("506" is RelayTag 5
      through Hub 6).

    The spec says nothing about a nonzero tens digit outside "020", so
    those codes (and anything else outside the table) come back as
    "Unknown (<code>)" rather than a guess. Returns None when the value
    is missing or not a number at all.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    code = text.zfill(3)
    if len(code) != 3:
        return f"Unknown ({code})"
    hundreds, tens, units = (int(c) for c in code)
    if code == "020":
        return "Application"
    if tens == 0 and 1 <= units <= 6:
        if hundreds == 0:
            return f"PetPass / Hub / OneButton slot {units}"
        return f"RelayTag {hundreds} via Hub {units}"
    return f"Unknown ({code})"


def normalize_operated_by(value) -> str | None:
    """Return the three-digit form of an ``operatedby`` code, or None."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text.zfill(3) if text.isdigit() else None


def command_error_message(err: Exception) -> str:
    """Build the user-facing text for a failed open/close/petpass command.

    A rate-limit rejection gets its own wording because it's the one
    command failure the user can actually fix themselves, and because
    the generic "command failed" text sent them chasing a backend
    outage that wasn't happening.
    """
    if isinstance(err, SmartSlydrRateLimitError):
        return (
            "SmartSlydr rejected the command because the API is rate-limiting "
            "this account. This usually means the integration is polling too "
            "often: raise the scan interval in the integration's options, then "
            "wait a few minutes for the limit to reset."
        )
    return f"SmartSlydr command failed: {err}"


def device_is_offline(dev: Any) -> bool:
    """True when /devices says the door is offline.

    /devices carries a free-text ``status`` ("device is online" in the
    v0.5 spec). Only an explicit "offline" counts, so a backend that
    omits the field or words it differently keeps the entity available.
    """
    if not isinstance(dev, dict):
        return False
    status = dev.get("status")
    return isinstance(status, str) and "offline" in status.lower()


def iter_devices_in_rooms(rooms: Any) -> Iterator[dict]:
    """Yield each device dict from a room_lists payload, defensively.

    Skips any room or device that isn't a dict, and any room missing a
    list-typed device_list. The defensive shape checks live here so call
    sites don't each have to repeat them.
    """
    if not isinstance(rooms, list):
        return
    for room in rooms:
        if not isinstance(room, dict):
            continue
        device_list = room.get("device_list")
        if not isinstance(device_list, list):
            continue
        for dev in device_list:
            if isinstance(dev, dict):
                yield dev


def iter_devices(data: Any) -> Iterator[dict]:
    """Yield each device dict from coordinator data, defensively.

    Accepts either a ``SmartSlydrCoordinatorData`` instance (the modern
    shape) or ``None`` (during the brief window before the first
    successful refresh). Internal call sites that already have the
    rooms list directly should use ``iter_devices_in_rooms``.
    """
    if data is None:
        return
    rooms = getattr(data, "rooms", None)
    yield from iter_devices_in_rooms(rooms)


# A platform's discovery builder: given one device dict, yield
# (unique_id, factory) pairs for every entity that device should have.
# Factories rather than entities so we don't construct (and throw away)
# an entity object for every known device on every poll.
EntityBuilder = Callable[[dict], Iterable[tuple[str, Callable[[], Any]]]]


def async_setup_discovery(entry, coordinator, async_add_entities, build: EntityBuilder) -> None:
    """Add entities now, then add any new ones after each coordinator poll.

    Without this, entities were only created once when the entry was set
    up, so a door added in the LycheeThings app - or a firmware update
    that starts reporting a field like ``onebutton`` - didn't show up in
    Home Assistant until a restart or reload. Each platform describes
    what a device should have via ``build``; this tracks the unique_ids
    already added so each entity is created exactly once (which also
    dedupes a device the API lists under more than one room).

    The listener is removed on unload via ``entry.async_on_unload``.
    """
    known: set[str] = set()

    @callback
    def _discover() -> None:
        new = []
        for dev in iter_devices(coordinator.data):
            for unique_id, factory in build(dev):
                if unique_id in known:
                    continue
                known.add(unique_id)
                new.append(factory())
        if new:
            async_add_entities(new)

    _discover()
    entry.async_on_unload(coordinator.async_add_listener(_discover))
