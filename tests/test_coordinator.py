"""Tests for the LaMetric coordinator."""

import asyncio
from dataclasses import replace as dc_replace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.const import CONF_API_KEY, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from lametric import (
    DeviceModels,
    LaMetricApiError,
    LaMetricAuthenticationError,
    LaMetricConnectionError,
    LaMetricPrivateApiError,
)
from lametric.device_states import DeviceState

from custom_components.lametric_hass_local.clients import (
    StreamingDevice,
    StreamingPrivateDevice,
)
from custom_components.lametric_hass_local.const import (
    APPS_REFRESH_INTERVAL,
    HOST_UNREACHABLE_ISSUE_THRESHOLD,
    PRIVATE_API_REFRESH_INTERVAL,
)
from custom_components.lametric_hass_local.coordinator import LaMetricCoordinator


class _FakeDevice:
    """Simple LaMetric device double with async properties."""

    def __init__(
        self,
        *,
        host: str = "192.168.1.100",
        state: DeviceState | Exception,
        apps: dict[str, Any] | Exception | None = None,
        stream_state: Any | Exception | None = None,
    ) -> None:
        self.host = host
        self._state = state
        self._apps = {} if apps is None else apps
        self._stream_state = stream_state

    @property
    def state(self):
        async def _coro() -> DeviceState:
            if isinstance(self._state, Exception):
                raise self._state
            return self._state

        return _coro()

    @property
    def installed_apps(self):
        async def _coro() -> dict[str, Any]:
            if isinstance(self._apps, Exception):
                raise self._apps
            return self._apps

        return _coro()

    @property
    def stream_state(self):
        async def _coro() -> Any:
            if isinstance(self._stream_state, Exception):
                raise self._stream_state
            return self._stream_state

        return _coro()


class _FakePrivateDevice:
    """Simple Private API device double returning safe, empty-ish defaults."""

    def __init__(
        self,
        *,
        host: str = "192.168.1.100",
        key: str | None = None,
        password: str = "",
        session: Any = None,
        autoupdate: dict[str, Any] | Exception | None = None,
        locale: dict[str, Any] | Exception | None = None,
    ) -> None:
        self.host = host
        self.key = key
        self.password = password
        self.session = session
        self.get_layout = AsyncMock()
        self.get_panel_masks = AsyncMock()
        self._headers = MagicMock()
        self.request_timeout = 5
        self._autoupdate = (
            {"auto_update": {"enabled": True}} if autoupdate is None else autoupdate
        )
        self._locale = {"locale": "en_US"} if locale is None else locale

    async def get_autoupdate(self) -> dict[str, Any]:
        if isinstance(self._autoupdate, Exception):
            raise self._autoupdate
        return self._autoupdate

    async def get_locale(self) -> dict[str, Any]:
        if isinstance(self._locale, Exception):
            raise self._locale
        return self._locale

    async def get_supported_locales(self, kind: str) -> list[str]:
        return ["en", "de"] if kind == "language" else ["US", "DE"]

    async def get_display(self) -> dict[str, Any]:
        return {"text": {"scroll_type": "scroll"}}

    async def get_text_animations(self) -> list[dict[str, Any]]:
        return [{"scroll_type": "scroll", "title": "Scroll"}]

    async def async_with_credentials(self, operation):
        return await operation(self)


def _make_coordinator(
    device: _FakeDevice,
    private_device: _FakePrivateDevice | StreamingPrivateDevice | None = None,
) -> LaMetricCoordinator:
    """Create a coordinator instance backed by fake device clients."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {CONF_HOST: device.host, CONF_API_KEY: "secret-key"}

    with (
        patch(
            "custom_components.lametric_hass_local.coordinator.LaMetricDevice",
            return_value=device,
        ),
        patch(
            "custom_components.lametric_hass_local.coordinator.LaMetricPrivateDevice",
            return_value=private_device or _FakePrivateDevice(host=device.host),
        ),
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession",
            return_value=MagicMock(),
        ),
    ):
        return LaMetricCoordinator(hass, config_entry)


def test_coordinator_init_creates_device_with_correct_host() -> None:
    """Coordinator init should build the LaMetric client from entry data."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {CONF_HOST: "10.0.0.1", CONF_API_KEY: "secret-key"}

    with (
        patch(
            "custom_components.lametric_hass_local.coordinator.LaMetricDevice"
        ) as mock_device,
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession"
        ),
    ):
        LaMetricCoordinator(hass, config_entry)

    call_kwargs = mock_device.call_args.kwargs
    assert call_kwargs["host"] == "10.0.0.1"
    assert call_kwargs["api_key"] == "secret-key"


def test_coordinator_init_falls_back_to_api_key_for_private_device() -> None:
    """Private device should reuse the device API key when unpaired."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {CONF_HOST: "10.0.0.1", CONF_API_KEY: "secret-key"}

    with (
        patch("custom_components.lametric_hass_local.coordinator.LaMetricDevice"),
        patch(
            "custom_components.lametric_hass_local.coordinator.LaMetricPrivateDevice"
        ) as mock_private_device,
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession"
        ),
    ):
        LaMetricCoordinator(hass, config_entry)

    call_kwargs = mock_private_device.call_args.kwargs
    assert call_kwargs["host"] == "10.0.0.1"
    assert call_kwargs["key"] == "secret-key"
    assert call_kwargs["paired_key"] is None
    assert call_kwargs["paired_password"] == ""


def test_coordinator_init_uses_paired_private_credentials() -> None:
    """Private device should try the device key before paired credentials."""
    from custom_components.lametric_hass_local.const import (
        CONF_PRIVATE_KEY,
        CONF_PRIVATE_PASSWORD,
    )

    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {
        CONF_HOST: "10.0.0.1",
        CONF_API_KEY: "secret-key",
        CONF_PRIVATE_KEY: "paired-key",
        CONF_PRIVATE_PASSWORD: "paired-password",
    }

    with (
        patch("custom_components.lametric_hass_local.coordinator.LaMetricDevice"),
        patch(
            "custom_components.lametric_hass_local.coordinator.LaMetricPrivateDevice"
        ) as mock_private_device,
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession"
        ),
    ):
        LaMetricCoordinator(hass, config_entry)

    call_kwargs = mock_private_device.call_args.kwargs
    assert call_kwargs["key"] == "secret-key"
    assert call_kwargs["paired_key"] == "paired-key"
    assert call_kwargs["paired_password"] == "paired-password"


def test_update_data_returns_device_state(device_state: DeviceState) -> None:
    """Coordinator should return the current DeviceState on success."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps={"clock": MagicMock()})
    )

    result = asyncio.run(coordinator._async_update_data())

    assert result == device_state


def test_update_data_raises_auth_failed_on_state_authentication_error() -> None:
    """Authentication errors on the primary state poll should trigger reauth."""
    coordinator = _make_coordinator(
        _FakeDevice(state=LaMetricAuthenticationError("bad key"))
    )

    with pytest.raises(ConfigEntryAuthFailed):
        asyncio.run(coordinator._async_update_data())


def test_update_data_raises_update_failed_on_state_api_error() -> None:
    """Generic API errors on the primary state poll should raise UpdateFailed."""
    coordinator = _make_coordinator(
        _FakeDevice(state=LaMetricApiError("device unreachable"))
    )

    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())


def test_update_failed_message_contains_host() -> None:
    """UpdateFailed message should include the device host for debugging."""
    coordinator = _make_coordinator(_FakeDevice(state=LaMetricApiError("boom")))

    with pytest.raises(UpdateFailed, match="192.168.1.100"):
        asyncio.run(coordinator._async_update_data())


def test_apps_are_refreshed_on_first_successful_update(
    device_state: DeviceState,
) -> None:
    """The first successful poll should populate the app cache."""
    apps = {"clock": MagicMock()}
    coordinator = _make_coordinator(_FakeDevice(state=device_state, apps=apps))

    asyncio.run(coordinator._async_update_data())

    assert coordinator.apps == apps
    assert coordinator._last_apps_refresh is not None


def test_apps_are_not_refreshed_again_inside_ttl(device_state: DeviceState) -> None:
    """Installed apps should be cached until the refresh interval expires."""
    device = _FakeDevice(state=device_state, apps={"clock": MagicMock()})
    coordinator = _make_coordinator(device)
    cast(Any, coordinator).apps = {"cached": MagicMock()}
    coordinator._last_apps_refresh = 100.0

    with (
        patch(
            "custom_components.lametric_hass_local.coordinator.monotonic",
            return_value=100.0 + APPS_REFRESH_INTERVAL.total_seconds() - 1,
        ),
        patch.object(
            _FakeDevice,
            "installed_apps",
            new_callable=PropertyMock,
        ) as installed_apps,
    ):
        asyncio.run(coordinator._async_refresh_apps_if_needed())

    installed_apps.assert_not_called()
    assert coordinator.apps.keys() == {"cached"}


def test_apps_are_refreshed_after_ttl_expires(device_state: DeviceState) -> None:
    """Installed apps should refresh again once the cache TTL has elapsed."""
    refreshed_apps = {"weather": MagicMock()}
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps=refreshed_apps)
    )
    coordinator._last_apps_refresh = 100.0

    with patch(
        "custom_components.lametric_hass_local.coordinator.monotonic",
        side_effect=[100.0 + APPS_REFRESH_INTERVAL.total_seconds() + 1, 500.0],
    ):
        asyncio.run(coordinator._async_refresh_apps_if_needed())

    assert coordinator.apps == refreshed_apps
    assert coordinator._last_apps_refresh == 500.0


def test_apps_refresh_error_keeps_cached_apps(device_state: DeviceState) -> None:
    """App refresh failures should not fail the coordinator or clear cached apps."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps=LaMetricApiError("apps failed"))
    )
    cached_apps: dict[str, Any] = {"cached": MagicMock()}
    cast(Any, coordinator).apps = cached_apps.copy()

    result = asyncio.run(coordinator._async_update_data())

    assert result == device_state
    assert coordinator.apps.keys() == cached_apps.keys()


def test_apps_auth_error_keeps_cached_apps(device_state: DeviceState) -> None:
    """Auth errors on app refresh should not fail a successful state poll."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps=LaMetricAuthenticationError("bad key"))
    )
    cached_apps: dict[str, Any] = {"cached": MagicMock()}
    cast(Any, coordinator).apps = cached_apps.copy()

    result = asyncio.run(coordinator._async_update_data())

    assert result == device_state
    assert coordinator.apps.keys() == cached_apps.keys()


def test_stream_state_not_fetched_for_time_device(device_state: DeviceState) -> None:
    """Non-SKY devices should not query stream_state."""
    assert device_state.model != DeviceModels.SKY

    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, stream_state=MagicMock())
    )

    with patch.object(
        _FakeDevice,
        "stream_state",
        new_callable=PropertyMock,
    ) as stream_state:
        asyncio.run(coordinator._async_update_data())

    stream_state.assert_not_called()
    assert coordinator.stream_state is None


def test_stream_state_is_fetched_for_sky_device(device_state: DeviceState) -> None:
    """SKY devices should refresh stream_state as best-effort data."""
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    fake_stream = MagicMock()
    coordinator = _make_coordinator(
        _FakeDevice(state=sky_state, apps={}, stream_state=fake_stream)
    )

    asyncio.run(coordinator._async_update_data())

    assert coordinator.stream_state is fake_stream


def test_stream_state_api_error_does_not_fail_update(
    device_state: DeviceState,
) -> None:
    """A stream_state API failure should not fail the main update."""
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    coordinator = _make_coordinator(
        _FakeDevice(
            state=sky_state,
            apps={},
            stream_state=LaMetricApiError("stream failed"),
        )
    )
    coordinator.stream_state = MagicMock()

    result = asyncio.run(coordinator._async_update_data())

    assert result == sky_state
    assert coordinator.stream_state is None


def test_stream_state_auth_error_does_not_fail_update(
    device_state: DeviceState,
) -> None:
    """A stream_state auth failure should not fail the main update."""
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    coordinator = _make_coordinator(
        _FakeDevice(
            state=sky_state,
            apps={},
            stream_state=LaMetricAuthenticationError("bad key"),
        )
    )
    coordinator.stream_state = MagicMock()

    result = asyncio.run(coordinator._async_update_data())

    assert result == sky_state
    assert coordinator.stream_state is None


def test_private_data_is_populated_on_first_successful_update(
    device_state: DeviceState,
) -> None:
    """The first successful poll should populate private_data from the Private API."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps={}),
        _FakePrivateDevice(autoupdate={"auto_update": {"enabled": False}}),
    )

    asyncio.run(coordinator._async_update_data())

    assert coordinator.private_data is not None
    assert coordinator.private_data.autoupdate_enabled is False
    assert coordinator.private_data.language == "en"
    assert coordinator.private_data.region == "US"
    assert coordinator.private_data.language_options == ["en", "de"]
    assert coordinator.private_data.scroll_type == "scroll"
    assert coordinator.private_data.scroll_type_options == [("scroll", "Scroll")]
    assert coordinator._last_private_refresh is not None


def test_sky_layout_is_cached_and_refreshed_after_expiry(
    device_state: DeviceState,
) -> None:
    """Fetch layout on demand, then refresh it after the private-data cadence."""
    from tests.test_sky_layout import _layout

    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)
    private.get_layout = AsyncMock(return_value=_layout())
    with patch(
        "custom_components.lametric_hass_local.coordinator.monotonic",
        side_effect=[100.0, 101.0, 500.0, 501.0],
    ):
        first = asyncio.run(coordinator.async_get_sky_layout())
        second = asyncio.run(coordinator.async_get_sky_layout())
        third = asyncio.run(coordinator.async_get_sky_layout())

    assert first is second
    assert third == first
    assert private.get_layout.await_count == 2


def test_sky_mask_download_is_local_and_cached(device_state: DeviceState) -> None:
    from custom_components.lametric_hass_local.sky_layout import parse_layout
    from tests.test_sky_layout import _layout

    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)
    private.get_panel_masks = AsyncMock(
        return_value=[
            {
                "id": "1",
                "name": "Mask",
                "image": "http://other.example/api/v1/resources/panel-masks/res/images/a.svg",
            }
        ]
    )
    private._headers = MagicMock(return_value={"Cookie": "secret"})

    async def chunks(_size):
        yield b"<svg/>"

    response = MagicMock(status=200)
    response.content.iter_chunked = chunks
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=None)
    hass = cast(MagicMock, coordinator.hass)
    hass.async_add_executor_job = AsyncMock(return_value=b"\xff")
    layout = parse_layout(_layout())

    with patch(
        "custom_components.lametric_hass_local.coordinator.async_get_clientsession",
        return_value=session,
    ):
        assert asyncio.run(coordinator.async_get_sky_mask("1", layout, 1, 1)) == b"\xff"
        assert asyncio.run(coordinator.async_get_sky_mask("1", layout, 1, 1)) == b"\xff"
    assert private.get_panel_masks.await_count == 1
    assert session.get.call_count == 1
    assert session.get.call_args.args[0] == (
        "http://192.168.1.100/api/v1/resources/panel-masks/res/images/a.svg"
    )
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert hass.async_add_executor_job.await_count == 1


@pytest.mark.parametrize(
    "image",
    [
        "/api/v1/resources/panel-masks/res/images/../a.svg",
        "/api/v1/resources/panel-masks/res/images/a.svg?redirect=1",
        "/api/v1/resources/panel-masks/res/images/%2e%2e.svg",
    ],
)
def test_sky_mask_rejects_unsafe_paths(device_state: DeviceState, image: str) -> None:
    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)
    private.get_panel_masks = AsyncMock(
        return_value=[{"id": "1", "name": "Mask", "image": image}]
    )
    with pytest.raises(HomeAssistantError, match="resource path"):
        asyncio.run(coordinator.async_get_sky_masks())


def test_sky_mask_rejects_unknown_id_and_redirect(device_state: DeviceState) -> None:
    from custom_components.lametric_hass_local.sky_layout import parse_layout
    from tests.test_sky_layout import _layout

    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)
    private.get_panel_masks = AsyncMock(
        return_value=[
            {
                "id": "1",
                "name": "Mask",
                "image": "/api/v1/resources/panel-masks/res/images/a.svg",
            }
        ]
    )
    private._headers = MagicMock(return_value={})
    layout = parse_layout(_layout())
    with pytest.raises(HomeAssistantError, match="Unknown SKY mask"):
        asyncio.run(coordinator.async_get_sky_mask("missing", layout, 1, 1))

    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=MagicMock(status=302))
    session.get.return_value.__aexit__ = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession",
            return_value=session,
        ),
        pytest.raises(HomeAssistantError, match="Failed to download"),
    ):
        asyncio.run(coordinator.async_get_sky_mask("1", layout, 1, 1))
    cast(MagicMock, coordinator.hass).async_add_executor_job.assert_not_called()


def test_sky_mask_selection_persists_and_restores(device_state: DeviceState) -> None:
    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)
    store = MagicMock()
    store.async_load = AsyncMock(return_value={"mask_id": "1"})
    store.async_save = AsyncMock()
    coordinator._mask_store = store
    private.get_panel_masks = AsyncMock(
        return_value=[
            {
                "id": "1",
                "name": "Mask",
                "image": "/api/v1/resources/panel-masks/res/images/a.svg",
            }
        ]
    )
    with patch.object(coordinator, "async_update_listeners") as listeners:
        asyncio.run(coordinator.async_load_mask_selection())
        assert coordinator.selected_mask_id == "1"
        asyncio.run(coordinator.async_set_mask_selection(None))
        listeners.assert_called_once()
    store.async_save.assert_awaited_once_with({"mask_id": None})
    assert coordinator.selected_mask_id is None


def test_sky_mask_catalog_handles_none_and_concurrent_reads(
    device_state: DeviceState,
) -> None:
    private = _FakePrivateDevice()
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)

    async def get_masks():
        await asyncio.sleep(0)
        return [
            {"id": "-1", "name": "NONE", "image": None},
            {
                "id": "1",
                "name": "Mask",
                "image": "/api/v1/resources/panel-masks/res/images/a.svg",
            },
        ]

    private.get_panel_masks = AsyncMock(side_effect=get_masks)

    async def run():
        return await asyncio.gather(
            coordinator.async_get_sky_masks(), coordinator.async_get_sky_masks()
        )

    assert asyncio.run(run()) == [
        [{"id": "1", "name": "Mask"}],
        [{"id": "1", "name": "Mask"}],
    ]
    assert private.get_panel_masks.await_count == 1


def test_failed_mask_save_does_not_change_selection(device_state: DeviceState) -> None:
    coordinator = _make_coordinator(_FakeDevice(state=device_state))
    coordinator.selected_mask_id = "1"
    coordinator._mask_store = MagicMock()
    coordinator._mask_store.async_save = AsyncMock(side_effect=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(coordinator.async_set_mask_selection(None))
    assert coordinator.selected_mask_id == "1"


async def test_mask_stores_are_persistent_and_per_entry(hass: HomeAssistant) -> None:
    from custom_components.lametric_hass_local.coordinator import sky_mask_store

    first = sky_mask_store(hass, "one")
    second = sky_mask_store(hass, "two")
    await first.async_save({"mask_id": "1"})
    assert await sky_mask_store(hass, "one").async_load() == {"mask_id": "1"}
    assert await second.async_load() is None
    await first.async_remove()
    assert await sky_mask_store(hass, "one").async_load() is None


def test_private_data_refresh_error_clears_private_data(
    device_state: DeviceState,
) -> None:
    """A Private API failure should clear private_data without failing the update."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps={}),
        _FakePrivateDevice(autoupdate=LaMetricApiError("private api unreachable")),
    )

    result = asyncio.run(coordinator._async_update_data())

    assert result == device_state
    assert coordinator.private_data is None


def test_private_data_not_refreshed_again_inside_ttl(
    device_state: DeviceState,
) -> None:
    """Private API settings should be cached until the refresh interval expires."""
    coordinator = _make_coordinator(_FakeDevice(state=device_state, apps={}))
    coordinator._last_private_refresh = 100.0

    with (
        patch(
            "custom_components.lametric_hass_local.coordinator.monotonic",
            return_value=100.0 + PRIVATE_API_REFRESH_INTERVAL.total_seconds() - 1,
        ),
        patch.object(_FakePrivateDevice, "get_autoupdate") as get_autoupdate,
    ):
        asyncio.run(coordinator._async_refresh_private_data_if_needed(device_state))

    get_autoupdate.assert_not_called()


def test_private_data_refresh_skipped_for_legacy_time(
    device_state: DeviceState,
) -> None:
    """The legacy TIME (LM ...) cannot pair the Private API, so never query it."""
    legacy_state = dc_replace(device_state, model=DeviceModels.LEGACY_TIME)
    coordinator = _make_coordinator(_FakeDevice(state=legacy_state, apps={}))
    coordinator.private_data = MagicMock()

    with patch.object(_FakePrivateDevice, "get_autoupdate") as get_autoupdate:
        result = asyncio.run(coordinator._async_update_data())

    assert result == legacy_state
    assert coordinator.private_data is None
    get_autoupdate.assert_not_called()


def test_private_data_refresh_timestamp_updates_even_on_failure(
    device_state: DeviceState,
) -> None:
    """Throttle timestamp advances on failure, so broken devices are not reprobed."""
    coordinator = _make_coordinator(
        _FakeDevice(state=device_state, apps={}),
        _FakePrivateDevice(autoupdate=LaMetricApiError("boom")),
    )

    with patch(
        "custom_components.lametric_hass_local.coordinator.monotonic",
        return_value=500.0,
    ):
        asyncio.run(coordinator._async_refresh_private_data_if_needed(device_state))

    assert coordinator._last_private_refresh == 500.0
    assert coordinator.private_data is None


def test_auth_error_creates_invalid_api_key_issue() -> None:
    """An authentication error should raise a fixable invalid_api_key issue."""
    coordinator = _make_coordinator(
        _FakeDevice(state=LaMetricAuthenticationError("bad key"))
    )
    entry_id = coordinator.config_entry.entry_id

    with patch("custom_components.lametric_hass_local.coordinator.ir") as mock_ir:
        with pytest.raises(ConfigEntryAuthFailed):
            asyncio.run(coordinator._async_update_data())

    mock_ir.async_create_issue.assert_called_once()
    _, kwargs = mock_ir.async_create_issue.call_args
    assert kwargs["translation_key"] == "invalid_api_key"
    assert kwargs["is_fixable"] is True
    assert kwargs["data"] == {"entry_id": entry_id}
    assert mock_ir.async_create_issue.call_args.args[2] == f"invalid_api_key_{entry_id}"


def test_connection_error_below_threshold_does_not_create_issue() -> None:
    """A single connection failure should not yet raise a repair issue."""
    coordinator = _make_coordinator(
        _FakeDevice(state=LaMetricConnectionError("unreachable"))
    )

    with patch("custom_components.lametric_hass_local.coordinator.ir") as mock_ir:
        with pytest.raises(UpdateFailed):
            asyncio.run(coordinator._async_update_data())

    mock_ir.async_create_issue.assert_not_called()
    assert coordinator._consecutive_connection_failures == 1


def test_connection_error_at_threshold_creates_host_unreachable_issue() -> None:
    """Reaching the consecutive-failure threshold should raise a repair issue."""
    coordinator = _make_coordinator(
        _FakeDevice(state=LaMetricConnectionError("unreachable"))
    )
    coordinator._consecutive_connection_failures = HOST_UNREACHABLE_ISSUE_THRESHOLD - 1

    with patch("custom_components.lametric_hass_local.coordinator.ir") as mock_ir:
        with pytest.raises(UpdateFailed):
            asyncio.run(coordinator._async_update_data())

    mock_ir.async_create_issue.assert_called_once()
    assert mock_ir.async_create_issue.call_args.kwargs["translation_key"] == (
        "host_unreachable"
    )


def test_successful_fetch_resets_failures_and_clears_issues(
    device_state: DeviceState,
) -> None:
    """A successful poll should reset the failure count and clear both issues."""
    coordinator = _make_coordinator(_FakeDevice(state=device_state, apps={}))
    coordinator._consecutive_connection_failures = 3

    with patch("custom_components.lametric_hass_local.coordinator.ir") as mock_ir:
        asyncio.run(coordinator._async_update_data())

    assert coordinator._consecutive_connection_failures == 0
    assert mock_ir.async_delete_issue.call_count == 2


def _paused_coordinator(
    device_state: DeviceState, stream: Any
) -> tuple[LaMetricCoordinator, DeviceState]:
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    coordinator = _make_coordinator(
        # The full poll would fail, so any state request would be noticed.
        _FakeDevice(state=LaMetricConnectionError("busy"), apps={}, stream_state=stream)
    )
    coordinator.data = sky_state
    coordinator.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    return coordinator, sky_state


def test_paused_poll_skips_the_full_poll_and_keeps_the_data(
    device_state: DeviceState,
) -> None:
    stream = MagicMock(status="receiving")
    coordinator, sky_state = _paused_coordinator(device_state, stream)
    coordinator.stream_state = stream
    asyncio.run(coordinator.async_set_stream_active(True))

    result = asyncio.run(coordinator._async_update_data())

    assert result is sky_state
    assert coordinator.stream_state is stream
    coordinator.async_request_refresh.assert_not_awaited()  # type: ignore[attr-defined]


def test_paused_poll_never_fetches_stream_status(
    device_state: DeviceState,
) -> None:
    coordinator, sky_state = _paused_coordinator(
        device_state, LaMetricConnectionError("busy")
    )
    coordinator.stream_state = MagicMock()
    asyncio.run(coordinator.async_set_stream_active(True))

    with patch.object(_FakeDevice, "stream_state", new_callable=PropertyMock) as status:
        assert asyncio.run(coordinator._async_update_data()) is sky_state
        assert asyncio.run(coordinator._async_update_data()) is sky_state

        asyncio.run(coordinator.async_refresh_stream_state())
    status.assert_not_called()
    assert coordinator.stream_state is not None


def test_paused_poll_ignores_stale_device_status(
    device_state: DeviceState,
) -> None:
    coordinator, _ = _paused_coordinator(device_state, MagicMock(status="stopped"))
    asyncio.run(coordinator.async_set_stream_active(True))

    with patch(
        "custom_components.lametric_hass_local.coordinator.LOGGER.warning"
    ) as warning:
        asyncio.run(coordinator._async_update_data())

    warning.assert_not_called()


def test_resuming_polling_requests_a_full_refresh(device_state: DeviceState) -> None:
    coordinator, _ = _paused_coordinator(device_state, MagicMock(status="receiving"))
    asyncio.run(coordinator.async_set_stream_active(True))
    asyncio.run(coordinator.async_set_stream_active(True))
    asyncio.run(coordinator.async_set_stream_active(False))
    asyncio.run(coordinator.async_set_stream_active(False))

    assert not coordinator.stream_active
    coordinator.async_request_refresh.assert_awaited_once()  # type: ignore[attr-defined]


def test_pausing_recovers_entities_after_a_poll_failed_during_stream_start(
    device_state: DeviceState,
) -> None:
    coordinator, sky_state = _paused_coordinator(device_state, MagicMock())
    coordinator.last_update_success = False
    coordinator.async_set_updated_data = MagicMock()  # type: ignore[method-assign]

    asyncio.run(coordinator.async_set_stream_active(True))

    coordinator.async_set_updated_data.assert_called_once_with(sky_state)


def test_refresh_stream_state_keeps_the_old_state_on_errors(
    device_state: DeviceState,
) -> None:
    old = MagicMock()
    coordinator, _ = _paused_coordinator(device_state, LaMetricConnectionError("busy"))
    coordinator.stream_state = old

    asyncio.run(coordinator.async_refresh_stream_state())

    assert coordinator.stream_state is old
    fresh = MagicMock()
    coordinator, _ = _paused_coordinator(device_state, fresh)
    asyncio.run(coordinator.async_refresh_stream_state())
    assert coordinator.stream_state is fresh


def test_receiving_status_does_not_override_the_local_stream_flag(
    device_state: DeviceState,
) -> None:
    coordinator, sky_state = _paused_coordinator(
        device_state, MagicMock(status="receiving")
    )
    assert not coordinator.streaming
    asyncio.run(coordinator.async_refresh_stream_state())
    assert not coordinator.streaming
    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())


def test_receiving_status_does_not_pause_a_new_coordinator(
    device_state: DeviceState,
) -> None:
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    private = _FakePrivateDevice(host="192.168.1.100")
    private.get_autoupdate = AsyncMock(  # type: ignore[method-assign]
        return_value={"auto_update": {"enabled": True}}
    )
    device = _FakeDevice(
        state=sky_state,
        apps={},
        stream_state=MagicMock(status="receiving"),
    )
    coordinator = _make_coordinator(device, private)
    assert coordinator.data is None

    result = asyncio.run(coordinator._async_update_data())

    assert result == sky_state
    private.get_autoupdate.assert_awaited_once()
    assert coordinator.apps == {}


def test_layout_and_masks_are_served_stale_while_streaming(
    device_state: DeviceState,
) -> None:
    coordinator, _ = _paused_coordinator(device_state, MagicMock(status="receiving"))
    private = cast(Any, coordinator.private_device)
    private.get_layout = AsyncMock()
    private.get_panel_masks = AsyncMock()
    layout = MagicMock()
    coordinator.sky_layout = layout
    coordinator._last_layout_refresh = -1_000_000.0
    coordinator._mask_catalog = {"1": ("Lines", "/x.svg")}
    coordinator._last_mask_refresh = -1_000_000.0
    asyncio.run(coordinator.async_set_stream_active(True))

    assert asyncio.run(coordinator.async_get_sky_layout()) is layout
    assert asyncio.run(coordinator.async_get_sky_masks()) == [
        {"id": "1", "name": "Lines"}
    ]
    private.get_layout.assert_not_awaited()
    private.get_panel_masks.assert_not_awaited()


def test_active_stream_uses_remembered_state_without_any_get(
    device_state: DeviceState,
) -> None:
    sky_state = dc_replace(device_state, model=DeviceModels.SKY)
    stream = MagicMock(status="receiving")
    first = _make_coordinator(_FakeDevice(state=sky_state, apps={}))
    first.hass.data = cast(Any, {})
    first.config_entry.entry_id = "entry-1"
    asyncio.run(first._async_update_data())

    # The device now fails any state request, like a device that is busy streaming.
    second = _make_coordinator(
        _FakeDevice(state=LaMetricConnectionError("busy"), apps={}, stream_state=stream)
    )
    second.hass.data = first.hass.data
    second.config_entry.entry_id = "entry-1"
    asyncio.run(second.async_set_stream_active(True))

    assert asyncio.run(second._async_update_data()) == sky_state
    assert second.streaming

    # Without a remembered state or while idle, the device is asked as usual.
    idle = _make_coordinator(
        _FakeDevice(state=LaMetricConnectionError("down"), apps={}, stream_state=None)
    )
    idle.hass.data = first.hass.data
    idle.config_entry.entry_id = "entry-1"
    with pytest.raises(UpdateFailed):
        asyncio.run(idle._async_update_data())


def test_library_start_and_frames_use_cached_metadata_without_gets() -> None:
    from lametric import LaMetricDevice, StreamConfig

    stream = MagicMock()
    stream.port = 1234
    stream.protocol = "LMSP"
    stream.version.major = 1
    stream.canvas.pixel.size.width = 1
    stream.canvas.pixel.size.height = 1
    device = StreamingDevice(host="192.0.2.1", api_key="key", is_streaming=lambda: True)
    device.cached_stream_state = stream
    config = StreamConfig.from_dict(
        {"fill_type": "tile", "render_mode": "pixel", "post_process": {"type": "none"}}
    )
    session = "ab" * 16

    async def run() -> None:
        transport = MagicMock()
        transport.is_closing.return_value = False
        protocol = MagicMock(paused=False)
        with (
            patch.object(
                LaMetricDevice,
                "_handle_api_request",
                new_callable=AsyncMock,
                return_value={"success": {"data": {"session_id": session}}},
            ) as request,
            patch.object(
                asyncio.get_running_loop(),
                "create_datagram_endpoint",
                new_callable=AsyncMock,
                return_value=(transport, protocol),
            ) as endpoint,
        ):
            assert await device.start_stream(config) == session
            await device.send_stream_data(session, bytes(3))
            await device.send_stream_data(session, bytes(3))
            request.assert_awaited_once_with(
                uri="/api/v2/device/stream/start", method="PUT", data=config.to_dict()
            )
            endpoint.assert_awaited_once()
            assert transport.sendto.call_count == 2
            await device.close()
            transport.close.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize("endpoint", ["state", "private", "download"])
def test_clients_block_uncached_gets_during_streams(endpoint: str) -> None:
    session = MagicMock()
    device = StreamingDevice(
        host="192.0.2.1", api_key="key", session=session, is_streaming=lambda: True
    )
    private = StreamingPrivateDevice(
        host="192.0.2.1", key="key", session=session, is_streaming=lambda: True
    )
    coro = (
        device.state
        if endpoint == "state"
        else private.get_layout()
        if endpoint == "private"
        else private.download("http://192.0.2.1/image.svg")
    )
    with pytest.raises(HomeAssistantError, match="stop the stream"):
        asyncio.run(coro)
    session.request.assert_not_called()
    session.get.assert_not_called()


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_private_client_tries_device_key_before_paired_credentials(method: str) -> None:
    """Only requests rejected by the device key are retried with the paired login."""
    session = MagicMock()
    accepted = MagicMock(status=200, text=AsyncMock(return_value='{"ok": true}'))
    rejected = MagicMock(status=401)
    session.request = AsyncMock(side_effect=[accepted, rejected, accepted])
    failed = MagicMock()
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key="paired-key",
        paired_password="paired-password",
        session=session,
        on_auth_failed=failed,
    )

    async def run() -> None:
        assert await private._request(method, "/open") == {"ok": True}
        assert await private._request(method, "/restricted") == {"ok": True}

    asyncio.run(run())
    cookies = [
        call.kwargs["headers"]["Cookie"] for call in session.request.await_args_list
    ]
    assert cookies == [
        "no-auth-challenge=1; authorization=device-key:",
        "no-auth-challenge=1; authorization=device-key:",
        "no-auth-challenge=1; authorization=paired-key:paired-password",
    ]
    failed.assert_not_called()


@pytest.mark.parametrize("paired_key", [None, "paired-key"])
def test_private_client_offers_pairing_when_credentials_are_rejected(
    paired_key: str | None,
) -> None:
    session = MagicMock()
    session.request = AsyncMock(return_value=MagicMock(status=403))
    failed = MagicMock()
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key=paired_key,
        session=session,
        on_auth_failed=failed,
    )

    with pytest.raises(LaMetricPrivateApiError) as error:
        asyncio.run(private.get_layout())
    assert error.value.status == 403
    assert session.request.await_count == (2 if paired_key else 1)
    failed.assert_called_once()


def test_private_client_does_not_retry_other_errors_or_login_requests() -> None:
    session = MagicMock()
    session.request = AsyncMock(
        side_effect=[
            MagicMock(status=500, text=AsyncMock(return_value="error")),
            MagicMock(status=401),
        ]
    )
    failed = MagicMock()
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key="paired-key",
        session=session,
        on_auth_failed=failed,
    )

    async def run() -> None:
        with pytest.raises(LaMetricPrivateApiError) as error:
            await private.get_layout()
        assert error.value.status == 500
        with pytest.raises(LaMetricPrivateApiError) as error:
            await private._request("POST", "/login", authorised=False)
        assert error.value.status == 401

    asyncio.run(run())
    assert session.request.await_count == 2
    assert "Cookie" not in session.request.await_args_list[1].kwargs["headers"]
    failed.assert_not_called()


def test_private_client_does_not_retry_get_after_stream_starts() -> None:
    streaming = False
    session = MagicMock()

    async def reject(*args, **kwargs):
        nonlocal streaming
        streaming = True
        return MagicMock(status=401)

    session.request = AsyncMock(side_effect=reject)
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key="paired-key",
        session=session,
        is_streaming=lambda: streaming,
    )
    with pytest.raises(HomeAssistantError, match="stop the stream"):
        asyncio.run(private.get_layout())
    assert session.request.await_count == 1


def test_private_client_download_retries_with_paired_credentials() -> None:
    session = MagicMock()
    denied, accepted = MagicMock(status=401), MagicMock(status=200)

    async def chunks(_size):
        yield b"resource"

    accepted.content.iter_chunked = chunks
    contexts = []
    for response in (denied, accepted):
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=None)
        contexts.append(context)
    session.get.side_effect = contexts
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key="paired-key",
        session=session,
    )
    assert asyncio.run(private.download("http://192.0.2.1/resource")) == b"resource"
    cookies = [call.kwargs["headers"]["Cookie"] for call in session.get.call_args_list]
    assert cookies == [
        "no-auth-challenge=1; authorization=device-key:",
        "no-auth-challenge=1; authorization=paired-key:",
    ]


def test_private_auth_failure_raises_repair(device_state: DeviceState) -> None:
    coordinator = _make_coordinator(_FakeDevice(state=device_state))
    with patch.object(coordinator, "_async_set_issue") as issue:
        coordinator._async_private_auth_failed()
    assert coordinator.private_auth_failed is True
    issue.assert_called_once_with(
        "private_api_not_paired", translation_key="private_api_not_paired"
    )


def test_private_client_keeps_credentials_separate_for_concurrent_requests() -> None:
    session = MagicMock()
    calls = []

    async def request(method, url, *, json, headers):
        cookie = headers["Cookie"]
        calls.append((url, cookie))
        await asyncio.sleep(0)
        if url.endswith("/restricted") and "device-key:" in cookie:
            return MagicMock(status=401)
        return MagicMock(status=200, text=AsyncMock(return_value="{}"))

    session.request = AsyncMock(side_effect=request)
    private = StreamingPrivateDevice(
        host="192.0.2.1", key="device-key", paired_key="paired-key", session=session
    )

    async def run() -> None:
        await asyncio.gather(
            private._request("GET", "/restricted"), private._request("GET", "/open")
        )

    asyncio.run(run())
    assert (
        "http://192.0.2.1/open",
        "no-auth-challenge=1; authorization=device-key:",
    ) in calls
    assert (
        "http://192.0.2.1/restricted",
        "no-auth-challenge=1; authorization=paired-key:",
    ) in calls


def test_mask_download_retries_authentication_without_following_redirects(
    device_state: DeviceState,
) -> None:
    session = MagicMock()
    private = StreamingPrivateDevice(
        host="192.0.2.1",
        key="device-key",
        paired_key="paired-key",
        paired_password="password",
        session=session,
    )
    coordinator = _make_coordinator(_FakeDevice(state=device_state), private)

    async def chunks(_size):
        yield b"<svg/>"

    responses = [MagicMock(status=401), MagicMock(status=200)]
    responses[1].content.iter_chunked = chunks
    contexts = []
    for response in responses:
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=None)
        contexts.append(context)
    session.get.side_effect = contexts
    with (
        patch.object(
            private,
            "get_panel_masks",
            new_callable=AsyncMock,
            return_value=[
                {
                    "id": "1",
                    "name": "Mask",
                    "image": "/api/v1/resources/panel-masks/res/images/a.svg",
                }
            ],
        ),
        patch(
            "custom_components.lametric_hass_local.coordinator.async_get_clientsession",
            return_value=session,
        ),
    ):
        assert asyncio.run(coordinator.async_get_sky_mask_image("1")) == b"<svg/>"

    calls = session.get.call_args_list
    assert [call.kwargs["headers"]["Cookie"] for call in calls] == [
        "no-auth-challenge=1; authorization=device-key:",
        "no-auth-challenge=1; authorization=paired-key:password",
    ]
    assert all(call.kwargs["allow_redirects"] is False for call in calls)


@pytest.mark.parametrize("resource", ["layout", "catalog", "image"])
def test_streaming_rejects_uncached_layout_and_masks(
    device_state: DeviceState, resource: str
) -> None:
    coordinator, _ = _paused_coordinator(device_state, None)
    asyncio.run(coordinator.async_set_stream_active(True))
    if resource == "image":
        coordinator._mask_catalog = {"1": ("Lines", "/x.svg")}
        coordinator._last_mask_refresh = 0.0
    coro = (
        coordinator.async_get_sky_layout()
        if resource == "layout"
        else coordinator.async_get_sky_masks()
        if resource == "catalog"
        else coordinator.async_get_sky_mask_image("1")
    )
    with pytest.raises(HomeAssistantError, match="stop the stream"):
        asyncio.run(coro)
    cast(AsyncMock, coordinator.private_device.get_layout).assert_not_awaited()
    cast(AsyncMock, coordinator.private_device.get_panel_masks).assert_not_awaited()
