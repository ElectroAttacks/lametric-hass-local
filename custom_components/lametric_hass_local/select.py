"""Select platform for LaMetric device configuration options."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import probatio as vol
from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)
from lametric import (
    BrightnessMode,
    DeviceModels,
    DeviceState,
    LaMetricApiError,
    LaMetricDevice,
    LaMetricPrivateDevice,
    ScreensaverConfig,
    ScreensaverConfigParams,
    ScreensaverModes,
)

from .const import (
    CONF_SCREENSAVER_ENABLED,
    CONF_SCREENSAVER_MODE,
    CONF_SCREENSAVER_MODE_PARAMS,
    SERVICE_SET_SCREENSAVER,
)
from .coordinator import LaMetricConfigEntry, LaMetricCoordinator, PrivateDeviceData
from .entity import LaMetricEntity, async_cleanup_stale_entities
from .helpers import lametric_api_exception_handler


@dataclass(frozen=True, kw_only=True)
class LaMetricSelectEntityDescription(SelectEntityDescription):
    """Description for a LaMetric select, including get/set accessors."""

    available: Callable[[DeviceState], bool]
    get_current: Callable[[DeviceState], str]
    set_current: Callable[[LaMetricDevice, str], Awaitable[Any]]


SELECTS = [
    LaMetricSelectEntityDescription(
        icon="mdi:brightness-auto",
        key="brightness_mode",
        translation_key="brightness_mode",
        entity_category=EntityCategory.CONFIG,
        options=[mode.value for mode in BrightnessMode],
        available=lambda state: state.model != DeviceModels.SKY,
        get_current=lambda state: state.display.brightness_mode.value,
        set_current=lambda device, option: device.set_display(
            brightness_mode=BrightnessMode(option)
        ),
    ),
]


@dataclass(frozen=True, kw_only=True)
class LaMetricPrivateSelectEntityDescription(SelectEntityDescription):
    """Description for a select backed by the undocumented Private API.

    Unlike :class:`LaMetricSelectEntityDescription`, options are not static:
    they are read from :class:`~.coordinator.PrivateDeviceData` on every
    update, since the device itself reports which values it currently
    supports (e.g. the languages a given firmware offers).
    """

    get_options: Callable[[PrivateDeviceData], list[str]]
    get_current: Callable[[PrivateDeviceData], str | None]
    set_current: Callable[
        [LaMetricPrivateDevice, PrivateDeviceData, str], Awaitable[Any]
    ]


PRIVATE_SELECTS = [
    LaMetricPrivateSelectEntityDescription(
        icon="mdi:translate",
        key="language",
        translation_key="language",
        entity_category=EntityCategory.CONFIG,
        get_options=lambda data: data.language_options,
        get_current=lambda data: data.language,
        set_current=lambda device, data, option: device.set_locale(
            f"{option}_{data.region or ''}"
        ),
    ),
    LaMetricPrivateSelectEntityDescription(
        icon="mdi:map-marker-radius",
        key="region",
        translation_key="region",
        entity_category=EntityCategory.CONFIG,
        get_options=lambda data: data.region_options,
        get_current=lambda data: data.region,
        set_current=lambda device, data, option: device.set_locale(
            f"{data.language or ''}_{option}"
        ),
    ),
    LaMetricPrivateSelectEntityDescription(
        icon="mdi:format-text-rotation-none",
        key="text_scroll_type",
        translation_key="text_scroll_type",
        entity_category=EntityCategory.CONFIG,
        get_options=lambda data: [value for value, _ in data.scroll_type_options],
        get_current=lambda data: data.scroll_type,
        set_current=lambda device, data, option: device.set_text_animation(option),
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LaMetricConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up LaMetric select entities for a config entry."""
    coordinator = config_entry.runtime_data
    serial_number = coordinator.data.serial_number

    async_cleanup_stale_entities(
        hass,
        config_entry,
        Platform.SELECT,
        {
            f"{serial_number}-{description.key}"
            for description in SELECTS
            if description.available(coordinator.data)
        }
        | {f"{serial_number}-{description.key}" for description in PRIVATE_SELECTS},
    )

    async_add_entities(
        [
            LaMetricSelectEntity(coordinator=coordinator, description=description)
            for description in SELECTS
            if description.available(coordinator.data)
        ]
        + [
            LaMetricPrivateSelectEntity(
                coordinator=coordinator, description=description
            )
            for description in PRIVATE_SELECTS
        ]
    )

    platform = async_get_current_platform()

    platform.async_register_entity_service(
        SERVICE_SET_SCREENSAVER,
        {
            vol.Required(CONF_SCREENSAVER_ENABLED): bool,
            vol.Optional(
                CONF_SCREENSAVER_MODE, default=ScreensaverModes.WHEN_DARK
            ): vol.Coerce(ScreensaverModes),
            vol.Optional(CONF_SCREENSAVER_MODE_PARAMS): dict,
        },
        "_async_set_screensaver",
    )


class LaMetricSelectEntity(LaMetricEntity, SelectEntity):
    """Select entity for choosing a configuration option on the LaMetric device."""

    entity_description: LaMetricSelectEntityDescription

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        description: LaMetricSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)

        self.entity_description = description
        self._attr_unique_id = f"{coordinator.data.serial_number}-{description.key}"

    @property
    def available(self) -> bool:
        """Return True when the coordinator is available and feature is supported."""
        return super().available and self.entity_description.available(
            self.coordinator.data
        )

    @property
    def current_option(self) -> str | None:
        """Return the currently active option."""
        return self.entity_description.get_current(self.coordinator.data)

    @lametric_api_exception_handler
    async def async_select_option(self, option: str) -> None:
        """Apply the selected option on the device."""
        await self.entity_description.set_current(self.coordinator.device, option)

        await self.coordinator.async_request_refresh()

    async def _async_set_screensaver(
        self,
        enabled: bool,
        mode: ScreensaverModes = ScreensaverModes.WHEN_DARK,
        mode_params: dict[str, Any] | None = None,
    ) -> None:
        """Configure the screensaver on the device."""
        params = (
            ScreensaverConfigParams.from_dict(mode_params)
            if isinstance(mode_params, dict)
            else ScreensaverConfigParams(enabled=False)
        )

        config = ScreensaverConfig(
            enabled=enabled,
            mode=mode,
            mode_params=params,
        )

        try:
            await self.coordinator.device.set_display(screensaver_config=config)
        except LaMetricApiError as error:
            raise HomeAssistantError(
                f"Failed to configure screensaver on LaMetric device at "
                f"{self.coordinator.device.host}."
            ) from error

        await self.coordinator.async_request_refresh()


class LaMetricPrivateSelectEntity(LaMetricEntity, SelectEntity):
    """Select entity backed by the undocumented Private API (``/api/v1``).

    Unlike :class:`LaMetricSelectEntity`, both the current option and the
    available options come from ``coordinator.private_data``, which is
    ``None`` while the Private API is unreachable or rejects the configured
    credentials - the entity reports unavailable in that case instead of
    failing.
    """

    entity_description: LaMetricPrivateSelectEntityDescription

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        description: LaMetricPrivateSelectEntityDescription,
    ) -> None:
        """Initialize the Private-API-backed select entity."""
        super().__init__(coordinator)

        self.entity_description = description
        self._attr_unique_id = f"{coordinator.data.serial_number}-{description.key}"

    @property
    def available(self) -> bool:
        """Return True when the coordinator reported options for this select."""
        return super().available and self.coordinator.private_data is not None

    @property
    def options(self) -> list[str]:
        """Return the options currently reported by the device."""
        if self.coordinator.private_data is None:
            return []

        return self.entity_description.get_options(self.coordinator.private_data)

    @property
    def current_option(self) -> str | None:
        """Return the currently active option."""
        if self.coordinator.private_data is None:
            return None

        return self.entity_description.get_current(self.coordinator.private_data)

    @lametric_api_exception_handler
    async def async_select_option(self, option: str) -> None:
        """Apply the selected option on the device."""
        assert self.coordinator.private_data is not None

        await self.entity_description.set_current(
            self.coordinator.private_device, self.coordinator.private_data, option
        )

        await self.coordinator.async_request_refresh()
