"""Tests for the LaMetric scene platform."""

import asyncio
import logging
from collections.abc import Iterable
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import probatio as vol
import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.translation import async_get_translations
from lametric.device_apps import Parameter

from custom_components.lametric_hass_local.const import DOMAIN
from custom_components.lametric_hass_local.scene import (
    LaMetricSceneEntity,
    async_setup_entry,
)
from custom_components.lametric_hass_local.services import (
    WidgetActionServices,
    widget_action_service_id,
)


def _make_app(
    *,
    app_id: str = "com.lametric.clock",
    app_title: str | None = "Clock",
    widget_id: str = "widget1",
    visible: bool = True,
    actions: dict[str, Any] | None = None,
) -> MagicMock:
    app = MagicMock()
    app.id = app_id
    app.title = app_title
    app.actions = actions
    widget = MagicMock()
    widget.visible = visible
    app.widgets = {widget_id: widget}
    return app


def _make_scene(
    coordinator: MagicMock,
    *,
    app_id: str = "com.lametric.clock",
    widget_id: str = "widget1",
    app_title: str | None = "Clock",
    visible: bool = True,
    actions: dict[str, Any] | None = None,
) -> LaMetricSceneEntity:
    app = _make_app(
        app_id=app_id,
        app_title=app_title,
        widget_id=widget_id,
        visible=visible,
        actions=actions,
    )
    coordinator.apps[app.id] = app
    return LaMetricSceneEntity(
        coordinator=coordinator,
        app=app,
        widget_id=widget_id,
    )


def _setup_scene_platform(
    coordinator: MagicMock,
    hass: MagicMock | None = None,
) -> tuple[list[LaMetricSceneEntity], MagicMock, MagicMock]:
    hass = hass or MagicMock()
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator
    config_entry.async_on_unload = MagicMock()
    registry = MagicMock()
    platform = MagicMock()
    collected: list[LaMetricSceneEntity] = []

    def _async_add_entities(
        new_entities: Iterable[Entity],
        update_before_add: bool = False,
        *,
        config_subentry_id: str | None = None,
    ) -> None:
        del update_before_add, config_subentry_id
        collected.extend(cast(LaMetricSceneEntity, entity) for entity in new_entities)

    with patch(
        "custom_components.lametric_hass_local.scene.er.async_get",
        return_value=registry,
    ):
        asyncio.run(async_setup_entry(hass, config_entry, _async_add_entities))

    return collected, registry, platform


def test_unique_id_contains_serial_app_and_widget(coordinator: MagicMock) -> None:
    """Unique ID should be specific to the app widget, not only the app."""
    entity = _make_scene(coordinator, widget_id="widget1")

    assert entity.unique_id == (
        f"{coordinator.data.serial_number}-com.lametric.clock-widget1"
    )


def test_name_is_app_title(coordinator: MagicMock) -> None:
    """Entity name should use the app title when available."""
    entity = _make_scene(coordinator, app_title="Weather")

    assert entity.name == "Weather"


def test_name_falls_back_to_app_id(coordinator: MagicMock) -> None:
    """Entity name should fall back to the app id when no title exists."""
    entity = _make_scene(
        coordinator,
        app_id="com.lametric.weather",
        app_title=None,
    )

    assert entity.name == "com.lametric.weather"


def test_extra_state_attributes_expose_is_visible(coordinator: MagicMock) -> None:
    """Scene attributes should expose whether the widget is currently visible."""
    entity = _make_scene(coordinator, visible=True)

    assert entity.extra_state_attributes == {"is_visible": True}


def test_extra_state_attributes_mark_missing_widget_not_visible(
    coordinator: MagicMock,
) -> None:
    """A missing widget should report is_visible=False instead of crashing."""
    entity = _make_scene(coordinator)
    coordinator.apps["com.lametric.clock"].widgets = {}

    assert entity.extra_state_attributes == {"is_visible": False}


def test_extra_state_attributes_do_not_expose_actions(coordinator: MagicMock) -> None:
    """Action definitions are used for service validation, not as attributes."""
    param = MagicMock()
    param.data_type = "int"
    param.required = True

    entity = _make_scene(coordinator, actions={"timer.start": {"duration": param}})

    attrs = entity.extra_state_attributes
    assert attrs is not None
    assert "actions" not in attrs


def test_available_false_when_widget_is_missing(coordinator: MagicMock) -> None:
    """Scene entities should become unavailable when their widget disappears."""
    coordinator.last_update_success = True
    entity = _make_scene(coordinator)
    coordinator.apps["com.lametric.clock"].widgets = {}

    assert entity.available is False


def test_activate_calls_activate_widget(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """scene.turn_on should activate the target widget."""
    coordinator.device.activate_widget = AsyncMock()
    entity = _make_scene(coordinator)
    entity.hass = mock_hass

    asyncio.run(entity.async_activate())

    coordinator.device.activate_widget.assert_awaited_once_with(
        app_id="com.lametric.clock",
        widget_id="widget1",
    )


def test_activate_raises_if_widget_is_missing(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Activation should fail cleanly for stale scene entities."""
    entity = _make_scene(coordinator)
    entity.hass = mock_hass
    coordinator.apps.clear()

    with pytest.raises(HomeAssistantError, match="no longer available"):
        asyncio.run(entity.async_activate())


def test_activate_action_service_calls_device(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """activate_action should forward all parameters to the device client."""
    coordinator.device.activate_action = AsyncMock()
    param = MagicMock()
    param.data_type = "bool"
    param.required = False
    entity = _make_scene(coordinator, actions={"toggle": {"on": param}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    asyncio.run(
        activate_action(
            action_id="toggle",
            action_parameters={"on": True},
            visible=False,
        )
    )

    coordinator.device.activate_action.assert_awaited_once_with(
        app_id="com.lametric.clock",
        widget_id="widget1",
        action_id="toggle",
        action_parameters={"on": True},
        visible=False,
    )


def test_activate_action_service_defaults_visible_true(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """visible should default to True when omitted."""
    coordinator.device.activate_action = AsyncMock()
    entity = _make_scene(coordinator, actions={"start": {}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    asyncio.run(activate_action(action_id="start"))

    coordinator.device.activate_action.assert_awaited_once_with(
        app_id="com.lametric.clock",
        widget_id="widget1",
        action_id="start",
        action_parameters=None,
        visible=True,
    )


def test_activate_action_raises_for_unknown_action(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Unknown actions should raise a user-facing validation error."""
    entity = _make_scene(coordinator, actions={"start": {}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    with pytest.raises(ServiceValidationError, match="unknown"):
        asyncio.run(activate_action(action_id="unknown"))


def test_activate_action_raises_for_missing_required_param(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Required action parameters should be validated before the API call."""
    param = MagicMock()
    param.data_type = "int"
    param.required = True
    entity = _make_scene(coordinator, actions={"configure": {"duration": param}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    with pytest.raises(ServiceValidationError, match="duration"):
        asyncio.run(
            activate_action(
                action_id="configure",
                action_parameters={},
            )
        )


def test_activate_action_coerces_parameters_to_declared_types(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Parameter values should be coerced to the data types the app declares."""
    coordinator.device.activate_action = AsyncMock()
    duration = MagicMock()
    duration.data_type = "int"
    duration.required = True
    label = MagicMock()
    label.data_type = "string"
    label.required = False
    entity = _make_scene(
        coordinator, actions={"configure": {"duration": duration, "label": label}}
    )
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    asyncio.run(
        activate_action(
            action_id="configure",
            action_parameters={"duration": "90", "label": 5},
        )
    )

    passed = coordinator.device.activate_action.call_args.kwargs["action_parameters"]
    assert passed == {"duration": 90, "label": "5"}


def test_activate_action_raises_for_unknown_parameter(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Parameters the app does not publish for the action should be rejected."""
    param = MagicMock()
    param.data_type = "int"
    param.required = False
    entity = _make_scene(coordinator, actions={"configure": {"duration": param}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    with pytest.raises(ServiceValidationError, match="typo"):
        asyncio.run(
            activate_action(
                action_id="configure",
                action_parameters={"typo": 1},
            )
        )


def test_activate_action_raises_for_untyped_parameter_value(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """A value that cannot be coerced to the declared type should be rejected."""
    param = MagicMock()
    param.data_type = "int"
    param.required = True
    entity = _make_scene(coordinator, actions={"configure": {"duration": param}})
    entity.hass = mock_hass
    activate_action = cast(Any, entity)._async_activate_action

    with pytest.raises(ServiceValidationError, match="duration"):
        asyncio.run(
            activate_action(
                action_id="configure",
                action_parameters={"duration": "soon"},
            )
        )


def test_activate_action_raises_if_widget_is_missing(
    coordinator: MagicMock, mock_hass: MagicMock
) -> None:
    """Action dispatch should fail cleanly for stale scene entities."""
    entity = _make_scene(coordinator, actions={"start": {}})
    entity.hass = mock_hass
    coordinator.apps.clear()
    activate_action = cast(Any, entity)._async_activate_action

    with pytest.raises(HomeAssistantError, match="no longer available"):
        asyncio.run(activate_action(action_id="start"))


def test_setup_entry_creates_one_entity_per_widget(coordinator: MagicMock) -> None:
    """async_setup_entry should create one scene entity per app widget."""
    widget = MagicMock()
    app = MagicMock()
    app.id = "com.lametric.weather"
    app.widgets = {"w1": widget, "w2": widget}
    app.title = "Weather"
    app.actions = None
    coordinator.apps = {"weather": app}

    collected, _registry, platform = _setup_scene_platform(coordinator)

    assert len(collected) == 2
    assert collected[0].unique_id != collected[1].unique_id
    platform.async_register_entity_service.assert_not_called()


@pytest.fixture
async def action_translations(
    hass: HomeAssistant, enable_custom_integrations: None
) -> dict[str, str]:
    """Load the actual shared service translations."""
    return await async_get_translations(hass, "en", "services", {DOMAIN})


def _registered_actions(
    hass: HomeAssistant,
    coordinator: MagicMock,
    translations: dict[str, str],
    actions: dict[str, dict[str, Parameter]],
    *,
    widget_id: str = "widget1",
) -> tuple[LaMetricSceneEntity, WidgetActionServices]:
    entity = _make_scene(coordinator, widget_id=widget_id, actions=actions)
    entity.hass = hass
    entity.entity_id = f"scene.test_{widget_id}"
    coordinator.last_update_success = True
    services = WidgetActionServices(entity, translations)
    services.async_sync()
    return entity, services


async def test_dynamic_action_description_and_dispatch(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
) -> None:
    """HA delivers action-specific selectors and dispatches to a fixed widget."""
    coordinator.device.activate_action = AsyncMock()
    entity, services = _registered_actions(
        hass,
        coordinator,
        action_translations,
        {
            "configure": {
                "enabled": Parameter(data_type="bool", name="Enabled"),
                "duration": Parameter(data_type="int", name="Duration", required=True),
                "label": Parameter(data_type="string", name="Label"),
            },
            "start": {},
        },
    )
    configure = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "configure"
    )
    start = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "start"
    )
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert "activate_action" not in descriptions
    assert "target" not in descriptions[configure]
    fields = descriptions[configure]["fields"]
    assert fields["action_parameters"]["required"] is True
    assert fields["action_parameters"]["selector"] == {
        "object": {
            "fields": {
                "enabled": {
                    "label": "Enabled",
                    "required": False,
                    "selector": {"boolean": {}},
                },
                "duration": {
                    "label": "Duration",
                    "required": True,
                    "selector": {"number": {"mode": "box", "step": 1}},
                },
                "label": {
                    "label": "Label",
                    "required": False,
                    "selector": {"text": {}},
                },
            }
        }
    }
    assert fields["visible"]["default"] is True
    assert set(descriptions[start]["fields"]) == {"visible"}
    context = Context()
    await hass.services.async_call(
        DOMAIN,
        configure,
        {"action_parameters": {"duration": "90", "enabled": True}},
        blocking=True,
        context=context,
    )
    coordinator.device.activate_action.assert_awaited_once_with(
        app_id="com.lametric.clock",
        widget_id="widget1",
        action_id="configure",
        action_parameters={"duration": 90, "enabled": True},
        visible=True,
    )
    assert entity._context is context
    services.async_remove()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"action_parameters": {}},
        {"action_parameters": {"duration": "soon"}},
        {"action_parameters": {"duration": 1, "typo": True}},
        {"action_parameters": {"duration": 1}, "action_id": "other"},
        {"action_parameters": {"duration": 1}, "entity_id": "scene.other"},
    ],
)
async def test_dynamic_action_rejects_invalid_payload(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
    data: dict[str, Any],
) -> None:
    """Invalid parameters and target overrides never reach the device."""
    coordinator.device.activate_action = AsyncMock()
    _entity, services = _registered_actions(
        hass,
        coordinator,
        action_translations,
        {"start": {"duration": Parameter(data_type="int", name="Time", required=True)}},
    )
    service_id = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "start"
    )
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, service_id, data, blocking=True)
    coordinator.device.activate_action.assert_not_awaited()
    services.async_remove()


async def test_dynamic_action_sync_and_cleanup(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Metadata changes refresh fields; cleanup preserves another widget's service."""
    entity, services = _registered_actions(
        hass, coordinator, action_translations, {"start": {}}
    )
    other_coordinator = MagicMock()
    other_coordinator.data = coordinator.data
    other_coordinator.apps = {}
    _other, other_services = _registered_actions(
        hass, other_coordinator, action_translations, {"start": {}}, widget_id="widget2"
    )
    start = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "start"
    )
    other_start = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget2", "start"
    )
    with patch(
        "custom_components.lametric_hass_local.services.async_set_service_schema"
    ) as register:
        services.async_sync()
        register.assert_not_called()
    app = coordinator.apps["com.lametric.clock"]
    app.actions = {
        "start": {"label": Parameter(data_type="string", name="Label")},
        "reset": {},
        "bad": {"value": Parameter(data_type="unknown", name="Value")},
    }
    services.async_sync()
    assert "Unsupported type 'unknown'" in caplog.text
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert descriptions[start]["fields"]["action_parameters"]["required"] is False
    reset = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "reset"
    )
    assert hass.services.has_service(DOMAIN, reset)
    assert len(descriptions) == 3
    app.actions = {}
    services.async_sync()
    assert not hass.services.has_service(DOMAIN, start)
    assert not hass.services.has_service(DOMAIN, reset)
    assert hass.services.has_service(DOMAIN, other_start)
    other_services.async_remove()
    assert not hass.services.has_service(DOMAIN, other_start)
    assert entity.extra_state_attributes == {"is_visible": True}


async def test_dynamic_actions_follow_entity_lifecycle(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
) -> None:
    """Services appear after add and disappear when the scene is removed."""
    entity = _make_scene(coordinator, actions={"start": {}})
    entity.hass = hass
    entity.entity_id = "scene.test"
    service_id = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "start"
    )
    assert not hass.services.has_service(DOMAIN, service_id)
    component = EntityComponent[LaMetricSceneEntity](
        logging.getLogger(__name__), "scene", hass
    )
    with patch(
        "custom_components.lametric_hass_local.scene.async_get_translations",
        return_value=action_translations,
    ):
        await component.async_add_entities([entity])
    assert hass.services.has_service(DOMAIN, service_id)
    await entity.async_remove()
    assert not hass.services.has_service(DOMAIN, service_id)


async def test_normalized_action_names_do_not_collide(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
) -> None:
    """Similar names keep distinct services and cannot dispatch another action."""
    coordinator.device.activate_action = AsyncMock()
    _entity, services = _registered_actions(
        hass, coordinator, action_translations, {"timer.start": {}, "timer_start": {}}
    )
    for action_id in ("timer.start", "timer_start"):
        service_id = widget_action_service_id(
            coordinator.data.serial_number, "com.lametric.clock", "widget1", action_id
        )
        await hass.services.async_call(
            DOMAIN, service_id, {"visible": False}, blocking=True
        )
        assert (
            coordinator.device.activate_action.call_args.kwargs["action_id"]
            == action_id
        )
    assert coordinator.device.activate_action.await_count == 2
    services.async_remove()


@pytest.mark.parametrize(
    "failure",
    [
        "offline",
        "missing",
        "action_removed",
        "schema_changed",
        "unauthorized",
        "unknown_user",
    ],
)
async def test_dynamic_action_checks_availability_and_permissions(
    hass: HomeAssistant,
    coordinator: MagicMock,
    action_translations: dict[str, str],
    failure: str,
) -> None:
    """Bound services retain availability and per-scene authorization checks."""
    coordinator.device.activate_action = AsyncMock()
    _entity, services = _registered_actions(
        hass, coordinator, action_translations, {"start": {}}
    )
    service_id = widget_action_service_id(
        coordinator.data.serial_number, "com.lametric.clock", "widget1", "start"
    )
    context = Context()
    exception: type[Exception] = ServiceValidationError
    if failure == "offline":
        coordinator.last_update_success = False
    elif failure == "missing":
        coordinator.apps.clear()
    elif failure == "action_removed":
        coordinator.apps["com.lametric.clock"].actions = {}
    elif failure == "schema_changed":
        coordinator.apps["com.lametric.clock"].actions = {
            "start": {
                "duration": Parameter(data_type="int", name="Time", required=True)
            }
        }
    else:
        context = Context(user_id="test-user")
        user = MagicMock()
        user.is_admin = False
        user.permissions.check_entity.return_value = False
        exception = Unauthorized if failure == "unauthorized" else UnknownUser
    with patch.object(
        hass.auth,
        "async_get_user",
        return_value=user if failure == "unauthorized" else None,
    ):
        with pytest.raises(exception):
            await hass.services.async_call(
                DOMAIN, service_id, {}, blocking=True, context=context
            )
    coordinator.device.activate_action.assert_not_awaited()
    services.async_remove()


def test_setup_entry_adds_new_entities_on_coordinator_update(
    coordinator: MagicMock,
) -> None:
    """Coordinator listener should add only widgets that are new."""
    widget = MagicMock()
    app = MagicMock()
    app.id = "com.lametric.clock"
    app.widgets = {"w1": widget}
    app.title = "Clock"
    app.actions = None
    coordinator.apps = {"clock": app}

    collected, _registry, _platform = _setup_scene_platform(coordinator)

    assert len(collected) == 1

    new_app = MagicMock()
    new_app.id = "com.lametric.weather"
    new_app.widgets = {"w2": widget}
    new_app.title = "Weather"
    new_app.actions = None
    coordinator.apps["weather"] = new_app

    listener = coordinator.async_add_listener.call_args.args[0]
    listener()
    assert len(collected) == 2

    listener()
    assert len(collected) == 2


def test_setup_entry_removes_deleted_entities_from_registry(
    coordinator: MagicMock,
) -> None:
    """Widgets removed from the device should be removed from the entity registry."""
    widget = MagicMock()
    app = MagicMock()
    app.id = "com.lametric.clock"
    app.widgets = {"w1": widget}
    app.title = "Clock"
    app.actions = None
    coordinator.apps = {"clock": app}

    with patch.object(
        LaMetricSceneEntity,
        "registry_entry",
        new_callable=PropertyMock,
        return_value=MagicMock(),
    ):
        collected, registry, _platform = _setup_scene_platform(coordinator)

        assert len(collected) == 1
        collected[0].entity_id = "scene.lametric_clock"

        coordinator.apps = {}
        listener = coordinator.async_add_listener.call_args.args[0]
        listener()

    registry.async_remove.assert_called_once_with("scene.lametric_clock")


def test_setup_entry_removes_deleted_entities_from_runtime(
    coordinator: MagicMock,
) -> None:
    """Widgets without registry entries should be removed from runtime entities."""
    widget = MagicMock()
    app = MagicMock()
    app.id = "com.lametric.clock"
    app.widgets = {"w1": widget}
    app.title = "Clock"
    app.actions = None
    coordinator.apps = {"clock": app}

    hass = MagicMock()

    def _close_task(coro: Any) -> None:
        coro.close()

    hass.async_create_task.side_effect = _close_task
    collected, _registry, _platform = _setup_scene_platform(coordinator, hass=hass)

    assert len(collected) == 1
    collected[0].hass = hass

    with patch.object(collected[0], "async_remove", new=AsyncMock()):
        coordinator.apps = {}
        listener = coordinator.async_add_listener.call_args.args[0]
        listener()

    hass.async_create_task.assert_called_once()
