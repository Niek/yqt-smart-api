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
    DND_POLL_INTERVAL,
    DOMAIN,
    LOCATION_CHECK_DELAYS,
    LOCATION_CHECK_TIMEOUT,
    LOCATION_CLOCK_SKEW,
    POLL_INTERVAL,
    REQUEST_LOCATION_REFRESH_DELAY,
)
from .core.async_client import YQTApiClient, YQTCommandUnconfirmed
from .core.protocol import (
    DEVICE_OFFLINE_STATUS,
    DndPeriod,
    YQTAuthError,
    YQTError,
    YQTResponseError,
    YQTWatchState,
    build_watch_state,
    extract_dnd_periods,
    supports_dnd_schedule,
    valid_coordinates,
)

_LOGGER = logging.getLogger(__name__)


class YQTDataUpdateCoordinator(DataUpdateCoordinator[dict[str, YQTWatchState]]):
    def __init__(self, hass: HomeAssistant, client: YQTApiClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=POLL_INTERVAL,
        )
        self.client = client
        self._delayed_refresh_unsub: CALLBACK_TYPE | None = None
        self._location_requests: dict[str, asyncio.Task[None]] = {}
        self._position_lock = asyncio.Lock()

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
        previous = self.data.get(did)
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
            self._async_schedule_delayed_refresh()

        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{did}_offline")

    async def _async_wait_for_fix(self, did: str, previous: YQTWatchState | None, started: float) -> bool:
        """Look for a new position without repeating a possibly delivered D3."""
        # Use the actual command attempt, excluding time spent reauthenticating.
        sent_at = datetime.now(UTC) - timedelta(seconds=monotonic() - started)
        earliest = sent_at.replace(microsecond=0) - LOCATION_CLOCK_SKEW
        baseline = previous.last_fix if previous and valid_coordinates(previous.latitude, previous.longitude) else None

        def fresh(state: YQTWatchState | None) -> bool:
            return (
                state is not None
                and valid_coordinates(state.latitude, state.longitude)
                and state.last_fix is not None
                and state.last_fix >= earliest
                and (baseline is None or state.last_fix > baseline)
            )

        for delay in LOCATION_CHECK_DELAYS:
            await sleep(max(0, started + delay - monotonic()))
            # A regular poll may already have delivered a fix during the wait.
            if fresh(self.data.get(did)):
                return True
            try:
                async with asyncio.timeout(LOCATION_CHECK_TIMEOUT), self._position_lock:
                    state = self.data.get(did)
                    if state is None:
                        return False
                    if fresh(state):
                        return True
                    response = await self.client.async_find_last_position(state.watch)
                    updated = build_watch_state(state.watch, response, state)
                    if fresh(updated):
                        # A single-watch update must not postpone the regular
                        # poll for every other watch on the account.
                        self.data = {**self.data, did: updated}
                        self.async_update_listeners()
                        return True
            except YQTAuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except (TimeoutError, YQTError) as exc:
                _LOGGER.debug("Could not check for a new position: %s", type(exc).__name__)
        return fresh(self.data.get(did))

    @callback
    def async_cancel_delayed_refresh(self) -> None:
        """Cancel scheduled and in-flight location work on entry unload."""
        for task in self._location_requests.values():
            task.cancel()
        self._location_requests.clear()
        if self._delayed_refresh_unsub is not None:
            self._delayed_refresh_unsub()
            self._delayed_refresh_unsub = None

    @callback
    def _async_schedule_delayed_refresh(self) -> None:
        if self._delayed_refresh_unsub is not None:
            return

        self._delayed_refresh_unsub = async_call_later(
            self.hass,
            REQUEST_LOCATION_REFRESH_DELAY,
            self._async_handle_delayed_refresh,
        )

    @callback
    def _async_handle_delayed_refresh(self, _now) -> None:
        self._delayed_refresh_unsub = None
        self.hass.async_create_task(self.async_request_refresh())


class YQTDndSettingsCoordinator(DataUpdateCoordinator[dict[str, list[DndPeriod] | None]]):
    """Poll settings independently so failures do not interrupt location updates."""

    def __init__(self, hass: HomeAssistant, client: YQTApiClient, main_coordinator: YQTDataUpdateCoordinator) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_dnd_settings",
            update_interval=DND_POLL_INTERVAL,
        )
        self.client = client
        self._main_coordinator = main_coordinator

    async def _async_update_data(self) -> dict[str, list[DndPeriod] | None]:
        results: dict[str, list[DndPeriod] | None] = {}
        for did, state in self._main_coordinator.data.items():
            if not supports_dnd_schedule(state.watch.config):
                continue
            try:
                results[did] = extract_dnd_periods(await self.client.async_find_set_info(did))
            except YQTAuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except YQTError as exc:
                _LOGGER.debug("find_set_info failed for %s: %s", did, exc)
        return results
