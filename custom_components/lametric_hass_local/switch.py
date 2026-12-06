"""Switch platform for LaMetric device controls."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from lametric import DeviceModels, DeviceState, LaMetricDevice, LaMetricPrivateDevice

from .coordinator import LaMetricConfigEntry, LaMetricCoordinator, PrivateDeviceData
from .entity import LaMetricEntity, async_cleanup_stale_entities
from .helpers import lametric_api_exception_handler


@dataclass(frozen=True, kw_only=True)
class LaMetricSwitchEntityDescription(SwitchEntityDescription):
    """Entity description for a LaMetric switch.

    Extends :class:`SwitchEntityDescription` with callable fields
    for reading availability, state, and issuing set commands.
    """

    available: Callable[[DeviceState], bool]
    get_state: Callable[[DeviceState], bool]
    set_state: Callable[[LaMetricDevice, bool], Awaitable[Any]]


SWITCHES = [
    LaMetricSwitchEntityDescription(
        icon="mdi:monitor-eye",
        key="display_on",
        translation_key="display_on",
        entity_category=EntityCategory.CONFIG,
        available=lambda state: (
            state.display.on is not None and state.model != DeviceModels.SKY
        ),
        get_state=lambda state: bool(state.display.on),
        set_state=lambda device, on: device.set_display(on=on),
    ),
    LaMetricSwitchEntityDescription(
        icon="mdi:bluetooth",
        key="bluetooth_active",
        translation_key="bluetooth_active",
        entity_category=EntityCategory.CONFIG,
        available=lambda state: state.bluetooth.available,
        get_state=lambda state: state.bluetooth.active or False,
        set_state=lambda device, active: device.set_bluetooth(active=active),
    ),
]


@dataclass(frozen=True, kw_only=True)
class LaMetricPrivateSwitchEntityDescription(SwitchEntityDescription):
    """Entity description for a switch backed by the undocumented Private API.

    Unlike :class:`LaMetricSwitchEntityDescription`, state is read from
    :class:`~.coordinator.PrivateDeviceData` instead of the documented device
    API's ``DeviceState``.
    """

    get_state: Callable[[PrivateDeviceData], bool | None]
    set_state: Callable[[LaMetricPrivateDevice, bool], Awaitable[Any]]


PRIVATE_SWITCHES = [
    LaMetricPrivateSwitchEntityDescription(
        icon="mdi:cloud-download-outline",
        key="autoupdate",
        translation_key="autoupdate",
        entity_category=EntityCategory.CONFIG,
        get_state=lambda data: data.autoupdate_enabled,
        set_state=lambda device, enabled: device.set_autoupdate(enabled),
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LaMetricConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up LaMetric switch entities for a config entry.

    Switch entities are not created for the SKY model, which lacks
    the hardware controls exposed by these switches. Private-API-backed
    switches are always created; they become unavailable instead when the
    Private API cannot be reached or rejects the configured credentials.
    """

    coordinator = config_entry.runtime_data
    serial_number = coordinator.data.serial_number

    async_cleanup_stale_entities(
        hass,
        config_entry,
        Platform.SWITCH,
        {
            f"{serial_number}-{description.key}"
            for description in SWITCHES
            if description.available(coordinator.data)
        }
        | {f"{serial_number}-{description.key}" for description in PRIVATE_SWITCHES},
    )

    async_add_entities(
        [
            LaMetricSwitchEntity(coordinator=coordinator, description=description)
            for description in SWITCHES
            if description.available(coordinator.data)
        ]
        + [
            LaMetricPrivateSwitchEntity(
                coordinator=coordinator, description=description
            )
            for description in PRIVATE_SWITCHES
        ]
    )


class LaMetricSwitchEntity(LaMetricEntity, SwitchEntity):
    """Switch entity representing a controllable LaMetric device feature."""

    entity_description: LaMetricSwitchEntityDescription

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        description: LaMetricSwitchEntityDescription,
    ) -> None:
        """Initialize the LaMetric switch entity."""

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
    def is_on(self) -> bool:
        """Return the current on/off state of the switch."""
        return self.entity_description.get_state(self.coordinator.data)

    @lametric_api_exception_handler  # type: ignore[arg-type]
    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn the switch on."""
        await self.entity_description.set_state(self.coordinator.device, True)

        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler  # type: ignore[arg-type]
    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn the switch off."""
        await self.entity_description.set_state(self.coordinator.device, False)

        await self.coordinator.async_request_refresh()


class LaMetricPrivateSwitchEntity(LaMetricEntity, SwitchEntity):
    """Switch entity backed by the undocumented Private API (``/api/v1``).

    Unlike :class:`LaMetricSwitchEntity`, state comes from
    ``coordinator.private_data``, which is ``None`` while the Private API is
    unreachable or rejects the configured credentials - the entity reports
    unavailable in that case instead of failing.
    """

    entity_description: LaMetricPrivateSwitchEntityDescription

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        description: LaMetricPrivateSwitchEntityDescription,
    ) -> None:
        """Initialize the Private-API-backed switch entity."""

        super().__init__(coordinator)

        self.entity_description = description
        self._attr_unique_id = f"{coordinator.data.serial_number}-{description.key}"

    @property
    def available(self) -> bool:
        """Return True when the coordinator reported a value for this switch."""
        if not super().available or self.coordinator.private_data is None:
            return False

        return (
            self.entity_description.get_state(self.coordinator.private_data) is not None
        )

    @property
    def is_on(self) -> bool:
        """Return the current on/off state of the switch."""
        assert self.coordinator.private_data is not None
        return bool(self.entity_description.get_state(self.coordinator.private_data))

    @lametric_api_exception_handler  # type: ignore[arg-type]
    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn the switch on."""
        await self.entity_description.set_state(self.coordinator.private_device, True)

        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler  # type: ignore[arg-type]
    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn the switch off."""
        await self.entity_description.set_state(self.coordinator.private_device, False)

        await self.coordinator.async_request_refresh()
