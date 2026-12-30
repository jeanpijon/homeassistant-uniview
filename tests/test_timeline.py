from __future__ import annotations

import sys
import time

import pytest
from homeassistant.components.camera import async_get_image, async_get_stream_source

from custom_components.uniview import timeline
from custom_components.uniview.const import DOMAIN
from custom_components.uniview.events import ALARM_URL
from custom_components.uniview.timeline import events_of, recording_ranges
from tests.conftest import API, CHANNELS, JPEG
from tests.test_alarms import push
from tests.test_integration import entity_id, setup

DAY = 1798502400  # 2026-12-29 00:00 UTC


def hourly_records(request, body):
    """The recording list as an NVR with 24/7 recording gives it: an hour is one segment, cut at 10 min past for
    a minute of motion (the NVR marks that segment 128 + 4)."""
    begin, end = int(request.query["Begin"]), int(request.query["End"])
    infos = []
    for hour in range(begin // 3600 * 3600, end, 3600):
        infos += [{"FileName": "", "RecordType": 128, "Begin": hour, "End": hour + 600},
                  {"FileName": "", "RecordType": 132, "Begin": hour + 600, "End": hour + 660},
                  {"FileName": "", "RecordType": 128, "Begin": hour + 660, "End": hour + 3600}]
    return {"Nums": len(infos), "RecordInfos": infos}


@pytest.fixture(autouse=True)
def hourly(nvr):
    """The NVR here records 24/7: its recording list follows the question (the captured one is of one June day)."""
    for ch in CHANNELS:
        nvr.store[f"{API}/Channels/{ch}/Media/Video/Streams/0/Records"] = hourly_records


# -- what the card draws -------------------------------------------------------------------------------------

def test_segments_that_follow_each_other_are_one_stretch():
    records = [(100, 200, 128), (201, 300, 132), (400, 500, 128)]
    assert recording_ranges(records) == [[100, 300], [400, 500]]


def test_events_are_the_segments_the_nvr_marked_and_close_ones_merge():
    records = [(0, 100, 128), (100, 160, 132), (160, 300, 128), (300, 340, 132), (340, 700, 128), (700, 760, 128 + 512 + 1024)]
    assert events_of(records) == [
        {"start": 100, "end": 160, "types": ["motion"]},
        {"start": 300, "end": 340, "types": ["motion"]},
        {"start": 700, "end": 760, "types": ["line crossing", "intrusion"]},
    ]
    assert events_of([(0, 50, 128), (50, 90, 0)]) == []  # scheduled and manual recordings are not events
    merged = events_of([(100, 160, 4), (170, 200, 8)])  # 10 s apart: one event, both causes
    assert merged == [{"start": 100, "end": 200, "types": ["motion", "alarm input"]}]


# -- the websocket command --------------------------------------------------------------------------------------

async def ask(ws, entry, camera=1, start=DAY + 10 * 3600, end=DAY + 12.5 * 3600, id=1):
    await ws.send_json({"id": id, "type": "uniview/timeline", "entry_id": entry.entry_id, "camera_id": camera, "start": start, "end": end})
    return await ws.receive_json()


async def test_the_timeline_lists_recordings_and_events(hass, hass_ws_client, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    answer = await ask(await hass_ws_client(hass), nvr_entry)
    assert answer["success"]
    result = answer["result"]
    # the segments that touch the window follow each other: one stretch (from 09:11, the end of the hour before)
    assert result["recordings"] == [[DAY + 9 * 3600 + 660, DAY + 13 * 3600]]
    assert [(e["start"] - DAY, e["types"]) for e in result["events"]] == [
        (h * 3600 + 600, ["motion"]) for h in (10, 11, 12)]
    assert result["pre_roll"] == 5 and result["end"] == DAY + 12.5 * 3600


async def test_the_nvr_is_asked_once_for_a_window_that_is_over(hass, hass_ws_client, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    ws = await hass_ws_client(hass)
    await ask(ws, nvr_entry)
    asked = [r for r in nvr.requests if "/Streams/0/Records?" in r[1]]
    assert 1 <= len(asked) <= 2  # six-hour windows: the 06-12 and the 12-18 one
    await ask(ws, nvr_entry, id=2)
    await ask(ws, nvr_entry, start=DAY + 8 * 3600, end=DAY + 9 * 3600, id=3)
    assert [r for r in nvr.requests if "/Streams/0/Records?" in r[1]] == asked


async def test_the_timeline_of_an_unknown_camera_is_an_error(hass, hass_ws_client, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    ws = await hass_ws_client(hass)
    assert (await ask(ws, nvr_entry, camera=4))["error"]["code"] == "not_found"  # an empty slot
    await ws.send_json({"id": 2, "type": "uniview/timeline", "entry_id": "nonesuch", "camera_id": 1, "start": 0, "end": 1})
    assert (await ws.receive_json())["error"]["code"] == "not_found"


async def test_the_timeline_says_so_when_the_nvr_cannot_list_recordings(hass, hass_ws_client, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    del nvr.store[f"{API}/Channels/1/Media/Video/Streams/0/Records"]  # "not supported"
    answer = await ask(await hass_ws_client(hass), nvr_entry)
    assert answer["error"]["code"] == "unavailable"


# -- the clips ---------------------------------------------------------------------------------------------------

@pytest.fixture
def ffmpeg(monkeypatch):
    """A stand-in for ffmpeg that writes a file, and a list of what it was asked to do."""
    calls: list[dict] = []
    behaviour = {"fail_with_tag": False}

    def fake_command(binary, url, duration, output, h264=False, copy_tag=None):
        calls.append({"url": url, "duration": duration, "h264": h264, "tag": list(copy_tag or [])})
        if behaviour["fail_with_tag"] and copy_tag:
            return [sys.executable, "-c", "pass"]  # writes nothing: a camera that refuses the hvc1 tag
        return [sys.executable, "-c", f"open({output!r}, 'wb').write(b'MP4DATA' * 1000)"]

    monkeypatch.setattr(timeline, "clip_command", fake_command)
    return calls, behaviour


def clip_url(entry, channel=1, start=None, duration=60):
    return f"/api/uniview/play/{entry.entry_id}/{channel}/{start or int(time.time()) - 3600}_{duration}.mp4"


async def test_a_clip_is_a_complete_mp4_that_takes_range_requests(hass, hass_client, nvr, nvr_entry, ffmpeg):
    calls, _ = ffmpeg
    await setup(hass, nvr_entry)
    client = await hass_client()
    start = int(time.time()) - 3600
    response = await client.get(clip_url(nvr_entry, start=start))
    assert response.status == 200 and response.headers["Content-Type"] == "video/mp4"
    assert await response.read() == b"MP4DATA" * 1000
    assert response.headers["Cache-Control"].startswith("private")
    part = await client.get(clip_url(nvr_entry, start=start), headers={"Range": "bytes=0-6"})
    assert part.status == 206 and await part.read() == b"MP4DATA"
    assert len(calls) == 1  # a clip that is over is made once
    # ffmpeg talks to the local forwarder with the NVR's login, never to the NVR directly
    assert calls[0]["url"].startswith("rtsp://admin:secret@127.0.0.1:") and "192.168.11.115" not in calls[0]["url"]
    assert calls[0]["url"].endswith("/c1/b1749690000/e1749690300/replay/")  # the path the NVR gave
    assert calls[0]["duration"] == 60 and calls[0]["tag"] == ["-tag:v", "hvc1"]
    # the replay is asked for a few seconds more than the clip, so that ffmpeg ends by itself at `-t`
    asked = [r[1] for r in nvr.requests if "/Channels/1/Media/Video/Streams/RecordURL" in r[1]]
    assert asked == [f"{API}/Channels/1/Media/Video/Streams/RecordURL?Begin={start}&End={start + 60 + timeline.REPLAY_EXTRA}"]


async def test_a_clip_at_the_live_edge_is_made_again_and_ends_before_now(hass, hass_client, nvr, nvr_entry, ffmpeg):
    calls, _ = ffmpeg
    await setup(hass, nvr_entry)
    client = await hass_client()
    start = int(time.time()) - 20
    for _ in range(2):
        response = await client.get(clip_url(nvr_entry, start=start, duration=60))
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert len(calls) == 2 and 15 <= calls[0]["duration"] <= 19  # up to two seconds ago: it is not recorded yet
    assert (await client.get(clip_url(nvr_entry, start=int(time.time()) + 100))).status == 409


async def test_a_camera_that_refuses_the_hvc1_tag_gets_a_clip_without_it(hass, hass_client, nvr, nvr_entry, ffmpeg):
    calls, behaviour = ffmpeg
    behaviour["fail_with_tag"] = True
    await setup(hass, nvr_entry)
    response = await (await hass_client()).get(clip_url(nvr_entry))
    assert response.status == 200
    assert [c["tag"] for c in calls] == [["-tag:v", "hvc1"], []]


async def test_the_transcode_option_makes_h264_clips(hass, hass_client, nvr, nvr_entry, ffmpeg):
    calls, _ = ffmpeg
    hass.config_entries.async_update_entry(nvr_entry, options={"transcode": True})
    await setup(hass, nvr_entry)
    assert (await (await hass_client()).get(clip_url(nvr_entry))).status == 200
    assert calls[0]["h264"] is True and calls[0]["tag"] == []


async def test_no_clip_when_ffmpeg_makes_nothing(hass, hass_client, nvr, nvr_entry, monkeypatch):
    monkeypatch.setattr(timeline, "clip_command", lambda *a, **k: [sys.executable, "-c", "pass"])
    await setup(hass, nvr_entry)
    response = await (await hass_client()).get(clip_url(nvr_entry))
    assert response.status == 503 and await response.text() == "No recording at this time"


async def test_a_clip_is_refused_for_what_is_not_a_camera(hass, hass_client, hass_client_no_auth, nvr, nvr_entry, ffmpeg):
    await setup(hass, nvr_entry)
    client = await hass_client()
    assert (await client.get(clip_url(nvr_entry, channel=4))).status == 404
    assert (await client.get("/api/uniview/play/nonesuch/1/100_60.mp4")).status == 404
    assert (await client.get(f"/api/uniview/play/{nvr_entry.entry_id}/x/100_60.mp4")).status == 400
    assert (await (await hass_client_no_auth()).get(clip_url(nvr_entry))).status == 401


async def test_the_clip_files_are_pruned(hass, hass_client, nvr, nvr_entry, ffmpeg, monkeypatch):
    monkeypatch.setattr(timeline, "CACHE_MAX_FILES", 2)
    await setup(hass, nvr_entry)
    client = await hass_client()
    start = int(time.time()) - 7200
    for n in range(4):
        assert (await client.get(clip_url(nvr_entry, start=start + 100 * n))).status == 200
    files = list(nvr_entry.runtime_data.clips._dir.glob("*.mp4"))
    assert len(files) <= 3  # pruned before each new clip: at most the limit plus the one just made


# -- the sensor the card is bound to ------------------------------------------------------------------------------

async def test_the_last_event_sensor_tells_the_card_where_to_ask(hass, hass_client_no_auth, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    state = hass.states.get(entity_id(hass, "sensor", "5_last_event"))
    assert state.attributes["entry_id"] == nvr_entry.entry_id and state.attributes["camera_id"] == 5
    assert state.attributes["timeline_ws"] == "uniview/timeline"
    assert state.attributes["play_url"] == "/api/uniview/play/{entry_id}/{camera_id}/{start}_{duration}.mp4"
    assert state.attributes["active"] is False and state.attributes["event_id"] is None and state.state == "unknown"
    client = await hass_client_no_auth()
    await client.post(ALARM_URL, json=push("MotionAlarmOn"))
    await hass.async_block_till_done()
    state = hass.states.get(entity_id(hass, "sensor", "5_last_event"))
    assert state.attributes["active"] is True and abs(state.attributes["event_id"] - time.time()) < 30
    assert state.state != "unknown"
    other = hass.states.get(entity_id(hass, "sensor", "1_last_event"))
    assert other.attributes["active"] is False  # the push was for the gate
    await client.post(ALARM_URL, json=push("MotionAlarmOff"))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "sensor", "5_last_event")).attributes["active"] is False


async def test_the_card_is_served_to_the_frontend(hass, hass_client_no_auth, nvr, nvr_entry, extra_js):
    await setup(hass, nvr_entry)
    extra_js.assert_called_once_with(hass, "/uniview_static/surveillance-station-card.js?v=0.2.0")
    client = await hass_client_no_auth()
    card = await client.get("/uniview_static/surveillance-station-card.js")
    assert card.status == 200 and "surveillance-station-card" in await card.text()
    assert (await client.get("/uniview_static/translations/cs.json")).status == 200


# -- the cameras ----------------------------------------------------------------------------------------------------

async def test_each_camera_has_a_main_and_a_sub_stream(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    main = entity_id(hass, "camera", "5_camera_0")
    sub = entity_id(hass, "camera", "5_camera_1")
    assert main != sub and hass.states.get(main) and hass.states.get(sub)
    assert await async_get_stream_source(hass, main) == "rtsp://admin:secret@192.168.11.115:554/unicast/c5/s0/live"
    assert (await async_get_stream_source(hass, sub)).endswith("/unicast/c5/s1/live")
    assert (await async_get_image(hass, sub)).content == JPEG
    assert (await async_get_image(hass, main)).content == JPEG
    assert len([r for r in nvr.requests if r[1].endswith("/Snapshot")]) == 2
