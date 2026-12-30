"""Add an NVR (or a single camera) by its address and login."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME

from . import make_client
from .const import CONF_TRANSCODE, DOMAIN
from .lapi import DEFAULT_PORT, LapiAuthError, LapiError


_LOGGER = logging.getLogger(__name__)


class UniviewConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._reauth_entry = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "UniviewOptionsFlow":
        return UniviewOptionsFlow()

    async def _check(self, host: str, port: int, username: str, password: str) -> tuple[dict[str, Any] | None, str | None]:
        client = make_client(self.hass, host, port, username, password)
        try:
            return await client.device_info(), None
        except LapiAuthError:
            return None, "invalid_auth"
        except LapiError as err:
            # a device that refuses a login may do it by dropping the connection: this is then all we see
            _LOGGER.debug("%s: could not read the device info: %r", host, err)
            return None, "cannot_connect"
        finally:
            await client.close()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            info, error = await self._check(host, user_input[CONF_PORT], user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
            if info:
                await self.async_set_unique_id(info.get("SerialNumber") or host)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                return self.async_create_entry(
                    title=f"{info.get('DeviceName') or 'Uniview'} ({host})",
                    data={**user_input, CONF_HOST: host})
            errors["base"] = error or "cannot_connect"
        defaults = user_input or {}
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema({
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): int,
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "admin")): str,
            vol.Required(CONF_PASSWORD): str,
        }))

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._reauth_entry = self._get_reauth_entry()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._reauth_entry
        if user_input is not None:
            _, error = await self._check(entry.data[CONF_HOST], entry.data[CONF_PORT], entry.data[CONF_USERNAME],
                                         user_input[CONF_PASSWORD])
            if not error:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]})
            errors["base"] = error
        return self.async_show_form(step_id="reauth_confirm", errors=errors, description_placeholders={"name": entry.title},
                                    data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}))


class UniviewOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(step_id="init", data_schema=vol.Schema({
            vol.Required(CONF_TRANSCODE, default=self.config_entry.options.get(CONF_TRANSCODE, False)): bool}))
