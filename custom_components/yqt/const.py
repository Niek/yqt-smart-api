from __future__ import annotations

from datetime import timedelta

DOMAIN = "yqt"
TITLE = "YQT Smart"
MANUFACTURER = "YQT Smart"

CONF_LOGINNAME = "loginname"
CONF_PASSWORD = "password"
CONF_REGION = "region"
CONF_PROTOCOL = "protocol"

PROTOCOL_YQT = "yqt"
PROTOCOL_SETRACKER2 = "setracker2"
DEFAULT_PROTOCOL = PROTOCOL_YQT
PROTOCOLS = (PROTOCOL_YQT, PROTOCOL_SETRACKER2)

SERVICE_SET_DND_SCHEDULE = "set_dnd_schedule"
ATTR_PERIODS = "periods"

POLL_INTERVAL = timedelta(minutes=5)
LOCATION_STALE_AFTER = timedelta(minutes=30)
REQUEST_LOCATION_REFRESH_DELAY = 20
LOCATION_CHECK_DELAYS = (REQUEST_LOCATION_REFRESH_DELAY, 35, 50)
LOCATION_CHECK_TIMEOUT = 10
LOCATION_CLOCK_SKEW = timedelta(seconds=30)

# Settings change less often than location and are polled independently.
SETTINGS_POLL_INTERVAL = timedelta(minutes=30)
