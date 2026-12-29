from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.uniview.const import DOMAIN
from tests.conftest import API
from tests.fake_lapi import FakeLapi
from tests.test_integration import setup


def user_input(nvr, **kw):
    return {CONF_HOST: "127.0.0.1", CONF_PORT: nvr.port, CONF_USERNAME: "admin", CONF_PASSWORD: "secret", **kw}


async def test_flow_creates_an_entry_by_serial_number(hass, nvr):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(nvr))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "NVR302-08S (127.0.0.1)"
    assert result["result"].unique_id == "210235T0000000000000"


async def test_flow_wrong_password(hass, nvr):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(nvr, **{CONF_PASSWORD: "nope"}))
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "invalid_auth"}


async def test_flow_unreachable(hass, nvr):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(nvr, **{CONF_PORT: 9}))
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "cannot_connect"}


async def test_flow_the_same_device_twice(hass, nvr, nvr_entry):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(nvr))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reauth_updates_the_password(hass, nvr, nvr_entry):
    nvr.password = "changed"
    assert not await hass.config_entries.async_setup(nvr_entry.entry_id)
    result = await nvr_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "changed"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert nvr_entry.data[CONF_PASSWORD] == "changed"


async def test_request_action_returns_the_data(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    response = await hass.services.async_call(
        DOMAIN, "request", {"method": "get", "path": f"{API}/System/DeviceInfo"}, blocking=True, return_response=True)
    assert response["data"]["FirmwareVersion"] == "B3226P72"


async def test_request_action_can_write(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    body = {"Num": 1, "NTPServerInfos": [{"Enabled": 1, "AddressType": 0, "IPAddress": "192.168.11.1", "Port": 123,
                                         "SynchronizeInterval": 3600}]}
    await hass.services.async_call(DOMAIN, "request", {"method": "PUT", "path": f"{API}/System/Time/NTP", "data": body},
                                   blocking=True, return_response=True)
    assert nvr.store[f"{API}/System/Time/NTP"] == body


async def test_request_action_only_speaks_lapi(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    with pytest.raises(ServiceValidationError, match="/LAPI/"):
        await hass.services.async_call(DOMAIN, "request", {"method": "GET", "path": "/cgi-bin/anything"},
                                       blocking=True, return_response=True)


async def test_call_action_by_name(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    response = await hass.services.async_call(
        DOMAIN, "call", {"name": "get_channels_storage_schedule_record", "channel": 8}, blocking=True, return_response=True)
    assert response["data"]["RecordRule"]["PostRecordTime"] == 60


async def test_a_device_error_is_reported(hass, nvr, nvr_entry):
    await setup(hass, nvr_entry)
    with pytest.raises(ServiceValidationError, match="Not Supported"):
        await hass.services.async_call(DOMAIN, "request", {"method": "GET", "path": f"{API}/Nothing/Here"},
                                       blocking=True, return_response=True)


async def test_request_action_to_another_device_with_the_same_login(hass, nvr, nvr_entry):
    from pytest_socket import socket_allow_hosts

    socket_allow_hosts(["127.0.0.1", "127.0.0.2"], allow_unix_socket=True)
    camera = FakeLapi()
    camera.store[f"{API}/Channels/0/Image/Illumination"] = {"Value": 38}
    await camera.start("127.0.0.2")  # another address of the loopback: the camera behind the NVR
    try:
        # the camera answers on its own port here; on a real network it is the same port 80
        await setup(hass, nvr_entry)
        hass.config_entries.async_update_entry(nvr_entry, data={**nvr_entry.data, CONF_PORT: camera.port})
        response = await hass.services.async_call(
            DOMAIN, "request", {"method": "GET", "path": f"{API}/Channels/0/Image/Illumination", "host": "127.0.0.2"},
            blocking=True, return_response=True)
        assert response["data"] == {"Value": 38}
    finally:
        await camera.stop()
