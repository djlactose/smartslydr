# config/custom_components/smartslydr/switch.py

import asyncio
import logging
import time

import aiohttp
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api_client import SmartSlydrApiClient, SmartSlydrApiError
from .const import DOMAIN
from .helpers import (
    async_setup_discovery,
    command_error_message,
    device_is_offline,
    iter_devices,
)

_LOGGER = logging.getLogger(__name__)

# Long safety timeout for the optimistic override - only hits if the
# polled state never moves off the pre-write value (which would mean
# the write silently failed and the UI would otherwise lie forever).
# Real backend propagation has been observed to take longer than 30s,
# so we don't time out against propagation lag - we wait for the polled
# value to actually change instead.
_OPTIMISTIC_SAFETY_TIMEOUT_S = 120.0


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up SmartSlydr flag switches from config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    client: SmartSlydrApiClient = data["client"]
    coordinator = data["coordinator"]

    def _build(dev):
        did = dev.get("device_id", "")
        # Petpass is created for every device, as it always has been: the
        # coordinator can read its state from /operation/get even when
        # /devices omits it. OneButton and VoiceControl (API v0.5) only
        # get a switch once the device is known to support them - either
        # /devices reports the field, or the coordinator's /operation/get
        # probe got an answer - so accounts on a backend that doesn't
        # support them don't grow dead toggles. If support appears later,
        # the switch is added on the next poll.
        yield f"{did}_petpass", lambda: SmartSlydrPetpassSwitch(dev, client, coordinator)
        data = coordinator.data
        if "onebutton" in dev or did in data.flag_states("onebutton"):
            yield f"{did}_onebutton", lambda: SmartSlydrOneButtonSwitch(dev, client, coordinator)
        if "voicecontrol" in dev or did in data.flag_states("voicecontrol"):
            yield (
                f"{did}_voicecontrol",
                lambda: SmartSlydrVoiceControlSwitch(dev, client, coordinator),
            )

    async_setup_discovery(entry, coordinator, async_add_entities, _build)


class _SmartSlydrFlagSwitch(CoordinatorEntity, SwitchEntity):
    """An on/off device flag set via /operation with value 0 or 1.

    Subclasses set ``_flag`` (the API key: petpass / onebutton /
    voicecontrol) and ``_attr_name``.
    """

    _attr_has_entity_name = True
    _flag: str = ""
    # Whether the entity requires ``_flag`` to have a known state (from
    # /devices or /operation/get) to be available. False for petpass,
    # which has always been shown whenever its door exists.
    _requires_field: bool = True

    def __init__(self, device, client, coordinator):
        super().__init__(coordinator)
        self._device_id = device.get("device_id", "")
        self._device_name = device.get("devicename", self._device_id)
        self._client = client
        # Pre-write polled value, captured at the moment of an optimistic
        # write. We hold the optimistic override until the polled value
        # moves OFF this baseline (propagation confirmed) or the safety
        # timeout fires (silent write failure).
        self._optimistic_baseline: bool | None = None
        self._optimistic_until: float | None = None
        # The optimistic value itself. Deliberately not _attr_is_on:
        # ToggleEntity builds _attr_is_on as a CachedProperties descriptor
        # backed by a private "__attr_is_on" slot, so assigning it never
        # lands in self.__dict__ under that name. The old
        # `"_attr_is_on" in self.__dict__` guard was therefore always
        # False and the pop always a no-op - the optimistic write never
        # reached the UI at all.
        self._optimistic_is_on: bool | None = None

        self._attr_unique_id = f"{self._device_id}_{self._flag}"

    def _device_data(self) -> dict:
        for dev in iter_devices(self.coordinator.data):
            if dev.get("device_id") == self._device_id:
                return dev
        return {}

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": self._device_name,
            "manufacturer": "SmartSlydr",
        }

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        dev = self._device_data()
        if not dev:
            # Device no longer on the account.
            return False
        if device_is_offline(dev):
            # The flag can't be read or set while the door is offline.
            return False
        if not self._requires_field or self._flag in dev:
            return True
        # Field absent from /devices but read via /operation/get.
        return self._device_id in self.coordinator.data.flag_states(self._flag)

    @property
    def is_on(self) -> bool:
        if self._optimistic_is_on is not None:
            return self._optimistic_is_on
        return self._polled_is_on()

    def _polled_is_on(self) -> bool:
        data = self.coordinator.data
        states = data.flag_states(self._flag) if data is not None else {}
        return bool(states.get(self._device_id, False))

    def _handle_coordinator_update(self) -> None:
        # Hold the optimistic override until either:
        # 1. The polled value moves OFF the pre-write baseline. That
        #    means the backend has propagated *something* - whether
        #    that's our written value or some other change. Either way,
        #    polled is now ground truth and the override should drop.
        # 2. The safety timeout fires. Only relevant if the polled
        #    value never changes (silent write failure); without this
        #    the override would lie forever.
        #
        # We deliberately do NOT drop the override on a wall-clock
        # timeout against an unchanged polled value - that's exactly
        # the case where the write succeeded but the backend hasn't
        # propagated yet, and dropping the override flips the toggle
        # back to its pre-write state.
        if self._optimistic_is_on is not None and self._optimistic_baseline is not None:
            polled = self._polled_is_on()
            timed_out = (
                self._optimistic_until is not None
                and time.monotonic() >= self._optimistic_until
            )
            if polled != self._optimistic_baseline or timed_out:
                self._optimistic_is_on = None
                self._optimistic_baseline = None
                self._optimistic_until = None
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs):
        await self._send_flag(1)

    async def async_turn_off(self, **kwargs):
        await self._send_flag(0)

    async def _send_flag(self, value: int) -> None:
        # Capture the polled value as it stood BEFORE this write so the
        # update handler can detect when the backend has propagated.
        self._optimistic_baseline = self._polled_is_on()
        self._optimistic_is_on = bool(value)
        self._optimistic_until = time.monotonic() + _OPTIMISTIC_SAFETY_TIMEOUT_S
        self.async_write_ha_state()
        try:
            await self._client.set_command(
                [{"device_id": self._device_id,
                  "commands": [{"key": self._flag, "value": value}]}]
            )
        except (
            SmartSlydrApiError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
            OSError,
        ) as err:
            # Roll back optimistic state since the command didn't take.
            #
            # The catch used to be SmartSlydrApiError only, so an
            # HTTP-level rejection (a 429 from the upstream throttle, in
            # the report that prompted this) skipped the rollback
            # entirely: the toggle kept showing the requested state for
            # the full _OPTIMISTIC_SAFETY_TIMEOUT_S while the raw aiohttp
            # error escaped the service call.
            self._optimistic_is_on = None
            self._optimistic_baseline = None
            self._optimistic_until = None
            self.async_write_ha_state()
            _LOGGER.warning(
                "SmartSlydr %s set failed for %s (%s): %s",
                self._flag,
                self._device_id,
                type(err).__name__,
                err,
            )
            raise HomeAssistantError(command_error_message(err)) from err
        self.coordinator.trigger_fast_poll()


class SmartSlydrPetpassSwitch(_SmartSlydrFlagSwitch):
    """The SmartSlydr pet pass (door) mode as a toggle switch."""

    _flag = "petpass"
    _attr_name = "Petpass"
    _requires_field = False

    @property
    def extra_state_attributes(self):
        # Backends before API v0.5 sent /devices.petpass as a list of
        # allowed-pet slots. v0.5 sends a plain "0"/"1" instead, so the
        # attribute only appears when the old slot list is present.
        slots = self._device_data().get("petpass")
        if not isinstance(slots, list):
            return None
        allowed = [slot.get("name") for slot in slots if isinstance(slot, dict)]
        return {"allowed_pets": allowed}


class SmartSlydrOneButtonSwitch(_SmartSlydrFlagSwitch):
    """Enable/disable the device's OneButton feature (API v0.5)."""

    _flag = "onebutton"
    _attr_name = "OneButton"
    _attr_entity_category = EntityCategory.CONFIG


class SmartSlydrVoiceControlSwitch(_SmartSlydrFlagSwitch):
    """Enable/disable the device's voice control feature (API v0.5)."""

    _flag = "voicecontrol"
    _attr_name = "Voice control"
    _attr_entity_category = EntityCategory.CONFIG
