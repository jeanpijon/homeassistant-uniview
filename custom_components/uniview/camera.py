"""Each camera of the NVR as a camera entity: its main stream and its sub stream, as the NVR serves them."""
from __future__ import annotations

import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .coordinator import configured_channels
from .entity import ChannelEntity
from .lapi import LapiError
from .replay import with_login

_LOGGER = logging.getLogger(__name__)

# stream number of the LAPI: 0 is the main stream (H.265 at 2592x1520 on the cameras here), 1 the sub stream (H.264, 720p)
MAIN, SUB = 0, 1


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    add([UniviewCamera(coordinator, ch.id, stream) for ch in configured_channels(coordinator.data) for stream in (MAIN, SUB)])


class UniviewCamera(ChannelEntity, Camera):
    """Live view through the NVR (Home Assistant's go2rtc plays it) and a snapshot from the camera."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, coordinator, channel: int, stream: int) -> None:
        ChannelEntity.__init__(self, coordinator, channel, f"camera_{stream}")
        Camera.__init__(self)
        self.stream_number = stream
        self._attr_translation_key = "sub_stream" if stream == SUB else "main_stream"
        self._url: str | None = None

    @property
    def available(self) -> bool:
        return super().available and self.channel.online

    async def stream_source(self) -> str | None:
        """The NVR's RTSP address of this stream, with the login (it never leaves Home Assistant)."""
        if self._url is None:
            try:
                address = await self.coordinator.client.live_url(self.channel_id, self.stream_number)
            except LapiError as err:
                _LOGGER.debug("%s: no live address: %s", self.entity_id, err)
                return None
            entry = self.coordinator.config_entry
            self._url = with_login(address, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
        return self._url

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        try:
            return await self.coordinator.client.snapshot(self.channel_id, self.stream_number)
        except LapiError as err:
            _LOGGER.debug("%s: no snapshot: %s", self.entity_id, err)
            return None
