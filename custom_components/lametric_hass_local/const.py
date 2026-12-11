"""Constants for the LaMetric Home Assistant integration."""

import logging
from datetime import timedelta
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "lametric_hass_local"

# All platforms loaded by this integration. Add new platforms here and forward
# their setup in __init__.py (async_setup_entry / async_unload_entry).
PLATFORMS = [
    Platform.BUTTON,
    Platform.LIGHT,  # SKY only – guarded by device model check in light.py
    Platform.IMAGE,  # SKY layout preview
    Platform.NUMBER,
    Platform.SCENE,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.UPDATE,
]

# How often the coordinator polls the device local API.
UPDATE_INTERVAL = timedelta(seconds=30)

# Slower cadence while the device receives a stream: its state and stream status
# are still read, but rarely, because the device is busy handling frames.
STREAMING_UPDATE_INTERVAL = timedelta(seconds=120)

# How often installed apps should be refreshed from the device API.
APPS_REFRESH_INTERVAL = timedelta(minutes=3)

# How often settings exposed by the undocumented Private API (/api/v1) are
# refreshed. These change rarely, so a slower cadence than APPS_REFRESH_INTERVAL
# is used to limit traffic to an endpoint that may not even be reachable.
PRIVATE_API_REFRESH_INTERVAL = timedelta(minutes=5)

# How often a pending login challenge is polled while the user confirms it
# on the device (button press, device password, or color pick).
PRIVATE_API_LOGIN_POLL_INTERVAL = timedelta(seconds=1)

# Consecutive connection failures before a "host unreachable" repair issue is
# raised, to avoid flagging brief network blips as a configuration problem.
HOST_UNREACHABLE_ISSUE_THRESHOLD: Final = 5

# Consecutive private API requests rejected with 401/403 before the "not paired"
# repair issue is raised, as a busy device may reject single requests.
PRIVATE_AUTH_ISSUE_THRESHOLD: Final = 3


LOGGER = logging.getLogger(__package__)

# Repair issue identifiers (suffixed with the config entry ID when created,
# since several entries/devices can each raise the same kind of issue).
ISSUE_PRIVATE_API_NOT_PAIRED: Final = "private_api_not_paired"
ISSUE_INVALID_API_KEY: Final = "invalid_api_key"
ISSUE_HOST_UNREACHABLE: Final = "host_unreachable"

# Config entry data keys for the Private API (/api/v1) login, obtained via the
# pairing step in the options flow. Used when an endpoint rejects the device
# API key (CONF_API_KEY) with an empty password.
CONF_PRIVATE_KEY: Final = "private_key"
CONF_PRIVATE_PASSWORD: Final = "private_password"


# Service field keys – shared between services.py and services.yaml.
CONF_CYCLES: Final = "cycles"
CONF_DATA: Final = "data"  # spike-chart data list
CONF_ICON_TYPE: Final = "icon_type"
CONF_LIFETIME: Final = "lifetime"  # reserved, not yet exposed in services
CONF_MESSAGE: Final = "message"
CONF_PRIORITY: Final = "priority"
CONF_SOUND: Final = "sound"

# Pixel-streaming service fields (SKY only).
CONF_STREAM_CONFIG: Final = "config"
CONF_STREAM_SESSION_ID: Final = "session_id"
CONF_STREAM_RGB_DATA: Final = "rgb_data"
CONF_STREAM_RENDERER: Final = "renderer"
CONF_STREAM_EFFECT: Final = "effect"
CONF_STREAM_FPS: Final = "fps"
CONF_STREAM_COLORS: Final = "colors"
CONF_STREAM_GRADIENT_ANGLE: Final = "gradient_angle"
CONF_STREAM_TRANSITION: Final = "transition"
CONF_STREAM_LIFT_BRIGHTNESS: Final = "lift_brightness"
CONF_STREAM_DYNAMICS: Final = "dynamics"
CONF_STREAM_CLOCK: Final = "clock"
CONF_STREAM_CLOCK_COLOR: Final = "clock_color"
CONF_STREAM_MASK: Final = "mask"
CONF_STREAM_MOTION: Final = "motion"
CONF_STREAM_FADING_PIXELS: Final = "fading_pixels"
STREAM_MASK_NONE: Final = "-1"
STREAM_STATUS_RECEIVING: Final = "receiving"


# Screensaver service fields.
CONF_SCREENSAVER_ENABLED: Final = "enabled"
CONF_SCREENSAVER_MODE: Final = "mode"
CONF_SCREENSAVER_MODE_PARAMS: Final = "mode_params"

# Private API (/api/v1) widget-settings service fields.
CONF_APP_PACKAGE: Final = "package"
CONF_APP_WIDGET: Final = "widget"
CONF_SETTINGS_CHANGES: Final = "changes"

# Service identifiers – must match the keys in services.yaml.
SERVICE_SEND_STREAM_DATA: Final = "send_stream_data"
SERVICE_GET_SKY_LAYOUT: Final = "get_sky_layout"
SERVICE_GET_SKY_MASKS: Final = "get_sky_masks"
SERVICE_SET_SCREENSAVER: Final = "set_screensaver"
SERVICE_SHOW_CHART: Final = "show_chart"
SERVICE_SHOW_MESSAGE: Final = "show_message"
SERVICE_START_STREAM: Final = "start_stream"
SERVICE_STOP_STREAM: Final = "stop_stream"
SERVICE_UPDATE_STREAM_RENDERER: Final = "update_stream_renderer"
SERVICE_UPDATE_WIDGET_SETTINGS: Final = "update_widget_settings"

# URL shown to the user during manual setup so they can look up their API key.
DEVICES_URL: Final = "https://developer.lametric.com/user/devices"
