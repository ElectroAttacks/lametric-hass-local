"""Config flow for discovering and connecting LaMetric devices."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any, Self, cast, override

import probatio as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_MAC
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.ssdp import (
    ATTR_UPNP_FRIENDLY_NAME,
    ATTR_UPNP_SERIAL,
    SsdpServiceInfo,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util.network import is_link_local
from lametric import (
    BuiltinSound,
    DeviceModels,
    IconType,
    LaMetricApiError,
    LaMetricConnectionError,
    LaMetricDevice,
    LaMetricPrivateApiAuthError,
    LoginChallenge,
    Notification,
    NotificationData,
    NotificationPriority,
    NotificationSound,
    SimpleFrame,
)
from yarl import URL

from .const import (
    CONF_PRIVATE_KEY,
    CONF_PRIVATE_PASSWORD,
    DEVICES_URL,
    DOMAIN,
    LOGGER,
    PRIVATE_API_LOGIN_POLL_INTERVAL,
)
from .coordinator import LaMetricConfigEntry, LaMetricCoordinator

# Emoji swatches used to render the colors of a pick-color login challenge
# visually: the SelectSelector only supports plain-text labels, so the closest
# colored square (by RGB distance) is prefixed to the hex code.
_COLOR_SWATCHES: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("\U0001f7e5", (255, 0, 0)),  # 🟥 red
    ("\U0001f7e7", (255, 128, 0)),  # 🟧 orange
    ("\U0001f7e8", (255, 255, 0)),  # 🟨 yellow
    ("\U0001f7e9", (0, 255, 0)),  # 🟩 green
    ("\U0001f7e6", (0, 128, 255)),  # 🟦 blue
    ("\U0001f7ea", (160, 0, 255)),  # 🟪 purple
    ("\U0001f7eb", (139, 69, 19)),  # 🟫 brown
    ("\u2b1b", (0, 0, 0)),  # ⬛ black
    ("\u2b1c", (255, 255, 255)),  # ⬜ white
)


def _color_challenge_option(color: str) -> SelectOptionDict:
    """Build a select option showing a challenge color visually.

    ``color`` is a hex RGB string without "#", as offered by the device's
    pick-color login challenge. Unparsable values fall back to hex-only.
    """
    try:
        red, green, blue = (int(color[index : index + 2], 16) for index in (0, 2, 4))
    except IndexError, ValueError:
        return SelectOptionDict(value=color, label=f"#{color.upper()}")

    swatch, _ = min(
        _COLOR_SWATCHES,
        key=lambda entry: (
            (entry[1][0] - red) ** 2
            + (entry[1][1] - green) ** 2
            + (entry[1][2] - blue) ** 2
        ),
    )

    return SelectOptionDict(value=color, label=f"{swatch} #{color.upper()}")


class LaMetricConfigFlowHandler(ConfigFlow, domain=DOMAIN):
    """Handle setup, discovery, and reauthentication for LaMetric devices."""

    VERSION = 1

    discovered_host: str
    discovered_name: str
    discovered: bool = False

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> LaMetricOptionsFlowHandler:
        """Get the options flow for pairing the undocumented Private API."""
        return LaMetricOptionsFlowHandler()

    @override
    def is_matching(self, other_flow: Self) -> bool:
        """Match concurrent flows that target the same discovered device."""
        return bool(
            self.discovered
            and other_flow.discovered
            and getattr(self, "discovered_host", None)
            and self.discovered_host == getattr(other_flow, "discovered_host", None)
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle device discovery coming from DHCP."""

        if discovery_info.macaddress is None:
            return self.async_abort(reason="invalid_discovery_info")

        mac = format_mac(discovery_info.macaddress)

        # Check if we've already configured a device with this MAC address
        for entry in self._async_current_entries():
            existing_mac = cast(str | None, entry.data.get(CONF_MAC))
            if existing_mac is not None and format_mac(existing_mac) == mac:
                # Every DHCP packet of the device lands here. Reloading for an
                # unchanged address would recreate the coordinator and stop a
                # running stream, so only act when the address really changed.
                if entry.data.get(CONF_HOST) != discovery_info.ip:
                    self.hass.config_entries.async_update_entry(
                        entry, data=entry.data | {CONF_HOST: discovery_info.ip}
                    )

                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(entry.entry_id)
                    )

                return self.async_abort(reason="already_configured")

        # New device discovered via DHCP
        self.discovered_host = discovery_info.ip
        self.discovered_name = discovery_info.hostname
        self.discovered = True

        return await self.async_step_manual()

    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle device discovery coming from SSDP."""

        url = URL(discovery_info.ssdp_location or "")

        serial = discovery_info.upnp.get(ATTR_UPNP_SERIAL)

        if url.host is None or not serial:
            return self.async_abort(reason="invalid_discovery_info")

        if is_link_local(ip_address(url.host)):
            return self.async_abort(reason="link_local_not_supported")

        await self.async_set_unique_id(serial)

        self._abort_if_unique_id_configured(updates={CONF_HOST: url.host})
        self.context.update(
            {
                "title_placeholders": {
                    "name": discovery_info.upnp.get(
                        ATTR_UPNP_FRIENDLY_NAME, "LaMetric TIME"
                    ),
                },
                "configuration_url": "https://developer.lametric.com",
            }
        )

        self.discovered = True
        self.discovered_host = str(url.host)
        self.discovered_name = str(
            discovery_info.upnp.get(ATTR_UPNP_FRIENDLY_NAME, "LaMetric TIME")
        )

        return await self.async_step_manual()

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle device discovery coming from Zeroconf."""

        if is_link_local(discovery_info.ip_address):
            return self.async_abort(reason="link_local_address")

        self._async_abort_entries_match({CONF_HOST: discovery_info.host})

        self.context.update(
            {
                "title_placeholders": {
                    "name": discovery_info.name.removesuffix(
                        "._lametric-api._tcp.local."
                    ),
                },
                "configuration_url": "https://developer.lametric.com",
            }
        )

        self.discovered = True
        self.discovered_host = discovery_info.host
        self.discovered_name = discovery_info.name.removesuffix(
            "._lametric-api._tcp.local."
        )

        return await self.async_step_manual()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start the flow from the user-initiated entry point."""

        return await self.async_step_manual(user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start the flow for reauthentication."""

        return await self.async_step_manual()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start the flow to update the host and/or API key of an entry.

        Unlike reauth, this also shows the host field - prefilled with the
        current value - so a device that moved to a new IP outside of DHCP
        discovery's reach can be fixed without removing and re-adding it.
        """

        return await self.async_step_manual()

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the manual entry form and validate host/API key on submit."""

        validation_errors: dict[str, str] = {}

        if user_input is not None:
            if self.discovered:
                host = self.discovered_host
            elif self.source == SOURCE_REAUTH:
                host = self._get_reauth_entry().data[CONF_HOST]
            else:
                host = user_input[CONF_HOST]

            try:
                return await self._async_step_create_entry(
                    host, user_input[CONF_API_KEY]
                )

            except AbortFlow:
                raise

            except LaMetricConnectionError as error:
                LOGGER.error(
                    "Connection error while validating LaMetric device at %s: %s",
                    host,
                    error,
                )

                validation_errors["base"] = "cannot_connect"

            except Exception:
                LOGGER.exception(
                    "Unexpected error validating LaMetric device at %s", host
                )

                validation_errors["base"] = "unknown"

        schema: vol.Schema = vol.Schema(
            {
                vol.Required(CONF_API_KEY): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                )
            }
        )

        if not self.discovered and self.source != SOURCE_REAUTH:
            schema = schema.extend({vol.Required(CONF_HOST): TextSelector()})

            if self.source == SOURCE_RECONFIGURE:
                schema = self.add_suggested_values_to_schema(
                    schema, {CONF_HOST: self._get_reconfigure_entry().data[CONF_HOST]}
                )

        return self.async_show_form(
            step_id="manual",
            data_schema=schema,
            description_placeholders={"devices_url": DEVICES_URL},
            errors=validation_errors,
        )

    async def _async_step_create_entry(
        self, host: str, api_key: str
    ) -> ConfigFlowResult:
        """Connect to the device, send a welcome notification, and persist the entry.

        Sends a notification on the device to confirm connectivity before
        creating or updating the config entry. On reauth or reconfigure,
        reloads the existing entry instead of creating a new one.
        """

        device = LaMetricDevice(
            host=host, api_key=api_key, session=async_get_clientsession(self.hass)
        )

        state = await device.state

        if self.source == SOURCE_RECONFIGURE:
            await self.async_set_unique_id(state.serial_number, raise_on_progress=False)
            self._abort_if_unique_id_mismatch()

        elif self.source != SOURCE_REAUTH:
            await self.async_set_unique_id(state.serial_number, raise_on_progress=False)

            self._abort_if_unique_id_configured(
                updates={CONF_HOST: device.host, CONF_API_KEY: device.api_key}
            )

        await device.send_notification(
            notification=Notification(
                priority=NotificationPriority.CRITICAL,
                icon_type=IconType.INFO,
                model=NotificationData(
                    cycles=2,
                    frames=[
                        SimpleFrame(text="Connected to Home Assistant!", icon=7956)
                    ],
                    sound=BuiltinSound(id=NotificationSound.WIN),
                ),
            )
        )

        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates={CONF_HOST: device.host, CONF_API_KEY: device.api_key},
            )

        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                data_updates={CONF_HOST: device.host, CONF_API_KEY: device.api_key},
            )

        return self.async_create_entry(
            title=state.name,
            data={
                CONF_API_KEY: device.api_key,
                CONF_HOST: device.host,
                CONF_MAC: state.wifi.mac,
            },
        )


class LaMetricOptionsFlowHandler(OptionsFlow):
    """Options flow to pair the undocumented Private API (``/api/v1``).

    Some Private API endpoints reject the device API key and require a
    dedicated login obtained through the same challenge the device's own web
    admin and the LaMetric app use: the user presses the device's button,
    enters its password, or picks the color currently shown on its display.
    The result (a key/password pair) is stored on the config entry and used
    when the device API key is rejected by a Private API endpoint.
    """

    _challenge: LoginChallenge | None = None
    _pair_task: asyncio.Task[str] | None = None

    @property
    def _coordinator(self) -> LaMetricCoordinator:
        """Return the coordinator owning the device and Private API clients."""
        return cast(LaMetricConfigEntry, self.config_entry).runtime_data

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start pairing directly, or offer to re-pair/forget when already paired."""

        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="cannot_connect")

        # The legacy TIME (model "LM ...") only offers the web_admin password
        # challenge, and that password is not known to the user - the Private
        # API can never be paired there, so don't offer it at all.
        if self._coordinator.data.model == DeviceModels.LEGACY_TIME:
            return self.async_abort(reason="not_supported")

        if (user_input and user_input.get("pair")) or not self.config_entry.data.get(
            CONF_PRIVATE_KEY
        ):
            return await self.async_step_pair()

        return self.async_show_menu(step_id="init", menu_options=["pair", "forget"])

    async def async_step_forget(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove the stored Private API credentials and reload the entry."""

        data = dict(self.config_entry.data)
        data.pop(CONF_PRIVATE_KEY, None)
        data.pop(CONF_PRIVATE_PASSWORD, None)

        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

        return self.async_create_entry(title="", data={})

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain the login options before requesting a device challenge."""

        if user_input is None:
            return self.async_show_form(step_id="pair", data_schema=vol.Schema({}))

        coordinator = self._coordinator

        try:
            self._challenge = await coordinator.private_device.request_login()
        except LaMetricApiError:
            return self.async_abort(reason="cannot_connect")

        if self._challenge.type == "password":
            return await self.async_step_pair_password()
        if self._challenge.type == "pick_color":
            return await self.async_step_pair_color()
        return await self.async_step_pair_wait()

    async def async_step_pair_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the device password the login challenge wants."""

        assert self._challenge is not None

        if user_input is not None:
            coordinator = self._coordinator

            try:
                await coordinator.private_device.answer_login(
                    self._challenge.uuid, {"password": user_input["password"]}
                )
            except LaMetricPrivateApiAuthError:
                return self.async_abort(reason="pair_failed")
            except LaMetricApiError:
                return self.async_abort(reason="cannot_connect")

            return await self.async_step_pair_wait()

        return self.async_show_form(
            step_id="pair_password",
            data_schema=vol.Schema(
                {
                    vol.Required("password"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
        )

    async def async_step_pair_color(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which of the offered colors is currently shown on the device."""

        assert self._challenge is not None

        if user_input is not None:
            coordinator = self._coordinator

            try:
                await coordinator.private_device.answer_login_color(
                    self._challenge.uuid, user_input["color"]
                )
            except LaMetricApiError:
                return self.async_abort(reason="cannot_connect")

            return await self.async_step_pair_wait()

        colors = self._challenge.colors or []

        return self.async_show_form(
            step_id="pair_color",
            data_schema=vol.Schema(
                {
                    vol.Required("color"): SelectSelector(
                        SelectSelectorConfig(
                            options=[_color_challenge_option(color) for color in colors]
                        )
                    )
                }
            ),
        )

    async def async_step_pair_wait(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Poll the challenge while the device waits for it to be confirmed."""

        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(
                self._async_poll_challenge(), eager_start=False
            )

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair_wait",
                progress_action="pair_wait",
                progress_task=self._pair_task,
            )

        try:
            state = self._pair_task.result()
        except LaMetricApiError, HomeAssistantError:
            return self.async_show_progress_done(next_step_id="pair_failed")

        if state != "resolved":
            return self.async_show_progress_done(next_step_id="pair_failed")

        return self.async_show_progress_done(next_step_id="pair_finish")

    async def _async_poll_challenge(self) -> str:
        """Poll the challenge state until it is no longer in progress."""

        assert self._challenge is not None
        coordinator = self._coordinator

        while True:
            state = await coordinator.private_device.login_state(self._challenge.uuid)

            if state != "in-progress":
                return state

            await asyncio.sleep(PRIVATE_API_LOGIN_POLL_INTERVAL.total_seconds())

    async def async_step_pair_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Exchange the resolved challenge for credentials and store them."""

        assert self._challenge is not None
        coordinator = self._coordinator

        try:
            key, password = await coordinator.private_device.finish_login(
                self._challenge.uuid
            )
        except LaMetricApiError:
            return self.async_abort(reason="cannot_connect")

        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_PRIVATE_KEY: key,
                CONF_PRIVATE_PASSWORD: password,
            },
        )
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

        return self.async_create_entry(title="", data={})

    async def async_step_pair_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Abort after the challenge expired, was canceled, or otherwise failed."""

        return self.async_abort(reason="pair_failed")
