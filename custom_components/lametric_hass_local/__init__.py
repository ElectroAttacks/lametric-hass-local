"""LaMetric Local integration for Home Assistant.

Provides local polling of LaMetric devices via the device API and exposes
Button, Light (LaMetric SKY only), and Scene entity platforms.
"""

from homeassistant.components.notify.legacy import async_reload as notify_async_reload
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import discovery
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType
from lametric import DeviceModels

from .const import CONF_PRIVATE_KEY, DOMAIN, ISSUE_PRIVATE_API_NOT_PAIRED, PLATFORMS
from .coordinator import LaMetricConfigEntry, LaMetricCoordinator, sky_mask_store
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the LaMetric integration (config-entry only, no YAML setup)."""

    async_setup_services(hass)

    return True


async def async_setup_entry(
    hass: HomeAssistant, config_entry: LaMetricConfigEntry
) -> bool:
    """Initialize the coordinator and forward platform setup."""

    coordinator = LaMetricCoordinator(hass, config_entry)

    await coordinator.async_config_entry_first_refresh()
    if coordinator.data.model == DeviceModels.SKY:
        await coordinator.async_load_mask_selection()

    config_entry.runtime_data = coordinator

    _async_update_pairing_issue(hass, config_entry)

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    hass.async_create_task(
        discovery.async_load_platform(
            hass,
            Platform.NOTIFY,
            DOMAIN,
            {CONF_NAME: coordinator.data.name, "entry_id": config_entry.entry_id},
            {},
        )
    )

    return True


@callback
def _async_update_pairing_issue(
    hass: HomeAssistant, config_entry: LaMetricConfigEntry
) -> None:
    """Remind the user to pair the undocumented Private API, until they do.

    The issue is purely informational and ignorable - most entities work
    fine with the device API key alone - but it gives a reusable, discoverable
    entry point to pair a device after the fact, via Settings > Repairs.

    The legacy TIME (model "LM ...") is skipped entirely: its only login
    challenge asks for the web_admin password, which the user does not know,
    so the Private API can never be paired there.
    """
    issue_id = f"{ISSUE_PRIVATE_API_NOT_PAIRED}_{config_entry.entry_id}"

    if (
        config_entry.data.get(CONF_PRIVATE_KEY)
        or config_entry.runtime_data.data.model == DeviceModels.LEGACY_TIME
    ):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="private_api_not_paired",
        config_entry_id=config_entry.entry_id,
        data={"entry_id": config_entry.entry_id},
    )


async def async_unload_entry(
    hass: HomeAssistant, config_entry: LaMetricConfigEntry
) -> bool:
    """Unload all platforms for the given config entry."""

    if unload_ok := await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    ):
        await notify_async_reload(hass, DOMAIN)

    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant, config_entry: LaMetricConfigEntry
) -> None:
    """Remove only this entry's saved streaming mask selection."""
    await sky_mask_store(hass, config_entry.entry_id).async_remove()
