"""Scene platform for LaMetric app/widget activation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio as vol
from homeassistant.components.scene import Scene as SceneEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from lametric.device_apps import App, Widget

from .const import DOMAIN
from .coordinator import LaMetricConfigEntry, LaMetricCoordinator
from .entity import LaMetricEntity
from .helpers import lametric_api_exception_handler
from .services import WidgetActionServices, _build_action_schema


def _scene_unique_id(serial_number: str, app_id: str, widget_id: str) -> str:
    """Build a widget-specific unique ID for a scene entity."""
    return f"{serial_number}-{app_id}-{widget_id}"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LaMetricConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one scene entity per installed LaMetric app widget."""

    coordinator = config_entry.runtime_data
    entity_registry = er.async_get(hass)
    tracked_entities: dict[str, LaMetricSceneEntity] = {}

    @callback
    def _async_sync_entities() -> None:
        """Add new scene entities and remove stale ones after app refreshes."""
        new_entities: list[LaMetricSceneEntity] = []
        current_widget_ids: set[str] = set()

        for app in coordinator.apps.values():
            for widget_id in app.widgets:
                unique_id = _scene_unique_id(
                    coordinator.data.serial_number, app.id, widget_id
                )
                current_widget_ids.add(unique_id)

                if unique_id not in tracked_entities:
                    entity = LaMetricSceneEntity(
                        coordinator=coordinator,
                        app=app,
                        widget_id=widget_id,
                    )
                    tracked_entities[unique_id] = entity
                    new_entities.append(entity)

        for unique_id in set(tracked_entities) - current_widget_ids:
            entity = tracked_entities.pop(unique_id)

            if entity.registry_entry is not None:
                entity_registry.async_remove(entity.entity_id)
            else:
                hass.async_create_task(entity.async_remove(force_remove=True))

        if new_entities:
            async_add_entities(new_entities)

    _async_sync_entities()

    config_entry.async_on_unload(coordinator.async_add_listener(_async_sync_entities))


class LaMetricSceneEntity(LaMetricEntity, SceneEntity):
    """Scene entity that targets one fixed app/widget pair."""

    _app_id: str
    _widget_id: str

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        app: App,
        widget_id: str,
    ) -> None:
        """Initialize metadata for a specific app/widget scene."""

        super().__init__(coordinator)

        self._app_id = app.id
        self._widget_id = widget_id
        self._attr_unique_id = _scene_unique_id(
            coordinator.data.serial_number, app.id, widget_id
        )
        self._attr_name = app.title or app.id

    async def async_added_to_hass(self) -> None:
        """Register action services only after the scene has been added."""
        await super().async_added_to_hass()
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "services", {DOMAIN}
        )
        services = WidgetActionServices(self, translations)
        self.async_on_remove(services.async_remove)
        self.async_on_remove(self.coordinator.async_add_listener(services.async_sync))
        services.async_sync()

    @property
    def _app(self) -> App | None:
        """Return the current App object from the coordinator."""
        return self.coordinator.apps.get(self._app_id)

    @property
    def _widget(self) -> Widget | None:
        """Return the current Widget object from the coordinator."""
        if (app := self._app) is None:
            return None

        return app.widgets.get(self._widget_id)

    @property
    def available(self) -> bool:
        """Return whether the target widget still exists and the device is online."""
        return self.coordinator.last_update_success and self._widget is not None

    def _require_widget(self) -> tuple[App, Widget]:
        """Return the current app/widget pair or raise a user-facing HA error."""
        app = self._app
        widget = self._widget

        if app is None or widget is None:
            raise HomeAssistantError(
                f"LaMetric widget '{self._widget_id}' for app '{self._app_id}' "
                "is no longer available."
            )

        return app, widget

    @property  # pyright: ignore[reportIncompatibleMethodOverride]
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return whether the widget is currently visible on the device.

        The app's action definitions are deliberately not exposed here; they
        are used to validate widget-action service calls and build their forms.
        """
        widget = self._widget

        return {"is_visible": False if widget is None else widget.visible}

    @lametric_api_exception_handler  # type: ignore[arg-type]
    # pyright: ignore[reportIncompatibleMethodOverride]
    async def async_activate(self, **_kwargs: Any) -> None:
        """Bring the widget to the foreground on the device."""
        app, _widget = self._require_widget()

        await self.coordinator.device.activate_widget(
            app_id=app.id,
            widget_id=self._widget_id,
        )
        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler
    async def _async_activate_action(
        self,
        action_id: str,
        action_parameters: dict[str, Any] | None = None,
        visible: bool = True,
    ) -> None:
        """Trigger a bound widget action using its current parameter definition."""
        app, _widget = self._require_widget()
        actions = app.actions or {}

        if action_id not in actions:
            available = ", ".join(actions) or "none"
            raise ServiceValidationError(
                f"Action '{action_id}' is not available for app '{self._app_id}'. "
                f"Available actions: {available}"
            )

        try:
            action_parameters = _build_action_schema(actions[action_id])(
                action_parameters or {}
            )
        except (vol.Invalid, ValueError) as error:
            raise ServiceValidationError(
                f"Invalid parameters for action '{action_id}': {error}"
            ) from error

        await self.coordinator.device.activate_action(
            app_id=app.id,
            widget_id=self._widget_id,
            action_id=action_id,
            action_parameters=action_parameters or None,
            visible=visible,
        )
        await self.coordinator.async_request_refresh()
