"""Render SKY gradient frames with independently fading pixels."""

from __future__ import annotations

import math
import random
from time import monotonic


class SkyGradient:
    """Keep the geometry and fading phases for one streaming session."""

    def __init__(self, width: int, height: int) -> None:
        """Initialize the independent pixel phases."""
        if width <= 0 or height <= 0 or width * height * 3 > 65535:
            raise ValueError("Invalid stream canvas dimensions")
        self.width = width
        self.height = height
        self.started = monotonic()
        self.offsets = [random.random() for _ in range(width * height)]
        self._angle: float | None = None
        self._positions: list[float] = []

    def render(
        self, colors: list[tuple[int, int, int]], angle: float, now: float
    ) -> bytes:
        """Render a Catmull-Rom gradient and the C# fading-pixels preset."""
        if len(colors) < 2:
            raise ValueError("A gradient requires at least two colors")
        if not math.isfinite(angle):
            raise ValueError("Gradient angle must be finite")
        if angle != self._angle:
            radians = math.radians(angle)
            dx, dy = math.cos(radians), math.sin(radians)
            cx, cy = (self.width - 1) / 2, (self.height - 1) / 2
            radius = abs(dx) * cx + abs(dy) * cy
            self._positions = [
                ((dx * (x - cx) + dy * (y - cy)) / radius + 1) / 2 if radius > 0 else 0
                for y in range(self.height)
                for x in range(self.width)
            ]
            self._angle = angle

        output = bytearray(self.width * self.height * 3)
        travel = max(0.0, now - self.started) * 30 * 0.005 / 2
        for pixel, position in enumerate(self._positions):
            scaled = max(0.0, min(1.0, position)) * (len(colors) - 1)
            lower = int(scaled)
            upper = min(lower + 1, len(colors) - 1)
            share = scaled - lower
            phase = (self.offsets[pixel] + travel) % 1
            level = 0.05 + 0.95 * (1 - abs(2 * phase - 1))
            for channel in range(3):
                start = colors[lower][channel]
                end = colors[upper][channel]
                if len(colors) < 3 or share <= 0:
                    value = start + (end - start) * share
                else:
                    before = (
                        colors[lower - 1][channel] if lower > 0 else 2 * start - end
                    )
                    after = (
                        colors[upper + 1][channel]
                        if upper < len(colors) - 1
                        else 2 * end - start
                    )
                    square = share * share
                    value = 0.5 * (
                        2 * start
                        + (end - before) * share
                        + (2 * before - 5 * start + 4 * end - after) * square
                        + (-before + 3 * start - 3 * end + after) * square * share
                    )
                output[pixel * 3 + channel] = int(
                    max(0, min(255, math.floor(value + 0.5))) * level
                )
        return bytes(output)
