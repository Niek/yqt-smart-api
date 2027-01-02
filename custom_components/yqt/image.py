from __future__ import annotations

from datetime import datetime

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YQTEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    coordinator, photos = runtime["coordinator"], runtime["photos"]
    async_add_entities(YQTLastPhotoImage(hass, coordinator, photos, did) for did in coordinator.data)


class YQTLastPhotoImage(YQTEntity, ImageEntity):
    _attr_translation_key = "last_photo"
    _attr_content_type = "image/jpeg"
    _attr_entity_registry_enabled_default = False

    def __init__(self, hass: HomeAssistant, coordinator, photos, did: str) -> None:
        YQTEntity.__init__(self, coordinator, did)
        ImageEntity.__init__(self, hass)
        self._photos = photos
        self._attr_unique_id = f"{did}_last_photo"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._photos.async_add_listener(self._did, self.async_write_ha_state))
        # Only runs for enabled images, in the background so a photo problem
        # can't delay location setup.
        self._photos.async_start_loading(self._did)

    @property
    def image_last_updated(self) -> datetime | None:
        photo = self._photos.latest(self._did)
        return photo.received if photo else None

    @property
    def extra_state_attributes(self) -> dict[str, datetime] | None:
        photo = self._photos.latest(self._did)
        return {"taken": photo.taken} if photo and photo.taken else None

    async def async_image(self) -> bytes | None:
        photo = self._photos.latest(self._did)
        return photo.content if photo else None
