"""Validated SKY layout and clock rendering for LMSP frames."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Point:
    """A point on a device layout grid."""

    x: int
    y: int


@dataclass(frozen=True)
class Rectangle:
    """A rectangular area on a device layout grid."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Panel:
    """The reported geometry of one physical SKY panel."""

    uuid: str
    type: str
    angle: int
    vertexes: tuple[Point, ...]


@dataclass(frozen=True)
class Grid:
    """A layout grid and the panels within it."""

    width: int
    height: int
    panels: tuple[Panel, ...]


@dataclass(frozen=True)
class SkyLayout:
    """Pixel and triangle geometry, with the pixel-grid content area."""

    pixel: Grid
    triangle: Grid
    frame: Rectangle | None

    def as_dict(self) -> dict[str, Any]:
        """Return JSON-serializable geometry for consumers."""
        return asdict(self)


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Invalid layout {name}")
    return value


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid layout {name}")
    return value


def _grid(value: object, name: str) -> Grid:
    data = _object(value, name)
    size = _object(data.get("size"), f"{name} size")
    width = _integer(size.get("width"), f"{name} width", minimum=1)
    height = _integer(size.get("height"), f"{name} height", minimum=1)
    panels = _object(data.get("panels"), f"{name} panels")
    if not panels:
        raise ValueError(f"Layout {name} has no panels")

    result: list[Panel] = []
    for key, raw in panels.items():
        panel = _object(raw, f"{name} panel")
        uuid = panel.get("uuid")
        panel_type = panel.get("type")
        angle = _integer(panel.get("angle"), "panel angle")
        vertexes = panel.get("vertexes")
        if (
            not isinstance(key, str)
            or not isinstance(uuid, str)
            or not uuid
            or uuid != key
            or not isinstance(panel_type, str)
            or not panel_type
            or angle >= 360
            or not isinstance(vertexes, list)
            or len(vertexes) != 3
        ):
            raise ValueError(f"Invalid layout {name} panel")
        points: list[Point] = []
        for raw_point in vertexes:
            point = _object(raw_point, "panel vertex")
            x = _integer(point.get("x"), "vertex x")
            y = _integer(point.get("y"), "vertex y")
            if x > width or y > height:
                raise ValueError(f"Layout {name} vertex is outside the grid")
            points.append(Point(x, y))
        if len(set(points)) != 3:
            raise ValueError(f"Layout {name} panel has repeated vertices")
        result.append(Panel(uuid, panel_type, angle, tuple(points)))
    return Grid(width, height, tuple(result))


def parse_layout(data: dict[str, Any]) -> SkyLayout:
    """Parse both grids and the optional pixel content rectangle."""
    structure = _object(data.get("structure"), "structure")
    pixel = _grid(structure.get("pixelated"), "pixelated")
    triangle = _grid(structure.get("triangulated"), "triangulated")
    if {p.uuid for p in pixel.panels} != {p.uuid for p in triangle.panels}:
        raise ValueError("Layout grids describe different panels")

    frame: Rectangle | None = None
    areas = _object(data.get("areas", {}), "areas")
    frame_data = _object(areas.get("frame", {}), "frame")
    rectangles = frame_data.get("pixelated", [])
    if not isinstance(rectangles, list):
        raise ValueError("Invalid layout frame")
    if rectangles:
        rect = _object(rectangles[0], "frame rectangle")
        frame = Rectangle(
            _integer(rect.get("x"), "frame x"),
            _integer(rect.get("y"), "frame y"),
            _integer(rect.get("width"), "frame width", minimum=1),
            _integer(rect.get("height"), "frame height", minimum=1),
        )
        if frame.x + frame.width > pixel.width or frame.y + frame.height > pixel.height:
            raise ValueError("Layout frame is outside the pixel grid")
    return SkyLayout(pixel, triangle, frame)


_DIGITS = (
    (7, 5, 5, 5, 7),
    (2, 6, 2, 2, 7),
    (7, 1, 7, 4, 7),
    (7, 1, 7, 1, 7),
    (5, 5, 7, 1, 1),
    (7, 4, 7, 1, 7),
    (7, 4, 7, 5, 7),
    (7, 1, 1, 1, 1),
    (7, 5, 7, 5, 7),
    (7, 5, 7, 1, 7),
)


def clock_intensities(
    width: int,
    height: int,
    layout: SkyLayout,
    now: datetime,
) -> tuple[list[int], int]:
    """Return the clock's alpha per pixel-layout cell and the cell size in pixels."""
    grid = layout.pixel
    if width % grid.width or height % grid.height:
        raise ValueError("Canvas does not align with the pixel layout")
    unit = width // grid.width
    if unit < 1 or height // grid.height != unit:
        raise ValueError("Canvas does not align with the pixel layout")

    frame = layout.frame
    if frame is None:
        points = [point for panel in grid.panels for point in panel.vertexes]
        left, top = min(p.x for p in points), min(p.y for p in points)
        frame = Rectangle(
            left,
            top,
            max(p.x for p in points) - left,
            max(p.y for p in points) - top,
        )

    largest = min(frame.width // 7, frame.height // 5)
    separate = min(frame.width // 7, frame.height // 10)
    scale = separate if separate >= 1 and separate * 3 >= largest * 2 else largest
    if scale < 1:
        raise ValueError("Layout content area is too small for a clock")

    part_width, part_height = 7 * scale, 5 * scale
    hours_xy = (frame.x, frame.y)
    minutes_xy = (
        frame.x + frame.width - part_width,
        frame.y + frame.height - part_height,
    )
    overlap = max(hours_xy[0], minutes_xy[0]) < min(
        hours_xy[0] + part_width, minutes_xy[0] + part_width
    ) and max(hours_xy[1], minutes_xy[1]) < min(
        hours_xy[1] + part_height, minutes_xy[1] + part_height
    )
    phase = int(now.timestamp() * 1000) % 4000
    progress = min(1.0, (phase % 2000) / 400)
    weight = progress * progress * (3 - 2 * progress)
    if phase >= 2000:
        weight = 1 - weight
    hours_intensity = round(90 + 165 * weight) if overlap else 255
    minutes_intensity = round(90 + 165 * (1 - weight)) if overlap else 255
    intensities = [0] * (grid.width * grid.height)
    for value, (left, top), intensity in (
        (now.hour, hours_xy, hours_intensity),
        (now.minute, minutes_xy, minutes_intensity),
    ):
        for digit_index, digit in enumerate(divmod(value, 10)):
            for row, bits in enumerate(_DIGITS[digit]):
                for column in range(3):
                    if not bits & (1 << (2 - column)):
                        continue
                    x0 = left + (digit_index * 4 + column) * scale
                    y0 = top + row * scale
                    for y in range(y0, y0 + scale):
                        for x in range(x0, x0 + scale):
                            index = y * grid.width + x
                            intensities[index] = max(intensities[index], intensity)
    return intensities, unit


def render_clock(
    rgb: bytes,
    width: int,
    height: int,
    layout: SkyLayout,
    now: datetime,
    color: tuple[int, int, int],
) -> bytes:
    """Draw a LaMetric-style clock over one complete canvas frame."""
    if len(rgb) != width * height * 3:
        raise ValueError("Frame size does not match the stream canvas")
    intensities, unit = clock_intensities(width, height, layout, now)
    grid = layout.pixel

    output = bytearray(rgb)
    for y in range(height):
        for x in range(width):
            alpha = intensities[(y // unit) * grid.width + x // unit]
            if alpha:
                offset = (y * width + x) * 3
                for channel in range(3):
                    output[offset + channel] = round(
                        (
                            output[offset + channel] * (255 - alpha)
                            + color[channel] * alpha
                        )
                        / 255
                    )
    return bytes(output)
