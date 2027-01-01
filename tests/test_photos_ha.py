"""Photo tests using mocked data only."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from custom_components.yqt.core.async_client import YQTApiClient, YQTCommandUnconfirmed
from custom_components.yqt.core.protocol import YQTConnectionError, YQTError, YQTResponseError, YQTWatch

JPEG = b"\xff\xd8picture"
WATCH = YQTWatch("watch", "internal", "g36f", "Watch", "Parent")


def make_client(protocol: str = "yqt") -> YQTApiClient:
    client = YQTApiClient(MagicMock(), region="europe", loginname="example", password="test", protocol=protocol)
    client.session_id = "private-session"
    client._watches = {WATCH.did: WATCH}
    client.ssl_context = MagicMock()
    return client


def set_download(client: YQTApiClient, raw: bytes = b"", status: int = 200) -> None:
    response = client.session.get.return_value.__aenter__.return_value
    response.status = status
    response.read = AsyncMock(return_value=raw)


class PhotoClientTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_take_photo_sends_default_camera_command(self):
        client = make_client()
        client._async_send_order = AsyncMock(return_value={"code": 200})
        await client.async_take_photo("watch")
        client._async_send_order.assert_awaited_once_with("test?dev_id=watch&com=D75")
        client._async_send_order.return_value = {"code": 601}
        with self.assertRaises(YQTResponseError) as error:
            await client.async_take_photo("watch")
        self.assertEqual(error.exception.status, 601)

    async def test_list_sorts_by_numeric_id_and_skips_incomplete_rows(self):
        client = make_client()
        client._request_json = AsyncMock(return_value={"status": 1, "data": [
            {"id": 9, "path": "/a/9.jpg"}, {"id": "10", "path": "/a/10.jpg"}, {"id": 11}, {"path": "x"}, None,
        ]})
        self.assertEqual([row["id"] for row in await client.async_list_photos("watch")], ["10", 9])
        client._request_json.return_value = {"status": 2, "message": "empty"}
        self.assertEqual(await client.async_list_photos("watch"), [])

    async def test_download_uses_basename_with_both_protocols(self):
        for protocol in ("yqt", "setracker2"):
            with self.subTest(protocol=protocol):
                client = make_client(protocol)
                set_download(client, JPEG)
                with patch.object(client, "_signed_params", wraps=client._signed_params) as signed:
                    self.assertEqual(await client.async_download_photo("watch", "/stored/photo.jpg"), JPEG)
                signed.assert_called_once_with({"did": "watch", "filename": "photo.jpg"})

    async def test_download_renews_an_expired_session_once(self):
        client = make_client()
        client._request_photo = AsyncMock(side_effect=[{"code": 607}, {"status": 1, "content": JPEG}])
        client._async_reauthenticate = AsyncMock()
        self.assertEqual(await client.async_download_photo("watch", "photo.jpg"), JPEG)
        client._async_reauthenticate.assert_awaited_once()

    async def test_download_errors_do_not_expose_the_session(self):
        client = make_client()
        set_download(client, status=404)
        with self.assertRaises(YQTConnectionError) as error:
            await client.async_download_photo("watch", "photo.jpg")
        self.assertNotIn("private-session", str(error.exception))
        client.session.get.return_value.__aenter__.side_effect = aiohttp.ClientError("/app/private-session/x")
        with self.assertRaises(YQTConnectionError) as error:
            await client.async_download_photo("watch", "photo.jpg")
        self.assertNotIn("private-session", str(error.exception))

    async def test_non_jpeg_is_rejected(self):
        client = make_client()
        set_download(client, b"<html>")
        with self.assertRaises(YQTError):
            await client.async_download_photo("watch", "photo.jpg")


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant not installed")
class PhotoManagerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import frame

        from custom_components.yqt.photos import YQTPhotoManager

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        frame.async_setup(self.hass)
        self.addAsyncCleanup(self.hass.async_stop)
        self.client = MagicMock()
        self.old = {"id": 1, "path": "/a/1.jpg", "createtime": "2026-01-01 10:00:00"}
        self.new = {"id": 2, "path": "/a/2.jpg", "createtime": "2026-01-01 11:00:00"}
        self.client.async_list_photos = AsyncMock(return_value=[self.old])
        self.client.async_take_photo = AsyncMock()
        self.client.async_download_photo = AsyncMock(return_value=JPEG)
        self.tasks = []
        entry = MagicMock()
        entry.async_create_background_task.side_effect = lambda hass, coro, name: self.tasks.append(coro)
        self.manager = YQTPhotoManager(self.hass, entry, self.client)
        for target in ("sleep", "persistent_notification"):
            patcher = patch(f"custom_components.yqt.photos.{target}", new=AsyncMock() if target == "sleep" else MagicMock())
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)

    async def test_only_a_newer_photo_is_published(self):
        listener = MagicMock()
        self.manager.async_add_listener("watch", listener)
        self.client.async_list_photos.side_effect = [[self.old], [self.old], [self.new, self.old]]
        await self.manager.async_take_photo("watch", "Watch")
        await self.tasks.pop()
        self.client.async_take_photo.assert_awaited_once_with("watch")
        self.client.async_download_photo.assert_awaited_once_with("watch", "/a/2.jpg")
        listener.assert_called_once()
        photo = self.manager.latest("watch")
        self.assertEqual((photo.photo_id, photo.content), (2, JPEG))
        self.assertEqual(photo.taken, datetime(2026, 1, 1, 11, tzinfo=UTC))
        self.persistent_notification.async_create.assert_not_called()

    async def test_missing_photo_notifies_and_allows_a_retry(self):
        from homeassistant.exceptions import HomeAssistantError

        await self.manager.async_take_photo("watch", "Watch")
        with self.assertRaises(HomeAssistantError):
            await self.manager.async_take_photo("watch", "Watch")
        self.client.async_take_photo.assert_awaited_once()
        await self.tasks.pop()
        self.persistent_notification.async_create.assert_called_once()
        self.assertIsNone(self.manager.latest("watch"))
        await self.manager.async_take_photo("watch", "Watch")
        await self.tasks.pop()
        self.assertEqual(self.client.async_take_photo.await_count, 2)

    async def test_no_command_when_existing_photos_cannot_be_read(self):
        from homeassistant.exceptions import HomeAssistantError

        self.client.async_list_photos.side_effect = YQTError("failed")
        with self.assertRaises(HomeAssistantError):
            await self.manager.async_take_photo("watch", "Watch")
        self.client.async_take_photo.assert_not_awaited()

    async def test_unconfirmed_command_still_waits_for_a_photo(self):
        self.client.async_take_photo.side_effect = YQTCommandUnconfirmed(0)
        self.client.async_list_photos.side_effect = [[], [self.new]]
        await self.manager.async_take_photo("watch", "Watch")
        await self.tasks.pop()
        self.assertEqual(self.manager.latest("watch").photo_id, 2)

    async def test_startup_loads_latest_without_taking_a_photo(self):
        from homeassistant.components.image import ImageEntity

        from custom_components.yqt.image import YQTLastPhotoImage

        await self.manager.async_load_latest("watch")
        self.client.async_take_photo.assert_not_awaited()
        with patch(f"{ImageEntity.__module__}.get_async_client"):
            image = YQTLastPhotoImage(self.hass, MagicMock(), self.manager, "watch")
        self.assertEqual(await image.async_image(), JPEG)
        self.assertEqual(image.extra_state_attributes, {"taken": datetime(2026, 1, 1, 10, tzinfo=UTC)})
        self.assertEqual(image.image_last_updated, self.manager.latest("watch").received)


if __name__ == "__main__":
    unittest.main()
