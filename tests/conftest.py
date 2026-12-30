from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def extra_js():
    """The frontend package is not in the test image (nothing here draws a page): its setup is faked and the address
    the card is loaded from is recorded."""
    with patch("homeassistant.components.frontend.async_setup", return_value=True), \
         patch("custom_components.uniview.add_extra_js_url") as js:
        yield js


@pytest.fixture(autouse=True)
def allow_loopback(socket_enabled):
    """The tests talk to a fake Uniview device on 127.0.0.1 (tests/fake_lapi.py)."""
    yield


import copy
import json
import time
from pathlib import Path

from tests.fake_lapi import FakeLapi, nvr_store

FIXTURES = Path(__file__).parent / "fixtures"
API = "/LAPI/V1.0"
CHANNELS = (1, 2, 3, 5, 8)  # the cameras of the real NVR; 4, 6 and 7 are empty slots
JPEG = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"


@pytest.fixture
async def nvr():
    """A fake NVR made of the answers captured from the real one, its device clock correct."""
    fixture = json.loads((FIXTURES / "nvr.json").read_text())
    fake = FakeLapi()
    store = nvr_store({k: v for k, v in fixture.items() if not k.startswith("_")})
    # the capture is of channel 1: the other cameras answer alike
    for path, value in list(store.items()):
        if f"{API}/Channels/1/" in path:
            for ch in CHANNELS[1:]:
                store[path.replace(f"/Channels/1/", f"/Channels/{ch}/")] = copy.deepcopy(value)
    store[f"{API}/Channels/5/Storage/Schedule/Record"]["WeekPlan"] = store[f"{API}/Channels/1/Storage/Schedule/Record"]["WeekPlan"]
    store[f"{API}/System/Time"] = lambda request, body: {"TimeZone": "GMT+01:00", "DeviceTime": int(time.time()), "DateFormat": 0, "HourFormat": 1}
    subscriptions = iter(range(1, 100))

    def subscribe(request, body):
        n = next(subscriptions)
        fake.store[f"{API}/System/Event/Subscription/{n}"] = lambda r, b: None  # renew (PUT) and cancel (DELETE) it
        return {"ID": n, "Reference": f"127.0.0.1:8123/Subscription/Subscribers/{n}", "CurrentTime": 1, "TerminationTime": 2}

    store[f"{API}/System/Event/Subscription"] = subscribe
    for ch in CHANNELS:
        for stream in (0, 1):
            store[f"{API}/Channels/{ch}/Media/Video/Streams/{stream}/LiveStreamURL"] = {
                "URL": f"rtsp://192.168.11.115:554/unicast/c{ch}/s{stream}/live"}
            store[f"{API}/Channels/{ch}/Media/Video/Streams/{stream}/Snapshot"] = JPEG
    fake.store.update(store)
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
def nvr_entry(hass, nvr):
    from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain="uniview", title="NVR302-08S (nvr)", unique_id="210235T0000000000000",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: nvr.port, CONF_USERNAME: "admin", CONF_PASSWORD: "secret"})
    entry.add_to_hass(hass)
    return entry
