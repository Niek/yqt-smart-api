"""Receive YQT location and photo hints on this config entry's private MQTT topic."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
from urllib.parse import urlsplit

import aiomqtt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
from cryptography.hazmat.primitives.ciphers import Cipher

from .coordinator import YQTDataUpdateCoordinator
from .core.protocol import DEFAULT_APP_ID, DEFAULT_CLIENT_FLAG, YQTError
from .core.transport import decrypt_envelope
from .photos import YQTPhotoManager

_LOGGER = logging.getLogger(__name__)
# Paho debug logs include the private topic and client ID.
_MQTT_LOGGER = logging.getLogger(__name__ + ".mqtt")
_MQTT_LOGGER.setLevel(logging.WARNING)

LOCATION_EVENT = 94
PHOTO_EVENT = 36


def watch_notifications(payload: bytes) -> set[tuple[int, str]]:
    """Decode (event, did) hints. Only the HTTP API supplies positions and photos."""
    if len(payload) > 65536:
        return set()
    try:
        if payload.lstrip().startswith(b"{"):
            payload = decrypt_envelope(json.loads(payload))
        decryptor = Cipher(ARC4(DEFAULT_APP_ID.encode()), mode=None).decryptor()
        data = json.loads(decryptor.update(bytes.fromhex(payload.decode())) + decryptor.finalize())
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError, UnsupportedAlgorithm, YQTError):
        return set()
    if not isinstance(data, dict) or not isinstance(data.get("messageList"), list):
        return set()

    events = set()
    for message in data["messageList"]:
        if not isinstance(message, dict):
            continue
        body = message.get("body")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except (ValueError, RecursionError):
                continue
        if not isinstance(body, dict):
            continue
        did = body.get("did")
        for event in (LOCATION_EVENT, PHOTO_EVENT):
            if body.get("type") in (event, str(event)) and isinstance(did, (str, int)) and did:
                events.add((event, str(did)))
    return events


async def async_listen(coordinator: YQTDataUpdateCoordinator, photos: YQTPhotoManager, entry_id: str) -> None:
    """Subscribe before registering. Polling remains active throughout reconnects."""
    client = coordinator.client
    broker = urlsplit(client.region.mqtt_url)
    receiver_id = hashlib.sha256(entry_id.encode()).hexdigest()[:16]
    token = hashlib.md5((receiver_id + DEFAULT_APP_ID + client.loginname).encode(), usedforsecurity=False).hexdigest()
    topic = f"push/{token}"
    context = await coordinator.hass.async_add_executor_job(ssl.create_default_context)
    delay = 5
    registration_attempted = False
    try:
        while True:
            try:
                async with aiomqtt.Client(
                    hostname=broker.hostname,
                    port=broker.port,
                    identifier=f"{DEFAULT_CLIENT_FLAG}{receiver_id}",
                    clean_session=True,
                    tls_context=context,
                    keepalive=45,
                    timeout=10,
                    max_queued_incoming_messages=32,
                    logger=_MQTT_LOGGER,
                ) as mqtt:
                    codes = await mqtt.subscribe(topic, qos=0)
                    if not codes or codes[0] != 0:
                        raise aiomqtt.MqttError("Subscription rejected")
                    registration_attempted = True
                    await client.async_bind_receiver(receiver_id, token, enabled=True)
                    delay = 5
                    client.location_push_enabled = True
                    try:
                        async for message in mqtt.messages:
                            if message.retain or message.topic.value != topic:
                                continue
                            for event, did in watch_notifications(message.payload):
                                if event == PHOTO_EVENT:
                                    photos.async_photo_notification(did)
                                else:
                                    await coordinator.async_location_notification(did)
                    finally:
                        client.location_push_enabled = False
            except (aiomqtt.MqttError, OSError, YQTError) as exc:
                _LOGGER.debug("Location notifications unavailable (%s), retrying in %ss", type(exc).__name__, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)
    finally:
        if registration_attempted:
            try:
                async with asyncio.timeout(5):
                    await client.async_bind_receiver(receiver_id, token, enabled=False)
            except (YQTError, OSError, RuntimeError) as exc:
                _LOGGER.debug("Could not disable location notifications (%s)", type(exc).__name__)
