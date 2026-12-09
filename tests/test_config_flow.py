"""Tests for the LaMetric config flow."""

import asyncio
from ipaddress import IPv4Address
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_MAC
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.ssdp import (
    ATTR_UPNP_FRIENDLY_NAME,
    ATTR_UPNP_SERIAL,
    SsdpServiceInfo,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from lametric import LaMetricConnectionError

from custom_components.lametric_hass_local.config_flow import LaMetricConfigFlowHandler
from custom_components.lametric_hass_local.const import DEVICES_URL


class _FakeState:
    """Minimal device state used by config-flow tests."""

    def __init__(
        self,
        *,
        serial_number: str = "SA1234567890",
        name: str = "Kitchen LaMetric",
        mac: str = "11:22:33:44:55:66",
    ) -> None:
        self.serial_number = serial_number
        self.name = name
        self.wifi = MagicMock(mac=mac)


class _FakeDevice:
    """Minimal fake LaMetric device client for config-flow tests."""

    def __init__(self, host: str, api_key: str, state: _FakeState) -> None:
        self.host = host
        self.api_key = api_key
        self._state = state
        self.send_notification = AsyncMock()

    @property
    def state(self):
        async def _state_coro() -> _FakeState:
            return self._state

        return _state_coro()


def _make_flow(*, source: str = "user") -> LaMetricConfigFlowHandler:
    """Create a flow instance with the minimum Home Assistant mocks."""
    flow = LaMetricConfigFlowHandler()
    flow.hass = MagicMock()
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = MagicMock(return_value="reload-task")
    flow.hass.async_create_task = MagicMock()
    object.__setattr__(flow, "context", {"source": source})
    return flow


def _make_ssdp_info(
    *,
    location: str | None = "http://192.168.1.20:8080/device",
    serial: str | None = "SA1234567890",
    friendly_name: str = "Kitchen LaMetric",
) -> SsdpServiceInfo:
    """Build an SSDP discovery payload."""
    upnp: dict[str, Any] = {ATTR_UPNP_FRIENDLY_NAME: friendly_name}
    if serial is not None:
        upnp[ATTR_UPNP_SERIAL] = serial

    return SsdpServiceInfo(
        ssdp_usn="uuid:lametric::upnp:rootdevice",
        ssdp_st="urn:schemas-upnp-org:device:LaMetric:1",
        upnp=upnp,
        ssdp_location=location,
    )


def _make_zeroconf_info(
    *,
    host: str = "lametric.local.",
    name: str = "Kitchen._lametric-api._tcp.local.",
    ip_address: str = "192.168.1.20",
) -> ZeroconfServiceInfo:
    """Build a Zeroconf discovery payload."""
    ip = IPv4Address(ip_address)
    return ZeroconfServiceInfo(
        ip_address=ip,
        ip_addresses=[ip],
        port=8080,
        hostname=host,
        type="_lametric-api._tcp.local.",
        name=name,
        properties={},
    )


def _schema_fields(result: Any) -> set[str]:
    """Extract field names from a shown form schema."""
    result_dict = cast(dict[str, Any], result)
    return {key.schema for key in result_dict["data_schema"].schema}


def test_is_matching_requires_same_discovered_host() -> None:
    """Only flows for the same discovered host should match."""
    first = _make_flow()
    second = _make_flow()

    first.discovered = True
    first.discovered_host = "192.168.1.20"
    second.discovered = True
    second.discovered_host = "192.168.1.20"

    assert first.is_matching(second) is True

    first.discovered_host = "192.168.1.21"
    assert first.is_matching(second) is False

    first.discovered = False
    assert first.is_matching(second) is False


def test_user_step_routes_directly_to_manual() -> None:
    """User initiated setup should immediately show the manual step."""
    flow = _make_flow()
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(flow.async_step_user({CONF_HOST: "192.168.1.20"}))

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    mock_manual_step.assert_awaited_once_with({CONF_HOST: "192.168.1.20"})


def test_reauth_routes_directly_to_manual() -> None:
    """Reauthentication should jump straight to the manual step."""
    flow = _make_flow(source=SOURCE_REAUTH)
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(flow.async_step_reauth({CONF_HOST: "192.168.1.20"}))

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    mock_manual_step.assert_awaited_once_with()


def test_dhcp_updates_existing_entry_and_aborts() -> None:
    """DHCP discovery should update the host for an already configured device."""
    flow = _make_flow()
    existing_entry = MagicMock()
    existing_entry.data = {
        CONF_MAC: "AA:BB:CC:DD:EE:FF",
        CONF_HOST: "192.168.1.10",
    }
    existing_entry.entry_id = "entry-1"
    cast(Any, flow)._async_current_entries = MagicMock(return_value=[existing_entry])

    result = asyncio.run(
        flow.async_step_dhcp(
            DhcpServiceInfo(
                ip="192.168.1.55",
                hostname="lametric-time",
                macaddress="aabbccddeeff",
            )
        )
    )

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] is FlowResultType.ABORT
    assert result_dict["reason"] == "already_configured"
    cast(Any, flow.hass.config_entries.async_update_entry).assert_called_once_with(
        existing_entry,
        data={CONF_MAC: "AA:BB:CC:DD:EE:FF", CONF_HOST: "192.168.1.55"},
    )
    cast(Any, flow.hass.config_entries.async_reload).assert_called_once_with("entry-1")
    cast(Any, flow.hass.async_create_task).assert_called_once()


def test_dhcp_with_an_unchanged_address_does_not_reload_the_entry() -> None:
    flow = _make_flow()
    existing_entry = MagicMock()
    existing_entry.data = {CONF_MAC: "AA:BB:CC:DD:EE:FF", CONF_HOST: "192.168.1.55"}
    cast(Any, flow)._async_current_entries = MagicMock(return_value=[existing_entry])

    result = asyncio.run(
        flow.async_step_dhcp(
            DhcpServiceInfo(
                ip="192.168.1.55", hostname="lametric-time", macaddress="aabbccddeeff"
            )
        )
    )

    assert cast(dict[str, Any], result)["reason"] == "already_configured"
    cast(Any, flow.hass.config_entries.async_update_entry).assert_not_called()
    cast(Any, flow.hass.config_entries.async_reload).assert_not_called()


def test_dhcp_discovery_routes_to_manual_and_stores_host() -> None:
    """New DHCP discoveries should store host metadata and continue in manual."""
    flow = _make_flow()
    cast(Any, flow)._async_current_entries = MagicMock(return_value=[])
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(
        flow.async_step_dhcp(
            DhcpServiceInfo(
                ip="192.168.1.55",
                hostname="lametric-time",
                macaddress="aabbccddeeff",
            )
        )
    )

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    assert flow.discovered is True
    assert flow.discovered_host == "192.168.1.55"
    assert flow.discovered_name == "lametric-time"
    mock_manual_step.assert_awaited_once_with()


def test_ssdp_aborts_for_invalid_discovery_payload() -> None:
    """SSDP discovery should reject missing host or serial data."""
    flow = _make_flow()

    missing_host = cast(
        dict[str, Any],
        asyncio.run(flow.async_step_ssdp(_make_ssdp_info(location=None))),
    )
    missing_serial = cast(
        dict[str, Any],
        asyncio.run(flow.async_step_ssdp(_make_ssdp_info(serial=None))),
    )

    assert missing_host["type"] is FlowResultType.ABORT
    assert missing_host["reason"] == "invalid_discovery_info"
    assert missing_serial["type"] is FlowResultType.ABORT
    assert missing_serial["reason"] == "invalid_discovery_info"


def test_ssdp_aborts_for_link_local_host() -> None:
    """SSDP discovery should reject link-local addresses."""
    flow = _make_flow()

    result = cast(
        dict[str, Any],
        asyncio.run(
            flow.async_step_ssdp(
                _make_ssdp_info(location="http://169.254.10.5:8080/device")
            )
        ),
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "link_local_not_supported"


def test_ssdp_sets_discovery_context_and_routes_to_manual() -> None:
    """Valid SSDP discovery should populate flow state and continue."""
    flow = _make_flow()
    cast(Any, flow).async_set_unique_id = AsyncMock()
    cast(Any, flow)._abort_if_unique_id_configured = MagicMock()
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(flow.async_step_ssdp(_make_ssdp_info()))

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    cast(Any, flow).async_set_unique_id.assert_awaited_once_with("SA1234567890")
    cast(Any, flow)._abort_if_unique_id_configured.assert_called_once_with(
        updates={CONF_HOST: "192.168.1.20"}
    )
    context = cast(dict[str, Any], flow.context)
    assert context["title_placeholders"] == {"name": "Kitchen LaMetric"}
    assert context["configuration_url"] == "https://developer.lametric.com"
    assert flow.discovered is True
    assert flow.discovered_host == "192.168.1.20"
    assert flow.discovered_name == "Kitchen LaMetric"
    mock_manual_step.assert_awaited_once_with()


def test_zeroconf_aborts_for_link_local_address() -> None:
    """Zeroconf discovery should reject link-local addresses."""
    flow = _make_flow()

    result = cast(
        dict[str, Any],
        asyncio.run(
            flow.async_step_zeroconf(_make_zeroconf_info(ip_address="169.254.10.5"))
        ),
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "link_local_address"


def test_zeroconf_sets_discovery_context_and_routes_to_manual() -> None:
    """Valid Zeroconf discovery should populate flow state and continue."""
    flow = _make_flow()
    cast(Any, flow)._async_abort_entries_match = MagicMock()
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(flow.async_step_zeroconf(_make_zeroconf_info()))

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    cast(Any, flow)._async_abort_entries_match.assert_called_once_with(
        {CONF_HOST: "192.168.1.20"}
    )
    context = cast(dict[str, Any], flow.context)
    assert context["title_placeholders"] == {"name": "Kitchen"}
    assert context["configuration_url"] == "https://developer.lametric.com"
    assert flow.discovered is True
    assert flow.discovered_host == "192.168.1.20"
    assert flow.discovered_name == "Kitchen"
    mock_manual_step.assert_awaited_once_with()


def test_manual_form_requires_host_for_normal_setup() -> None:
    """Normal setup should ask for host and API key."""
    flow = _make_flow()

    result = asyncio.run(flow.async_step_manual())
    result_dict = cast(dict[str, Any], result)

    assert result_dict["type"] is FlowResultType.FORM
    assert result_dict["step_id"] == "manual"
    assert result_dict["description_placeholders"] == {"devices_url": DEVICES_URL}
    assert _schema_fields(result) == {CONF_HOST, CONF_API_KEY}


def test_manual_form_hides_host_for_discovered_device() -> None:
    """Discovered devices should only ask for the API key."""
    flow = _make_flow()
    flow.discovered = True
    flow.discovered_host = "192.168.1.55"

    result = asyncio.run(flow.async_step_manual())

    assert _schema_fields(result) == {CONF_API_KEY}


def test_manual_form_hides_host_for_reauth() -> None:
    """Reauth should only ask for a fresh API key."""
    flow = _make_flow(source=SOURCE_REAUTH)

    result = asyncio.run(flow.async_step_manual())

    assert _schema_fields(result) == {CONF_API_KEY}


def test_manual_submit_uses_user_supplied_host() -> None:
    """Normal manual setup should validate against the submitted host."""
    flow = _make_flow()
    mock_create_entry = AsyncMock(return_value={"type": "create_entry"})
    cast(Any, flow)._async_step_create_entry = mock_create_entry

    result = asyncio.run(
        flow.async_step_manual({CONF_HOST: "192.168.1.55", CONF_API_KEY: "secret"})
    )

    assert cast(dict[str, Any], result) == {"type": "create_entry"}
    mock_create_entry.assert_awaited_once_with("192.168.1.55", "secret")


def test_manual_submit_uses_discovered_host() -> None:
    """Discovered setup should ignore host input and use the discovered host."""
    flow = _make_flow()
    flow.discovered = True
    flow.discovered_host = "192.168.1.77"
    mock_create_entry = AsyncMock(return_value={"type": "create_entry"})
    cast(Any, flow)._async_step_create_entry = mock_create_entry

    result = asyncio.run(flow.async_step_manual({CONF_API_KEY: "secret"}))

    assert cast(dict[str, Any], result) == {"type": "create_entry"}
    mock_create_entry.assert_awaited_once_with("192.168.1.77", "secret")


def test_manual_submit_uses_reauth_entry_host() -> None:
    """Reauth should validate using the existing entry host."""
    flow = _make_flow(source=SOURCE_REAUTH)
    reauth_entry = MagicMock()
    reauth_entry.data = {CONF_HOST: "192.168.1.88"}
    cast(Any, flow)._get_reauth_entry = MagicMock(return_value=reauth_entry)
    mock_create_entry = AsyncMock(return_value={"type": "create_entry"})
    cast(Any, flow)._async_step_create_entry = mock_create_entry

    result = asyncio.run(flow.async_step_manual({CONF_API_KEY: "secret"}))

    assert cast(dict[str, Any], result) == {"type": "create_entry"}
    mock_create_entry.assert_awaited_once_with("192.168.1.88", "secret")


def test_manual_submit_sets_cannot_connect_on_connection_error() -> None:
    """Connection errors should be mapped to the cannot_connect form error."""
    flow = _make_flow()
    cast(Any, flow)._async_step_create_entry = AsyncMock(
        side_effect=LaMetricConnectionError("boom")
    )

    result = cast(
        dict[str, Any],
        asyncio.run(
            flow.async_step_manual({CONF_HOST: "192.168.1.55", CONF_API_KEY: "secret"})
        ),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


def test_manual_submit_sets_unknown_on_unexpected_error() -> None:
    """Unexpected errors should be mapped to the unknown form error."""
    flow = _make_flow()
    cast(Any, flow)._async_step_create_entry = AsyncMock(
        side_effect=RuntimeError("boom")
    )

    result = cast(
        dict[str, Any],
        asyncio.run(
            flow.async_step_manual({CONF_HOST: "192.168.1.55", CONF_API_KEY: "secret"})
        ),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


def test_manual_submit_reraises_abort_flow() -> None:
    """AbortFlow should not be swallowed by the manual submit step."""
    flow = _make_flow()
    cast(Any, flow)._async_step_create_entry = AsyncMock(side_effect=AbortFlow("stop"))

    with pytest.raises(AbortFlow, match="stop"):
        asyncio.run(
            flow.async_step_manual({CONF_HOST: "192.168.1.55", CONF_API_KEY: "secret"})
        )


def test_create_entry_creates_new_config_entry() -> None:
    """Fresh setup should set the unique ID and create an entry."""
    flow = _make_flow()
    device_state = _FakeState()
    fake_device = _FakeDevice("192.168.1.55", "secret", device_state)
    cast(Any, flow).async_set_unique_id = AsyncMock()
    cast(Any, flow)._abort_if_unique_id_configured = MagicMock()
    cast(Any, flow).async_create_entry = MagicMock(
        return_value={"type": "create_entry"}
    )

    with (
        patch(
            "custom_components.lametric_hass_local.config_flow.LaMetricDevice",
            return_value=fake_device,
        ) as mock_device_cls,
        patch(
            "custom_components.lametric_hass_local.config_flow.async_get_clientsession",
            return_value="session",
        ),
    ):
        result = asyncio.run(
            cast(Any, flow)._async_step_create_entry("192.168.1.55", "secret")
        )

    assert cast(dict[str, Any], result) == {"type": "create_entry"}
    mock_device_cls.assert_called_once_with(
        host="192.168.1.55", api_key="secret", session="session"
    )
    cast(Any, flow).async_set_unique_id.assert_awaited_once_with(
        device_state.serial_number, raise_on_progress=False
    )
    cast(Any, flow)._abort_if_unique_id_configured.assert_called_once_with(
        updates={CONF_HOST: "192.168.1.55", CONF_API_KEY: "secret"}
    )
    fake_device.send_notification.assert_awaited_once()
    cast(Any, flow).async_create_entry.assert_called_once_with(
        title=device_state.name,
        data={
            CONF_API_KEY: "secret",
            CONF_HOST: "192.168.1.55",
            CONF_MAC: device_state.wifi.mac,
        },
    )


def test_create_entry_updates_existing_entry_during_reauth() -> None:
    """Reauth should update the existing entry instead of creating a new one."""
    flow = _make_flow(source=SOURCE_REAUTH)
    device_state = _FakeState()
    fake_device = _FakeDevice("192.168.1.55", "new-secret", device_state)
    reauth_entry = MagicMock()
    cast(Any, flow)._get_reauth_entry = MagicMock(return_value=reauth_entry)
    cast(Any, flow).async_update_reload_and_abort = MagicMock(
        return_value={"type": "abort", "reason": "reauth_successful"}
    )
    cast(Any, flow).async_set_unique_id = AsyncMock()
    cast(Any, flow)._abort_if_unique_id_configured = MagicMock()

    with (
        patch(
            "custom_components.lametric_hass_local.config_flow.LaMetricDevice",
            return_value=fake_device,
        ),
        patch(
            "custom_components.lametric_hass_local.config_flow.async_get_clientsession",
            return_value="session",
        ),
    ):
        result = asyncio.run(
            cast(Any, flow)._async_step_create_entry("192.168.1.55", "new-secret")
        )

    assert cast(dict[str, Any], result) == {
        "type": "abort",
        "reason": "reauth_successful",
    }
    cast(Any, flow).async_set_unique_id.assert_not_awaited()
    cast(Any, flow)._abort_if_unique_id_configured.assert_not_called()
    fake_device.send_notification.assert_awaited_once()
    cast(Any, flow).async_update_reload_and_abort.assert_called_once_with(
        reauth_entry,
        data_updates={CONF_HOST: "192.168.1.55", CONF_API_KEY: "new-secret"},
    )


# ── Reconfigure flow ──────────────────────────────────────────────────────────


def test_reconfigure_routes_directly_to_manual() -> None:
    """Reconfigure should jump straight to the manual step."""
    flow = _make_flow(source=SOURCE_RECONFIGURE)
    mock_manual_step = AsyncMock(return_value={"type": "form", "step_id": "manual"})
    cast(Any, flow).async_step_manual = mock_manual_step

    result = asyncio.run(flow.async_step_reconfigure())

    assert cast(dict[str, Any], result) == {"type": "form", "step_id": "manual"}
    mock_manual_step.assert_awaited_once_with()


def test_manual_form_shows_host_for_reconfigure() -> None:
    """Unlike reauth, reconfigure should also ask for (and prefill) the host."""
    flow = _make_flow(source=SOURCE_RECONFIGURE)
    reconfigure_entry = MagicMock()
    reconfigure_entry.data = {CONF_HOST: "192.168.1.99"}
    cast(Any, flow)._get_reconfigure_entry = MagicMock(return_value=reconfigure_entry)

    result = asyncio.run(flow.async_step_manual())

    assert _schema_fields(result) == {CONF_HOST, CONF_API_KEY}

    result_dict = cast(dict[str, Any], result)
    (host_key,) = [
        key for key in result_dict["data_schema"].schema if key.schema == CONF_HOST
    ]
    assert host_key.description == {"suggested_value": "192.168.1.99"}


def test_manual_submit_uses_user_supplied_host_for_reconfigure() -> None:
    """Reconfigure should validate using the newly submitted host, not the old one."""
    flow = _make_flow(source=SOURCE_RECONFIGURE)
    mock_create_entry = AsyncMock(return_value={"type": "create_entry"})
    cast(Any, flow)._async_step_create_entry = mock_create_entry

    result = asyncio.run(
        flow.async_step_manual({CONF_HOST: "192.168.1.100", CONF_API_KEY: "secret"})
    )

    assert cast(dict[str, Any], result) == {"type": "create_entry"}
    mock_create_entry.assert_awaited_once_with("192.168.1.100", "secret")


def test_create_entry_updates_existing_entry_during_reconfigure() -> None:
    """Reconfigure should update the existing entry, keeping its unique ID."""
    flow = _make_flow(source=SOURCE_RECONFIGURE)
    device_state = _FakeState()
    fake_device = _FakeDevice("192.168.1.100", "new-secret", device_state)
    reconfigure_entry = MagicMock()
    cast(Any, flow)._get_reconfigure_entry = MagicMock(return_value=reconfigure_entry)
    cast(Any, flow).async_update_reload_and_abort = MagicMock(
        return_value={"type": "abort", "reason": "reconfigure_successful"}
    )
    cast(Any, flow).async_set_unique_id = AsyncMock()
    cast(Any, flow)._abort_if_unique_id_mismatch = MagicMock()

    with (
        patch(
            "custom_components.lametric_hass_local.config_flow.LaMetricDevice",
            return_value=fake_device,
        ),
        patch(
            "custom_components.lametric_hass_local.config_flow.async_get_clientsession",
            return_value="session",
        ),
    ):
        result = asyncio.run(
            cast(Any, flow)._async_step_create_entry("192.168.1.100", "new-secret")
        )

    assert cast(dict[str, Any], result) == {
        "type": "abort",
        "reason": "reconfigure_successful",
    }
    cast(Any, flow).async_set_unique_id.assert_awaited_once_with(
        device_state.serial_number, raise_on_progress=False
    )
    cast(Any, flow)._abort_if_unique_id_mismatch.assert_called_once_with()
    fake_device.send_notification.assert_awaited_once()
    cast(Any, flow).async_update_reload_and_abort.assert_called_once_with(
        reconfigure_entry,
        data_updates={CONF_HOST: "192.168.1.100", CONF_API_KEY: "new-secret"},
    )


# ── LaMetricOptionsFlowHandler (Private API pairing) ─────────────────────────


def _make_options_flow(config_entry: MagicMock) -> tuple[Any, Any]:
    """Build an options flow instance bound to a fake config entry.

    ``config_entry`` is a property without a setter on the real HA base
    class, so it is patched onto the handler's class instead of the instance.
    """
    from custom_components.lametric_hass_local.config_flow import (
        LaMetricOptionsFlowHandler,
    )

    flow = LaMetricOptionsFlowHandler()
    flow.hass = MagicMock()
    # Create real asyncio tasks so the progress-step machinery (task.done(),
    # task.result()) behaves like it does against the real hass.
    flow.hass.async_create_task = MagicMock(
        side_effect=lambda coro, **_: asyncio.ensure_future(coro)
    )
    patcher = patch.object(
        LaMetricOptionsFlowHandler,
        "config_entry",
        new_callable=PropertyMock,
        return_value=config_entry,
    )
    patcher.start()
    return flow, patcher


def _make_options_config_entry(**data: Any) -> MagicMock:
    """Build a fake config entry with a mocked coordinator as runtime_data."""
    from homeassistant.config_entries import ConfigEntryState
    from lametric import DeviceModels

    config_entry = MagicMock()
    config_entry.data = data
    config_entry.state = ConfigEntryState.LOADED
    coordinator = MagicMock()
    coordinator.data.model = DeviceModels.TIME
    coordinator.private_device.request_login = AsyncMock()
    coordinator.private_device.answer_login = AsyncMock()
    coordinator.private_device.answer_login_color = AsyncMock()
    coordinator.private_device.login_state = AsyncMock(return_value="in-progress")
    coordinator.private_device.finish_login = AsyncMock()
    config_entry.runtime_data = coordinator
    return config_entry


def test_async_get_options_flow_returns_handler() -> None:
    """The config flow exposes an options flow for pairing the Private API."""
    from custom_components.lametric_hass_local.config_flow import (
        LaMetricOptionsFlowHandler,
    )

    options_flow = LaMetricConfigFlowHandler.async_get_options_flow(MagicMock())

    assert isinstance(options_flow, LaMetricOptionsFlowHandler)


def test_options_init_explains_pairing_before_requesting_a_challenge() -> None:
    """Give the user time to enable password login before the challenge starts."""
    config_entry = _make_options_config_entry(api_key="device-key")
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_init())
    finally:
        patcher.stop()

    assert cast(dict[str, Any], result)["step_id"] == "pair"
    config_entry.runtime_data.private_device.request_login.assert_not_awaited()


def test_options_init_shows_menu_when_already_paired() -> None:
    """When already paired, the init step offers to re-pair or forget."""
    config_entry = _make_options_config_entry(
        api_key="device-key", private_key="paired-key", private_password="pw"
    )
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_init())
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "menu"
    assert set(result_dict["menu_options"]) == {"pair", "forget"}


def test_options_repair_explains_pairing_when_already_paired() -> None:
    entry = _make_options_config_entry(private_key="expired")
    flow, patcher = _make_options_flow(entry)
    try:
        result = asyncio.run(flow.async_step_init({"pair": True}))
    finally:
        patcher.stop()
    assert cast(dict[str, Any], result)["step_id"] == "pair"
    entry.runtime_data.private_device.request_login.assert_not_awaited()


def test_options_init_aborts_for_legacy_time_model() -> None:
    """The legacy TIME (LM ...) cannot answer the web_admin password challenge."""
    from lametric import DeviceModels

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.data.model = DeviceModels.LEGACY_TIME
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_init())
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "not_supported"
    config_entry.runtime_data.private_device.request_login.assert_not_awaited()


def test_options_init_aborts_when_entry_is_not_loaded() -> None:
    """Pairing needs the loaded coordinator; an unloaded entry aborts cleanly."""
    from homeassistant.config_entries import ConfigEntryState

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.state = ConfigEntryState.SETUP_RETRY
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_init())
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "cannot_connect"


def test_options_forget_removes_stored_credentials() -> None:
    """The forget step removes private_key/private_password and reloads."""
    config_entry = _make_options_config_entry(
        api_key="device-key", private_key="paired-key", private_password="pw"
    )
    config_entry.entry_id = "entry-1"
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_forget())
    finally:
        patcher.stop()

    updated_data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert "private_key" not in updated_data
    assert "private_password" not in updated_data
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry-1")
    assert cast(dict[str, Any], result)["type"] == "create_entry"


def test_options_pair_routes_password_challenge() -> None:
    """A password-type challenge routes to the password form."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.request_login.return_value = (
        LoginChallenge(uuid="challenge-1", type="password")
    )
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_pair({}))
    finally:
        patcher.stop()

    assert cast(dict[str, Any], result)["step_id"] == "pair_password"


def test_options_pair_routes_color_challenge() -> None:
    """A pick_color-type challenge routes to the color form with its options."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.request_login.return_value = (
        LoginChallenge(
            uuid="challenge-1", type="pick_color", colors=["ff0000", "00ff00"]
        )
    )
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_pair({}))
    finally:
        patcher.stop()

    assert cast(dict[str, Any], result)["step_id"] == "pair_color"


def test_color_challenge_options_show_visual_swatches() -> None:
    """Challenge colors should be labeled with an emoji swatch, not hex only."""
    from custom_components.lametric_hass_local.config_flow import (
        _color_challenge_option,
    )

    assert _color_challenge_option("ff0000") == {
        "value": "ff0000",
        "label": "\U0001f7e5 #FF0000",
    }
    assert _color_challenge_option("00ff00")["label"].startswith("\U0001f7e9")
    assert _color_challenge_option("0000ff")["label"].startswith("\U0001f7e6")
    assert _color_challenge_option("ffffff")["label"].startswith("\u2b1c")
    # Unparsable values fall back to a plain hex label.
    assert _color_challenge_option("xyz") == {"value": "xyz", "label": "#XYZ"}


def test_options_pair_aborts_on_connection_error() -> None:
    """request_login failures abort the flow instead of raising."""
    from lametric import LaMetricConnectionError

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.request_login.side_effect = (
        LaMetricConnectionError("unreachable")
    )
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_pair({}))
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "cannot_connect"


def test_options_pair_password_submits_answer_and_waits() -> None:
    """Submitting the password form answers the challenge and starts waiting."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="password")

    try:
        result = asyncio.run(flow.async_step_pair_password({"password": "device-pw"}))
    finally:
        patcher.stop()
        if flow._pair_task is not None:
            flow._pair_task.cancel()

    config_entry.runtime_data.private_device.answer_login.assert_awaited_once_with(
        "challenge-1", {"password": "device-pw"}
    )
    assert cast(dict[str, Any], result)["step_id"] == "pair_wait"


def test_options_password_pairing_completes_after_instructions() -> None:
    """A password challenge completes and stores only the exchanged credentials."""
    from lametric import LoginChallenge

    entry = _make_options_config_entry(api_key="device-key")
    entry.entry_id = "entry-1"
    client = entry.runtime_data.private_device
    client.request_login.return_value = LoginChallenge(
        uuid="challenge-1", type="password"
    )
    client.login_state.return_value = "resolved"
    client.finish_login.return_value = ("paired-key", "paired-password")
    flow, patcher = _make_options_flow(entry)

    async def run() -> None:
        assert (await flow.async_step_init())["step_id"] == "pair"
        assert (await flow.async_step_pair({}))["step_id"] == "pair_password"
        assert (await flow.async_step_pair_password({"password": "device-pw"}))[
            "step_id"
        ] == "pair_wait"
        assert flow._pair_task is not None
        await flow._pair_task
        assert (await flow.async_step_pair_wait())["step_id"] == "pair_finish"
        assert (await flow.async_step_pair_finish())[
            "type"
        ] == FlowResultType.CREATE_ENTRY

    try:
        asyncio.run(run())
    finally:
        patcher.stop()

    client.answer_login.assert_awaited_once_with(
        "challenge-1", {"password": "device-pw"}
    )
    client.finish_login.assert_awaited_once_with("challenge-1")
    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved == {
        "api_key": "device-key",
        "private_key": "paired-key",
        "private_password": "paired-password",
    }


def test_options_pair_still_supports_button_challenge() -> None:
    from lametric import LoginChallenge

    entry = _make_options_config_entry(api_key="device-key")
    entry.runtime_data.private_device.request_login.return_value = LoginChallenge(
        uuid="challenge-1", type="button"
    )
    flow, patcher = _make_options_flow(entry)
    try:
        result = asyncio.run(flow.async_step_pair({}))
    finally:
        patcher.stop()
        if flow._pair_task is not None:
            flow._pair_task.cancel()
    assert cast(dict[str, Any], result)["step_id"] == "pair_wait"


def test_options_pair_color_submits_answer_and_waits() -> None:
    """Submitting the color form answers the challenge and starts waiting."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(
        uuid="challenge-1", type="pick_color", colors=["ff0000"]
    )

    try:
        result = asyncio.run(flow.async_step_pair_color({"color": "ff0000"}))
    finally:
        patcher.stop()
        if flow._pair_task is not None:
            flow._pair_task.cancel()

    config_entry.runtime_data.private_device.answer_login_color.assert_awaited_once_with(
        "challenge-1", "ff0000"
    )
    assert cast(dict[str, Any], result)["step_id"] == "pair_wait"


def test_options_pair_password_answer_aborts_on_api_error() -> None:
    """A failed password answer aborts the flow instead of raising."""
    from lametric import LaMetricApiError, LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.answer_login.side_effect = (
        LaMetricApiError("boom")
    )
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="password")

    try:
        result = asyncio.run(flow.async_step_pair_password({"password": "wrong"}))
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "cannot_connect"


def test_options_pair_password_reports_rejected_credentials() -> None:
    from lametric import LaMetricPrivateApiAuthError, LoginChallenge

    entry = _make_options_config_entry(api_key="device-key")
    entry.runtime_data.private_device.answer_login.side_effect = (
        LaMetricPrivateApiAuthError("rejected", 401)
    )
    flow, patcher = _make_options_flow(entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="password")
    try:
        result = asyncio.run(flow.async_step_pair_password({"password": "wrong"}))
    finally:
        patcher.stop()
    assert cast(dict[str, Any], result)["reason"] == "pair_failed"


def test_options_pair_color_answer_aborts_on_api_error() -> None:
    """A failed color answer aborts the flow instead of raising."""
    from lametric import LaMetricApiError, LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.answer_login_color.side_effect = (
        LaMetricApiError("boom")
    )
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(
        uuid="challenge-1", type="pick_color", colors=["ff0000"]
    )

    try:
        result = asyncio.run(flow.async_step_pair_color({"color": "ff0000"}))
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "cannot_connect"


def test_poll_challenge_returns_final_state() -> None:
    """_async_poll_challenge returns as soon as the state leaves in-progress."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.login_state.return_value = "resolved"
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="button")

    try:
        state = asyncio.run(flow._async_poll_challenge())
    finally:
        patcher.stop()

    assert state == "resolved"


def test_pair_wait_shows_progress_while_task_runs() -> None:
    """The wait step shows a progress result while the polling task is pending."""
    config_entry = _make_options_config_entry(api_key="device-key")
    flow, patcher = _make_options_flow(config_entry)
    flow.hass.async_create_task = MagicMock(
        side_effect=lambda coro, **_: asyncio.ensure_future(coro)
    )

    async def _never_resolves() -> str:
        await asyncio.sleep(100)
        return "resolved"

    try:
        with patch.object(flow, "_async_poll_challenge", _never_resolves):
            result = asyncio.run(flow.async_step_pair_wait())
    finally:
        patcher.stop()
        assert flow._pair_task is not None
        flow._pair_task.cancel()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == FlowResultType.SHOW_PROGRESS
    assert result_dict["step_id"] == "pair_wait"


def test_pair_wait_advances_to_finish_when_resolved() -> None:
    """Once the task resolves successfully, the flow moves to pair_finish."""

    async def _scenario() -> Any:
        config_entry = _make_options_config_entry(api_key="device-key")
        flow, patcher = _make_options_flow(config_entry)
        try:
            flow._pair_task = asyncio.ensure_future(_immediate("resolved"))
            await flow._pair_task
            return await flow.async_step_pair_wait()
        finally:
            patcher.stop()

    async def _immediate(value: str) -> str:
        return value

    result = asyncio.run(_scenario())

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == FlowResultType.SHOW_PROGRESS_DONE
    assert result_dict["step_id"] == "pair_finish"


def test_pair_wait_advances_to_failed_when_expired() -> None:
    """A resolved-but-not-"resolved" state (expired/canceled) goes to pair_failed."""

    async def _immediate(value: str) -> str:
        return value

    async def _scenario() -> Any:
        config_entry = _make_options_config_entry(api_key="device-key")
        flow, patcher = _make_options_flow(config_entry)
        try:
            flow._pair_task = asyncio.ensure_future(_immediate("expired"))
            await flow._pair_task
            return await flow.async_step_pair_wait()
        finally:
            patcher.stop()

    result = asyncio.run(_scenario())

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == FlowResultType.SHOW_PROGRESS_DONE
    assert result_dict["step_id"] == "pair_failed"


def test_pair_wait_advances_to_failed_on_connection_error() -> None:
    """A connection error while polling also routes to pair_failed."""
    from lametric import LaMetricConnectionError

    async def _raise() -> str:
        raise LaMetricConnectionError("lost connection")

    async def _scenario() -> Any:
        config_entry = _make_options_config_entry(api_key="device-key")
        flow, patcher = _make_options_flow(config_entry)
        try:
            flow._pair_task = asyncio.ensure_future(_raise())
            with pytest.raises(LaMetricConnectionError):
                await flow._pair_task
            return await flow.async_step_pair_wait()
        finally:
            patcher.stop()

    result = asyncio.run(_scenario())

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == FlowResultType.SHOW_PROGRESS_DONE
    assert result_dict["step_id"] == "pair_failed"


def test_pair_finish_stores_credentials_and_reloads() -> None:
    """pair_finish exchanges the challenge and persists the resulting key/password."""
    from lametric import LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.entry_id = "entry-1"
    config_entry.runtime_data.private_device.finish_login.return_value = (
        "new-key",
        "new-password",
    )
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="button")

    try:
        result = asyncio.run(flow.async_step_pair_finish())
    finally:
        patcher.stop()

    updated_data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert updated_data["private_key"] == "new-key"
    assert updated_data["private_password"] == "new-password"
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry-1")
    assert cast(dict[str, Any], result)["type"] == "create_entry"


def test_pair_finish_aborts_on_api_error() -> None:
    """A finish_login failure aborts instead of raising."""
    from lametric import LaMetricApiError, LoginChallenge

    config_entry = _make_options_config_entry(api_key="device-key")
    config_entry.runtime_data.private_device.finish_login.side_effect = (
        LaMetricApiError("boom")
    )
    flow, patcher = _make_options_flow(config_entry)
    flow._challenge = LoginChallenge(uuid="challenge-1", type="button")

    try:
        result = asyncio.run(flow.async_step_pair_finish())
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "cannot_connect"


def test_pair_failed_aborts_with_reason() -> None:
    """async_step_pair_failed aborts with the pair_failed reason."""
    config_entry = _make_options_config_entry(api_key="device-key")
    flow, patcher = _make_options_flow(config_entry)

    try:
        result = asyncio.run(flow.async_step_pair_failed())
    finally:
        patcher.stop()

    result_dict = cast(dict[str, Any], result)
    assert result_dict["type"] == "abort"
    assert result_dict["reason"] == "pair_failed"
