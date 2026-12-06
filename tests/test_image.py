"""Tests for the SKY preview image entity."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from lametric.device_states import DeviceState

from custom_components.lametric_hass_local.image import LaMetricSkyPreview
from custom_components.lametric_hass_local.sky_layout import parse_layout
from tests.test_sky_layout import _layout


def _entity() -> tuple[LaMetricSkyPreview, MagicMock]:
    coordinator = MagicMock()
    coordinator.data.serial_number = "serial"
    coordinator.data.wifi.mac = "11:22:33:44:55:66"
    coordinator.data.bluetooth.mac = None
    coordinator.selected_mask_id = None
    coordinator.mask_catalog_revision = 1
    coordinator.async_get_sky_layout = AsyncMock(return_value=parse_layout(_layout()))
    coordinator.async_get_sky_mask_image = AsyncMock(return_value=b"mask")
    hass = MagicMock()

    async def render(_function, _layout, svg):
        return b"plain" if svg is None else b"preview-" + svg

    hass.async_add_executor_job = AsyncMock(side_effect=render)
    with patch(
        "custom_components.lametric_hass_local.image.ImageEntity.__init__",
        return_value=None,
    ):
        entity = LaMetricSkyPreview(hass, coordinator)
    entity.hass = hass
    return entity, coordinator


def test_preview_shows_layout_without_mask_and_reports_mask_error() -> None:
    entity, coordinator = _entity()
    with patch.object(entity, "async_write_ha_state"):
        asyncio.run(entity._async_refresh())
        assert asyncio.run(entity.async_image()) == b"plain"
        coordinator.selected_mask_id = "missing"
        coordinator.async_get_sky_mask_image = AsyncMock(
            side_effect=HomeAssistantError("Unknown mask")
        )
        asyncio.run(entity._async_refresh())
    assert asyncio.run(entity.async_image()) == b"plain"
    assert entity.extra_state_attributes["preview_status"] == "mask_unavailable"


def test_preview_discards_mask_load_after_selection_changes() -> None:
    async def scenario() -> None:
        entity, coordinator = _entity()
        coordinator.selected_mask_id = "old"
        started = asyncio.Event()
        finish = asyncio.Event()

        async def load(identifier):
            if identifier == "old":
                started.set()
                await finish.wait()
            return identifier.encode()

        coordinator.async_get_sky_mask_image = AsyncMock(side_effect=load)
        with patch.object(entity, "async_write_ha_state"):
            task = asyncio.create_task(entity._async_refresh())
            await started.wait()
            coordinator.selected_mask_id = "new"
            entity._generation += 1
            finish.set()
            await task
        assert await entity.async_image() == b"preview-new"
        assert entity.extra_state_attributes["selected_mask_id"] == "new"

    asyncio.run(scenario())


async def test_image_entity_initializes_with_home_assistant(
    hass: HomeAssistant,
) -> None:
    coordinator = MagicMock()
    coordinator.data.serial_number = "serial"
    coordinator.data.wifi.mac = "11:22:33:44:55:66"
    coordinator.data.bluetooth.mac = None
    coordinator.selected_mask_id = None
    entity = LaMetricSkyPreview(hass, coordinator)
    assert entity.unique_id == "serial-sky_preview"
    assert entity.state_attributes["access_token"]


async def test_image_entity_registers_and_renders_in_home_assistant(
    hass: HomeAssistant, device_state: DeviceState
) -> None:
    import logging
    from datetime import timedelta

    from homeassistant.helpers.entity_platform import EntityPlatform

    coordinator = MagicMock()
    coordinator.data = device_state
    coordinator.selected_mask_id = None
    coordinator.mask_catalog_revision = 0
    coordinator.last_update_success = True
    coordinator.async_add_listener.return_value = lambda: None
    coordinator.async_get_sky_layout = AsyncMock(return_value=parse_layout(_layout()))
    entity = LaMetricSkyPreview(hass, coordinator)
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="image",
        platform_name="lametric_hass_local",
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()
    assert entity.entity_id is not None
    state = hass.states.get(entity.entity_id)
    assert state is not None and state.state != "unavailable"
    image = await entity.async_image()
    assert image is not None and image.startswith(b"\x89PNG")
    await platform.async_reset()
