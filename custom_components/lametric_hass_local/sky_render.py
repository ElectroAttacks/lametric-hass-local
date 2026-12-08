"""Background renderer that streams effect frames to a SKY at a steady rate."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from datetime import datetime
from time import monotonic
from typing import Any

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
# How long async_stop waits for the render thread to notice it was asked to stop.
JOIN_TIMEOUT = 2.0


def check_frame_size(width: int, height: int) -> None:
    """Reject canvases whose frame does not fit one UDP packet."""
    if width * height * 3 + LMSP_HEADER.size > MAX_UDP_PAYLOAD:
        raise ValueError("Frame exceeds the UDP size limit")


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
        """Render one complete frame including mask and clock."""
        with self._lock:
            frame = self._effect.render(now)
            if self._mask is not None:
                frame = ImageChops.multiply(frame, self._mask)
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
        try:
            while True:
                frame = self.render(monotonic())
                sock.send(self._header + frame)
                window_frames += 1
                elapsed = monotonic() - window_start
                if elapsed >= STATS_WINDOW:
                    actual = window_frames / elapsed
                    LOGGER.debug("SKY renderer sends %.1f FPS", actual)
                    if actual < self.fps * 0.8:
                        LOGGER.warning(
                            "SKY renderer reaches only %.1f of %d FPS; "
                            "Home Assistant or the network cannot keep up",
                            actual,
                            self.fps,
                        )
                    window_start, window_frames = monotonic(), 0
                deadline += 1 / self.fps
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
