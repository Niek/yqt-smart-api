"""Take watch photos on request and keep only the latest one in memory."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .core.async_client import YQTApiClient, YQTCommandUnconfirmed, YQTPhotoTooLarge
from .core.protocol import DEVICE_OFFLINE_STATUS, YQTAuthError, YQTError, YQTResponseError, coerce_int

_LOGGER = logging.getLogger(__name__)

# Seconds between checks for the new picture: about 90 seconds in total.
PHOTO_CHECK_INTERVALS = (6, 6, 8, 10, 15, 20, 25)
# Photo Wall row type in the APK: 5 is a remote capture, 6 an upload.
REMOTE_CAPTURE_TYPE = 5


@dataclass(frozen=True)
class YQTPhoto:
    photo_id: int
    content: bytes
    taken: datetime | None
    received: datetime


@dataclass
class _PendingPhoto:
    """A requested photo. previous is unknown until the gallery has been read."""

    previous: int | None = None
    arrived: asyncio.Event = field(default_factory=asyncio.Event)


def _parse_taken(value: object) -> datetime | None:
    """Photo Wall times are UTC, like position times."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


class YQTPhotoManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: YQTApiClient) -> None:
        self.hass = hass
        self._entry = entry
        self._client = client
        self._latest: dict[str, YQTPhoto] = {}
        self._pending: dict[str, _PendingPhoto] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def latest(self, did: str) -> YQTPhoto | None:
        return self._latest.get(did)

    @callback
    def async_add_listener(self, did: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self._listeners.setdefault(did, [])
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    @callback
    def async_start_loading(self, did: str) -> None:
        self._entry.async_create_background_task(self.hass, self.async_load_latest(did), "YQT latest watch photo")

    async def async_load_latest(self, did: str) -> None:
        """Show the newest existing remote capture. Never triggers the camera."""
        try:
            await self._async_fetch_newer(did, 0)
        except YQTError as exc:
            _LOGGER.warning("Could not load the latest watch photo: %s", exc)

    @callback
    def async_photo_notification(self, did: str) -> None:
        """Treat a push as a hint to read the Photo Wall. Polling stays active."""
        # Nobody asked for photos of this watch if its image is disabled.
        if did in self._pending or self._listeners.get(did):
            self._entry.async_create_background_task(
                self.hass, self._async_handle_notification(did), "YQT notified watch photo"
            )

    async def _async_handle_notification(self, did: str) -> None:
        pending = self._pending.get(did)
        previous = pending.previous if pending else None
        try:
            found = await self._async_fetch_newer(did, previous or 0)
        except YQTError as exc:
            _LOGGER.debug("Could not read a notified watch photo: %s", exc)
            return
        if found and pending and previous is not None:
            pending.arrived.set()

    async def async_take_photo(self, did: str, name: str) -> None:
        if did in self._pending:
            raise HomeAssistantError("A photo is already on its way. Wait about 90 seconds before trying again.")
        pending = self._pending[did] = _PendingPhoto()
        try:
            # Know what is already there first, so an old picture is never shown as new.
            # An unreadable list raises here, before the command is sent.
            photos = await self._client.async_list_photos(did)
            pending.previous = coerce_int(photos[0]["id"]) if photos else 0
            try:
                await self._client.async_take_photo(did)
            except YQTCommandUnconfirmed:
                _LOGGER.debug("Photo command not acknowledged, checking for a picture anyway")
        except YQTError as exc:
            self._pending.pop(did, None)
            if isinstance(exc, YQTResponseError) and exc.status == DEVICE_OFFLINE_STATUS:
                raise HomeAssistantError(f"{name} is offline.") from exc
            raise HomeAssistantError(f"Could not request a photo: {exc}") from exc
        except BaseException:
            self._pending.pop(did, None)
            raise
        self._entry.async_create_background_task(
            self.hass, self._async_wait_for_photo(did, name, pending), "YQT watch photo"
        )

    async def _async_wait_for_photo(self, did: str, name: str, pending: _PendingPhoto) -> None:
        notification_id = f"{DOMAIN}_{did}_photo"
        problem = None
        try:
            for delay in PHOTO_CHECK_INTERVALS:
                try:
                    async with asyncio.timeout(delay):
                        await pending.arrived.wait()
                except TimeoutError:
                    pass
                try:
                    if pending.arrived.is_set() or await self._async_fetch_newer(did, pending.previous):
                        persistent_notification.async_dismiss(self.hass, notification_id)
                        return
                    problem = None
                except (YQTAuthError, YQTPhotoTooLarge) as exc:
                    # Retrying can't help.
                    problem = exc
                    break
                except YQTError as exc:
                    problem = exc
                    _LOGGER.debug("Could not check for a new watch photo: %s", exc)
            persistent_notification.async_create(
                self.hass,
                f"The photo could not be retrieved: {problem}." if problem
                else "The watch did not deliver a photo within 90 seconds.",
                f"No photo from {name}",
                notification_id,
            )
        finally:
            self._pending.pop(did, None)

    async def _async_fetch_newer(self, did: str, previous: int) -> bool:
        async with self._locks.setdefault(did, asyncio.Lock()):
            photos = [
                row for row in await self._client.async_list_photos(did)
                if coerce_int(row.get("type")) == REMOTE_CAPTURE_TYPE and row.get("path")
            ]
            if not photos:
                return False
            photo_id = coerce_int(photos[0]["id"])
            current = self._latest.get(did)
            if photo_id <= previous:
                return False
            if current is None or photo_id > current.photo_id:
                content = await self._client.async_download_photo(did, str(photos[0]["path"]))
                self._latest[did] = YQTPhoto(
                    photo_id, content, _parse_taken(photos[0].get("createtime")), dt_util.utcnow()
                )
                for listener in list(self._listeners.get(did, ())):
                    listener()
            return True
