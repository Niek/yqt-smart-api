from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from datetime import UTC, datetime, timedelta
from time import monotonic

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    LOCATION_CHECK_DELAYS,
    LOCATION_CHECK_TIMEOUT,
    LOCATION_CLOCK_SKEW,
    POLL_INTERVAL,
    REQUEST_LOCATION_REFRESH_DELAY,
    SETTINGS_POLL_INTERVAL,
)
from .core.async_client import YQTApiClient, YQTCommandUnconfirmed
from .core.protocol import (
    DEVICE_OFFLINE_STATUS,
    YQTAuthError,
    YQTError,
    YQTResponseError,
    YQTWatchSettings,
    YQTWatchState,
    build_watch_state,
    extract_watch_settings,
    supports_dnd_schedule,
    valid_coordinates,
)

_LOGGER = logging.getLogger(__name__)


def _fresh_fix(state: YQTWatchState | None, previous: YQTWatchState | None, earliest: datetime) -> bool:
    baseline = previous.last_fix if previous and valid_coordinates(previous.latitude, previous.longitude) else None
    return (
        state is not None
        and valid_coordinates(state.latitude, state.longitude)
        and state.last_fix is not None
        and state.last_fix >= earliest
        and (baseline is None or state.last_fix > baseline)
    )


class YQTDataUpdateCoordinator(DataUpdateCoordinator[dict[str, YQTWatchState]]):
    def __init__(self, hass: HomeAssistant, client: YQTApiClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=POLL_INTERVAL,
        )
        self.client = client
        self._delayed_refreshes: dict[str, CALLBACK_TYPE] = {}
        self._location_requests: dict[str, asyncio.Task[None]] = {}
        self._position_lock = asyncio.Lock()
        self._location_generation: dict[str, int] = {}
        self._last_notification: dict[str, float] = {}

    async def _async_update_data(self) -> dict[str, YQTWatchState]:
        try:
            async with self._position_lock:
                return await self.client.async_refresh_watch_states(self.data)
        except YQTAuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except YQTError as exc:
            raise UpdateFailed(str(exc)) from exc

    async def async_request_location(self, did: str) -> None:
        """Share a pending command and its readback across presses of this watch."""
        task = self._location_requests.get(did)
        if task is None or task.done():
            task = self.hass.async_create_task(self._async_request_location(did), eager_start=False)
            self._location_requests[did] = task
            task.add_done_callback(lambda done: self._location_finished(did, done))
        # A caller cancelling its wait must not cancel another caller's request.
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Unload cancels the shared task, but the service caller still needs
            # a reply. Preserve cancellation originating from the caller itself.
            caller = asyncio.current_task()
            if task.cancelled() and not (caller and caller.cancelling()):
                raise UpdateFailed("Location request stopped because YQT Smart was unloaded.") from None
            raise

    @callback
    def _location_finished(self, did: str, task: asyncio.Task[None]) -> None:
        if self._location_requests.get(did) is task:
            del self._location_requests[did]

    async def _async_request_location(self, did: str) -> None:
        # A new command invalidates earlier reads and starts a new duplicate window.
        self._location_generation[did] = self._location_generation.get(did, 0) + 1
        self._last_notification.pop(did, None)
        previous = self.data.get(did)
        earliest = datetime.now(UTC).replace(microsecond=0) - LOCATION_CLOCK_SKEW
        try:
            await self.client.async_request_location(did)
        except YQTCommandUnconfirmed as exc:
            if not await self._async_wait_for_fix(did, previous, exc.started):
                raise UpdateFailed(
                    "Location request could not be confirmed. Check Last fix after the next poll before retrying."
                ) from exc
        except YQTAuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except YQTResponseError as exc:
            if exc.status == DEVICE_OFFLINE_STATUS:
                persistent_notification.async_create(
                    self.hass,
                    exc.message,
                    f"{self.data[did].watch.name} is offline",
                    f"{DOMAIN}_{did}_offline",
                )
                return
            raise UpdateFailed(str(exc)) from exc
        except YQTError as exc:
            raise UpdateFailed(str(exc)) from exc
        else:
            # A notification can race the command acknowledgement.
            self._cancel_refresh(did)
            if not _fresh_fix(self.data.get(did), previous, earliest):
                self._async_schedule_delayed_refresh(did)

        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{did}_offline")

    async def _async_wait_for_fix(self, did: str, previous: YQTWatchState | None, started: float) -> bool:
        """Look for a new position without repeating a possibly delivered D3."""
        # Use the actual command attempt, excluding time spent reauthenticating.
        sent_at = datetime.now(UTC) - timedelta(seconds=monotonic() - started)
        earliest = sent_at.replace(microsecond=0) - LOCATION_CLOCK_SKEW

        for delay in LOCATION_CHECK_DELAYS:
            await sleep(max(0, started + delay - monotonic()))
            if _fresh_fix(self.data.get(did), previous, earliest):
                return True
            try:
                if await self._async_read_fix(did, previous, earliest):
                    return True
            except YQTAuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except (TimeoutError, YQTError) as exc:
                _LOGGER.debug("Could not check for a new position: %s", type(exc).__name__)
        return _fresh_fix(self.data.get(did), previous, earliest)

    async def _async_read_fix(self, did: str, previous: YQTWatchState | None, earliest: datetime) -> bool:
        """Publish battery-only updates without confirming a location request."""
        generation = self._location_generation.get(did)
        async with asyncio.timeout(LOCATION_CHECK_TIMEOUT), self._position_lock:
            state = self.data.get(did)
            if state is None or generation != self._location_generation.get(did):
                return False
            if _fresh_fix(state, previous, earliest):
                return True
            response = await self.client.async_find_last_position(state.watch)
            # Publishing an older read could suppress the new command's fallback
            # even if the acknowledgement hasn't arrived yet.
            if generation != self._location_generation.get(did):
                return False
            updated = build_watch_state(state.watch, response, state)
            fresh = _fresh_fix(updated, previous, earliest)
            battery_only = updated.last_poll_status == 2 and not response.get("data") and updated.battery != state.battery
            if not fresh and not battery_only:
                return False
            # A targeted read must not reset the poll interval for other watches.
            self.data = {**self.data, did: updated}
            self.async_update_listeners()
            return fresh

    async def async_location_notification(self, did: str) -> None:
        """Treat a push as a hint and keep the fallback until HTTP confirms a fix."""
        previous = self.data.get(did)
        if previous is None:
            return
        now = monotonic()
        if did in self._last_notification and now - self._last_notification[did] < 3:
            return
        self._last_notification[did] = now
        earliest = datetime.now(UTC).replace(microsecond=0) - LOCATION_CLOCK_SKEW
        try:
            if not await self._async_read_fix(did, previous, earliest):
                return
        except (TimeoutError, YQTError) as exc:
            _LOGGER.debug("Could not refresh a notified position: %s", type(exc).__name__)
            return
        self._cancel_refresh(did)

    @callback
    def _cancel_refresh(self, did: str) -> None:
        if (cancel := self._delayed_refreshes.pop(did, None)) is not None:
            cancel()

    @callback
    def async_cancel_delayed_refresh(self) -> None:
        """Cancel scheduled and in-flight location work on entry unload."""
        for task in self._location_requests.values():
            task.cancel()
        self._location_requests.clear()
        for cancel in self._delayed_refreshes.values():
            cancel()
        self._delayed_refreshes.clear()

    @callback
    def _async_schedule_delayed_refresh(self, did: str) -> None:
        @callback
        def refresh(_now: datetime) -> None:
            self._delayed_refreshes.pop(did, None)
            self.hass.async_create_task(self.async_request_refresh())

        self._delayed_refreshes[did] = async_call_later(self.hass, REQUEST_LOCATION_REFRESH_DELAY, refresh)


class YQTSettingsCoordinator(DataUpdateCoordinator[dict[str, YQTWatchSettings]]):
    """Poll settings independently so failures do not interrupt location updates."""

    def __init__(self, hass: HomeAssistant, client: YQTApiClient, main_coordinator: YQTDataUpdateCoordinator) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_settings",
            update_interval=SETTINGS_POLL_INTERVAL,
        )
        self.client = client
        self._main_coordinator = main_coordinator

    async def _async_update_data(self) -> dict[str, YQTWatchSettings]:
        results: dict[str, YQTWatchSettings] = {}
        for did, state in self._main_coordinator.data.items():
            if not supports_dnd_schedule(state.watch.config):
                continue
            try:
                results[did] = extract_watch_settings(await self.client.async_find_set_info(did))
            except YQTAuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except YQTError as exc:
                _LOGGER.debug("find_set_info failed for %s: %s", did, exc)
        return results
