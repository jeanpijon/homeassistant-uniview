"""Base classes: entities of the NVR itself and entities of one of its cameras."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import Channel, UniviewCoordinator, configured_channels


def register_devices(hass: HomeAssistant, entry: ConfigEntry, coordinator: UniviewCoordinator) -> None:
    """The NVR as a device, and each of its cameras as a device behind it (before the entities, which join them)."""
    registry = dr.async_get(hass)
    info = coordinator.device_info_data
    nvr = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, coordinator.serial)},
        name=info.get("DeviceName") or entry.title,
        manufacturer="Uniview",
        model=info.get("DeviceModel"),
        serial_number=info.get("SerialNumber"),
        sw_version=info.get("FirmwareVersion"),
        configuration_url=f"http://{entry.data['host']}",
    )
    for ch in configured_channels(coordinator.data):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{coordinator.serial}_{ch.id}")},
            via_device_id=nvr.id,
            name=ch.info.get("Name") or f"Channel {ch.id}",
            manufacturer=ch.info.get("Manufacturer") or "Uniview",
            model=ch.info.get("DeviceModel"),
            configuration_url=f"http://{ch.address}",
        )


class UniviewEntity(CoordinatorEntity[UniviewCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: UniviewCoordinator) -> None:
        super().__init__(coordinator)
        self.serial = coordinator.serial


class NvrEntity(UniviewEntity):
    """Something about the recorder (or the camera, when a single camera is the device) itself."""

    def __init__(self, coordinator: UniviewCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self.serial}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self.serial)})  # registered by register_devices


class ChannelEntity(UniviewEntity):
    """Something about one camera of the NVR."""

    def __init__(self, coordinator: UniviewCoordinator, channel: int, key: str) -> None:
        super().__init__(coordinator)
        self.channel_id = channel
        self._attr_unique_id = f"{self.serial}_{channel}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{self.serial}_{channel}")})

    @property
    def channel(self) -> Channel:
        return self.coordinator.data.channels[self.channel_id]

    @property
    def available(self) -> bool:
        return super().available and self.channel_id in self.coordinator.data.channels
