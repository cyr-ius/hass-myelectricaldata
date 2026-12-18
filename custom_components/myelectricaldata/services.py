"""Helper module."""

import logging
from datetime import date, time, timedelta
from datetime import datetime as dt
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
from myelectricaldatapy import (
    Enedis,
    EnedisByPDL,
    EnedisException,
    EnergyCollect,
    OfferCost,
    async_compare_offers,
    self_consumption,
)
from myelectricaldatapy.const import (
    ATTR_OFFPEAK,
    ATTR_PRICE,
    ATTR_STANDARD,
    ATTR_TEMPO,
    DAILY_CONSUM,
    DAILY_PROD,
    DETAIL_CONSUM,
    DETAIL_PROD,
)

from .const import (
    CLEAR_SERVICE,
    COMPARE_OFFERS_SERVICE,
    CONF_AUTH,
    CONF_CONSUMPTION,
    CONF_END_DATE,
    CONF_ENTRY,
    CONF_LIMIT,
    CONF_OFF_PRICE,
    CONF_OFFER_TYPES,
    CONF_PDL,
    CONF_PRODUCTION,
    CONF_PROVIDER,
    CONF_SERVICE,
    CONF_START_DATE,
    CONF_STATISTIC_ID,
    CONF_SUBSCRIPTION,
    DOMAIN,
    FETCH_SERVICE,
    OFFER_TYPES,
    REBUILD_SERVICE,
    SELF_CONSUMPTION_SERVICE,
)
from .helpers import (
    async_clear_statistics_range,
    async_get_last_infos,
    async_import_sensor_statistics,
    async_rebuild_statistics,
    build_sensor_items,
    collected_intervals,
    read_prices,
)

_LOGGER = logging.getLogger(__name__)

# Enedis keeps at most 36 months of history: a longer fetch only spends quota.
MAX_FETCH_PERIOD = timedelta(days=3 * 366)


def _valid_fetch_period(data: dict[str, Any]) -> dict[str, Any]:
    """Reject an empty, reversed or overlong fetch_data period."""
    start = dt_util.as_utc(data[CONF_START_DATE])
    end = dt_util.as_utc(data[CONF_END_DATE])
    if start >= end:
        raise vol.Invalid("The start date must be before the end date")
    if end - start > MAX_FETCH_PERIOD:
        raise vol.Invalid("The period cannot exceed 3 years")
    return data


HISTORY_SERVICE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(CONF_ENTRY): str,
            vol.Required(CONF_SERVICE): vol.In(
                [DAILY_CONSUM, DETAIL_CONSUM, DAILY_PROD, DETAIL_PROD]
            ),
            vol.Required(CONF_START_DATE): cv.datetime,
            vol.Required(CONF_END_DATE): cv.datetime,
            vol.Optional(ATTR_PRICE): cv.positive_float,
            vol.Optional(CONF_OFF_PRICE): cv.positive_float,
        }
    ),
    _valid_fetch_period,
)
CLEAR_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_STATISTIC_ID): str,
        vol.Optional(CONF_START_DATE): cv.datetime,
        vol.Optional(CONF_END_DATE): cv.datetime,
    }
)

# Period analysed by compare_offers / self_consumption when none is given.
DEFAULT_PERIOD_DAYS = 365
DEFAULT_OFFERS_LIMIT = 10

COMPARE_OFFERS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ENTRY): str,
        vol.Optional(CONF_START_DATE): cv.date,
        vol.Optional(CONF_END_DATE): cv.date,
        vol.Optional(CONF_OFFER_TYPES): vol.All(
            cv.ensure_list, [vol.All(vol.Upper, vol.In(list(OFFER_TYPES.values())))]
        ),
        vol.Optional(CONF_PROVIDER): cv.string,
        vol.Optional(CONF_LIMIT, default=DEFAULT_OFFERS_LIMIT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=100)
        ),
    }
)
SELF_CONSUMPTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ENTRY): str,
        vol.Optional(CONF_START_DATE): cv.date,
        vol.Optional(CONF_END_DATE): cv.date,
    }
)


def _entry_with_credentials(
    hass: HomeAssistant, entry_id: str
) -> tuple[ConfigEntry, str, str]:
    """Return the config entry and its OAuth 2.0 client credentials."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError("Config entry not found")
    auth = entry.options.get(CONF_AUTH, {})
    if not auth.get(CONF_CLIENT_ID) or not auth.get(CONF_CLIENT_SECRET):
        raise ServiceValidationError(
            "MyElectricalData client credentials are missing, "
            "re-authenticate the integration first"
        )
    return entry, auth[CONF_CLIENT_ID], auth[CONF_CLIENT_SECRET]


def _create_client(hass: HomeAssistant, client_id: str, client_secret: str) -> Enedis:
    """Return a MyElectricalData client sharing Home Assistant's session."""
    return Enedis(
        client_id=client_id,
        client_secret=client_secret,
        session=async_create_clientsession(hass),
        timeout=30,
    )


def _period(call: ServiceCall) -> tuple[dt, dt]:
    """Return the [start, end) period of a call, the last year by default.

    Enedis publishes data up to yesterday, so the default end is today.
    """
    end: date = call.data.get(CONF_END_DATE) or dt_util.now().date()
    start: date = call.data.get(CONF_START_DATE) or end - timedelta(
        days=DEFAULT_PERIOD_DAYS
    )
    if start >= end:
        raise ServiceValidationError("The start date must be before the end date")
    return dt.combine(start, time.min), dt.combine(end, time.min)


def _offer_cost_row(
    cost: OfferCost, rank: int, providers: dict[str, str], selected_id: str | None
) -> dict[str, Any]:
    """Return one priced offer of the compare_offers response."""
    offer = cost.offer
    provider = offer.provider_id
    return {
        "rank": rank,
        "id": offer.id,
        "provider": providers.get(provider, provider) if provider else None,
        "name": offer.name,
        "offer_type": offer.offer_type,
        "power_kva": offer.power_kva,
        "energy_cost": round(cost.energy_cost, 2),
        "subscription_cost": round(cost.subscription_cost, 2),
        "total": round(cost.total, 2),
        "kwh": round(cost.kwh, 3),
        "kwh_offpeak": round(cost.kwh_offpeak, 3),
        "months": round(cost.months, 2),
        "selected": offer.id == selected_id,
    }


async def _async_provider_names(api: Enedis) -> dict[str, str]:
    """Return the provider names by id; an unreadable list only loses names."""
    try:
        return {item.id: item.name for item in await api.async_get_providers()}
    except EnedisException as error:
        _LOGGER.debug("Providers unavailable: %s", error)
        return {}


async def _async_selected_offer_id(
    entry: ConfigEntry, api: Enedis, pdl: str
) -> str | None:
    """Return the id of the offer selected for the PDL on MyElectricalData.

    Read from the running coordinator when the entry is loaded, so no API call
    is spent on it.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if (client := getattr(coordinator, "api", None)) is not None:
        return client.offer.id if client.offer is not None else None
    try:
        offer = await api.async_get_selected_offer(pdl)
    except EnedisException as error:
        _LOGGER.debug("Selected offer unavailable: %s", error)
        return None
    return offer.id if offer is not None else None


async def async_services(hass: HomeAssistant):
    """Register services."""

    @callback
    async def async_reload_history(call: ServiceCall) -> None:
        """Load data in statistics table."""
        entry, client_id, client_secret = _entry_with_credentials(
            hass, call.data[CONF_ENTRY]
        )
        service: EnergyCollect = call.data[CONF_SERVICE]
        options = entry.options
        pdl = entry.data[CONF_PDL]
        start_date = call.data[CONF_START_DATE]
        end_date = call.data[CONF_END_DATE]
        mode = (
            CONF_CONSUMPTION
            if service in [DAILY_CONSUM, DETAIL_CONSUM]
            else CONF_PRODUCTION
        )
        intervals = collected_intervals(options, mode)

        # Set price: use the call's override if given, otherwise fall back to
        # the tariff configured via the config/options flow (the source of
        # truth).
        if price := call.data.get(ATTR_PRICE):
            prices = {ATTR_STANDARD: {ATTR_PRICE: price}}
            if len(intervals) != 0 and (off_price := call.data.get(CONF_OFF_PRICE)):
                prices.update({ATTR_OFFPEAK: {ATTR_PRICE: off_price}})
            else:
                intervals = []
        else:
            tempo = mode == CONF_CONSUMPTION and (
                options[CONF_AUTH][CONF_SUBSCRIPTION] == ATTR_TEMPO
            )
            prices = read_prices(options, mode, service, intervals, tempo)

        # Get sensor items for this mode/service
        # Always priced: by the given/stored tariff, or by the offer (None).
        items = build_sensor_items(hass, mode, pdl, service, intervals, has_price=True)

        api = EnedisByPDL(
            pdl=pdl,
            client_id=client_id,
            client_secret=client_secret,
            subscription=options[CONF_AUTH][CONF_SUBSCRIPTION],
            session=async_create_clientsession(hass),
            timeout=30,
        )

        # Get last sum and price
        _, sum_values, sum_prices = await async_get_last_infos(hass, items)

        # Set api collector
        api.set_data_fetch(
            service,
            start=start_date,
            end=end_date,
            intervals=intervals,
            prices=prices,
            cum_value=sum_values,
            cum_price=sum_prices,
        )

        # Update data
        await api.async_update()
        # Import statistics onto their own sensor entity, then rebuild the
        # cumulative sum from scratch so a chunk imported out of order (e.g.
        # backfilling several date ranges over several days to stay under
        # the daily API quota) reconnects cleanly with what's already there.
        if api.has_collected:
            await async_import_sensor_statistics(hass, items, api.stats)
            await async_rebuild_statistics(hass, items)

    @callback
    async def async_clear(call: ServiceCall) -> None:
        """Clear data in database, optionally restricted to a date range."""
        statistic_id = call.data[CONF_STATISTIC_ID]
        if not statistic_id.startswith(f"sensor.{DOMAIN}_"):
            _LOGGER.error("Statistic_id is incorrect %s", statistic_id)
            return
        start_date = call.data.get(CONF_START_DATE)
        end_date = call.data.get(CONF_END_DATE)
        if start_date or end_date:
            async_clear_statistics_range(
                hass, {statistic_id}, start=start_date, end=end_date
            )
        else:
            get_instance(hass).async_clear_statistics([statistic_id])

    @callback
    async def async_rebuild(call: ServiceCall) -> None:
        """Recompute a statistic's cumulative sum from its own local history.

        Purely local (rereads what's already in the recorder database), no
        Enedis API call involved - fixes a sum left discontinuous by a manual
        adjustment or an out-of-order backfill without spending API quota.
        """
        statistic_id = call.data[CONF_STATISTIC_ID]
        if not statistic_id.startswith(f"sensor.{DOMAIN}_"):
            _LOGGER.error("Statistic_id is incorrect %s", statistic_id)
            return
        kind = "cost" if statistic_id.endswith("_cost") else "energy"
        await async_rebuild_statistics(
            hass, [{"entity_id": statistic_id, "kind": kind}]
        )

    async def async_compare(call: ServiceCall) -> ServiceResponse:
        """Price the PDL consumption with the offers of the catalogue.

        Offers are returned from the cheapest; the subscribed power and the
        off-peak hours come from the Enedis contract.
        """
        entry, client_id, client_secret = _entry_with_credentials(
            hass, call.data[CONF_ENTRY]
        )
        pdl = entry.data[CONF_PDL]
        start, end = _period(call)
        api = _create_client(hass, client_id, client_secret)
        try:
            costs = await async_compare_offers(
                api,
                pdl,
                start,
                end,
                offer_types=call.data.get(CONF_OFFER_TYPES),
                provider=call.data.get(CONF_PROVIDER),
            )
        except EnedisException as error:
            raise HomeAssistantError(
                f"Could not compare the offers: {error}"
            ) from error

        providers = await _async_provider_names(api)
        selected_id = await _async_selected_offer_id(entry, api, pdl)
        rows = [
            _offer_cost_row(cost, rank, providers, selected_id)
            for rank, cost in enumerate(costs, start=1)
        ]
        return {
            "pdl": pdl,
            "start": start.date().isoformat(),
            "end": end.date().isoformat(),
            "count": len(rows),
            "offers": rows[: call.data[CONF_LIMIT]],
            "selected_offer": next((row for row in rows if row["selected"]), None),
        }

    async def async_self_consumption(call: ServiceCall) -> ServiceResponse:
        """Cross the consumption and production load curves of the PDL."""
        entry, client_id, client_secret = _entry_with_credentials(
            hass, call.data[CONF_ENTRY]
        )
        pdl = entry.data[CONF_PDL]
        start, end = _period(call)
        api = _create_client(hass, client_id, client_secret)
        try:
            consumption = await api.async_get_details_consumption(pdl, start, end)
            production = await api.async_get_details_production(pdl, start, end)
            if consumption is None or production is None:
                raise HomeAssistantError(
                    "Self-consumption needs both the consumption and the "
                    "production load curves of the period"
                )
            balance = self_consumption(consumption, production)
        except EnedisException as error:
            raise HomeAssistantError(
                f"Could not compute the self-consumption: {error}"
            ) from error

        def _rate(value: float | None) -> float | None:
            return round(value * 100, 2) if value is not None else None

        return {
            "pdl": pdl,
            "start": start.date().isoformat(),
            "end": end.date().isoformat(),
            "consumption_kwh": round(balance.consumption_kwh, 3),
            "production_kwh": round(balance.production_kwh, 3),
            "self_consumed_kwh": round(balance.self_consumed_kwh, 3),
            "surplus_kwh": round(balance.surplus_kwh, 3),
            "grid_import_kwh": round(balance.grid_import_kwh, 3),
            "self_consumption_rate": _rate(balance.self_consumption_rate),
            "self_sufficiency_rate": _rate(balance.self_sufficiency_rate),
        }

    hass.services.async_register(
        DOMAIN,
        COMPARE_OFFERS_SERVICE,
        async_compare,
        schema=COMPARE_OFFERS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SELF_CONSUMPTION_SERVICE,
        async_self_consumption,
        schema=SELF_CONSUMPTION_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    # These services delete or rewrite recorder statistics, or spend the
    # owner's daily API quota: only administrators may call them.
    async_register_admin_service(
        hass, DOMAIN, FETCH_SERVICE, async_reload_history, HISTORY_SERVICE_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, CLEAR_SERVICE, async_clear, CLEAR_SERVICE_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, REBUILD_SERVICE, async_rebuild, CLEAR_SERVICE_SCHEMA
    )
