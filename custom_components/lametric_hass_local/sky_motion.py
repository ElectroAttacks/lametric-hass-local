"""Background motion effects for the SKY renderer, combinable with any effect."""

from __future__ import annotations

import math
from collections.abc import Mapping
from time import monotonic
from typing import Any

from PIL import Image, ImageChops

from .sky_render import LUT_SIZE, SkyMotion, axis_positions

# Matches the SKY's own "waves" background effect.
WAVE_COUNT = 2.0
WAVE_SECONDS = 4.0
WAVE_FLOOR = 0.65


class WavesMotion(SkyMotion):
    """Soft bands of brightness that travel across the frame along an angle."""

    OPTIONS = frozenset({"gradient_angle", "wave_count", "wave_seconds", "wave_floor"})

    def configure(self, options: Mapping[str, Any], *, initial: bool) -> None:
        """Store the wave parameters; the angle follows the gradient convention."""
        if initial:
            self.started = monotonic()
            self._angle = 0.0
            self._positions = axis_positions(self.width, self.height, self._angle)
            self.wave_count = WAVE_COUNT
            self.wave_seconds = WAVE_SECONDS
            self.wave_floor = WAVE_FLOOR
        if "gradient_angle" in options:
            angle = float(options["gradient_angle"])
            if not math.isfinite(angle):
                raise ValueError("gradient_angle must be finite")
            if angle != self._angle:
                self._angle = angle
                self._positions = axis_positions(self.width, self.height, angle)
        if "wave_count" in options:
            value = float(options["wave_count"])
            if not math.isfinite(value) or value <= 0:
                raise ValueError("wave_count must be a positive number")
            self.wave_count = value
        if "wave_seconds" in options:
            value = float(options["wave_seconds"])
            if not math.isfinite(value) or value <= 0:
                raise ValueError("wave_seconds must be a positive number")
            self.wave_seconds = value
        if "wave_floor" in options:
            value = float(options["wave_floor"])
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("wave_floor must be between 0 and 1")
            self.wave_floor = value

    def apply(self, frame: Image.Image, now: float) -> Image.Image:
        """Darken the frame with a travelling sine band along the configured angle."""
        phase = now - self.started
        table = bytes(
            round(
                255
                * (
                    self.wave_floor
                    + (1 - self.wave_floor)
                    * (
                        0.5
                        + 0.5
                        * math.sin(
                            2
                            * math.pi
                            * (
                                (index / (LUT_SIZE - 1)) * self.wave_count
                                - phase / self.wave_seconds
                            )
                        )
                    )
                )
            )
            for index in range(LUT_SIZE)
        )
        size = (self.width, self.height)
        band = Image.frombytes("L", size, self._positions.translate(table))
        band = Image.merge("RGB", (band, band, band))
        return ImageChops.multiply(frame, band)
