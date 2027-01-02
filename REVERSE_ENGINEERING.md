# YQT SMART protocol reference

Based on YQT SMART `1.1.5` (version code 16), with login and session
handling verified against `1.1.8` (version code 19), package
`com.tgelec.yqtsmart`. The separate [SeTracker2 protocol](SETRACKER2_PROTOCOL.md)
uses different signing and encryption parameters.

## Validation scope

Live tests verified YQT Smart 1.1.8 login and session-bound position reads on
the Europe API with mTLS and encrypted requests. Synthetic login requests
verified credential-error response decryption. The feature checks labeled
**Legacy-live** used the older HTTPS `:8093` transport,
without the encrypted envelope; those checks do not establish current endpoint
behavior.

Endpoint evidence labels:

- **Current-live:** verified with mTLS and the encrypted envelope.
- **Legacy-live:** verified on the older transport.
- **APK:** found in the app; not necessarily tested live.
- **Implemented:** available in the Python client; not proof of live behavior.

## Current protocol

### Regional servers

APK `1.1.5` uses the same port layout for each configured region:

| Setting | Value |
| --- | --- |
| Primary API | `https://<region>.myaqsh.com:11001` |
| Collection API | `https://<region>.myaqsh.com:11002` |
| Bind service | `https://<region>.myaqsh.com:11003` |
| MQTT | `mqtts://<region>.myaqsh.com:8883` |
| Extra regional endpoint | `https://<region>.myaqsh.com:9500` |

Known region names are `europe`, `asia`, `northam`, `southam`, `hk`, `vie`,
and `russ`.

The APK also contains Shenzhen fallback values:

- `https://sz.myaqsh.com:8093`
- `https://sz.myaqsh.com:8098`
- `https://sz.myaqsh.com:8087`
- `mqtts://sz.myaqsh.com:8883`
- `https://sz.myaqsh.com:18000`

Home Assistant uses the primary API for signed HTTP requests, including
[MQTT receiver registration](#mqtt-notifications), and the regional MQTT
broker for notifications. The collection and extra endpoints remain unverified.

### TLS client identity

The `:11001`/`:11002`/`:11003` servers require mutual TLS. A plain TLS request
to `:11001` returns HTTP 400:

```text
No required SSL certificate was sent
```

[`custom_components/yqt/core/client.pem`](custom_components/yqt/core/client.pem)
contains the shared client certificate and encrypted private key bundled with
the Android app. It is not a user-specific credential.

- Subject CN: `AQSHAPP-Client-2026-001`
- Valid from: 2026-05-19
- Expires: 2029-05-18

The vendor may replace or revoke this identity before its stated expiry.

### Password hashing

The YQT clients send both `password` and `newpassword`. Before login they
read `forceNewPasswordAlgo` from `GET /app/public/S10APP/v2_getNoticeInfo`.
If the notice is unavailable, the client retains its last known setting
in memory. See [credential calculations and field selection](SETRACKER2_PROTOCOL.md#login-and-sessions).

### Inner request and signature

Endpoint parameter lists in this document describe the inner request object,
not the current on-wire query or body.

For a signed request:

1. Add `timestamppp`, normally the current Unix time in milliseconds.
2. Add `sign_flag`; the client currently defaults to `KHDIW`.
3. Add `app_flag=394`.
4. Exclude `sign`, discard null values, and sort parameter names
   lexicographically.
5. Build:

   ```text
   SECRPRO + key1 + value1 + key2 + value2 + ... + SECRPRO
   ```

6. Compute:

   ```text
   sign = SHA256_hex(MD5_hex(MD5_hex(MD5_hex(built_string))))
   ```

7. Add the resulting `sign` to the inner object. Each hash above produces a
   lowercase hexadecimal string for the next hash.

`flag=394`, used by login, and `app_flag=394`, added by the transport, are
separate fields.

APK `1.1.5` can store a server-provided `SignFlag` and pass it into later
requests. Live testing confirmed that the current encrypted login endpoint
still accepts `KHDIW`, so the Python client retains that default.

### Encrypted envelope

Standard API requests use the following transport:

1. Select one of five APK-embedded AES key/IV pairs and its index.
2. For form-style POST operations, percent-encode the inner keys and values.
3. Serialize the signed inner object as compact JSON.
4. Apply PKCS#7 padding and AES-CBC encryption.
5. Hex-encode the ciphertext.
6. Send the outer envelope:

   ```json
   {
     "encryptIndex": 1,
     "encryptData": "<hex ciphertext>"
   }
   ```

For GET requests, the two envelope fields are query parameters. For standard
POST requests, the envelope is a JSON body. Both include:

```text
X-Encrypt-Index: <index>
```

Encrypted API responses use the same envelope and key index. The implementation
lives in
[`custom_components/yqt/core/transport.py`](custom_components/yqt/core/transport.py).

Multipart endpoints are a known exception requiring further validation. The
standalone client's multipart helper still uses the legacy signed multipart
body over mTLS; its behavior on the current API is unverified.

### Login defaults

YQT Smart 1.1.8 uses the following login defaults.

- `appid=aaagg11145`
- `flag=394`
- `version=1.0.5`
- `isIPHONE=1`
- `language=enUS` for English
- `sign_flag=KHDIW` initially

`isIPHONE` is sent by the Android app despite its name. The login `version` is a
protocol/client version, not the APK package version.

### Sessions

- Login returns `sid`, which the app stores as `session_id`.
- Most device-specific APIs use `/app/{sid}/...`.
- Public login and device-discovery endpoints use `/app/public/...`.
- Home Assistant keeps the YQT session ID and cookies in memory per config
  entry. Regular polls refresh device metadata and positions without another
  login. An explicit session expiry triggers one login and one retry.
- The Europe API can return `607` on the first position read after a successful
  login. In live testing, one reauthentication recovered the session and the
  next five-minute poll succeeded without another login.
- `v2_findLastPosition`, `v2_findDeviceSwitch`, and `v2_findAlarmInfo` required
  both `did` and `did_id` during live testing.

## Endpoint reference

Unless an exception is stated, requests are signed and wrapped using the
current transport above. Tables list endpoint-specific inner parameters;
common fields such as `language`, `timestamppp`, `sign_flag`, `app_flag`, and
`sign` are omitted for brevity.

### Account and devices

| Operation | Method and path | Endpoint-specific inner parameters | Evidence |
| --- | --- | --- | --- |
| Login | `POST /app/public/S10APP/v2_new_userLogin2` | `appid`, `password`, `newpassword`, `loginname`, `flag`, `version`, `isIPHONE` | Current-live |
| Find user devices | `GET /app/public/S10APP/v2_new_findUserDeviceInfo` | `user_id`, `loginname`, `type` | APK, implemented |
| Device-list metadata | `GET /app/public/S10APP/v2_findDeviceListByUserId` | `user_id`, `loginname` | APK, implemented |
| Find one device | `GET /app/{sid}/S10APP/v2_new_findUserDeviceByDid` | `did`, `did_id` | APK, legacy-live |
| Find one device alias | `GET /app/public/S10APP/v2_new_findUserDeviceByDid` | `did`, `did_id` | Legacy-live, used by the standalone client |

Login responses include `status`, `message`, `sid`, user rows in `data`,
`total_did_id`, `total_did_config`, and `total_did_model`.

`v2_findDeviceListByUserId` also returns `didstr` and `didrole`. These values
help map a watch `did` to the `did_id` required by several device APIs.

The APK uses the session-bound `v2_new_findUserDeviceByDid` path. The standalone
client currently uses the public alias because the backend accepted both during
live testing.

### Position, alarms, and switches

| Operation | Method and path | Endpoint-specific inner parameters | Evidence |
| --- | --- | --- | --- |
| Last position | `GET /app/{sid}/S10APP/v2_findLastPosition` | `did`, `did_id`, optional `id` | Legacy-live, implemented |
| Multiple-device position | `GET /app/{sid}/S10APP/v2_findLastPositionByMore` | `loginname`, `dids`, `did`, optional `id` | Legacy-live, implemented |
| Alarm history | `GET /app/{sid}/S10APP/v2_findAlarmInfo` | `did`, `did_id`, `flag`, `count`, `createtime` | Legacy-live, implemented |
| Device switches | `GET /app/{sid}/S10APP/v2_findDeviceSwitch` | `did`, `did_id` | Legacy-live, implemented |

Position responses include `battery` and a `data` list. Position rows can
contain `lat`, `lng`, `speed`, `direction`, `positiondate`, `address`,
`tmp_wifi`, cell-tower data, and related fields.

The absolute value of `datatype` identifies the position source. Values
`1`, `2`, and `3` indicate GPS, cell towers (LBS), and Wi-Fi respectively.
For status `2` with no position rows, the app accepts a positive top-level
`battery` reading while keeping the cached fix. A zero in this response
means no battery reading.

Observed quirks:

- `v2_findAlarmInfo` can return status `2`, “No new data”, for a valid empty
  result.
- `v2_findLastPositionByMore` rejected `dids` without a non-empty `did`.
- Supplying both `dids` and one selected `did` returned only the selected
  device's useful position data.
- Polling `v2_findLastPosition` per watch is therefore more reliable for Home
  Assistant.

### Shared settings and Do Not Disturb

APK `1.1.5` (version code 16) uses these DND endpoints:

| Operation | Method and path | Endpoint-specific inner parameters |
| --- | --- | --- |
| Shared settings read | `GET /app/{sid}/S10APP/v2_findSetInfo` | `did`, `did_id` |
| Four-slot DND write | `POST /S10APP/upNewDndSetInfo` | `sid`, `did`, `did_id`, four `new_dndN` strings and four `new_dndN_open` flags |

The write endpoint has no `/app/{sid}` prefix. Both use the existing signed,
encrypted transport. Settings reads also return phone numbers. HA retains
only parsed DND periods and the location update mode. The CLI exposes the
full response for inspection.

The app maps `upinterval` to Follow (`60` seconds), every 5 minutes (`300`),
Normal (`600`), Power saving (`3600`), or Sleep (`60000`, manual positioning).

The APK selects this four-slot flow for watches with configuration `DC:2`.
Its settings and UI rules are:

- Periods use `HH:mm-HH:mm-xxxxxxx`, with Sunday-first weekday bits
  (`0111110` = Monday–Friday). Start must precede end and at least one day must
  be selected; overnight windows are rejected.
- Flags are `2` for enabled and `1` for disabled. The empty sentinel
  `00:00-00:00-0000000` takes precedence over the flag.
- `data` is a list of settings objects. The write callback accepts `status=1`.

Writes replace all four slots, padding unused slots with the empty sentinel
and flag `1`. An empty list clears the schedule. The client includes `sid` in
the write body, although the APK's declared fields do not require it.

HA omits empty and disabled slots, treats incomplete or malformed enabled
slots as unknown, and refreshes after a successful write. Multi-watch updates
are sequential and may partially succeed. Watch enforcement has not been
independently verified.

## Commands and feature endpoints

### `v2_sendOrder`

Most watch actions use:

```text
POST /app/{sid}/S10APP/v2_sendOrder
```

The inner payload contains `sid` and `sendurl` in addition to the common signed
fields. Successful command acknowledgements use `code=200`, rather than the
usual `status=1` response shape.

| Action | `sendurl` | Evidence |
| --- | --- | --- |
| Request fresh location | `test?dev_id=<did>&com=D3&dev_model=<model>` | Legacy-live |
| Restart | `test?dev_id=<did>&com=D2&dev_model=<model>` | APK |
| Factory reset | `test?dev_id=<did>&com=D160` | APK |
| Shutdown | `test?dev_id=<did>&com=D17&dev_model=<model>` | APK |
| Default-camera photo | `test?dev_id=<did>&com=D75` | Live (Blackview Z30), implemented |
| Front-camera photo | `test?dev_id=<did>&com=D134` | APK |
| Start video monitoring | `test?dev_id=<did>&com=D196&param1=<loginname>&param2=<...>&param3=<...>` | APK |
| Switch video camera | `test?dev_id=<did>&com=D197` | APK |
| Time sync | `test?dev_id=<did>&com=D280&param1=<tz_value>&param2=<urlencoded time>` | APK |

Fresh location is asynchronous. With [MQTT notifications](#mqtt-notifications)
enabled, append `&locate_push=1` to the `D3` command and add `loginname` as
a separate signed field. Acknowledgement confirms command acceptance.
Read `v2_findLastPosition` to check for a new fix.

For time sync, `param1` is an app-computed offset-like value that accounts for
DST, not a raw IANA timezone name. `param2` uses `yyyy-MM-dd HH:mm:ss` before
URL encoding.

Live video monitoring uses additional media/session handling not covered by
the REST command itself. Some `D196` variants append `param4=2`.

### Chat and attachments

| Operation | Method and path | Endpoint-specific inner parameters | Evidence |
| --- | --- | --- | --- |
| Read new chat rows | `POST /app/{sid}/S10APP/findTalkNewInfo` | `user_id`, `did_id`, `did`, `create_time` | Legacy-live, implemented |
| Send text/file | `POST /app/{sid}/S10APP/addTalkNewInfo` | `did_id`, `did`, `user_id`, `loginname`, `file_type`, `flag`, optional `message`, optional `data` file | Legacy-live; current multipart unverified |
| Upload audio | `POST /app/{sid}/S10APP/v2_post_audiorecord` | `user_id`, `did_id`, `did`, `imei`, file | APK |
| Upload photo | `POST /app/{sid}/S10APP/v2_post_photoInfo` | `user_id`, `did_id`, `did`, `imei`, file | APK |
| Download attachment | `GET /app/{sid}/S10APP/v2_get_file` | `did_id`, `did`, `dev_id`, `filename`, `type` | APK |
| Direct file download | `GET /app/{sid}/S10APP/v2_file_download` | Stored path and signed fields | APK |

Chat rows contain `id`, `device_info_id`, `file_type`, `path`, and
`create_time`. Legacy reads returned inbound AMR voice messages; newly sent
app-to-watch text was absent from subsequent reads. Full conversation history
and paging behavior are unverified.

Text sending uses `file_type=3`, `flag=1`, and `message=<text>`. The CLI's
`chat-send` uses legacy multipart encoding, unverified on the current API.

### Photo Wall

| Operation | Method and path | Endpoint-specific inner parameters | Evidence |
| --- | --- | --- | --- |
| List photos | `GET /app/{sid}/S10APP/v2_findPictrueDoorInfo` | `did`, `max_id` | Legacy-live, implemented |
| Download photo | `GET /app/{sid}/S10APP/v2_downloadPictrueDoor` | `did`, `filename` | Legacy-live, implemented |

Legacy-live results contained `id`, `type`, `path`, and `createtime`.
`v2_downloadPictrueDoor` required the basename, such as
`photo.jpg`; sending the full stored path returned HTTP 404.

Still-photo commands `D75` and `D134` trigger capture. The app then refreshes
the Photo Wall list.

In one live test on a Blackview Z30 in Europe, a `D75` picture was listed and
downloaded about 18 seconds after the button press. Its `createtime` was in
UTC. `D134` remains untested.

The APK distinguishes remote captures (`type=5`) from uploads (`type=6`).
All three `D75` pictures from the tested Z30 had `type=5`. The server reports
this watch as model `g36f` with `CM:1`, `SM:0` and `CAS:1`. Home Assistant
only accepts `type=5` rows as the result of **Take photo**.

### Lost-device helpers

The APK also uses:

```text
POST /S10APP/retrieveDeviceInfo
```

This path does not follow the normal `/app/{sid}/...` shape. Its current host
selection and encrypted transport behavior have not been revalidated.

| Action | Endpoint-specific fields | Evidence |
| --- | --- | --- |
| Play sound | `a=playvoice`, `play_status=1` or `0`, `did`, `did_id` | APK; live operation unverified |
| Nearby photos | `a=photo`, `did`, `did_id` | APK; legacy-live empty response |

The app sends `play_status=1` to start sound and `0` to stop, automatically
stopping after 60 seconds. Nearby-photo requests can return status `3`, “empty”.

## MQTT notifications

YQT SMART `1.1.8` uses `mqtts://<region>.myaqsh.com:8883` for app
notifications. Europe accepts MQTT 3.1.1 over verified TLS without a client
certificate or MQTT username/password. Home Assistant uses a clean session
and subscribes to `push/<token>` at QoS 0.

### Receiver registration

Home Assistant derives a stable 16-character receiver ID from the first
16 hex digits of SHA-256 of the config entry ID. Its client ID is `394`
followed by the receiver ID. The token is the lowercase MD5 hex digest of
`receiver_id + "aaagg11145" + loginname` encoded as UTF-8. Using a dedicated
identity keeps the phone's registration separate.

After the broker accepts the subscription, send a signed, encrypted
`POST https://<region>.myaqsh.com:11001/S10APP/bindUser` with the common
signed fields and these values.

```text
userId=<loginname>, userNick=<loginname>, appId=aaagg11145, pushType=mqtt,
platform=1, softToken=<token>, deviceToken=<token>, imei=<receiver ID>,
push_open=1, language=<language>, version=1.0.5
```

The server returns `status=1` for both registration and disabling the receiver
with `push_open=0`. Home Assistant omits `old_imei`, registers again after
reconnecting and attempts to disable its receiver on unload. If `bindUser`
returns `607`, the integration renews the session or uses one already renewed
by another request, then signs and retries the registration or disable request once.

### Payload and location limits

The APK decodes an optional AES `encryptIndex`/`encryptData` envelope, then
hex-decodes and RC4-decrypts the inner string using the app ID as the key.
The resulting JSON contains `messageList`; each message's `body` is another
JSON string containing an event `type` and usually a `did`.

Type `94` names a watch by `did` and carries no coordinates. Home Assistant
reads `v2_findLastPosition` for that watch. The five-minute poll continues
even while connected. The integration ignores chat (`2`) and administrator
requests/approvals (`11`/`12`).

Type `36` announces a remote photo. In a live test on a Blackview Z30, two
pictures produced two notifications, each with the watch's `did`. Home
Assistant reads the Photo Wall for that watch and keeps polling as a fallback.

In a live G36F test in Europe, type `94` arrived 6.45 seconds after pressing
**Request location**. The tracker updated at 6.73 seconds and the fresh fix
cancelled the 20-second fallback. In a second test with notifications dropped
locally, the fallback delivered a fresh fix at 21.51 seconds. A notification
also arrived on reconnection before the second command. Its origin is unknown,
so receipt alone cannot confirm a specific request.

## Implementation status

The shared implementation is under
[`custom_components/yqt/core/`](custom_components/yqt/core/). The executable
CLI is [`yqt_client.py`](yqt_client.py).

| Coverage | Commands/features |
| --- | --- |
| Implemented with the current standard encrypted transport | `login`, `devices`, `device-list-meta`, `send-order`, `fresh-position`, `last-position`, `last-positions`, `alarms`, `switches`, `find-settings`, `set-dnd`, `photowall-list`, `photowall-download`, `chat-read` |
| Implemented through legacy multipart; current behavior unverified | `chat-send` |
| Available through raw `send-order` | Restart and camera/time-sync commands once their parameters are known |
| Not implemented as dedicated helpers | Audio/photo chat upload, attachment download, sound playback, camera/video helpers, restart, time sync, nearby photos |

See [README.md](README.md) for Home Assistant features and installation.

## Known gaps and maintenance risks

- Revalidate all legacy-live feature endpoints on the current encrypted
  transport.
- Determine whether multipart operations use a separate encryption rule.
- Verify whether autonomous position updates also trigger type `94`.
- Confirm the collection and extra regional endpoints.
- Track server-provided `SignFlag` behavior if `KHDIW` stops working.
- Replace the bundled client identity if the vendor rotates it or before it
  expires on 2029-05-18.
- Treat endpoint, key, certificate, and APK-version values as vendor-controlled
  implementation details that may change without notice.
