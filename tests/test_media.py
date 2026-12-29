from __future__ import annotations

import sys

import pytest
from homeassistant.components import media_source
from homeassistant.components.media_source import Unresolvable

from custom_components.uniview import replay
from custom_components.uniview.const import DOMAIN
from tests.test_integration import setup


async def browse(hass, identifier: str = ""):
    return await media_source.async_browse_media(hass, f"media-source://{DOMAIN}/{identifier}".rstrip("/"))


@pytest.fixture
async def loaded(hass, nvr, nvr_entry):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "media_source", {})
    await setup(hass, nvr_entry)
    return nvr_entry


async def test_the_tree_down_to_a_recording(hass, nvr, loaded):
    entry = loaded.entry_id
    root = await browse(hass)
    assert [c.title for c in root.children if c.identifier == entry] == ["NVR302-08S (nvr)"]
    cameras = await browse(hass, entry)
    assert [c.title for c in cameras.children] == ["Hlavní dveře", "Zahrada", "Terasa", "Brana", "Servis"]  # not the empty slots
    months = await browse(hass, f"{entry}/1")
    assert len(months.children) == 12
    days = await browse(hass, f"{entry}/1/2025-06")
    assert days.children[0].title.startswith("2025-06-30") and "events" in days.children[0].title  # newest first
    assert len(days.children) == 20  # the captured calendar: 11th to 30th
    recordings = await browse(hass, f"{entry}/1/2025-06/2025-06-12")
    assert recordings.children and all(c.can_play for c in recordings.children)
    first = recordings.children[0]
    assert "motion" in first.title and first.title[2] == ":"


async def test_a_recording_resolves_to_a_signed_replay_url(hass, nvr, loaded):
    entry = loaded.entry_id
    recordings = await browse(hass, f"{entry}/1/2025-06/2025-06-12")
    play = await media_source.async_resolve_media(hass, f"media-source://{DOMAIN}/{recordings.children[0].identifier}", None)
    assert play.mime_type == "video/mp4"
    assert play.url.startswith(f"/api/uniview/replay/{entry}/1/1749688244/1749688328?authSig=")


async def test_a_folder_does_not_resolve(hass, nvr, loaded):
    with pytest.raises(Unresolvable):
        await media_source.async_resolve_media(hass, f"media-source://{DOMAIN}/{loaded.entry_id}/1", None)


async def test_an_unknown_device_is_unresolvable(hass, nvr, loaded):
    with pytest.raises(Unresolvable):
        await browse(hass, "nonesuch/1")


def test_the_nvr_login_goes_into_the_rtsp_address():
    url = replay.with_login("rtsp://192.168.11.115:554/c1/b1/e2/replay/", "admin", "p@ss:w/rd")
    assert url == "rtsp://admin:p%40ss%3Aw%2Frd@192.168.11.115:554/c1/b1/e2/replay/"
    command = replay.ffmpeg_command("ffmpeg", url, 84)
    assert command[0] == "ffmpeg" and command[command.index("-i") + 1] == url
    assert command[-1] == "pipe:1" and "frag_keyframe+empty_moov+default_base_moof" in command
    # it stops by itself: the NVR does not end a replay (found live: ffmpeg hung after the last frame)
    assert command[command.index("-t") + 1] == "84" and "-timeout" in command
    assert command[command.index("-c:v") + 1] == "copy"
    assert "libx264" in replay.ffmpeg_command("ffmpeg", url, 84, h264=True)


async def test_the_replay_view_streams_what_ffmpeg_makes(hass, hass_client, nvr, loaded, monkeypatch):
    seen = {}

    def fake_command(binary, rtsp_url, duration, h264=False):
        seen["rtsp"], seen["duration"], seen["h264"] = rtsp_url, duration, h264
        return [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'MP4DATA' * 20000)"]

    monkeypatch.setattr(replay, "ffmpeg_command", fake_command)
    client = await hass_client()
    response = await client.get(f"/api/uniview/replay/{loaded.entry_id}/1/1749688244/1749688328")
    assert response.status == 200 and response.headers["Content-Type"] == "video/mp4"
    body = await response.read()
    assert len(body) == 7 * 20000 and body.startswith(b"MP4DATA")
    # the address came from the NVR (the fixture's RecordURL answer is a callable here), with the login in it
    assert seen["rtsp"].startswith("rtsp://admin:secret@192.168.11.115:554/c1/")
    assert seen["duration"] == 84 and seen["h264"] is False
    response = await client.get(f"/api/uniview/replay/{loaded.entry_id}/1/1749688244/1749688328/h264")
    assert response.status == 200 and seen["h264"] is True


async def test_the_transcode_option_picks_the_h264_url(hass, nvr, loaded):
    hass.config_entries.async_update_entry(loaded, options={"transcode": True})
    play = await media_source.async_resolve_media(hass, f"media-source://{DOMAIN}/{loaded.entry_id}/1/2025-06/2025-06-12/100-200", None)
    assert play.url.startswith(f"/api/uniview/replay/{loaded.entry_id}/1/100/200/h264?authSig=")


async def test_options_flow_sets_the_transcode_option(hass, nvr, loaded):
    result = await hass.config_entries.options.async_init(loaded.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"transcode": True})
    assert result["type"].value == "create_entry" and loaded.options["transcode"] is True


async def test_the_replay_view_refuses_what_is_not_a_recording(hass, hass_client, nvr, loaded):
    client = await hass_client()
    assert (await client.get(f"/api/uniview/replay/{loaded.entry_id}/1/200/100")).status == 400
    assert (await client.get(f"/api/uniview/replay/{loaded.entry_id}/1/0/999999")).status == 400  # more than a day
    assert (await client.get("/api/uniview/replay/nonesuch/1/100/200")).status == 404


async def test_the_replay_view_needs_a_login(hass, hass_client_no_auth, nvr, loaded):
    client = await hass_client_no_auth()
    assert (await client.get(f"/api/uniview/replay/{loaded.entry_id}/1/100/200")).status == 401
