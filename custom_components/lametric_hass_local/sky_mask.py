"""Rasterize SKY panel masks into triangle-mode canvas cells."""

from __future__ import annotations

import io
import math
import re
from collections.abc import Iterator
from xml.etree import ElementTree

import resvg_py
from PIL import Image, ImageChops, ImageDraw

from .sky_layout import Grid, Panel, Point, SkyLayout

_SVG_TAGS = {"svg", "g", "mask", "rect", "path"}
_SVG_ATTRIBUTES = {
    "width",
    "height",
    "x",
    "y",
    "viewBox",
    "fill",
    "fill-rule",
    "clip-rule",
    "d",
    "style",
    "id",
    "mask",
    "maskUnits",
}
_LOCAL_URL = re.compile(r"url\(#[A-Za-z0-9_-]+\)")


def _mask_areas(svg: bytes) -> tuple[Image.Image, Image.Image]:
    """Render the local SVG into lit and all-facet opacity images."""
    try:
        text = svg.decode("utf-8")
        if "<!doctype" in text.lower() or "<!entity" in text.lower():
            raise ValueError("SVG document declarations are not supported")
        root = ElementTree.fromstring(text)
    except (UnicodeDecodeError, ElementTree.ParseError) as error:
        raise ValueError("Invalid SVG mask") from error
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] not in _SVG_TAGS:
            raise ValueError("Unsupported SVG mask element")
        for name, attribute in element.attrib.items():
            if name not in _SVG_ATTRIBUTES:
                raise ValueError("Unsupported SVG mask attribute")
            if "url(" in attribute.lower() and not _LOCAL_URL.fullmatch(attribute):
                raise ValueError("SVG mask contains an external reference")
            if name == "style" and attribute.strip() != "mix-blend-mode:multiply":
                raise ValueError("Unsupported SVG mask style")

    try:
        width = float(root.attrib["width"])
        height = float(root.attrib["height"])
    except (KeyError, ValueError) as error:
        raise ValueError("SVG mask has invalid dimensions") from error
    if (
        not math.isfinite(width)
        or not math.isfinite(height)
        or width <= 0
        or height <= 0
    ):
        raise ValueError("SVG mask has invalid dimensions")
    ratio = width / height
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("SVG mask has invalid dimensions")
    image_width = 256 if ratio >= 1 else max(1, round(256 * ratio))
    image_height = max(1, round(256 / ratio)) if ratio >= 1 else 256
    png = resvg_py.svg_to_bytes(
        svg_string=text,
        width=image_width,
        height=image_height,
        background="#000000",
        skip_system_fonts=True,
    )
    with Image.open(io.BytesIO(png)) as image:
        rgb = image.convert("RGB")
        image_width, image_height = rgb.size
        pixels = rgb.tobytes()
        brightness = [
            (0.299 * r + 0.587 * g + 0.114 * b) / 255
            for r, g, b in zip(pixels[::3], pixels[1::3], pixels[2::3], strict=True)
        ]

    highest: float | None = None
    for y in range(1, image_height - 1):
        for x in range(1, image_width - 1):
            i = y * image_width + x
            value = brightness[i]
            if value < 0.05 or any(
                abs(value - brightness[j]) > 0.02
                for j in (i - 1, i + 1, i - image_width, i + image_width)
            ):
                continue
            highest = max(highest or 0, value)
    threshold = highest - 0.125 if highest is not None else 0.875

    def area(limit: float) -> Image.Image:
        opacity = bytes(
            round(max(0.0, min(1.0, (v - (limit - 0.03)) / 0.06)) * 255)
            for v in brightness
        )
        return Image.frombytes("L", (image_width, image_height), opacity)

    return area(threshold), area(threshold - 0.25)


def _right_angle(
    vertices: tuple[Point, ...], sx: float = 1, sy: float = 1
) -> tuple[Point, Point, Point]:
    """Find the right-angle corner while preserving the original winding."""

    def cosine(index: int) -> float:
        a = vertices[index]
        b = vertices[(index + 1) % 3]
        c = vertices[(index + 2) % 3]
        bx, by = (b.x - a.x) * sx, (b.y - a.y) * sy
        cx, cy = (c.x - a.x) * sx, (c.y - a.y) * sy
        lengths = math.hypot(bx, by) * math.hypot(cx, cy)
        if not lengths:
            raise ValueError("Panel geometry is degenerate")
        return abs(bx * cx + by * cy) / lengths

    i = min(range(3), key=cosine)
    apex, first, second = vertices[i], vertices[(i + 1) % 3], vertices[(i + 2) % 3]
    if cosine(i) > 0.2:
        raise ValueError("Panel is not a right-angled triangle")
    return apex, first, second


def _triangle_centers(vertices: tuple[Point, ...]) -> Iterator[tuple[float, float]]:
    """Yield the 64 measured facet centers of a panel."""
    apex, first, second = _right_angle(vertices)
    length = math.hypot(second.x - first.x, second.y - first.y)
    mid_x, mid_y = (first.x + second.x) / 2, (first.y + second.y) / 2
    along_x, along_y = (second.x - first.x) / length, (second.y - first.y) / length
    across_x, across_y = (
        (apex.x - mid_x) / (length / 2),
        (apex.y - mid_y) / (length / 2),
    )
    side, third = length / 8, length / 24
    for row in range(4):
        across = (row + 0.5) * side
        for column in range(-(4 - row), 4 - row):
            along = (column + 0.5) * side
            offsets = [(along, across - third)]
            if column not in (-(4 - row), 3 - row):
                offsets.append((along, across + third))
            if column != -(4 - row):
                offsets.append((along - third, across))
            if column != 3 - row:
                offsets.append((along + third, across))
            for x, y in offsets:
                yield (
                    mid_x + along_x * x + across_x * y,
                    mid_y + along_y * x + across_y * y,
                )


def _transform(
    panel: Panel, sx: float, sy: float, image_width: int, image_height: int
) -> tuple[float, ...]:
    """Map canvas raster positions back into the upright mask image."""
    apex, first, second = _right_angle(panel.vertexes, sx, sy)
    ax, ay = apex.x * sx, apex.y * sy
    fx, fy = (first.x - apex.x) * sx, (first.y - apex.y) * sy
    gx, gy = (second.x - apex.x) * sx, (second.y - apex.y) * sy
    # The source apex/left/right triangle has negative winding.
    if fx * gy - fy * gx > 0:
        fx, fy, gx, gy = gx, gy, fx, fy
    det = fx * gy - fy * gx
    if abs(det) < 1e-9:
        raise ValueError("Panel geometry is degenerate")
    source_apex = (0.5 * image_width, image_height / 46)
    source_left = (image_width / 91, image_height * 45 / 46)
    source_right = (image_width * 90 / 91, image_height * 45 / 46)
    lx, ly = source_left[0] - source_apex[0], source_left[1] - source_apex[1]
    rx, ry = source_right[0] - source_apex[0], source_right[1] - source_apex[1]
    a = (lx * gy - rx * fy) / det
    b = (rx * fx - lx * gx) / det
    d = (ly * gy - ry * fy) / det
    e = (ry * fx - ly * gx) / det
    return (
        a,
        b,
        source_apex[0] - a * ax - b * ay,
        d,
        e,
        source_apex[1] - d * ax - e * ay,
    )


def _cell(value: float, size: int) -> int:
    """Assign border centers to the cell on the left or above."""
    return max(0, min(size - 1, math.ceil(value - 1e-6) - 1))


def rasterize_mask(svg: bytes, grid: Grid, width: int, height: int) -> bytes:
    """Return one byte per canvas cell: zero for masked facets, 255 otherwise."""
    if width <= 0 or height <= 0 or width * height * 3 > 65535:
        raise ValueError("Invalid stream canvas dimensions")
    lit, facets = _mask_areas(svg)
    max_x = max(point.x for panel in grid.panels for point in panel.vertexes)
    max_y = max(point.y for panel in grid.panels for point in panel.vertexes)
    if max_x <= 0 or max_y <= 0:
        raise ValueError("Invalid panel geometry")
    sampling = max(1, min(8, 1024 // max(width, height)))
    size = (width * sampling, height * sampling)
    sx, sy = size[0] / max_x, size[1] / max_y
    lit_canvas = Image.new("L", size)
    facet_canvas = Image.new("L", size)
    coverage = Image.new("L", size)
    for panel in grid.panels:
        affine = _transform(panel, sx, sy, lit.width, lit.height)
        polygon = Image.new("L", size)
        ImageDraw.Draw(polygon).polygon(
            [(point.x * sx, point.y * sy) for point in panel.vertexes], fill=255
        )
        lit_canvas.paste(
            lit.transform(
                size, Image.Transform.AFFINE, affine, Image.Resampling.BILINEAR
            ),
            (0, 0),
            polygon,
        )
        facet_canvas.paste(
            facets.transform(
                size, Image.Transform.AFFINE, affine, Image.Resampling.BILINEAR
            ),
            (0, 0),
            polygon,
        )
        coverage.paste(255, (0, 0), polygon)

    sums = [[0, 0, 0] for _ in range(width * height)]
    lit_values = lit_canvas.tobytes()
    facet_values = facet_canvas.tobytes()
    covered_values = coverage.tobytes()
    for panel in grid.panels:
        for x, y in _triangle_centers(panel.vertexes):
            x, y = x * width / max_x, y * height / max_y
            column = _cell(x, width)
            row = _cell(y, height)
            center_x, center_y = round(x * sampling), round(y * sampling)
            half = max(1, sampling // 8)
            for yy in range(max(0, center_y - half), min(size[1], center_y + half)):
                for xx in range(max(0, center_x - half), min(size[0], center_x + half)):
                    sample = sums[row * width + column]
                    offset = yy * size[0] + xx
                    sample[0] += covered_values[offset]
                    sample[1] += lit_values[offset]
                    sample[2] += facet_values[offset]
    return bytes(
        255
        if covered == 0 or facets_sum < covered * 0.1 or lit_sum / facets_sum >= 0.5
        else 0
        for covered, lit_sum, facets_sum in sums
    )


def render_preview(layout: SkyLayout, svg: bytes | None) -> bytes:
    """Render a schematic layout with the chosen mask, as a PNG."""
    panels = layout.triangle.panels
    points = [point for panel in panels for point in panel.vertexes]
    left, top = min(p.x for p in points), min(p.y for p in points)
    span_x = max(p.x for p in points) - left
    span_y = max(p.y for p in points) - top
    if span_x <= 0 or span_y <= 0:
        raise ValueError("Layout has no drawable area")
    padding = 16
    scale = 608 / max(span_x, span_y)
    size = (
        max(1, math.ceil(span_x * scale)) + 2 * padding,
        max(1, math.ceil(span_y * scale)) + 2 * padding,
    )
    image = Image.new("RGBA", size)
    lit = _mask_areas(svg)[0] if svg is not None else None
    for panel in panels:
        relative = Panel(
            panel.uuid,
            panel.type,
            panel.angle,
            tuple(Point(p.x - left, p.y - top) for p in panel.vertexes),
        )
        vertices = [
            (p.x * scale + padding, p.y * scale + padding) for p in relative.vertexes
        ]
        polygon = Image.new("L", size)
        ImageDraw.Draw(polygon).polygon(vertices, fill=255)
        ImageDraw.Draw(image).polygon(vertices, fill=(77, 79, 83, 255))
        fill = Image.new("RGB", size, (115, 221, 208))
        drawing = ImageDraw.Draw(fill)
        if panel.type.lower() == "t64":
            x0, y0 = vertices[0]
            hx, hy = (vertices[1][0] - x0) / 8, (vertices[1][1] - y0) / 8
            vx, vy = (vertices[2][0] - x0) / 8, (vertices[2][1] - y0) / 8
            for row in range(8):
                for column in range(8 - row):
                    x, y = x0 + hx * column + vx * row, y0 + hy * column + vy * row
                    p = (x, y)
                    h, v = (x + hx, y + hy), (x + vx, y + vy)
                    drawing.line([p, h, v, p], fill=(59, 115, 112), width=1)
                    if column + row < 7:
                        diagonal = (x + hx + vx, y + hy + vy)
                        drawing.line([h, diagonal, v], fill=(59, 115, 112), width=1)
        if lit is None:
            alpha = polygon
        else:
            a, b, c, d, e, f = _transform(relative, scale, scale, lit.width, lit.height)
            affine = (
                a,
                b,
                c - a * padding - b * padding,
                d,
                e,
                f - d * padding - e * padding,
            )
            projected = lit.transform(
                size, Image.Transform.AFFINE, affine, Image.Resampling.BILINEAR
            )
            alpha = ImageChops.multiply(polygon, projected)
        image.paste(fill, (0, 0), alpha)
        ImageDraw.Draw(image).line(
            vertices + [vertices[0]], fill=(32, 36, 44, 255), width=2
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
