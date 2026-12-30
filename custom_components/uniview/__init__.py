"""Uniview NVR and cameras, over the devices' local LAPI."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.httpx_client import create_async_httpx_client
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import CARD_FILE, DOMAIN, FRONTEND_URL, PLATFORMS
from .coordinator import UniviewCoordinator, configured_channels
from .endpoints import ENDPOINTS
from .entity import register_devices
from .events import AlarmView
from .replay import ReplayView
from .timeline import PlayView, async_register_websocket
from .lapi import LapiAuthError, LapiClient, LapiError

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type UniviewConfigEntry = ConfigEntry[UniviewCoordinator]

SERVICE_REQUEST = "request"
SERVICE_CALL = "call"
_COMMON = {
    vol.Optional("config_entry_id"): cv.string,
    vol.Optional("host"): cv.string,
    vol.Optional("data"): vol.Any(dict, list),
}
REQUEST_SCHEMA = vol.Schema({
    **_COMMON,
    vol.Required("method"): vol.All(vol.Upper, vol.In(["GET", "PUT", "POST", "DELETE"])),
    vol.Required("path"): cv.string,
    vol.Optional("query"): dict,
})
CALL_SCHEMA = vol.Schema({
    **_COMMON,
    vol.Required("name"): vol.In(sorted(ENDPOINTS)),
    vol.Optional("channel", default=1): vol.Coerce(int),
    vol.Optional("stream", default=0): vol.Coerce(int),
    vol.Optional("id", default=1): vol.Coerce(int),
    vol.Optional("query"): dict,
})


def make_client(hass: HomeAssistant, host: str, port: int, username: str, password: str) -> LapiClient:
    """A client on Home Assistant's own HTTP client (closed when Home Assistant stops)."""
    return LapiClient(host, username, password, port, client=create_async_httpx_client(hass, verify_ssl=False, timeout=10),
                      retries_599=0)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def _client_for(call: ServiceCall) -> tuple[LapiClient, bool]:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
        wanted = call.data.get("config_entry_id")
        if wanted:
            entries = [e for e in entries if e.entry_id == wanted]
        if len(entries) != 1:
            raise ServiceValidationError("Name the device with config_entry_id: "
                                         + (", ".join(f"{e.title} = {e.entry_id}" for e in entries) or "none is set up"))
        entry = entries[0]
        host = call.data.get("host")
        if host and host != entry.data[CONF_HOST]:
            # another device of the same installation (a camera behind the NVR), same login
            return make_client(hass, host, entry.data[CONF_PORT], entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]), True
        return entry.runtime_data.client, False

    async def _run(call: ServiceCall, method: str, path: str, query: dict | None) -> dict[str, Any]:
        client, temporary = await _client_for(call)
        try:
            return {"data": await client.request(method, path, call.data.get("data"), query)}
        except LapiError as err:
            raise ServiceValidationError(f"{client.host}: {err}") from err
        finally:
            if temporary:
                await client.close()

    async def request(call: ServiceCall) -> dict[str, Any]:
        path = call.data["path"]
        if not path.startswith("/LAPI/"):
            raise ServiceValidationError("path must start with /LAPI/")
        return await _run(call, call.data["method"], path, call.data.get("query"))

    async def named(call: ServiceCall) -> dict[str, Any]:
        endpoint = ENDPOINTS[call.data["name"]]
        path = endpoint.path.format(ch=call.data["channel"], stream=call.data["stream"], id=call.data["id"])
        return await _run(call, endpoint.method, path, call.data.get("query"))

    hass.http.register_view(ReplayView(hass))
    hass.http.register_view(PlayView(hass))
    hass.http.register_view(AlarmView())
    async_register_websocket(hass)
    # the timeline card (a copy of jeanpijon/ha-surveillance-station's, see tools/sync_card.sh), loaded on every page
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_URL, str(Path(__file__).parent / "frontend"), cache_headers=False)])
    add_extra_js_url(hass, f"{FRONTEND_URL}/{CARD_FILE}?v={(await async_get_integration(hass, DOMAIN)).version}")
    hass.services.async_register(DOMAIN, SERVICE_REQUEST, request, schema=REQUEST_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_CALL, named, schema=CALL_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: UniviewConfigEntry) -> bool:
    client = make_client(hass, entry.data[CONF_HOST], entry.data[CONF_PORT], entry.data[CONF_USERNAME],
                         entry.data[CONF_PASSWORD])
    coordinator = UniviewCoordinator(hass, entry, client)
    try:
        await coordinator.async_load_saved_plans()
        await coordinator.async_config_entry_first_refresh()
    except (ConfigEntryAuthFailed, ConfigEntryNotReady):
        await client.close()
        raise
    entry.runtime_data = coordinator
    register_devices(hass, entry, coordinator)

    known = {c.id for c in configured_channels(coordinator.data)}

    @callback
    def _channels_changed() -> None:
        # a camera was added to or removed from the NVR: entities are made per camera, so start over
        if {c.id for c in configured_channels(coordinator.data)} != known:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(coordinator.async_add_listener(_channels_changed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.alarms.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: UniviewConfigEntry) -> bool:
    await entry.runtime_data.alarms.async_stop()
    await entry.runtime_data.clips.async_stop()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.client.close()
    return unload_ok
