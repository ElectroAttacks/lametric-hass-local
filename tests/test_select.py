"""Tests for the LaMetric select platform."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from lametric import DeviceModels
from lametric.device_states import (  # type: ignore[attr-defined]
    BrightnessMode,
    DeviceState,
)

from custom_components.lametric_hass_local.coordinator import PrivateDeviceData
from custom_components.lametric_hass_local.select import (
    SELECTS,
    LaMetricSelectEntity,
)


def _brightness_mode_desc():
    return next(s for s in SELECTS if s.key == "brightness_mode")


def test_current_option_returns_brightness_mode(
    coordinator: MagicMock, device_state: DeviceState
) -> None:
    """current_option reflects the display brightness_mode value."""
    entity = LaMetricSelectEntity(
        coordinator=coordinator, description=_brightness_mode_desc()
    )
    assert entity.current_option == device_state.display.brightness_mode.value


def test_not_available_for_sky_model(device_state: DeviceState) -> None:
    """brightness_mode select is not available for the SKY model."""
    from dataclasses import replace as dc_replace

    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    assert not _brightness_mode_desc().available(sky_state)


def test_available_for_time_model(device_state: DeviceState) -> None:
    """brightness_mode select is available for the TIME model."""
    assert _brightness_mode_desc().available(device_state)


def test_select_option_calls_set_display(coordinator: MagicMock) -> None:
    """async_select_option calls set_display with the chosen BrightnessMode."""
    coordinator.device.set_display = AsyncMock()
    entity = LaMetricSelectEntity(
        coordinator=coordinator, description=_brightness_mode_desc()
    )

    asyncio.run(entity.async_select_option(BrightnessMode.MANUAL.value))

    coordinator.device.set_display.assert_awaited_once_with(
        brightness_mode=BrightnessMode.MANUAL
    )


def test_unique_id_contains_serial_and_key(
    coordinator: MagicMock, device_state: DeviceState
) -> None:
    """Unique ID is serial_number + key."""
    entity = LaMetricSelectEntity(
        coordinator=coordinator, description=_brightness_mode_desc()
    )
    assert entity.unique_id == f"{device_state.serial_number}-brightness_mode"


def test_available_false_for_sky_model(
    coordinator: MagicMock, device_state: DeviceState
) -> None:
    """available returns False for the SKY model."""
    from dataclasses import replace as dc_replace

    from lametric import DeviceModels

    coordinator.data = dc_replace(device_state, model=DeviceModels.SKY)
    entity = LaMetricSelectEntity(
        coordinator=coordinator, description=_brightness_mode_desc()
    )
    assert entity.available is False


def test_setup_entry_adds_entities(coordinator: MagicMock) -> None:
    """async_setup_entry adds select entities for available descriptions."""
    import asyncio
    from unittest.mock import MagicMock, patch

    from custom_components.lametric_hass_local.select import async_setup_entry

    config_entry = MagicMock()
    config_entry.runtime_data = coordinator

    collected: list = []
    with patch(
        "custom_components.lametric_hass_local.select.async_get_current_platform"
    ):
        asyncio.run(async_setup_entry(MagicMock(), config_entry, collected.extend))  # type: ignore[arg-type]
    assert len(collected) >= 1


def test_stream_mask_select_offers_duplicate_names_and_none(
    coordinator: MagicMock,
) -> None:
    from custom_components.lametric_hass_local.select import LaMetricStreamMaskSelect

    coordinator.selected_mask_id = "2"
    coordinator.async_get_sky_masks = AsyncMock(
        return_value=[{"id": "1", "name": "Glow"}, {"id": "2", "name": "Glow"}]
    )
    coordinator.async_set_mask_selection = AsyncMock()
    entity = LaMetricStreamMaskSelect(coordinator)
    with patch.object(entity, "async_write_ha_state"):
        asyncio.run(entity._async_refresh())
    assert entity.options == ["none", "Glow (1)", "Glow (2)"]
    assert entity.current_option == "Glow (2)"
    asyncio.run(entity.async_select_option("none"))
    coordinator.async_set_mask_selection.assert_awaited_once_with(None)


def test_set_screensaver_calls_set_display(coordinator: MagicMock) -> None:
    """_async_set_screensaver calls device.set_display with a ScreensaverConfig."""
    import asyncio
    from unittest.mock import AsyncMock

    from lametric import ScreensaverModes

    from custom_components.lametric_hass_local.select import (
        SELECTS,
        LaMetricSelectEntity,
    )

    coordinator.device.set_display = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()

    entity = LaMetricSelectEntity(coordinator=coordinator, description=SELECTS[0])

    asyncio.run(
        entity._async_set_screensaver(enabled=True, mode=ScreensaverModes.WHEN_DARK)
    )

    coordinator.device.set_display.assert_awaited_once()


def test_set_screensaver_raises_on_api_error(coordinator: MagicMock) -> None:
    """_async_set_screensaver raises HomeAssistantError on LaMetricApiError."""
    import asyncio
    from unittest.mock import AsyncMock

    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from lametric import LaMetricApiError, ScreensaverModes

    from custom_components.lametric_hass_local.select import (
        SELECTS,
        LaMetricSelectEntity,
    )

    coordinator.device.set_display = AsyncMock(side_effect=LaMetricApiError("fail"))

    entity = LaMetricSelectEntity(coordinator=coordinator, description=SELECTS[0])

    with pytest.raises(HomeAssistantError):
        asyncio.run(
            entity._async_set_screensaver(
                enabled=False, mode=ScreensaverModes.WHEN_DARK
            )
        )


# ── LaMetricPrivateSelectEntity (Private API) ────────────────────────────────


def _language_description():
    from custom_components.lametric_hass_local.select import PRIVATE_SELECTS

    return next(s for s in PRIVATE_SELECTS if s.key == "language")


def _make_private_data(
    *,
    autoupdate_enabled: bool | None = None,
    language: str | None = "en",
    region: str | None = "US",
    language_options: list[str] | None = None,
    region_options: list[str] | None = None,
    scroll_type: str | None = "scroll",
    scroll_type_options: list[tuple[str, str]] | None = None,
) -> PrivateDeviceData:
    return PrivateDeviceData(
        autoupdate_enabled=autoupdate_enabled,
        language=language,
        region=region,
        language_options=language_options or ["en", "de"],
        region_options=region_options or ["US", "DE"],
        scroll_type=scroll_type,
        scroll_type_options=scroll_type_options
        or [("scroll", "Scroll"), ("hold", "Hold")],
    )


def test_private_select_options_reflect_private_data(coordinator: MagicMock) -> None:
    """options() returns the language choices reported by the Private API."""
    from custom_components.lametric_hass_local.select import LaMetricPrivateSelectEntity

    coordinator.private_data = _make_private_data()
    entity = LaMetricPrivateSelectEntity(
        coordinator=coordinator, description=_language_description()
    )

    assert entity.options == ["en", "de"]
    assert entity.current_option == "en"


def test_private_select_unavailable_when_private_data_is_none(
    coordinator: MagicMock,
) -> None:
    """available/options/current_option fall back safely without private_data."""
    from custom_components.lametric_hass_local.select import LaMetricPrivateSelectEntity

    coordinator.private_data = None
    entity = LaMetricPrivateSelectEntity(
        coordinator=coordinator, description=_language_description()
    )

    assert entity.available is False
    assert entity.options == []
    assert entity.current_option is None


def test_private_select_language_select_option_keeps_current_region(
    coordinator: MagicMock,
) -> None:
    """Selecting a language writes the combined locale, keeping the region."""
    from custom_components.lametric_hass_local.select import LaMetricPrivateSelectEntity

    coordinator.private_data = _make_private_data(language="en", region="US")
    coordinator.private_device.set_locale = AsyncMock()
    entity = LaMetricPrivateSelectEntity(
        coordinator=coordinator, description=_language_description()
    )

    asyncio.run(entity.async_select_option("de"))

    coordinator.private_device.set_locale.assert_awaited_once_with("de_US")


def test_private_select_region_select_option_keeps_current_language(
    coordinator: MagicMock,
) -> None:
    """Selecting a region writes the combined locale, keeping the language."""
    from custom_components.lametric_hass_local.select import (
        PRIVATE_SELECTS,
        LaMetricPrivateSelectEntity,
    )

    region_desc = next(s for s in PRIVATE_SELECTS if s.key == "region")
    coordinator.private_data = _make_private_data(language="en", region="US")
    coordinator.private_device.set_locale = AsyncMock()
    entity = LaMetricPrivateSelectEntity(
        coordinator=coordinator, description=region_desc
    )

    asyncio.run(entity.async_select_option("DE"))

    coordinator.private_device.set_locale.assert_awaited_once_with("en_DE")


def test_private_select_text_scroll_type_calls_set_text_animation(
    coordinator: MagicMock,
) -> None:
    """Selecting a text scroll type calls set_text_animation with the raw value."""
    from custom_components.lametric_hass_local.select import (
        PRIVATE_SELECTS,
        LaMetricPrivateSelectEntity,
    )

    scroll_desc = next(s for s in PRIVATE_SELECTS if s.key == "text_scroll_type")
    coordinator.private_data = _make_private_data()
    coordinator.private_device.set_text_animation = AsyncMock()
    entity = LaMetricPrivateSelectEntity(
        coordinator=coordinator, description=scroll_desc
    )

    assert entity.options == ["scroll", "hold"]

    asyncio.run(entity.async_select_option("hold"))

    coordinator.private_device.set_text_animation.assert_awaited_once_with("hold")


def test_setup_entry_always_adds_private_selects(coordinator: MagicMock) -> None:
    """async_setup_entry adds Private-API selects regardless of device model."""
    from unittest.mock import patch

    from custom_components.lametric_hass_local.select import (
        PRIVATE_SELECTS,
        LaMetricPrivateSelectEntity,
        async_setup_entry,
    )

    config_entry = MagicMock()
    config_entry.runtime_data = coordinator

    collected: list = []
    with patch(
        "custom_components.lametric_hass_local.select.async_get_current_platform"
    ):
        asyncio.run(async_setup_entry(MagicMock(), config_entry, collected.extend))  # type: ignore[arg-type]

    private_entities = [
        e for e in collected if isinstance(e, LaMetricPrivateSelectEntity)
    ]
    assert len(private_entities) == len(PRIVATE_SELECTS)
