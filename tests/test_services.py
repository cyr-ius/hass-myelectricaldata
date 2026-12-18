"""Tests for custom_components.myelectricaldata.services."""

from __future__ import annotations

from datetime import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.util import dt as dt_util
from myelectricaldatapy import (
    ATTR_PRICE,
    ATTR_STANDARD,
    DAILY_CONSUM,
    EnedisException,
    EnergyOffer,
    EnergyProvider,
    OfferCost,
    SelfConsumption,
)

from custom_components.myelectricaldata.const import (
    CLEAR_SERVICE,
    COMPARE_OFFERS_SERVICE,
    CONF_AUTH,
    CONF_END_DATE,
    CONF_ENTRY,
    CONF_LIMIT,
    CONF_OFFER_TYPES,
    CONF_SERVICE,
    CONF_START_DATE,
    CONF_STATISTIC_ID,
    DOMAIN,
    FETCH_SERVICE,
    REBUILD_SERVICE,
    SELF_CONSUMPTION_SERVICE,
)
from custom_components.myelectricaldata.services import async_services

SERVICES = "custom_components.myelectricaldata.services"


def _make_api_mock() -> MagicMock:
    api = MagicMock()
    api.set_data_fetch = MagicMock()
    api.async_update = AsyncMock()
    api.has_collected = True
    api.stats = {}
    return api


async def test_async_services_registers_all_services(hass):
    """fetch_data, clear_data and rebuild_data all get registered."""
    await async_services(hass)
    assert hass.services.has_service(DOMAIN, FETCH_SERVICE)
    assert hass.services.has_service(DOMAIN, CLEAR_SERVICE)
    assert hass.services.has_service(DOMAIN, REBUILD_SERVICE)
    assert hass.services.has_service(DOMAIN, COMPARE_OFFERS_SERVICE)
    assert hass.services.has_service(DOMAIN, SELF_CONSUMPTION_SERVICE)


async def test_reload_history_raises_when_entry_missing(hass):
    """Calling fetch_data with an unknown entry_id raises a validation error."""
    await async_services(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            FETCH_SERVICE,
            {
                CONF_ENTRY: "unknown-entry-id",
                CONF_SERVICE: DAILY_CONSUM,
                CONF_START_DATE: dt(2026, 1, 1),  # noqa: DTZ001
                CONF_END_DATE: dt(2026, 1, 2),  # noqa: DTZ001
            },
            blocking=True,
        )


@pytest.mark.parametrize(
    ("service", "start", "end"),
    [
        ("unknown_service", dt(2026, 1, 1), dt(2026, 1, 2)),  # noqa: DTZ001
        (DAILY_CONSUM, dt(2026, 1, 2), dt(2026, 1, 1)),  # noqa: DTZ001
        (DAILY_CONSUM, dt(2026, 1, 1), dt(2026, 1, 1)),  # noqa: DTZ001
        (DAILY_CONSUM, dt(2020, 1, 1), dt(2026, 1, 1)),  # noqa: DTZ001
    ],
    ids=["unknown-service", "reversed", "empty", "longer-than-3-years"],
)
async def test_reload_history_rejects_invalid_input(hass, service, start, end):
    """fetch_data refuses an unknown service and an invalid or overlong period."""
    await async_services(hass)
    with (
        patch(f"{SERVICES}.EnedisByPDL") as mock_api,
        pytest.raises(vol.Invalid),
    ):
        await hass.services.async_call(
            DOMAIN,
            FETCH_SERVICE,
            {
                CONF_ENTRY: "entry",
                CONF_SERVICE: service,
                CONF_START_DATE: start,
                CONF_END_DATE: end,
            },
            blocking=True,
        )
    mock_api.assert_not_called()


async def test_reload_history_uses_explicit_price_and_imports_statistics(
    recorder_mock, hass, config_entry
):
    """An explicit price override is used and results get imported + rebuilt."""
    config_entry.add_to_hass(hass)
    await async_services(hass)

    api = _make_api_mock()
    with (
        patch(
            "custom_components.myelectricaldata.services.EnedisByPDL", return_value=api
        ),
        patch(
            "custom_components.myelectricaldata.services.async_import_sensor_statistics",
            new=AsyncMock(),
        ) as mock_import,
        patch(
            "custom_components.myelectricaldata.services.async_rebuild_statistics",
            new=AsyncMock(),
        ) as mock_rebuild,
    ):
        await hass.services.async_call(
            DOMAIN,
            FETCH_SERVICE,
            {
                CONF_ENTRY: config_entry.entry_id,
                CONF_SERVICE: DAILY_CONSUM,
                CONF_START_DATE: dt(2026, 1, 1),  # noqa: DTZ001
                CONF_END_DATE: dt(2026, 1, 2),  # noqa: DTZ001
                ATTR_PRICE: 0.2,
            },
            blocking=True,
        )

    api.async_update.assert_awaited_once()
    mock_import.assert_awaited_once()
    mock_rebuild.assert_awaited_once()
    prices = api.set_data_fetch.call_args.kwargs["prices"]
    assert prices[ATTR_STANDARD][ATTR_PRICE] == 0.2


async def test_reload_history_skips_import_when_nothing_collected(
    recorder_mock, hass, config_entry
):
    """When the API reports nothing collected, statistics aren't imported."""
    config_entry.add_to_hass(hass)
    await async_services(hass)

    api = _make_api_mock()
    api.has_collected = False
    with (
        patch(
            "custom_components.myelectricaldata.services.EnedisByPDL", return_value=api
        ),
        patch(
            "custom_components.myelectricaldata.services.async_import_sensor_statistics",
            new=AsyncMock(),
        ) as mock_import,
    ):
        await hass.services.async_call(
            DOMAIN,
            FETCH_SERVICE,
            {
                CONF_ENTRY: config_entry.entry_id,
                CONF_SERVICE: DAILY_CONSUM,
                CONF_START_DATE: dt(2026, 1, 1),  # noqa: DTZ001
                CONF_END_DATE: dt(2026, 1, 2),  # noqa: DTZ001
                ATTR_PRICE: 0.2,
            },
            blocking=True,
        )

    mock_import.assert_not_called()


@pytest.mark.parametrize(
    ("service", "data"),
    [
        (
            FETCH_SERVICE,
            {
                CONF_ENTRY: "entry",
                CONF_SERVICE: DAILY_CONSUM,
                CONF_START_DATE: "2026-01-01 00:00:00",
                CONF_END_DATE: "2026-01-02 00:00:00",
            },
        ),
        (CLEAR_SERVICE, {CONF_STATISTIC_ID: f"sensor.{DOMAIN}_1_consumption"}),
        (REBUILD_SERVICE, {CONF_STATISTIC_ID: f"sensor.{DOMAIN}_1_consumption"}),
    ],
)
async def test_destructive_services_require_admin(
    hass, hass_read_only_user, service, data
):
    """A non-admin user cannot fetch, clear or rebuild statistics."""
    await async_services(hass)
    with (
        patch(f"{SERVICES}.get_instance") as mock_get_instance,
        patch(f"{SERVICES}.async_rebuild_statistics") as mock_rebuild,
        pytest.raises(Unauthorized),
    ):
        await hass.services.async_call(
            DOMAIN,
            service,
            data,
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    mock_get_instance.assert_not_called()
    mock_rebuild.assert_not_called()


async def test_clear_service_rejects_foreign_statistic_id(hass):
    """A statistic_id that doesn't belong to this integration is rejected."""
    await async_services(hass)
    with patch(
        "custom_components.myelectricaldata.services.get_instance"
    ) as mock_get_instance:
        await hass.services.async_call(
            DOMAIN,
            CLEAR_SERVICE,
            {CONF_STATISTIC_ID: "sensor.other_integration_value"},
            blocking=True,
        )
        mock_get_instance.return_value.async_clear_statistics.assert_not_called()


async def test_clear_service_clears_matching_statistic_id(hass):
    """A statistic_id owned by this integration is forwarded to the recorder."""
    await async_services(hass)
    statistic_id = f"sensor.{DOMAIN}_12345_consumption_standard"
    with patch(
        "custom_components.myelectricaldata.services.get_instance"
    ) as mock_get_instance:
        await hass.services.async_call(
            DOMAIN,
            CLEAR_SERVICE,
            {CONF_STATISTIC_ID: statistic_id},
            blocking=True,
        )
        mock_get_instance.return_value.async_clear_statistics.assert_called_once_with(
            [statistic_id]
        )


async def test_clear_service_with_range_uses_range_clear(hass):
    """A start/end pair routes to the range-limited clear helper."""
    await async_services(hass)
    statistic_id = f"sensor.{DOMAIN}_12345_consumption_standard"
    with patch(
        "custom_components.myelectricaldata.services.async_clear_statistics_range"
    ) as mock_range:
        await hass.services.async_call(
            DOMAIN,
            CLEAR_SERVICE,
            {
                CONF_STATISTIC_ID: statistic_id,
                CONF_START_DATE: dt(2026, 1, 1),  # noqa: DTZ001
            },
            blocking=True,
        )
    mock_range.assert_called_once()


async def test_rebuild_service_calls_rebuild_helper(hass):
    """rebuild_data forwards a single-item descriptor to async_rebuild_statistics."""
    await async_services(hass)
    statistic_id = f"sensor.{DOMAIN}_12345_consumption_standard_cost"
    with patch(
        "custom_components.myelectricaldata.services.async_rebuild_statistics",
        new=AsyncMock(),
    ) as mock_rebuild:
        await hass.services.async_call(
            DOMAIN,
            REBUILD_SERVICE,
            {CONF_STATISTIC_ID: statistic_id},
            blocking=True,
        )
    mock_rebuild.assert_awaited_once()
    item = mock_rebuild.await_args.args[1][0]
    assert item["entity_id"] == statistic_id
    assert item["kind"] == "cost"


# ---------------------------------------------------------------------------
# compare_offers / self_consumption
# ---------------------------------------------------------------------------


def _offer_cost(offer_id: str, offer_type: str, total: float) -> OfferCost:
    return OfferCost(
        offer=EnergyOffer(
            id=offer_id,
            provider_id="p1",
            name=f"Offer {offer_id}",
            offer_type=offer_type,
            power_kva=9,
        ),
        energy_cost=total - 100.0,
        subscription_cost=100.0,
        total=total,
        kwh=1234.5678,
        kwh_offpeak=0.0,
        months=12.0,
    )


def _make_client_mock() -> MagicMock:
    client = MagicMock()
    client.async_get_providers = AsyncMock(
        return_value=[EnergyProvider(id="p1", name="EDF")]
    )
    client.async_get_selected_offer = AsyncMock(
        return_value=EnergyOffer(id="o2", offer_type="HC_HP")
    )
    client.async_get_details_consumption = AsyncMock(return_value=MagicMock())
    client.async_get_details_production = AsyncMock(return_value=MagicMock())
    return client


async def test_compare_offers_returns_cheapest_first(recorder_mock, hass, config_entry):
    """The priced offers come back ranked, limited, with the selected one."""
    config_entry.add_to_hass(hass)
    await async_services(hass)
    client = _make_client_mock()
    costs = [
        _offer_cost("o1", "BASE", 900.0),
        _offer_cost("o2", "HC_HP", 950.0),
        _offer_cost("o3", "TEMPO", 1000.0),
    ]

    with (
        patch(f"{SERVICES}.Enedis", return_value=client),
        patch(
            f"{SERVICES}.async_compare_offers", new=AsyncMock(return_value=costs)
        ) as mock_compare,
    ):
        response = await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {
                CONF_ENTRY: config_entry.entry_id,
                CONF_START_DATE: "2025-01-01",
                CONF_END_DATE: "2026-01-01",
                CONF_OFFER_TYPES: ["base", "HC_HP"],
                CONF_LIMIT: 1,
            },
            blocking=True,
            return_response=True,
        )

    args = mock_compare.await_args
    assert args.args[2:] == (dt(2025, 1, 1), dt(2026, 1, 1))  # noqa: DTZ001
    assert args.kwargs["offer_types"] == ["BASE", "HC_HP"]
    assert response["count"] == 3
    assert response["start"] == "2025-01-01"
    assert response["end"] == "2026-01-01"
    assert [offer["id"] for offer in response["offers"]] == ["o1"]
    first = response["offers"][0]
    assert first["rank"] == 1
    assert first["provider"] == "EDF"
    assert first["total"] == 900.0
    assert first["kwh"] == 1234.568
    assert first["selected"] is False
    assert response["selected_offer"]["id"] == "o2"
    assert response["selected_offer"]["rank"] == 2


async def test_compare_offers_defaults_to_last_year(recorder_mock, hass, config_entry):
    """Without dates the last 365 days up to today are compared."""
    config_entry.add_to_hass(hass)
    await async_services(hass)
    client = _make_client_mock()
    client.async_get_providers = AsyncMock(side_effect=EnedisException("down"))
    client.async_get_selected_offer = AsyncMock(side_effect=EnedisException("down"))

    with (
        patch(f"{SERVICES}.Enedis", return_value=client),
        patch(
            f"{SERVICES}.async_compare_offers",
            new=AsyncMock(return_value=[_offer_cost("o1", "BASE", 900.0)]),
        ) as mock_compare,
    ):
        response = await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )

    start, end = mock_compare.await_args.args[2:4]
    assert end.date() == dt_util.now().date()
    assert (end - start).days == 365
    assert response["offers"][0]["provider"] == "p1"
    assert response["selected_offer"] is None


async def test_compare_offers_uses_coordinator_offer(recorder_mock, hass, config_entry):
    """A loaded entry gives the selected offer without an API call."""
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(offer=EnergyOffer(id="o1", offer_type="BASE"))
    )
    await async_services(hass)
    client = _make_client_mock()

    with (
        patch(f"{SERVICES}.Enedis", return_value=client),
        patch(
            f"{SERVICES}.async_compare_offers",
            new=AsyncMock(return_value=[_offer_cost("o1", "BASE", 900.0)]),
        ),
    ):
        response = await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )

    client.async_get_selected_offer.assert_not_awaited()
    assert response["offers"][0]["selected"] is True


async def test_compare_offers_api_error(recorder_mock, hass, config_entry):
    """A library error becomes a HomeAssistantError."""
    config_entry.add_to_hass(hass)
    await async_services(hass)

    with (
        patch(f"{SERVICES}.Enedis", return_value=_make_client_mock()),
        patch(
            f"{SERVICES}.async_compare_offers",
            new=AsyncMock(side_effect=EnedisException("boom")),
        ),
        pytest.raises(HomeAssistantError, match="boom"),
    ):
        await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )


async def test_compare_offers_rejects_inverted_period(
    recorder_mock, hass, config_entry
):
    config_entry.add_to_hass(hass)
    await async_services(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {
                CONF_ENTRY: config_entry.entry_id,
                CONF_START_DATE: "2026-01-02",
                CONF_END_DATE: "2026-01-01",
            },
            blocking=True,
            return_response=True,
        )


async def test_compare_offers_requires_credentials(recorder_mock, hass, config_entry):
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_AUTH: {}}
    )
    await async_services(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            COMPARE_OFFERS_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )


async def test_self_consumption_returns_balance(recorder_mock, hass, config_entry):
    """Both load curves are crossed and the rates given in percent."""
    config_entry.add_to_hass(hass)
    await async_services(hass)
    client = _make_client_mock()
    balance = SelfConsumption(
        consumption_kwh=10.0,
        production_kwh=4.0,
        self_consumed_kwh=3.0,
        surplus_kwh=1.0,
        grid_import_kwh=7.0,
        self_consumption_rate=0.75,
        self_sufficiency_rate=0.3,
    )

    with (
        patch(f"{SERVICES}.Enedis", return_value=client),
        patch(f"{SERVICES}.self_consumption", return_value=balance) as mock_balance,
    ):
        response = await hass.services.async_call(
            DOMAIN,
            SELF_CONSUMPTION_SERVICE,
            {CONF_ENTRY: config_entry.entry_id, CONF_END_DATE: "2026-06-01"},
            blocking=True,
            return_response=True,
        )

    mock_balance.assert_called_once()
    assert response["start"] == "2025-06-01"
    assert response["end"] == "2026-06-01"
    assert response["self_consumed_kwh"] == 3.0
    assert response["self_consumption_rate"] == 75.0
    assert response["self_sufficiency_rate"] == 30.0


async def test_self_consumption_without_rate(recorder_mock, hass, config_entry):
    """A rate the library cannot compute (no production) stays None."""
    config_entry.add_to_hass(hass)
    await async_services(hass)
    balance = SelfConsumption(
        consumption_kwh=10.0,
        production_kwh=0.0,
        self_consumed_kwh=0.0,
        surplus_kwh=0.0,
        grid_import_kwh=10.0,
        self_consumption_rate=None,
        self_sufficiency_rate=0.0,
    )

    with (
        patch(f"{SERVICES}.Enedis", return_value=_make_client_mock()),
        patch(f"{SERVICES}.self_consumption", return_value=balance),
    ):
        response = await hass.services.async_call(
            DOMAIN,
            SELF_CONSUMPTION_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )

    assert response["self_consumption_rate"] is None
    assert response["self_sufficiency_rate"] == 0.0


@pytest.mark.parametrize(
    ("consumption", "production", "match"),
    [
        (None, MagicMock(), "load curves"),
        (EnedisException("quota"), MagicMock(), "quota"),
    ],
)
async def test_self_consumption_errors(
    recorder_mock, hass, config_entry, consumption, production, match
):
    """A missing curve or a library error becomes a HomeAssistantError."""
    config_entry.add_to_hass(hass)
    await async_services(hass)
    client = _make_client_mock()
    if isinstance(consumption, Exception):
        client.async_get_details_consumption = AsyncMock(side_effect=consumption)
    else:
        client.async_get_details_consumption = AsyncMock(return_value=consumption)
    client.async_get_details_production = AsyncMock(return_value=production)

    with (
        patch(f"{SERVICES}.Enedis", return_value=client),
        pytest.raises(HomeAssistantError, match=match),
    ):
        await hass.services.async_call(
            DOMAIN,
            SELF_CONSUMPTION_SERVICE,
            {CONF_ENTRY: config_entry.entry_id},
            blocking=True,
            return_response=True,
        )
