"""YQT Smart login and session lifecycle, using synthetic accounts only."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qsl, urlsplit

from custom_components.yqt.core.async_client import YQTApiClient
from custom_components.yqt.core.protocol import (
    NOTICE_PATH,
    YQTAuthError,
    YQTConnectionError,
    YQTResponseError,
    credential_bytes,
)
from custom_components.yqt.core.sync_client import YQTClient
from custom_components.yqt.core.transport import decrypt_response

ACCOUNT = "alice@example.test"
PASSWORD = "ExamplePassword!"
# YQT Smart 1.1.8 ARM64 NativeUtils.createSign modes 1 and 2.
LEGACY = "44014a94aec4662b9cdd225b387cfe7d94da18dcfb4b1d2d023619e8cff0ecbb"
NEW = "FC3D66F7764F1A9C435F8374D99D32AF27F63AF525F1300A33B29E6D51776EA860"
LOGIN = {"status": 1, "sid": "first", "data": [{"id": 123}]}
DEVICES = {"status": 1, "total_did_id": "watch-id,", "total_did_model": "watch-g36f,"}
EMPTY = {"status": 2, "data": []}


class YQTLoginTest(unittest.TestCase):
    def test_signed_notice_and_login(self):
        client = YQTClient()
        notice, login = MagicMock(), MagicMock()
        notice.__enter__.return_value.read.return_value = b'{"status":2,"forceNewPasswordAlgo":"1"}'
        login.__enter__.return_value.read.return_value = json.dumps(LOGIN).encode()
        with patch.object(client.opener, "open", side_effect=[notice, login]) as request:
            client.login(ACCOUNT, PASSWORD)
        get, post = [call.args[0] for call in request.call_args_list]
        self.assertTrue(get.full_url.startswith(client.region.base_url + NOTICE_PATH + "?"))
        notice_data = decrypt_response(dict(parse_qsl(urlsplit(get.full_url).query)))
        self.assertEqual(notice_data["appId"], "aaagg11145")
        self.assertEqual(notice_data["flag"], "394")
        self.assertEqual(notice_data["version"], "1.0.5")
        self.assertNotIn("loginname", notice_data)
        self.assertNotIn("password", notice_data)
        self.assertEqual(post.full_url, client.region.base_url + "/app/public/S10APP/v2_new_userLogin2")
        data = decrypt_response(json.loads(post.data))
        self.assertEqual(data["version"], "1.0.5")
        self.assertEqual(data["loginname"], "alice%40example.test")
        self.assertEqual(data["password"], NEW)
        self.assertEqual(data["newpassword"], NEW)
        self.assertEqual(client.session_id, "first")

    def test_notice_unavailable_keeps_normal_login(self):
        client = YQTClient()
        with patch.object(client, "_request_json", side_effect=[TimeoutError(), LOGIN]) as request:
            client.login(ACCOUNT, PASSWORD)
        data = request.call_args.args[2]
        self.assertEqual((data["password"], data["newpassword"]), (LEGACY, NEW))

    def test_yqt_accepts_unicode_credentials(self):
        client = YQTClient()
        fields = client._password_params("álïcé@example.test", "Äbc!")
        self.assertEqual(len(fields["newpassword"]), 66)
        self.assertEqual(credential_bytes("Ä\0😀"), bytes.fromhex("c384c080eda0bdedb880"))


class YQTSessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = YQTApiClient(MagicMock(), region="europe", loginname=ACCOUNT, password=PASSWORD)
        self.request = self.client._request_json = AsyncMock()

    async def test_password_mode_is_per_client_and_survives_missing_notices(self):
        for notice, expected in (
            ({"status": 2, "forceNewPasswordAlgo": "1"}, NEW),
            ({"status": 1, "forceNewPasswordAlgo": ""}, NEW),
            (YQTConnectionError("offline"), NEW),
            ({"status": 2, "forceNewPasswordAlgo": "0"}, LEGACY),
        ):
            with self.subTest(notice=notice):
                self.request.side_effect = [notice, LOGIN]
                await self.client.async_login()
                data = self.request.call_args.kwargs["data"]
                self.assertEqual((data["password"], data["newpassword"]), (expected, NEW))
                self.assertEqual(data["version"], "1.0.5")

    async def test_polls_reuse_session_and_update_membership(self):
        self.request.side_effect = [
            {}, LOGIN, DEVICES, EMPTY,
            {"status": 1, "total_did_id": "watch-new,other-2,"}, EMPTY, EMPTY,
            {"status": 1, "total_did_id": "other-2,"}, EMPTY,
        ]
        first = await self.client.async_refresh_watch_states()
        second = await self.client.async_refresh_watch_states(first)
        self.assertEqual(second["watch"].watch.model, "g36f")
        self.assertEqual(second["watch"].watch.did_id, "new")
        self.assertEqual(set(second), {"watch", "other"})
        third = await self.client.async_refresh_watch_states(second)
        self.assertEqual(set(third), {"other"})
        paths = [call.args[1] for call in self.request.await_args_list]
        self.assertEqual(paths.count(NOTICE_PATH), 1)
        self.assertEqual(paths.count("/app/public/S10APP/v2_new_userLogin2"), 1)
        self.assertEqual(paths.count("/app/first/S10APP/v2_findLastPosition"), 4)

    async def test_session_from_login_can_discover_devices_on_first_poll(self):
        self.request.side_effect = [{}, LOGIN, DEVICES, EMPTY]
        await self.client.async_login()
        states = await self.client.async_refresh_watch_states()
        self.assertEqual(set(states), {"watch"})
        self.assertEqual(self.request.await_count, 4)

    async def test_successful_command_is_never_replayed(self):
        self.request.side_effect = [{}, LOGIN, DEVICES, {"code": 200, "message": "login timeout"}]
        await self.client.async_request_location("watch")
        self.assertEqual(self.request.await_count, 4)

    async def test_expired_position_retries_once_with_refreshed_metadata(self):
        self.request.side_effect = [
            {}, LOGIN, DEVICES, {"status": 607},
            {}, LOGIN | {"sid": "second"}, DEVICES | {"total_did_id": "watch-fresh,"}, EMPTY,
        ]
        result = await self.client.async_refresh_watch_states()
        self.assertEqual(result["watch"].watch.did_id, "fresh")
        self.assertEqual(self.request.call_args.args[1], "/app/second/S10APP/v2_findLastPosition")
        self.assertEqual(self.request.call_args.kwargs["params"]["did_id"], "fresh")

    async def test_repeated_expiry_stops_after_one_retry(self):
        expired = {"status": 607}
        self.request.side_effect = [{}, LOGIN, DEVICES, expired, {}, LOGIN, DEVICES, expired]
        with self.assertRaises(YQTResponseError):
            await self.client.async_refresh_watch_states()
        self.assertEqual(self.request.await_count, 8)

    async def test_reuse_survives_transient_position_error(self):
        self.request.side_effect = [
            {}, LOGIN, DEVICES, EMPTY,
            DEVICES, YQTConnectionError("offline"),
            DEVICES, EMPTY,
        ]
        first = await self.client.async_refresh_watch_states()
        failed = await self.client.async_refresh_watch_states(first)
        recovered = await self.client.async_refresh_watch_states(failed)
        self.assertEqual(failed["watch"].last_poll_status, -1)
        self.assertEqual(recovered["watch"].last_poll_status, 2)
        self.assertEqual(self.request.await_count, 8)

    async def test_expired_discovery_propagates_auth_error(self):
        self.request.side_effect = [{}, LOGIN, DEVICES, EMPTY, {"status": 607}, {}, {"status": 2}]
        await self.client.async_refresh_watch_states()
        with self.assertRaises(YQTAuthError):
            await self.client.async_refresh_watch_states()

    async def test_concurrent_expiry_shares_login(self):
        pending = asyncio.Barrier(2)

        async def respond(method, path, **kwargs):
            if path.startswith("/app/first/"):
                await pending.wait()
                return {"code": 607}
            if path == NOTICE_PATH:
                return {}
            if path.endswith("v2_new_userLogin2"):
                await asyncio.sleep(0)
                return LOGIN | {"sid": "second"}
            if path.endswith("v2_findDeviceListByUserId"):
                return DEVICES
            self.assertTrue(path.startswith("/app/second/"))
            return {"code": 200} if method == "POST" else {"status": 1}

        self.request.side_effect = [{}, LOGIN, DEVICES, EMPTY]
        await self.client.async_refresh_watch_states()
        self.request.reset_mock()
        self.request.side_effect = respond
        async with asyncio.timeout(2):
            await asyncio.gather(self.client.async_find_set_info("watch"), self.client.async_request_location("watch"))
        paths = [call.args[1] for call in self.request.await_args_list]
        self.assertEqual(paths.count("/app/public/S10APP/v2_new_userLogin2"), 1)
        self.assertEqual(paths.count("/app/second/S10APP/v2_sendOrder"), 1)
        self.assertEqual(paths.count("/app/second/S10APP/v2_findSetInfo"), 1)
