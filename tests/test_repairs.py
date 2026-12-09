"""Tests for the LaMetric repair flows."""

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.repairs import FlowType
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lametric_hass_local.const import DOMAIN
from custom_components.lametric_hass_local.repairs import (
    HostUnreachableRepairFlow,
    InvalidApiKeyRepairFlow,
    PrivateApiNotPairedRepairFlow,
    async_create_fix_flow,
)


def _make_flow(flow_cls: type, entry_id: str = "entry-1") -> Any:
    """Build a repair flow instance bound to a fake hass and entry ID."""
    flow = flow_cls()
    flow.hass = MagicMock()
    flow.hass.config_entries.options.async_init = AsyncMock(
        return_value={"flow_id": "options-flow-1", "type": "form"}
    )
    flow.hass.config_entries.flow.async_init = AsyncMock(
        return_value={"flow_id": "config-flow-1", "type": "form"}
    )
    flow.hass.config_entries.flow.async_progress_by_handler = MagicMock(return_value=[])
    flow.data = {"entry_id": entry_id}
    return flow


def test_init_shows_confirm_form() -> None:
    """The first step should show a confirm form, not act immediately."""
    flow = _make_flow(PrivateApiNotPairedRepairFlow)

    result = asyncio.run(flow.async_step_init())

    assert cast(dict[str, Any], result)["step_id"] == "confirm"
    flow.hass.config_entries.options.async_init.assert_not_called()


def test_private_api_not_paired_hands_off_to_options_flow() -> None:
    """Confirming should start the options flow, which jumps into pairing."""
    flow = _make_flow(PrivateApiNotPairedRepairFlow, entry_id="entry-42")

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    flow.hass.config_entries.options.async_init.assert_awaited_once_with(
        "entry-42", data={"pair": True}
    )
    assert result["type"].value == "abort"
    assert result["reason"] == "pairing_started"
    assert result["next_flow"] == (FlowType.OPTIONS_FLOW, "options-flow-1")


def test_invalid_api_key_hands_off_to_reauth() -> None:
    """Confirming should start the config flow's reauth step."""
    flow = _make_flow(InvalidApiKeyRepairFlow, entry_id="entry-42")

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    flow.hass.config_entries.flow.async_init.assert_awaited_once_with(
        DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": "entry-42"}
    )
    assert result["reason"] == "reauth_started"
    assert result["next_flow"] == (FlowType.CONFIG_FLOW, "config-flow-1")


def test_host_unreachable_hands_off_to_reconfigure() -> None:
    """Confirming should start the config flow's reconfigure step."""
    flow = _make_flow(HostUnreachableRepairFlow, entry_id="entry-42")

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    flow.hass.config_entries.flow.async_init.assert_awaited_once_with(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": "entry-42"}
    )
    assert result["reason"] == "reconfigure_started"
    assert result["next_flow"] == (FlowType.CONFIG_FLOW, "config-flow-1")


def test_handoff_surfaces_abort_of_immediately_finished_target_flow() -> None:
    """A target flow that aborts at init must not be handed off to the user.

    Handing off to a flow that already finished raises UnknownFlow in HA's
    repairs machinery, which surfaced as 'Invalid flow specified' in the
    frontend and left the repair flow dangling.
    """
    flow = _make_flow(PrivateApiNotPairedRepairFlow, entry_id="entry-42")
    flow.hass.config_entries.options.async_init = AsyncMock(
        return_value={
            "flow_id": "options-flow-1",
            "type": FlowResultType.ABORT,
            "reason": "not_supported",
        }
    )

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    assert result["type"].value == "abort"
    assert result["reason"] == "not_supported"
    assert "next_flow" not in result


def test_handoff_falls_back_to_cannot_connect_without_target_reason() -> None:
    """An aborted target flow without a reason should map to cannot_connect."""
    flow = _make_flow(PrivateApiNotPairedRepairFlow, entry_id="entry-42")
    flow.hass.config_entries.options.async_init = AsyncMock(
        return_value={"flow_id": "options-flow-1", "type": FlowResultType.ABORT}
    )

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    assert result["reason"] == "cannot_connect"
    assert "next_flow" not in result


def test_invalid_api_key_reuses_in_progress_reauth_flow() -> None:
    """An already-running reauth flow should be reused, not duplicated."""
    flow = _make_flow(InvalidApiKeyRepairFlow, entry_id="entry-42")
    flow.hass.config_entries.flow.async_progress_by_handler = MagicMock(
        return_value=[{"flow_id": "existing-reauth-1"}]
    )

    result = cast(dict[str, Any], asyncio.run(flow.async_step_confirm({})))

    flow.hass.config_entries.flow.async_progress_by_handler.assert_called_once_with(
        DOMAIN, match_context={"source": SOURCE_REAUTH, "entry_id": "entry-42"}
    )
    flow.hass.config_entries.flow.async_init.assert_not_awaited()
    assert result["next_flow"] == (FlowType.CONFIG_FLOW, "existing-reauth-1")


# ── async_create_fix_flow dispatch ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("issue_id", "expected_type"),
    [
        ("private_api_not_paired_entry1", PrivateApiNotPairedRepairFlow),
        ("invalid_api_key_entry1", InvalidApiKeyRepairFlow),
        ("host_unreachable_entry1", HostUnreachableRepairFlow),
    ],
)
def test_async_create_fix_flow_dispatches_by_issue_id(
    issue_id: str, expected_type: type
) -> None:
    """The fix flow factory should return the flow matching the issue prefix."""
    result = asyncio.run(
        async_create_fix_flow(MagicMock(), issue_id, {"entry_id": "entry1"})
    )

    assert isinstance(result, expected_type)


def test_async_create_fix_flow_raises_for_unknown_issue() -> None:
    """An unrecognized issue ID should raise instead of silently misrouting."""
    with pytest.raises(ValueError, match="unknown_issue"):
        asyncio.run(
            async_create_fix_flow(
                MagicMock(), "unknown_issue_entry1", {"entry_id": "e"}
            )
        )
