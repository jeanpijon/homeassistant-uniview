from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .const import RECORD_MODES
from .coordinator import configured_channels
from .entity import ChannelEntity


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    add(RecordMode(coordinator, ch.id) for ch in configured_channels(coordinator.data))


class RecordMode(ChannelEntity, SelectEntity):
    """What the NVR records of this camera: nothing, everything, or what the motion detection finds.

    `custom` is any other plan (set up elsewhere): it can be left, and come back, if it was saved here.
    """

    _attr_translation_key = "record_mode"
    _attr_options = RECORD_MODES

    def __init__(self, coordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "record_mode")

    @property
    def available(self) -> bool:
        return super().available and self.channel.record is not None

    @property
    def current_option(self) -> str | None:
        return self.channel.record_mode

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_record_mode(self.channel_id, option)
