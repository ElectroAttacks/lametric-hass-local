"""Background renderer that streams effect frames to a SKY at a steady rate."""

from __future__ import annotations

import asyncio
import math
import random
import socket
import struct
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from datetime import datetime
from time import monotonic
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from PIL import Image, ImageChops

from .const import LOGGER
from .sky_layout import SkyLayout, clock_intensities

LMSP_HEADER = struct.Struct("<4sH16sBBBBHHHHH")
MAX_UDP_PAYLOAD = 65507
MAX_FPS = 30
STATS_WINDOW = 5.0
# Warn about a single gap once it exceeds this many frame periods, so the
# threshold scales with a deliberately throttled fps instead of a fixed time.
FRAME_GAP_WARNING_FACTOR = 3
# How long async_stop waits for the render thread to notice it was asked to stop.
JOIN_TIMEOUT = 2.0
# Resolution of every position/brightness lookup table built for a frame.
LUT_SIZE = 256


def check_frame_size(width: int, height: int) -> None:
    """Reject canvases whose frame does not fit one UDP packet."""
    if width * height * 3 + LMSP_HEADER.size > MAX_UDP_PAYLOAD:
        raise ValueError("Frame exceeds the UDP size limit")


def axis_positions(width: int, height: int, angle: float) -> bytes:
    """Project every pixel of a canvas onto an axis, as LUT_SIZE discrete steps.

    Shared by anything that samples or moves along a direction in degrees, such
    as the gradient effect and background motion effects like waves.
    """
    radians = math.radians(angle)
    dx, dy = math.cos(radians), math.sin(radians)
    cx, cy = (width - 1) / 2, (height - 1) / 2
    radius = abs(dx) * cx + abs(dy) * cy
    positions = bytearray()
    for y in range(height):
        for x in range(width):
            position = (
                ((dx * (x - cx) + dy * (y - cy)) / radius + 1) / 2
                if radius > 0
                else 0.0
            )
            positions.append(round(max(0.0, min(1.0, position)) * (LUT_SIZE - 1)))
    return bytes(positions)


class SkyEffect(ABC):
    """Produce complete RGB frames for one canvas from a set of options."""

    OPTIONS: frozenset[str] = frozenset()

    def __init__(self, width: int, height: int, options: Mapping[str, Any]) -> None:
        """Bind the effect to a canvas and apply its initial options."""
        self.width = width
        self.height = height
        self._apply(options, initial=True)

    def update(self, options: Mapping[str, Any]) -> None:
        """Merge changed options into the running effect."""
        self._apply(options, initial=False)

    def _apply(self, options: Mapping[str, Any], *, initial: bool) -> None:
        unknown = set(options) - self.OPTIONS
        if unknown:
            raise ValueError(
                f"Unsupported options for this effect: {', '.join(sorted(unknown))}"
            )
        self.configure(options, initial=initial)

    @abstractmethod
    def configure(self, options: Mapping[str, Any], *, initial: bool) -> None:
        """Validate and store options; raise ValueError if they are unusable."""

    def foreground_scale(self) -> float:
        """Return a brightness factor for foreground content such as the clock."""
        return 1.0

    @abstractmethod
    def render(self, now: float) -> Image.Image:
        """Render the frame for a monotonic timestamp as an RGB image."""


class SkyMotion(ABC):
    """Darken a rendered frame over time, combinable with any SkyEffect.

    Mirrors the OPTIONS/configure/update shape of SkyEffect, but modulates an
    existing frame instead of producing one, so new motion effects (the SKY's
    own waves, breathing, sparkle, ...) can be added as additional registry
    entries without touching SkyRenderer or any SkyEffect.
    """

    OPTIONS: frozenset[str] = frozenset()

    def __init__(self, width: int, height: int, options: Mapping[str, Any]) -> None:
        """Bind the motion effect to a canvas and apply its initial options."""
        self.width = width
        self.height = height
        self._apply(options, initial=True)

    def update(self, options: Mapping[str, Any]) -> None:
        """Merge changed options into the running motion effect."""
        self._apply(options, initial=False)

    def _apply(self, options: Mapping[str, Any], *, initial: bool) -> None:
        unknown = set(options) - self.OPTIONS
        if unknown:
            raise ValueError(
                "Unsupported options for this motion effect: "
                f"{', '.join(sorted(unknown))}"
            )
        self.configure(options, initial=initial)

    @abstractmethod
    def configure(self, options: Mapping[str, Any], *, initial: bool) -> None:
        """Validate and store options; raise ValueError if they are unusable."""

    @abstractmethod
    def apply(self, frame: Image.Image, now: float) -> Image.Image:
        """Darken the frame for a monotonic timestamp; return the result."""


# Matches the defaults of the streaming API's own fading_pixels post-processing,
# so enabling the overlay without further options looks like the device preset.
FADING_PIXELS_DEFAULTS: Final[dict[str, Any]] = {
    "smooth": True,
    "pixel_fill": 1.0,
    "fade_speed": 0.005,
    "pixel_base": 0.05,
}
# fade_speed is a brightness change per render cycle at this reference rate,
# not the renderer's actual fps, again matching the streaming API.
FADING_PIXELS_REFERENCE_RATE = 30.0


def _validate_fraction(value: float, name: str) -> float:
    """Validate a 0..1 fraction parameter, as the streaming API requires."""
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be finite and between 0 and 1")
    return value


def _pulse(phase: float, *, smooth: bool) -> float:
    """Return a 0..1 pulse for a 0..1 phase: a triangle wave or a sawtooth."""
    return (1.0 - abs(2.0 * phase - 1.0)) if smooth else (1.0 - phase)


class FadingPixelsLayer:
    """Fade every pixel of the canvas in and out on its own, independent pace.

    Reimplements the streaming API's device-side fading_pixels post-processing
    on the client, so it can be combined with any effect and tuned without a
    round trip through the device's own, more limited post-processing config.
    """

    def __init__(
        self,
        width: int,
        height: int,
        *,
        smooth: bool = True,
        pixel_fill: float = 1.0,
        fade_speed: float = 0.005,
        pixel_base: float = 0.05,
    ) -> None:
        """Validate the parameters and assign every pixel its own random phase."""
        self._smooth = bool(smooth)
        self._pixel_fill = _validate_fraction(float(pixel_fill), "pixel_fill")
        self._fade_speed = _validate_fraction(float(fade_speed), "fade_speed")
        self._pixel_base = _validate_fraction(float(pixel_base), "pixel_base")
        self._size = (width, height)
        self._started = monotonic()
        pixels = width * height
        # Every pixel fades at its own phase, so they never move in step.
        self._offsets = random.randbytes(pixels)
        # A second, independent draw decides which pixels fade at all.
        ranks = random.randbytes(pixels)
        # *256, not *255: a fill of 1.0 must include every byte value 0..255.
        threshold = round(self._pixel_fill * 256)
        include_table = bytes(255 if value < threshold else 0 for value in range(256))
        self._included = Image.frombytes(
            "L", self._size, ranks.translate(include_table)
        )
        base = Image.new("L", self._size, round(self._pixel_base * 255))
        self._base = Image.merge("RGB", (base, base, base))

    def level(self, now: float) -> Image.Image:
        """Return this instant's per-pixel brightness as an RGB multiplier."""
        travel = (now - self._started) * FADING_PIXELS_REFERENCE_RATE * self._fade_speed
        period = 2.0 if self._smooth else 1.0
        table = bytes(
            round(
                255
                * (
                    self._pixel_base
                    + (1 - self._pixel_base)
                    * _pulse(
                        (offset / 255 + travel / period) % 1.0, smooth=self._smooth
                    )
                )
            )
            for offset in range(256)
        )
        oscillating = Image.frombytes("L", self._size, self._offsets.translate(table))
        oscillating = Image.merge("RGB", (oscillating, oscillating, oscillating))
        return Image.composite(oscillating, self._base, self._included)


class SkyRenderer:
    """Send frames of one effect over UDP with a fixed deadline-based cadence."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        effect: SkyEffect,
        host: str,
        port: int,
        protocol: str,
        version: int,
        session_id: str,
        fps: int,
        layout: SkyLayout | None = None,
        clock: bool = False,
        clock_color: tuple[int, int, int] | None = None,
        mask: bytes | None = None,
        motion: SkyMotion | None = None,
        fading_pixels: FadingPixelsLayer | None = None,
        on_stopped: Callable[[], None] | None = None,
    ) -> None:
        """Prepare the packet header and overlays; call async_start to run."""
        session = bytes.fromhex(session_id)
        if len(session) != 16:
            raise ValueError("Invalid stream session ID")
        # Guards everything the render thread reads that the HA loop can mutate:
        # the effect, fps, mask, clock overlay and layout.
        self._lock = threading.Lock()
        self._hass = hass
        self._effect = effect
        self._host, self._port = host, port
        self._size = (effect.width, effect.height)
        check_frame_size(effect.width, effect.height)
        length = effect.width * effect.height * 3
        self._header = LMSP_HEADER.pack(
            protocol.encode().ljust(4, b"\0")[:4],
            version,
            session,
            0,
            0,
            1,
            0,
            0,
            0,
            effect.width,
            effect.height,
            length,
        )
        self.fps = fps
        self._layout = layout
        self._clock = clock
        self._clock_color = clock_color
        self._clock_solid: tuple[tuple[int, int, int], Image.Image] | None = None
        self._clock_key: tuple[int, ...] | None = None
        self._clock_alpha: Image.Image | None = None
        self._mask: Image.Image | None = None
        self.set_mask(mask)
        self._motion: SkyMotion | None = None
        self.set_motion(motion)
        self._fading: FadingPixelsLayer | None = None
        self.set_fading_pixels(fading_pixels)
        self._on_stopped = on_stopped
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None

    @property
    def effect(self) -> SkyEffect:
        """Return the running effect."""
        return self._effect

    @property
    def fps(self) -> int:
        """Return the target send rate."""
        with self._lock:
            return self._fps

    @fps.setter
    def fps(self, value: int) -> None:
        """Change the target send rate; takes effect on the next frame."""
        with self._lock:
            self._fps = value

    def update_effect(self, options: Mapping[str, Any]) -> None:
        """Update the running effect's options without racing the render thread."""
        with self._lock:
            self._effect.update(options)

    @property
    def running(self) -> bool:
        """Return whether frames are currently being sent."""
        return self._thread is not None and self._thread.is_alive()

    def set_mask(self, cells: bytes | None) -> None:
        """Select the mask applied to every frame, or remove it."""
        if cells is None:
            with self._lock:
                self._mask = None
            return
        if len(cells) != self._size[0] * self._size[1]:
            raise ValueError("Mask size does not match the stream canvas")
        image = Image.frombytes("L", self._size, cells.translate(_MASK_TABLE))
        mask = Image.merge("RGB", (image, image, image))
        with self._lock:
            self._mask = mask

    def set_motion(self, motion: SkyMotion | None) -> None:
        """Replace the background motion overlay, or remove it."""
        with self._lock:
            self._motion = motion

    def set_fading_pixels(self, layer: FadingPixelsLayer | None) -> None:
        """Replace the fading-pixels overlay, or remove it."""
        with self._lock:
            self._fading = layer

    @property
    def clock(self) -> bool:
        """Return whether the clock overlay is enabled."""
        return self._clock

    @property
    def size(self) -> tuple[int, int]:
        """Return the frame size in pixels."""
        return self._size

    def set_clock(
        self,
        clock: bool,
        color: tuple[int, int, int] | None = None,
        layout: SkyLayout | None = None,
    ) -> None:
        """Enable or disable the clock overlay and optionally recolor it."""
        with self._lock:
            if layout is not None:
                self._layout = layout
            if clock and self._layout is None:
                raise ValueError("The clock requires the SKY layout")
            self._clock = clock
            if color is not None:
                self._clock_color = color

    def render(self, now: float) -> bytes:
        """Render one complete frame including overlays, in back-to-front order."""
        with self._lock:
            frame = self._effect.render(now)
            if self._mask is not None:
                frame = ImageChops.multiply(frame, self._mask)
            if self._motion is not None:
                frame = self._motion.apply(frame, now)
            if self._fading is not None:
                frame = ImageChops.multiply(frame, self._fading.level(now))
            if self._clock:
                frame = self._apply_clock(frame, dt_util.now())
            return frame.tobytes()

    def _apply_clock(self, frame: Image.Image, now: datetime) -> Image.Image:
        assert self._layout is not None
        width, height = self._size
        intensities, unit = clock_intensities(width, height, self._layout, now)
        key = tuple(intensities)
        if key != self._clock_key or self._clock_alpha is None:
            grid = self._layout.pixel
            cells = Image.frombytes("L", (grid.width, grid.height), bytes(intensities))
            self._clock_alpha = cells.resize(self._size, Image.Resampling.NEAREST)
            self._clock_key = key
        color = self._clock_color
        if color is None:
            scale = self._effect.foreground_scale()
            color = (int(255 * scale),) * 3
        if self._clock_solid is None or self._clock_solid[0] != color:
            self._clock_solid = (color, Image.new("RGB", self._size, color))
        return Image.composite(self._clock_solid[1], frame, self._clock_alpha)

    async def async_start(self) -> None:
        """Resolve the device once, connect a UDP socket and start sending."""
        if self.running:
            return
        try:
            # Fail here, where the caller sees it, instead of in the background.
            self.render(monotonic())
        except Exception as error:
            raise ValueError(f"Cannot render the first frame: {error}") from error
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                self._host, self._port, family=socket.AF_INET, type=socket.SOCK_DGRAM
            )
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError as error:
            raise HomeAssistantError(
                f"Cannot resolve the SKY at {self._host}: {error}"
            ) from error
        try:
            # The socket is blocking: the render thread uses it exclusively, so
            # nothing else can race it, and connect() only fixes the peer anyway.
            sock.connect(infos[0][4])
        except OSError as error:
            sock.close()
            raise HomeAssistantError(
                f"Cannot reach the SKY at {self._host}: {error}"
            ) from error
        self._socket = sock
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(sock,),
            name="lametric_hass_local sky renderer",
            daemon=True,
        )
        self._thread.start()

    async def async_stop(self) -> None:
        """Stop sending frames and release the socket."""
        thread, self._thread = self._thread, None
        if thread is not None:
            self._stop_event.set()
            if thread.is_alive():
                loop = asyncio.get_running_loop()
                # join() blocks, so it must not run directly on the HA loop.
                await loop.run_in_executor(None, thread.join, JOIN_TIMEOUT)
                if thread.is_alive():
                    LOGGER.error(
                        "The SKY renderer thread did not stop within %.1f s",
                        JOIN_TIMEOUT,
                    )
        self._close()

    def _close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def _run(self, sock: socket.socket) -> None:
        """Send frames on a dedicated thread, immune to HA loop stalls."""
        deadline = monotonic()
        window_start, window_frames = monotonic(), 0
        last_sent = monotonic()
        try:
            while True:
                frame = self.render(monotonic())
                sock.send(self._header + frame)
                now = monotonic()

                # Read once: fps can change mid-iteration via the setter, and
                # the gap check, window stats and deadline must agree on it.
                fps = self.fps
                expected_period = 1 / fps
                gap = now - last_sent
                if gap > expected_period * FRAME_GAP_WARNING_FACTOR:
                    LOGGER.warning(
                        "SKY renderer gap of %.2f s before this frame "
                        "(%.1f frame periods at %d FPS)",
                        gap,
                        gap / expected_period,
                        fps,
                    )
                last_sent = now

                window_frames += 1
                elapsed = now - window_start
                if elapsed >= STATS_WINDOW:
                    actual = window_frames / elapsed
                    LOGGER.debug("SKY renderer sends %.1f FPS", actual)
                    if actual < fps * 0.8:
                        LOGGER.warning(
                            "SKY renderer reaches only %.1f of %d FPS; "
                            "Home Assistant or the network cannot keep up",
                            actual,
                            fps,
                        )
                    window_start, window_frames = now, 0
                deadline += 1 / fps
                delay = deadline - monotonic()
                if delay < 0:
                    # Behind schedule: drop frames instead of drifting further.
                    deadline = monotonic()
                    delay = 0
                if self._stop_event.wait(delay):
                    return
        except Exception:
            LOGGER.exception("The SKY renderer stopped unexpectedly")
            self._close()
            if self._on_stopped is not None:
                # Hop back onto the HA loop; this thread must not touch HA state.
                self._hass.loop.call_soon_threadsafe(self._on_stopped)


_MASK_TABLE = bytes(255 if value else 0 for value in range(256))
