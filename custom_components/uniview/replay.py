"""Replay a recording of the NVR as a stream a browser can play.

The NVR gives a recording as RTSP (`rtsp://nvr:554/c1/b<begin>/e<end>/replay/`). ffmpeg, the one Home Assistant
uses, copies it into a fragmented MP4 that is sent while it is made; nothing is stored. The NVR's login goes into the
RTSP address, so ffmpeg's messages (which repeat it) are thrown away.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote, urlsplit, urlunsplit

from aiohttp import web

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .lapi import LapiError

_LOGGER = logging.getLogger(__name__)

URL = "/api/uniview/replay/{entry_id}/{channel}/{begin}/{end}"
CHUNK = 64 * 1024


def ffmpeg_command(binary: str, rtsp_url: str) -> list[str]:
    return [
        binary, "-nostdin", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", rtsp_url,
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
        "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1",
    ]


def with_login(rtsp_url: str, username: str, password: str) -> str:
    parts = urlsplit(rtsp_url)
    host = parts.hostname or ""
    netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class ReplayView(HomeAssistantView):
    """Needs a signed path (media_source gives one) or a logged-in user."""

    url = URL
    name = "api:uniview:replay"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, channel: str, begin: str, end: str) -> web.StreamResponse:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        coordinator = getattr(entry, "runtime_data", None) if entry and entry.domain == DOMAIN else None
        if coordinator is None:
            return web.Response(status=404)
        try:
            ch, first, last = int(channel), int(begin), int(end)
        except ValueError:
            return web.Response(status=400)
        if not 0 < last - first <= 24 * 3600:
            return web.Response(status=400)
        try:
            rtsp = await coordinator.client.record_url(ch, first, last)
        except LapiError as err:
            _LOGGER.warning("%s did not give a replay address for channel %s: %s", entry.title, ch, err)
            return web.Response(status=502)
        command = ffmpeg_command(get_ffmpeg_manager(self.hass).binary,
                                 with_login(rtsp, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]))
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
        response = web.StreamResponse(headers={"Content-Type": "video/mp4", "Cache-Control": "no-store"})
        try:
            await response.prepare(request)
            assert process.stdout is not None
            while chunk := await process.stdout.read(CHUNK):
                await response.write(chunk)
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
        return response
