from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import UniviewConfigEntry
from .coordinator import configured_channels
from .entity import ChannelEntity, NvrEntity
from .events import SIGNAL, Alarm

# Alarms the NVR announces with an On and an Off, kept as a state per camera
ALARM_KINDS = {"motion": BinarySensorDeviceClass.MOTION, "video_loss": BinarySensorDeviceClass.PROBLEM}
# An alarm whose Off was lost (the device pushes each event over a new connection) is not "on" for ever
ALARM_TIMEOUT = timedelta(minutes=2)


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [AlarmPush(coordinator)]
    for ch in configured_channels(coordinator.data):
        entities.append(ChannelOnline(coordinator, ch.id))
        entities += [ChannelAlarm(coordinator, ch.id, kind) for kind in ALARM_KINDS]
    add(entities)


class ChannelOnline(ChannelEntity, BinarySensorEntity):
    """Does the NVR reach this camera? (HA's own ONVIF connection cannot tell a hung camera.)"""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "online"

    def __init__(self, coordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "online")

    @property
    def is_on(self) -> bool:
        return self.channel.online


class AlarmPush(NvrEntity, BinarySensorEntity):
    """Is the NVR's alarm push set up? Without it the alarm sensors below never change."""

    _attr_translation_key = "alarm_push"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "alarm_push")

    @property
    def is_on(self) -> bool:
        return self.coordinator.alarms.active


class ChannelAlarm(ChannelEntity, BinarySensorEntity):
    """A camera's motion (or video loss) as the NVR pushes it: on when the alarm starts, off when it ends."""

    _attr_should_poll = False

    def __init__(self, coordinator, channel: int, kind: str) -> None:
        super().__init__(coordinator, channel, f"{kind}_alarm")
        self.kind = kind
        self._attr_translation_key = f"{kind}_alarm"
        self._attr_device_class = ALARM_KINDS[kind]
        self._attr_is_on = False
        self._timeout: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        entry_id = self.coordinator.config_entry.entry_id
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL.format(entry_id=entry_id), self._alarm))
        self.async_on_remove(self._cancel_timeout)

    @callback
    def _cancel_timeout(self) -> None:
        if self._timeout:
            self._timeout()
            self._timeout = None

    @callback
    def _alarm(self, alarm: Alarm) -> None:
        if alarm.channel != self.channel_id or alarm.kind != self.kind or alarm.on is None:
            return
        self._cancel_timeout()
        self._attr_is_on = alarm.on
        if alarm.on:
            self._timeout = async_call_later(self.hass, ALARM_TIMEOUT, self._expire)
        self.async_write_ha_state()

    @callback
    def _expire(self, _now: Any) -> None:
        self._timeout = None
        self._attr_is_on = False
        self.async_write_ha_state()
