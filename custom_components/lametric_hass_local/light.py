"""Light platform for LaMetric devices."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any, cast

import aiohttp
import probatio as vol
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    LightEntity,
    LightEntityDescription,
)
from homeassistant.components.light.const import ColorMode
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.color import brightness_to_value, value_to_brightness
from lametric import (
    DeviceModels,
    LaMetricApiError,
    StreamConfig,
)
from lametric.const import CanvasRenderMode

from .const import (
    CONF_STREAM_CLOCK,
    CONF_STREAM_CLOCK_COLOR,
    CONF_STREAM_COLORS,
    CONF_STREAM_CONFIG,
    CONF_STREAM_DYNAMICS,
    CONF_STREAM_EFFECT,
    CONF_STREAM_FADING_PIXELS,
    CONF_STREAM_FPS,
    CONF_STREAM_GRADIENT_ANGLE,
    CONF_STREAM_LIFT_BRIGHTNESS,
    CONF_STREAM_MASK,
    CONF_STREAM_MOTION,
    CONF_STREAM_RENDERER,
    CONF_STREAM_RGB_DATA,
    CONF_STREAM_SESSION_ID,
    CONF_STREAM_TRANSITION,
    LOGGER,
    SERVICE_GET_SKY_LAYOUT,
    SERVICE_GET_SKY_MASKS,
    SERVICE_SEND_STREAM_DATA,
    SERVICE_START_STREAM,
    SERVICE_STOP_STREAM,
    SERVICE_UPDATE_STREAM_RENDERER,
    STREAM_MASK_NONE,
    STREAM_STATUS_RECEIVING,
)
from .coordinator import (
    LaMetricConfigEntry,
    LaMetricCoordinator,
)
from .entity import LaMetricEntity, async_cleanup_stale_entities
from .helpers import lametric_api_exception_handler
from .sky_gradient import GradientEffect
from .sky_layout import render_clock
from .sky_motion import WavesMotion
from .sky_render import (
    FADING_PIXELS_DEFAULTS,
    MAX_FPS,
    FadingPixelsLayer,
    SkyEffect,
    SkyMotion,
    SkyRenderer,
    check_frame_size,
)

BRIGHTNESS_SCALE = (1, 100)
EFFECTS: dict[str, type[SkyEffect]] = {"gradient": GradientEffect}
MOTION_EFFECTS: dict[str, type[SkyMotion]] = {"waves": WavesMotion}
# Sentinel distinguishing "not provided" from an explicit None (disable) for
# options where both are meaningful, such as motion and fading_pixels.
_OMITTED: Any = object()


LIGHTS = [
    LightEntityDescription(
        key="sky_light",
        translation_key="sky_light",
    )
]


def _coerce_stream_config(value: object) -> StreamConfig:
    """Coerce a plain dict into a StreamConfig dataclass."""
    if isinstance(value, StreamConfig):
        return value

    if not isinstance(value, Mapping):
        raise vol.Invalid(f"Cannot convert {type(value)} to StreamConfig")

    data = dict(cast(Mapping[str, Any], value))

    if "canvas" in data:
        canvas = data["canvas"]

        if not isinstance(canvas, Mapping):
            raise vol.Invalid("config.canvas must be an object")

        data = dict(cast(Mapping[str, Any], canvas))

    post = data.get("post_process")

    if isinstance(post, Mapping):
        normalized_post = dict(cast(Mapping[str, Any], post))

        if normalized_post.get("type") is None:
            normalized_post["type"] = "none"

        params = normalized_post.get("params")

        if isinstance(params, Mapping):
            normalized_params = dict(cast(Mapping[str, Any], params))

            if normalized_params.get("effect_type") is None:
                normalized_params["effect_type"] = "none"

            normalized_post["params"] = normalized_params

        data["post_process"] = normalized_post

    try:
        from_dict = cast(
            Callable[[Mapping[str, Any]], StreamConfig], StreamConfig.from_dict
        )

        return from_dict(data)

    except Exception as err:
        raise vol.Invalid("config is not a valid StreamConfig") from err


def _coerce_rgb_triplet(pixel: object) -> tuple[int, int, int]:
    """Validate a single RGB triplet payload."""
    if not isinstance(pixel, (list, tuple)):
        raise vol.Invalid("rgb_data must be a list of [R, G, B] triplets")

    channels: list[Any] = list(pixel)

    if len(channels) != 3:
        raise vol.Invalid("rgb_data must be a list of [R, G, B] triplets")

    validated: list[int] = []

    for channel in channels:
        if (
            isinstance(channel, bool)
            or not isinstance(channel, int)
            or not 0 <= channel <= 255
        ):
            raise vol.Invalid("rgb_data must be a list of [R, G, B] triplets")

        validated.append(channel)

    return validated[0], validated[1], validated[2]


def _coerce_rgb_data(value: object) -> bytes:
    """Flatten a list of [R, G, B] triplets into raw RGB888 bytes."""
    if isinstance(value, bytes):
        return value

    if not isinstance(value, list):
        raise vol.Invalid(f"Cannot convert {type(value)} to bytes")

    flat: list[int] = []

    for pixel in cast(list[object], value):
        flat.extend(_coerce_rgb_triplet(pixel))

    return bytes(flat)


def _coerce_gradient_colors(value: object) -> list[tuple[int, int, int]]:
    """Validate the colors used as gradient stops."""
    if not isinstance(value, list) or not 2 <= len(value) <= 256:
        raise vol.Invalid("colors must contain between 2 and 256 RGB triplets")
    return [_coerce_rgb_triplet(pixel) for pixel in value]


def _coerce_gradient_angle(value: object) -> float:
    """Validate a finite gradient angle in degrees."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise vol.Invalid("gradient_angle must be a number")
    angle = float(value)
    if not math.isfinite(angle) or not 0 <= angle <= 360:
        raise vol.Invalid("gradient_angle must be between 0 and 360")
    return angle


def _coerce_transition(value: object) -> float:
    """Validate a finite, non-negative transition time in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise vol.Invalid("transition must be a number")
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 <= seconds <= 60:
        raise vol.Invalid("transition must be between 0 and 60 seconds")
    return seconds


def _coerce_fps(value: object) -> int:
    """Validate the renderer frame rate."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise vol.Invalid("fps must be an integer")
    if not 1 <= value <= MAX_FPS:
        raise vol.Invalid(f"fps must be between 1 and {MAX_FPS}")
    return value


def _coerce_dynamics(value: object) -> dict[str, Any] | None:
    """Validate a dynamic scene (palette and speed); None switches it off."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise vol.Invalid("dynamics must be an object with palette and speed")
    data = cast(Mapping[str, Any], value)
    if set(data) - {"palette", "speed"} or set(data) != {"palette", "speed"}:
        raise vol.Invalid("dynamics requires exactly palette and speed")
    palette = data["palette"]
    if not isinstance(palette, list) or not 2 <= len(palette) <= 256:
        raise vol.Invalid("palette must contain between 2 and 256 RGB triplets")
    speed = data["speed"]
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise vol.Invalid("speed must be a number")
    if not math.isfinite(float(speed)) or not 0 < float(speed) <= 1:
        raise vol.Invalid("speed must be greater than 0 and at most 1")
    return {
        "palette": [_coerce_rgb_triplet(pixel) for pixel in palette],
        "speed": float(speed),
    }


def _coerce_motion(value: object) -> tuple[str, dict[str, Any]] | None:
    """Validate a background motion effect spec; None disables it."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise vol.Invalid("motion must be an object")
    data = dict(cast(Mapping[str, Any], value))
    name = data.pop("effect", None)
    if name not in MOTION_EFFECTS:
        raise vol.Invalid(
            f"motion.effect must be one of {', '.join(sorted(MOTION_EFFECTS))}"
        )
    return cast(str, name), data


FADING_PIXELS_KEYS = frozenset(FADING_PIXELS_DEFAULTS)


def _coerce_fading_pixels(value: object) -> dict[str, Any] | None:
    """Validate fading-pixels overlay parameters; None disables it."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise vol.Invalid("fading_pixels must be an object")
    data = cast(Mapping[str, Any], value)
    if set(data) - FADING_PIXELS_KEYS:
        raise vol.Invalid(
            f"fading_pixels accepts only {', '.join(sorted(FADING_PIXELS_KEYS))}"
        )
    merged = {**FADING_PIXELS_DEFAULTS, **data}
    if not isinstance(merged["smooth"], bool):
        raise vol.Invalid("smooth must be a boolean")
    return merged


def _build_motion(
    width: int, height: int, spec: tuple[str, dict[str, Any]] | None
) -> SkyMotion | None:
    """Construct the requested motion effect, or None if it is disabled."""
    if spec is None:
        return None
    name, options = spec
    return MOTION_EFFECTS[name](width, height, options)


def _build_fading_pixels(
    width: int, height: int, spec: dict[str, Any] | None
) -> FadingPixelsLayer | None:
    """Construct the fading-pixels overlay, or None if it is disabled."""
    if spec is None:
        return None
    return FadingPixelsLayer(width, height, **spec)


# Options shared by the renderer of start_stream and update_stream_renderer.
RENDERER_OPTIONS: dict[Any, Any] = {
    vol.Optional(CONF_STREAM_FPS): _coerce_fps,
    vol.Optional(CONF_STREAM_CLOCK): bool,
    vol.Optional(CONF_STREAM_CLOCK_COLOR): _coerce_rgb_triplet,
    vol.Optional(CONF_STREAM_MASK): str,
    vol.Optional(CONF_STREAM_MOTION): _coerce_motion,
    vol.Optional(CONF_STREAM_FADING_PIXELS): _coerce_fading_pixels,
    vol.Optional(CONF_STREAM_COLORS): _coerce_gradient_colors,
    vol.Optional(CONF_STREAM_GRADIENT_ANGLE): _coerce_gradient_angle,
    vol.Optional(CONF_STREAM_TRANSITION): _coerce_transition,
    vol.Optional(CONF_STREAM_LIFT_BRIGHTNESS): bool,
    vol.Optional(CONF_STREAM_DYNAMICS): _coerce_dynamics,
}
START_RENDERER_SCHEMA = vol.Schema(
    {vol.Required(CONF_STREAM_EFFECT): vol.In(list(EFFECTS)), **RENDERER_OPTIONS}
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LaMetricConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up LaMetric light entities for a config entry."""
    coordinator = config_entry.runtime_data
    serial_number = coordinator.data.serial_number
    is_sky = coordinator.data.model == DeviceModels.SKY

    async_cleanup_stale_entities(
        hass,
        config_entry,
        Platform.LIGHT,
        {f"{serial_number}-{description.key}" for description in LIGHTS}
        if is_sky
        else set(),
    )

    if not is_sky:
        return

    async_add_entities(
        LaMetricLightEntity(coordinator, description) for description in LIGHTS
    )

    platform = async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_GET_SKY_LAYOUT,
        {},
        "_async_get_sky_layout",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        SERVICE_GET_SKY_MASKS,
        {},
        "_async_get_sky_masks",
        supports_response=SupportsResponse.ONLY,
    )
    platform.async_register_entity_service(
        SERVICE_START_STREAM,
        {
            vol.Required(CONF_STREAM_CONFIG): _coerce_stream_config,
            vol.Optional(CONF_STREAM_RENDERER): START_RENDERER_SCHEMA,
        },
        "_async_start_stream",
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        SERVICE_STOP_STREAM,
        {},
        "_async_stop_stream",
    )

    platform.async_register_entity_service(
        SERVICE_SEND_STREAM_DATA,
        {
            vol.Required(CONF_STREAM_SESSION_ID): str,
            vol.Required(CONF_STREAM_RGB_DATA): _coerce_rgb_data,
            vol.Optional(CONF_STREAM_CLOCK, default=False): bool,
            vol.Optional(CONF_STREAM_CLOCK_COLOR): _coerce_rgb_triplet,
            vol.Optional(CONF_STREAM_MASK): str,
        },
        "_async_send_stream_data",
    )
    platform.async_register_entity_service(
        SERVICE_UPDATE_STREAM_RENDERER,
        RENDERER_OPTIONS,
        "_async_update_stream_renderer",
    )


class LaMetricLightEntity(LaMetricEntity, LightEntity):
    """Light entity backed by LaMetric display state."""

    def __init__(
        self,
        coordinator: LaMetricCoordinator,
        description: LightEntityDescription,
    ) -> None:
        """Initialize the LaMetric light entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.data.serial_number}-{description.key}"
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self._attr_color_mode = ColorMode.BRIGHTNESS
        self._stream_session_id: str | None = None
        self._stream_render_mode: CanvasRenderMode | None = None
        self._renderer: SkyRenderer | None = None
        self._renderer_effect_name: str | None = None

    def _brightness_scale(self) -> tuple[int, int]:
        """Return the brightness range currently enforced by the device."""
        if limits := self.coordinator.data.display.brightness_limit:
            return int(limits.min), int(limits.max)

        return BRIGHTNESS_SCALE

    @property
    def available(self) -> bool:
        """Return whether the light is currently usable."""
        display = self.coordinator.data.display
        return self.coordinator.last_update_success and display.on is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the display is on."""
        return self.coordinator.data.display.on

    @property
    def brightness(self) -> int | None:
        """Return brightness on Home Assistant's 0-255 scale."""
        brightness = self.coordinator.data.display.brightness
        return value_to_brightness(self._brightness_scale(), float(brightness))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the current stream state metadata."""
        stream = self.coordinator.stream_state
        if stream is None:
            return {}

        renderer = (
            {"renderer_effect": self._renderer_effect_name}
            if self._renderer is not None and self._renderer.running
            else {}
        )
        return {
            **renderer,
            "stream_status": (
                STREAM_STATUS_RECEIVING if self.coordinator.streaming else stream.status
            ),
            "canvas_pixel": {
                "height": stream.canvas.pixel.size.height,
                "width": stream.canvas.pixel.size.width,
            },
            "canvas_triangle": {
                "height": stream.canvas.triangle.size.height,
                "width": stream.canvas.triangle.size.width,
            },
        }

    @lametric_api_exception_handler
    async def async_turn_on(self, /, **kwargs: Any) -> None:
        """Turn the display light on and optionally set brightness."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)

        if brightness is not None:
            brightness = math.ceil(
                brightness_to_value(self._brightness_scale(), brightness)
            )

        await self.coordinator.device.set_display(on=True, brightness=brightness)

        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler
    async def async_turn_off(self, /, **_kwargs: Any) -> None:
        """Turn the display light off."""

        await self.coordinator.device.set_display(on=False)

        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler
    async def _async_get_sky_layout(self) -> dict[str, Any]:
        """Return the validated layout of this SKY."""
        layout = await self.coordinator.async_get_sky_layout()
        return layout.as_dict()

    @lametric_api_exception_handler
    async def _async_get_sky_masks(self) -> dict[str, Any]:
        """Return the available masks reported by this SKY."""
        return {"masks": await self.coordinator.async_get_sky_masks()}

    @lametric_api_exception_handler(
        connection_error_message=(
            "Failed to connect to LaMetric device at {host} while starting the "
            "pixel stream."
        ),
        api_error_message=(
            "API error while starting the pixel stream on LaMetric device at {host}."
        ),
    )
    async def _async_start_stream(
        self, config: StreamConfig, renderer: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Start a pixel-streaming session, optionally rendered in the background."""
        if self.coordinator.stream_state is None:
            await self.coordinator.async_refresh_stream_state()
        if self.coordinator.stream_state is None:
            raise ServiceValidationError("Stream canvas information is unavailable")
        prepared = None
        if renderer is not None:
            prepared = await self._async_prepare_renderer(config.render_mode, renderer)
        await self._async_stop_renderer(resume=False)
        # Pause before the device switches to streaming: a poll in that moment
        # would time out and mark the entities unavailable.
        await self.coordinator.async_set_stream_active(True)
        try:
            session_id = await self.coordinator.device.start_stream(
                stream_config=config
            )
        except Exception:
            self._stream_session_id = None
            self._stream_render_mode = None
            await self.coordinator.async_set_stream_active(False)
            raise

        if session_id is None:
            self._stream_session_id = None
            self._stream_render_mode = None
            LOGGER.warning("Failed to start stream on %s", self.coordinator.device.host)
            await self.coordinator.async_set_stream_active(False)
            return {
                "success": False,
                "message": (
                    f"Failed to start stream on LaMetric device at "
                    f"{self.coordinator.device.host}."
                ),
            }

        self._stream_session_id = session_id
        self._stream_render_mode = config.render_mode

        if prepared is None:
            return {"success": True, "session_id": session_id}

        try:
            await self._start_renderer(session_id, prepared)
        except ValueError, HomeAssistantError:
            await self._async_stop_stream()
            raise

        return {"success": True, "session_id": session_id}

    def _canvas_size(self, render_mode: CanvasRenderMode | None) -> tuple[int, int]:
        """Return the frame size streamed for a render mode."""
        stream = self.coordinator.stream_state
        if stream is None or render_mode is None:
            raise ServiceValidationError("Stream canvas information is unavailable")
        if render_mode == CanvasRenderMode.TRIANGLE:
            size, scale = stream.canvas.triangle.size, 2
        else:
            size, scale = stream.canvas.pixel.size, 1
        return size.width * scale, size.height * scale

    async def _async_resolve_mask(
        self,
        mask: str | None,
        render_mode: CanvasRenderMode | None,
        size: tuple[int, int],
        *,
        use_selected: bool,
    ) -> bytes | None:
        """Rasterize the requested mask; the selected mask applies when allowed."""
        if mask is None and use_selected and self.coordinator.selected_mask_id:
            if render_mode == CanvasRenderMode.TRIANGLE:
                mask = self.coordinator.selected_mask_id
        if mask is None or mask == STREAM_MASK_NONE:
            return None
        if render_mode != CanvasRenderMode.TRIANGLE:
            raise ServiceValidationError("Masks require triangle render mode")
        layout = await self.coordinator.async_get_sky_layout()
        return await self.coordinator.async_get_sky_mask(mask, layout, *size)

    async def _async_prepare_renderer(
        self, render_mode: CanvasRenderMode, options: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate renderer options and load everything it needs before streaming."""
        options = dict(options)
        clock = options.pop(CONF_STREAM_CLOCK, False)
        clock_color = options.pop(CONF_STREAM_CLOCK_COLOR, None)
        if clock_color is not None and not clock:
            raise ServiceValidationError("clock_color requires clock to be enabled")
        mask = options.pop(CONF_STREAM_MASK, None)
        fps = options.pop(CONF_STREAM_FPS, MAX_FPS)
        motion_spec = options.pop(CONF_STREAM_MOTION, None)
        fading_spec = options.pop(CONF_STREAM_FADING_PIXELS, None)
        effect_name = options.pop(CONF_STREAM_EFFECT)
        width, height = self._canvas_size(render_mode)
        try:
            check_frame_size(width, height)
            effect = EFFECTS[effect_name](width, height, options)
            motion = _build_motion(width, height, motion_spec)
            fading_pixels = _build_fading_pixels(width, height, fading_spec)
        except ValueError as error:
            raise ServiceValidationError(str(error)) from error
        layout = await self.coordinator.async_get_sky_layout() if clock else None
        cells = await self._async_resolve_mask(
            mask, render_mode, (width, height), use_selected=True
        )
        return {
            "name": effect_name,
            "effect": effect,
            "fps": fps,
            "clock": clock,
            "clock_color": clock_color,
            "layout": layout,
            "mask": cells,
            "motion": motion,
            "fading_pixels": fading_pixels,
        }

    async def _start_renderer(self, session_id: str, prepared: dict[str, Any]) -> None:
        """Create and start the background renderer for a freshly started stream."""
        stream = self.coordinator.stream_state
        if stream is None:
            raise ServiceValidationError("Stream canvas information is unavailable")
        prepared = dict(prepared)
        name = prepared.pop("name")
        try:
            renderer = SkyRenderer(
                self.hass,
                host=self.coordinator.device.host,
                port=stream.port,
                protocol=stream.protocol,
                version=int(str(stream.version.major)),
                session_id=session_id,
                on_stopped=self._renderer_stopped,
                **prepared,
            )
        except ValueError as error:
            raise ServiceValidationError(str(error)) from error
        # Register first: the renderer may report that it stopped while starting.
        self._renderer = renderer
        self._renderer_effect_name = name
        try:
            await renderer.async_start()
        except ValueError as error:
            self._renderer = None
            raise ServiceValidationError(str(error)) from error
        except HomeAssistantError:
            self._renderer = None
            raise

    @callback
    def _renderer_stopped(self) -> None:
        """Forget a renderer that ended on its own."""
        self._renderer = None
        self.async_write_ha_state()
        self.hass.async_create_task(self._async_stop_stream())

    async def _async_stop_renderer(self, *, resume: bool = True) -> None:
        """Stop the background renderer, if any, and resume polling."""
        renderer, self._renderer = self._renderer, None
        if renderer is not None:
            await renderer.async_stop()
            if resume:
                await self.coordinator.async_set_stream_active(False)

    async def async_will_remove_from_hass(self) -> None:
        """Stop rendering when the entity goes away."""
        had_stream = self._stream_session_id is not None
        await self._async_stop_renderer(resume=False)
        self.coordinator.stream_active = False
        if had_stream:
            # Leave the device idle so that the next coordinator, for example after
            # a reload, does not start by polling a device that is still streaming.
            try:
                await self.coordinator.device.stop_stream()
            except (LaMetricApiError, TimeoutError, aiohttp.ClientError) as error:
                LOGGER.debug("Could not stop the stream on removal: %s", error)
            self._stream_session_id = None
            self._stream_render_mode = None
        await super().async_will_remove_from_hass()

    @lametric_api_exception_handler(
        connection_error_message=(
            "Failed to connect to LaMetric device at {host} while stopping the "
            "pixel stream."
        ),
        api_error_message=(
            "API error while stopping the pixel stream on LaMetric device at {host}."
        ),
    )
    async def _async_stop_stream(self) -> None:
        """Stop an active pixel-streaming session (SKY only)."""
        await self._async_stop_renderer(resume=False)
        try:
            await self.coordinator.device.stop_stream()
        finally:
            self._stream_session_id = None
            self._stream_render_mode = None
            await self.coordinator.async_set_stream_active(False)

    async def _async_update_stream_renderer(self, **options: Any) -> None:
        """Change options of the running renderer; omitted options stay as they are."""
        renderer = self._renderer
        if renderer is None or not renderer.running:
            raise ServiceValidationError("No renderer is running on this stream")
        clock = options.pop(CONF_STREAM_CLOCK, None)
        clock_color = options.pop(CONF_STREAM_CLOCK_COLOR, None)
        mask = options.pop(CONF_STREAM_MASK, None)
        fps = options.pop(CONF_STREAM_FPS, None)
        motion_spec = options.pop(CONF_STREAM_MOTION, _OMITTED)
        fading_spec = options.pop(CONF_STREAM_FADING_PIXELS, _OMITTED)
        if clock_color is not None and not (renderer.clock if clock is None else clock):
            raise ServiceValidationError("clock_color requires clock to be enabled")
        if unsupported := set(options) - renderer.effect.OPTIONS:
            raise ServiceValidationError(
                f"Unsupported options for this effect: {', '.join(sorted(unsupported))}"
            )
        layout = await self.coordinator.async_get_sky_layout() if clock else None
        cells = (
            await self._async_resolve_mask(
                mask, self._stream_render_mode, renderer.size, use_selected=False
            )
            if mask is not None
            else None
        )
        width, height = renderer.size
        try:
            if mask is not None:
                renderer.set_mask(cells)
            if clock is not None or clock_color is not None:
                renderer.set_clock(
                    renderer.clock if clock is None else clock, clock_color, layout
                )
            if fps is not None:
                renderer.fps = fps
            if motion_spec is not _OMITTED:
                renderer.set_motion(_build_motion(width, height, motion_spec))
            if fading_spec is not _OMITTED:
                renderer.set_fading_pixels(
                    _build_fading_pixels(width, height, fading_spec)
                )
            renderer.update_effect(options)
        except ValueError as error:
            raise ServiceValidationError(str(error)) from error

    @lametric_api_exception_handler(
        connection_error_message=(
            "Failed to connect to LaMetric device at {host} while sending pixel "
            "stream data."
        ),
        api_error_message=(
            "API error while sending pixel stream data to LaMetric device at {host}."
        ),
    )
    async def _async_send_stream_data(
        self,
        session_id: str,
        rgb_data: bytes,
        clock: bool = False,
        clock_color: tuple[int, int, int] | None = None,
        mask: str | None = None,
    ) -> None:
        """Send RGB pixel data to an active streaming session (SKY only)."""
        try:
            rgb_data = await self._async_apply_stream_overlays(
                session_id, rgb_data, clock, clock_color, mask
            )
            await self.coordinator.device.send_stream_data(
                session_id=session_id,
                rgb888_data=rgb_data,
            )
        except Exception as error:
            try:
                await self._async_stop_stream()
            except (
                HomeAssistantError,
                TimeoutError,
                aiohttp.ClientError,
            ) as stop_error:
                LOGGER.warning("Could not stop the failed stream: %s", stop_error)
            if isinstance(error, ValueError):
                raise ServiceValidationError(str(error)) from error
            raise

    async def _async_apply_stream_overlays(
        self,
        session_id: str,
        rgb_data: bytes,
        clock: bool,
        clock_color: tuple[int, int, int] | None,
        mask: str | None,
    ) -> bytes:
        """Apply the selected mask and clock to one complete frame."""
        if clock_color is not None and not clock:
            raise ServiceValidationError("clock_color requires clock to be enabled")
        if mask == STREAM_MASK_NONE:
            mask = None
        elif mask is None and self.coordinator.selected_mask_id is not None:
            if (
                session_id != self._stream_session_id
                or self._stream_render_mode is None
            ):
                raise ServiceValidationError(
                    "Mask selection requires a stream started by this integration"
                )
            if self._stream_render_mode == CanvasRenderMode.TRIANGLE:
                mask = self.coordinator.selected_mask_id
        if clock or mask is not None:
            if (
                session_id != self._stream_session_id
                or self._stream_render_mode is None
            ):
                raise ServiceValidationError(
                    "Rendering requires a stream started by this integration"
                )
            if (
                mask is not None
                and self._stream_render_mode != CanvasRenderMode.TRIANGLE
            ):
                raise ServiceValidationError("Masks require triangle render mode")
            stream = self.coordinator.stream_state
            if stream is None:
                raise ServiceValidationError("Stream canvas information is unavailable")
            canvas = (
                stream.canvas.triangle
                if self._stream_render_mode == CanvasRenderMode.TRIANGLE
                else stream.canvas.pixel
            )
            layout = await self.coordinator.async_get_sky_layout()
            width, height = canvas.size.width, canvas.size.height
            if len(rgb_data) != width * height * 3:
                raise ServiceValidationError(
                    "Frame size does not match the stream canvas"
                )
            if len(rgb_data) > 65535:
                raise ServiceValidationError("Frame exceeds the LMSP size limit")
            if mask is not None:
                cells = await self.coordinator.async_get_sky_mask(
                    mask, layout, width, height
                )
                output = bytearray(rgb_data)
                for index, value in enumerate(cells):
                    if not value:
                        output[index * 3 : index * 3 + 3] = b"\0\0\0"
                rgb_data = bytes(output)
            if clock:
                try:
                    rgb_data = render_clock(
                        rgb_data,
                        width,
                        height,
                        layout,
                        dt_util.now(),
                        clock_color or (255, 255, 255),
                    )
                except ValueError as error:
                    raise ServiceValidationError(str(error)) from error
        return rgb_data
