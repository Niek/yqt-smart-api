# SeTracker2 protocol

This reference covers the HMAC authentication and index-22 encryption variant
of SeTracker2, implemented in [`yqt_client.py`](yqt_client.py) through
`--protocol setracker2`. Account login, session reuse, device metadata/listing,
and last-position reads have been verified on Europe `:9401`. Home Assistant
supports both the default YQT protocol and the experimental SeTracker2 protocol.
Existing config entries can switch protocols through Reconfigure without
removing the integration. Live Home Assistant testing with SeTracker2 was
performed on a G36F watch in Europe, covering login, device discovery and
location reads. A separate Home Assistant test with the same model in Europe
confirmed that **Request location** (`D3`) returned `code=200` and the
automatic refresh picked up a new fix. DND writes still need live validation.

If the connection drops or times out while waiting for the command response,
the watch may still receive the request (see [issue #23](https://github.com/Niek/yqt-smart-api/issues/23)).
Home Assistant checks that watch at about 20, 35 and 50 seconds after sending
the command. Overlapping presses share the pending request. The checks stop
when **Last fix** advances to a recent timestamp, allowing up to 30 seconds
of clock skew. A new fix can also come from a routine watch update.
If no new fix arrives, the button reports an unconfirmed request. Check
**Last fix** after the next regular poll before retrying.

## App and transport

Cryptographic primitives were checked against SeTracker2 `3.4.7` (version code
127), package `com.tgelec.setracker`, using its ARM64 native library
`libnative-lib_sg_en_2.so`.

```text
APK SHA-256: 3f2d9846ef84477aa18789ff1710a9a6a839193459597ec96bd7167b87924136
```

| Setting | Value |
| --- | --- |
| Primary API | `https://<region>.myaqsh.com:9401` |
| App ID | `aaagg10006` |
| `flag` / `app_flag` | `70` |
| Login protocol `version` | `3.3.5` (distinct from the APK version) |
| Encryption index | `22` |

Only the Europe region was tested. Requests use mTLS with the shared
[`client.pem`](custom_components/yqt/core/client.pem) and key passphrase
`yqt-smart-api`, with normal server-certificate verification.

## Signature

```text
SIGN_KEY = JKLDfjiow48fjklsSSDFASDFQPXJKLDKFJ34kfjsdoifjw
sign_flag = aKsdj93kf93jfcdkjaoskjfLAKlWKEJF92lsdLFKkfjsdlfkj
sign = HEX_UPPER(HMAC_SHA256(SIGN_KEY, canonical + "&key=" + SIGN_KEY))
```

1. Add `app_flag=70` and `timestamppp` (Unix milliseconds).
2. Exclude `sign`, `sign_flag`, `encrypted_aes_key`, and `encrypted_aes_iv`
   from signing. Keep `app_flag` in the signed fields.
3. Sort parameter names and join `name=URLENCODE(value)` pairs with `&`.
   Preserve `A–Z a–z 0–9 - _ . ! ~ * ' ( )`, use uppercase percent escapes,
   and encode spaces as `%20`.
4. Compute `sign` using the formula above.
5. Include both `sign` and the exact `sign_flag` above in the inner JSON.

The flag is required in the body but excluded from the HMAC input. Omitting
it or signing it produces `status=-3`, `message="sign error"`.

Canonical values are URL-encoded; inner JSON values remain raw. For example,
`loginname` contains `@` in JSON and `%40` in the canonical string. Known
parameter names are ASCII; null handling and non-ASCII sorting are unverified.

## Encrypted envelope

Encrypt the signed inner JSON as UTF-8 using AES-128-CBC with PKCS#7 padding.
These constants are hex-encoded binary values:

```text
KEY = d95337bb49ea14f4d47bcd36f777c07e
IV  = 0dd9444f8132b092373afd8c74629fed
```

POST the envelope as JSON with `X-Encrypt-Index: 22`:

```json
{"encryptIndex":22,"encryptData":"<uppercase hexadecimal ciphertext>"}
```

GET uses the envelope fields as query parameters. Wire index 22 corresponds to native AES index 21.
Unlike the [YQT POST transport](REVERSE_ENGINEERING.md#encrypted-envelope),
this variant does not percent-encode inner values after signing.

Successful and credential-error JSON responses use the same encryption
envelope. Signature and decryption errors return plain JSON.

## Login

Endpoint: `POST /app/public/S10APP/v2_new_userLogin2`.

Inner fields, before adding `sign`:

```text
app_flag=70, appid=aaagg10006, flag=70, isIPHONE=1, language=enUS,
loginname, newpassword, password, sign_flag=<value above>,
timestamppp=<epoch milliseconds>, version=3.3.5
```

The `password` field is `SHA256_hex(MD5_hex(password))`, with lowercase
hexadecimal output at each step. The additional `newpassword` field uses:

```text
AES_login = AES-128-CBC/PKCS7(loginname, CRED_KEY, CRED_IV)
combined = AES_login || MD5(password)  # raw 16-byte digest
newpassword = HEX_UPPER(SHA256(combined)) + XOR_CHECKSUM
XOR_CHECKSUM = two uppercase hex digits, XOR of every byte of combined

CRED_KEY = 87fe6ba20a09adc5ef5183ac26cf509b
CRED_IV  = 125648f3f4f79c928d6fd7145ca6100a
```

The credential key and IV are hex-encoded binary values. The result is 66
uppercase hex characters, including a leading zero for checksums below
`0x10`. Native strings use JNI Modified UTF-8. The SeTracker2 client accepts
ASCII credentials without NUL only. Whether the SeTracker2 server requires
or validates `newpassword` is unverified.

## Verification

[`tests/test_setracker2.py`](tests/test_setracker2.py) checks native crypto
vectors, signing exclusions, request/response handling, and YQT defaults.

```bash
uv run --with cryptography python -m unittest discover -s tests -p test_setracker2.py
./yqt_client.py --protocol setracker2 --region europe --account YOUR_EMAIL --password YOUR_PASSWORD login
```

Observed live results:

| Request | Response |
| --- | --- |
| HMAC with the required body flag excluded from signing | Encrypted `status=2` credential error |
| Missing flag, flag included in HMAC input, or invalid HMAC | Plain `status=-3`, `sign error` |
| Existing YQT signature with `sign_flag=KHDIW` included in signing | Encrypted `status=2` credential error |
| YQT signature without its flag, or invalid YQT signature | Plain `status=-3`, `sign error` |
| Invalid ciphertext | Plain `status=-5`, `Request decryption failed.` |

Account checks also verified login (`status=1`), encrypted GET responses,
session-bound requests, device discovery through the metadata fallback, and
last-position results including empty responses. Multipart chat sending is
unsupported; other commands and regions need separate validation.

Additional endpoint details remain unverified: a public `v2_findAlarmInfo`
alias, `ry_findDidRoomCountInfo` device counters, and per-query `type` values.
The existing YQT alarm-history path uses `/app/{sid}/S10APP/`; a public alias
or clock-list interpretation has not been established.

## YQT Smart protocol

This section covers YQT Smart 1.1.8 (`com.tgelec.yqtsmart`) on the Europe
API (`:11001`). SeTracker2 on `:9401` supports `D3` and HTTP position reads.
MQTT delivery on SeTracker2 remains unverified.

### Login and sessions

YQT Smart sends both `password` and `newpassword` to
`POST /app/public/S10APP/v2_new_userLogin2` with `version=1.0.5`,
`appid=aaagg11145` and `flag=394`. It uses the [YQT transport](REVERSE_ENGINEERING.md#encrypted-envelope)
and the same two [credential calculations](#login) as SeTracker2.

The app calls `NativeUtils.createSign(mode, loginname, password)` with the
original credentials for each field. Mode 1 returns the lowercase SHA-256
hex digest of the lowercase MD5 hex string. Mode 2 returns the 66-character
`newpassword` value defined above.

The app caches nonempty `forceNewPasswordAlgo` values from
`GET /app/public/S10APP/v2_getNoticeInfo` (`flag=394`, `appId=aaagg11145`).
An empty or missing value leaves the cached setting unchanged.

| Cached `forceNewPasswordAlgo` | `password` | `newpassword` |
| --- | --- | --- |
| Unset or any value other than `"1"` | Mode 1 | Mode 2 |
| `"1"` | Mode 2 | Mode 2 |

Both modes in the app's ARM64 library `libnative-lib_other_en_3.so` matched
[`SeTracker2Transport._password_params`](custom_components/yqt/core/setracker2.py)
for 53 synthetic ASCII cases. Three additional Unicode BMP cases matched
the formulas outside the client's ASCII-only check.

On 2026-12-31, the Europe notice response included `forceNewPasswordAlgo="0"`
even though it returned `status=2`. A live login using both fields in that
configuration returned `status=1` and a session ID. The app supports email
and authenticator verification. The test account received no challenge.
The test did not establish whether the server requires `newpassword` or
how it handles the forced mode.

Use the same authenticated HTTP client for commands and position reads.
In a G36F test, a separate client using the same session ID received
`code=607`. The authenticated client received `code=200`.

### MQTT location notifications

1. Subscribe to `push/<token>` on `europe.myaqsh.com:8883` over TLS. Use
   a separate receiver identity to avoid replacing the phone's registration.
2. Send a signed `POST /S10APP/bindUser` to the YQT API. Set `userId` and
   `userNick` to the login name, `appId=aaagg11145`, `pushType=mqtt`,
   `platform=1`, `imei` to the receiver ID and both `softToken` and
   `deviceToken` to the topic token. Include `language`, `timestamppp`,
   `sign_flag` and `push_open=1`. Set `push_open=0` to disable the receiver.
3. For `v2_sendOrder`, append `&locate_push=1` to the `D3` command in
   `sendurl` and supply `loginname` as a separate field. The app omits both
   when notifications are disabled.
4. Decode the MQTT envelope and parse each `messageList[].body` as JSON.
   For `type=94`, match `did` to the watch and fetch `v2_findLastPosition`.
   The notification carries no coordinates.

In one live G36F test in Europe, type `94` arrived 6.7 seconds after the
request. The HTTP read returned a fresh fix at 7.1 seconds. A second read
at 20 seconds returned the same fix. Delivery for autonomous watch updates
remains unverified.

Home Assistant [subscribes to YQT notifications](REVERSE_ENGINEERING.md#mqtt-notifications)
and keeps HTTP polling every five minutes. After an acknowledged request,
the 20-second refresh remains scheduled until a new fix is confirmed.
SeTracker2 uses HTTP polling alone.

### Chat and watch capabilities

The app sends the `X-Encrypt-Index` header with multipart `addTalkNewInfo`
uploads. Live chat uploads remain unverified.

| Feature | Required device flag | API field or operation |
| --- | --- | --- |
| Wear detection setting | `FLS > 0` | `wear_check_open`, command `D331` |
| Activity summaries | `YD=4` | `findA6SportData` |
| Phonebook management | `TB=7` | `v2_newPhoneBook` |

The tested G36F and G36D watches did not advertise these capabilities.
