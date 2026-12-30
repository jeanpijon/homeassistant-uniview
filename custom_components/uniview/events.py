"""Alarms pushed by the NVR: the subscription, the receiving end, and what a push means.

The device does not stream events: it opens a TCP connection to the subscriber for each one and POSTs
`/LAPI/V1.0/System/Event/Notification/Alarm`. So Home Assistant subscribes with its own address and port, renews
the subscription before it ends (it lasts at most an hour) and takes it up again after the NVR restarts.

    {"Reference": "<ip>:<port>/Subscription/Subscribers/1",
     "AlarmInfo": {"AlarmType": "MotionAlarmOn", "AlarmSrcType": 8, "AlarmSrcID": 5, "TimeStamp": 1798588591}}

AlarmSrcType 8 is a media channel (AlarmSrcID is its number), 0-7 are disks, 9 an alarm input, 10 the system.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from aiohttp import web

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.components.network import async_get_source_ip
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .lapi import LapiError

if TYPE_CHECKING:
    from .coordinator import UniviewCoordinator

_LOGGER = logging.getLogger(__name__)

ALARM_URL = "/LAPI/V1.0/System/Event/Notification/Alarm"
BUS_EVENT = "uniview_alarm"
SIGNAL = "uniview_alarm_{entry_id}"
SUBSCRIPTION_SECONDS = 3600  # the longest the device allows
RENEW_EVERY = timedelta(minutes=20)
SOURCE_CHANNEL = 8

_STATE = re.compile(r"^(?P<name>[A-Za-z]+?)(?:Alarm)?(?P<state>On|Off)$")


@dataclass(frozen=True)
class Alarm:
    type: str  # as the device says it: MotionAlarmOn
    kind: str  # what it is about: motion, video_loss
    on: bool | None  # True / False for an alarm that starts / ends; None for a one-off event
    source_type: int | None
    source_id: int | None
    timestamp: int | None

    @property
    def channel(self) -> int | None:
        return self.source_id if self.source_type == SOURCE_CHANNEL else None


def parse_alarm(payload: Any) -> Alarm | None:
    info = payload.get("AlarmInfo") if isinstance(payload, dict) else None
    if not isinstance(info, dict) or not isinstance(info.get("AlarmType"), str):
        return None
    alarm_type = info["AlarmType"]
    match = _STATE.match(alarm_type)
    if match:
        kind = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", match["name"]).lower()
        on: bool | None = match["state"] == "On"
    else:
        kind, on = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", alarm_type).lower(), None
    return Alarm(alarm_type, kind, on, info.get("AlarmSrcType"), info.get("AlarmSrcID"), info.get("TimeStamp"))


class AlarmSubscription:
    """The subscription of one device: made when set up, renewed, taken up again when the device forgot it."""

    def __init__(self, hass: HomeAssistant, coordinator: "UniviewCoordinator") -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.reference: str | None = None
        self._id: int | None = None
        self._unsub = None

    @property
    def active(self) -> bool:
        return self._id is not None

    async def async_start(self) -> None:
        await self._subscribe()
        self._unsub = async_track_time_interval(self.hass, self._renew, RENEW_EVERY)

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._id is not None:
            try:
                await self.coordinator.client.unsubscribe(self._id)
            except LapiError as err:
                _LOGGER.debug("Could not remove the alarm subscription: %s", err)
            self._id = self.reference = None

    async def _subscribe(self) -> None:
        client = self.coordinator.client
        try:
            address = await async_get_source_ip(self.hass, target_ip=client.host)
            reply = await client.subscribe(address, self.hass.http.server_port, SUBSCRIPTION_SECONDS)
        except (LapiError, OSError) as err:
            _LOGGER.warning("%s: alarms are not pushed, the subscription failed (%s); will try again",
                            self.coordinator.config_entry.title, err)
            self._id = self.reference = None
        else:
            self._id, self.reference = reply["ID"], reply.get("Reference")
            _LOGGER.debug("%s: subscribed to alarms as %s", self.coordinator.config_entry.title, self.reference)
        self.coordinator.async_update_listeners()

    async def _renew(self, _now: Any = None) -> None:
        if self._id is not None:
            try:
                await self.coordinator.client.renew_subscription(self._id, SUBSCRIPTION_SECONDS)
                return
            except LapiError:
                _LOGGER.debug("The alarm subscription could not be renewed (the NVR restarted?): subscribing again")
        await self._subscribe()


class AlarmView(HomeAssistantView):
    """Where the devices push to. It has no login (the devices cannot): it takes a push only from a device
    that is set up here and quotes the reference its subscription was given."""

    url = ALARM_URL
    name = "api:uniview:alarm"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app[KEY_HASS]
        try:
            payload = await request.json()
        except ValueError:
            return web.Response(status=400)
        coordinator = self._device(hass, request.remote, payload.get("Reference") if isinstance(payload, dict) else None)
        if coordinator is None:
            return web.Response(status=403)
        if (alarm := parse_alarm(payload)) is not None:
            _handle(hass, coordinator, alarm)
        return web.json_response({"Response": {"ResponseURL": ALARM_URL, "ResponseCode": 0, "ResponseString": "Succeed",
                                               "StatusCode": 0, "Data": None}})

    @staticmethod
    def _device(hass: HomeAssistant, remote: str | None, reference: str | None) -> "UniviewCoordinator | None":
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator and entry.data["host"] == remote and coordinator.alarms.reference == reference:
                return coordinator
        return None


@callback
def _handle(hass: HomeAssistant, coordinator: "UniviewCoordinator", alarm: Alarm) -> None:
    entry = coordinator.config_entry
    hass.bus.async_fire(BUS_EVENT, {
        "config_entry_id": entry.entry_id, "device": entry.title, "type": alarm.type, "kind": alarm.kind, "on": alarm.on,
        "channel": alarm.channel, "source_type": alarm.source_type, "source_id": alarm.source_id, "timestamp": alarm.timestamp})
    async_dispatcher_send(hass, SIGNAL.format(entry_id=entry.entry_id), alarm)
