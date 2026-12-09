"""Tests for the LaMetric integration __init__.py setup functions."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.lametric_hass_local import (
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.lametric_hass_local.const import DOMAIN


def _make_hass() -> MagicMock:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return hass


def _make_config_entry(coordinator: MagicMock) -> MagicMock:
    entry = MagicMock()
    entry.runtime_data = coordinator
    return entry


# ── async_setup ────────────────────────────────────────────────────────────────


def test_async_setup_returns_true() -> None:
    """async_setup always returns True (config-entry only integration)."""
    hass = _make_hass()

    with patch(
        "custom_components.lametric_hass_local.async_setup_services"
    ) as mock_services:
        result = asyncio.run(async_setup(hass, {}))

    assert result is True
    mock_services.assert_called_once_with(hass)


# ── async_setup_entry ──────────────────────────────────────────────────────────


def test_async_setup_entry_returns_true(coordinator: MagicMock) -> None:
    """async_setup_entry returns True on success."""
    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with patch(
        "custom_components.lametric_hass_local.LaMetricCoordinator",
        return_value=coordinator,
    ):
        result = asyncio.run(async_setup_entry(hass, entry))

    assert result is True


def test_async_setup_entry_stores_coordinator(coordinator: MagicMock) -> None:
    """async_setup_entry assigns the coordinator to config_entry.runtime_data."""
    hass = _make_hass()
    entry = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with patch(
        "custom_components.lametric_hass_local.LaMetricCoordinator",
        return_value=coordinator,
    ):
        asyncio.run(async_setup_entry(hass, entry))

    assert entry.runtime_data is coordinator


def test_async_setup_entry_forwards_platforms(coordinator: MagicMock) -> None:
    """async_setup_entry forwards setup to all platforms."""
    from custom_components.lametric_hass_local.const import PLATFORMS

    hass = _make_hass()
    entry = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with patch(
        "custom_components.lametric_hass_local.LaMetricCoordinator",
        return_value=coordinator,
    ):
        asyncio.run(async_setup_entry(hass, entry))

    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        entry, PLATFORMS
    )


# ── async_unload_entry ────────────────────────────────────────────────────────


def test_async_unload_entry_returns_true_on_success(
    coordinator: MagicMock,
) -> None:
    """async_unload_entry returns True when platform unloading succeeds."""
    hass = _make_hass()
    entry = _make_config_entry(coordinator)

    with patch(
        "custom_components.lametric_hass_local.notify_async_reload",
        new_callable=AsyncMock,
    ):
        result = asyncio.run(async_unload_entry(hass, entry))

    assert result is True


def test_async_unload_entry_reloads_notify_on_success(
    coordinator: MagicMock,
) -> None:
    """async_unload_entry calls notify_async_reload after successful unload."""
    hass = _make_hass()
    entry = _make_config_entry(coordinator)

    with patch(
        "custom_components.lametric_hass_local.notify_async_reload",
        new_callable=AsyncMock,
    ) as mock_reload:
        asyncio.run(async_unload_entry(hass, entry))

    mock_reload.assert_awaited_once_with(hass, DOMAIN)


def test_async_unload_entry_skips_reload_on_failure(
    coordinator: MagicMock,
) -> None:
    """async_unload_entry does NOT call notify_async_reload if unloading fails."""
    hass = _make_hass()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)
    entry = _make_config_entry(coordinator)

    with patch(
        "custom_components.lametric_hass_local.notify_async_reload",
        new_callable=AsyncMock,
    ) as mock_reload:
        result = asyncio.run(async_unload_entry(hass, entry))

    assert result is False
    mock_reload.assert_not_awaited()


# ── pairing issue ──────────────────────────────────────────────────────────────


def test_async_setup_entry_deletes_issue_when_already_paired(
    coordinator: MagicMock,
) -> None:
    """A device with stored Private API credentials should clear the issue."""
    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    entry.data = {"private_key": "paired-key"}
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with (
        patch(
            "custom_components.lametric_hass_local.LaMetricCoordinator",
            return_value=coordinator,
        ),
        patch("custom_components.lametric_hass_local.ir") as mock_ir,
    ):
        asyncio.run(async_setup_entry(hass, entry))

    mock_ir.async_delete_issue.assert_called_once_with(
        hass, DOMAIN, f"private_api_not_paired_{entry.entry_id}"
    )
    mock_ir.async_create_issue.assert_not_called()


def test_async_setup_entry_creates_issue_when_not_paired(
    coordinator: MagicMock,
) -> None:
    """A device without stored Private API credentials should raise the issue."""
    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    entry.data = {}
    coordinator.private_auth_failed = True
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with (
        patch(
            "custom_components.lametric_hass_local.LaMetricCoordinator",
            return_value=coordinator,
        ),
        patch("custom_components.lametric_hass_local.ir") as mock_ir,
    ):
        asyncio.run(async_setup_entry(hass, entry))

    mock_ir.async_delete_issue.assert_not_called()
    mock_ir.async_create_issue.assert_called_once()
    _, kwargs = mock_ir.async_create_issue.call_args
    assert kwargs["translation_key"] == "private_api_not_paired"
    assert kwargs["is_fixable"] is True
    assert kwargs["data"] == {"entry_id": entry.entry_id}
    assert mock_ir.async_create_issue.call_args.args[2] == (
        f"private_api_not_paired_{entry.entry_id}"
    )


def test_async_setup_entry_does_not_prompt_if_device_key_works(
    coordinator: MagicMock,
) -> None:
    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    entry.data = {}
    coordinator.private_auth_failed = False
    coordinator.async_config_entry_first_refresh = AsyncMock()
    with (
        patch(
            "custom_components.lametric_hass_local.LaMetricCoordinator",
            return_value=coordinator,
        ),
        patch("custom_components.lametric_hass_local.ir") as mock_ir,
    ):
        asyncio.run(async_setup_entry(hass, entry))
    mock_ir.async_create_issue.assert_not_called()
    mock_ir.async_delete_issue.assert_called_once()


def test_async_setup_entry_keeps_issue_when_paired_credentials_are_rejected(
    coordinator: MagicMock,
) -> None:
    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    entry.data = {"private_key": "expired"}
    coordinator.private_auth_failed = True
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with (
        patch(
            "custom_components.lametric_hass_local.LaMetricCoordinator",
            return_value=coordinator,
        ),
        patch("custom_components.lametric_hass_local.ir") as mock_ir,
    ):
        asyncio.run(async_setup_entry(hass, entry))
    mock_ir.async_create_issue.assert_called_once()
    mock_ir.async_delete_issue.assert_not_called()


def test_async_setup_entry_skips_issue_for_legacy_time(
    coordinator: MagicMock,
) -> None:
    """The legacy TIME (LM ...) can never pair the Private API - no issue."""
    from dataclasses import replace as dc_replace

    from lametric import DeviceModels

    hass = _make_hass()
    entry = _make_config_entry(coordinator)
    entry.data = {}
    coordinator.data = dc_replace(coordinator.data, model=DeviceModels.LEGACY_TIME)
    coordinator.async_config_entry_first_refresh = AsyncMock()

    with (
        patch(
            "custom_components.lametric_hass_local.LaMetricCoordinator",
            return_value=coordinator,
        ),
        patch("custom_components.lametric_hass_local.ir") as mock_ir,
    ):
        asyncio.run(async_setup_entry(hass, entry))

    mock_ir.async_create_issue.assert_not_called()
    mock_ir.async_delete_issue.assert_called_once_with(
        hass, DOMAIN, f"private_api_not_paired_{entry.entry_id}"
    )
