# Enedis gateway

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)
![GitHub release](https://img.shields.io/github/release/Cyr-ius/hass-myelectricaldata)
![downloads](https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.myelectricaldata.total)

This a _custom component_ for [Home Assistant](https://www.home-assistant.io/).

With Enedis, get data from [MyElectricalData](https://www.v2.myelectricaldata.fr)

There is currently support for the following device types within Home Assistant:

- Power_sensor
- Cost sensor
- Data for HA Energy graph

### HACS

Once HACS is installed, click on the 3 dots at the top right

Add custom repositories

    Integration : https://github.com/Cyr-ius/hass-myelectricaldata

## Features

- Supports the consumption and production of Linky meters

- Supports multiple billing ranges in consumption mode.

- Possibility of defining the cost of tariffs on the energy produced, consumed, peak hours, off-peak hours.

- Possibility to add a specific price on a time slot

- Off-peak hours (HP/HC and Tempo) taken from MyElectricalData (your Enedis
  contract, else the hours set on your MyElectricalData account) and kept up to
  date automatically, or your own ranges

- Consumption priced with the offer selected for your PDL on MyElectricalData:
  its prices and monthly subscription follow MyElectricalData price changes.
  You can also enter your own prices to override them; the "Monthly
  subscription" field then stays optional (empty follows the selected offer,
  0 leaves it out)

- Compare the offers of the MyElectricalData catalogue with your real
  consumption (`myelectricaldata.compare_offers`)

- Self-consumption balance of a producing PDL
  (`myelectricaldata.self_consumption`)

- Daily API quotas of your MyElectricalData account exposed on the
  "Last API Call" sensor

## Configuration

The preferred way to setup the platform is by enabling the discovery component.
Add your equipment via the Integration menu

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=myelectricaldata)

### Credentials

The integration uses the MyElectricalData v2 API, which authenticates with
OAuth 2.0 client credentials. Create them on the "Mon compte" page of
[MyElectricalData](https://www.v2.myelectricaldata.fr): you get a **Client ID**
and a **Client secret** (the secret is shown once and can be regenerated
there). Your PDL must be registered and active on that account.

### Upgrading from 2.x

Version 3.0.0 is a breaking change: the personal token used by 2.x no longer
works and cannot be converted.

1. Create your client credentials as described above.
2. Update the integration and restart Home Assistant.
3. Home Assistant shows a **Re-authentication required** notification for each
   MyElectricalData entry. Open it and enter the Client ID and Client secret.

Your settings, tariffs, off-peak ranges and statistics are kept. Until you
re-authenticate, the entry stays unavailable and no data is collected.

### Within the Options menu:

Days ranges must be set from midnight to midnight - 1. (00:00:00 - 23:59:59)

Example :
My contract stipulates off-peak hours from 01H30 to 08H00 and from 12H30 to 14H30.

![image](https://user-images.githubusercontent.com/1258123/233062369-ab7e4c4d-026e-4239-87c2-8053d3f005cc.png)
![image](https://user-images.githubusercontent.com/1258123/233062469-d8b3bd9e-ea52-4a2d-bba2-026ec6b8c0d3.png)
![image](https://user-images.githubusercontent.com/1258123/233062536-4082587d-9993-4ece-9d03-c3c10f8195ba.png)
![image](https://user-images.githubusercontent.com/1258123/233062609-4bc02fbc-6243-40c1-9723-0ea186df28fc.png)
![image](https://user-images.githubusercontent.com/1258123/233062682-f68706ec-1178-43e1-b8e5-979ce5bb5d10.png)

## Actions

### Compare offers

`myelectricaldata.compare_offers` prices your consumption with every offer of
the MyElectricalData catalogue and returns them from the cheapest (EUR incl.
VAT: energy, prorated subscription and total). The subscribed power and the
off-peak hours come from your Enedis contract. With a load curve, `BASE`,
`HC_HP` and `TEMPO` offers are priced; with daily data only, `BASE` ones. The
offer selected for your PDL is flagged `selected` and repeated in
`selected_offer` with its rank.

```yaml
action: myelectricaldata.compare_offers
data:
  entry: <config entry id>
  start_date: "2025-12-01" # optional, one year before end_date by default
  end_date: "2026-12-01" # optional (excluded), today by default
  offer_types: [base, hc_hp] # optional, all by default
  provider: EDF # optional
  limit: 5 # optional, 10 by default
response_variable: offers
```

### Self-consumption

`myelectricaldata.self_consumption` crosses the consumption and production
load curves of the period: consumed, produced, self-consumed energy, surplus
fed into the grid, energy drawn from it (kWh), self-consumption and
self-sufficiency rates (%).

```yaml
action: myelectricaldata.self_consumption
data:
  entry: <config entry id>
  start_date: "2026-06-01" # optional, one year before end_date by default
  end_date: "2026-09-01" # optional (excluded), today by default
response_variable: balance
```

Both actions call the MyElectricalData API and count against your daily quota.
