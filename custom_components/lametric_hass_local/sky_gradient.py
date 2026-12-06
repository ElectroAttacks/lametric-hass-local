"""Gradient effect with independently fading pixels for the SKY renderer."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from time import monotonic
from typing import Any

from PIL import Image, ImageChops

from .sky_dynamics import Dynamics, scene_colors
from .sky_render import SkyEffect

LUT_SIZE = 256
FADE_BASE = 0.05
FADE_SPEED = 0.005 * 30 / 2  # phase cycles per second, as in the device preset
SETTLE_THRESHOLD = 0.01
DEFAULT_TRANSITION = 0.4
# Dimmed lights are shown brighter because the device's pixels look darker.
LIFT_EXPONENT = 0.5
LIFT_FLOOR = 0.45
# The clock follows the brightness of the lights, a little brighter, never below this.
FOREGROUND_GAIN = 1.45
FOREGROUND_FLOOR = 0.45

_FADE_LEVELS = bytes(
    round(255 * (FADE_BASE + (1 - FADE_BASE) * (1 - abs(2 * step / 256 - 1))))
    for step in range(256)
)

Color = tuple[float, float, float]


def _mix_lists(
    start: Sequence[Color], end: Sequence[Color], progress: float
) -> list[Color]:
    return [
        (
            math.floor(a + (b - a) * progress + 0.5),
            math.floor(c + (d - c) * progress + 0.5),
            math.floor(e + (f - e) * progress + 0.5),
        )
        for (a, c, e), (b, d, f) in zip(start, end, strict=True)
    ]


def _lift(colors: Sequence[Color]) -> list[Color]:
    """Raise dimmed colors while keeping their hue; black stays black."""
    lifted: list[Color] = []
    for color in colors:
        strongest = max(color)
        if strongest <= 0:
            lifted.append(color)
            continue
        level = strongest / 255
        gain = max(level**LIFT_EXPONENT, LIFT_FLOOR) / level
        lifted.append(
            (
                min(255.0, math.floor(color[0] * gain + 0.5)),
                min(255.0, math.floor(color[1] * gain + 0.5)),
                min(255.0, math.floor(color[2] * gain + 0.5)),
            )
        )
    return lifted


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

    OPTIONS = frozenset(
        {"colors", "gradient_angle", "transition", "lift_brightness", "dynamics"}
    )

    def configure(self, options: Mapping[str, Any], *, initial: bool) -> None:
        """Store options; new colors are approached smoothly, not applied at once."""
        if initial:
            if "colors" not in options:
                raise ValueError("The gradient effect requires colors")
            self.transition = DEFAULT_TRANSITION
            self.lift = False
            self.started = monotonic()
            self._angle: float | None = None
            self._indices = b""
            self._tables: tuple[bytes, bytes, bytes] | None = None
            self._shown: list[Color] = []
            self._from: list[Color] = []
            self._base: list[Color] = []
            self._dynamics: Dynamics | None = None
            self._dynamics_began = self.started
            self._began = self.started
            self._scale = 1.0
            self._offsets = random.randbytes(self.width * self.height)
        if "transition" in options:
            transition = float(options["transition"])
            if not math.isfinite(transition) or transition < 0:
                raise ValueError("Transition must be a non-negative number")
            self.transition = transition
        if "lift_brightness" in options:
            self.lift = bool(options["lift_brightness"])
            self._tables = None
        restart = False
        if "dynamics" in options:
            scene = options["dynamics"]
            self._dynamics = (
                None
                if scene is None
                else Dynamics(
                    tuple(
                        (float(r), float(g), float(b)) for r, g, b in scene["palette"]
                    ),
                    float(scene["speed"]),
                )
            )
            restart = True
        if "colors" in options:
            colors = [(float(r), float(g), float(b)) for r, g, b in options["colors"]]
            if len(colors) < 2:
                raise ValueError("A gradient requires at least two colors")
            if colors != self._base:
                self._base = colors
                restart = True
        if restart:
            now = monotonic()
            self._dynamics_began = now
            target = self._target(now)
            if len(target) == len(self._shown) and self.transition > 0:
                # Blend linearly from what is shown now, restarting at each change.
                self._from = list(self._shown)
                self._began = now
            else:
                self._shown = list(target)
                self._from = list(target)
                self._tables = None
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

    def _target(self, now: float) -> list[Color]:
        """Return the colors the blend is heading to at this moment."""
        if self._dynamics is None:
            return self._base
        return scene_colors(self._dynamics, self._base, now - self._dynamics_began)

    def _blend(self, now: float) -> None:
        """Move the shown colors along the linear transition to the target."""
        target = self._target(now)
        progress = (
            1.0
            if self.transition <= 0
            else max(0.0, min(1.0, (now - self._began) / self.transition))
        )
        shown = (
            list(target) if progress >= 1 else _mix_lists(self._from, target, progress)
        )
        if shown != self._shown:
            self._shown = shown
            self._tables = None

    def foreground_scale(self) -> float:
        """Return how bright foreground content such as the clock should be."""
        return self._scale

    def _build_tables(self) -> tuple[bytes, bytes, bytes]:
        colors = _lift(self._shown) if self.lift else self._shown
        self._scale = max(
            FOREGROUND_FLOOR,
            min(
                1.0,
                sum(max(color) for color in colors)
                / len(colors)
                / 255
                * FOREGROUND_GAIN,
            ),
        )
        samples = [_spline(colors, index / (LUT_SIZE - 1)) for index in range(LUT_SIZE)]

        def table(channel: int) -> bytes:
            return bytes(
                max(0, min(255, math.floor(sample[channel] + 0.5)))
                for sample in samples
            )

        return table(0), table(1), table(2)

    def render(self, now: float) -> Image.Image:
        """Render the gradient multiplied by the per-pixel fading level."""
        self._blend(now)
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
