from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_LOGINNAME,
    CONF_PASSWORD,
    CONF_REGION,
    CONF_PROTOCOL,
    DEFAULT_PROTOCOL,
    PROTOCOLS,
    PROTOCOL_SETRACKER2,
    DOMAIN,
    TITLE,
)
from .core.async_client import YQTApiClient
from .core.protocol import DEFAULT_REGION, REGIONS, YQTAuthError, YQTError


def _user_schema(user_input: dict[str, Any] | None = None) -> vol.Schema:
    user_input = user_input or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_REGION,
                default=user_input.get(CONF_REGION, DEFAULT_REGION),
            ): vol.In(sorted(REGIONS)),
            vol.Required(
                CONF_LOGINNAME,
                default=user_input.get(CONF_LOGINNAME, ""),
            ): str,
            vol.Required(
                CONF_PROTOCOL,
                default=user_input.get(CONF_PROTOCOL, DEFAULT_PROTOCOL),
            ): vol.In(PROTOCOLS),
            vol.Required(CONF_PASSWORD): str,
        }
    )


def _reauth_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_PASSWORD): str})


def _reconfigure_schema(data: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_PROTOCOL,
                default=data.get(CONF_PROTOCOL, DEFAULT_PROTOCOL),
            ): vol.In(PROTOCOLS),
        }
    )


class YQTConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._reauth_entry = None

    async def _async_validate_credentials(
        self, data: dict[str, Any]
    ) -> dict[str, str]:
        protocol = data.get(CONF_PROTOCOL, DEFAULT_PROTOCOL)
        loginname = data[CONF_LOGINNAME]
        password = data[CONF_PASSWORD]

        if protocol == PROTOCOL_SETRACKER2:
            if (
                not loginname.isascii()
                or not password.isascii()
                or "\0" in loginname + password
            ):
                return {"base": "setracker2_ascii_only"}

        client = YQTApiClient(
            async_get_clientsession(self.hass),
            region=data[CONF_REGION],
            loginname=loginname,
            password=password,
            protocol=protocol,
        )

        try:
            await client.async_login()
        except YQTAuthError:
            return {"base": "invalid_auth"}
        except YQTError:
            return {"base": "cannot_connect"}

        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ):
        errors: dict[str, str] = {}

        if user_input is not None:
            unique_id = (
                f"{user_input[CONF_REGION]}:"
                f"{user_input[CONF_LOGINNAME]}"
            )

            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()

            errors = await self._async_validate_credentials(user_input)

            if not errors:
                return self.async_create_entry(
                    title=f"{TITLE} ({user_input[CONF_LOGINNAME]})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]):
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ):
        errors: dict[str, str] = {}

        if self._reauth_entry is None:
            return self.async_abort(reason="reauth_unsuccessful")

        if user_input is not None:
            data = {
                **self._reauth_entry.data,
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }

            errors = await self._async_validate_credentials(data)

            if not errors:
                self.hass.config_entries.async_update_entry(
                    self._reauth_entry, data=data
                )
                await self.hass.config_entries.async_reload(
                    self._reauth_entry.entry_id
                )
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_reauth_schema(),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ):
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        data = dict(entry.data)

        if user_input is not None:
            data[CONF_PROTOCOL] = user_input[CONF_PROTOCOL]

            errors = await self._async_validate_credentials(data)

            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_PROTOCOL: data[CONF_PROTOCOL],
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_reconfigure_schema(data),
            errors=errors,
        )
