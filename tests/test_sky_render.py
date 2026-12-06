"""Tests for the SKY background renderer and the gradient effect."""

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.lametric_hass_local import sky_render
from custom_components.lametric_hass_local.sky_gradient import GradientEffect
from custom_components.lametric_hass_local.sky_layout import parse_layout
from custom_components.lametric_hass_local.sky_render import (
    LMSP_HEADER,
    SkyRenderer,
)
from tests.test_sky_layout import _layout

SESSION = "ab" * 16


def _effect(width: int = 9, height: int = 1, **options: Any) -> GradientEffect:
    return GradientEffect(
        width,
        height,
        {
            "colors": [(0, 0, 0), (100, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0)],
            "gradient_angle": 0.0,
            **options,
        },
    )


def test_gradient_samples_catmull_rom_spline() -> None:
    red, _, _ = _effect()._build_tables()
    assert red[0] == 0
    assert red[255] == 0
    assert red[64] >= 98
    assert max(red) >= 100


def test_gradient_renders_complete_frames_and_fades_over_time() -> None:
    effect = _effect(width=16, height=4)
    first = effect.render(effect.started).tobytes()
    later = effect.render(effect.started + 3).tobytes()
    assert len(first) == 16 * 4 * 3
    assert first != later


def test_gradient_smooths_color_changes_without_jumps() -> None:
    effect = GradientEffect(
        4, 1, {"colors": [(0, 0, 0), (0, 0, 0)], "gradient_angle": 0, "transition": 1}
    )
    effect.update({"colors": [(200, 0, 0), (200, 0, 0)]})
    start = effect._last
    seen = []
    for step in range(1, 31):
        effect.render(start + step / 30)
        seen.append(effect._current[0][0])
    assert all(a < b for a, b in zip(seen, seen[1:], strict=False) if b < 200)
    assert 0 < seen[0] < 100 < seen[-1] <= 200
    assert max(b - a for a, b in zip(seen, seen[1:], strict=False)) < 60
    effect.render(start + 60)
    assert effect._current == effect._target


def test_gradient_without_transition_changes_at_once() -> None:
    effect = _effect(transition=0)
    effect.update({"colors": [(10, 10, 10)] * 5})
    effect.render(effect._last)
    assert effect._current == [(10.0, 10.0, 10.0)] * 5


def test_gradient_rejects_bad_options() -> None:
    with pytest.raises(ValueError, match="requires colors"):
        GradientEffect(4, 1, {})
    with pytest.raises(ValueError, match="at least two"):
        _effect(colors=[(1, 1, 1)])
    effect = _effect()
    with pytest.raises(ValueError, match="Unsupported"):
        effect.update({"fps": 5})
    with pytest.raises(ValueError, match="finite"):
        effect.update({"gradient_angle": float("nan")})


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name: (
        asyncio.get_running_loop().create_task(coro)
    )
    return hass


def _renderer(effect: GradientEffect, **kwargs: Any) -> SkyRenderer:
    return SkyRenderer(
        _hass(),
        effect=effect,
        host="192.0.2.1",
        port=1234,
        protocol="LMSP",
        version=1,
        session_id=SESSION,
        fps=kwargs.pop("fps", 30),
        **kwargs,
    )


def test_renderer_sends_complete_packets_at_the_requested_rate() -> None:
    sent: list[bytes] = []

    async def run() -> None:
        loop = asyncio.get_running_loop()

        async def sendto(_sock: Any, packet: bytes, address: Any) -> None:
            assert address == ("192.0.2.1", 1234)
            sent.append(packet)

        renderer = _renderer(_effect(width=6, height=2), fps=20)
        with (
            patch.object(loop, "sock_sendto", sendto),
            patch("socket.socket") as sock,
        ):
            renderer.async_start()
            assert renderer.running
            await asyncio.sleep(0.5)
            await renderer.async_stop()
            assert not renderer.running
            sock.return_value.close.assert_called_once()

    asyncio.run(run())
    assert 8 <= len(sent) <= 12
    header = LMSP_HEADER.unpack_from(sent[0])
    assert header[0] == b"LMSP"
    assert header[2] == bytes.fromhex(SESSION)
    assert header[-3:] == (6, 2, 36)
    assert len(sent[0]) == LMSP_HEADER.size + 36


def test_renderer_drops_frames_instead_of_drifting_when_slow() -> None:
    sent: list[bytes] = []

    async def run() -> None:
        loop = asyncio.get_running_loop()

        async def slow_send(_sock: Any, packet: bytes, _address: Any) -> None:
            sent.append(packet)
            await asyncio.sleep(0.1)

        renderer = _renderer(_effect(), fps=30)
        with (
            patch.object(loop, "sock_sendto", slow_send),
            patch("socket.socket"),
        ):
            renderer.async_start()
            await asyncio.sleep(0.45)
            await renderer.async_stop()

    asyncio.run(run())
    assert 3 <= len(sent) <= 6


def test_renderer_reports_stop_after_repeated_send_failures() -> None:
    stopped = []

    async def run() -> None:
        loop = asyncio.get_running_loop()

        async def failing(_sock: Any, _packet: bytes, _address: Any) -> None:
            raise OSError("unreachable")

        renderer = _renderer(_effect(), fps=30, on_stopped=lambda: stopped.append(True))
        with (
            patch.object(loop, "sock_sendto", failing),
            patch("socket.socket"),
            patch.object(sky_render, "MAX_SEND_FAILURES", 3),
        ):
            renderer.async_start()
            await asyncio.sleep(0.3)
            assert not renderer.running

    asyncio.run(run())
    assert stopped == [True]


def test_renderer_applies_mask_before_clock() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    effect = GradientEffect(
        96, 96, {"colors": [(255, 0, 0), (255, 0, 0)], "gradient_angle": 0}
    )
    renderer = _renderer(
        effect,
        layout=layout,
        mask=bytes(96 * 96),
        clock=True,
        clock_color=(0, 255, 0),
    )
    output = renderer.render(effect.started + 1)
    assert len(output) == 96 * 96 * 3
    assert any(output[1::3])
    assert not any(output[0::3])
    assert not any(output[2::3])

    renderer.set_mask(None)
    renderer.set_clock(False)
    assert any(renderer.render(effect.started + 1)[0::3])


def test_renderer_rejects_unusable_configuration() -> None:
    effect = _effect()
    with pytest.raises(ValueError, match="Invalid stream session"):
        SkyRenderer(
            _hass(),
            effect=effect,
            host="h",
            port=1,
            protocol="LMSP",
            version=1,
            session_id="ab",
            fps=30,
        )
    with pytest.raises(ValueError, match="UDP size limit"):
        _renderer(GradientEffect(200, 200, {"colors": [(0, 0, 0)] * 2}))
    renderer = _renderer(effect)
    with pytest.raises(ValueError, match="requires the SKY layout"):
        renderer.set_clock(True)
    with pytest.raises(ValueError, match="Mask size"):
        renderer.set_mask(b"\x01")


def test_renderer_measures_actual_fps_and_warns_when_slow() -> None:
    stats: list[float | None] = []

    async def run() -> SkyRenderer:
        loop = asyncio.get_running_loop()

        async def slow_send(_sock: Any, _packet: bytes, _address: Any) -> None:
            await asyncio.sleep(0.1)

        renderer = _renderer(_effect(), fps=30)
        renderer._on_stats = lambda: stats.append(renderer.actual_fps)
        with (
            patch.object(loop, "sock_sendto", slow_send),
            patch("socket.socket"),
            patch.object(sky_render, "STATS_WINDOW", 0.5),
            patch(
                "custom_components.lametric_hass_local.sky_render.LOGGER.warning"
            ) as warning,
        ):
            renderer.async_start()
            await asyncio.sleep(0.8)
            await renderer.async_stop()
            warning.assert_called_once()
        return renderer

    renderer = asyncio.run(run())
    assert stats
    assert renderer.actual_fps is not None
    assert 5 <= renderer.actual_fps <= 12
