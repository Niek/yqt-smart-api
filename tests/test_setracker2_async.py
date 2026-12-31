"""Tests for SeTracker2 support in the asynchronous API client."""

import json
import ssl
import unittest
from unittest.mock import AsyncMock, MagicMock

import aiohttp

from custom_components.yqt.core.async_client import YQTApiClient
from custom_components.yqt.core.protocol import YQTAuthError
from custom_components.yqt.core.setracker2 import SeTracker2Transport
from custom_components.yqt.core.transport import aes_encrypt, decrypt_response


class AsyncSeTracker2TestCase(unittest.IsolatedAsyncioTestCase):

    def make_client(self, **kwargs):
        session = MagicMock(spec=aiohttp.ClientSession)

        client = YQTApiClient(
            session,
            region="europe",
            loginname="test@example.com",
            password="test-password",
            **kwargs,
        )

        client.ssl_context = ssl.create_default_context()
        return client

    def mock_response(self, client, payload, status=200):
        """Mock the HTTP response, leaving the transport code intact."""
        response = MagicMock()
        response.status = status
        response.text = AsyncMock(
            return_value=json.dumps(payload)
        )

        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)

        client.session.request.return_value = context

    def encrypt_reply(self, payload):
        """Build a simulated encrypted server response."""
        transport = SeTracker2Transport()

        ciphertext = aes_encrypt(
            json.dumps(
                payload,
                separators=(",", ":"),
            ).encode(),
            transport.ENVELOPE_KEY,
            transport.ENVELOPE_IV,
        )

        return {
            "encryptIndex": 22,
            "encryptData": ciphertext.hex().upper(),
        }

    def assert_signed(self, payload):
        self.assertEqual(payload["app_flag"], "70")
        self.assertEqual(
            payload["sign_flag"],
            SeTracker2Transport.SIGN_FLAG,
        )
        self.assertIn("timestamppp", payload)
        self.assertEqual(
            payload["sign"],
            SeTracker2Transport._sign(payload),
        )

    def test_default_protocol_is_yqt(self):
        client = self.make_client()

        self.assertIsNone(client._setracker2)
        self.assertTrue(
            client.region.base_url.endswith(":11001")
        )

    def test_setracker2_endpoint(self):
        client = self.make_client(protocol="setracker2")

        self.assertIsInstance(
            client._setracker2,
            SeTracker2Transport,
        )
        self.assertEqual(
            client.region.base_url,
            "https://europe.myaqsh.com:9401",
        )

    def test_invalid_protocol(self):
        with self.assertRaises(ValueError):
            self.make_client(protocol="invalid")

    def test_encryption_round_trip(self):
        client = self.make_client(protocol="setracker2")
        transport = client._setracker2

        encrypted, index = transport._encrypt_request(
            {"example": "value"},
            form_encoded=True,
        )

        self.assertEqual(index, 22)

        decoded = transport._decrypt_response(encrypted)

        self.assertEqual(decoded["example"], "value")
        self.assert_signed(decoded)

    async def test_setracker2_login(self):
        client = self.make_client(protocol="setracker2")

        reply = {
            "status": 1,
            "message": "Login ok",
            "sid": "test-session",
            "data": [{"id": 123}],
        }

        self.mock_response(
            client,
            self.encrypt_reply(reply),
        )

        result = await client.async_login()

        self.assertEqual(result, reply)
        self.assertEqual(client.session_id, "test-session")
        self.assertEqual(client.user_id, 123)

        client.session.request.assert_called_once()
        call = client.session.request.call_args

        self.assertEqual(
            call.args,
            (
                "POST",
                "https://europe.myaqsh.com:9401"
                "/app/public/S10APP/v2_new_userLogin2",
            ),
        )

        self.assertEqual(
            call.kwargs["headers"]["X-Encrypt-Index"],
            "22",
        )
        self.assertIsNone(call.kwargs["params"])
        self.assertIs(call.kwargs["ssl"], client.ssl_context)
        self.assertFalse(call.kwargs["allow_redirects"])

        envelope = json.loads(call.kwargs["data"])

        self.assertEqual(
            set(envelope),
            {"encryptIndex", "encryptData"},
        )
        self.assertEqual(envelope["encryptIndex"], 22)

        payload = client._setracker2._decrypt_response(
            envelope
        )

        self.assertEqual(payload["appid"], "aaagg10006")
        self.assertEqual(payload["flag"], "70")
        self.assertEqual(payload["version"], "3.3.5")
        self.assertEqual(
            payload["loginname"],
            "test@example.com",
        )
        self.assertIn("password", payload)
        self.assertIn("newpassword", payload)
        self.assert_signed(payload)

    async def test_setracker2_get_request(self):
        client = self.make_client(protocol="setracker2")

        client.session_id = "test-session"
        client.user_id = 123

        reply = {
            "status": 1,
            "data": [],
        }

        self.mock_response(
            client,
            self.encrypt_reply(reply),
        )

        result = await client.async_find_device_list_by_user_id()

        self.assertEqual(result, reply)

        client.session.request.assert_called_once()
        call = client.session.request.call_args

        self.assertEqual(
            call.args,
            (
                "GET",
                "https://europe.myaqsh.com:9401"
                "/app/public/S10APP/v2_findDeviceListByUserId",
            ),
        )

        self.assertEqual(
            call.kwargs["headers"]["X-Encrypt-Index"],
            "22",
        )
        self.assertIsNone(call.kwargs["data"])
        self.assertIs(call.kwargs["ssl"], client.ssl_context)

        envelope = call.kwargs["params"]

        self.assertEqual(
            set(envelope),
            {"encryptIndex", "encryptData"},
        )
        self.assertEqual(envelope["encryptIndex"], 22)

        payload = client._setracker2._decrypt_response(
            envelope
        )

        self.assertEqual(payload["user_id"], "123")
        self.assertEqual(
            payload["loginname"],
            "test@example.com",
        )
        self.assert_signed(payload)

    async def test_setracker2_encrypted_auth_error(self):
        client = self.make_client(protocol="setracker2")

        self.mock_response(
            client,
            self.encrypt_reply(
                {
                    "status": 2,
                    "message": "Invalid credentials",
                }
            ),
        )

        with self.assertRaises(YQTAuthError):
            await client.async_login()

        self.assertIsNone(client.session_id)

    async def test_yqt_login_uses_yqt_transport(self):
        client = self.make_client()
        self.mock_response(client, {"status": 1, "sid": "test-session"})
        await client.async_login()
        notice, login = client.session.request.call_args_list
        self.assertEqual(notice.args, ("GET", "https://europe.myaqsh.com:11001/app/public/S10APP/v2_getNoticeInfo"))
        self.assertEqual(login.args, ("POST", "https://europe.myaqsh.com:11001/app/public/S10APP/v2_new_userLogin2"))
        payload = decrypt_response(json.loads(login.kwargs["data"]))
        self.assertEqual(payload["version"], "1.0.5")
        self.assertEqual(payload["loginname"], "test%40example.com")
        self.assertEqual(payload["app_flag"], "394")
        self.assertEqual(len(payload["newpassword"]), 66)
        self.assertNotEqual(payload["password"], payload["newpassword"])
        self.assertEqual(client.session_id, "test-session")


if __name__ == "__main__":
    unittest.main()
