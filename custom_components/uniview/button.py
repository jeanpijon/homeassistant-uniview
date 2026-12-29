from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .entity import NvrEntity


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    add([SetTime(coordinator), Reboot(coordinator)])


class SetTime(NvrEntity, ButtonEntity):
    """Set the device's clock to Home Assistant's (the device normally follows an NTP server)."""

    _attr_translation_key = "set_time"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "set_time")

    async def async_press(self) -> None:
        await self.coordinator.async_set_time()


class Reboot(NvrEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self.coordinator.async_reboot()
