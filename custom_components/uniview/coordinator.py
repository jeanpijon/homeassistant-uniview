"""One poll of an NVR: clock, cameras, disks, and (less often) the settings of each camera."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CLOCK_DRIFT_ISSUE_SECONDS, DISK_OK, DISK_STATUS, DOMAIN, MAX_BACKOFF, SCAN_INTERVAL, SLOW_EVERY
from .events import AlarmSubscription
from .timeline import ClipService
from .lapi import (
    ARM_MOTION,
    ARM_SCHEDULE,
    LapiAuthError,
    LapiClient,
    LapiError,
    LapiNotSupported,
    LapiRejected,
    empty_week_plan,
    full_week_plan,
    week_plan_kind,
)

_LOGGER = logging.getLogger(__name__)

# Detections that are switched with the `Enabled` flag of their rule; motion detection is armed by its week plan.
RULE_DETECTIONS = {"intrusion": "Smart/IntrusionDetection/Rule", "tamper": "Alarm/TamperDetection/Rule"}
DETECTIONS = ("motion", *RULE_DETECTIONS)


@dataclass
class Channel:
    id: int
    info: dict[str, Any]
    record: dict[str, Any] | None = None
    motion_plan: dict[str, Any] | None = None
    rules: dict[str, dict[str, Any] | None] = field(default_factory=dict)

    @property
    def online(self) -> bool:
        return self.info.get("Status") == 1

    @property
    def address(self) -> str:
        return (self.info.get("AddressInfo") or {}).get("Address") or ""

    @property
    def record_mode(self) -> str | None:
        if self.record is None:
            return None
        if not self.record.get("Enabled"):
            return "off"
        return week_plan_kind(self.record.get("WeekPlan"))

    def detection_on(self, kind: str) -> bool | None:
        if kind == "motion":
            return None if self.motion_plan is None else week_plan_kind(self.motion_plan) != "off"
        rule = self.rules.get(kind)
        return None if rule is None else bool(rule.get("Enabled"))


@dataclass
class NvrState:
    device: dict[str, Any]
    time: dict[str, Any]
    clock_offset: float  # device clock minus Home Assistant's, in seconds
    disks: list[dict[str, Any]]
    channels: dict[int, Channel]


class UniviewCoordinator(DataUpdateCoordinator[NvrState]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LapiClient) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"Uniview {entry.title}", update_interval=SCAN_INTERVAL)
        self.client = client
        self.device_info_data: dict[str, Any] = {}
        self.alarms = AlarmSubscription(hass, self)
        self.clips = ClipService(hass, self)
        self._cycle = 0
        self._failures = 0
        self._force_slow = True
        # (channel, detection) pairs the device rejected: it will not take them, so do not ask again
        self._unsupported: set[tuple[int, str]] = set()
        # plans we replaced, to put back: {"record": {ch: plan}, "motion": {ch: plan}}
        self._store: Store[dict[str, dict[str, Any]]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.plans")
        self.saved_plans: dict[str, dict[str, Any]] = {"record": {}, "motion": {}}

    @property
    def serial(self) -> str:
        return self.device_info_data.get("SerialNumber") or self.config_entry.unique_id or self.config_entry.entry_id

    async def async_load_saved_plans(self) -> None:
        saved = await self._store.async_load()
        if saved:
            self.saved_plans = {"record": saved.get("record", {}), "motion": saved.get("motion", {})}

    # -- polling -----------------------------------------------------------------------------------------

    async def _async_update_data(self) -> NvrState:
        slow = self._force_slow or self.data is None or self._cycle % SLOW_EVERY == 0
        self._cycle += 1
        try:
            if not self.device_info_data:
                self.device_info_data = await self.client.device_info()
            device_time = await self.client.time()
            infos = await self.client.channels()
            previous = self.data.channels if self.data else {}
            channels: dict[int, Channel] = {}
            for info in infos:
                ch = Channel(info["ID"], info)
                old = previous.get(ch.id)
                if old:
                    ch.record, ch.motion_plan, ch.rules = old.record, old.motion_plan, old.rules
                if slow and ch.online:
                    await self._read_channel(ch)
                channels[ch.id] = ch
            if slow or self.data is None:
                disks = (await self.client.containers()).get("LocalHDDList", [])
            else:
                disks = self.data.disks
        except LapiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LapiError as err:
            self._failures += 1
            self.update_interval = min(SCAN_INTERVAL * 2**self._failures, MAX_BACKOFF)
            raise UpdateFailed(str(err)) from err
        if self._failures:
            self._failures = 0
            self.update_interval = SCAN_INTERVAL
        self._force_slow = False
        state = NvrState(self.device_info_data, device_time, device_time["DeviceTime"] - time.time(), disks, channels)
        self._update_issues(state)
        return state

    async def _optional(self, ch: int, kind: str, method: Any, *args: Any) -> Any:
        """The answer of an interface a camera may not have; None (and never asked again) when it is rejected."""
        if (ch, kind) in self._unsupported:
            return None
        try:
            return await method(*args)
        except (LapiNotSupported, LapiRejected):
            self._unsupported.add((ch, kind))
            return None

    async def _read_channel(self, ch: Channel) -> None:
        c, n = self.client, ch.id
        ch.record = await self._optional(n, "record", c.record_schedule, n)
        ch.motion_plan = await self._optional(n, "motion", c.week_plan, n, "motion")
        for kind, path in RULE_DETECTIONS.items():
            ch.rules[kind] = await self._optional(n, kind, c.get, f"/LAPI/V1.0/Channels/{n}/{path}")

    async def async_refresh_channel(self, channel: int) -> None:
        """Read one channel again (after a write) and hand the result to the entities."""
        if self.data is None or channel not in self.data.channels:
            return
        try:
            await self._read_channel(self.data.channels[channel])
        except LapiError as err:
            _LOGGER.warning("Could not read channel %s back: %s", channel, err)
        self.async_set_updated_data(self.data)

    # -- repairs -----------------------------------------------------------------------------------------

    def _update_issues(self, state: NvrState) -> None:
        issue_id = f"clock_{self.config_entry.entry_id}"
        if abs(state.clock_offset) > CLOCK_DRIFT_ISSUE_SECONDS:
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="clock_drift",
                translation_placeholders={"name": self.config_entry.title, "offset": f"{state.clock_offset:+.0f}"})
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        bad = [d for d in state.disks if d.get("Status") not in (0, DISK_OK)]
        issue_id = f"disk_{self.config_entry.entry_id}"
        if bad:
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
                translation_key="disk_problem",
                translation_placeholders={"name": self.config_entry.title,
                                          "disks": ", ".join(f"{d['ID']}: {DISK_STATUS.get(d['Status'], d['Status'])}" for d in bad)})
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # -- writes ------------------------------------------------------------------------------------------

    async def _save_plan(self, kind: str, channel: int, plan: dict[str, Any] | None) -> None:
        if plan and week_plan_kind(plan) != "off":
            self.saved_plans[kind][str(channel)] = plan
            await self._store.async_save(self.saved_plans)

    async def async_set_record_mode(self, channel: int, mode: str) -> None:
        ch = self._channel(channel)
        schedule = dict(ch.record or {})
        if mode == "custom":
            plan = self.saved_plans["record"].get(str(channel))
            if not plan:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_custom_plan")
        else:
            plan = {"off": empty_week_plan(), "continuous": full_week_plan(ARM_SCHEDULE),
                    "event": full_week_plan(ARM_MOTION)}[mode]
        if ch.record_mode == "custom":
            await self._save_plan("record", channel, ch.record.get("WeekPlan"))
        schedule.update(Enabled=1, WeekPlan=plan)
        schedule.setdefault("RecordRule", {"PreRecordTime": 10, "PostRecordTime": 60})
        await self._write(channel, self.client.set_record_schedule(channel, schedule))

    async def async_set_detection(self, channel: int, kind: str, on: bool) -> None:
        ch = self._channel(channel)
        if kind == "motion":
            if not on:
                await self._save_plan("motion", channel, ch.motion_plan)
                plan = empty_week_plan()
            else:
                plan = self.saved_plans["motion"].get(str(channel)) or full_week_plan(ARM_SCHEDULE)
            await self._write(channel, self.client.set_week_plan(channel, "motion", plan))
        else:
            rule = dict(ch.rules.get(kind) or {})
            rule["Enabled"] = 1 if on else 0
            await self._write(channel, self.client.put(f"/LAPI/V1.0/Channels/{channel}/{RULE_DETECTIONS[kind]}", rule))

    async def _write(self, channel: int, call: Any) -> None:
        try:
            await call
        except LapiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except LapiError as err:
            raise ServiceValidationError(f"{self.config_entry.title} refused the change: {err}") from err
        await self.async_refresh_channel(channel)

    def _channel(self, channel: int) -> Channel:
        try:
            return self.data.channels[channel]
        except (AttributeError, KeyError):
            raise ServiceValidationError(f"{self.config_entry.title} has no channel {channel}") from None

    async def async_set_time(self) -> None:
        await self.client.set_time(int(time.time()))
        await self.async_request_refresh()

    async def async_reboot(self) -> None:
        await self.client.reboot()


def configured_channels(state: NvrState) -> list[Channel]:
    """The channels that have a camera behind them (an NVR lists empty slots too)."""
    return [ch for ch in state.channels.values() if ch.address]
