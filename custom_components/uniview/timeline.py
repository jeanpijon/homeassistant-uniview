"""What the timeline card asks for: which recordings and events there are, and a piece of recording from any moment.

The card (frontend/surveillance-station-card.js, from jeanpijon/ha-surveillance-station) talks to its backend in two
ways, named by the attributes of the "Last event" sensor: a websocket command that lists recordings and events between
two times, and a clip address that returns a complete MP4 of a few seconds to a few minutes (a complete file, because
iOS needs Range requests to play one). The shape of both, the temporary clip cache and the view are adapted from
larsoss/ha-surveillance-station (MIT licence, (c) 2026 larsoss); the NVR side is ours:

 * recordings and events come from the NVR's own recording list: the NVR cuts a segment when motion (or another event)
   starts and marks it with the event's bit, so even a 24/7 recording says where something happened;
 * a clip is made with ffmpeg from the NVR's RTSP replay, which the NVR sends about ten times faster than real time when
   asked (see rtsp_proxy.py), and kept in a small cache in /tmp.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from collections import OrderedDict, defaultdict
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import voluptuous as vol
from aiohttp import web

from homeassistant.components import websocket_api
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback

from .const import CONF_TRANSCODE, DOMAIN, EVENT_BITS, RECORD_TYPES
from .lapi import LapiError
from .replay import SOCKET_TIMEOUT_US, video_args, with_login
from .rtsp_proxy import RTSP_PORT, RtspProxy

if TYPE_CHECKING:
    from .coordinator import UniviewCoordinator

_LOGGER = logging.getLogger(__name__)

WS_TYPE = f"{DOMAIN}/timeline"
PLAY_URL = f"/api/{DOMAIN}/play/{{entry_id}}/{{camera_id}}/{{start}}_{{duration}}.mp4"  # the card fills the braces in

MAX_RANGE = 3 * 86400  # s of timeline per request
WINDOW = 6 * 3600  # the NVR is asked for its recording list in pieces of this length, and each piece is kept
CLOSED_AFTER = 60  # a piece fetched this long after its end will not change any more
OPEN_TTL = 30  # s a piece that is still being recorded is kept
WINDOWS_KEPT = 400
MERGE_GAP = 20  # s: events this close are one event
JOIN_GAP = 2  # s: segments this close are one stretch of recording
PRE_ROLL = 5  # s the card starts before an event
MIN_CHUNK, MAX_CHUNK = 5, 300
MAX_SESSIONS = 4  # replays at once (the NVR took 8 in a probe; a clip needs one for a few seconds)
CACHE_MAX_FILES = 12
CACHE_MAX_AGE = 15 * 60
# Ask the NVR to send as fast as it can (a probe and a clip of each kind, live: about eight times real time).
SPEED_HEADERS = {"Rate-Control": "no"}
# The NVR sends a little less than the window it was asked for (9.0 to 10.0 s of a 10 s window); ffmpeg only ends by itself
# (`-t`) if it gets what it wanted, so the replay is asked for a few seconds more.
REPLAY_EXTRA = 3
EVENT_MASK = sum(1 << bit for bit in EVENT_BITS)


class ClipNotAvailable(Exception):
    """No clip could be made (no recording at that time, the NVR refused the replay, ffmpeg failed)."""


def event_labels(record_type: int) -> list[str]:
    return [RECORD_TYPES[bit] for bit in EVENT_BITS if record_type & (1 << bit)]


def recording_ranges(records: list[tuple[int, int, int]]) -> list[list[int]]:
    """Stretches of recording: segments that follow each other are one."""
    ranges: list[list[int]] = []
    for begin, end, _ in sorted(records):
        if ranges and begin <= ranges[-1][1] + JOIN_GAP:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([begin, end])
    return ranges


def events_of(records: list[tuple[int, int, int]]) -> list[dict[str, Any]]:
    """Events as the card draws them ({start, end, types}): segments the NVR marked with an event bit, merged."""
    events: list[dict[str, Any]] = []
    for begin, end, record_type in sorted(records):
        labels = event_labels(record_type)
        if not labels:
            continue
        if events and begin <= events[-1]["end"] + MERGE_GAP:
            last = events[-1]
            last["end"] = max(last["end"], end)
            last["types"] += [label for label in labels if label not in last["types"]]
        else:
            events.append({"start": begin, "end": end, "types": labels})
    return events


class Recordings:
    """The NVR's recording list, asked for in windows of six hours; a window that is over is kept for good."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._windows: OrderedDict[tuple[int, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)

    async def between(self, channel: int, start: float, end: float) -> list[tuple[int, int, int]]:
        """(begin, end, RecordType) of the segments that touch [start, end]."""
        found: dict[tuple[int, int], int] = {}
        for window in range(int(start) // WINDOW * WINDOW, int(end) + 1, WINDOW):
            for record in await self._window(channel, window):
                found[(record["Begin"], record["End"])] = record.get("RecordType", 0)
        return sorted((b, e, t) for (b, e), t in found.items() if e >= start and b <= end)

    async def _window(self, channel: int, window: int) -> list[dict[str, Any]]:
        key = (channel, window)
        async with self._locks[key]:
            now = time.time()
            hit = self._windows.get(key)
            if hit and (hit[0] > window + WINDOW + CLOSED_AFTER or now - hit[0] < OPEN_TTL):
                self._windows.move_to_end(key)
                return hit[1]
            records = (await self._client.records(channel, window, window + WINDOW)).get("RecordInfos") or []
            self._windows[key] = (now, records)
            while len(self._windows) > WINDOWS_KEPT:
                self._windows.popitem(last=False)
            return records


def clip_command(binary: str, rtsp_url: str, duration: int, output: str, h264: bool = False,
                 copy_tag: list[str] | None = None) -> list[str]:
    """ffmpeg: the first `duration` seconds of a replay into a complete MP4 (`faststart`: the player can seek)."""
    return [
        binary, "-nostdin", "-y", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-timeout", str(SOCKET_TIMEOUT_US), "-i", rtsp_url,
        "-t", str(duration), "-map", "0:v:0", "-map", "0:a:0?", *video_args(h264, copy_tag), "-c:a", "aac" if h264 else "copy",
        "-f", "mp4", "-movflags", "+faststart", output,
    ]


def _touch_if_exists(path: Path) -> bool:
    if path.exists():
        os.utime(path, None)
        return True
    return False


class ClipService:
    """Everything of one NVR that the card needs: its recording list, and clips (made one by one, kept a while)."""

    def __init__(self, hass: HomeAssistant, coordinator: UniviewCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.recordings = Recordings(coordinator.client)
        self._dir = Path(tempfile.gettempdir()) / DOMAIN / coordinator.config_entry.entry_id
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._sessions = asyncio.Semaphore(MAX_SESSIONS)
        self._proxy: RtspProxy | None = None

    async def async_stop(self) -> None:
        if self._proxy:
            await self._proxy.stop()
            self._proxy = None

    async def async_clip(self, channel: int, start: int, end: int, final: bool) -> Path:
        """The recording from `start` to `end` as an MP4 file. A clip that is complete (`final`) is made once."""
        h264 = bool(self.coordinator.config_entry.options.get(CONF_TRANSCODE))
        name = f"{channel}_{start}_{end}{'_h264' if h264 else ''}.mp4"
        path = self._dir / name
        async with self._locks[name]:
            if final and await self.hass.async_add_executor_job(_touch_if_exists, path):
                return path
            await self.hass.async_add_executor_job(self._prune)
            async with self._sessions:
                await self._make(channel, start, end, h264, path)
        return path

    async def _make(self, channel: int, start: int, end: int, h264: bool, path: Path) -> None:
        entry = self.coordinator.config_entry
        rtsp = await self.coordinator.client.record_url(channel, start, end + REPLAY_EXTRA)
        if self._proxy is None:
            self._proxy = RtspProxy(self.coordinator.client.host, RTSP_PORT, SPEED_HEADERS)
        port = await self._proxy.start()
        # ffmpeg talks to the local forwarder (which adds the speed header); the login is the NVR's
        url = with_login(f"rtsp://127.0.0.1:{port}{urlsplit(rtsp).path}", entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
        part = path.with_suffix(".part")
        binary = get_ffmpeg_manager(self.hass).binary
        # Safari and iOS play HEVC only when the file says hvc1; a camera that records H.264 refuses that tag
        for tag in ([] if h264 else [["-tag:v", "hvc1"]]) + [[]]:
            await self._run(clip_command(binary, url, end - start, str(part), h264, tag), end - start, entry.data[CONF_PASSWORD])
            if await self.hass.async_add_executor_job(lambda: part.exists() and part.stat().st_size > 4096):
                await self.hass.async_add_executor_job(os.replace, part, path)
                return
            await self.hass.async_add_executor_job(part.unlink, True)
        raise ClipNotAvailable("No recording at this time")

    async def _run(self, command: list[str], duration: int, password: str) -> None:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), duration + 30)
        except asyncio.TimeoutError:
            _LOGGER.warning("ffmpeg did not finish a %s s clip in time", duration)
            stderr = b""
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode and stderr:  # ffmpeg repeats the address it was given, and with it the login
            _LOGGER.debug("ffmpeg: %s", stderr.decode(errors="replace").replace(password, "***")[-300:])

    def _prune(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        files = sorted(self._dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        for index, file in enumerate(files):
            if index >= CACHE_MAX_FILES or now - file.stat().st_mtime > CACHE_MAX_AGE:
                file.unlink(missing_ok=True)
        for part in self._dir.glob("*.part"):
            if now - part.stat().st_mtime > 600:
                part.unlink(missing_ok=True)


def _coordinator(hass: HomeAssistant, entry_id: str, channel: int) -> UniviewCoordinator | None:
    """The NVR of a config entry, if it is loaded and has a camera on that channel (not one of its empty slots)."""
    from .coordinator import configured_channels  # (the coordinator imports this module)

    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        return None
    coordinator = entry.runtime_data
    return coordinator if channel in {ch.id for ch in configured_channels(coordinator.data)} else None


@websocket_api.websocket_command({
    vol.Required("type"): WS_TYPE,
    vol.Required("entry_id"): str,
    vol.Required("camera_id"): vol.Coerce(int),
    vol.Required("start"): vol.Coerce(float),
    vol.Required("end"): vol.Coerce(float),
})
@websocket_api.async_response
async def ws_timeline(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    coordinator = _coordinator(hass, msg["entry_id"], msg["camera_id"])
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "Camera or config entry not found")
        return
    now = time.time()
    end = min(msg["end"], now)
    start = max(msg["start"], end - MAX_RANGE)
    try:
        records = await coordinator.clips.recordings.between(msg["camera_id"], start, end)
    except LapiError as err:
        connection.send_error(msg["id"], "unavailable", str(err))
        return
    connection.send_result(msg["id"], {
        "start": start, "end": end, "now": now,
        "recordings": recording_ranges(records), "events": events_of(records), "pre_roll": PRE_ROLL})


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_timeline)


class PlayView(HomeAssistantView):
    """A piece of recording from any moment, for the card. Needs a login or a signed path (the card signs it)."""

    url = PLAY_URL  # the braces are aiohttp's, and the card's (it fills in the same four)
    name = f"api:{DOMAIN}:play"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, camera_id: str, start: str, duration: str) -> web.StreamResponse:
        try:
            channel, begin, length = int(camera_id), int(start), max(MIN_CHUNK, min(MAX_CHUNK, int(duration)))
        except ValueError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        coordinator = _coordinator(self.hass, entry_id, channel)
        if coordinator is None:
            return web.Response(status=HTTPStatus.NOT_FOUND, text="Camera not found")
        now = time.time()
        end = int(min(begin + length, now - 2))
        if end <= begin + 1:
            return web.Response(status=HTTPStatus.CONFLICT, text="This part has not been recorded yet")
        final = begin + length < now - 10  # a piece that is over is made once; one at the live edge is made again
        try:
            path = await coordinator.clips.async_clip(channel, begin, end, final)
        except ClipNotAvailable as err:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE, text=str(err))
        except LapiError as err:
            _LOGGER.warning("%s: no replay address for channel %s: %s", coordinator.config_entry.title, channel, err)
            return web.Response(status=HTTPStatus.BAD_GATEWAY, text="The NVR did not answer")
        return web.FileResponse(path, headers={
            "Content-Type": "video/mp4", "Cache-Control": "private, max-age=300" if final else "no-store"})
