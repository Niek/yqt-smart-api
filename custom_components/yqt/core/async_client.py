from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from urllib.parse import urljoin

import aiohttp

from .protocol import (
    DEFAULT_APP_ID,
    DEFAULT_CLIENT_FLAG,
    DEFAULT_CLIENT_VERSION,
    DEFAULT_IS_IPHONE,
    DEFAULT_LANGUAGE,
    DEFAULT_SIGN_FLAG,
    DEVICE_OFFLINE_MESSAGE,
    DEVICE_OFFLINE_STATUS,
    NOTICE_PATH,
    REGIONS,
    SUCCESS_STATUSES,
    DndPeriod,
    YQTAuthError,
    YQTConnectionError,
    YQTError,
    YQTResponseError,
    YQTWatch,
    YQTWatchState,
    build_watch_index,
    build_watch_state,
    coerce_int,
    compute_sign,
    dnd_schedule_fields,
    force_new_password,
    is_login_timeout_response,
    notice_params,
    photo_wall_filename,
    supports_dnd_schedule,
)
from .setracker2 import SeTracker2Transport
from .transport import (
    ENCRYPT_INDEX_HEADER,
    create_ssl_context,
    decrypt_response,
    encrypt_request,
    password_params,
)

# YQT SMART 1.1.5 uses a five-second connection timeout for login.
CONNECT_TIMEOUT = 5
LOGIN_CONNECT_ATTEMPTS = 3
SEND_ORDER_PATH = "/S10APP/v2_sendOrder"
MAX_PHOTO_BYTES = 10 * 1024**2
PHOTO_CHUNK_BYTES = 64 * 1024


class YQTCommandUnconfirmed(YQTConnectionError):
    """The watch may have received the command despite a lost response."""

    def __init__(self, started: float) -> None:
        super().__init__("No acknowledgement received for the watch command")
        self.started = started


class YQTPhotoTooLarge(YQTError):
    """The picture exceeds the download limit, so retrying can't help."""


class YQTApiClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        region: str,
        loginname: str,
        password: str,
        language: str = DEFAULT_LANGUAGE,
        request_timeout: float = 20.0,
        protocol: str = "yqt",
    ) -> None:
        if region not in REGIONS:
            choices = ", ".join(sorted(REGIONS))
            raise ValueError(f"unknown region {region!r}; choose one of: {choices}")

        self.session = session
        self.region = REGIONS[region]

        if protocol not in {"yqt", "setracker2"}:
            raise ValueError("Unknown API protocol")

        self._setracker2 = (
            SeTracker2Transport()
            if protocol == "setracker2"
            else None
        )

        if self._setracker2 is not None:
            self.region = replace(
                self.region,
                base_url=f"https://{region}.myaqsh.com:9401",
            )
        self.loginname = loginname
        self.password = password
        self.language = language
        self.request_timeout = request_timeout
        self.ssl_context = None

        self.session_id: str | None = None
        self.user_id: int | None = None
        self._watches: dict[str, YQTWatch] = {}
        self._session_lock = asyncio.Lock()
        self._force_new_password = False
        self.location_push_enabled = False

    @property
    def watches(self) -> dict[str, YQTWatch]:
        return dict(self._watches)

    async def async_refresh_watch_states(
        self,
        previous: dict[str, YQTWatchState] | None = None,
    ) -> dict[str, YQTWatchState]:
        async with self._session_lock:
            if not self.session_id or self._setracker2:
                await self._async_reauthenticate()
            else:
                try:
                    await self._async_refresh_devices()
                except YQTResponseError as exc:
                    if not is_login_timeout_response(exc.payload):
                        raise
                    await self._async_reauthenticate()
            if not self._watches:
                self.session_id = None
                raise YQTResponseError(None, "login succeeded but no watches were discovered", {})

        previous = previous or {}
        states: dict[str, YQTWatchState] = {}
        for did in self._watches:
            # An earlier read can renew the session and replace the watch list.
            if did not in self._watches:
                continue
            watch = self._watches[did]
            try:
                response = await self.async_find_last_position(watch)
            except YQTAuthError:
                raise
            except YQTResponseError as exc:
                if is_login_timeout_response(exc.payload):
                    raise
                response = exc.payload
            except YQTError as exc:
                response = {"status": -1, "message": str(exc), "data": []}
            if did in self._watches:
                states[did] = build_watch_state(self._watches[did], response, previous.get(did))
        return states

    async def async_bind_receiver(self, receiver_id: str, token: str, *, enabled: bool) -> None:
        """Register this installation independently of the phone's receiver."""
        params = {
            "userId": self.loginname,
            "userNick": self.loginname,
            "appId": DEFAULT_APP_ID,
            "pushType": "mqtt",
            "platform": 1,
            "softToken": token,
            "deviceToken": token,
            "imei": receiver_id,
            "push_open": int(enabled),
            "language": self.language,
            "version": DEFAULT_CLIENT_VERSION,
        }

        async def send() -> dict[str, Any]:
            return await self._request_json("POST", "/S10APP/bindUser", data=self._signed_params(params))

        sid = self.session_id
        response = await send()
        if is_login_timeout_response(response):
            await self._async_renew_session(sid)
            response = await send()
        self._ensure_status(response, {1})

    async def async_request_location(self, did: str) -> dict[str, Any]:
        async def send(watch: YQTWatch) -> dict[str, Any]:
            if not watch.model:
                raise YQTError(f"device model is required for {did}")
            return await self._async_send_order(
                f"test?dev_id={watch.did}&com=D3&dev_model={watch.model}",
                locate_push=self.location_push_enabled and self._setracker2 is None,
            )

        watch = await self._async_ensure_watch(did)
        response = await self._async_watch_request(watch, send)
        self._ensure_command_success(response)
        return response

    async def async_take_photo(self, did: str) -> None:
        """Ask the watch to take a picture with its default camera (D75)."""

        async def send(watch: YQTWatch) -> dict[str, Any]:
            return await self._async_send_order(f"test?dev_id={watch.did}&com=D75")

        await self._async_photo_request("photo command", did, send, check=self._ensure_command_success)

    async def async_list_photos(self, did: str) -> list[dict[str, Any]]:
        """Return Photo Wall rows (id, type, path, createtime), newest first.

        Raise instead of guessing when the gallery can't be read reliably, so a
        caller never mistakes a malformed response for an empty gallery.
        """

        async def send(watch: YQTWatch) -> dict[str, Any]:
            return await self._request_json(
                "GET",
                self._session_path("/S10APP/v2_findPictrueDoorInfo"),
                params=self._signed_params({"language": self.language, "did": watch.did, "max_id": 0}),
            )

        response = await self._async_photo_request("photo list", did, send)
        status = coerce_int(response.get("status"))
        rows = response.get("data")
        if status in {2, 3} and rows is None:
            return []
        if status not in SUCCESS_STATUSES | {2, 3}:
            raise YQTResponseError(status, "photo list failed", {})
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or coerce_int(row.get("id")) is None for row in rows
        ):
            raise YQTResponseError(status, "photo list is malformed", {})
        return sorted(rows, key=lambda row: coerce_int(row["id"]), reverse=True)

    async def async_download_photo(self, did: str, path: str) -> bytes:
        """Download one Photo Wall picture."""
        filename = photo_wall_filename(path)
        if not filename:
            raise YQTError("photo filename is required")

        async def send(watch: YQTWatch) -> dict[str, Any]:
            return await self._request_photo(
                self._session_path("/S10APP/v2_downloadPictrueDoor"),
                self._signed_params({"did": watch.did, "filename": filename}),
            )

        response = await self._async_photo_request("photo download", did, send)
        content = response.get("content")
        if not isinstance(content, bytes):
            raise YQTResponseError(coerce_int(response.get("status")), "photo download failed", {})
        return content

    async def _async_photo_request(
        self,
        operation: str,
        did: str,
        send: Callable[[YQTWatch], Awaitable[dict[str, Any]]],
        check: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Send a photo request without exposing server text in errors.

        A response can echo the session-bound URL, and these errors reach the
        log and the button's error message. Only the status code is kept.
        """
        try:
            response = await self._async_watch_request(await self._async_ensure_watch(did), send)
            if check is not None:
                check(response)
            return response
        except YQTCommandUnconfirmed:
            raise
        except YQTAuthError:
            raise YQTAuthError(f"{operation} failed: access denied") from None
        except YQTResponseError as exc:
            raise YQTResponseError(exc.status, f"{operation} failed", {}) from None
        except YQTConnectionError as exc:
            # Keep "HTTP 502" or the failed operation, but not the text after it.
            raise YQTConnectionError(f"{operation} failed: {str(exc).partition(':')[0]}") from None

    async def _request_photo(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        """Return the picture under "content", or the decoded error payload."""
        if self.ssl_context is None:
            self.ssl_context = await asyncio.get_running_loop().run_in_executor(None, create_ssl_context)
        encrypt = self._setracker2._encrypt_request if self._setracker2 is not None else encrypt_request
        encrypted, index = encrypt(params, form_encoded=False)
        raw = bytearray()
        try:
            async with self.session.get(
                urljoin(f"{self.region.base_url}/", path.lstrip("/")),
                params={"encryptData": encrypted["encryptData"], "encryptIndex": encrypted["encryptIndex"]},
                headers={"Accept": "image/jpeg", ENCRYPT_INDEX_HEADER: str(index)},
                timeout=aiohttp.ClientTimeout(total=self.request_timeout),
                ssl=self.ssl_context,
            ) as response:
                if response.status in (401, 403):
                    raise YQTAuthError(f"HTTP {response.status}")
                if response.status >= 400:
                    raise YQTConnectionError(f"HTTP {response.status}")
                async for chunk in response.content.iter_chunked(PHOTO_CHUNK_BYTES):
                    raw += chunk
                    if len(raw) > MAX_PHOTO_BYTES:
                        raise YQTPhotoTooLarge(f"photo is larger than {MAX_PHOTO_BYTES // 1024**2} MiB")
        except (aiohttp.ClientError, TimeoutError, ConnectionResetError) as exc:
            raise YQTConnectionError(type(exc).__name__) from None
        if raw.startswith(b"\xff\xd8"):
            return {"status": 1, "content": bytes(raw)}
        if raw.lstrip().startswith(b"{"):
            return self._decode_response(raw.decode("utf-8", "replace"))
        raise YQTError("server did not return a JPEG picture")

    async def async_login(self) -> dict[str, Any]:
        if self._setracker2:
            credentials = self._setracker2._password_params(self.loginname, self.password)
        else:
            try:
                async with asyncio.timeout(min(CONNECT_TIMEOUT, self.request_timeout)):
                    notice = await self._request_json(
                        "GET", NOTICE_PATH, params=self._signed_params(notice_params(self.language)),
                    )
            except (TimeoutError, YQTError):
                pass  # Keep the last known mode if the optional notice service is unavailable.
            else:
                self._force_new_password = force_new_password(notice, self._force_new_password)
            credentials = password_params(self.loginname, self.password, force_new=self._force_new_password)

        payload = self._signed_params(
            {
                "language": self.language,
                "appid": "aaagg10006" if self._setracker2 else DEFAULT_APP_ID,
                **credentials,
                "loginname": self.loginname,
                "flag": 70 if self._setracker2 else DEFAULT_CLIENT_FLAG,
                "version": "3.3.5" if self._setracker2 else DEFAULT_CLIENT_VERSION,
                "isIPHONE": DEFAULT_IS_IPHONE,
            }
        )
        response = await self._request_json(
            "POST", "/app/public/S10APP/v2_new_userLogin2", data=payload, retry_connect=True,
        )
        self._ensure_login_success(response)

        sid = response.get("sid")
        if not isinstance(sid, str) or not sid:
            raise YQTResponseError(None, "login succeeded but no sid was returned", response)

        self.session_id = sid
        self.user_id = None
        users = response.get("data")
        if isinstance(users, list) and users and isinstance(users[0], dict):
            user_id = users[0].get("id")
            if isinstance(user_id, int):
                self.user_id = user_id

        self._watches = build_watch_index(response, self.user_id)
        return response

    async def async_find_device_list_by_user_id(self) -> dict[str, Any]:
        if self.user_id is None:
            raise YQTError("user_id is required before fetching device metadata")

        payload = self._signed_params(
            {
                "language": self.language,
                "user_id": self.user_id,
                "loginname": self.loginname,
            }
        )
        response = await self._request_json("GET", "/app/public/S10APP/v2_findDeviceListByUserId", params=payload)
        self._ensure_status(response, SUCCESS_STATUSES)
        return response

    async def async_find_last_position(self, watch: YQTWatch) -> dict[str, Any]:
        response = await self._async_watch_request(watch, self._async_find_last_position_once)
        self._ensure_status(response, SUCCESS_STATUSES | {2})
        response.setdefault("data", [])
        return response

    async def async_find_set_info(self, did: str) -> dict[str, Any]:
        """Fetch shared settings, including DND, SOS numbers and SMS alerts."""

        async def send(watch: YQTWatch) -> dict[str, Any]:
            return await self._request_json(
                "GET",
                self._session_path("/S10APP/v2_findSetInfo"),
                params=self._signed_params(
                    {
                        "language": self.language,
                        "did_id": watch.did_id,
                        "did": watch.did,
                    }
                ),
            )

        watch = await self._async_ensure_watch(did)
        response = await self._async_watch_request(watch, send)
        self._ensure_status(response, SUCCESS_STATUSES)
        return response

    async def async_set_dnd_schedule(self, did: str, periods: Sequence[DndPeriod]) -> dict[str, Any]:
        """Replace the DC == 2 schedule, clearing unused slots."""
        fields = dnd_schedule_fields(periods)

        async def send(watch: YQTWatch) -> dict[str, Any]:
            if not supports_dnd_schedule(watch.config):
                raise YQTError("DND schedule writing requires a watch advertising DC:2")
            return await self._request_json(
                "POST",
                "/S10APP/upNewDndSetInfo",
                data=self._signed_params(
                    {
                        "sid": self.session_id,
                        "did": watch.did,
                        "did_id": watch.did_id,
                        "language": self.language,
                        **fields,
                    }
                ),
            )

        watch = await self._async_ensure_watch(did)
        response = await self._async_watch_request(watch, send)
        self._ensure_status(response, {1})
        return response

    async def _async_watch_request(
        self,
        watch: YQTWatch,
        send: Callable[[YQTWatch], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Send with current watch metadata, retrying an expired session once."""
        sid = self.session_id
        response = await send(watch)
        if is_login_timeout_response(response):
            await self._async_renew_session(sid)
            response = await send(await self._async_ensure_watch(watch.did))
        return response

    async def _async_renew_session(self, rejected_sid: str | None) -> None:
        """Only renew a rejected session if another request hasn't replaced it."""
        async with self._session_lock:
            if self.session_id == rejected_sid:
                await self._async_reauthenticate()

    async def _async_ensure_watch(self, did: str) -> YQTWatch:
        async with self._session_lock:
            if not self.session_id:
                await self._async_reauthenticate()
            elif did not in self._watches:
                await self._async_refresh_devices()

        watch = self._watches.get(did)
        if watch is None:
            raise YQTError(f"unknown watch {did}")
        return watch

    async def _async_reauthenticate(self) -> None:
        await self.async_login()
        await self._async_refresh_devices(after_login=True)

    async def _async_refresh_devices(self, *, after_login: bool = False) -> None:
        if self.user_id is None:
            return
        device_payload = await self.async_find_device_list_by_user_id()
        devices = build_watch_index(device_payload, self.user_id)
        if after_login:
            self._watches = self._merge_watches(self._watches, devices)
        elif devices:
            # Use current membership and capabilities, filling gaps from login metadata.
            cached = {did: self._watches[did] for did in devices if did in self._watches}
            self._watches = self._merge_watches(devices, cached)

    async def _async_send_order(self, sendurl: str, *, locate_push: bool = False) -> dict[str, Any]:
        params = {"sid": self.session_id, "language": self.language, "sendurl": sendurl}
        if locate_push:
            params["sendurl"] = f"{sendurl}&locate_push=1"
            params["loginname"] = self.loginname
        payload = self._signed_params(params)
        return await self._request_json("POST", self._session_path(SEND_ORDER_PATH), data=payload)

    async def _async_find_last_position_once(self, watch: YQTWatch) -> dict[str, Any]:
        if not watch.did_id:
            raise YQTError(f"did_id is required for watch {watch.did}")
        payload = self._signed_params(
            {
                "language": self.language,
                "did_id": watch.did_id,
                "did": watch.did,
                "id": "",
            }
        )
        return await self._request_json(
            "GET",
            self._session_path("/S10APP/v2_findLastPosition"),
            params=payload,
        )

    @staticmethod
    def _merge_watches(
        primary: dict[str, YQTWatch],
        secondary: dict[str, YQTWatch],
    ) -> dict[str, YQTWatch]:
        merged = dict(primary)
        for did, extra in secondary.items():
            current = merged.get(did)
            if current is None:
                merged[did] = extra
                continue
            merged[did] = YQTWatch(
                did=current.did,
                did_id=current.did_id or extra.did_id,
                model=current.model or extra.model,
                nickname=current.nickname or extra.nickname,
                rolename=current.rolename or extra.rolename,
                user_id=current.user_id if current.user_id is not None else extra.user_id,
                config=current.config or extra.config,
                is_esim=current.is_esim or extra.is_esim,
                watch_type=current.watch_type or extra.watch_type,
            )
        return merged

    def _session_path(self, suffix: str) -> str:
        if not self.session_id:
            raise YQTError("session_id is required; call async_login() first")
        return f"/app/{self.session_id}{suffix}"

    def _signed_params(self, params: dict[str, Any]) -> dict[str, str]:
        if self._setracker2 is not None:
            return self._setracker2._signed_params(params)

        normalized: dict[str, str] = {}
        for key, value in params.items():
            if value is None:
                continue
            if value == "":
                normalized[key] = ""
                continue
            normalized[key] = str(value)

        normalized.setdefault("timestamppp", str(round(datetime.now(tz=UTC).timestamp() * 1000)))
        normalized.setdefault("sign_flag", DEFAULT_SIGN_FLAG)
        normalized["sign"] = compute_sign(normalized)
        return normalized

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        retry_connect: bool = False,
    ) -> dict[str, Any]:
        url = urljoin(f"{self.region.base_url}/", path.lstrip("/"))
        if self.ssl_context is None:
            self.ssl_context = await asyncio.get_running_loop().run_in_executor(
                None,
                create_ssl_context,
            )
        request_params = None
        request_data = None
        encrypt = (
            self._setracker2._encrypt_request
            if self._setracker2 is not None
            else encrypt_request
        )

        encrypted, index = encrypt(
            params if params is not None else data or {},
            form_encoded=data is not None,
        )
        if params is not None:
            request_params = {
                "encryptData": encrypted["encryptData"],
                "encryptIndex": encrypted["encryptIndex"],
            }
        else:
            request_data = json.dumps(encrypted, separators=(",", ":"))

        timeout = self.request_timeout
        attempts = 1
        deadline = None
        is_order = path.endswith(SEND_ORDER_PATH)
        if is_order:
            # Cover DNS and connection pool waits as well as TCP/TLS. A total
            # timeout alone cannot distinguish these from a lost response.
            connect = min(CONNECT_TIMEOUT, self.request_timeout / 2) if self.request_timeout > 0 else CONNECT_TIMEOUT
            timeout = aiohttp.ClientTimeout(total=self.request_timeout, connect=connect)
        elif retry_connect:
            timeout = aiohttp.ClientTimeout(total=self.request_timeout, sock_connect=CONNECT_TIMEOUT)
            attempts = LOGIN_CONNECT_ATTEMPTS
            deadline = self.request_timeout if self.request_timeout > 0 else None

        started = monotonic()
        try:
            async with asyncio.timeout(deadline):
                for attempt in range(attempts):
                    try:
                        async with self.session.request(
                            method,
                            url,
                            params=request_params,
                            data=request_data,
                            headers={
                                "Accept": "application/json",
                                "Content-Type": "application/json; charset=utf-8",
                                ENCRYPT_INDEX_HEADER: str(index),
                            },
                            timeout=timeout,
                            ssl=self.ssl_context,
                            allow_redirects=not (retry_connect or is_order),
                        ) as response:
                            if is_order and not 200 <= response.status < 300:
                                # Don't follow a redirect or echo a gateway's error page
                                # (which can include the session-bound request URL).
                                if response.status in (401, 403):
                                    raise YQTAuthError(f"HTTP {response.status}")
                                if response.status in (502, 504):
                                    raise YQTCommandUnconfirmed(started)
                                raise YQTConnectionError(f"HTTP {response.status}")
                            raw = await response.text()
                        break
                    except aiohttp.ConnectionTimeoutError:
                        if attempt == attempts - 1:
                            raise
        except (aiohttp.ClientError, TimeoutError, ConnectionResetError, UnicodeDecodeError) as exc:
            # Session-bound URLs contain the login SID. Only report the operation.
            operation = path.rsplit("/", 1)[-1]
            if is_order:
                # ClientConnectorError is a subclass of ClientOSError. A reset
                # after connecting is ambiguous, a failed connection is not.
                if not isinstance(exc, (aiohttp.ConnectionTimeoutError, aiohttp.ClientConnectorError)) and isinstance(
                    exc,
                    (
                        TimeoutError,
                        aiohttp.ServerDisconnectedError,
                        ConnectionResetError,
                        aiohttp.ClientOSError,
                        aiohttp.ClientPayloadError,
                        UnicodeDecodeError,
                    ),
                ):
                    raise YQTCommandUnconfirmed(started) from None
                raise YQTConnectionError(f"{operation} failed: {type(exc).__name__}") from None
            raise YQTConnectionError(f"{operation} failed: {type(exc).__name__}") from exc

        if response.status in {401, 403}:
            raise YQTAuthError(f"HTTP {response.status}: {raw}")
        if response.status >= 400:
            raise YQTConnectionError(f"HTTP {response.status}: {raw}")

        try:
            payload = self._decode_response(raw)
        except YQTError:
            # A broken reply is ambiguous. Explicit command rejections are
            # decoded normally and handled by _ensure_command_success.
            if is_order:
                raise YQTCommandUnconfirmed(started) from None
            raise
        if is_order and not payload:
            raise YQTCommandUnconfirmed(started)
        return payload

    def _decode_response(self, raw: str) -> dict[str, Any]:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise YQTResponseError(None, f"server did not return JSON: {raw[:500]}", {}) from exc

        if not isinstance(payload, dict):
            raise YQTResponseError(None, "server returned a non-object JSON payload", {"payload": payload})
        if self._setracker2 is not None:
            return self._setracker2._decrypt_response(payload)

        return decrypt_response(payload)

    @staticmethod
    def _ensure_status(payload: dict[str, Any], allowed_statuses: set[int]) -> None:
        status = coerce_int(payload.get("status"))
        if status not in allowed_statuses:
            message = str(payload.get("message", "unknown server response"))
            raise YQTResponseError(status, message, payload)

    @staticmethod
    def _ensure_command_success(payload: dict[str, Any]) -> None:
        code = coerce_int(payload.get("code"))
        if code == 200:
            return
        status = coerce_int(payload.get("status"))
        if status in SUCCESS_STATUSES:
            return

        error_status = code if code is not None else status
        fallback = (
            DEVICE_OFFLINE_MESSAGE
            if error_status == DEVICE_OFFLINE_STATUS
            else "unexpected command response"
        )
        message = str(payload.get("message", payload.get("msg", fallback)))
        raise YQTResponseError(error_status, message, payload)

    @staticmethod
    def _ensure_login_success(payload: dict[str, Any]) -> None:
        status = coerce_int(payload.get("status"))
        if status in SUCCESS_STATUSES:
            return

        message = str(payload.get("message", "unknown login failure"))
        if status == 2:
            raise YQTAuthError(message)
        raise YQTResponseError(status, message, payload)
