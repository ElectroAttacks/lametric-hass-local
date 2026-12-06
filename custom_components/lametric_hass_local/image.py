"""Static SKY layout preview."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from lametric import DeviceModels, LaMetricApiError

from .const import LOGGER
from .coordinator import LaMetricConfigEntry, LaMetricCoordinator
from .entity import LaMetricEntity, async_cleanup_stale_entities
from .sky_layout import SkyLayout
from .sky_mask import render_preview


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LaMetricConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the layout preview for SKY devices."""
    coordinator = config_entry.runtime_data
    unique_id = f"{coordinator.data.serial_number}-sky_preview"
    is_sky = coordinator.data.model == DeviceModels.SKY
    async_cleanup_stale_entities(
        hass, config_entry, Platform.IMAGE, {unique_id} if is_sky else set()
    )
    if is_sky:
        async_add_entities([LaMetricSkyPreview(hass, coordinator)])


class LaMetricSkyPreview(LaMetricEntity, ImageEntity):
    """Show the SKY layout and selected streaming mask."""

    _attr_translation_key = "sky_preview"
    _attr_content_type = "image/png"

    def __init__(self, hass: HomeAssistant, coordinator: LaMetricCoordinator) -> None:
        """Initialize the image entity and its cached preview."""
        LaMetricEntity.__init__(self, coordinator)
        ImageEntity.__init__(self, hass)
        self._attr_unique_id = f"{coordinator.data.serial_number}-sky_preview"
        self._image: bytes | None = None
        self._plain_image: bytes | None = None
        self._plain_layout: SkyLayout | None = None
        self._rendered_key: tuple[SkyLayout, str | None, int] | None = None
        self._preview_selection: str | None = None
        self._status: str | None = None
        self._generation = 0
        self._refresh_task: asyncio.Task[None] | None = None

    @property
    def available(self) -> bool:
        """An image requires a usable layout and a reachable coordinator."""
        return super().available and self._image is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Explain when the selected mask could not be displayed."""
        return {
            "selected_mask_id": self.coordinator.selected_mask_id,
            "preview_status": self._status,
        }

    async def async_image(self) -> bytes | None:
        """Return the cached PNG without triggering another refresh."""
        return self._image

    async def async_added_to_hass(self) -> None:
        """Start the initial preview refresh."""
        await super().async_added_to_hass()
        self._schedule_refresh()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel an unfinished refresh."""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._generation += 1
        if self._preview_selection != self.coordinator.selected_mask_id:
            self._set_image(self._plain_image)
            self._rendered_key = None
            self._status = "loading"
            self._preview_selection = self.coordinator.selected_mask_id
        self._schedule_refresh()
        super()._handle_coordinator_update()

    @callback
    def _schedule_refresh(self) -> None:
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.hass.async_create_task(self._async_refresh())

    @callback
    def _set_image(self, image: bytes | None) -> None:
        if self._image != image:
            self._image = image
            self._attr_image_last_updated = dt_util.utcnow()

    async def _async_refresh(self) -> None:
        while True:
            generation = self._generation
            selected = self.coordinator.selected_mask_id
            status: str | None = None
            try:
                layout = await self.coordinator.async_get_sky_layout()
                if self._plain_layout != layout or self._plain_image is None:
                    plain = await self.hass.async_add_executor_job(
                        render_preview, layout, None
                    )
                else:
                    plain = self._plain_image
            except (LaMetricApiError, HomeAssistantError, ValueError, OSError) as error:
                if generation != self._generation:
                    continue
                LOGGER.warning("Could not render SKY layout preview: %s", error)
                self._plain_image = None
                self._plain_layout = None
                self._rendered_key = None
                self._set_image(None)
                self._status = "layout_unavailable"
                self.async_write_ha_state()
                return

            preview = plain
            key: tuple[SkyLayout, str | None, int] | None
            if selected is not None:
                try:
                    svg = await self.coordinator.async_get_sky_mask_image(selected)
                    key = (layout, selected, self.coordinator.mask_catalog_revision)
                    if self._rendered_key == key and self._image is not None:
                        preview = self._image
                    else:
                        preview = await self.hass.async_add_executor_job(
                            render_preview, layout, svg
                        )
                except (
                    LaMetricApiError,
                    HomeAssistantError,
                    ValueError,
                    OSError,
                ) as error:
                    if generation != self._generation:
                        continue
                    LOGGER.warning("Could not render selected SKY mask: %s", error)
                    status = "mask_unavailable"
                    key = None
            else:
                key = (layout, None, self.coordinator.mask_catalog_revision)
            if generation != self._generation:
                continue
            if key is not None and key[2] != self.coordinator.mask_catalog_revision:
                continue
            self._plain_layout = layout
            self._plain_image = plain
            self._rendered_key = key
            self._preview_selection = selected
            self._status = status
            self._set_image(preview)
            self.async_write_ha_state()
            return
