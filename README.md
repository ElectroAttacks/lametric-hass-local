# lametric-hass-local

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/default)
[![GitHub Release](https://img.shields.io/github/v/release/ElectroAttacks/lametric-hass-local)](https://github.com/ElectroAttacks/lametric-hass-local/releases)
[![GitHub Downloads](https://img.shields.io/github/downloads/ElectroAttacks/lametric-hass-local/total)](https://github.com/ElectroAttacks/lametric-hass-local/releases)
[![License](https://img.shields.io/github/license/ElectroAttacks/lametric-hass-local)](https://github.com/ElectroAttacks/lametric-hass-local/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-electroattacks.github.io-blue)](https://electroattacks.github.io/lametric-hass-local/)

Local Home Assistant integration for LaMetric devices using the device API
(`lametric-py`) with Zeroconf / SSDP / DHCP discovery and a manual config flow.

## Requirements

- Home Assistant 2026.12.0 or later
- A LaMetric device on the local network
- `lametric-py ≥ 1.4.1` (installed automatically as a dependency)

## Development

For local development with `uv sync --dev`, use Python 3.14.2 or later.

## Installation

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=lametric-hass-local&category=Integration&owner=ElectroAttacks)

Install directly from the HACS default store or copy `custom_components/lametric_hass_local/` manually
into your HA `custom_components/` folder and restart Home Assistant.

## Setup

Add the integration in Home Assistant and enter the device host plus API key.
If discovery already found the device, only the API key is required.

The API key is available in the LaMetric mobile app under Device -> Settings -> Wi-Fi,
or in the developer portal at https://developer.lametric.com/user/devices.

### Private API pairing

Some settings require a separate Private API login. In the integration's
**Configure** menu, select **Pair the Private API** and follow the device's
challenge. For password-based pairing on supported SKY devices, first sign in
to the LaMetric app or the device's local web portal. Open **Device Web
Portal**, change **Sign in with** from **Challenge** to **Password**, set a
strong, unique password and save. Enter that device password when Home
Assistant asks for it; it is not the device API key.

The integration tries the API key first and uses the paired credentials if an
endpoint rejects it. If both are rejected, Home Assistant offers pairing again
under **Settings → System → Repairs**. A color-based login reportedly
required pairing again after about eight hours; the exact lifetime is not verified.
Using a password avoids another color selection when re-pairing, but does not
guarantee permanent access or automatically renew expired credentials.

## Documentation

Full documentation — including configuration, entities, services, pixel streaming, and contributing — is available at
**[electroattacks.github.io/lametric-hass-local](https://electroattacks.github.io/lametric-hass-local/)**.
