from __future__ import annotations

import time

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.uniview.const import DOMAIN
from custom_components.uniview.lapi import ARM_MOTION, ARM_SCHEDULE, full_week_plan, week_plan_kind
from tests.conftest import API, CHANNELS

SERIAL = "210235T0000000000000"


async def setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def entity_id(hass, platform: str, key: str) -> str:
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{SERIAL}_{key}")
    assert found, f"no {platform} entity {key}"
    return found


async def test_setup_creates_the_entities(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    registry = er.async_get(hass)
    entries = [e for e in registry.entities.values() if e.platform == DOMAIN]
    by_domain = lambda d: sorted(e.unique_id for e in entries if e.domain == d)  # noqa: E731
    # per camera: online, motion and video loss sensors and a record select; none for the three empty slots
    assert len(by_domain("select")) == len(CHANNELS)
    assert len(by_domain("binary_sensor")) == 3 * len(CHANNELS) + 1  # and the NVR's "alarm push" sensor
    # only the bay with a disk in it
    assert by_domain("sensor") == sorted([f"{SERIAL}_{k}" for k in ("clock_offset", "disk2_status", "disk2_free", "disk2_used")]
                                         + [f"{SERIAL}_{ch}_last_event" for ch in CHANNELS])
    assert len(by_domain("camera")) == 2 * len(CHANNELS)  # main and sub stream of each
    assert by_domain("button") == sorted(f"{SERIAL}_{k}" for k in ("set_time", "reboot"))
    # motion detection is armed by a week plan, intrusion has a rule: only those the captured NVR answered
    assert {e.unique_id.split("_", 1)[1] for e in entries if e.domain == "switch"} == {
        f"{ch}_{kind}_detection" for ch in CHANNELS for kind in ("motion", "intrusion")}
    # the cameras hang off the NVR in the device registry
    from homeassistant.helpers import device_registry as dr
    devices = dr.async_get(hass)
    nvr_device = devices.async_get_device_by_identifier((DOMAIN, SERIAL), nvr_entry.entry_id)
    assert nvr_device and nvr_device.sw_version == "B3226P72"
    gate = devices.async_get_device_by_identifier((DOMAIN, f"{SERIAL}_5"), nvr_entry.entry_id)
    assert gate.via_device_id == nvr_device.id


async def test_states(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    assert hass.states.get(entity_id(hass, "select", "1_record_mode")).state == "off"
    assert hass.states.get(entity_id(hass, "binary_sensor", "1_online")).state == "on"
    assert hass.states.get(entity_id(hass, "sensor", "disk2_status")).state == "normal"
    assert float(hass.states.get(entity_id(hass, "sensor", "disk2_free")).state) == pytest.approx(0.75, abs=0.01)
    assert float(hass.states.get(entity_id(hass, "sensor", "disk2_used")).state) >= 99.9
    assert abs(float(hass.states.get(entity_id(hass, "sensor", "clock_offset")).state)) < 5
    assert hass.states.get(entity_id(hass, "switch", "1_motion_detection")).state == "on"  # a full-day plan
    assert hass.states.get(entity_id(hass, "switch", "1_intrusion_detection")).state == "off"  # Rule.Enabled 0


async def test_record_mode_is_written_and_read_back(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    select = entity_id(hass, "select", "5_record_mode")
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "continuous"}, blocking=True)
    path = f"{API}/Channels/5/Storage/Schedule/Record"
    written = nvr.store[path]
    assert written["Enabled"] == 1 and week_plan_kind(written["WeekPlan"]) == "continuous"
    assert written["RecordRule"] == {"PreRecordTime": 10, "PostRecordTime": 60}  # the rest of the plan is kept
    assert hass.states.get(select).state == "continuous"
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "event"}, blocking=True)
    assert nvr.store[path]["WeekPlan"]["Days"][0]["TimeSectionInfos"][0]["ArmingType"] == ARM_MOTION
    assert hass.states.get(select).state == "event"
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "off"}, blocking=True)
    assert hass.states.get(select).state == "off"
    other = nvr.store[f"{API}/Channels/8/Storage/Schedule/Record"]
    assert week_plan_kind(other["WeekPlan"]) == "off"  # nothing else was touched


async def test_a_custom_plan_can_be_left_and_restored(hass, nvr, nvr_entry):
    custom = full_week_plan(ARM_SCHEDULE)
    custom["Days"][0]["TimeSectionInfos"][0]["End"] = "12:00:00"
    nvr.store[f"{API}/Channels/2/Storage/Schedule/Record"]["WeekPlan"] = custom
    await setup(hass, nvr_entry)
    select = entity_id(hass, "select", "2_record_mode")
    assert hass.states.get(select).state == "custom"
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "continuous"}, blocking=True)
    assert hass.states.get(select).state == "continuous"
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "custom"}, blocking=True)
    assert nvr.store[f"{API}/Channels/2/Storage/Schedule/Record"]["WeekPlan"] == custom
    assert hass.states.get(select).state == "custom"


async def test_custom_without_a_saved_plan_is_refused(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    select = entity_id(hass, "select", "1_record_mode")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "custom"}, blocking=True)


async def test_motion_switch_keeps_the_plan_it_replaces(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    switch = entity_id(hass, "switch", "1_motion_detection")
    path = f"{API}/Channels/1/Alarm/MotionDetection/WeekPlan"
    original = nvr.store[path]
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert week_plan_kind(nvr.store[path]) == "off" and hass.states.get(switch).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert nvr.store[path] == original and hass.states.get(switch).state == "on"


async def test_intrusion_switch_toggles_the_rule(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    switch = entity_id(hass, "switch", "3_intrusion_detection")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert nvr.store[f"{API}/Channels/3/Smart/IntrusionDetection/Rule"] == {"Enabled": 1}
    assert hass.states.get(switch).state == "on"


async def test_a_rejected_write_is_an_error_not_a_crash(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    del nvr.store[f"{API}/Channels/1/Storage/Schedule/Record"]  # the device now says "Not Supported"
    with pytest.raises(ServiceValidationError, match="refused"):
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": entity_id(hass, "select", "1_record_mode"), "option": "continuous"}, blocking=True)


async def test_clock_drift_raises_and_clears_a_repair_issue(hass, nvr, nvr_entry):
    nvr.store[f"{API}/System/Time"] = {"TimeZone": "GMT+01:00", "DeviceTime": 1661868108, "DateFormat": 0, "HourFormat": 1}
    await setup(hass, nvr_entry)
    issue_id = f"clock_{nvr_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert float(hass.states.get(entity_id(hass, "sensor", "clock_offset")).state) < -1e8
    nvr.store[f"{API}/System/Time"] = lambda request, body: {"TimeZone": "GMT+01:00", "DeviceTime": int(time.time())}
    await nvr_entry.runtime_data.async_refresh()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_set_time_button(hass, nvr, nvr_entry):
    nvr.store[f"{API}/System/Time"] = {"TimeZone": "GMT+01:00", "DeviceTime": 1661868108, "DateFormat": 0, "HourFormat": 1}
    await setup(hass, nvr_entry)
    await hass.services.async_call("button", "press", {"entity_id": entity_id(hass, "button", "set_time")}, blocking=True)
    assert abs(nvr.store[f"{API}/System/Time"]["DeviceTime"] - time.time()) < 5


async def test_a_bad_disk_raises_a_repair_issue(hass, nvr, nvr_entry):
    nvr.store[f"{API}/Storage/Containers/DetailInfos"]["LocalHDDList"][1]["Status"] = 5
    await setup(hass, nvr_entry)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"disk_{nvr_entry.entry_id}")
    assert issue and "2: abnormal" in issue.translation_placeholders["disks"]
    assert hass.states.get(entity_id(hass, "sensor", "disk2_status")).state == "abnormal"


async def test_interfaces_the_device_rejected_are_not_asked_again(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    tamper = [r for r in nvr.requests if "TamperDetection/Rule" in r[1]]
    assert len(tamper) == len(CHANNELS)  # once per camera, at the first poll
    nvr_entry.runtime_data._force_slow = True
    await nvr_entry.runtime_data.async_refresh()
    assert len([r for r in nvr.requests if "TamperDetection/Rule" in r[1]]) == len(tamper)


async def test_wrong_password_starts_reauth(hass, nvr, nvr_entry):
    nvr.password = "changed"
    assert not await hass.config_entries.async_setup(nvr_entry.entry_id)
    assert nvr_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_unload(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    assert await hass.config_entries.async_unload(nvr_entry.entry_id)
    assert nvr_entry.state is ConfigEntryState.NOT_LOADED


async def test_polling_backs_off_while_the_device_refuses_and_recovers(hass, nvr, nvr_entry):
    """A wrong password must not be tried every minute (an NVR may lock the account)."""
    await setup(hass, nvr_entry)
    coordinator = nvr_entry.runtime_data
    assert coordinator.update_interval.total_seconds() == 60
    nvr.fail_599 = 10**6
    intervals = []
    for _ in range(6):
        await coordinator.async_refresh()
        intervals.append(coordinator.update_interval.total_seconds())
    assert intervals == [120, 240, 480, 900, 900, 900]  # doubling, then capped at 15 minutes
    nvr.fail_599 = 0
    await coordinator.async_refresh()
    assert coordinator.update_interval.total_seconds() == 60 and coordinator.last_update_success
