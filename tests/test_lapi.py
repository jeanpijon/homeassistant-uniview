from __future__ import annotations

import asyncio
import re

import pytest

from custom_components.uniview.endpoints import ENDPOINTS
from custom_components.uniview.lapi import (
    ARM_MOTION,
    ARM_SCHEDULE,
    LapiAuthError,
    LapiClient,
    LapiConnectionError,
    LapiError,
    LapiNotSupported,
    LapiRejected,
    empty_week_plan,
    full_week_plan,
    week_plan_kind,
)
from tests.fake_lapi import FakeLapi

API = "/LAPI/V1.0"


@pytest.fixture
async def fake():
    server = await FakeLapi().start()
    server.store.update({
        f"{API}/System/DeviceInfo": {"DeviceName": "NVR302-08S", "FirmwareVersion": "B3226P72"},
        f"{API}/System/Time": {"TimeZone": "GMT+01:00", "DeviceTime": 1661868108, "DateFormat": 0, "HourFormat": 1},
        f"{API}/System/Time/NTP": {"Num": 1, "NTPServerInfos": [{"Enabled": 0, "AddressType": 2, "DomainName": "time.windows.com",
                                                                 "Port": 123, "SynchronizeInterval": 600}]},
        f"{API}/Channels/5/Storage/Schedule/Record": {"Enabled": 1, "IsRedundantStorage": 0,
                                                       "RecordRule": {"PreRecordTime": 10, "PostRecordTime": 60},
                                                       "WeekPlan": empty_week_plan()},
        f"{API}/Channels/1/Media/Video/Streams/Records/DailyDistribution": {"Nums": 3, "DailyStatuses": [0, 1, 2]},
        f"{API}/Channels/1/Media/Video/Streams/RecordURL":
            lambda request, body: {"URL": f"rtsp://nvr:554/c1/b{request.query['Begin']}/e{request.query['End']}/replay/"},
    })
    yield server
    await server.stop()


@pytest.fixture
async def client(fake):
    c = LapiClient("127.0.0.1", "admin", "secret", fake.port, backoff=0.01, min_interval=0.0)
    yield c
    await c.close()


async def test_get_returns_data(client):
    assert (await client.device_info())["DeviceName"] == "NVR302-08S"


async def test_wrong_password_is_an_auth_error(fake):
    async with LapiClient("127.0.0.1", "admin", "wrong", fake.port, backoff=0.01) as bad:
        with pytest.raises(LapiAuthError):
            await bad.device_info()


async def test_not_supported_is_its_own_error(client):
    with pytest.raises(LapiNotSupported) as err:
        await client.get(f"{API}/Channels/1/Smart/Capabilities")
    assert err.value.code == 4


async def test_a_single_599_is_retried(client, fake):
    fake.fail_599 = 1
    assert (await client.device_info())["FirmwareVersion"] == "B3226P72"


async def test_599_is_a_rejection_after_one_retry(fake):
    """599 means "rejected" (unsupported interface, invalid value): not worth many retries."""
    fake.fail_599 = 999
    async with LapiClient("127.0.0.1", "admin", "secret", fake.port, backoff=0.01, min_interval=0.0) as c:
        with pytest.raises(LapiRejected, match="599"):
            await c.device_info()
    assert fake.fail_599 == 997  # one try plus one retry


async def test_requests_are_sent_one_at_a_time(fake):
    """An NVR answers 599 to overlapping requests; the client's lock keeps them apart."""
    fake.reject_overlap = True
    fake.delay = 0.02
    async with LapiClient("127.0.0.1", "admin", "secret", fake.port, retries=0, retries_599=0, min_interval=0.0) as c:
        results = await asyncio.gather(*[c.device_info() for _ in range(6)])
    assert len(results) == 6
    assert fake.max_inflight == 1


async def test_unreachable_device_is_a_connection_error():
    async with LapiClient("127.0.0.1", "admin", "secret", 9, retries=1, backoff=0.01, timeout=1) as c:
        with pytest.raises(LapiConnectionError):
            await c.device_info()


async def test_call_fills_the_path_and_query(client, fake):
    data = await client.call("get_channels_media_video_streams_record_url", ch=1, query={"Begin": 10, "End": 20})
    assert data == {"URL": "rtsp://nvr:554/c1/b10/e20/replay/"}
    assert fake.requests[-1][1] == f"{API}/Channels/1/Media/Video/Streams/RecordURL?Begin=10&End=20"


async def test_call_unknown_name(client):
    with pytest.raises(LapiError, match="no interface called"):
        await client.call("get_nothing")


async def test_put_writes_and_reads_back(client, fake):
    await client.set_ntp("192.168.11.1", interval=60)
    # 60 minutes, which the device takes in seconds
    assert fake.store[f"{API}/System/Time/NTP"] == {"Num": 1, "NTPServerInfos": [
        {"Enabled": 1, "Port": 123, "SynchronizeInterval": 3600, "AddressType": 0, "IPAddress": "192.168.11.1"}]}
    assert (await client.ntp())[0]["IPAddress"] == "192.168.11.1"
    await client.set_ntp("pool.ntp.org")
    assert fake.store[f"{API}/System/Time/NTP"]["NTPServerInfos"][0]["DomainName"] == "pool.ntp.org"


async def test_set_time_keeps_the_other_fields(client, fake):
    await client.set_time(1767139200, "GMT+01:00")
    assert fake.store[f"{API}/System/Time"] == {"TimeZone": "GMT+01:00", "DeviceTime": 1767139200,
                                                 "DateFormat": 0, "HourFormat": 1}


async def test_record_schedule_round_trip(client, fake):
    schedule = await client.record_schedule(5)
    assert week_plan_kind(schedule["WeekPlan"]) == "off"
    schedule["WeekPlan"] = full_week_plan(ARM_SCHEDULE)
    await client.set_record_schedule(5, schedule)
    assert week_plan_kind((await client.record_schedule(5))["WeekPlan"]) == "continuous"


async def test_calendar_and_record_url(client):
    assert await client.calendar(1, 2026, 12) == [0, 1, 2]
    assert await client.record_url(1, 100, 200) == "rtsp://nvr:554/c1/b100/e200/replay/"


def test_week_plan_kinds():
    assert week_plan_kind(None) == "off"
    assert week_plan_kind(empty_week_plan()) == "off"
    assert week_plan_kind(full_week_plan(ARM_SCHEDULE)) == "continuous"
    assert week_plan_kind(full_week_plan(ARM_MOTION)) == "event"
    plan = full_week_plan(ARM_SCHEDULE)
    plan["Days"][2]["TimeSectionInfos"][0]["End"] = "12:00:00"
    assert week_plan_kind(plan) == "custom"
    plan = full_week_plan(ARM_SCHEDULE)
    plan["Days"][7] = {"ID": 8, "Num": 0}
    assert week_plan_kind(plan) == "custom"  # a holiday without a plan is not "the same every day"


def test_plans_have_the_days_a_device_takes():
    assert [d["ID"] for d in full_week_plan()["Days"]] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [d["ID"] for d in empty_week_plan(range(1, 8))["Days"]] == [1, 2, 3, 4, 5, 6, 7]  # a camera: no holiday


def test_endpoint_table_is_sound():
    assert len(ENDPOINTS) > 150
    for name, endpoint in ENDPOINTS.items():
        assert re.fullmatch(r"(get|put|post|delete)(_[a-z0-9]+)+", name), name
        assert name.startswith(endpoint.method.lower() + "_")
        assert endpoint.path.startswith("/LAPI/V1.0"), name
        assert set(re.findall(r"\{(\w+)\}", endpoint.path)) <= {"ch", "stream", "id"}, name
        assert "<" not in endpoint.path and "?" not in endpoint.path, name
    # the ones the integration builds on
    for name in ("get_system_time_ntp", "put_system_time_ntp", "get_channels_storage_schedule_record",
                 "put_channels_storage_schedule_record", "post_system_event_subscription", "put_system_reboot",
                 "get_channels_system_channel_detail_infos", "get_storage_containers_detail_infos"):
        assert name in ENDPOINTS
