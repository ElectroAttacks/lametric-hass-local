"""Repair flows for the LaMetric integration.

Each fixable issue only asks the user to confirm, then hands off to the
config or options flow that actually resolves it - there is no duplicated
pairing/reauth/reconfigure logic here.
"""

from __future__ import annotations

from typing import Any

import probatio as vol
from homeassistant.components.repairs import FlowType, RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
from homeassistant.core import HomeAssistant

from .const import (
    DOMAIN,
    ISSUE_HOST_UNREACHABLE,
    ISSUE_INVALID_API_KEY,
    ISSUE_PRIVATE_API_NOT_PAIRED,
)


class _HandoffRepairFlow(RepairsFlow):
    """Confirm a fix, then redirect into the config/options flow that applies it."""

    _abort_reason: str

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Start the fix."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Ask the user to confirm, then redirect to the flow that fixes it."""
        if user_input is None:
            return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}))

        flow_type, flow_id = await self._async_start_target_flow()

        # Aborting keeps the issue until the reload after the target flow
        # succeeds removes it (coordinator success, or the pairing step).
        return self.async_abort(
            reason=self._abort_reason, next_flow=(flow_type, flow_id)
        )

    @property
    def _entry_id(self) -> str:
        """Return the config entry ID the issue was raised for."""
        return str((self.data or {})["entry_id"])

    async def _async_start_target_flow(self) -> tuple[FlowType, str]:
        """Start the flow that resolves this issue and return its identity."""
        raise NotImplementedError


class PrivateApiNotPairedRepairFlow(_HandoffRepairFlow):
    """Hand off to the options flow to pair the undocumented Private API."""

    _abort_reason = "pairing_started"

    async def _async_start_target_flow(self) -> tuple[FlowType, str]:
        """Start the options flow, which jumps straight into pairing."""
        result = await self.hass.config_entries.options.async_init(self._entry_id)
        return FlowType.OPTIONS_FLOW, result["flow_id"]


class InvalidApiKeyRepairFlow(_HandoffRepairFlow):
    """Hand off to the standard reauthentication flow."""

    _abort_reason = "reauth_started"

    async def _async_start_target_flow(self) -> tuple[FlowType, str]:
        """Start the config flow's reauth step for the affected entry."""
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": self._entry_id}
        )
        return FlowType.CONFIG_FLOW, result["flow_id"]


class HostUnreachableRepairFlow(_HandoffRepairFlow):
    """Hand off to the reconfigure flow so the user can update the host."""

    _abort_reason = "reconfigure_started"

    async def _async_start_target_flow(self) -> tuple[FlowType, str]:
        """Start the config flow's reconfigure step for the affected entry."""
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": self._entry_id}
        )
        return FlowType.CONFIG_FLOW, result["flow_id"]


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the fix flow matching one of this integration's repair issues."""

    if issue_id.startswith(f"{ISSUE_PRIVATE_API_NOT_PAIRED}_"):
        return PrivateApiNotPairedRepairFlow()
    if issue_id.startswith(f"{ISSUE_INVALID_API_KEY}_"):
        return InvalidApiKeyRepairFlow()
    if issue_id.startswith(f"{ISSUE_HOST_UNREACHABLE}_"):
        return HostUnreachableRepairFlow()

    raise ValueError(f"No fix flow registered for issue '{issue_id}'")
