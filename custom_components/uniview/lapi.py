"""Async client for Uniview's LightAPI (LAPI), the local REST/JSON interface of UNV cameras and NVRs.

No Home Assistant imports: the same client runs in the integration and in tools/unvctl.

Facts learned from a real NVR302-08S (firmware B3226P72) and its IPC324/IPC2124 cameras:
 * HTTP Digest authentication, port 80, paths below /LAPI/V1.0.
 * Every answer is `{"Response": {"ResponseCode", "ResponseString", "StatusCode", "Data"}}`; code 0 is success,
   4 is "Not Supported". `Data` is a JSON object, or null.
 * HTTP 599 is how the device says "rejected": an interface it does not have (an NVR does not pass `Image/LampCtrl`
   on to its cameras), a value it does not accept (an NTP interval of 60 s) or, we assume, overload. It is
   retried once, then raised as LapiRejected. Requests are sent one at a time, a little apart, to be gentle.
 * An NVR addresses its cameras as channels 1.., a camera itself is channel 0.
 * Times in the recording interfaces are UTC epoch seconds.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from .endpoints import ENDPOINTS

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 80
API = "/LAPI/V1.0"

# ArmingType of a time section: when does the plan apply?
ARM_SCHEDULE = 0  # always inside the section (a "continuous" recording, a plain "armed")
ARM_MOTION = 1  # only while a motion alarm is active (an "event" recording)
ARM_ALARM = 2
ARM_MOTION_AND_ALARM = 3
ARM_MOTION_OR_ALARM = 4

# Day ids of a week plan: 1 Monday .. 7 Sunday, 8 holiday (an NVR has all eight, a camera seven).
PLAN_DAYS = range(1, 9)

CODE_NOT_SUPPORTED = 4


class LapiError(Exception):
    """The device answered, with an error code in the envelope."""

    def __init__(self, message: str, code: int | None = None, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


class LapiNotSupported(LapiError):
    """The device does not have this interface (ResponseCode 4)."""


class LapiAuthError(LapiError):
    """The user name or password was refused."""


class LapiConnectionError(LapiError):
    """The device did not answer."""


class LapiRejected(LapiError):
    """The device answered HTTP 599: unsupported interface or an invalid request."""


def full_week_plan(arming_type: int = ARM_SCHEDULE, days: range = PLAN_DAYS) -> dict[str, Any]:
    """A plan that applies the whole day, every day."""
    return {
        "Num": len(days),
        "Days": [
            {"ID": d, "Num": 1, "TimeSectionInfos": [{"Begin": "00:00:00", "End": "24:00:00", "ArmingType": arming_type}]}
            for d in days
        ],
    }


def empty_week_plan(days: range = PLAN_DAYS) -> dict[str, Any]:
    """A plan that never applies."""
    return {"Num": len(days), "Days": [{"ID": d, "Num": 0} for d in days]}


def week_plan_kind(plan: dict[str, Any] | None) -> str:
    """'off' (never), 'continuous', 'event' (motion) or 'custom' (anything else) for a week plan."""
    if not plan or not plan.get("Days"):
        return "off"
    kinds: set[str] = set()
    for day in plan["Days"]:
        sections = day.get("TimeSectionInfos") or []
        if not day.get("Num") or not sections:
            kinds.add("off")
        elif (len(sections) == 1 and sections[0].get("Begin") == "00:00:00" and sections[0].get("End") == "24:00:00"
              and sections[0].get("ArmingType") in (ARM_SCHEDULE, ARM_MOTION)):
            kinds.add("continuous" if sections[0].get("ArmingType") == ARM_SCHEDULE else "event")
        else:
            kinds.add("custom")
    return kinds.pop() if len(kinds) == 1 else "custom"


class LapiClient:
    """One device (an NVR or a camera). All requests of a client go through one lock."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = DEFAULT_PORT,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        min_interval: float = 0.15,
        retries: int = 3,
        retries_599: int = 1,
        backoff: float = 0.5,
    ) -> None:
        self.host = host
        self.port = port
        self._base = f"http://{host}:{port}" if port != 80 else f"http://{host}"
        self._auth = httpx.DigestAuth(username, password)
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._timeout = timeout
        self._min_interval = min_interval
        self._retries = retries
        self._retries_599 = retries_599
        self._backoff = backoff
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def close(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def __aenter__(self) -> "LapiClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # -- transport ---------------------------------------------------------------------------------------

    async def request(self, method: str, path: str, data: Any = None, query: dict[str, Any] | None = None) -> Any:
        """Send one request and return the `Data` of the answer (None when it is null).

        `path` is below the host (`/LAPI/V1.0/System/DeviceInfo`); `query` is appended to it.
        """
        method = method.upper()
        if query:
            path = f"{path}?{urlencode({k: v for k, v in query.items() if v is not None})}"
        body = None if data is None else json.dumps(data)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        last_error: Exception | None = None
        rejected = 0
        async with self._lock:
            for attempt in range(self._retries + 1):
                wait = self._last + self._min_interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    response = await self._client.request(
                        method, self._base + path, content=body, headers=headers, auth=self._auth, timeout=self._timeout
                    )
                except httpx.TransportError as err:
                    # A POST that may have reached the device is not repeated.
                    last_error = err
                    if method == "POST" or attempt == self._retries:
                        break
                    self._last = time.monotonic()
                    await asyncio.sleep(self._backoff * 2**attempt)
                    continue
                self._last = time.monotonic()
                if response.status_code == 599:
                    rejected += 1
                    last_error = LapiRejected(f"{self.host} rejected {method} {path} (HTTP 599)", path=path)
                    if rejected <= self._retries_599:
                        await asyncio.sleep(self._backoff * 2**rejected)
                        continue
                    break
                if response.status_code == 401:
                    raise LapiAuthError(f"{self.host} refused the user name or password", path=path)
                if response.status_code >= 400:
                    raise LapiError(f"{self.host} answered HTTP {response.status_code} to {method} {path}", path=path)
                if response.headers.get("content-type", "").startswith("image/"):
                    return response.content  # a snapshot comes as the picture itself
                return self._unwrap(response, path)
        if isinstance(last_error, LapiError):
            raise last_error
        raise LapiConnectionError(f"{self.host} did not answer {method} {path}: {last_error!r}", path=path) from last_error

    @staticmethod
    def _unwrap(response: httpx.Response, path: str) -> Any:
        try:
            envelope = response.json()["Response"]
        except (ValueError, KeyError, TypeError) as err:
            raise LapiError(f"not a LAPI answer to {path}: {response.text[:120]!r}", path=path) from err
        code = envelope.get("ResponseCode")
        if code != 0:
            text = f"{path}: {envelope.get('ResponseString')} (code {code}, sub code {envelope.get('SubResponseCode')})"
            raise (LapiNotSupported if code == CODE_NOT_SUPPORTED else LapiError)(text, code, path)
        data = envelope.get("Data")
        return None if data in (None, "null") else data

    async def get(self, path: str, **query: Any) -> Any:
        return await self.request("GET", path, query=query or None)

    async def put(self, path: str, data: Any) -> Any:
        return await self.request("PUT", path, data)

    async def post(self, path: str, data: Any = None) -> Any:
        return await self.request("POST", path, data)

    async def delete(self, path: str) -> Any:
        return await self.request("DELETE", path)

    async def call(self, name: str, data: Any = None, query: dict[str, Any] | None = None, **path_args: Any) -> Any:
        """Call any interface of the LAPI document by its name in `endpoints.ENDPOINTS`.

        `await c.call("get_channels_alarm_motion_detection_week_plan", ch=1)`; the `{ch}`, `{stream}` and
        `{id}` of the path come from the keyword arguments.
        """
        try:
            endpoint = ENDPOINTS[name]
        except KeyError:
            raise LapiError(f"no interface called {name!r} (see endpoints.ENDPOINTS)") from None
        return await self.request(endpoint.method, endpoint.path.format(**path_args), data, query)

    # -- system ------------------------------------------------------------------------------------------

    async def device_info(self) -> dict[str, Any]:
        return await self.get(f"{API}/System/DeviceInfo")

    async def time(self) -> dict[str, Any]:
        """{'TimeZone', 'DeviceTime' (UTC epoch seconds), 'DateFormat', 'HourFormat'}."""
        return await self.get(f"{API}/System/Time")

    async def set_time(self, device_time: int, time_zone: str | None = None) -> None:
        current = await self.time()
        current["DeviceTime"] = int(device_time)
        if time_zone:
            current["TimeZone"] = time_zone
        await self.put(f"{API}/System/Time", current)

    async def ntp(self) -> list[dict[str, Any]]:
        return (await self.get(f"{API}/System/Time/NTP") or {}).get("NTPServerInfos", [])

    async def set_ntp(self, address: str, enabled: bool = True, interval: int = 60, port: int = 123) -> None:
        """Point the device's clock at an NTP server; `interval` is in minutes.

        The device takes seconds, and an NVR only these: 5, 10, 15, 30 min, 1, 2, 3, 6, 12 h, 1 day, 1 week
        (a camera: 30..3600 s). Anything else is rejected with HTTP 599.
        """
        info: dict[str, Any] = {"Enabled": 1 if enabled else 0, "Port": port, "SynchronizeInterval": interval * 60}
        if address.replace(".", "").isdigit():
            info.update(AddressType=0, IPAddress=address)
        else:
            info.update(AddressType=2, DomainName=address)
        await self.put(f"{API}/System/Time/NTP", {"Num": 1, "NTPServerInfos": [info]})

    async def reboot(self) -> None:
        await self.put(f"{API}/System/Reboot", None)

    # -- recorder ----------------------------------------------------------------------------------------

    async def channels(self) -> list[dict[str, Any]]:
        """The NVR's channels: ID, Name, Status (1 online), Manufacturer, DeviceModel, AddressInfo."""
        return (await self.get(f"{API}/Channels/System/ChannelDetailInfos") or {}).get("DetailInfos", [])

    async def containers(self) -> dict[str, Any]:
        """Disks of the NVR: LocalHDDList of {ID, Status (3 normal), Property, TotalCapacity, RemainCapacity (MB)}."""
        return await self.get(f"{API}/Storage/Containers/DetailInfos") or {}

    async def record_schedule(self, channel: int) -> dict[str, Any]:
        return await self.get(f"{API}/Channels/{channel}/Storage/Schedule/Record")

    async def set_record_schedule(self, channel: int, schedule: dict[str, Any]) -> None:
        await self.put(f"{API}/Channels/{channel}/Storage/Schedule/Record", schedule)

    async def calendar(self, channel: int, year: int, month: int) -> list[int]:
        """Recording status of each day of the month: 0 none, 1 event recording, 2 normal recording."""
        data = await self.get(f"{API}/Channels/{channel}/Media/Video/Streams/Records/DailyDistribution",
                              Year=year, Month=month)
        return (data or {}).get("DailyStatuses") or []

    async def records(self, channel: int, begin: int, end: int, stream: int = 0, types: int | None = None) -> dict[str, Any]:
        """Recordings between two UTC epoch seconds."""
        return await self.get(f"{API}/Channels/{channel}/Media/Video/Streams/{stream}/Records",
                              Begin=int(begin), End=int(end), Types=types) or {}

    async def record_url(self, channel: int, begin: int, end: int, types: int | None = None) -> str:
        """The RTSP URL that replays the recording between two UTC epoch seconds."""
        data = await self.get(f"{API}/Channels/{channel}/Media/Video/Streams/RecordURL",
                              Begin=int(begin), End=int(end), Types=types)
        return data["URL"]

    async def live_url(self, channel: int, stream: int = 0) -> str:
        """The RTSP address of a camera's live stream (0 main, 1 sub), without the login."""
        data = await self.get(f"{API}/Channels/{channel}/Media/Video/Streams/{stream}/LiveStreamURL")
        return data["URL"]

    async def snapshot(self, channel: int, stream: int = 0) -> bytes:
        """A JPEG of what the camera sees now."""
        data = await self.get(f"{API}/Channels/{channel}/Media/Video/Streams/{stream}/Snapshot")
        if not isinstance(data, bytes):
            raise LapiError(f"{self.host} did not answer with a picture", path=f"Channels/{channel}/.../Snapshot")
        return data

    # -- detection ---------------------------------------------------------------------------------------

    async def week_plan(self, channel: int, kind: str) -> dict[str, Any]:
        """Arming plan of a detection; kind is one of DETECTION_PLANS."""
        return await self.get(f"{API}/Channels/{channel}/{DETECTION_PLANS[kind]}")

    async def set_week_plan(self, channel: int, kind: str, plan: dict[str, Any]) -> None:
        await self.put(f"{API}/Channels/{channel}/{DETECTION_PLANS[kind]}", plan)

    # -- events ------------------------------------------------------------------------------------------

    async def subscribe(self, address: str, port: int, duration: int = 3600) -> dict[str, Any]:
        """Ask the device to push alarms to address:port (it opens a TCP connection per event)."""
        return await self.post(f"{API}/System/Event/Subscription",
                               {"AddressType": 0, "IPAddress": address, "Port": port, "Duration": duration})

    async def renew_subscription(self, subscription_id: int, duration: int = 3600) -> dict[str, Any]:
        return await self.put(f"{API}/System/Event/Subscription/{subscription_id}", {"Duration": duration})

    async def unsubscribe(self, subscription_id: int) -> None:
        await self.delete(f"{API}/System/Event/Subscription/{subscription_id}")


# Detection plans: the part of the path below /Channels/<ch>/ that holds each one's week plan.
DETECTION_PLANS = {
    "motion": "Alarm/MotionDetection/WeekPlan",
    "tamper": "Alarm/TamperDetection/WeekPlan",
    "video_loss": "Alarm/VideoLoss/WeekPlan",
    "audio": "Alarm/AudioDetection/WeekPlan",
    "intrusion": "Smart/IntrusionDetection/WeekPlan",
    "cross_line": "Smart/CrossLineDetection/WeekPlan",
}
