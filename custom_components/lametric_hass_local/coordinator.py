"""Coordinator logic for LaMetric device state updates."""

from dataclasses import dataclass
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from lametric import (
    App,
    DeviceModels,
    DeviceState,
    LaMetricApiError,
    LaMetricAuthenticationError,
    LaMetricConnectionError,
    LaMetricDevice,
    LaMetricPrivateDevice,
    StreamState,
)

from .const import (
    APPS_REFRESH_INTERVAL,
    CONF_PRIVATE_KEY,
    CONF_PRIVATE_PASSWORD,
    DOMAIN,
    HOST_UNREACHABLE_ISSUE_THRESHOLD,
    ISSUE_HOST_UNREACHABLE,
    ISSUE_INVALID_API_KEY,
    LOGGER,
    PRIVATE_API_REFRESH_INTERVAL,
    UPDATE_INTERVAL,
)

type LaMetricConfigEntry = ConfigEntry[LaMetricCoordinator]


@dataclass
class PrivateDeviceData:
    """A snapshot of settings read from the undocumented Private API (/api/v1).

    Populated by LaMetricCoordinator on a slower cadence than the primary
    device state, since these settings rarely change. ``None`` fields mean the
    device did not report that value (e.g. the text animation currently
    selected – the Private API has no confirmed read endpoint for it yet).
    """

    autoupdate_enabled: bool | None
    language: str | None
    region: str | None
    language_options: list[str]
    region_options: list[str]
    scroll_type: str | None
    scroll_type_options: list[tuple[str, str]]  # (scroll_type, title)


class LaMetricCoordinator(DataUpdateCoordinator[DeviceState]):
    """Coordinator for polling a LaMetric device."""

    config_entry: LaMetricConfigEntry
    stream_state: StreamState | None
    apps: dict[str, App]
    private_data: PrivateDeviceData | None
    _last_apps_refresh: float | None
    _last_private_refresh: float | None
    _consecutive_connection_failures: int

    def __init__(self, hass: HomeAssistant, config_entry: LaMetricConfigEntry) -> None:
        """Set up the LaMetric device client and coordinator."""
        self.device = LaMetricDevice(
            host=config_entry.data[CONF_HOST],
            api_key=config_entry.data[CONF_API_KEY],
            session=async_get_clientsession(hass),
        )
        # The Private API accepts the device API key directly (empty password)
        # until the pairing step in the options flow stores dedicated
        # credentials obtained through the device's own login challenge.
        self.private_device = LaMetricPrivateDevice(
            host=config_entry.data[CONF_HOST],
            key=config_entry.data.get(CONF_PRIVATE_KEY)
            or config_entry.data[CONF_API_KEY],
            password=config_entry.data.get(CONF_PRIVATE_PASSWORD, ""),
            session=async_get_clientsession(hass),
        )
        self.stream_state = None
        self.apps = {}
        self.private_data = None
        self._last_apps_refresh = None
        self._last_private_refresh = None
        self._consecutive_connection_failures = 0

        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=UPDATE_INTERVAL,
        )

    async def _async_update_data(self) -> DeviceState:
        """Fetch the latest device state from the local API.

        Raises ConfigEntryAuthFailed on authentication errors so Home Assistant
        can prompt the user to re-enter credentials. Maps other API errors to
        UpdateFailed so the coordinator can retry on the next poll interval.
        """
        device_state = await self._async_fetch_device_state()
        await self._async_refresh_apps_if_needed()
        await self._async_refresh_stream_state(device_state)
        await self._async_refresh_private_data_if_needed(device_state)

        return device_state

    async def _async_fetch_device_state(self) -> DeviceState:
        """Fetch the current device state required by all coordinator consumers.

        Raises ConfigEntryAuthFailed on authentication errors, also recorded as
        a fixable repair issue since HA's own reauth flag only shows on the
        integration card. Raises UpdateFailed on other errors, additionally
        recording a repair issue after repeated connection failures in a row
        - a one-off network blip should not prompt the user to check the host.
        Both repair issues, and the consecutive-failure count, are cleared on
        the next successful fetch.
        """
        try:
            state = await self.device.state
        except LaMetricAuthenticationError as error:
            self._async_set_issue(
                ISSUE_INVALID_API_KEY, translation_key="invalid_api_key"
            )
            raise ConfigEntryAuthFailed from error

        except LaMetricConnectionError as error:
            self._consecutive_connection_failures += 1
            threshold = HOST_UNREACHABLE_ISSUE_THRESHOLD

            if self._consecutive_connection_failures >= threshold:
                self._async_set_issue(
                    ISSUE_HOST_UNREACHABLE, translation_key="host_unreachable"
                )

            raise UpdateFailed(
                f"Failed to connect to LaMetric device at {self.device.host}"
            ) from error

        except LaMetricApiError as error:
            raise UpdateFailed(
                f"Failed to fetch data from LaMetric device at {self.device.host}"
            ) from error

        self._consecutive_connection_failures = 0
        self._async_delete_issue(ISSUE_INVALID_API_KEY)
        self._async_delete_issue(ISSUE_HOST_UNREACHABLE)

        return state

    def _async_set_issue(self, issue_type: str, *, translation_key: str) -> None:
        """Create or refresh a fixable repair issue for this config entry."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{issue_type}_{self.config_entry.entry_id}",
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=translation_key,
            config_entry_id=self.config_entry.entry_id,
            data={"entry_id": self.config_entry.entry_id},
        )

    def _async_delete_issue(self, issue_type: str) -> None:
        """Delete a repair issue for this config entry, if it exists."""
        ir.async_delete_issue(
            self.hass, DOMAIN, f"{issue_type}_{self.config_entry.entry_id}"
        )

    async def _async_refresh_apps_if_needed(self) -> None:
        """Refresh installed apps on first load and then on a slower cadence."""
        if (
            self._last_apps_refresh is not None
            and monotonic() - self._last_apps_refresh
            < APPS_REFRESH_INTERVAL.total_seconds()
        ):
            return

        try:
            self.apps = await self.device.installed_apps
            self._last_apps_refresh = monotonic()
        except LaMetricAuthenticationError:
            LOGGER.debug(
                "Skipping installed apps refresh for %s because authentication "
                "failed outside the primary state poll",
                self.device.host,
            )
        except LaMetricApiError as error:
            LOGGER.debug(
                "Keeping cached installed apps for %s after refresh error: %s",
                self.device.host,
                error,
            )

    async def _async_refresh_stream_state(self, device_state: DeviceState) -> None:
        """Refresh SKY stream state without failing the primary coordinator poll."""
        if device_state.model != DeviceModels.SKY:
            self.stream_state = None
            return

        try:
            self.stream_state = await self.device.stream_state
        except LaMetricAuthenticationError:
            self.stream_state = None
            LOGGER.debug(
                "Skipping stream state refresh for %s because authentication "
                "failed outside the primary state poll",
                self.device.host,
            )
        except LaMetricApiError as error:
            self.stream_state = None
            LOGGER.debug(
                "Failed to refresh stream state for %s: %s",
                self.device.host,
                error,
            )

    async def _async_refresh_private_data_if_needed(
        self, device_state: DeviceState
    ) -> None:
        """Refresh Private API settings on first load and then on a slower cadence.

        The Private API is undocumented and reverse-engineered: plain HTTP on
        port 80 may be unreachable even when the documented device API works,
        and the device may reject the configured key on some firmware
        versions. Any failure here only clears ``private_data`` so dependent
        entities become unavailable - it never fails the primary coordinator
        update or triggers reauth.

        The legacy TIME (model "LM ...") is skipped entirely: its only login
        challenge asks for the web_admin password, which the user does not
        know, so the Private API is never offered for it.
        """
        if device_state.model == DeviceModels.LEGACY_TIME:
            self.private_data = None
            return

        if (
            self._last_private_refresh is not None
            and monotonic() - self._last_private_refresh
            < PRIVATE_API_REFRESH_INTERVAL.total_seconds()
        ):
            return

        # Set the timestamp before the attempt so a device without Private API
        # support is not retried until the next cadence, even on failure.
        self._last_private_refresh = monotonic()

        try:
            autoupdate = await self.private_device.get_autoupdate()
            locale = await self.private_device.get_locale()
            languages = await self.private_device.get_supported_locales("language")
            regions = await self.private_device.get_supported_locales("region")
            display = await self.private_device.get_display()
            animations = await self.private_device.get_text_animations()
        except LaMetricApiError as error:
            self.private_data = None
            LOGGER.debug(
                "Private API settings refresh failed for %s: %s",
                self.device.host,
                error,
            )
            return

        language, _, region = str(locale.get("locale") or "").partition("_")
        text = display.get("text")

        self.private_data = PrivateDeviceData(
            autoupdate_enabled=(autoupdate.get("auto_update") or {}).get("enabled"),
            language=language or None,
            region=region or None,
            language_options=languages,
            region_options=regions,
            # The device's GET /api/v1/display response has not been confirmed
            # to include the currently selected scroll_type, so this may stay
            # None even though set_text_animation() reliably writes it.
            scroll_type=text.get("scroll_type") if isinstance(text, dict) else None,
            scroll_type_options=[
                (
                    str(animation["scroll_type"]),
                    str(animation.get("title") or animation["scroll_type"]),
                )
                for animation in animations
                if animation.get("scroll_type")
            ],
        )
