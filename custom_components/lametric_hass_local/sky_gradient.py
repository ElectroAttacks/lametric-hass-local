"""Gradient effect with independently fading pixels for the SKY renderer."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from time import monotonic
from typing import Any

from PIL import Image, ImageChops

from .sky_render import SkyEffect

LUT_SIZE = 256
FADE_BASE = 0.05
FADE_SPEED = 0.005 * 30 / 2  # phase cycles per second, as in the device preset
SETTLE_THRESHOLD = 0.01
DEFAULT_TRANSITION = 0.4

_FADE_LEVELS = bytes(
    round(255 * (FADE_BASE + (1 - FADE_BASE) * (1 - abs(2 * step / 256 - 1))))
    for step in range(256)
)

Color = tuple[float, float, float]


def _spline(colors: Sequence[Color], position: float) -> Color:
    """Sample uniformly spaced stops with a Catmull-Rom spline."""
    last = len(colors) - 1
    scaled = max(0.0, min(1.0, position)) * last
    lower = min(int(scaled), last)
    upper = min(lower + 1, last)
    share = scaled - lower
    values: list[float] = []
    for channel in range(3):
        start, end = colors[lower][channel], colors[upper][channel]
        if len(colors) < 3 or share <= 0:
            values.append(start + (end - start) * share)
            continue
        before = colors[lower - 1][channel] if lower > 0 else 2 * start - end
        after = colors[upper + 1][channel] if upper < last else 2 * end - start
        square = share * share
        values.append(
            0.5
            * (
                2 * start
                + (end - before) * share
                + (2 * before - 5 * start + 4 * end - after) * square
                + (-before + 3 * start - 3 * end + after) * square * share
            )
        )
    return values[0], values[1], values[2]


class GradientEffect(SkyEffect):
    """Render a smooth gradient whose pixels fade independently."""

    OPTIONS = frozenset({"colors", "gradient_angle", "transition"})

    def configure(self, options: Mapping[str, Any], *, initial: bool) -> None:
        """Store options; new colors are approached smoothly, not applied at once."""
        if initial:
            if "colors" not in options:
                raise ValueError("The gradient effect requires colors")
            self.transition = DEFAULT_TRANSITION
            self.started = self._last = monotonic()
            self._angle: float | None = None
            self._indices = b""
            self._tables: tuple[bytes, bytes, bytes] | None = None
            self._current: list[Color] = []
            self._target: list[Color] = []
            self._offsets = random.randbytes(self.width * self.height)
        if "transition" in options:
            transition = float(options["transition"])
            if not math.isfinite(transition) or transition < 0:
                raise ValueError("Transition must be a non-negative number")
            self.transition = transition
        if "colors" in options:
            colors = [(float(r), float(g), float(b)) for r, g, b in options["colors"]]
            if len(colors) < 2:
                raise ValueError("A gradient requires at least two colors")
            if len(colors) != len(self._current):
                self._current = list(colors)
                self._tables = None
            self._target = colors
        if "gradient_angle" in options or initial:
            angle = float(options.get("gradient_angle", 0.0))
            if not math.isfinite(angle):
                raise ValueError("Gradient angle must be finite")
            if angle != self._angle:
                self._angle = angle
                self._indices = self._build_indices(angle)

    def _build_indices(self, angle: float) -> bytes:
        radians = math.radians(angle)
        dx, dy = math.cos(radians), math.sin(radians)
        cx, cy = (self.width - 1) / 2, (self.height - 1) / 2
        radius = abs(dx) * cx + abs(dy) * cy
        indices = bytearray()
        for y in range(self.height):
            for x in range(self.width):
                position = (
                    ((dx * (x - cx) + dy * (y - cy)) / radius + 1) / 2
                    if radius > 0
                    else 0.0
                )
                indices.append(round(max(0.0, min(1.0, position)) * (LUT_SIZE - 1)))
        return bytes(indices)

    def _approach(self, now: float) -> None:
        """Move the displayed colors toward the target, independent of frame rate."""
        elapsed, self._last = max(0.0, now - self._last), now
        if self._current == self._target:
            return
        share = (
            1.0
            if self.transition <= 0
            else 1 - math.exp(-3 * elapsed / self.transition)
        )
        moved: list[Color] = []
        settled = True
        for current, target in zip(self._current, self._target, strict=True):
            color = (
                current[0] + (target[0] - current[0]) * share,
                current[1] + (target[1] - current[1]) * share,
                current[2] + (target[2] - current[2]) * share,
            )
            if max(abs(color[i] - target[i]) for i in range(3)) < SETTLE_THRESHOLD:
                color = target
            else:
                settled = False
            moved.append(color)
        self._current = list(self._target) if settled else moved
        self._tables = None

    def _build_tables(self) -> tuple[bytes, bytes, bytes]:
        samples = [
            _spline(self._current, index / (LUT_SIZE - 1)) for index in range(LUT_SIZE)
        ]

        def table(channel: int) -> bytes:
            return bytes(
                max(0, min(255, math.floor(sample[channel] + 0.5)))
                for sample in samples
            )

        return table(0), table(1), table(2)

    def render(self, now: float) -> Image.Image:
        """Render the gradient multiplied by the per-pixel fading level."""
        self._approach(now)
        if self._tables is None:
            self._tables = self._build_tables()
        size = (self.width, self.height)
        shift = int(max(0.0, now - self.started) * FADE_SPEED * 256) % 256
        levels = _FADE_LEVELS[shift:] + _FADE_LEVELS[:shift]
        fade = Image.frombytes("L", size, self._offsets.translate(levels))
        planes = [
            ImageChops.multiply(
                Image.frombytes("L", size, self._indices.translate(table)), fade
            )
            for table in self._tables
        ]
        return Image.merge("RGB", planes)
