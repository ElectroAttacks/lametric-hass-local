"""Tests for the SKY background renderer and the gradient effect."""

import asyncio
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.lametric_hass_local import sky_render
from custom_components.lametric_hass_local.sky_dynamics import (
    Dynamics,
    scene_colors,
)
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


def test_gradient_blends_linearly_and_restarts_on_change() -> None:
    effect = GradientEffect(
        4, 1, {"colors": [(0, 0, 0), (0, 0, 0)], "gradient_angle": 0, "transition": 1}
    )
    with patch("custom_components.lametric_hass_local.sky_gradient.monotonic") as clock:
        clock.return_value = 100.0
        effect.update({"colors": [(200, 0, 0), (200, 0, 0)]})
        effect.render(100.25)
        assert effect._shown[0][0] == 50
        effect.render(100.5)
        assert effect._shown[0][0] == 100
        # A new target starts from what is shown, not from the old target.
        clock.return_value = 100.5
        effect.update({"colors": [(0, 0, 0), (0, 0, 0)]})
        effect.render(101.0)
        assert effect._shown[0][0] == 50
        effect.render(102.0)
        assert effect._shown[0][0] == 0


def test_gradient_ignores_unchanged_colors() -> None:
    effect = _effect(transition=1)
    effect.render(effect.started + 5)
    shown = list(effect._shown)
    effect.update({"colors": list(effect._base)})
    effect.render(effect.started + 5.1)
    assert effect._shown == shown


def test_gradient_without_transition_changes_at_once() -> None:
    effect = _effect(transition=0)
    effect.update({"colors": [(10, 10, 10)] * 5})
    effect.render(effect.started + 1)
    assert effect._shown == [(10.0, 10.0, 10.0)] * 5


def test_gradient_lift_brightens_dim_colors_but_keeps_black() -> None:
    plain = _effect(colors=[(0, 0, 0), (25, 0, 0)])
    lifted = _effect(colors=[(0, 0, 0), (25, 0, 0)], lift_brightness=True)
    plain.render(plain.started)
    lifted.render(lifted.started)
    assert plain._build_tables()[0][255] == 25
    # level 25/255 lifts to max(0.31, 0.45) -> about 115
    assert 110 <= lifted._build_tables()[0][255] <= 120
    assert lifted._build_tables()[0][0] == 0


def test_gradient_foreground_scale_follows_brightness() -> None:
    dark = _effect(colors=[(0, 0, 0), (0, 0, 0)])
    bright = _effect(colors=[(255, 0, 0), (255, 0, 0)])
    dark.render(dark.started)
    bright.render(bright.started)
    assert dark.foreground_scale() == 0.45
    assert bright.foreground_scale() == 1.0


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
    # The render thread marshals its on_stopped callback back via hass.loop;
    # point it at the real running loop (if any) so the callback actually fires.
    try:
        hass.loop = asyncio.get_running_loop()
    except RuntimeError:
        pass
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


def _slow_render(renderer: SkyRenderer) -> None:
    render = renderer.render

    def slow(now: float) -> bytes:
        time.sleep(0.1)
        return render(now)

    renderer.render = slow  # type: ignore[method-assign]


@contextmanager
def _network(loop: asyncio.AbstractEventLoop, sock: MagicMock) -> Iterator[AsyncMock]:
    info = [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.0.2.1", 1234))]
    resolve = AsyncMock(return_value=info)
    with (
        patch.object(loop, "getaddrinfo", resolve),
        patch("socket.socket", return_value=sock),
    ):
        yield resolve


def test_renderer_resolves_once_and_sends_complete_packets_at_the_rate() -> None:
    sent: list[bytes] = []

    async def run() -> None:
        sock = MagicMock()
        sock.send.side_effect = sent.append
        renderer = _renderer(_effect(width=6, height=2), fps=20)
        with _network(asyncio.get_running_loop(), sock) as resolve:
            await renderer.async_start()
            assert renderer.running
            await asyncio.sleep(0.5)
            await renderer.async_stop()
            assert not renderer.running
            resolve.assert_awaited_once()
            assert resolve.await_args.args[:2] == ("192.0.2.1", 1234)
            sock.connect.assert_called_once_with(("192.0.2.1", 1234))
            sock.close.assert_called_once()
            sock.sendto.assert_not_called()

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
        sock = MagicMock()
        sock.send.side_effect = sent.append
        renderer = _renderer(_effect(), fps=30)
        _slow_render(renderer)
        with _network(asyncio.get_running_loop(), sock):
            await renderer.async_start()
            await asyncio.sleep(0.45)
            await renderer.async_stop()

    asyncio.run(run())
    assert 3 <= len(sent) <= 8


def test_renderer_stops_when_the_send_buffer_is_full() -> None:
    attempts: list[bytes] = []

    def full(packet: bytes) -> None:
        attempts.append(packet)
        raise BlockingIOError

    async def run() -> None:
        sock = MagicMock()
        sock.send.side_effect = full
        renderer = _renderer(_effect(), fps=30)
        with _network(asyncio.get_running_loop(), sock):
            await renderer.async_start()
            await asyncio.sleep(0.3)
            assert not renderer.running
            await renderer.async_stop()

    asyncio.run(run())
    assert len(attempts) == 1


def test_renderer_stops_and_notifies_on_send_failure() -> None:
    sent: list[bytes] = []
    state = {"fail": True}

    def send(packet: bytes) -> None:
        if state["fail"]:
            raise OSError("unreachable")
        sent.append(packet)

    async def run() -> None:
        sock = MagicMock()
        sock.send.side_effect = send
        renderer = _renderer(_effect(), fps=30)
        stopped = MagicMock()
        renderer._on_stopped = stopped
        with (
            _network(asyncio.get_running_loop(), sock),
            patch("custom_components.lametric_hass_local.sky_render.LOGGER") as log,
        ):
            await renderer.async_start()
            await asyncio.sleep(0.3)
            assert not renderer.running
            state["fail"] = False
            await asyncio.sleep(0.2)
            assert not renderer.running
            await renderer.async_stop()
            log.exception.assert_called_once()
            stopped.assert_called_once()
            sock.close.assert_called_once()

    asyncio.run(run())
    assert not sent


def test_renderer_start_fails_cleanly_when_the_device_cannot_be_reached() -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        renderer = _renderer(_effect())
        with (
            patch.object(loop, "getaddrinfo", AsyncMock(side_effect=OSError("dns"))),
            pytest.raises(HomeAssistantError, match="Cannot resolve"),
        ):
            await renderer.async_start()
        sock = MagicMock()
        sock.connect.side_effect = OSError("unreachable")
        with (
            _network(loop, sock),
            pytest.raises(HomeAssistantError, match="Cannot reach"),
        ):
            await renderer.async_start()
        sock.close.assert_called_once()
        assert not renderer.running

    asyncio.run(run())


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


def test_renderer_update_effect_delegates_under_lock() -> None:
    effect = _effect()
    renderer = _renderer(effect)
    with patch.object(effect, "update") as update:
        renderer.update_effect({"gradient_angle": 1.0})
    update.assert_called_once_with({"gradient_angle": 1.0})


def test_renderer_logs_when_the_render_thread_does_not_stop_in_time() -> None:
    async def run() -> None:
        sock = MagicMock()
        renderer = _renderer(_effect(), fps=30)
        _slow_render(renderer)
        with (
            _network(asyncio.get_running_loop(), sock),
            patch.object(sky_render, "JOIN_TIMEOUT", 0.01),
            patch("custom_components.lametric_hass_local.sky_render.LOGGER") as log,
        ):
            await renderer.async_start()
            # Stop while the thread is still inside its slow first render, so
            # join(JOIN_TIMEOUT) times out before the thread notices the event.
            await renderer.async_stop()
            log.error.assert_called_once()
            await asyncio.sleep(0.2)  # let the daemon thread finish on its own

    asyncio.run(run())


def test_renderer_warns_when_it_cannot_keep_up() -> None:
    async def run() -> None:
        sock = MagicMock()
        renderer = _renderer(_effect(), fps=30)
        _slow_render(renderer)
        with (
            _network(asyncio.get_running_loop(), sock),
            patch.object(sky_render, "STATS_WINDOW", 0.5),
            patch(
                "custom_components.lametric_hass_local.sky_render.LOGGER.warning"
            ) as warning,
        ):
            await renderer.async_start()
            await asyncio.sleep(0.8)
            await renderer.async_stop()
            warning.assert_called()

    asyncio.run(run())


def test_clock_color_follows_brightness_unless_set() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    effect = GradientEffect(
        96, 96, {"colors": [(0, 0, 0), (0, 0, 0)], "gradient_angle": 0}
    )
    renderer = _renderer(effect, layout=layout, clock=True)
    now = datetime(2026, 1, 1, 12, 30, 0, tzinfo=UTC)
    with patch("homeassistant.util.dt.now", return_value=now):
        dimmed = max(renderer.render(effect.started + 1))
        renderer.set_clock(True, (255, 255, 255))
        full = max(renderer.render(effect.started + 1))
    assert full > 0
    assert dimmed == pytest.approx(full * 0.45, abs=2)


PALETTE = ((255.0, 0.0, 0.0), (0.0, 255.0, 0.0), (0.0, 0.0, 255.0))


def test_scene_starts_where_the_colors_are_and_walks_the_palette() -> None:
    dynamics = Dynamics(PALETTE, speed=1.0)
    start = [(255.0, 0.0, 0.0), (0.0, 255.0, 0.0), (0.0, 0.0, 0.0)]
    assert scene_colors(dynamics, start, 0) == start
    # A step takes 8.8 s at full speed; red then reaches green.
    assert scene_colors(dynamics, start, 8.8)[0] == (0.0, 255.0, 0.0)
    assert scene_colors(dynamics, start, 8.8)[1] == (0.0, 0.0, 255.0)
    # After the last entry the walk turns around.
    assert scene_colors(dynamics, start, 17.6)[0] == (0.0, 0.0, 255.0)
    assert scene_colors(dynamics, start, 26.4)[0] == (0.0, 255.0, 0.0)
    # Half a step is eased: the midpoint is an even mix.
    assert scene_colors(dynamics, start, 4.4)[0] == (128.0, 128.0, 0.0)
    # Black (a light that is off) stays black.
    assert scene_colors(dynamics, start, 5)[2] == (0.0, 0.0, 0.0)
    # A slower speed needs proportionally longer.
    slow = Dynamics(PALETTE, speed=0.5)
    assert scene_colors(slow, start, 17.6)[0] == (0.0, 255.0, 0.0)


def test_scene_rejects_unusable_input() -> None:
    with pytest.raises(ValueError, match="at least two"):
        Dynamics(PALETTE[:1], speed=1.0)
    with pytest.raises(ValueError, match="greater than 0"):
        Dynamics(PALETTE, speed=0)


def test_gradient_plays_dynamics_and_returns_to_static_colors() -> None:
    options = {
        "colors": [(255, 0, 0), (0, 255, 0)],
        "gradient_angle": 0,
        "transition": 0,
        "dynamics": {"palette": [(255, 0, 0), (0, 255, 0), (0, 0, 255)], "speed": 1.0},
    }
    with patch("custom_components.lametric_hass_local.sky_gradient.monotonic") as clock:
        clock.return_value = 100.0
        effect = GradientEffect(4, 1, options)
        effect.render(100.0)
        assert effect._shown == [(255.0, 0.0, 0.0), (0.0, 255.0, 0.0)]
        effect.render(108.8)
        assert effect._shown == [(0.0, 255.0, 0.0), (0.0, 0.0, 255.0)]
        # New colors become the starting colors and restart the scene.
        clock.return_value = 110.0
        effect.update({"colors": [(0, 255, 0), (0, 0, 255)]})
        effect.render(110.0)
        assert effect._shown == [(0.0, 255.0, 0.0), (0.0, 0.0, 255.0)]
        # Switching it off returns to the static colors.
        effect.update({"dynamics": None})
        effect.render(111.0)
        assert effect._shown == [(0.0, 255.0, 0.0), (0.0, 0.0, 255.0)]
        effect.render(130.0)
        assert effect._shown == [(0.0, 255.0, 0.0), (0.0, 0.0, 255.0)]


def test_gradient_blends_into_a_moving_scene_target() -> None:
    with patch("custom_components.lametric_hass_local.sky_gradient.monotonic") as clock:
        clock.return_value = 100.0
        effect = GradientEffect(
            4,
            1,
            {
                "colors": [(0, 0, 0), (0, 0, 0)],
                "gradient_angle": 0,
                "transition": 1,
            },
        )
        effect.update(
            {
                "colors": [(255, 0, 0), (255, 0, 0)],
                "dynamics": {"palette": [(255, 0, 0), (0, 255, 0)], "speed": 1.0},
            }
        )
        effect.render(100.5)
        # Halfway through the 1 s blend from black to the (still red) scene.
        assert effect._shown[0] == pytest.approx((128.0, 0.0, 0.0), abs=1)


def test_renderer_refuses_to_start_when_the_first_frame_cannot_be_rendered() -> None:
    layout = parse_layout(_layout({"x": 0, "y": 0, "width": 8, "height": 8}))
    # 100 is not a multiple of the pixel grid, so the clock cannot be drawn.
    effect = GradientEffect(100, 100, {"colors": [(1, 1, 1), (2, 2, 2)]})
    renderer = _renderer(effect, layout=layout, clock=True)

    async def run() -> None:
        with pytest.raises(ValueError, match="first frame"):
            await renderer.async_start()
        assert not renderer.running

    asyncio.run(run())


def test_renderer_stops_on_a_frame_that_fails_to_render() -> None:
    sent: list[bytes] = []
    calls = {"count": 0}

    async def run() -> None:
        sock = MagicMock()
        sock.send.side_effect = sent.append
        renderer = _renderer(_effect(), fps=30)
        stopped = MagicMock()
        renderer._on_stopped = stopped
        render = renderer.render

        def flaky(now: float) -> bytes:
            calls["count"] += 1
            if calls["count"] == 3:
                raise RuntimeError("boom")
            return render(now)

        renderer.render = flaky  # type: ignore[method-assign]
        with (
            _network(asyncio.get_running_loop(), sock),
            patch("custom_components.lametric_hass_local.sky_render.LOGGER") as log,
        ):
            await renderer.async_start()
            await asyncio.sleep(0.3)
            assert not renderer.running
            await renderer.async_stop()
            log.exception.assert_called_once()
            stopped.assert_called_once()

    asyncio.run(run())
    assert len(sent) == 1
