# config/custom_components/smartslydr/sensor.py

import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .helpers import (
    async_setup_discovery,
    describe_operated_by,
    iter_devices,
    normalize_operated_by,
)

_LOGGER = logging.getLogger(__name__)

# Configuration for numeric/string sensors keyed off /devices fields.
# `name` is what HA renders after the device name (because
# _attr_has_entity_name is True on the entity classes).
_SENSOR_CONFIG = {
    "temperature": {"device_class": SensorDeviceClass.TEMPERATURE,     "unit": "°C",  "name": "Temperature"},
    "humidity":    {"device_class": SensorDeviceClass.HUMIDITY,        "unit": "%",   "name": "Humidity"},
    "wlansignal":  {"device_class": SensorDeviceClass.SIGNAL_STRENGTH, "unit": "dBm", "name": "WLAN signal"},
    "sound":       {"device_class": SensorDeviceClass.SOUND_PRESSURE,  "unit": "dB",  "name": "Sound"},
    "wlanmac":     {"device_class": None,                              "unit": None, "name": "WLAN MAC"},
}


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up SmartSlydr sensors from config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]

    def _build(dev):
        did = dev["device_id"]
        for cmd in _SENSOR_CONFIG:
            if cmd in dev:
                yield (
                    f"{did}_{cmd}",
                    lambda cmd=cmd: SmartSlydrSensor(dev, coordinator, cmd),
                )
        if "status" in dev:
            yield f"{did}_status", lambda: SmartSlydrStatusSensor(dev, coordinator)
        if "operatedby" in dev:
            yield f"{did}_operatedby", lambda: SmartSlydrOperatedBySensor(dev, coordinator)

    async_setup_discovery(entry, coordinator, async_add_entities, _build)


class _SmartSlydrSensorBase(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    # The /devices field this sensor reads. The entity goes unavailable
    # when the field (or the whole device) stops being reported, rather
    # than showing the last value indefinitely.
    _field: str = ""

    def __init__(self, device, coordinator):
        super().__init__(coordinator)
        self._device_id = device["device_id"]
        self._device_name = device.get("devicename", self._device_id)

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
        return super().available and self._field in self._device_data()


class SmartSlydrSensor(_SmartSlydrSensorBase):
    """Representation of a SmartSlydr numeric sensor."""

    def __init__(self, device, coordinator, sensor_type):
        super().__init__(device, coordinator)
        self._sensor_type = sensor_type
        self._field = sensor_type

        cfg = _SENSOR_CONFIG[sensor_type]
        if cfg["device_class"]:
            self._attr_device_class = cfg["device_class"]
        if cfg["unit"]:
            self._attr_native_unit_of_measurement = cfg["unit"]

        self._attr_name = cfg["name"]
        self._attr_unique_id = f"{self._device_id}_{sensor_type}"

    @property
    def native_value(self):
        return self._device_data().get(self._sensor_type)


class SmartSlydrStatusSensor(_SmartSlydrSensorBase):
    """Representation of a SmartSlydr device status sensor."""

    def __init__(self, device, coordinator):
        super().__init__(device, coordinator)
        self._field = "status"
        self._attr_name = "Status"
        self._attr_unique_id = f"{self._device_id}_status"

    @property
    def native_value(self):
        return self._device_data().get("status")

    @property
    def extra_state_attributes(self):
        # Field names only (no values) that /devices reports for this
        # door. Visible under Settings -> Entities -> Status -> Attributes,
        # which works in the mobile app where diagnostics downloads don't.
        # A missing name here (e.g. onebutton) explains a missing entity.
        return {"reported_fields": sorted(self._device_data())}


class SmartSlydrOperatedBySensor(_SmartSlydrSensorBase):
    """Which source last operated the device (API v0.5 ``operatedby``).

    The state is the decoded source (e.g. "Application", "RelayTag 5 via
    Hub 6"); the raw three-digit code is kept as the ``code`` attribute
    so automations can match on it without parsing the text.
    """

    _attr_icon = "mdi:gesture-tap-button"

    def __init__(self, device, coordinator):
        super().__init__(device, coordinator)
        self._field = "operatedby"
        self._attr_name = "Last operated by"
        self._attr_unique_id = f"{self._device_id}_operatedby"

    @property
    def native_value(self):
        return describe_operated_by(self._device_data().get("operatedby"))

    @property
    def extra_state_attributes(self):
        return {"code": normalize_operated_by(self._device_data().get("operatedby"))}
