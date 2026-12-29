"""Constants of the Uniview integration."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "uniview"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

SCAN_INTERVAL = timedelta(seconds=60)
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

# option: replay recordings as 720p H.264 (the cameras record H.265, which not every browser plays)
CONF_TRANSCODE = "transcode"
