from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory, UnitOfInformation, UnitOfTime
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import UniviewConfigEntry
from .const import DISK_STATUS
from .coordinator import configured_channels
from .entity import ChannelEntity, NvrEntity
from .events import SIGNAL, Alarm
from .timeline import PLAY_URL, WS_TYPE

# An alarm whose Off was lost is not "active" for ever (see binary_sensor.ALARM_TIMEOUT)
ACTIVE_TIMEOUT = timedelta(minutes=2)


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [ClockOffset(coordinator)]
    entities += [LastEvent(coordinator, ch.id) for ch in configured_channels(coordinator.data)]
    for disk in coordinator.data.disks:
        if disk.get("Status") != 0:  # a bay with a disk in it
            entities += [DiskStatus(coordinator, disk["ID"]), DiskFree(coordinator, disk["ID"]), DiskUsed(coordinator, disk["ID"])]
    add(entities)


class ClockOffset(NvrEntity, SensorEntity):
    """The device clock minus Home Assistant's. A recorder with a wrong clock files its recordings under wrong times."""

    _attr_translation_key = "clock_offset"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "clock_offset")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.data.clock_offset, 1)


class _Disk(NvrEntity, SensorEntity):
    def __init__(self, coordinator, disk: int, key: str) -> None:
        super().__init__(coordinator, f"disk{disk}_{key}")
        self.disk = disk
        self._attr_translation_placeholders = {"disk": str(disk)}

    @property
    def info(self) -> dict | None:
        return next((d for d in self.coordinator.data.disks if d["ID"] == self.disk), None)

    @property
    def available(self) -> bool:
        return super().available and self.info is not None


class DiskStatus(_Disk):
    _attr_translation_key = "disk_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(DISK_STATUS.values())
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, disk: int) -> None:
        super().__init__(coordinator, disk, "status")

    @property
    def native_value(self) -> str | None:
        return DISK_STATUS.get(self.info["Status"]) if self.info else None


class DiskFree(_Disk):
    _attr_translation_key = "disk_free"
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_native_unit_of_measurement = UnitOfInformation.GIGABYTES
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator, disk: int) -> None:
        super().__init__(coordinator, disk, "free")

    @property
    def native_value(self) -> float | None:
        return round(self.info["RemainCapacity"] / 1024, 2) if self.info else None  # the device counts MB


class DiskUsed(_Disk):
    _attr_translation_key = "disk_used"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator, disk: int) -> None:
        super().__init__(coordinator, disk, "used")

    @property
    def native_value(self) -> float | None:
        if not self.info or not self.info.get("TotalCapacity"):
            return None
        return round(100 * (1 - self.info["RemainCapacity"] / self.info["TotalCapacity"]), 1)


class LastEvent(ChannelEntity, SensorEntity, RestoreEntity):
    """When a camera last saw motion (or lost its picture), and what the timeline card needs to find its recordings.

    The card is bound to this sensor: `entry_id` and `camera_id` say which camera, `timeline_ws` and `play_url` where
    to ask for recordings, and a change of `event_id` or `active` tells it to reload the end of its timeline.
    """

    _attr_translation_key = "last_event"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False

    def __init__(self, coordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "last_event")
        self._time: datetime | None = None
        self._active = False
        self._timeout: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._time = dt_util.parse_datetime(last.state)
        entry_id = self.coordinator.config_entry.entry_id
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL.format(entry_id=entry_id), self._alarm))
        self.async_on_remove(self._cancel_timeout)

    @property
    def native_value(self) -> datetime | None:
        return self._time

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "entry_id": self.coordinator.config_entry.entry_id, "camera_id": self.channel_id,
            "event_id": int(self._time.timestamp()) if self._time else None, "active": self._active,
            "timeline_ws": WS_TYPE, "play_url": PLAY_URL,
        }

    @callback
    def _cancel_timeout(self) -> None:
        if self._timeout:
            self._timeout()
            self._timeout = None

    @callback
    def _alarm(self, alarm: Alarm) -> None:
        if alarm.channel != self.channel_id or alarm.kind not in ("motion", "video_loss") or alarm.on is None:
            return
        self._cancel_timeout()
        self._active = alarm.on
        if alarm.on:
            self._time = dt_util.utcnow()
            self._timeout = async_call_later(self.hass, ACTIVE_TIMEOUT, self._expire)
        self.async_write_ha_state()

    @callback
    def _expire(self, _now: Any) -> None:
        self._timeout = None
        self._active = False
        self.async_write_ha_state()
