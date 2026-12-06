"""Play a dynamic color scene: every color walks through a palette over time."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

Color = tuple[float, float, float]

# Fitted to a real light: a scene with speed 0.62 needs about 14 seconds from one
# palette color to the next.
STEP_SECONDS_AT_FULL_SPEED = 8.8
MINIMUM_SPEED = 0.05


@dataclass(frozen=True, slots=True)
class Dynamics:
    """A palette and the speed at which the colors walk through it."""

    palette: tuple[Color, ...]
    speed: float

    def __post_init__(self) -> None:
        """Reject palettes that cannot be walked."""
        if len(self.palette) < 2:
            raise ValueError("The palette needs at least two colors")
        if not math.isfinite(self.speed) or self.speed <= 0:
            raise ValueError("The speed must be greater than 0")


def _mix(start: Color, end: Color, factor: float) -> Color:
    return (
        math.floor(start[0] + (end[0] - start[0]) * factor + 0.5),
        math.floor(start[1] + (end[1] - start[1]) * factor + 0.5),
        math.floor(start[2] + (end[2] - start[2]) * factor + 0.5),
    )


def _inverse_ease(share: float) -> float:
    """Map a mixed color back to the progress of the eased step that created it."""
    return 0.5 - math.sin(math.asin(1 - 2 * share) / 3)


def _find_position(palette: Sequence[Color], color: Color) -> float:
    """Find where a color lies on the palette; every whole number is an entry."""
    position = 0.0
    smallest = math.inf
    for index in range(len(palette) - 1):
        start, end = palette[index], palette[index + 1]
        step = (end[0] - start[0], end[1] - start[1], end[2] - start[2])
        length = step[0] ** 2 + step[1] ** 2 + step[2] ** 2
        share = (
            0.0
            if length == 0
            else max(
                0.0,
                min(
                    1.0,
                    (
                        (color[0] - start[0]) * step[0]
                        + (color[1] - start[1]) * step[1]
                        + (color[2] - start[2]) * step[2]
                    )
                    / length,
                ),
            )
        )
        distance = sum(
            (start[channel] + step[channel] * share - color[channel]) ** 2
            for channel in range(3)
        )
        if distance < smallest:
            smallest = distance
            position = index + _inverse_ease(share)
    return position


def _color_at(palette: Sequence[Color], position: float) -> Color:
    """Blend the palette at a position, walking up to its end and back again."""
    last = len(palette) - 1
    cycle = last * 2
    wrapped = position - math.floor(position / cycle) * cycle
    folded = cycle - wrapped if wrapped > last else wrapped
    lower = min(math.floor(folded), last - 1)
    fraction = folded - lower
    eased = fraction * fraction * (3 - 2 * fraction)
    return _mix(palette[lower], palette[lower + 1], eased)


def scene_colors(
    dynamics: Dynamics, start: Sequence[Color], elapsed: float
) -> list[Color]:
    """Return the colors the scene has reached after the given seconds.

    Each start color is taken as the palette position its light began at; black
    stays black because a light that is switched off does not play the scene.
    """
    speed = max(dynamics.speed, MINIMUM_SPEED)
    progress = max(elapsed, 0.0) / (STEP_SECONDS_AT_FULL_SPEED / speed)
    return [
        (0.0, 0.0, 0.0)
        if color == (0.0, 0.0, 0.0)
        else _color_at(
            dynamics.palette, _find_position(dynamics.palette, color) + progress
        )
        for color in start
    ]
