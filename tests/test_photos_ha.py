"""Photo tests using mocked data only."""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import tempfile
import traceback
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from custom_components.yqt.core.async_client import YQTApiClient, YQTCommandUnconfirmed, YQTPhotoTooLarge
from custom_components.yqt.core.protocol import (
    YQTAuthError,
    YQTConnectionError,
    YQTError,
    YQTResponseError,
    YQTWatch,
    YQTWatchState,
)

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

    async def iter_chunked(size):
        for start in range(0, len(raw), size):
            yield raw[start:start + size]

    response.content.iter_chunked = iter_chunked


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

    async def test_rejected_command_does_not_expose_the_server_message(self):
        client = make_client()
        client._async_send_order = AsyncMock(return_value={"code": 500, "msg": "/app/private-session/S10APP/order"})
        with self.assertRaises(YQTResponseError) as error:
            await client.async_take_photo("watch")
        self.assertEqual(error.exception.status, 500)
        self.assertNotIn("private-session", "".join(traceback.format_exception(error.exception)))

    async def test_list_sorts_by_numeric_id_and_accepts_an_empty_gallery(self):
        client = make_client()
        client._request_json = AsyncMock(return_value={"status": 1, "data": [
            {"id": 9, "path": "/a/9.jpg"}, {"id": "10", "path": "/a/10.jpg"}, {"id": 11},
        ]})
        # A row without a path still counts towards the newest known ID.
        self.assertEqual([row["id"] for row in await client.async_list_photos("watch")], [11, "10", 9])
        for empty in ({"status": 1, "data": []}, {"status": 2, "message": "empty"}, {"status": 3, "data": None}, {"status": 2, "data": []}):
            with self.subTest(empty=empty):
                client._request_json.return_value = empty
                self.assertEqual(await client.async_list_photos("watch"), [])

    async def test_malformed_list_is_not_an_empty_gallery(self):
        client = make_client()
        for response in (
            {"status": 1}, {"status": 1, "data": None}, {"status": 1, "data": {}}, {"status": 2, "data": "x"},
            {"status": 2, "data": {}}, {"status": 3, "data": ""},
            {"status": 1, "data": [None]}, {"status": 1, "data": [{"path": "x"}]}, {"status": 9, "data": []},
        ):
            with self.subTest(response=response):
                client._request_json = AsyncMock(return_value=response)
                with self.assertRaises(YQTResponseError):
                    await client.async_list_photos("watch")

    async def test_list_errors_do_not_expose_the_response_body(self):
        for status in (403, 502, 200):
            with self.subTest(status=status):
                client = make_client()
                response = client.session.request.return_value.__aenter__.return_value
                response.status = status
                response.text = AsyncMock(return_value="<p>/app/private-session/S10APP/list</p>")
                with self.assertRaises(YQTError) as error:
                    await client.async_list_photos("watch")
                formatted = "".join(traceback.format_exception(error.exception))
                self.assertNotIn("private-session", formatted)
                self.assertEqual(isinstance(error.exception, YQTAuthError), status == 403)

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

    async def test_download_stops_at_the_size_limit(self):
        client = make_client()
        with patch("custom_components.yqt.core.async_client.MAX_PHOTO_BYTES", 8):
            set_download(client, JPEG[:8])
            self.assertEqual(await client.async_download_photo("watch", "photo.jpg"), JPEG[:8])
            set_download(client, JPEG)
            with self.assertRaises(YQTPhotoTooLarge):
                await client.async_download_photo("watch", "photo.jpg")

    async def test_download_access_denied_is_an_auth_error(self):
        client = make_client()
        for status in (401, 403):
            set_download(client, status=status)
            with self.assertRaises(YQTAuthError):
                await client.async_download_photo("watch", "photo.jpg")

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
        self.old = {"id": 1, "type": 5, "path": "/a/1.jpg", "createtime": "2026-01-01 10:00:00"}
        self.new = {"id": 2, "type": "5", "path": "/a/2.jpg", "createtime": "2026-01-01 11:00:00"}
        self.client.async_list_photos = AsyncMock(return_value=[self.old])
        self.client.async_take_photo = AsyncMock()
        self.client.async_download_photo = AsyncMock(return_value=JPEG)
        self.tasks = []
        entry = MagicMock()
        entry.async_create_background_task.side_effect = lambda hass, coro, name: self.tasks.append(coro)
        self.manager = YQTPhotoManager(self.hass, entry, self.client)
        self.enterContext(patch("custom_components.yqt.photos.PHOTO_CHECK_INTERVALS", (0,) * 7))
        self.persistent_notification = self.enterContext(patch("custom_components.yqt.photos.persistent_notification"))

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

    async def test_upload_does_not_complete_a_capture(self):
        upload = {"id": 3, "type": 6, "path": "/a/3.jpg"}
        capture = {**self.new, "id": 4, "path": "/a/4.jpg"}
        self.client.async_list_photos.side_effect = [[self.old], [upload, self.old], [capture, upload, self.old]]
        await self.manager.async_take_photo("watch", "Watch")
        await self.tasks.pop()
        self.client.async_download_photo.assert_awaited_once_with("watch", "/a/4.jpg")
        self.assertEqual(self.manager.latest("watch").photo_id, 4)

    async def test_notification_delivers_a_pending_photo_without_waiting_for_the_poll(self):
        with patch("custom_components.yqt.photos.PHOTO_CHECK_INTERVALS", (60,)):
            await self.manager.async_take_photo("watch", "Watch")
            wait = asyncio.create_task(self.tasks.pop())
            await asyncio.sleep(0)
            # A hint that arrives before the picture is listed doesn't end the wait.
            self.manager.async_photo_notification("watch")
            await self.tasks.pop()
            await asyncio.sleep(0)
            self.assertFalse(wait.done())
            self.client.async_list_photos.return_value = [self.new, self.old]
            self.manager.async_photo_notification("watch")
            await self.tasks.pop()
            await asyncio.wait_for(wait, 2)
        self.client.async_download_photo.assert_awaited_once_with("watch", "/a/2.jpg")
        self.client.async_take_photo.assert_awaited_once()
        self.persistent_notification.async_create.assert_not_called()

    async def test_unrequested_notification_only_refreshes_enabled_images(self):
        self.manager.async_photo_notification("watch")
        self.assertEqual(self.tasks, [])
        listener = MagicMock()
        remove = self.manager.async_add_listener("watch", listener)
        self.manager.async_photo_notification("watch")
        await self.tasks.pop()
        listener.assert_called_once()
        self.client.async_take_photo.assert_not_awaited()
        remove()
        self.manager.async_photo_notification("watch")
        self.assertEqual(self.tasks, [])

    async def test_permanent_download_errors_stop_polling(self):
        for error in (YQTAuthError("photo download failed: access denied"), YQTPhotoTooLarge("photo is too large")):
            with self.subTest(error=type(error).__name__):
                self.client.async_list_photos.side_effect = [[self.old], [self.new, self.old]]
                self.client.async_download_photo = AsyncMock(side_effect=error)
                self.persistent_notification.reset_mock()
                await self.manager.async_take_photo("watch", "Watch")
                await self.tasks.pop()
                self.client.async_download_photo.assert_awaited_once()
                message = self.persistent_notification.async_create.call_args.args[1]
                self.assertIn(str(error), message)
                self.assertNotIn("did not deliver", message)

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

    async def test_press_targeting_the_watch_or_its_area_does_not_take_a_photo(self):
        """Existing button.press automations must keep only requesting the location."""
        from datetime import timedelta
        from types import MappingProxyType

        from homeassistant import loader
        from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
        from homeassistant.config_entries import ConfigEntries, ConfigEntry
        from homeassistant.helpers import area_registry as ar
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers import floor_registry as fr
        from homeassistant.helpers import label_registry as lr
        from homeassistant.helpers.entity_platform import EntityPlatform
        from homeassistant.setup import async_setup_component

        from custom_components.yqt import button, image
        from custom_components.yqt.const import DOMAIN

        loader.async_setup(self.hass)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        dr.async_setup(self.hass)
        for registry in (fr, lr, ar, dr, er):
            await registry.async_load(self.hass, load_empty=True)
        self.assertTrue(await async_setup_component(self.hass, BUTTON_DOMAIN, {}))
        entry = ConfigEntry(
            data={}, discovery_keys=MappingProxyType({}), domain=DOMAIN, minor_version=1, options={}, source="user",
            subentries_data=(), title="YQT Smart", unique_id=None, version=1,
        )
        self.hass.config_entries._entries[entry.entry_id] = entry
        coordinator = MagicMock(data={WATCH.did: YQTWatchState(WATCH)}, async_request_location=AsyncMock())
        self.hass.data[DOMAIN] = {entry.entry_id: {"coordinator": coordinator, "photos": self.manager}}
        for module, domain in ((button, BUTTON_DOMAIN), (image, "image")):
            platform = EntityPlatform(
                hass=self.hass, logger=logging.getLogger(__name__), domain=domain, platform_name=DOMAIN,
                platform=module, scan_interval=timedelta(minutes=5), entity_namespace=None,
            )
            platform.config_entry = entry
            entities = []
            await module.async_setup_entry(self.hass, entry, entities.extend)
            await platform.async_add_entities(entities)

        registry = er.async_get(self.hass)
        location = registry.async_get(registry.async_get_entity_id(BUTTON_DOMAIN, DOMAIN, "watch_request_location"))
        area = ar.async_get(self.hass).async_create("Home")
        dr.async_get(self.hass).async_update_device(location.device_id, area_id=area.id)
        for target in ({"device_id": location.device_id}, {"area_id": area.id}):
            with self.subTest(target=next(iter(target))):
                coordinator.async_request_location.reset_mock()
                await self.hass.services.async_call(BUTTON_DOMAIN, "press", target=target, blocking=True)
                coordinator.async_request_location.assert_awaited_once_with("watch")
                self.client.async_take_photo.assert_not_awaited()

        for domain, key in ((BUTTON_DOMAIN, "take_photo"), ("image", "last_photo")):
            entity_id = registry.async_get_entity_id(domain, DOMAIN, f"watch_{key}")
            self.assertEqual(registry.async_get(entity_id).disabled_by, er.RegistryEntryDisabler.INTEGRATION)
        # A disabled image must not download anything in the background either.
        self.assertEqual(self.tasks, [])


if __name__ == "__main__":
    unittest.main()
