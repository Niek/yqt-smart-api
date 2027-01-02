# YQT Smart

Unofficial Home Assistant integration and Python client for GPS kids' smartwatches that use the YQT Smart cloud. The same backend powers white-label apps such as SeTracker, SeTracker 2 and CarePro+, so watches paired with those apps should work too.

Log in with the same account you use in the phone app. API details are documented in [`REVERSE_ENGINEERING.md`](REVERSE_ENGINEERING.md).

## Compatible watches

Confirmed working:

- FREEBOT `T53` ([Amazon](https://www.amazon.com/FREEBOT-Parental-Controls-Emergency-Birthday/dp/B0DRBPY8QC?th=1&linkCode=ll2&tag=nivadema-20&language=en_US&ref_=as_li_ss_tl))
- PTHTECHUS `PTH-G4-S02` ([Amazon](https://www.amazon.com/dp/B09198QYX8?th=1&linkCode=ll2&tag=nivadema-20&language=en_US&ref_=as_li_ss_tl))
- PTHTECHUS `PTH-G4-S07` ([Amazon](https://www.amazon.com/dp/B0B12MC8FP?th=1&linkCode=ll2&tag=nivadema-20&language=en_US&ref_=as_li_ss_tl))
- Tixpc `G31` ([Amazon](https://www.amazon.com/dp/B0DJVSDGT5?th=1&linkCode=ll2&tag=nivadema-20&language=en_US&ref_=as_li_ss_tl))
- tykjszgs `LT31` ([Amazon](https://www.amazon.com/dp/B0CZ6G69WY?th=1&linkCode=ll2&tag=nivadema-20&language=en_US&ref_=as_li_ss_tl))
- Protectly `PROT012` ([Amazon.nl](https://www.amazon.nl/dp/B0HGQXBBKT?tag=nivadema-20))
- Wonlex `KT13` ([Wonlex](https://www.iwonlex.net/products/wonlex-4g-kids-time-gps-wifi-kids-video-calling-smart-watch-kt13/))
- Wonlex `KT15` ([Wonlex](https://www.iwonlex.net/products/wonlex-4g-kids-time-gps-wifi-kids-video-calling-smart-watch-kt15-2/))
- Wonlex `KT18 Pro` ([DinoKids](https://dinokidsbd.com/product/wonlex-kt18-pro-kids-smart-watch-dual-camera/))
- Wonlex `KT31` ([Wonlex](https://www.iwonlex.net/products/wonlex-4g-amoled-screen-gps-android-8-1-kids-videocall-smartwatch-kt31/))
- Wonlex `KT36` ([Wonlex](https://www.iwonlex.net/products/kt36-ultra-slim-4g-android-smartwatch-with-esim-google-play-whatsapp-2025/))
- Wonlex `KT37` ([Wonlex](https://www.iwonlex.net/products/kt37-ai-powered-ultra-slim-4g-amoled-gps-smartwatch-with-android---google-play/))
- `K26` ([AliExpress](https://www.aliexpress.com/item/1005006163649792.html))
- `GTQ68NO` ([montre-enfant.com](https://www.montre-enfant.com/produit/traceur-gps-enfant-4g-avec-bouton-d-appel-sos-modele-gtq68no))
- Garett Kids `Vibe AI 4G` ([garett.com.pl](https://garett.com.pl/produkt/smartwatch-garett-kids-vibe-ai-4g-czarny/))
- Blackview `Z30` ([Blackview](https://blackviewphones.com/en/product/blackview-z30-smartwatch-for-kids/))

## Home Assistant

### Install via Marketplace

Available in the [Home Assistant Marketplace](https://www.home-assistant.io/integrations/marketplace/) catalog. Marketplace is built into Home Assistant 2026.11 and later and replaces HACS.

[![Open your Home Assistant instance and open YQT Smart in Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Niek&repository=yqt-smart-api&category=integration)

1. Click the button above, or go to **Settings → Marketplace** and search for **YQT Smart**.
2. Open the repository, select **Install**, and confirm the installation.
3. Restart Home Assistant if prompted, then follow [Setup](#setup).

Existing HACS installations migrate to Marketplace automatically when Home Assistant starts after the upgrade. There is no need to reinstall this integration.

On Home Assistant versions before 2026.11, use HACS: search for **YQT Smart**, select **Download**, and restart Home Assistant. The button above also works with HACS.

### Install manually

Copy `custom_components/yqt` into your Home Assistant `custom_components` directory and restart.

### Updates

Marketplace updates appear under **Settings → Updates**. Install the update there, then restart Home Assistant to apply it.

### Setup

Go to **Settings → Devices & services → Add integration**, search for `YQT Smart`, and select your API protocol, region, account and password.

- **YQT (`yqt`)**: default protocol, preserving existing behavior.
- **SeTracker2 (`setracker2`)**: experimental alternative protocol. Use it if your account works with the SeTracker2 CLI protocol but fails to authenticate using YQT.

Existing users can switch between YQT and SeTracker2 using **Settings > Devices & services > YQT Smart > Reconfigure**. The integration validates the saved credentials before applying the new protocol, without removing or recreating the config entry.

The SeTracker2 protocol currently supports only ASCII account names and passwords without NUL characters. This restriction is checked during initial setup, reauthentication and reconfiguration.

SeTracker2 has been tested with a G36F watch in Europe, including login, device discovery, location reads and the **Request location** button. Writing Do Not Disturb (DND) schedules still requires live testing with this protocol.

Existing configuration entries without a protocol setting continue to use YQT.

Each watch becomes a device with:

- a `device_tracker` with the last known position
- battery, last-fix and speed sensors
- a position source sensor showing GPS, cell towers (LBS), or Wi-Fi for the last fix
- a read-only location update mode sensor on watches with shared settings (`DC == 2`)
- a stale-location binary sensor
- a button to request a fresh location
- a button to take a photo with the watch's default camera, and an image entity with the latest photo (both disabled by default)
- diagnostic sensors for nearby Wi-Fi access points and cell towers (disabled by default)
- a Do Not Disturb schedule sensor for supported watches (`DC == 2`), with
  enabled periods and weekday names in its attributes; this is not the current DND state

With the YQT protocol, Home Assistant connects directly to the regional YQT
MQTT server over TLS on port 8883. No local MQTT broker is needed. A location
notification triggers a position check for that watch. If **Request location**
is acknowledged and no fresh fix arrives, Home Assistant checks again after
20 seconds. Each watch has its own timer. Both YQT and SeTracker2 keep
polling every five minutes. A photo notification refreshes **Last photo** in
the same way.

Battery readings can update without changing the last fix or its source.
**Location update mode** shows how often the watch is configured to report
its position. Sleep mode means manual positioning. Home Assistant reads this
setting alongside the DND schedule every 30 minutes.

If **Request location** loses the server reply, the integration checks for
a newer fix at 20, 35 and 50 seconds without sending the command again.
Overlapping presses for the same watch share the pending request. If the
button reports an unconfirmed request, check **Last fix** before retrying.

**Take photo** and **Last photo** are disabled by default. Once enabled, the
button also responds to `button.press` actions that target the whole watch or
its area. It uses the watch's default camera. Home Assistant then checks the
Photo Wall for about 90 seconds and shows the new picture in **Last photo**,
with its capture time in the `taken` attribute. If nothing arrives, a
notification says so. At startup the newest remote photo is loaded, but
none is taken. Only the latest picture is kept, in memory. It can show other
people, so consider who has access to your dashboards. Photos have been tested
on a Blackview Z30. Watches without a remote camera won't return a picture.

The integration also registers a **`yqt.set_dnd_schedule`** service to write
the schedule, usable from Developer Tools, scripts, or automations:

```yaml
action: yqt.set_dnd_schedule
target:
  device_id: YOUR_WATCH_DEVICE_ID
data:
  periods:
    - "08:00-15:00:mon,tue,wed,thu,fri"
```

The action replaces all four schedule slots; omitted slots are cleared. Pass
`periods: []` explicitly to clear the schedule. Times use the watch's local
clock and must be on the same day, with start before end. Only watches
advertising `DC == 2` are supported. The sensor refreshes after a successful
write and every 30 minutes. Empty slots and periods switched off in the app
are omitted from readback; a per-watch settings read error shows unknown.

Device, entity, area and label targets are supported. Unsupported watches
are skipped; the action fails if no supported watch matches. Updates are
sequential, not atomic: if a write fails, earlier writes remain applied and
later watches are not updated.

## Command-line client

With [uv](https://docs.astral.sh/uv/) installed:

```bash
./yqt_client.py --region europe --account YOUR_EMAIL --password YOUR_PASSWORD devices
./yqt_client.py --region europe --account YOUR_EMAIL --password YOUR_PASSWORD last-position --did YOUR_DEVICE_ID
./yqt_client.py --region europe --account YOUR_EMAIL --password YOUR_PASSWORD fresh-position --did YOUR_DEVICE_ID
./yqt_client.py --region europe --account YOUR_EMAIL --password YOUR_PASSWORD find-settings --did YOUR_DEVICE_ID
./yqt_client.py --region europe --account YOUR_EMAIL --password YOUR_PASSWORD set-dnd --did YOUR_DEVICE_ID --period 08:00-15:00:mon,tue,wed,thu,fri
```

You can also use `--protocol setracker2` for the [SeTracker2 protocol](SETRACKER2_PROTOCOL.md).

Run `./yqt_client.py --help` for all commands. The CLI and integration share the same code in `custom_components/yqt/core/`.

`set-dnd` uses the same full-schedule replacement semantics. Supply `--period`
or explicitly use `--clear` to clear the schedule; log in to load the watch's
capability metadata.

## Disclaimer

Not affiliated with YQT or any watch vendor. The vendor can change the API at any time, which may break this project.
