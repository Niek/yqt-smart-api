from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .core.protocol import YQTError
from .entity import YQTEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(YQTRequestLocationButton(coordinator, did) for did in coordinator.data)
    photos = hass.data[DOMAIN][entry.entry_id]["photos"]
    async_add_entities(YQTTakePhotoButton(coordinator, photos, did) for did in coordinator.data)


class YQTRequestLocationButton(YQTEntity, ButtonEntity):
    _attr_translation_key = "request_location"
    _attr_icon = "mdi:crosshairs-gps"

    def __init__(self, coordinator, did: str) -> None:
        super().__init__(coordinator, did)
        self._attr_unique_id = f"{did}_request_location"

    async def async_press(self) -> None:
        try:
            await self.coordinator.async_request_location(self._did)
        except YQTError as exc:
            raise HomeAssistantError(str(exc)) from exc


class YQTTakePhotoButton(YQTEntity, ButtonEntity):
    _attr_translation_key = "take_photo"
    _attr_icon = "mdi:camera"
    # Opt-in: existing button.press automations that target the watch or its
    # area must not start taking photos after an upgrade.
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, photos, did: str) -> None:
        super().__init__(coordinator, did)
        self._photos = photos
        self._attr_unique_id = f"{did}_take_photo"

    async def async_press(self) -> None:
        await self._photos.async_take_photo(self._did, self.snapshot.watch.name)
