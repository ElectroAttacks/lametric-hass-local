"""Tests for shared LaMetric entity helpers."""

from unittest.mock import MagicMock, patch

from custom_components.lametric_hass_local.entity import async_cleanup_stale_entities


def _make_registry_entry(*, domain: str, unique_id: str, entity_id: str) -> MagicMock:
    entry = MagicMock()
    entry.domain = domain
    entry.unique_id = unique_id
    entry.entity_id = entity_id
    return entry


def test_removes_only_stale_entries_of_the_given_domain() -> None:
    """Only registry entries in the target domain and missing from the known
    set should be removed - other domains and still-known IDs are untouched.
    """
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.entry_id = "entry1"
    registry = MagicMock()

    stale_switch = _make_registry_entry(
        domain="switch", unique_id="SERIAL-removed_switch", entity_id="switch.stale"
    )
    kept_switch = _make_registry_entry(
        domain="switch", unique_id="SERIAL-kept_switch", entity_id="switch.kept"
    )
    other_domain = _make_registry_entry(
        domain="select", unique_id="SERIAL-removed_switch", entity_id="select.other"
    )

    with (
        patch(
            "custom_components.lametric_hass_local.entity.er.async_get",
            return_value=registry,
        ),
        patch(
            "custom_components.lametric_hass_local.entity.er.async_entries_for_config_entry",
            return_value=[stale_switch, kept_switch, other_domain],
        ),
    ):
        async_cleanup_stale_entities(
            hass, config_entry, "switch", {"SERIAL-kept_switch"}
        )

    registry.async_remove.assert_called_once_with("switch.stale")


def test_no_removal_when_nothing_is_stale() -> None:
    """No registry entry should be removed when every entry is still known."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.entry_id = "entry1"
    registry = MagicMock()

    kept = _make_registry_entry(
        domain="select", unique_id="SERIAL-kept", entity_id="select.kept"
    )

    with (
        patch(
            "custom_components.lametric_hass_local.entity.er.async_get",
            return_value=registry,
        ),
        patch(
            "custom_components.lametric_hass_local.entity.er.async_entries_for_config_entry",
            return_value=[kept],
        ),
    ):
        async_cleanup_stale_entities(hass, config_entry, "select", {"SERIAL-kept"})

    registry.async_remove.assert_not_called()
