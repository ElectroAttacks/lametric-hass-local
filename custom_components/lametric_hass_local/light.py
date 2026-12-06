"""Light platform for LaMetric devices."""

from __future__ import annotations

import asyncio
import math
import socket
import struct
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any, cast

import probatio as vol
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    LightEntity,
    LightEntityDescription,
)
from homeassistant.components.light.const import ColorMode
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.color import brightness_to_value, value_to_brightness
from lametric import (
    DeviceModels,
    StreamConfig,
)
from lametric.const import CanvasRenderMode

from .const import (
    CONF_STREAM_CLOCK,
    CONF_STREAM_CLOCK_COLOR,
    CONF_STREAM_COLORS,
    CONF_STREAM_CONFIG,
    CONF_STREAM_GRADIENT_ANGLE,
    CONF_STREAM_MASK,
    CONF_STREAM_RGB_DATA,
    CONF_STREAM_SESSION_ID,
    SERVICE_GET_SKY_LAYOUT,
    SERVICE_GET_SKY_MASKS,
    SERVICE_SEND_STREAM_DATA,
    SERVICE_SEND_STREAM_GRADIENT,
    SERVICE_START_STREAM,
    SERVICE_STOP_STREAM,
    STREAM_MASK_NONE,
)
from .coordinator import (
    LaMetricConfigEntry,
    LaMetricCoordinator,
)
from .entity import LaMetricEntity, async_cleanup_stale_entities
from .helpers import lametric_api_exception_handler
from .sky_gradient import SkyGradient
from .sky_layout import render_clock

BRIGHTNESS_SCALE = (1, 100)
LMSP_HEADER = struct.Struct("<4sH16sBBBBHHHHH")
MAX_UDP_PAYLOAD = 65507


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
        {vol.Required(CONF_STREAM_CONFIG): _coerce_stream_config},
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
        SERVICE_SEND_STREAM_GRADIENT,
        {
            vol.Required(CONF_STREAM_SESSION_ID): str,
            vol.Required(CONF_STREAM_COLORS): _coerce_gradient_colors,
            vol.Required(CONF_STREAM_GRADIENT_ANGLE): _coerce_gradient_angle,
            vol.Optional(CONF_STREAM_CLOCK, default=False): bool,
            vol.Optional(CONF_STREAM_CLOCK_COLOR): _coerce_rgb_triplet,
            vol.Optional(CONF_STREAM_MASK): str,
        },
        "_async_send_stream_gradient",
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
        self._gradient: SkyGradient | None = None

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

        return {
            "stream_status": stream.status,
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
    async def _async_start_stream(self, config: StreamConfig) -> dict[str, Any]:
        """Start a pixel-streaming session (SKY only)."""
        session_id = await self.coordinator.device.start_stream(stream_config=config)

        if session_id is None:
            return {
                "success": False,
                "message": (
                    f"Failed to start stream on LaMetric device at "
                    f"{self.coordinator.device.host}."
                ),
            }

        self._stream_session_id = session_id
        self._stream_render_mode = config.render_mode
        self._gradient = None
        await self.coordinator.async_request_refresh()

        return {"success": True, "session_id": session_id}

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
        await self.coordinator.device.stop_stream()
        self._stream_session_id = None
        self._stream_render_mode = None
        self._gradient = None

        await self.coordinator.async_request_refresh()

    @lametric_api_exception_handler
    async def _async_send_stream_gradient(
        self,
        session_id: str,
        colors: list[tuple[int, int, int]],
        gradient_angle: float,
        clock: bool = False,
        clock_color: tuple[int, int, int] | None = None,
        mask: str | None = None,
    ) -> None:
        """Render and send a fading gradient for the active stream."""
        if session_id != self._stream_session_id or self._stream_render_mode is None:
            raise ServiceValidationError(
                "Rendering requires a stream started by this integration"
            )
        stream = self.coordinator.stream_state
        if stream is None:
            raise ServiceValidationError("Stream canvas information is unavailable")
        canvas = (
            stream.canvas.triangle
            if self._stream_render_mode == CanvasRenderMode.TRIANGLE
            else stream.canvas.pixel
        )
        scale = 2 if self._stream_render_mode == CanvasRenderMode.TRIANGLE else 1
        width, height = canvas.size.width * scale, canvas.size.height * scale
        if width * height * 3 + LMSP_HEADER.size > MAX_UDP_PAYLOAD:
            raise ServiceValidationError("Gradient frame exceeds the UDP size limit")
        if self._gradient is None or (
            self._gradient.width != width or self._gradient.height != height
        ):
            try:
                self._gradient = SkyGradient(width, height)
            except ValueError as error:
                raise ServiceValidationError(str(error)) from error
        frame = self._gradient.render(colors, gradient_angle, monotonic())
        frame = await self._async_apply_stream_overlays(
            session_id, frame, clock, clock_color, mask, (width, height)
        )
        try:
            session = bytes.fromhex(session_id)
        except ValueError as error:
            raise ServiceValidationError("Invalid stream session ID") from error
        if len(session) != 16:
            raise ServiceValidationError("Invalid stream session ID")
        packet = (
            LMSP_HEADER.pack(
                stream.protocol.encode().ljust(4, b"\0")[:4],
                int(str(stream.version.major)),
                session,
                0,
                0,
                1,
                0,
                0,
                0,
                width,
                height,
                len(frame),
            )
            + frame
        )
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                await asyncio.get_running_loop().sock_sendto(
                    sock, packet, (self.coordinator.device.host, stream.port)
                )
        except OSError as error:
            raise HomeAssistantError("Failed to send SKY gradient frame") from error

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
        rgb_data = await self._async_apply_stream_overlays(
            session_id, rgb_data, clock, clock_color, mask
        )
        await self.coordinator.device.send_stream_data(
            session_id=session_id,
            rgb888_data=rgb_data,
        )

    async def _async_apply_stream_overlays(
        self,
        session_id: str,
        rgb_data: bytes,
        clock: bool,
        clock_color: tuple[int, int, int] | None,
        mask: str | None,
        dimensions: tuple[int, int] | None = None,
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
            width, height = dimensions or (canvas.size.width, canvas.size.height)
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
