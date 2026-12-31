from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import quote

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from .protocol import YQTError
from .transport import aes_encrypt, password_params


class SeTracker2Transport:
    client_flag = 70

    SIGN_KEY = "JKLDfjiow48fjklsSSDFASDFQPXJKLDKFJ34kfjsdoifjw"

    SIGN_FLAG = "aKsdj93kf93jfcdkjaoskjfLAKlWKEJF92lsdLFKkfjsdlfkj"

    ENVELOPE_KEY = bytes.fromhex("d95337bb49ea14f4d47bcd36f777c07e")

    ENVELOPE_IV = bytes.fromhex("0dd9444f8132b092373afd8c74629fed")

    def _password_params(self, loginname: str, password: str) -> dict[str, str]:
        # Non-ASCII JNI Modified UTF-8 credentials have not been validated.
        if not loginname.isascii() or not password.isascii() or "\0" in loginname + password:
            raise YQTError("SeTracker2 login supports ASCII account names and passwords without NUL only")
        return password_params(loginname, password)

    @classmethod
    def _sign(cls, params: dict[str, str]) -> str:
        excluded = {"sign", "sign_flag", "encrypted_aes_key", "encrypted_aes_iv"}
        canonical = "&".join(
            key + "=" + quote(value, safe="-_.!~*'()")
            for key, value in sorted(params.items()) if key not in excluded
        )
        return hmac.new(
            cls.SIGN_KEY.encode(), (canonical + "&key=" + cls.SIGN_KEY).encode(), hashlib.sha256,
        ).hexdigest().upper()

    def _signed_params(self, params: dict[str, Any]) -> dict[str, str]:
        normalized = {
            key: str(value) for key, value in params.items() if value is not None and key != "sign"
        }
        normalized.setdefault("timestamppp", str(int(time.time() * 1000)))
        normalized["app_flag"] = str(self.client_flag)
        normalized["sign_flag"] = self.SIGN_FLAG
        normalized["sign"] = self._sign(normalized)
        return normalized

    def _encrypt_request(self, params: dict[str, str], *, form_encoded: bool) -> tuple[dict[str, Any], int]:
        # Both GET and POST preserve raw inner values; only signing URL-encodes them.
        signed = self._signed_params(params)
        ciphertext = aes_encrypt(
            json.dumps(signed, ensure_ascii=False, separators=(",", ":")).encode(),
            self.ENVELOPE_KEY, self.ENVELOPE_IV,
        )
        return {"encryptIndex": 22, "encryptData": ciphertext.hex().upper()}, 22

    def _decrypt_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "encryptData" not in payload:
            return payload
        try:
            if int(payload["encryptIndex"]) != 22:
                raise ValueError("unexpected encryption index")
            decryptor = Cipher(algorithms.AES(self.ENVELOPE_KEY), modes.CBC(self.ENVELOPE_IV)).decryptor()
            padded = decryptor.update(bytes.fromhex(payload["encryptData"])) + decryptor.finalize()
            unpadder = PKCS7(128).unpadder()
            result = json.loads(unpadder.update(padded) + unpadder.finalize())
            if not isinstance(result, dict):
                raise ValueError("non-object response")
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise YQTError("server returned an invalid SeTracker2 encrypted response") from exc
        return result
