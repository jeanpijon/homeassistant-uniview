"""The NVR's recordings in Home Assistant's Media panel: NVR > camera > month > day > recording."""
from __future__ import annotations

import calendar
import datetime as dt
from datetime import timedelta

from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import BrowseMediaSource, MediaSource, MediaSourceItem, PlayMedia, Unresolvable
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import CONF_TRANSCODE, DOMAIN
from .coordinator import UniviewCoordinator, configured_channels
from .lapi import LapiError
from .replay import URL, URL_H264

MONTHS_BACK = 12
# bits of a recording's RecordType (LAPI document): which kind of event started it
RECORD_TYPES = {0: "manual", 2: "motion", 3: "alarm input", 4: "video loss", 5: "audio", 7: "scheduled",
                8: "face", 9: "line crossing", 10: "intrusion"}
CALENDAR_LABEL = {1: "events", 2: "continuous"}


def record_type_label(value: int) -> str:
    bits = [name for bit, name in RECORD_TYPES.items() if bit and value & (1 << bit)]
    return ", ".join(bits) or RECORD_TYPES[0]


async def async_get_media_source(hass: HomeAssistant) -> "UniviewMediaSource":
    return UniviewMediaSource(hass)


def _dir(identifier: str | None, title: str, children: list[BrowseMediaSource] | None = None,
         child_class: MediaClass = MediaClass.DIRECTORY) -> BrowseMediaSource:
    return BrowseMediaSource(
        domain=DOMAIN, identifier=identifier, media_class=MediaClass.DIRECTORY, media_content_type="",
        title=title, can_play=False, can_expand=True, children=children, children_media_class=child_class)


class UniviewMediaSource(MediaSource):
    name = "Uniview recordings"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _coordinator(self, entry_id: str) -> UniviewCoordinator:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        coordinator = getattr(entry, "runtime_data", None) if entry and entry.domain == DOMAIN else None
        if coordinator is None:
            raise Unresolvable(f"{entry_id} is not a loaded Uniview device")
        return coordinator

    # -- playing -----------------------------------------------------------------------------------------

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        try:
            entry_id, channel, month, day, span = item.identifier.split("/")
            begin, end = (int(x) for x in span.split("-"))
            int(channel)
        except ValueError:
            raise Unresolvable(f"{item.identifier} is not a recording") from None
        self._coordinator(entry_id)
        # entry option: replay as H.264 for browsers that cannot decode the cameras' H.265
        template = URL_H264 if self._coordinator(entry_id).config_entry.options.get(CONF_TRANSCODE) else URL
        path = template.format(entry_id=entry_id, channel=channel, begin=begin, end=end)
        return PlayMedia(async_sign_path(self.hass, path, timedelta(hours=2)), "video/mp4")

    # -- browsing ----------------------------------------------------------------------------------------

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        parts = [p for p in (item.identifier or "").split("/") if p]
        if not parts:
            return await self._browse_root()
        coordinator = self._coordinator(parts[0])
        try:
            if len(parts) == 1:
                return self._browse_cameras(parts[0], coordinator)
            channel = int(parts[1])
            if len(parts) == 2:
                return self._browse_months(parts[0], channel, coordinator)
            if len(parts) == 3:
                return await self._browse_days(parts[0], channel, parts[2], coordinator)
            if len(parts) == 4:  # entry / camera / month / day
                return await self._browse_recordings(parts[0], channel, parts[3], coordinator)
        except (LapiError, ValueError) as err:
            raise Unresolvable(f"{coordinator.config_entry.title}: {err}") from err
        raise Unresolvable(f"{item.identifier} is not a folder")

    async def _browse_root(self) -> BrowseMediaSource:
        entries = [e for e in self.hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
        return _dir(None, self.name, [_dir(e.entry_id, e.title) for e in entries])

    def _browse_cameras(self, entry_id: str, coordinator: UniviewCoordinator) -> BrowseMediaSource:
        children = [_dir(f"{entry_id}/{ch.id}", ch.info.get("Name") or f"Channel {ch.id}")
                    for ch in configured_channels(coordinator.data)]
        return _dir(entry_id, coordinator.config_entry.title, children)

    def _channel_title(self, coordinator: UniviewCoordinator, channel: int) -> str:
        ch = coordinator.data.channels.get(channel)
        return (ch.info.get("Name") if ch else None) or f"Channel {channel}"

    def _browse_months(self, entry_id: str, channel: int, coordinator: UniviewCoordinator) -> BrowseMediaSource:
        today = dt_util.now().date().replace(day=1)
        months = []
        for back in range(MONTHS_BACK):
            year, month = today.year, today.month - back
            while month < 1:
                year, month = year - 1, month + 12
            months.append(_dir(f"{entry_id}/{channel}/{year}-{month:02d}", f"{year}-{month:02d}"))
        return _dir(f"{entry_id}/{channel}", self._channel_title(coordinator, channel), months)

    async def _browse_days(self, entry_id: str, channel: int, month: str, coordinator: UniviewCoordinator) -> BrowseMediaSource:
        year, mon = (int(x) for x in month.split("-"))
        statuses = await coordinator.client.calendar(channel, year, mon)
        days = [
            _dir(f"{entry_id}/{channel}/{month}/{year}-{mon:02d}-{day:02d}",
                 f"{year}-{mon:02d}-{day:02d} ({calendar.day_abbr[dt.date(year, mon, day).weekday()]}, {CALENDAR_LABEL.get(status, status)})")
            for day, status in reversed(list(enumerate(statuses, 1))) if status
        ]
        return _dir(f"{entry_id}/{channel}/{month}", f"{self._channel_title(coordinator, channel)} {month}", days)

    async def _browse_recordings(self, entry_id: str, channel: int, day: str, coordinator: UniviewCoordinator) -> BrowseMediaSource:
        start = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt_util.get_default_time_zone())
        stop = start + timedelta(days=1)  # a day is 23 or 25 hours long when the clocks change
        records = (await coordinator.client.records(channel, int(start.timestamp()), int(stop.timestamp()))).get("RecordInfos", [])
        children = []
        for record in sorted(records, key=lambda r: r["Begin"]):
            begin, end = record["Begin"], record["End"]
            first = dt.datetime.fromtimestamp(begin, start.tzinfo)
            last = dt.datetime.fromtimestamp(end, start.tzinfo)
            children.append(BrowseMediaSource(
                domain=DOMAIN, identifier=f"{entry_id}/{channel}/{day[:7]}/{day}/{begin}-{end}", media_class=MediaClass.VIDEO,
                media_content_type=MediaType.VIDEO, can_play=True, can_expand=False,
                title=f"{first:%H:%M:%S}-{last:%H:%M:%S} ({record_type_label(record.get('RecordType', 0))})"))
        month = day[:7]
        return _dir(f"{entry_id}/{channel}/{month}/{day}", f"{self._channel_title(coordinator, channel)} {day}", children,
                    MediaClass.VIDEO)
