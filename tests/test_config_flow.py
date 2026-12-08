"""Tests for protocol selection, reconfiguration and reauthentication."""

from __future__ import annotations

import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"),
    "Home Assistant not installed",
)
class YQTConfigFlowTestCase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        from custom_components.yqt.config_flow import YQTConfigFlow

        self.flow = YQTConfigFlow()
        self.flow.hass = MagicMock()

        self.data = {
            "region": "europe",
            "loginname": "test@example.com",
            "password": "test-password",
        }

        self.entry = SimpleNamespace(
            entry_id="existing-entry",
            unique_id="europe:test@example.com",
            data=dict(self.data),
        )

        self.flow.context = {
            "source": "reconfigure",
            "entry_id": self.entry.entry_id,
        }

        self.flow.async_show_form = MagicMock(
            side_effect=lambda **kwargs: {
                "type": "form",
                **kwargs,
            }
        )

        self.flow.async_abort = MagicMock(
            side_effect=lambda **kwargs: {
                "type": "abort",
                **kwargs,
            }
        )

        self.flow.async_set_unique_id = AsyncMock()
        self.flow._abort_if_unique_id_configured = MagicMock()

        self.flow.async_create_entry = MagicMock(
            side_effect=lambda **kwargs: {
                "type": "create_entry",
                **kwargs,
            }
        )

        self.flow._get_reconfigure_entry = MagicMock(
            return_value=self.entry
        )

        self.flow.async_update_reload_and_abort = MagicMock(
            return_value={
                "type": "abort",
                "reason": "reconfigure_successful",
            }
        )

        self.flow.hass.config_entries.async_get_entry.return_value = (
            self.entry
        )

        self.flow.hass.config_entries.async_reload = AsyncMock(
            return_value=True
        )

        prefix = "custom_components.yqt.config_flow"

        session_patch = patch(
            f"{prefix}.async_get_clientsession"
        )

        client_patch = patch(
            f"{prefix}.YQTApiClient"
        )

        self.session = session_patch.start()
        self.client = client_patch.start()

        self.addCleanup(session_patch.stop)
        self.addCleanup(client_patch.stop)

        self.login = AsyncMock(
            return_value={
                "status": 1,
                "sid": "test-session",
            }
        )

        self.client.return_value.async_login = self.login

    async def test_legacy_entry_defaults_to_yqt(self):
        result = await self.flow.async_step_reconfigure()

        self.assertEqual(result["step_id"], "reconfigure")
        self.assertEqual(
            result["data_schema"]({})["protocol"],
            "yqt",
        )

        self.login.assert_not_awaited()

    async def test_reconfigure_yqt_to_setracker2(self):
        original_data = dict(self.entry.data)

        result = await self.flow.async_step_reconfigure(
            {"protocol": "setracker2"}
        )

        self.login.assert_awaited_once()

        self.assertEqual(
            self.client.call_args.kwargs["protocol"],
            "setracker2",
        )

        self.assertEqual(
            self.client.call_args.kwargs["password"],
            original_data["password"],
        )

        self.flow.async_update_reload_and_abort.assert_called_once_with(
            self.entry,
            data_updates={"protocol": "setracker2"},
        )

        self.assertEqual(
            result["reason"],
            "reconfigure_successful",
        )

        self.assertEqual(self.entry.data, original_data)

    async def test_reconfigure_setracker2_to_yqt(self):
        self.entry.data["protocol"] = "setracker2"

        result = await self.flow.async_step_reconfigure(
            {"protocol": "yqt"}
        )

        self.login.assert_awaited_once()

        self.assertEqual(
            self.client.call_args.kwargs["protocol"],
            "yqt",
        )

        self.flow.async_update_reload_and_abort.assert_called_once_with(
            self.entry,
            data_updates={"protocol": "yqt"},
        )

        self.assertEqual(
            result["reason"],
            "reconfigure_successful",
        )

    async def test_reconfigure_invalid_auth_keeps_entry(self):
        from custom_components.yqt.core.protocol import YQTAuthError

        original_data = dict(self.entry.data)

        self.login.side_effect = YQTAuthError(
            "Invalid credentials"
        )

        result = await self.flow.async_step_reconfigure(
            {"protocol": "setracker2"}
        )

        self.assertEqual(
            result["errors"],
            {"base": "invalid_auth"},
        )

        self.assertEqual(self.entry.data, original_data)

        self.flow.async_update_reload_and_abort.assert_not_called()

    async def test_reconfigure_connection_error_keeps_entry(self):
        from custom_components.yqt.core.protocol import YQTError

        self.login.side_effect = YQTError(
            "Connection failed"
        )

        result = await self.flow.async_step_reconfigure(
            {"protocol": "setracker2"}
        )

        self.assertEqual(
            result["errors"],
            {"base": "cannot_connect"},
        )

        self.flow.async_update_reload_and_abort.assert_not_called()

    async def test_user_rejects_non_ascii_credentials(self):
        for changes in (
            {"password": "pass\u00e9"},
            {"loginname": "t\u00e9st@example.com"},
            {"password": "pass\0word"},
        ):
            with self.subTest(changes=changes):
                result = await self.flow.async_step_user(
                    {
                        **self.data,
                        "protocol": "setracker2",
                        **changes,
                    }
                )

                self.assertEqual(
                    result["errors"],
                    {"base": "setracker2_ascii_only"},
                )

        self.client.assert_not_called()
        self.login.assert_not_awaited()
        self.flow.async_create_entry.assert_not_called()

    async def test_reconfigure_rejects_non_ascii_password(self):
        self.entry.data["password"] = "pass\u00e9"

        result = await self.flow.async_step_reconfigure(
            {"protocol": "setracker2"}
        )

        self.assertEqual(
            result["errors"],
            {"base": "setracker2_ascii_only"},
        )

        self.client.assert_not_called()
        self.flow.async_update_reload_and_abort.assert_not_called()

    async def test_reauth_rejects_non_ascii_password(self):
        self.entry.data["protocol"] = "setracker2"

        await self.flow.async_step_reauth(
            self.entry.data
        )

        result = await self.flow.async_step_reauth_confirm(
            {"password": "pass\u00e9"}
        )

        self.assertEqual(
            result["errors"],
            {"base": "setracker2_ascii_only"},
        )

        self.client.assert_not_called()

        self.flow.hass.config_entries.async_update_entry.assert_not_called()
        self.flow.hass.config_entries.async_reload.assert_not_awaited()

    async def test_reauth_preserves_protocol(self):
        self.entry.data["protocol"] = "setracker2"

        await self.flow.async_step_reauth(
            self.entry.data
        )

        result = await self.flow.async_step_reauth_confirm(
            {"password": "new-password"}
        )

        self.login.assert_awaited_once()

        self.assertEqual(
            self.client.call_args.kwargs["protocol"],
            "setracker2",
        )

        self.flow.hass.config_entries.async_update_entry.assert_called_once_with(
            self.entry,
            data={
                **self.entry.data,
                "password": "new-password",
            },
        )

        self.flow.hass.config_entries.async_reload.assert_awaited_once_with(
            self.entry.entry_id
        )

        self.assertEqual(
            result["reason"],
            "reauth_successful",
        )

    async def test_yqt_does_not_apply_ascii_restriction(self):
        result = await self.flow.async_step_user(
            {
                **self.data,
                "protocol": "yqt",
                "password": "pass\u00e9",
            }
        )

        self.login.assert_awaited_once()

        self.assertEqual(
            result["type"],
            "create_entry",
        )

    async def test_user_accepts_setracker2_credentials(self):
        result = await self.flow.async_step_user(
            {
                **self.data,
                "protocol": "setracker2",
            }
        )

        self.login.assert_awaited_once()

        self.assertEqual(
            result["type"],
            "create_entry",
        )

        self.assertEqual(
            result["data"]["protocol"],
            "setracker2",
        )

        self.flow.async_set_unique_id.assert_awaited_once_with(
            "europe:test@example.com"
        )


if __name__ == "__main__":
    unittest.main()
