from __future__ import annotations

import hashlib
import json
import secrets
import ssl
from functools import reduce
from operator import xor
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from .protocol import (
    DEFAULT_CLIENT_FLAG,
    YQTError,
    compute_sign,
    credential_bytes,
    hash_password,
)

CLIENT_CERTIFICATE = Path(__file__).with_name("client.pem")
CLIENT_CERTIFICATE_PASSWORD = "yqt-smart-api"
ENCRYPT_INDEX_HEADER = "X-Encrypt-Index"
_CREDENTIAL_KEY = bytes.fromhex("87fe6ba20a09adc5ef5183ac26cf509b")
_CREDENTIAL_IV = bytes.fromhex("125648f3f4f79c928d6fd7145ca6100a")

_CIPHERS = {
    1: (b"c04680dcfacba69d", b"c6e134f528459fe0"),
    2: (b"029fd8027e50b5f7", b"d69026a0c6550792"),
    3: (b"bdc637d99503579d", b"562d9ee5da4daa34"),
    4: (b"ee3fa426e9acc406", b"6ee2d4bec18f67e3"),
    5: (b"e439c3a631357fe3", b"e4f8b2aa45f3e159"),
}


def create_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_cert_chain(
        CLIENT_CERTIFICATE,
        password=CLIENT_CERTIFICATE_PASSWORD,
    )
    return context


def password_params(loginname: str, password: str, *, force_new: bool = False) -> dict[str, str]:
    """YQT and SeTracker2 share credential processing, independent of request signing."""
    combined = aes_encrypt(credential_bytes(loginname), _CREDENTIAL_KEY, _CREDENTIAL_IV)
    combined += hashlib.md5(credential_bytes(password)).digest()
    new = hashlib.sha256(combined).hexdigest().upper() + f"{reduce(xor, combined):02X}"
    return {"password": new if force_new else hash_password(password), "newpassword": new}


def encrypt_request(
    params: dict[str, Any],
    *,
    form_encoded: bool,
    index: int | None = None,
) -> tuple[dict[str, int | str], int]:
    unsigned = {
        key: str(value)
        for key, value in params.items()
        if value is not None and key != "sign"
    }
    unsigned.setdefault("app_flag", str(DEFAULT_CLIENT_FLAG))

    signed = dict(unsigned)
    signed["sign"] = compute_sign(unsigned)
    if form_encoded:
        signed = {
            quote_plus(key, safe=""): quote_plus(value, safe="")
            for key, value in signed.items()
        }

    selected_index = index if index is not None else secrets.randbelow(len(_CIPHERS)) + 1
    encrypted = aes_encrypt(
        json.dumps(signed, ensure_ascii=False, separators=(",", ":")).encode(),
        *_cipher(selected_index),
    )
    return {
        "encryptIndex": selected_index,
        "encryptData": encrypted.hex(),
    }, selected_index


def decrypt_response(payload: dict[str, Any]) -> dict[str, Any]:
    encrypted = payload.get("encryptData")
    if not isinstance(encrypted, str) or not encrypted:
        return payload

    try:
        result = json.loads(decrypt_envelope(payload))
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise YQTError("server returned an invalid encrypted response") from exc

    if not isinstance(result, dict):
        raise YQTError("server returned a non-object encrypted response")
    return result


def aes_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    padder = PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def decrypt_envelope(payload: dict[str, Any]) -> bytes:
    """Unwrap the common HTTP and MQTT envelope before protocol-specific decoding."""
    data = bytes.fromhex(payload["encryptData"])
    key, iv = _cipher(int(payload["encryptIndex"]))
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = PKCS7(algorithms.AES.block_size).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _cipher(index: int) -> tuple[bytes, bytes]:
    try:
        return _CIPHERS[index]
    except KeyError as exc:
        raise YQTError(f"unsupported encryption index {index}") from exc
