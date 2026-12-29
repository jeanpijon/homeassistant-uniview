from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import UniviewConfigEntry
from .const import DISK_STATUS
from .entity import NvrEntity


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [ClockOffset(coordinator)]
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
