from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.uniview.const import DOMAIN
from custom_components.uniview.events import ALARM_URL, BUS_EVENT, parse_alarm
from tests.conftest import API
from tests.test_integration import SERIAL, entity_id, setup

REFERENCE = "127.0.0.1:8123/Subscription/Subscribers/1"


def push(kind: str, channel: int = 5, reference: str = REFERENCE, source_type: int = 8) -> dict:
    return {"Reference": reference, "AlarmInfo": {"AlarmSrcType": source_type, "AlarmSrcID": channel, "TimeStamp": 1798588591, "AlarmType": kind}}


# -- reading a push -------------------------------------------------------------------------------------

def test_parse_the_pushes_the_nvr_sends():
    on = parse_alarm(push("MotionAlarmOn"))
    assert (on.kind, on.on, on.channel) == ("motion", True, 5)
    assert parse_alarm(push("MotionAlarmOff")).on is False
    loss = parse_alarm(push("VideoLossAlarmOn", channel=2))
    assert (loss.kind, loss.on, loss.channel) == ("video_loss", True, 2)
    disk = parse_alarm(push("DiskOffline", channel=1, source_type=0))
    assert (disk.kind, disk.on, disk.channel) == ("disk_offline", None, None)  # a disk, not a channel
    assert parse_alarm(push("IntrusionOn")).kind == "intrusion"


@pytest.mark.parametrize("junk", [None, [], {}, {"AlarmInfo": None}, {"AlarmInfo": {"AlarmType": 5}}])
def test_junk_is_not_an_alarm(junk):
    assert parse_alarm(junk) is None


# -- the subscription -----------------------------------------------------------------------------------

async def test_setup_subscribes_and_unload_unsubscribes(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    posts = [r for r in nvr.requests if r[0] == "POST" and r[2]]
    assert len(posts) == 1
    body = posts[0][2]
    assert body["Duration"] == 3600 and body["Port"] == hass.http.server_port and body["AddressType"] == 0
    assert hass.states.get(entity_id(hass, "binary_sensor", "alarm_push")).state == "on"
    await hass.config_entries.async_unload(nvr_entry.entry_id)
    assert ("DELETE", f"{API}/System/Event/Subscription/1", None) in nvr.requests


async def test_the_subscription_is_renewed(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    # (the timer is the plain `async_track_time_interval` one; moving the clock here would also time out the
    # test's own HTTP connections, so the renewal is run directly)
    assert nvr_entry.runtime_data.alarms._unsub is not None
    await nvr_entry.runtime_data.alarms._renew()
    assert ("PUT", f"{API}/System/Event/Subscription/1", {"Duration": 3600}) in nvr.requests


async def test_a_forgotten_subscription_is_made_again(hass, nvr, nvr_entry):
    """The NVR restarted: it answers "not supported" to the renewal; a new subscription follows."""
    await setup(hass, nvr_entry)
    del nvr.store[f"{API}/System/Event/Subscription/1"]
    await nvr_entry.runtime_data.alarms._renew()
    assert len([r for r in nvr.requests if r[0] == "POST" and r[2]]) == 2
    assert nvr_entry.runtime_data.alarms.reference.endswith("/Subscribers/2")
    assert hass.states.get(entity_id(hass, "binary_sensor", "alarm_push")).state == "on"


async def test_setup_survives_a_subscription_that_fails(hass, nvr, nvr_entry):
    del nvr.store[f"{API}/System/Event/Subscription"]
    await setup(hass, nvr_entry)
    assert hass.states.get(entity_id(hass, "binary_sensor", "alarm_push")).state == "off"
    assert hass.states.get(entity_id(hass, "select", "1_record_mode")).state == "off"  # the rest works


# -- receiving ------------------------------------------------------------------------------------------

async def test_motion_on_and_off(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    client = await hass_client_no_auth()
    motion = entity_id(hass, "binary_sensor", "5_motion_alarm")
    other = entity_id(hass, "binary_sensor", "1_motion_alarm")
    assert hass.states.get(motion).state == "off"
    seen = []
    hass.bus.async_listen(BUS_EVENT, callback(lambda event: seen.append(event.data)))
    response = await client.post(ALARM_URL, json=push("MotionAlarmOn"))
    assert response.status == 200 and (await response.json())["Response"]["ResponseCode"] == 0
    await hass.async_block_till_done()
    assert hass.states.get(motion).state == "on" and hass.states.get(other).state == "off"
    assert seen[-1]["type"] == "MotionAlarmOn" and seen[-1]["channel"] == 5 and seen[-1]["on"] is True
    await client.post(ALARM_URL, json=push("MotionAlarmOff"))
    await hass.async_block_till_done()
    assert hass.states.get(motion).state == "off"


async def test_a_lost_off_does_not_leave_the_sensor_on(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    client = await hass_client_no_auth()
    motion = entity_id(hass, "binary_sensor", "5_motion_alarm")
    await client.post(ALARM_URL, json=push("MotionAlarmOn"))
    await hass.async_block_till_done()
    assert hass.states.get(motion).state == "on"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=3))
    await hass.async_block_till_done()
    assert hass.states.get(motion).state == "off"


async def test_video_loss_and_one_off_events(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    client = await hass_client_no_auth()
    seen = []
    hass.bus.async_listen(BUS_EVENT, callback(lambda event: seen.append(event.data)))
    await client.post(ALARM_URL, json=push("VideoLossAlarmOn", channel=8))
    await client.post(ALARM_URL, json=push("DiskOffline", channel=1, source_type=0))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "binary_sensor", "8_video_loss_alarm")).state == "on"
    assert [e["kind"] for e in seen] == ["video_loss", "disk_offline"] and seen[1]["channel"] is None


async def test_a_push_with_the_wrong_reference_is_refused(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    client = await hass_client_no_auth()
    response = await client.post(ALARM_URL, json=push("MotionAlarmOn", reference="127.0.0.1:8123/Subscription/Subscribers/9"))
    assert response.status == 403
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "binary_sensor", "5_motion_alarm")).state == "off"


async def test_a_push_that_is_not_json_is_refused(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    client = await hass_client_no_auth()
    assert (await client.post(ALARM_URL, data=b"not json")).status == 400


async def test_the_entities_exist_for_every_camera(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    uids = {e.unique_id for e in er.async_get(hass).entities.values() if e.platform == DOMAIN and e.domain == "binary_sensor"}
    assert {f"{SERIAL}_{ch}_{kind}_alarm" for ch in (1, 2, 3, 5, 8) for kind in ("motion", "video_loss")} <= uids
