"""Constants of the Uniview integration."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "uniview"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CAMERA, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

SCAN_INTERVAL = timedelta(seconds=60)
# While the device does not answer (or keeps refusing, say after its password was changed) the polling slows down
# to this, so that Home Assistant cannot get the account locked by trying every minute.
MAX_BACKOFF = timedelta(minutes=15)
# Schedules, detection settings and disks change rarely: read them every SLOW_EVERY-th poll (and after a write).
SLOW_EVERY = 5

# A clock further from Home Assistant's than this raises a repair issue.
CLOCK_DRIFT_ISSUE_SECONDS = 60

# Disk status codes of the LAPI (Storage/Containers) and their names (translation keys of the status sensor).
DISK_STATUS = {
    0: "none",
    1: "unformatted",
    2: "formatting",
    3: "normal",
    4: "dormant",
    5: "abnormal",
    6: "switching",
    7: "discharged",
}
DISK_OK = 3

RECORD_MODES = ["off", "continuous", "event", "custom"]

# Bits of a recording's RecordType (LAPI document): which kind of event started it. A normal (scheduled) recording is
# bit 7; the NVR cuts a new segment when an event starts and marks it with the event's bit as well (128 -> 132).
RECORD_TYPES = {0: "manual", 2: "motion", 3: "alarm input", 4: "video loss", 5: "audio", 7: "scheduled",
                8: "face", 9: "line crossing", 10: "intrusion"}
EVENT_BITS = (2, 3, 4, 5, 8, 9, 10)

# Where the timeline card (frontend/) is served from, and the websocket command and clip address it is given.
FRONTEND_URL = "/uniview_static"
CARD_FILE = "surveillance-station-card.js"

# option: replay recordings as 720p H.264 (the cameras record H.265, which not every browser plays)
CONF_TRANSCODE = "transcode"
