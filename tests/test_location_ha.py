"""Location button tests using the integration's HTTP and coordinator paths."""
from __future__ import annotations

import asyncio
import errno
import importlib.util
import tempfile
import traceback
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp

from custom_components.yqt.core.async_client import YQTApiClient, YQTCommandUnconfirmed
from custom_components.yqt.core.protocol import (
    YQTAuthError,
    YQTConnectionError,
    YQTWatch,
    YQTWatchState,
    build_watch_state,
)


class LocationStateTestCase(unittest.TestCase):
    def test_battery_only_response_preserves_fix_and_source(self):
        watch = YQTWatch("watch", "internal", "g36f", "Watch", "Parent")
        previous = build_watch_state(watch, {"data": [{
            "lat": 3, "lng": 4, "positiondate": "2026-01-01 00:00:00", "datatype": "-3", "battery": 72,
        }]})
        response = {"status": "2", "data": [], "battery": "65"}
        current = build_watch_state(watch, response, previous)
        self.assertEqual(current.battery, 65)
        self.assertEqual(previous.battery, 72)
        self.assertEqual(current.last_fix, previous.last_fix)
        self.assertEqual((current.latitude, current.longitude), (3, 4))
        self.assertEqual(current.position_source, "wifi")
        initial = build_watch_state(watch, response)
        self.assertEqual(initial.battery, 65)
        self.assertIsNone(initial.position_source)
        self.assertIsNone(initial.last_fix)
        for status, value in ((2, 0), (2, -1), (2, 101), (2, "bad"), (2, None), (601, 43)):
            with self.subTest(status=status, value=value):
                result = build_watch_state(watch, {"status": status, "battery": value}, previous)
                self.assertEqual(result.battery, 72)

    def test_incomplete_position_keeps_last_fix_and_updates_battery(self):
        watch = YQTWatch("watch", "internal", "g36f", "Watch", "Parent")
        previous = YQTWatchState(watch, latitude=3, longitude=4, last_fix=datetime(2026, 1, 1, tzinfo=UTC))
        for coords in ({}, {"lat": 1}, {"lng": 2}, {"lat": "nan", "lng": 1}, {"lat": 91, "lng": 2}):
            with self.subTest(coords=coords):
                row = {"positiondate": "2026-01-02 00:00:00", "battery": "55", **coords}
                response = {"status": 1, "data": [row]}
                initial = build_watch_state(watch, response)
                self.assertIsNone(initial.last_fix)
                self.assertIsNone(initial.latitude)
                self.assertIsNone(initial.longitude)
                current = build_watch_state(watch, response, previous)
                self.assertEqual(current.last_fix, previous.last_fix)
                self.assertEqual((current.latitude, current.longitude), (3, 4))
                self.assertEqual(current.battery, 55)

    def test_single_zero_and_corrected_wifi_pairs_are_valid(self):
        watch = YQTWatch("watch", "internal", "g36f", "Watch", "Parent")
        for coords, expected in (
            ({"lat": 0, "lng": 2}, (0, 2)),
            ({"lat": 1, "lng": 0}, (1, 0)),
            ({"datatype": 3, "lat_co": 3, "lng_co": 4}, (3, 4)),
            ({"datatype": 3, "lat": 1, "lng": 2, "lat_co": 3, "lng_co": 181}, (1, 2)),
        ):
            with self.subTest(coords=coords):
                row = {"positiondate": "2026-01-02 00:00:00", **coords}
                state = build_watch_state(watch, {"status": 1, "data": [row]})
                self.assertEqual((state.latitude, state.longitude), expected)
                self.assertIsNotNone(state.last_fix)


class LocationTransportTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_during_dns_is_a_connection_failure(self):
        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        async with aiohttp.ClientSession() as session:
            client = YQTApiClient(
                session, region="europe", loginname="example", password="test", request_timeout=0.2,
            )
            client.session_id = "private-session"
            client._watches = {"watch": YQTWatch("watch", "internal", "g36f", "Watch", "Parent")}
            with (
                patch.object(session.connector, "_resolve_host", side_effect=stall) as resolve,
                self.assertRaises(YQTConnectionError) as error,
            ):
                await client.async_request_location("watch")
            resolve.assert_awaited_once()
            self.assertNotIsInstance(error.exception, YQTCommandUnconfirmed)
            self.assertIn("ConnectionTimeoutError", str(error.exception))

    async def test_both_protocols_recover_resets_but_not_connector_errors(self):
        for protocol in ("yqt", "setracker2"):
            with self.subTest(protocol=protocol):
                client = YQTApiClient(
                    MagicMock(), region="europe", loginname="example", password="test", protocol=protocol,
                )
                client.session_id = "private-session"
                client._watches = {"watch": YQTWatch("watch", "internal", "g36f", "Watch", "Parent")}
                request = client.session.request
                request.return_value.__aenter__.side_effect = [
                    aiohttp.ClientOSError(errno.ECONNRESET, "reset"),
                    aiohttp.ClientConnectorError(MagicMock(), OSError(errno.ECONNREFUSED, "refused")),
                ]
                with self.assertRaises(YQTCommandUnconfirmed):
                    await client.async_request_location("watch")
                with self.assertRaises(YQTConnectionError) as error:
                    await client.async_request_location("watch")
                self.assertNotIsInstance(error.exception, YQTCommandUnconfirmed)
                self.assertEqual(request.call_count, 2)
                self.assertFalse(request.call_args.kwargs["allow_redirects"])


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant not installed")
class LocationButtonTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import frame

        from custom_components.yqt.button import YQTRequestLocationButton
        from custom_components.yqt.coordinator import YQTDataUpdateCoordinator

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        frame.async_setup(self.hass)
        self.addAsyncCleanup(self.hass.async_stop)
        self.watch = YQTWatch("watch", "internal", "g36f", "Watch", "Parent")
        self.client = YQTApiClient(
            MagicMock(), region="europe", loginname="example", password="test", protocol="setracker2",
        )
        self.client.session_id = "private-session"
        self.client._watches = {self.watch.did: self.watch}
        self.request = self.client.session.request
        self.response = self.request.return_value.__aenter__.return_value
        self.response.status = 200
        self.response.text = AsyncMock(return_value='{"code":200}')
        self.coordinator = YQTDataUpdateCoordinator(self.hass, self.client)
        self.old = YQTWatchState(self.watch, latitude=3, longitude=4, last_fix=datetime.now(UTC) - timedelta(hours=1))
        self.coordinator.data = {self.watch.did: self.old}
        self.button = YQTRequestLocationButton(self.coordinator, self.watch.did)
        self.readback = self.enterContext(patch.object(self.client, "async_find_last_position"))
        self.dismiss = self.enterContext(patch("custom_components.yqt.coordinator.persistent_notification.async_dismiss"))
        self.later = self.enterContext(patch("custom_components.yqt.coordinator.async_call_later"))
        self.sleep = self.enterContext(patch("custom_components.yqt.coordinator.sleep", new_callable=AsyncMock))

        self.started = self.enterContext(patch("custom_components.yqt.core.async_client.monotonic", return_value=100))
        self.now = self.enterContext(patch("custom_components.yqt.coordinator.monotonic", return_value=100))
        self.readback.return_value = self.position()

    @staticmethod
    def position(offset=0):
        timestamp = datetime.now(UTC) + timedelta(seconds=offset)
        return {"status": 1, "data": [{"positiondate": timestamp.strftime("%Y-%m-%d %H:%M:%S"), "lat": 1, "lng": 2}]}

    async def test_lost_ack_recovers_from_fresh_fix_without_resending(self):
        for error in (TimeoutError(), aiohttp.ServerDisconnectedError(), aiohttp.ClientPayloadError()):
            with self.subTest(error=type(error).__name__):
                self.coordinator.data = {self.watch.did: self.old}
                self.response.text.side_effect = error
                self.now.return_value = 121
                await self.button.async_press()
                self.sleep.assert_awaited_once_with(0)
                self.request.assert_called_once()
                self.readback.assert_awaited_once_with(self.watch)
                self.assertGreater(self.coordinator.data[self.watch.did].last_fix, self.old.last_fix)
                self.dismiss.assert_called_once()
                self.later.assert_not_called()
                for mock in (self.request, self.sleep, self.readback, self.dismiss):
                    mock.reset_mock()

    async def test_unconfirmed_after_three_stale_or_failed_checks(self):
        from homeassistant.exceptions import HomeAssistantError

        self.response.text.side_effect = TimeoutError()
        self.now.side_effect = [100, 100, 121, 136]
        self.readback.side_effect = [self.position(-60), YQTConnectionError("failed"), {"data": []}]
        with self.assertRaisesRegex(HomeAssistantError, "could not be confirmed"):
            await self.button.async_press()
        self.assertEqual(self.sleep.await_args_list, [call(20), call(14), call(14)])
        self.assertEqual(self.readback.await_count, 3)
        self.assertIs(self.coordinator.data[self.watch.did], self.old)
        self.request.assert_called_once()
        self.dismiss.assert_not_called()

    async def test_tcp_reset_late_fix_and_clock_skew(self):
        self.request.return_value.__aenter__.side_effect = aiohttp.ClientOSError(errno.ECONNRESET, "reset")
        self.readback.side_effect = [self.position(-60), {"data": []}, self.position(-5)]
        self.now.side_effect = [103, 103, 120, 135]
        self.coordinator.data["other"] = self.old
        listener = MagicMock()
        unsubscribe = self.coordinator.async_add_listener(listener)
        try:
            with patch.object(self.coordinator, "async_set_updated_data") as reset_poll:
                await self.button.async_press()
            reset_poll.assert_not_called()
            listener.assert_called_once()
        finally:
            unsubscribe()
        self.assertEqual(self.sleep.await_args_list, [call(17), call(15), call(15)])
        self.assertEqual(self.readback.await_count, 3)
        self.assertIs(self.coordinator.data["other"], self.old)
        self.request.assert_called_once()

    async def test_clock_skew_does_not_allow_unchanged_fix(self):
        from homeassistant.exceptions import HomeAssistantError

        self.old.last_fix = datetime.now(UTC) - timedelta(seconds=5)
        self.readback.return_value = self.position(-6)
        self.response.text.side_effect = TimeoutError()
        with self.assertRaisesRegex(HomeAssistantError, "could not be confirmed"):
            await self.button.async_press()
        self.assertEqual(self.readback.await_count, 3)

    async def test_fresh_fix_from_regular_poll_skips_extra_read(self):
        self.response.text.side_effect = TimeoutError()
        fresh = YQTWatchState(self.watch, latitude=1, longitude=2, last_fix=datetime.now(UTC))

        async def regular_poll(_delay):
            self.coordinator.async_set_updated_data({self.watch.did: fresh})

        self.sleep.side_effect = regular_poll
        await self.button.async_press()
        self.readback.assert_not_awaited()
        self.dismiss.assert_called_once()

    async def test_missing_coordinates_do_not_replace_last_good_fix(self):
        from homeassistant.exceptions import HomeAssistantError

        self.response.text.side_effect = TimeoutError()
        timestamp = self.position()["data"][0]["positiondate"]
        self.readback.side_effect = [
            {"status": 1, "data": [{"positiondate": timestamp, **coords}]}
            for coords in ({}, {"lat": 1}, {"lng": 2})
        ]
        with self.assertRaisesRegex(HomeAssistantError, "could not be confirmed"):
            await self.button.async_press()
        self.assertEqual(self.readback.await_count, 3)
        self.assertIs(self.coordinator.data[self.watch.did], self.old)
        self.dismiss.assert_not_called()
        self.request.assert_called_once()

    async def test_incomplete_poll_does_not_prevent_later_valid_fix(self):
        self.response.text.side_effect = TimeoutError()
        incomplete = YQTWatchState(self.watch, last_fix=datetime.now(UTC), latitude=1)

        async def regular_poll(_delay):
            self.coordinator.async_set_updated_data({self.watch.did: incomplete})

        self.sleep.side_effect = regular_poll
        self.readback.side_effect = [self.position(-60), self.position()]
        await self.button.async_press()
        self.assertEqual(self.readback.await_count, 2)
        self.assertEqual(self.coordinator.data[self.watch.did].longitude, 2)
        self.request.assert_called_once()

    async def test_ambiguous_gateway_and_unreadable_responses(self):
        for status, body in ((502, ""), (504, ""), (200, "{}"), (200, '{"code":'), (200, '{"encryptData":"broken"}')):
            with self.subTest(status=status, body=body):
                self.coordinator.data = {self.watch.did: self.old}
                self.response.status = status
                self.response.text.return_value = body
                await self.button.async_press()
                self.request.assert_called_once()
                self.readback.assert_awaited_once()
                self.request.reset_mock()
                self.readback.reset_mock()

    async def test_explicit_http_failure_never_replays_or_checks_position(self):
        from homeassistant.exceptions import HomeAssistantError

        for status in (307, 400, 429, 500):
            with self.subTest(status=status):
                self.response.status = status
                self.response.text.return_value = "Failed /app/private-session"
                with self.assertRaisesRegex(HomeAssistantError, f"HTTP {status}") as error:
                    await self.button.async_press()
                self.assertNotIn("private-session", str(error.exception))
                self.request.assert_called_once()
                self.readback.assert_not_awaited()
                self.request.reset_mock()

    async def test_overlapping_presses_share_one_command_even_if_a_waiter_cancels(self):
        self.response.text.side_effect = TimeoutError()
        started = asyncio.Event()
        resume = asyncio.Event()

        async def pause(_delay):
            started.set()
            await resume.wait()

        self.sleep.side_effect = pause
        first = asyncio.create_task(self.button.async_press())
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(self.button.async_press())
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        resume.set()
        await second
        self.request.assert_called_once()
        self.readback.assert_awaited_once()
        self.assertFalse(self.coordinator._location_requests)

    async def test_unload_stops_checks_and_reports_error_to_each_caller(self):
        from homeassistant.exceptions import HomeAssistantError

        self.response.text.side_effect = TimeoutError()
        waiting = asyncio.Event()

        async def pause(_delay):
            waiting.set()
            await asyncio.Event().wait()

        self.sleep.side_effect = pause
        first = asyncio.create_task(self.button.async_press())
        await asyncio.wait_for(waiting.wait(), 2)
        second = asyncio.create_task(self.button.async_press())
        await asyncio.sleep(0)
        self.coordinator.async_cancel_delayed_refresh()
        results = await asyncio.gather(first, second, return_exceptions=True)
        for result in results:
            self.assertIsInstance(result, HomeAssistantError)
            self.assertIn("unloaded", str(result))
        self.assertFalse(self.coordinator._location_requests)
        self.request.assert_called_once()
        self.readback.assert_not_awaited()
        self.dismiss.assert_not_called()

    async def test_expired_session_then_lost_response_uses_second_attempt_time(self):
        self.response.text.side_effect = ['{"status":607}', TimeoutError()]
        self.started.side_effect = [70, 100]
        self.now.return_value = 103
        with patch.object(self.client, "_async_reauthenticate") as login:
            await self.button.async_press()
        login.assert_awaited_once()
        self.sleep.assert_awaited_once_with(17)
        self.assertEqual(self.request.call_count, 2)
        self.readback.assert_awaited_once()

    async def test_auth_failure_during_recovery_stops_checks(self):
        from homeassistant.exceptions import ConfigEntryAuthFailed

        self.response.text.side_effect = TimeoutError()
        self.readback.side_effect = YQTAuthError("denied")
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.button.async_press()
        self.readback.assert_awaited_once()
        self.dismiss.assert_not_called()

    async def test_login_timeout_is_not_a_lost_command_response(self):
        from homeassistant.exceptions import HomeAssistantError

        self.client.session_id = None
        self.response.text.side_effect = TimeoutError()
        with self.assertRaisesRegex(HomeAssistantError, "v2_new_userLogin2"):
            await self.button.async_press()
        self.readback.assert_not_awaited()
        self.later.assert_not_called()

    async def test_http_auth_failure_does_not_trigger_readback(self):
        from homeassistant.exceptions import ConfigEntryAuthFailed

        self.response.status = 401
        self.response.text.return_value = "Unauthorized"
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.button.async_press()
        self.readback.assert_not_awaited()
        self.later.assert_not_called()

    async def test_offline_response_preserves_notification(self):
        self.response.text.return_value = '{"code":601}'
        with patch("custom_components.yqt.coordinator.persistent_notification.async_create") as create:
            await self.button.async_press()
        create.assert_called_once()
        self.dismiss.assert_not_called()
        self.readback.assert_not_awaited()
        self.later.assert_not_called()

    async def test_connection_failure_before_send_does_not_trigger_readback(self):
        from homeassistant.exceptions import HomeAssistantError

        self.request.return_value.__aenter__.side_effect = aiohttp.ConnectionTimeoutError("timeout on /app/private-session")
        with self.assertRaises(HomeAssistantError) as error:
            await self.button.async_press()
        self.assertNotIn("private-session", "".join(traceback.format_exception(error.exception)))
        self.assertEqual(self.request.call_args.kwargs["timeout"].connect, 5)
        self.request.assert_called_once()
        self.readback.assert_not_awaited()
        self.dismiss.assert_not_called()

    async def test_explicit_rejection_does_not_trigger_readback(self):
        from homeassistant.exceptions import HomeAssistantError

        self.response.text.return_value = '{"code":400,"message":"invalid command"}'
        with self.assertRaisesRegex(HomeAssistantError, "invalid command"):
            await self.button.async_press()
        self.readback.assert_not_awaited()
        self.dismiss.assert_not_called()

    async def test_ack_schedules_normal_refresh(self):
        await self.button.async_press()
        self.later.assert_called_once()
        self.assertEqual(self.later.call_args.args[1], 20)
        self.readback.assert_not_awaited()
        self.dismiss.assert_called_once()

    async def test_push_refreshes_only_the_notified_watch_and_cancels_fallback(self):
        await self.button.async_press()
        other = YQTWatch("other", "other-internal", "g36f", "Other", "Parent")
        self.coordinator.data["other"] = other_state = YQTWatchState(other)
        with (
            patch.object(self.coordinator, "async_update_listeners") as notify,
            patch.object(self.coordinator, "async_set_updated_data") as reset_poll,
        ):
            await self.coordinator.async_location_notification("unknown")
            await self.coordinator.async_location_notification("watch")
            await self.coordinator.async_location_notification("watch")
        self.readback.assert_awaited_once_with(self.watch)
        self.assertIs(self.coordinator.data["other"], other_state)
        self.assertGreater(self.coordinator.data["watch"].last_fix, self.old.last_fix)
        notify.assert_called_once()
        reset_poll.assert_not_called()
        self.later.return_value.assert_called_once()
        self.request.assert_called_once()

    async def test_battery_only_push_read_updates_sensor_and_keeps_fallback(self):
        from custom_components.yqt.sensor import YQTBatterySensor

        sensor = YQTBatterySensor(self.coordinator, "watch")
        await self.button.async_press()
        self.readback.return_value = {"status": 2, "data": [], "battery": 65}
        with patch.object(self.coordinator, "async_update_listeners") as notify:
            await self.coordinator.async_location_notification("watch")
            self.now.return_value = 104
            await self.coordinator.async_location_notification("watch")
        notify.assert_called_once()
        self.assertEqual(sensor.native_value, 65)
        self.assertEqual(self.coordinator.data["watch"].last_fix, self.old.last_fix)
        self.later.return_value.assert_not_called()
        self.assertIn("watch", self.coordinator._delayed_refreshes)

    async def test_stale_invalid_and_failed_push_reads_leave_fallback_active(self):
        await self.button.async_press()
        self.readback.side_effect = [self.position(-90), {"data": []}, YQTConnectionError("failed"), TimeoutError()]
        for t in (100, 104, 108, 112):
            self.now.return_value = t
            await self.coordinator.async_location_notification("watch")
        self.assertEqual(self.readback.await_count, 4)
        self.assertIs(self.coordinator.data["watch"], self.old)
        self.later.return_value.assert_not_called()
        with patch.object(self.coordinator, "async_request_refresh") as refresh:
            self.later.call_args.args[2](datetime.now(UTC))
            await self.hass.async_block_till_done()
            refresh.assert_awaited_once()
        self.request.assert_called_once()

    def add_other_watch(self):
        other = YQTWatch("other", "other-internal", "g36f", "Other", "Parent")
        self.client._watches["other"] = other
        self.coordinator.data["other"] = YQTWatchState(other)
        return other

    async def test_push_does_not_cancel_another_watch_fallback(self):
        other = self.add_other_watch()
        first, second = MagicMock(), MagicMock()
        self.later.side_effect = [first, second]
        await self.button.async_press()
        await self.coordinator.async_request_location("other")
        await self.coordinator.async_location_notification("watch")
        first.assert_called_once()
        second.assert_not_called()
        await self.coordinator.async_location_notification("other")
        second.assert_called_once()
        self.assertEqual(self.readback.await_args_list, [call(self.watch), call(other)])

    async def test_staggered_watches_each_get_a_full_twenty_second_fallback(self):
        self.add_other_watch()
        await self.button.async_press()
        self.now.return_value += 19
        await self.coordinator.async_request_location("other")
        self.assertEqual([args.args[1] for args in self.later.call_args_list], [20, 20])
        with patch.object(self.coordinator, "async_request_refresh") as refresh:
            for count, timer in enumerate(self.later.call_args_list, 1):
                timer.args[2](datetime.now(UTC))
                await self.hass.async_block_till_done()
                self.assertEqual(refresh.await_count, count)
        self.assertEqual(self.request.call_count, 2)

    async def test_repeat_ack_replaces_only_its_timer_and_unload_cancels_both(self):
        self.add_other_watch()
        first, other, replacement = MagicMock(), MagicMock(), MagicMock()
        self.later.side_effect = [first, other, replacement]
        await self.button.async_press()
        await self.coordinator.async_request_location("other")
        await self.button.async_press()
        first.assert_called_once()
        other.assert_not_called()
        replacement.assert_not_called()
        self.coordinator.async_cancel_delayed_refresh()
        first.assert_called_once()
        other.assert_called_once()
        replacement.assert_called_once()

    async def test_failed_repeat_command_preserves_pending_fallback(self):
        from homeassistant.exceptions import HomeAssistantError

        await self.button.async_press()
        self.response.text.return_value = '{"code":400,"message":"invalid command"}'
        with self.assertRaises(HomeAssistantError):
            await self.button.async_press()
        self.later.assert_called_once()
        self.later.return_value.assert_not_called()

    async def start_earlier_push_read(self):
        """Hold a read whose result is newer than the cache but predates the press."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def old_read(_watch):
            started.set()
            await release.wait()
            return self.position(-12)

        self.readback.side_effect = old_read
        earlier = asyncio.create_task(self.coordinator.async_location_notification("watch"))
        await asyncio.wait_for(started.wait(), 2)
        return earlier, release

    async def test_pre_command_push_read_cannot_cancel_new_fallback(self):
        earlier, release = await self.start_earlier_push_read()
        await self.button.async_press()
        release.set()
        await earlier
        self.later.assert_called_once()
        self.later.return_value.assert_not_called()
        # A real message for the new command must bypass the older duplicate window.
        self.readback.side_effect = None
        await self.coordinator.async_location_notification("watch")
        self.later.return_value.assert_called_once()
        self.assertEqual(self.readback.await_count, 2)

    async def test_pre_command_push_finishing_before_ack_still_schedules_fallback(self):
        earlier, release = await self.start_earlier_push_read()

        async def acknowledge():
            release.set()
            await earlier
            return '{"code":200}'

        self.response.text.side_effect = acknowledge
        await self.button.async_press()
        self.later.assert_called_once()
        self.later.return_value.assert_not_called()

    async def test_push_before_ack_does_not_trigger_another_read(self):
        async def early_fix():
            await self.coordinator.async_location_notification("watch")
            return '{"code":200}'

        self.response.text.side_effect = early_fix
        await self.button.async_press()
        self.later.assert_not_called()
        self.readback.assert_awaited_once_with(self.watch)
        self.request.assert_called_once()

    async def test_push_during_lost_ack_recovery_does_not_repeat_command(self):
        self.response.text.side_effect = TimeoutError()

        async def during_wait(_delay):
            await self.coordinator.async_location_notification("watch")

        self.sleep.side_effect = during_wait
        await self.button.async_press()
        self.readback.assert_awaited_once_with(self.watch)
        self.request.assert_called_once()
        self.later.assert_not_called()
