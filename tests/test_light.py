"""Tests for the LaMetric SKY light platform."""

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace as dc_replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import probatio as vol
import pytest
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.color import brightness_to_value, value_to_brightness
from lametric import (
    DeviceModels,
    LaMetricApiError,
    LaMetricConnectionError,
    StreamConfig,
)

from custom_components.lametric_hass_local.const import (
    CONF_STREAM_CLOCK,
    CONF_STREAM_CLOCK_COLOR,
    CONF_STREAM_CONFIG,
    CONF_STREAM_MASK,
    CONF_STREAM_RENDERER,
    CONF_STREAM_RGB_DATA,
    CONF_STREAM_SESSION_ID,
    SERVICE_GET_SKY_LAYOUT,
    SERVICE_GET_SKY_MASKS,
    SERVICE_SEND_STREAM_DATA,
    SERVICE_START_STREAM,
    SERVICE_STOP_STREAM,
    SERVICE_UPDATE_STREAM_RENDERER,
)
from custom_components.lametric_hass_local.light import (
    LIGHTS,
    RENDERER_OPTIONS,
    START_RENDERER_SCHEMA,
    LaMetricLightEntity,
    _coerce_dynamics,
    _coerce_fading_pixels,
    _coerce_fps,
    _coerce_gradient_angle,
    _coerce_gradient_colors,
    _coerce_motion,
    _coerce_rgb_data,
    _coerce_rgb_triplet,
    _coerce_stream_config,
    _coerce_transition,
    async_setup_entry,
)
from custom_components.lametric_hass_local.sky_layout import parse_layout
from custom_components.lametric_hass_local.sky_motion import WavesMotion
from custom_components.lametric_hass_local.sky_render import FadingPixelsLayer
from tests.conftest import _build_device_state
from tests.test_sky_layout import _layout


def _sky_description():
    return LIGHTS[0]


def _build_sky_coordinator() -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = _build_device_state(model=DeviceModels.SKY)
    coordinator.stream_state = MagicMock()
    coordinator.streaming = False
    coordinator.stream_active = False
    coordinator.device.stop_stream = AsyncMock()
    coordinator.async_set_stream_active = AsyncMock()
    coordinator.async_refresh_stream_state = AsyncMock()
    coordinator.selected_mask_id = None
    coordinator.last_update_success = True
    coordinator.device.host = "192.168.1.100"
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_update_listeners = MagicMock()
    return coordinator


def _build_stream_config() -> StreamConfig:
    return StreamConfig.from_dict(
        {
            "fill_type": "tile",
            "render_mode": "pixel",
            "post_process": {"type": "none"},
        }
    )


def test_coerce_stream_config_returns_existing_instance() -> None:
    """Existing StreamConfig instances should pass through unchanged."""
    config = _build_stream_config()

    assert _coerce_stream_config(config) is config


def test_coerce_stream_config_accepts_nested_canvas_mapping() -> None:
    """Service payloads may nest the config below the canvas key."""
    config = _coerce_stream_config(
        {
            "canvas": {
                "fill_type": "tile",
                "render_mode": "pixel",
                "post_process": {"type": None},
            }
        }
    )

    assert isinstance(config, StreamConfig)
    assert config.post_process.type.value == "none"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("invalid", "Cannot convert"),
        ({"canvas": "invalid"}, "config.canvas must be an object"),
        ({"fill_type": "tile"}, "config is not a valid StreamConfig"),
    ],
)
def test_coerce_stream_config_rejects_invalid_values(
    value: object, message: str
) -> None:
    """Invalid stream config payloads should raise probatio errors."""
    with pytest.raises(vol.Invalid, match=message):
        _coerce_stream_config(value)


def test_coerce_rgb_data_passes_bytes_through() -> None:
    """Raw RGB byte payloads should not be modified."""
    payload = bytes([1, 2, 3])

    assert _coerce_rgb_data(payload) is payload


def test_coerce_rgb_data_flattens_rgb_triplets() -> None:
    """Triplet payloads should be flattened to RGB888 bytes."""
    assert _coerce_rgb_data([[255, 0, 0], [0, 255, 0]]) == bytes([255, 0, 0, 0, 255, 0])


@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        [[255, 0]],
        [[255, 0, 256]],
        [[255, False, 0]],
    ],
)
def test_coerce_rgb_data_rejects_invalid_values(value: object) -> None:
    """Invalid RGB payloads should fail schema validation."""
    with pytest.raises(vol.Invalid, match="rgb_data must be a list|Cannot convert"):
        _coerce_rgb_data(value)


def test_async_setup_entry_skips_non_sky_devices() -> None:
    """Non-SKY devices should not create a light entity or services."""
    coordinator = MagicMock()
    coordinator.data = _build_device_state(model=DeviceModels.TIME)
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator
    add_entities = MagicMock()

    asyncio.run(async_setup_entry(MagicMock(), config_entry, add_entities))

    add_entities.assert_not_called()


def test_async_setup_entry_cleans_up_stale_light_for_non_sky_devices() -> None:
    """A device no longer being a SKY should have its light entity removed.

    Setup returns early for non-SKY devices, so cleanup must run before that
    early return - otherwise a stale light entity would linger forever.
    """
    coordinator = MagicMock()
    coordinator.data = _build_device_state(model=DeviceModels.TIME)
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator

    with patch(
        "custom_components.lametric_hass_local.light.async_cleanup_stale_entities"
    ) as mock_cleanup:
        asyncio.run(async_setup_entry(MagicMock(), config_entry, MagicMock()))

    mock_cleanup.assert_called_once()
    assert mock_cleanup.call_args.args[3] == set()


def test_async_setup_entry_adds_entity_and_registers_services() -> None:
    """SKY setup should add the light entity and entity services."""
    coordinator = _build_sky_coordinator()
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator
    add_entities = MagicMock()
    platform = MagicMock()

    with patch(
        "custom_components.lametric_hass_local.light.async_get_current_platform",
        return_value=platform,
    ):
        asyncio.run(async_setup_entry(MagicMock(), config_entry, add_entities))

    add_entities.assert_called_once()
    added_entities = list(add_entities.call_args.args[0])
    assert len(added_entities) == 1
    assert isinstance(added_entities[0], LaMetricLightEntity)

    assert platform.async_register_entity_service.call_args_list == [
        call(
            SERVICE_GET_SKY_LAYOUT,
            {},
            "_async_get_sky_layout",
            supports_response=SupportsResponse.ONLY,
        ),
        call(
            SERVICE_GET_SKY_MASKS,
            {},
            "_async_get_sky_masks",
            supports_response=SupportsResponse.ONLY,
        ),
        call(
            SERVICE_START_STREAM,
            {
                vol.Required(CONF_STREAM_CONFIG): _coerce_stream_config,
                vol.Optional(CONF_STREAM_RENDERER): START_RENDERER_SCHEMA,
            },
            "_async_start_stream",
            supports_response=SupportsResponse.OPTIONAL,
        ),
        call(
            SERVICE_STOP_STREAM,
            {},
            "_async_stop_stream",
        ),
        call(
            SERVICE_SEND_STREAM_DATA,
            {
                vol.Required(CONF_STREAM_SESSION_ID): str,
                vol.Required(CONF_STREAM_RGB_DATA): _coerce_rgb_data,
                vol.Optional(CONF_STREAM_CLOCK, default=False): bool,
                vol.Optional(CONF_STREAM_CLOCK_COLOR): _coerce_rgb_triplet,
                vol.Optional(CONF_STREAM_MASK): str,
            },
            "_async_send_stream_data",
        ),
        call(
            SERVICE_UPDATE_STREAM_RENDERER,
            RENDERER_OPTIONS,
            "_async_update_stream_renderer",
        ),
    ]


def test_entity_state_properties_reflect_coordinator_data() -> None:
    """Availability, power state and brightness should come from coordinator data."""
    coordinator = _build_sky_coordinator()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    assert entity.available is True
    assert entity.is_on is True
    assert entity.brightness == value_to_brightness(
        (
            int(coordinator.data.display.brightness_limit.min),
            int(coordinator.data.display.brightness_limit.max),
        ),
        float(coordinator.data.display.brightness),
    )


def test_entity_unavailable_when_coordinator_failed_or_display_state_unknown() -> None:
    """Availability should drop when the device is offline or on/off is unknown."""
    coordinator = _build_sky_coordinator()
    coordinator.last_update_success = False
    entity = LaMetricLightEntity(coordinator, _sky_description())
    assert entity.available is False

    coordinator.last_update_success = True
    coordinator.data = dc_replace(
        coordinator.data,
        display=dc_replace(coordinator.data.display, on=None),
    )
    assert entity.available is False


def test_extra_state_attributes_are_empty_without_stream_state() -> None:
    """No stream state should mean no extra attributes."""
    coordinator = _build_sky_coordinator()
    coordinator.stream_state = None
    entity = LaMetricLightEntity(coordinator, _sky_description())

    assert entity.extra_state_attributes == {}


def test_extra_state_attributes_expose_stream_dimensions() -> None:
    """Stream metadata should be exposed as extra state attributes."""
    coordinator = _build_sky_coordinator()
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.status = "receiving"
    coordinator.stream_state.canvas.pixel.size.height = 8
    coordinator.stream_state.canvas.pixel.size.width = 37
    coordinator.stream_state.canvas.triangle.size.height = 16
    coordinator.stream_state.canvas.triangle.size.width = 74
    entity = LaMetricLightEntity(coordinator, _sky_description())

    assert entity.extra_state_attributes == {
        "stream_status": "receiving",
        "canvas_pixel": {"height": 8, "width": 37},
        "canvas_triangle": {"height": 16, "width": 74},
    }


def test_async_turn_on_sets_display_and_refreshes() -> None:
    """Turning the light on should call set_display and refresh the coordinator."""
    coordinator = _build_sky_coordinator()
    coordinator.device.set_display = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    asyncio.run(entity.async_turn_on())

    coordinator.device.set_display.assert_awaited_once_with(on=True, brightness=None)
    coordinator.async_request_refresh.assert_awaited_once()
    coordinator.async_update_listeners.assert_called_once()


def test_async_turn_on_converts_brightness_to_device_scale() -> None:
    """Brightness should be converted from HA scale to LaMetric scale."""
    coordinator = _build_sky_coordinator()
    coordinator.device.set_display = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    asyncio.run(entity.async_turn_on(brightness=128))

    expected = math.ceil(
        brightness_to_value(
            (
                int(coordinator.data.display.brightness_limit.min),
                int(coordinator.data.display.brightness_limit.max),
            ),
            128,
        )
    )
    coordinator.device.set_display.assert_awaited_once_with(
        on=True, brightness=expected
    )


def test_async_turn_off_sets_display_and_refreshes() -> None:
    """Turning the light off should call set_display and refresh the coordinator."""
    coordinator = _build_sky_coordinator()
    coordinator.device.set_display = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    asyncio.run(entity.async_turn_off())

    coordinator.device.set_display.assert_awaited_once_with(on=False)
    coordinator.async_request_refresh.assert_awaited_once()
    coordinator.async_update_listeners.assert_called_once()


def test_async_turn_on_marks_coordinator_unavailable_on_connection_error() -> None:
    """Connection failures should mark the coordinator unavailable."""
    coordinator = _build_sky_coordinator()
    coordinator.device.set_display = AsyncMock(
        side_effect=LaMetricConnectionError("offline")
    )
    entity = LaMetricLightEntity(coordinator, _sky_description())

    with pytest.raises(HomeAssistantError, match="Failed to connect to LaMetric"):
        asyncio.run(entity.async_turn_on())

    assert coordinator.last_update_success is False
    coordinator.async_update_listeners.assert_called_once()
    coordinator.async_request_refresh.assert_not_awaited()


def test_start_stream_returns_session_id_without_polling() -> None:
    """Manual streams pause polling just like background renderers."""
    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value="session-123")
    entity = LaMetricLightEntity(coordinator, _sky_description())
    config = _build_stream_config()

    result = asyncio.run(entity._async_start_stream(config))

    assert result == {"success": True, "session_id": "session-123"}
    coordinator.device.start_stream.assert_awaited_once_with(stream_config=config)
    coordinator.async_request_refresh.assert_not_awaited()
    coordinator.async_set_stream_active.assert_awaited_once_with(True)
    coordinator.async_update_listeners.assert_called_once()


def _renderer_options(**overrides):
    return {
        "effect": "gradient",
        "colors": [(255, 0, 0), (0, 0, 255)],
        "gradient_angle": 90.0,
        **overrides,
    }


def _stream_entity(
    width: int = 3, height: int = 1, session: str = "ab" * 16
) -> tuple[LaMetricLightEntity, MagicMock]:
    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value=session)
    coordinator.device.stop_stream = AsyncMock()
    coordinator.async_get_sky_layout = AsyncMock(
        return_value=parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    )
    coordinator.async_get_sky_mask = AsyncMock(
        return_value=bytes(width * 2 * height * 2)
    )
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.canvas.triangle.size.width = width
    coordinator.stream_state.canvas.triangle.size.height = height
    coordinator.stream_state.protocol = "LMSP"
    coordinator.stream_state.version.major = 1
    coordinator.stream_state.port = 1234
    entity = LaMetricLightEntity(coordinator, _sky_description())
    entity.hass = MagicMock()
    return entity, coordinator


@contextmanager
def _patched_renderer() -> Iterator[MagicMock]:
    with patch("custom_components.lametric_hass_local.light.SkyRenderer") as renderer:
        renderer.return_value.async_start = AsyncMock()
        yield renderer


def _triangle_config() -> StreamConfig:
    return StreamConfig.from_dict(
        {
            "fill_type": "scale",
            "render_mode": "triangle",
            "post_process": {"type": "none"},
        }
    )


def test_renderer_option_coercers_reject_bad_inputs() -> None:
    with pytest.raises(vol.Invalid):
        _coerce_gradient_colors([[1, 2, 3]])
    with pytest.raises(vol.Invalid):
        _coerce_gradient_colors([[1, 2, 3], [256, 0, 0]])
    with pytest.raises(vol.Invalid):
        _coerce_gradient_angle(float("nan"))
    with pytest.raises(vol.Invalid):
        _coerce_fps(31)
    with pytest.raises(vol.Invalid):
        _coerce_transition(-1)
    with pytest.raises(vol.Invalid):
        START_RENDERER_SCHEMA({"effect": "unknown"})
    with pytest.raises(vol.Invalid):
        _coerce_dynamics({"palette": [[1, 2, 3]], "speed": 0.5})
    with pytest.raises(vol.Invalid):
        _coerce_dynamics({"palette": [[1, 2, 3], [4, 5, 6]], "speed": 0})
    with pytest.raises(vol.Invalid):
        _coerce_dynamics({"palette": [[1, 2, 3], [4, 5, 6]]})
    assert _coerce_dynamics(None) is None
    assert _coerce_dynamics({"palette": [[1, 2, 3], [4, 5, 6]], "speed": 1}) == {
        "palette": [(1, 2, 3), (4, 5, 6)],
        "speed": 1.0,
    }


def test_motion_coercer_validates_the_effect_name() -> None:
    assert _coerce_motion(None) is None
    assert _coerce_motion({"effect": "waves", "wave_floor": 0.5}) == (
        "waves",
        {"wave_floor": 0.5},
    )
    with pytest.raises(vol.Invalid, match="motion must be an object"):
        _coerce_motion("waves")
    with pytest.raises(vol.Invalid, match="motion.effect must be one of"):
        _coerce_motion({"effect": "unknown"})


def test_fading_pixels_coercer_fills_in_defaults() -> None:
    assert _coerce_fading_pixels(None) is None
    assert _coerce_fading_pixels({"fade_speed": 0.01}) == {
        "smooth": True,
        "pixel_fill": 1.0,
        "fade_speed": 0.01,
        "pixel_base": 0.05,
    }
    with pytest.raises(vol.Invalid, match="fading_pixels must be an object"):
        _coerce_fading_pixels("on")
    with pytest.raises(vol.Invalid, match="fading_pixels accepts only"):
        _coerce_fading_pixels({"unknown": 1})
    with pytest.raises(vol.Invalid, match="smooth must be a boolean"):
        _coerce_fading_pixels({"smooth": "yes"})


def test_start_stream_with_renderer_runs_and_stop_stream_stops_it() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        result = asyncio.run(
            entity._async_start_stream(_triangle_config(), _renderer_options(fps=20))
        )
        assert result == {"success": True, "session_id": "ab" * 16}
        kwargs = renderer.call_args.kwargs
        assert kwargs["session_id"] == "ab" * 16
        assert kwargs["fps"] == 20
        assert kwargs["port"] == 1234
        assert (kwargs["effect"].width, kwargs["effect"].height) == (6, 2)
        renderer.return_value.async_start.assert_called_once_with()
        attributes = entity.extra_state_attributes
        assert attributes["renderer_effect"] == "gradient"
        assert not [key for key in attributes if "fps" in key]
        coordinator.async_set_stream_active.assert_awaited_once_with(True)
        # Polling is paused before the stream starts and no poll runs after it.
        assert coordinator.method_calls[0] == call.async_set_stream_active(True)
        coordinator.async_request_refresh.assert_not_awaited()

        renderer.return_value.async_stop = AsyncMock()
        asyncio.run(entity._async_stop_stream())
        renderer.return_value.async_stop.assert_awaited_once()
        coordinator.device.stop_stream.assert_awaited_once()
        assert "renderer_effect" not in entity.extra_state_attributes
        assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)


def test_start_stream_builds_the_motion_and_fading_pixels_overlays() -> None:
    entity, _ = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(
            entity._async_start_stream(
                _triangle_config(),
                _renderer_options(
                    motion=("waves", {"wave_floor": 0.5}),
                    fading_pixels={"fade_speed": 0.01},
                ),
            )
        )
        kwargs = renderer.call_args.kwargs
        assert isinstance(kwargs["motion"], WavesMotion)
        assert kwargs["motion"].wave_floor == 0.5
        assert isinstance(kwargs["fading_pixels"], FadingPixelsLayer)

    entity, _ = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        kwargs = renderer.call_args.kwargs
        assert kwargs["motion"] is None
        assert kwargs["fading_pixels"] is None


def test_renderer_ending_on_its_own_resumes_polling() -> None:
    entity, coordinator = _stream_entity()
    created: list[Any] = []
    hass = MagicMock()
    hass.async_create_task = created.append
    entity.hass = hass
    with _patched_renderer(), patch.object(entity, "async_write_ha_state"):
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        entity._renderer_stopped()
    assert entity._renderer is None
    assert len(created) == 1
    asyncio.run(created[0])
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)


def test_removing_the_entity_leaves_the_device_idle() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        renderer.return_value.async_stop = AsyncMock()
        coordinator.device.stop_stream.reset_mock()
        with patch(
            "homeassistant.helpers.update_coordinator.CoordinatorEntity"
            ".async_will_remove_from_hass",
            new_callable=AsyncMock,
        ):
            asyncio.run(entity.async_will_remove_from_hass())
        coordinator.device.stop_stream.assert_awaited_once()
        coordinator.device.stop_stream.side_effect = LaMetricConnectionError("gone")
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        with patch(
            "homeassistant.helpers.update_coordinator.CoordinatorEntity"
            ".async_will_remove_from_hass",
            new_callable=AsyncMock,
        ):
            asyncio.run(entity.async_will_remove_from_hass())
    assert entity._stream_session_id is None


def test_removing_the_entity_stops_the_renderer_and_unpauses_polling() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        renderer.return_value.async_stop = AsyncMock()
        with patch(
            "homeassistant.helpers.update_coordinator.CoordinatorEntity"
            ".async_will_remove_from_hass",
            new_callable=AsyncMock,
        ):
            asyncio.run(entity.async_will_remove_from_hass())
        renderer.return_value.async_stop.assert_awaited_once()
    assert coordinator.stream_active is False


def test_start_stream_with_renderer_loads_selected_mask_and_clock() -> None:
    entity, coordinator = _stream_entity(width=48, height=48)
    coordinator.selected_mask_id = "lines"
    coordinator.async_get_sky_mask = AsyncMock(return_value=bytes(96 * 96))
    with _patched_renderer() as renderer:
        asyncio.run(
            entity._async_start_stream(
                _triangle_config(),
                _renderer_options(clock=True, clock_color=(0, 255, 0)),
            )
        )
        kwargs = renderer.call_args.kwargs
        assert kwargs["mask"] == bytes(96 * 96)
        assert kwargs["clock"] is True
        assert kwargs["clock_color"] == (0, 255, 0)
        assert kwargs["layout"] is not None
    assert coordinator.async_get_sky_mask.await_args.args[2:] == (96, 96)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"clock_color": (1, 2, 3)}, "clock_color requires clock"),
        ({"colors": None}, "requires colors"),
    ],
)
def test_start_stream_rejects_invalid_renderer_before_streaming(
    options: dict, message: str
) -> None:
    entity, coordinator = _stream_entity()
    renderer = _renderer_options()
    if options.get("colors", 1) is None:
        del renderer["colors"]
        options = {}
    with pytest.raises(ServiceValidationError, match=message):
        asyncio.run(
            entity._async_start_stream(_triangle_config(), {**renderer, **options})
        )
    coordinator.device.start_stream.assert_not_awaited()


def test_start_stream_rejects_oversized_renderer_frame() -> None:
    entity, coordinator = _stream_entity(width=100, height=100)
    with pytest.raises(ServiceValidationError, match="UDP size limit"):
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
    coordinator.device.start_stream.assert_not_awaited()


def test_update_stream_renderer_merges_options() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        running = renderer.return_value
        running.running = True
        running.clock = False
        running.size = (6, 2)
        running.effect.OPTIONS = frozenset({"colors", "gradient_angle"})

        asyncio.run(
            entity._async_update_stream_renderer(
                fps=10, colors=[(1, 2, 3), (4, 5, 6)], mask="-1"
            )
        )
        assert running.fps == 10
        running.update_effect.assert_called_once_with(
            {"colors": [(1, 2, 3), (4, 5, 6)]}
        )
        running.set_mask.assert_called_once_with(None)
        running.set_clock.assert_not_called()

        asyncio.run(
            entity._async_update_stream_renderer(clock=True, clock_color=(0, 1, 2))
        )
        running.set_clock.assert_called_once()
        assert running.set_clock.call_args.args[:2] == (True, (0, 1, 2))

        with pytest.raises(ServiceValidationError, match="clock_color requires"):
            asyncio.run(entity._async_update_stream_renderer(clock_color=(1, 1, 1)))
        with pytest.raises(ServiceValidationError, match="Unsupported options"):
            asyncio.run(entity._async_update_stream_renderer(transition=1.0))


def test_update_stream_renderer_replaces_motion_and_fading_pixels() -> None:
    entity, _ = _stream_entity()
    with _patched_renderer() as renderer:
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        running = renderer.return_value
        running.running = True
        running.clock = False
        running.size = (6, 2)
        running.effect.OPTIONS = frozenset({"colors", "gradient_angle"})

        # Omitting both options entirely must not touch either overlay.
        asyncio.run(entity._async_update_stream_renderer(fps=10))
        running.set_motion.assert_not_called()
        running.set_fading_pixels.assert_not_called()

        asyncio.run(
            entity._async_update_stream_renderer(
                motion=("waves", {"wave_floor": 0.2}),
                fading_pixels={"fade_speed": 0.02},
            )
        )
        assert isinstance(running.set_motion.call_args.args[0], WavesMotion)
        assert isinstance(
            running.set_fading_pixels.call_args.args[0], FadingPixelsLayer
        )

        # An explicit None must disable rather than be mistaken for "omitted".
        asyncio.run(
            entity._async_update_stream_renderer(motion=None, fading_pixels=None)
        )
        assert running.set_motion.call_args.args[0] is None
        assert running.set_fading_pixels.call_args.args[0] is None


def test_update_stream_renderer_requires_running_renderer() -> None:
    entity, _ = _stream_entity()
    with pytest.raises(ServiceValidationError, match="No renderer is running"):
        asyncio.run(entity._async_update_stream_renderer(fps=5))


def test_unreachable_device_stops_the_stream_again() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        renderer.return_value.async_start.side_effect = HomeAssistantError(
            "unreachable"
        )
        with pytest.raises(HomeAssistantError, match="unreachable"):
            asyncio.run(
                entity._async_start_stream(_triangle_config(), _renderer_options())
            )
    coordinator.device.stop_stream.assert_awaited_once()
    assert entity._stream_session_id is None
    assert entity._renderer is None
    assert coordinator.async_set_stream_active.await_args_list == [
        call(True),
        call(False),
    ]


def test_failed_renderer_start_stops_the_stream() -> None:
    entity, coordinator = _stream_entity()
    with patch(
        "custom_components.lametric_hass_local.light.SkyRenderer",
        side_effect=ValueError("Invalid stream session ID"),
    ):
        with pytest.raises(ServiceValidationError, match="Invalid stream session"):
            asyncio.run(
                entity._async_start_stream(_triangle_config(), _renderer_options())
            )
    coordinator.device.stop_stream.assert_awaited_once()
    assert entity._stream_session_id is None


def test_start_stream_returns_failure_payload_when_device_returns_none() -> None:
    """A missing session id should produce a failure response without refresh."""
    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value=None)
    entity = LaMetricLightEntity(coordinator, _sky_description())

    result = asyncio.run(entity._async_start_stream(_build_stream_config()))

    assert result == {
        "success": False,
        "message": "Failed to start stream on LaMetric device at 192.168.1.100.",
    }
    coordinator.async_request_refresh.assert_not_awaited()
    coordinator.async_update_listeners.assert_called_once()


def test_start_stream_uses_custom_connection_error_message() -> None:
    """The stream start service should expose its service-specific error text."""
    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(
        side_effect=LaMetricConnectionError("offline")
    )
    entity = LaMetricLightEntity(coordinator, _sky_description())

    with pytest.raises(
        HomeAssistantError,
        match="while starting the pixel stream",
    ):
        asyncio.run(entity._async_start_stream(_build_stream_config()))

    assert coordinator.last_update_success is False
    coordinator.async_update_listeners.assert_called_once()


def test_stop_stream_calls_device_and_refreshes() -> None:
    """Stopping a stream should call the device API and refresh."""
    coordinator = _build_sky_coordinator()
    coordinator.device.stop_stream = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    asyncio.run(entity._async_stop_stream())

    coordinator.device.stop_stream.assert_awaited_once_with()
    coordinator.async_set_stream_active.assert_awaited_once_with(False)
    coordinator.async_update_listeners.assert_called_once()


def test_send_stream_data_calls_device_and_updates_listeners() -> None:
    """Sending stream data should pass RGB bytes straight through."""
    coordinator = _build_sky_coordinator()
    coordinator.device.send_stream_data = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())
    rgb_data = bytes([1, 2, 3])

    asyncio.run(entity._async_send_stream_data("session-123", rgb_data))

    coordinator.device.send_stream_data.assert_awaited_once_with(
        session_id="session-123",
        rgb888_data=rgb_data,
    )
    coordinator.async_update_listeners.assert_called_once()


def test_send_stream_clock_renders_with_started_session() -> None:
    """Clock rendering changes only a valid frame for a known session."""
    from custom_components.lametric_hass_local.sky_layout import parse_layout

    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value="session-123")
    coordinator.device.send_stream_data = AsyncMock()
    coordinator.async_get_sky_layout = AsyncMock(
        return_value=parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    )
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.canvas.pixel.size.width = 16
    coordinator.stream_state.canvas.pixel.size.height = 16
    entity = LaMetricLightEntity(coordinator, _sky_description())

    asyncio.run(entity._async_start_stream(_build_stream_config()))
    asyncio.run(
        entity._async_send_stream_data(
            "session-123", bytes(16 * 16 * 3), clock=True, clock_color=(0, 255, 0)
        )
    )

    output = coordinator.device.send_stream_data.call_args.kwargs["rgb888_data"]
    assert len(output) == 16 * 16 * 3
    assert any(output[1::3])
    assert not any(output[0::3])
    assert not any(output[2::3])


def test_send_stream_clock_rejects_unknown_session() -> None:
    """A stream not started here has no reliable render mode."""
    coordinator = _build_sky_coordinator()
    coordinator.device.send_stream_data = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    with pytest.raises(ServiceValidationError, match="started by this integration"):
        asyncio.run(entity._async_send_stream_data("unknown", bytes(3), clock=True))

    coordinator.device.send_stream_data.assert_not_awaited()


def test_mask_rejects_pixel_mode_and_unknown_session() -> None:
    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value="session")
    coordinator.device.send_stream_data = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())

    with pytest.raises(ServiceValidationError, match="started by this integration"):
        asyncio.run(entity._async_send_stream_data("session", bytes(3), mask="1"))
    asyncio.run(entity._async_start_stream(_build_stream_config()))
    with pytest.raises(ServiceValidationError, match="triangle"):
        asyncio.run(entity._async_send_stream_data("session", bytes(3), mask="1"))
    coordinator.device.send_stream_data.assert_not_awaited()


def test_mask_is_applied_before_clock() -> None:
    from custom_components.lametric_hass_local.sky_layout import parse_layout

    coordinator = _build_sky_coordinator()
    coordinator.device.start_stream = AsyncMock(return_value="session")
    coordinator.device.send_stream_data = AsyncMock()
    coordinator.async_get_sky_layout = AsyncMock(
        return_value=parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    )
    coordinator.async_get_sky_mask = AsyncMock(return_value=bytes(48 * 48))
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.canvas.triangle.size.width = 48
    coordinator.stream_state.canvas.triangle.size.height = 48
    entity = LaMetricLightEntity(coordinator, _sky_description())
    config = StreamConfig.from_dict(
        {
            "fill_type": "tile",
            "render_mode": "triangle",
            "post_process": {"type": "none"},
        }
    )
    asyncio.run(entity._async_start_stream(config))
    asyncio.run(
        entity._async_send_stream_data(
            "session",
            bytes([30, 30, 30]) * (48 * 48),
            mask="1",
            clock=True,
            clock_color=(255, 0, 0),
        )
    )
    output = coordinator.device.send_stream_data.call_args.kwargs["rgb888_data"]
    assert any(output[0::3])
    assert not any(output[1::3])
    assert not any(output[2::3])


def test_saved_mask_defaults_override_and_none() -> None:
    from custom_components.lametric_hass_local.sky_layout import parse_layout

    coordinator = _build_sky_coordinator()
    coordinator.selected_mask_id = "saved"
    coordinator.device.start_stream = AsyncMock(return_value="session")
    coordinator.device.send_stream_data = AsyncMock()
    coordinator.async_get_sky_layout = AsyncMock(return_value=parse_layout(_layout()))
    coordinator.async_get_sky_mask = AsyncMock(return_value=bytes([0, 255, 255, 255]))
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.canvas.triangle.size.width = 2
    coordinator.stream_state.canvas.triangle.size.height = 2
    entity = LaMetricLightEntity(coordinator, _sky_description())
    config = StreamConfig.from_dict(
        {
            "fill_type": "tile",
            "render_mode": "triangle",
            "post_process": {"type": "none"},
        }
    )
    frame = bytes([9, 8, 7]) * 4
    asyncio.run(entity._async_start_stream(config))
    asyncio.run(entity._async_send_stream_data("session", frame))
    assert coordinator.async_get_sky_mask.call_args.args[0] == "saved"
    assert coordinator.device.send_stream_data.call_args.kwargs["rgb888_data"] == (
        bytes(3) + frame[3:]
    )
    asyncio.run(entity._async_send_stream_data("session", frame, mask="other"))
    assert coordinator.async_get_sky_mask.call_args.args[0] == "other"
    asyncio.run(entity._async_send_stream_data("session", frame, mask="-1"))
    assert coordinator.async_get_sky_mask.await_count == 2
    assert coordinator.device.send_stream_data.call_args.kwargs["rgb888_data"] == frame


def test_saved_mask_is_ignored_in_pixel_mode() -> None:
    coordinator = _build_sky_coordinator()
    coordinator.selected_mask_id = "saved"
    coordinator.device.start_stream = AsyncMock(return_value="session")
    coordinator.device.send_stream_data = AsyncMock()
    coordinator.async_get_sky_mask = AsyncMock()
    entity = LaMetricLightEntity(coordinator, _sky_description())
    asyncio.run(entity._async_start_stream(_build_stream_config()))
    asyncio.run(entity._async_send_stream_data("session", b"\x01\x02\x03"))
    coordinator.async_get_sky_mask.assert_not_awaited()
    coordinator.device.send_stream_data.assert_awaited_once_with(
        session_id="session", rgb888_data=b"\x01\x02\x03"
    )


def test_missing_saved_mask_does_not_send_unmasked_frame() -> None:
    from custom_components.lametric_hass_local.sky_layout import parse_layout

    coordinator = _build_sky_coordinator()
    coordinator.selected_mask_id = "missing"
    coordinator.device.start_stream = AsyncMock(return_value="session")
    coordinator.device.send_stream_data = AsyncMock()
    coordinator.async_get_sky_layout = AsyncMock(return_value=parse_layout(_layout()))
    coordinator.async_get_sky_mask = AsyncMock(
        side_effect=HomeAssistantError("Unknown SKY mask")
    )
    coordinator.stream_state = MagicMock()
    coordinator.stream_state.canvas.triangle.size.width = 2
    coordinator.stream_state.canvas.triangle.size.height = 2
    entity = LaMetricLightEntity(coordinator, _sky_description())
    config = StreamConfig.from_dict(
        {
            "fill_type": "tile",
            "render_mode": "triangle",
            "post_process": {"type": "none"},
        }
    )
    asyncio.run(entity._async_start_stream(config))
    with pytest.raises(HomeAssistantError, match="Unknown SKY mask"):
        asyncio.run(entity._async_send_stream_data("session", bytes(12)))
    coordinator.device.send_stream_data.assert_not_awaited()


def test_send_stream_data_uses_custom_api_error_message() -> None:
    """The stream send service should expose its service-specific API error text."""
    coordinator = _build_sky_coordinator()
    coordinator.device.send_stream_data = AsyncMock(
        side_effect=LaMetricApiError("bad request")
    )
    entity = LaMetricLightEntity(coordinator, _sky_description())

    with pytest.raises(
        HomeAssistantError,
        match="API error while sending pixel stream data",
    ):
        asyncio.run(entity._async_send_stream_data("session-123", bytes([1, 2, 3])))

    coordinator.device.stop_stream.assert_awaited_once()
    coordinator.async_set_stream_active.assert_awaited_once_with(False)


def test_restarting_a_renderer_never_resumes_polling_in_between() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        renderer.return_value.async_stop = AsyncMock()
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
    renderer.return_value.async_stop.assert_awaited_once()
    assert coordinator.async_set_stream_active.await_args_list == [
        call(True),
        call(True),
    ]


def test_replacing_renderer_with_manual_stream_keeps_polling_paused() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        renderer.return_value.async_stop = AsyncMock()
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
        asyncio.run(entity._async_start_stream(_triangle_config()))
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(True)
    coordinator.async_request_refresh.assert_not_awaited()


def test_failed_explicit_stop_still_ends_the_local_stream() -> None:
    entity, coordinator = _stream_entity()
    asyncio.run(entity._async_start_stream(_triangle_config()))
    coordinator.device.stop_stream.side_effect = LaMetricConnectionError("offline")
    with pytest.raises(HomeAssistantError, match="while stopping"):
        asyncio.run(entity._async_stop_stream())
    assert entity._stream_session_id is None
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)


def test_rejected_frame_ends_the_stream_and_reports_validation_error() -> None:
    entity, coordinator = _stream_entity()
    asyncio.run(entity._async_start_stream(_triangle_config()))
    coordinator.device.send_stream_data = AsyncMock(
        side_effect=ValueError("Frame must be 9 bytes")
    )
    with pytest.raises(ServiceValidationError, match="Frame must be 9 bytes"):
        asyncio.run(entity._async_send_stream_data("ab" * 16, bytes(3)))
    coordinator.device.stop_stream.assert_awaited_once()
    assert entity._stream_session_id is None
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)


def test_failing_start_stream_resumes_polling() -> None:
    entity, coordinator = _stream_entity()
    coordinator.device.start_stream = AsyncMock(
        side_effect=LaMetricConnectionError("offline")
    )
    with _patched_renderer(), pytest.raises(HomeAssistantError):
        asyncio.run(entity._async_start_stream(_triangle_config(), _renderer_options()))
    assert coordinator.async_set_stream_active.await_args_list == [
        call(True),
        call(False),
    ]
    coordinator.device.start_stream = AsyncMock(return_value=None)
    coordinator.async_set_stream_active.reset_mock()
    with _patched_renderer():
        result = asyncio.run(
            entity._async_start_stream(_triangle_config(), _renderer_options())
        )
    assert result["success"] is False
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)


def test_renderer_that_cannot_render_fails_the_start_with_a_message() -> None:
    entity, coordinator = _stream_entity()
    with _patched_renderer() as renderer:
        renderer.return_value.async_start.side_effect = ValueError(
            "Cannot render the first frame: boom"
        )
        with pytest.raises(ServiceValidationError, match="first frame"):
            asyncio.run(
                entity._async_start_stream(_triangle_config(), _renderer_options())
            )
    assert entity._renderer is None
    coordinator.device.stop_stream.assert_awaited_once()
    assert coordinator.async_set_stream_active.await_args_list[-1] == call(False)
