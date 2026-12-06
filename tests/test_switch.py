"""Tests for the LaMetric switch platform."""

import asyncio
from ipaddress import IPv4Address
from unittest.mock import AsyncMock, MagicMock

from awesomeversion import AwesomeVersion
from lametric import DeviceModels, DeviceModes
from lametric.device_states import (  # type: ignore[attr-defined]
    BrightnessMode,
    DeviceAudioState,
    DeviceBluetoothState,
    DeviceDisplayState,
    DeviceState,
    DeviceWiFiState,
    DisplayType,
    IntRange,
)

from custom_components.lametric_hass_local.switch import (
    SWITCHES,
    LaMetricSwitchEntity,
)


def _bluetooth_description():
    return next(s for s in SWITCHES if s.key == "bluetooth_active")


def test_switch_is_on_reflects_bluetooth_active(
    coordinator: MagicMock, device_state: DeviceState
) -> None:
    """is_on mirrors the bluetooth.active field of the coordinator data."""
    desc = _bluetooth_description()
    entity = LaMetricSwitchEntity(coordinator=coordinator, description=desc)

    assert entity.is_on is device_state.bluetooth.active


def test_switch_available_when_bluetooth_hardware_present(
    coordinator: MagicMock,
) -> None:
    """Switch availability matches the bluetooth.available field."""
    desc = _bluetooth_description()
    entity = LaMetricSwitchEntity(coordinator=coordinator, description=desc)

    assert entity.available is True


def test_switch_not_created_when_bluetooth_unavailable(
    device_state: DeviceState,
) -> None:
    """Bluetooth switch is unavailable when bluetooth.available is False."""
    desc = _bluetooth_description()
    unavailable_state = DeviceState(
        cloud_id=1,
        name="LaMetric TIME",
        serial_number="SA0000000001",
        os_version=AwesomeVersion("2.3.0"),
        model=DeviceModels.TIME,
        mode=DeviceModes.AUTO,
        audio=DeviceAudioState(available=True, volume=50),
        bluetooth=DeviceBluetoothState(available=False),  # no Bluetooth hardware
        display=DeviceDisplayState(
            on=True,
            width=37,
            height=8,
            type=DisplayType.MONOCHROME,
            brightness=50,
            brightness_mode=BrightnessMode.AUTO,
            brightness_range=IntRange(min=0, max=100),
            brightness_limit=IntRange(min=0, max=100),
        ),
        wifi=DeviceWiFiState(
            available=True,
            active=True,
            encryption="WPA2",
            netmask=IPv4Address("255.255.255.0"),
            ip_address_mode="dhcp",
            ipv4=IPv4Address("192.168.1.100"),
            mac="11:22:33:44:55:66",
            signal_strength=75,
            ssid="TestNet",
        ),
    )

    assert not desc.available(unavailable_state)


def test_display_on_switch_unavailable_when_display_on_is_none(
    device_state: DeviceState,
) -> None:
    """display_on switch is unavailable when display.on is None."""
    desc = next(s for s in SWITCHES if s.key == "display_on")
    none_display_state = DeviceState(
        cloud_id=1,
        name="LaMetric TIME",
        serial_number="SA0000000001",
        os_version=AwesomeVersion("2.3.0"),
        model=DeviceModels.TIME,
        mode=DeviceModes.AUTO,
        audio=DeviceAudioState(available=True, volume=50),
        bluetooth=DeviceBluetoothState(available=True),
        display=DeviceDisplayState(
            on=None,
            width=37,
            height=8,
            type=DisplayType.MONOCHROME,
            brightness=50,
            brightness_mode=BrightnessMode.AUTO,
            brightness_range=IntRange(min=0, max=100),
            brightness_limit=IntRange(min=0, max=100),
        ),
        wifi=DeviceWiFiState(
            available=True,
            active=True,
            encryption="WPA2",
            netmask=IPv4Address("255.255.255.0"),
            ip_address_mode="dhcp",
            ipv4=IPv4Address("192.168.1.100"),
            mac="11:22:33:44:55:66",
            signal_strength=75,
            ssid="TestNet",
        ),
    )

    assert not desc.available(none_display_state)


def test_turn_on_calls_set_bluetooth_true(coordinator: MagicMock) -> None:
    """async_turn_on calls set_state with active=True on the device."""
    desc = _bluetooth_description()
    coordinator.device.set_bluetooth = AsyncMock()

    entity = LaMetricSwitchEntity(coordinator=coordinator, description=desc)

    asyncio.run(entity.async_turn_on())

    coordinator.device.set_bluetooth.assert_awaited_once_with(active=True)


def test_turn_off_calls_set_bluetooth_false(coordinator: MagicMock) -> None:
    """async_turn_off calls set_state with active=False on the device."""
    desc = _bluetooth_description()
    coordinator.device.set_bluetooth = AsyncMock()

    entity = LaMetricSwitchEntity(coordinator=coordinator, description=desc)

    asyncio.run(entity.async_turn_off())

    coordinator.device.set_bluetooth.assert_awaited_once_with(active=False)


def test_setup_entry_adds_available_switches(coordinator: MagicMock) -> None:
    """async_setup_entry adds switches for descriptions where available() is True."""
    import asyncio
    from unittest.mock import MagicMock

    from custom_components.lametric_hass_local.switch import async_setup_entry

    config_entry = MagicMock()
    config_entry.runtime_data = coordinator

    collected: list = []
    asyncio.run(async_setup_entry(MagicMock(), config_entry, collected.extend))  # type: ignore[arg-type]
    # bluetooth is available in the default fixture
    assert len(collected) >= 1


def test_setup_entry_cleans_up_stale_switches_excluding_unavailable_ones(
    coordinator: MagicMock,
) -> None:
    """Stale-entity cleanup should exclude switches hidden by the model check."""
    from unittest.mock import patch

    from homeassistant.const import Platform

    from custom_components.lametric_hass_local.switch import async_setup_entry

    coordinator.data.model = DeviceModels.SKY
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator
    serial = coordinator.data.serial_number

    with patch(
        "custom_components.lametric_hass_local.switch.async_cleanup_stale_entities"
    ) as mock_cleanup:
        asyncio.run(async_setup_entry(MagicMock(), config_entry, MagicMock()))

    mock_cleanup.assert_called_once()
    args = mock_cleanup.call_args.args
    assert args[2] == Platform.SWITCH
    # display_on is unavailable for SKY, so it must be excluded from the known set
    assert f"{serial}-display_on" not in args[3]
    assert f"{serial}-bluetooth_active" in args[3]
    assert f"{serial}-autoupdate" in args[3]


# ── LaMetricPrivateSwitchEntity (Private API) ────────────────────────────────


def _autoupdate_description():
    from custom_components.lametric_hass_local.switch import PRIVATE_SWITCHES

    return next(s for s in PRIVATE_SWITCHES if s.key == "autoupdate")


def test_private_switch_is_on_reflects_autoupdate_enabled(
    coordinator: MagicMock,
) -> None:
    """is_on mirrors PrivateDeviceData.autoupdate_enabled."""
    from custom_components.lametric_hass_local.coordinator import PrivateDeviceData
    from custom_components.lametric_hass_local.switch import LaMetricPrivateSwitchEntity

    coordinator.private_data = PrivateDeviceData(
        autoupdate_enabled=True,
        language=None,
        region=None,
        language_options=[],
        region_options=[],
        scroll_type=None,
        scroll_type_options=[],
    )
    entity = LaMetricPrivateSwitchEntity(
        coordinator=coordinator, description=_autoupdate_description()
    )

    assert entity.is_on is True


def test_private_switch_unavailable_when_private_data_is_none(
    coordinator: MagicMock,
) -> None:
    """available() is False when the Private API has not reported data."""
    from custom_components.lametric_hass_local.switch import LaMetricPrivateSwitchEntity

    coordinator.private_data = None
    entity = LaMetricPrivateSwitchEntity(
        coordinator=coordinator, description=_autoupdate_description()
    )

    assert entity.available is False


def test_private_switch_unavailable_when_field_is_none(coordinator: MagicMock) -> None:
    """available() is False when the Private API reported no value for this field."""
    from custom_components.lametric_hass_local.coordinator import PrivateDeviceData
    from custom_components.lametric_hass_local.switch import LaMetricPrivateSwitchEntity

    coordinator.private_data = PrivateDeviceData(
        autoupdate_enabled=None,
        language=None,
        region=None,
        language_options=[],
        region_options=[],
        scroll_type=None,
        scroll_type_options=[],
    )
    entity = LaMetricPrivateSwitchEntity(
        coordinator=coordinator, description=_autoupdate_description()
    )

    assert entity.available is False


def test_private_switch_turn_on_calls_set_autoupdate_true(
    coordinator: MagicMock,
) -> None:
    """async_turn_on calls private_device.set_autoupdate(True)."""
    from custom_components.lametric_hass_local.switch import LaMetricPrivateSwitchEntity

    coordinator.private_device.set_autoupdate = AsyncMock()
    entity = LaMetricPrivateSwitchEntity(
        coordinator=coordinator, description=_autoupdate_description()
    )

    asyncio.run(entity.async_turn_on())

    coordinator.private_device.set_autoupdate.assert_awaited_once_with(True)


def test_private_switch_turn_off_calls_set_autoupdate_false(
    coordinator: MagicMock,
) -> None:
    """async_turn_off calls private_device.set_autoupdate(False)."""
    from custom_components.lametric_hass_local.switch import LaMetricPrivateSwitchEntity

    coordinator.private_device.set_autoupdate = AsyncMock()
    entity = LaMetricPrivateSwitchEntity(
        coordinator=coordinator, description=_autoupdate_description()
    )

    asyncio.run(entity.async_turn_off())

    coordinator.private_device.set_autoupdate.assert_awaited_once_with(False)


def test_setup_entry_always_adds_private_switches(coordinator: MagicMock) -> None:
    """async_setup_entry adds Private-API switches regardless of device model."""
    from custom_components.lametric_hass_local.switch import (
        PRIVATE_SWITCHES,
        LaMetricPrivateSwitchEntity,
        async_setup_entry,
    )

    config_entry = MagicMock()
    config_entry.runtime_data = coordinator

    collected: list = []
    asyncio.run(async_setup_entry(MagicMock(), config_entry, collected.extend))  # type: ignore[arg-type]

    private_entities = [
        e for e in collected if isinstance(e, LaMetricPrivateSwitchEntity)
    ]
    assert len(private_entities) == len(PRIVATE_SWITCHES)
