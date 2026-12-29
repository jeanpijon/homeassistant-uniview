from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .coordinator import configured_channels
from .entity import ChannelEntity


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    add(ChannelOnline(coordinator, ch.id) for ch in configured_channels(coordinator.data))


class ChannelOnline(ChannelEntity, BinarySensorEntity):
    """Does the NVR reach this camera? (HA's own ONVIF connection cannot tell a hung camera.)"""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "online"

    def __init__(self, coordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "online")

    @property
    def is_on(self) -> bool:
        return self.channel.online
