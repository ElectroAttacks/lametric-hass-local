"""Tests for SKY layout parsing and clock frames."""

from datetime import UTC, datetime

import pytest

from custom_components.lametric_hass_local.sky_layout import parse_layout, render_clock


def _layout(frame: dict[str, int] | None = None) -> dict:
    """Build two matching panel grids without device identifiers."""

    def grid(size: int) -> dict:
        return {
            "size": {"width": size, "height": size},
            "panels": {
                "panel": {
                    "uuid": "panel",
                    "type": "t64",
                    "angle": 0,
                    "vertexes": [
                        {"x": 0, "y": 0},
                        {"x": size, "y": 0},
                        {"x": 0, "y": size},
                    ],
                }
            },
        }

    return {
        "structure": {"pixelated": grid(16), "triangulated": grid(48)},
        "areas": {"frame": {"pixelated": [frame] if frame else []}},
    }


def test_parse_layout_rejects_mismatched_panels() -> None:
    data = _layout()
    panel = data["structure"]["triangulated"]["panels"].pop("panel")
    panel["uuid"] = "other"
    data["structure"]["triangulated"]["panels"]["other"] = panel
    with pytest.raises(ValueError, match="different panels"):
        parse_layout(data)


def test_clock_scales_pixel_positions_in_triangle_mode() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 12}))
    when = datetime(2026, 12, 6, 12, 34, 1, tzinfo=UTC)
    frame = render_clock(bytes(48 * 48 * 3), 48, 48, layout, when, (255, 0, 0))

    def pixel(x: int, y: int) -> bytes:
        offset = (y * 48 + x) * 3
        return frame[offset : offset + 3]

    assert pixel(3, 0) == b"\xff\x00\x00"
    assert pixel(5, 2) == b"\xff\x00\x00"
    assert pixel(0, 0) == b"\x00\x00\x00"
    assert pixel(3, 21) == b"\xff\x00\x00"


def test_clock_alternates_overlapping_hours_and_minutes() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    first = datetime(2026, 12, 6, 12, 34, 1, tzinfo=UTC)
    second = datetime(2026, 12, 6, 12, 34, 3, tzinfo=UTC)
    background = bytes(16 * 16 * 3)
    hours = render_clock(background, 16, 16, layout, first, (255, 255, 255))
    minutes = render_clock(background, 16, 16, layout, second, (255, 255, 255))
    assert hours[(0 * 16 + 1) * 3] == 255
    assert minutes[(0 * 16 + 1) * 3] == 90
    assert hours[(3 * 16 + 5) * 3] == 90
    assert minutes[(3 * 16 + 5) * 3] == 255


def test_clock_rejects_invalid_canvas_and_small_content_area() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 6, "height": 4}))
    when = datetime(2026, 12, 6, tzinfo=UTC)
    with pytest.raises(ValueError, match="Frame size"):
        render_clock(b"", 16, 16, layout, when, (255, 255, 255))
    with pytest.raises(ValueError, match="too small"):
        render_clock(bytes(16 * 16 * 3), 16, 16, layout, when, (255, 255, 255))
