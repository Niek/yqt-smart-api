"""Private receiver registration, location messages and MQTT lifecycle."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from custom_components.yqt.core.async_client import YQTApiClient
from custom_components.yqt.core.protocol import YQTResponseError, YQTWatch
from custom_components.yqt.core.transport import aes_encrypt


def client_for(protocol="yqt"):
    return YQTApiClient(
        MagicMock(), region="europe", loginname="user@example.test", password="example", protocol=protocol,
    )


class PushApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_signed_registration_and_disable(self):
        client = client_for()
        with patch.object(client, "_request_json", side_effect=[{"status": 1}, {"status": 1}, {"status": 0}]) as post:
            await client.async_bind_receiver("receiver", "token", enabled=True)
            await client.async_bind_receiver("receiver", "token", enabled=False)
            with self.assertRaises(YQTResponseError):
                await client.async_bind_receiver("receiver", "token", enabled=True)
        for args, enabled in zip(post.await_args_list, ("1", "0", "1"), strict=True):
            self.assertEqual(args.args, ("POST", "/S10APP/bindUser"))
            data = args.kwargs["data"]
            self.assertEqual(data["push_open"], enabled)
            self.assertEqual(data["imei"], "receiver")
            self.assertNotIn("old_imei", data)
            self.assertEqual(data["userId"], client.loginname)
            self.assertEqual(data["userNick"], client.loginname)
            self.assertEqual(data["softToken"], "token")
            self.assertEqual(data["deviceToken"], "token")
            self.assertEqual(data["pushType"], "mqtt")
            self.assertEqual(data["version"], "1.0.5")
            self.assertTrue(data["sign"])

    async def test_bind_renews_expired_session_and_resigns_for_enable_and_disable(self):
        for enabled in (True, False):
            client = client_for()
            client.session_id = "expired"
            with (
                self.subTest(enabled=enabled),
                patch.object(client, "_request_json", side_effect=[{"status": 607}, {"status": 1}]) as post,
                patch.object(client, "_async_reauthenticate") as renew,
                patch.object(client, "_signed_params", wraps=client._signed_params) as sign,
            ):
                await client.async_bind_receiver("receiver", "token", enabled=enabled)
                renew.assert_awaited_once()
                self.assertEqual(sign.call_count, 2)
                self.assertEqual(post.await_count, 2)
                for args in post.await_args_list:
                    self.assertEqual(args.args, ("POST", "/S10APP/bindUser"))
                    self.assertEqual(args.kwargs["data"]["push_open"], str(int(enabled)))
                    self.assertEqual(args.kwargs["data"]["imei"], "receiver")

    async def test_bind_stops_after_second_session_rejection(self):
        client = client_for()
        client.session_id = "expired"
        with (
            patch.object(client, "_request_json", return_value={"status": 607}) as post,
            patch.object(client, "_async_reauthenticate") as renew,
            self.assertRaises(YQTResponseError) as error,
        ):
            await client.async_bind_receiver("receiver", "token", enabled=True)
        self.assertEqual(error.exception.status, 607)
        renew.assert_awaited_once()
        self.assertEqual(post.await_count, 2)

    async def test_bind_reuses_session_already_renewed_by_another_request(self):
        client = client_for()
        client.session_id = "expired"

        async def send(*args, **kwargs):
            if client.session_id == "expired":
                client.session_id = "renewed"
                return {"code": 607}
            return {"status": 1}

        with (
            patch.object(client, "_request_json", side_effect=send) as post,
            patch.object(client, "_async_reauthenticate") as renew,
        ):
            await client.async_bind_receiver("receiver", "token", enabled=True)
        renew.assert_not_awaited()
        self.assertEqual(post.await_count, 2)

    async def test_d3_push_fields_require_a_ready_yqt_receiver(self):
        for protocol, ready in (("yqt", False), ("yqt", True), ("setracker2", True)):
            client = client_for(protocol)
            client.session_id = "session"
            client._watches = {"watch": YQTWatch("watch", "internal", "g36f", "Watch", "Parent")}
            client.location_push_enabled = ready
            with patch.object(client, "_request_json", return_value={"code": 200}) as post:
                await client.async_request_location("watch")
            data = post.await_args.kwargs["data"]
            command = "test?dev_id=watch&com=D3&dev_model=g36f"
            if ready and protocol == "yqt":
                self.assertEqual(data["sendurl"], command + "&locate_push=1")
                self.assertEqual(data["loginname"], client.loginname)
            else:
                self.assertEqual(data["sendurl"], command)
                self.assertNotIn("loginname", data)


@unittest.skipUnless(importlib.util.find_spec("homeassistant") and importlib.util.find_spec("aiomqtt"), "HA + aiomqtt")
class PushReceiverTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def payload(envelope=True):
        from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
        from cryptography.hazmat.primitives.ciphers import Cipher

        messages = [
            None, {"body": "broken"}, {"body": {"type": 2, "did": "chat"}},
            {"body": '{"type":94}'}, {"body": '{"type":94,"did":"00123"}'},
            {"body": {"type": "94", "did": "00123"}}, {"body": '{"type":36,"did":"00456"}'},
        ]
        crypt = Cipher(ARC4(b"aaagg11145"), mode=None).encryptor()
        inner = crypt.update(json.dumps({"messageList": messages}).encode()) + crypt.finalize()
        if not envelope:
            return inner.hex().encode()
        outer = aes_encrypt(inner.hex().encode(), b"c04680dcfacba69d", b"c6e134f528459fe0")
        return json.dumps({"encryptIndex": 1, "encryptData": outer.hex()}).encode()

    def test_only_matching_events_and_ignore_malformed_payloads(self):
        from custom_components.yqt.push import watch_notifications

        for envelope in (True, False):
            self.assertEqual(watch_notifications(self.payload(envelope)), {(94, "00123"), (36, "00456")})
        for payload in (
            b"bad", b"00", b"\xff", b"{}", b'{"encryptIndex":9,"encryptData":"ab"}',
            b'{"encryptIndex":1,"encryptData":"ab"}', b'{"messageList":[{"body":{"type":94,"did":"watch"}}]}',
        ):
            self.assertEqual(watch_notifications(payload), set())

    async def test_reconnect_and_cleanup(self):
        from custom_components.yqt import push

        client = client_for()
        client.async_bind_receiver = AsyncMock(side_effect=[YQTResponseError(0, "denied", {}), None, None, None])
        coordinator = MagicMock(client=client)
        coordinator.hass.async_add_executor_job = AsyncMock(return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        coordinator.async_location_notification = AsyncMock()
        photos = MagicMock()
        mqtt = MagicMock()
        mqtt.subscribe = AsyncMock(side_effect=[(128,), (0,), (0,), (0,)])
        ready = asyncio.Event()

        async def messages():
            self.assertTrue(client.location_push_enabled)
            if mqtt.subscribe.await_count == 3:
                raise push.aiomqtt.MqttError("disconnected")
            topic = mqtt.subscribe.await_args.args[0]
            for name, retained in ((topic, True), ("push/other", False), (topic, False)):
                yield SimpleNamespace(topic=SimpleNamespace(value=name), retain=retained, payload=self.payload())
            ready.set()
            await asyncio.Event().wait()

        async def connect():
            mqtt.messages = messages()
            return mqtt

        async def retry(_delay):
            self.assertFalse(client.location_push_enabled)

        with (
            patch.object(push.aiomqtt, "Client") as broker,
            patch.object(push.asyncio, "sleep", side_effect=retry) as wait,
        ):
            broker.return_value.__aenter__.side_effect = connect
            task = asyncio.create_task(push.async_listen(coordinator, photos, "entry"))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                self.assertTrue(client.location_push_enabled)
                self.assertEqual(wait.await_args_list, [call(5), call(10), call(5)])
                coordinator.async_location_notification.assert_awaited_once_with("00123")
                photos.async_photo_notification.assert_called_once_with("00456")
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertFalse(client.location_push_enabled)
        params = broker.call_args.kwargs
        self.assertEqual((params["hostname"], params["port"]), ("europe.myaqsh.com", 8883))
        self.assertTrue(params["tls_context"].check_hostname)
        self.assertTrue(params["identifier"].startswith("394"))
        receiver = params["identifier"][3:]
        token = hashlib.md5((receiver + "aaagg11145" + client.loginname).encode()).hexdigest()
        self.assertEqual(mqtt.subscribe.await_args_list, [call("push/" + token, qos=0)] * 4)
        self.assertEqual(client.async_bind_receiver.await_args_list, [
            call(receiver, token, enabled=value) for value in (True, True, True, False)
        ])
