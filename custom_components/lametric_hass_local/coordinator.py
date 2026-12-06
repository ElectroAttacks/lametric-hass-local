"""Coordinator logic for LaMetric device state updates."""

import asyncio
import re
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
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
    STREAM_MASK_NONE,
    STREAM_STATUS_RECEIVING,
    UPDATE_INTERVAL,
)
from .sky_layout import SkyLayout, parse_layout
from .sky_mask import rasterize_mask

type LaMetricConfigEntry = ConfigEntry[LaMetricCoordinator]

# The last device state of every entry. It outlives a coordinator, so that a
# recreated one does not have to ask a device that is streaming for its state.
STATE_CACHE_KEY = f"{DOMAIN}_state_cache"


def forget_cached_state(hass: HomeAssistant, entry_id: str) -> None:
    """Drop the remembered device state of a removed entry."""
    hass.data.get(STATE_CACHE_KEY, {}).pop(entry_id, None)


def sky_mask_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, str | None]]:
    """Create the per-entry store for the streaming mask choice."""
    return Store(hass, 1, f"{DOMAIN}.sky_mask.{entry_id}", atomic_writes=True)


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
    sky_layout: SkyLayout | None
    _last_layout_refresh: float | None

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
        self.stream_rendering = False
        self._stream_check_failed = False
        self.apps = {}
        self.private_data = None
        self._last_apps_refresh = None
        self._last_private_refresh = None
        self._consecutive_connection_failures = 0
        self.sky_layout = None
        self._last_layout_refresh = None
        self._mask_catalog: dict[str, tuple[str, str]] = {}
        self._last_mask_refresh: float | None = None
        self._mask_rasters: dict[tuple[str, SkyLayout, int, int], bytes] = {}
        self._mask_images: dict[str, bytes] = {}
        self.mask_catalog_revision = 0
        self.selected_mask_id: str | None = None
        self._mask_store = sky_mask_store(hass, config_entry.entry_id)
        self._mask_selection_lock = asyncio.Lock()
        self._mask_catalog_lock = asyncio.Lock()
        self._layout_lock = asyncio.Lock()

        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=UPDATE_INTERVAL,
        )

    @property
    def streaming(self) -> bool:
        """Return whether the device is busy receiving a stream.

        While it is, its HTTP API answers too slowly for regular polling, so
        everything that talks to the device must stay with light requests and
        serve cached data. True while a renderer of this integration streams
        and while the device itself reports that it receives frames, which
        also covers a stream this coordinator did not start, for example after
        the integration was reloaded.
        """
        return self.stream_rendering or (
            self.stream_state is not None
            and self.stream_state.status == STREAM_STATUS_RECEIVING
        )

    async def _async_update_data(self) -> DeviceState:
        """Fetch the latest device state from the local API.

        Raises ConfigEntryAuthFailed on authentication errors so Home Assistant
        can prompt the user to re-enter credentials. Maps other API errors to
        UpdateFailed so the coordinator can retry on the next poll interval.

        While the device streams only its stream status is checked and the data
        stays as it is. The first fetch after the coordinator was created still
        needs the device state, but then skips everything else.
        """
        if self.streaming and self.data is not None:
            await self._async_check_stream()
            return self.data

        if self.data is None and (cached := self._cached_state) is not None:
            # A recreated coordinator, for example after a reload, must not start
            # by asking a device that is streaming for its state.
            await self.async_refresh_stream_state()
            if self.streaming:
                return cached

        started = monotonic()
        device_state = await self._async_fetch_device_state()
        LOGGER.debug("Polled %s in %.2f s", self.device.host, monotonic() - started)
        self._cache_state(device_state)
        await self._async_refresh_stream_state(device_state)
        if self.streaming:
            return device_state

        await self._async_refresh_apps_if_needed()
        await self._async_refresh_private_data_if_needed(device_state)

        return device_state

    @property
    def _cached_state(self) -> DeviceState | None:
        """Return the remembered state, but only for a device that can stream."""
        state = self.hass.data.get(STATE_CACHE_KEY, {}).get(self.config_entry.entry_id)
        return state if state is not None and state.model == DeviceModels.SKY else None

    def _cache_state(self, state: DeviceState) -> None:
        self.hass.data.setdefault(STATE_CACHE_KEY, {})[self.config_entry.entry_id] = (
            state
        )

    async def async_set_stream_rendering(self, rendering: bool) -> None:
        """Tell the coordinator that a renderer of this integration (de)activates.

        Entities stay available when this switches on: a poll that failed while
        the stream started must not keep them unavailable until the next check.
        Switching off polls again, once the device no longer reports receiving.
        """
        if rendering == self.stream_rendering:
            return
        self.stream_rendering = rendering
        self._stream_check_failed = False
        if rendering:
            if not self.last_update_success and self.data is not None:
                self.async_set_updated_data(self.data)
            return
        await self.async_refresh_stream_state()
        await self.async_request_refresh()

    async def async_refresh_stream_state(self) -> None:
        """Refresh the stream state without failing; keep the old one on errors."""
        try:
            self.stream_state = await self.device.stream_state
        except (LaMetricApiError, TimeoutError, aiohttp.ClientError) as error:
            LOGGER.debug(
                "Failed to refresh stream state for %s: %s", self.device.host, error
            )

    async def _async_check_stream(self) -> None:
        """Check the stream while the device is busy; never fail the coordinator."""
        try:
            stream = await self.device.stream_state
        except (LaMetricApiError, TimeoutError, aiohttp.ClientError) as error:
            if not self._stream_check_failed:
                LOGGER.warning(
                    "Could not check the stream of %s: %s", self.device.host, error
                )
            self._stream_check_failed = True
            return
        self._stream_check_failed = False
        self.stream_state = stream
        if self.stream_rendering and stream.status != STREAM_STATUS_RECEIVING:
            LOGGER.warning(
                "%s reports stream status %s while a renderer is running",
                self.device.host,
                stream.status,
            )

    async def async_get_sky_layout(self) -> SkyLayout:
        """Return a recent validated layout, fetching it on demand."""
        async with self._layout_lock:
            if (
                self.sky_layout is not None
                and self._last_layout_refresh is not None
                and (
                    self.streaming
                    or monotonic() - self._last_layout_refresh
                    < PRIVATE_API_REFRESH_INTERVAL.total_seconds()
                )
            ):
                return self.sky_layout

            self.sky_layout = None
            self._last_layout_refresh = None
            try:
                layout = parse_layout(await self.private_device.get_layout())
            except ValueError as error:
                raise HomeAssistantError(f"Invalid SKY layout: {error}") from error
            self.sky_layout = layout
            self._last_layout_refresh = monotonic()
            return layout

    async def async_load_mask_selection(self) -> None:
        """Restore the selected streaming mask before entities become available."""
        data = await self._mask_store.async_load()
        if data is None:
            return
        if (
            not isinstance(data, dict)
            or "mask_id" not in data
            or (
                data["mask_id"] is not None
                and (
                    not isinstance(data["mask_id"], str)
                    or not data["mask_id"]
                    or data["mask_id"] == STREAM_MASK_NONE
                )
            )
        ):
            raise HomeAssistantError("Invalid stored SKY streaming mask selection")
        self.selected_mask_id = data["mask_id"]

    async def async_set_mask_selection(self, identifier: str | None) -> None:
        """Persist a valid mask selection and notify dependent entities."""
        async with self._mask_selection_lock:
            if identifier is not None:
                await self.async_get_sky_masks()
                if identifier not in self._mask_catalog:
                    raise HomeAssistantError(f"Unknown SKY mask: {identifier}")
            await self._mask_store.async_save({"mask_id": identifier})
            self.selected_mask_id = identifier
            self.async_update_listeners()

    async def async_get_sky_masks(self) -> list[dict[str, str]]:
        """Return the device's mask identifiers and names, without resource URLs."""
        async with self._mask_catalog_lock:
            return await self._async_get_sky_masks_locked()

    async def _async_get_sky_masks_locked(self) -> list[dict[str, str]]:
        """Refresh the catalog at most once while concurrent consumers wait."""
        if self._last_mask_refresh is None or (
            not self.streaming
            and monotonic() - self._last_mask_refresh
            >= PRIVATE_API_REFRESH_INTERVAL.total_seconds()
        ):
            masks: dict[str, tuple[str, str]] = {}
            for item in await self.private_device.get_panel_masks():
                if not isinstance(item, dict):
                    raise HomeAssistantError("Invalid SKY mask catalog")
                identifier, name, image = (
                    item.get("id"),
                    item.get("name"),
                    item.get("image"),
                )
                if identifier == STREAM_MASK_NONE:
                    continue
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or identifier in masks
                    or not isinstance(name, str)
                    or not isinstance(image, str)
                ):
                    raise HomeAssistantError("Invalid SKY mask catalog")
                try:
                    url = urlsplit(image)
                except ValueError as error:
                    raise HomeAssistantError(
                        "Invalid SKY mask resource path"
                    ) from error
                if (
                    url.query
                    or url.fragment
                    or not re.fullmatch(
                        r"/api/v1/resources/panel-masks/res/images/[A-Za-z0-9._-]+\.svg",
                        url.path,
                    )
                ):
                    raise HomeAssistantError("Invalid SKY mask resource path")
                masks[identifier] = (name, url.path)
            self._mask_catalog = masks
            self._mask_rasters.clear()
            self._mask_images.clear()
            self.mask_catalog_revision += 1
            self._last_mask_refresh = monotonic()
        return [
            {"id": identifier, "name": name}
            for identifier, (name, _) in self._mask_catalog.items()
        ]

    async def async_get_sky_mask(
        self, identifier: str, layout: SkyLayout, width: int, height: int
    ) -> bytes:
        """Download and rasterize a mask from this device only."""
        await self.async_get_sky_masks()
        if identifier not in self._mask_catalog:
            raise HomeAssistantError(f"Unknown SKY mask: {identifier}")
        cache_key = (identifier, layout, width, height)
        if cache_key in self._mask_rasters:
            return self._mask_rasters[cache_key]

        body = await self.async_get_sky_mask_image(identifier)
        revision = self.mask_catalog_revision
        try:
            mask = await self.hass.async_add_executor_job(
                rasterize_mask, body, layout.triangle, width, height
            )
        except ValueError as error:
            raise HomeAssistantError(f"Invalid SKY mask: {error}") from error
        if revision != self.mask_catalog_revision:
            return await self.async_get_sky_mask(identifier, layout, width, height)
        self._mask_rasters[cache_key] = mask
        return mask

    async def async_get_sky_mask_image(self, identifier: str) -> bytes:
        """Download a size-limited mask only from the configured device."""
        await self.async_get_sky_masks()
        if identifier not in self._mask_catalog:
            raise HomeAssistantError(f"Unknown SKY mask: {identifier}")
        if identifier in self._mask_images:
            return self._mask_images[identifier]
        path = self._mask_catalog[identifier][1]
        revision = self.mask_catalog_revision
        # Do not follow redirects: the private API cookie must stay on this device.
        session = async_get_clientsession(self.hass)
        try:
            async with (
                asyncio.timeout(self.private_device.request_timeout),
                session.get(
                    f"http://{self.private_device.host}{path}",
                    headers=self.private_device._headers(True),
                    allow_redirects=False,
                ) as response,
            ):
                if response.status != 200:
                    raise HomeAssistantError("Failed to download SKY mask")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 512 * 1024:
                        raise HomeAssistantError("SKY mask exceeds the size limit")
        except (aiohttp.ClientError, TimeoutError) as error:
            raise HomeAssistantError("Failed to download SKY mask") from error
        image = bytes(body)
        if revision != self.mask_catalog_revision:
            return await self.async_get_sky_mask_image(identifier)
        self._mask_images[identifier] = image
        return image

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
