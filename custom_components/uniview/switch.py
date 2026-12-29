from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .coordinator import DETECTIONS, configured_channels
from .entity import ChannelEntity


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    add(
        DetectionSwitch(coordinator, ch.id, kind)
        for ch in configured_channels(coordinator.data)
        for kind in DETECTIONS
        if ch.detection_on(kind) is not None  # the camera has this detection
    )


class DetectionSwitch(ChannelEntity, SwitchEntity):
    """Is this detection armed? Switching it off keeps its settings (areas, sensitivity)."""

    def __init__(self, coordinator, channel: int, kind: str) -> None:
        super().__init__(coordinator, channel, f"{kind}_detection")
        self.kind = kind
        self._attr_translation_key = f"{kind}_detection"

    @property
    def available(self) -> bool:
        return super().available and self.channel.detection_on(self.kind) is not None

    @property
    def is_on(self) -> bool | None:
        return self.channel.detection_on(self.kind)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_detection(self.channel_id, self.kind, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_detection(self.channel_id, self.kind, False)
