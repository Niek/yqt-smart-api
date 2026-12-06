"""Tests for SeTracker2 support in the asynchronous API client."""

import unittest
from unittest.mock import AsyncMock

from custom_components.yqt.core.async_client import YQTApiClient
from custom_components.yqt.core.setracker2 import SeTracker2Transport


class AsyncSeTracker2TestCase(unittest.IsolatedAsyncioTestCase):

    def make_client(self, **kwargs):
        return YQTApiClient(
            None,
            region="europe",
            loginname="test@example.com",
            password="test-password",
            **kwargs,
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
        self.assertIn("sign", decoded)

    async def test_setracker2_login(self):
        client = self.make_client(protocol="setracker2")

        client._request_json = AsyncMock(
            return_value={
                "status": 1,
                "message": "Login ok",
                "sid": "test-session",
                "data": [{"id": 123}],
            }
        )

        await client.async_login()

        self.assertEqual(client.session_id, "test-session")
        self.assertEqual(client.user_id, 123)

        args = client._request_json.await_args
        payload = args.kwargs["data"]

        self.assertEqual(args.args[0], "POST")
        self.assertEqual(payload["appid"], "aaagg10006")
        self.assertEqual(payload["flag"], "70")
        self.assertEqual(payload["version"], "3.3.5")
        self.assertIn("password", payload)
        self.assertIn("newpassword", payload)
        self.assertIn("sign", payload)

    async def test_yqt_login_remains_compatible(self):
        client = self.make_client()

        client._request_json = AsyncMock(
            return_value={
                "status": 1,
                "sid": "test-session",
                "data": [{"id": 123}],
            }
        )

        await client.async_login()

        payload = client._request_json.await_args.kwargs["data"]

        self.assertNotIn("newpassword", payload)
        self.assertEqual(client.session_id, "test-session")


if __name__ == "__main__":
    unittest.main()
