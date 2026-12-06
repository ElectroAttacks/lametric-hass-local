"""Entity base classes for the LaMetric integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import (
    CONNECTION_BLUETOOTH,
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOGGER
from .coordinator import LaMetricCoordinator


@callback
def async_cleanup_stale_entities(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    platform_domain: str,
    known_unique_ids: set[str],
) -> None:
    """Remove registry entries no longer provided by a platform's setup.

    Entity descriptions are sometimes renamed, removed, or gated behind a
    predicate (e.g. device model, or Private API support) that can change
    between integration versions. Without this, such entities would linger in
    the registry forever, permanently unavailable. Call this once per
    platform, after building the list of entities it is about to add, with
    the unique IDs of that list.
    """

    entity_registry = er.async_get(hass)

    for entry in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        if entry.domain == platform_domain and entry.unique_id not in known_unique_ids:
            entity_registry.async_remove(entry.entity_id)


class LaMetricEntity(CoordinatorEntity[LaMetricCoordinator]):
    """Base entity backed by the LaMetric coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: LaMetricCoordinator) -> None:
        """Build shared device metadata for all LaMetric entities."""

        super().__init__(coordinator)

        LOGGER.debug(
            "Building device info for %s (model=%s, os_version=%s, type=%s)",
            coordinator.data.serial_number,
            coordinator.data.model,
            coordinator.data.os_version,
            type(coordinator.data.os_version).__name__,
        )

        connections = {(CONNECTION_NETWORK_MAC, format_mac(coordinator.data.wifi.mac))}

        if coordinator.data.bluetooth.mac is not None:
            # Add Bluetooth connection when the device reports a Bluetooth MAC
            connections.add(
                (CONNECTION_BLUETOOTH, format_mac(coordinator.data.bluetooth.mac))
            )

        self._attr_device_info = DeviceInfo(
            connections=connections,
            identifiers={(DOMAIN, coordinator.data.serial_number)},
            manufacturer="LaMetric Inc.",
            model_id=coordinator.data.model,
            name=coordinator.data.name,
            sw_version=str(coordinator.data.os_version),
            serial_number=coordinator.data.serial_number,
            configuration_url=f"https://{coordinator.data.wifi.ipv4}",
        )
