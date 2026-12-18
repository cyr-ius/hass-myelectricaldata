"""Tests for custom_components.myelectricaldata.coordinator."""

from __future__ import annotations

from datetime import UTC, date, timedelta
from datetime import datetime as dt
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_ENTITY_ID
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from myelectricaldatapy import (
    ATTR_HPHC,
    ATTR_INTERVALS,
    ATTR_PRICE,
    ATTR_STANDARD,
    DAILY_CONSUM,
    DAILY_PROD,
    AuthenticationError,
    EnedisException,
    EnergyOffer,
    LimitReached,
    Prices,
    StandardPrice,
    Subscription,
    ThrottlingError,
)

from custom_components.myelectricaldata.const import (
    CONF_AUTH,
    CONF_AUTO_OFFPEAK,
    CONF_CONSUMPTION,
    CONF_SUBSCRIPTION,
    CONF_SUMMARY,
    DEFAULT_CONSUMPTION_TEMPO,
    DOMAIN,
    ISSUE_OFFPEAK_MISMATCH,
    ISSUE_OFFPEAK_UPDATED,
)
from custom_components.myelectricaldata.coordinator import (
    EnedisDataUpdateCoordinator,
    _is_activation_error,
)


def _make_api_mock() -> MagicMock:
    """Return a MagicMock standing in for EnedisByPDL."""
    api = MagicMock()
    api.has_tempo_subscription = False
    api.has_ecowatt_subscription = False
    api.subscription = Subscription.STANDARD
    api.set_data_fetch = MagicMock()
    api.set_ecowatt_subscription = MagicMock()
    api.async_update = AsyncMock()
    api.stats = {}
    api.contract = None
    api.access = None
    api.last_refresh = None
    api.last_access = None
    return api


@pytest.fixture
def coordinator(hass, config_entry):
    """Return a coordinator bound to the mock config entry."""
    config_entry.add_to_hass(hass)
    coord = EnedisDataUpdateCoordinator(hass, config_entry)
    coord.config_entry = config_entry
    return coord


# ---------------------------------------------------------------------------
# __init__ / _async_setup
# ---------------------------------------------------------------------------


async def test_init_reads_pdl_and_defaults(coordinator, pdl):
    """The coordinator reads its PDL from the config entry data."""
    assert coordinator.pdl == pdl
    assert coordinator.last_stat is None
    assert coordinator._migrated_legacy_stats is False


async def test_async_setup_builds_api(recorder_mock, coordinator):
    """_async_setup instantiates the EnedisByPDL client without error."""
    api = _make_api_mock()
    with patch(
        "custom_components.myelectricaldata.coordinator.EnedisByPDL", return_value=api
    ) as mock_cls:
        await coordinator._async_setup()

    assert mock_cls.called
    assert coordinator.api is api
    api.set_ecowatt_subscription.assert_called_once_with(False)


async def test_async_setup_passes_client_credentials(recorder_mock, coordinator):
    """The OAuth 2.0 client credentials of the entry reach EnedisByPDL."""
    with patch(
        "custom_components.myelectricaldata.coordinator.EnedisByPDL",
        return_value=_make_api_mock(),
    ) as mock_cls:
        await coordinator._async_setup()

    assert mock_cls.call_args.kwargs["client_id"] == "fake-id"
    assert mock_cls.call_args.kwargs["client_secret"] == "fake-secret"


async def test_async_setup_without_credentials_requests_reauth(
    recorder_mock, hass, coordinator, config_entry
):
    """An entry migrated from the token API has no credentials: reauth."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_AUTH: {CONF_SUBSCRIPTION: ATTR_STANDARD},
        },
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_setup()


async def test_async_update_data_auth_error_requests_reauth(recorder_mock, coordinator):
    """Rejected credentials raise ConfigEntryAuthFailed (reauth flow)."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    api = _make_api_mock()
    api.async_update = AsyncMock(side_effect=AuthenticationError("invalid_client"))
    coordinator.api = api

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_async_setup_wraps_enedis_error(recorder_mock, coordinator):
    """An EnedisException raised while building the client becomes UpdateFailed."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    with (
        patch(
            "custom_components.myelectricaldata.coordinator.EnedisByPDL",
            side_effect=EnedisException("boom"),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_setup()


# ---------------------------------------------------------------------------
# _async_update_data
# ---------------------------------------------------------------------------


async def test_async_update_data_populates_sensors(recorder_mock, coordinator):
    """A full update cycle stores per-entity summaries in the returned dict."""
    api = _make_api_mock()
    coordinator.api = api

    data = await coordinator._async_update_data()

    assert api.async_update.await_count == 1
    assert data  # production + consumption buckets
    for payload in data.values():
        assert payload[CONF_ENTITY_ID].startswith("sensor.")
        assert CONF_SUMMARY in payload
    # set_data_fetch is called once per configured mode (production + consumption).
    assert api.set_data_fetch.call_count == 2


async def test_async_update_data_handles_limit_reached(recorder_mock, coordinator):
    """A LimitReached error from the API is caught and doesn't raise."""
    api = _make_api_mock()
    api.async_update = AsyncMock(side_effect=LimitReached(409, {"detail": "quota"}))
    coordinator.api = api

    data = await coordinator._async_update_data()
    assert data is not None


async def test_async_update_data_handles_enedis_exception(recorder_mock, coordinator):
    """A generic EnedisException from the API is caught and doesn't raise."""
    api = _make_api_mock()
    api.async_update = AsyncMock(side_effect=EnedisException(500, {"detail": "boom"}))
    coordinator.api = api

    data = await coordinator._async_update_data()
    assert data is not None


async def test_async_update_data_reschedules_after_throttling(
    recorder_mock, coordinator
):
    """A ThrottlingError schedules a one-off retry once the quota reopens."""
    api = _make_api_mock()
    api.async_update = AsyncMock(
        side_effect=ThrottlingError(
            "throttled", next_access_time="2999-01-01T00:00:00Z"
        )
    )
    coordinator.api = api

    with patch(
        "custom_components.myelectricaldata.coordinator.async_track_point_in_time",
        return_value=lambda: None,
    ) as mock_track:
        await coordinator._async_update_data()

    mock_track.assert_called_once()
    assert mock_track.call_args.args[2] == dt(2999, 1, 1, 0, 1, tzinfo=UTC)


@pytest.mark.parametrize("next_access_time", [None, "not-a-date"])
async def test_async_update_data_throttling_without_retry_time(
    recorder_mock, coordinator, next_access_time
):
    """A throttling with no usable retry time schedules nothing extra."""
    api = _make_api_mock()
    api.async_update = AsyncMock(
        side_effect=ThrottlingError("throttled", next_access_time=next_access_time)
    )
    coordinator.api = api

    with patch(
        "custom_components.myelectricaldata.coordinator.async_track_point_in_time",
    ) as mock_track:
        await coordinator._async_update_data()

    mock_track.assert_not_called()


async def test_async_update_data_uses_tempo_prices_for_tempo_subscription(
    recorder_mock, hass, coordinator, config_entry
):
    """A Tempo subscription feeds the six-colour Tempo prices to the API.

    ``read_prices`` only falls back to the Tempo defaults when no consumption
    tariff has been stored yet, so the stored prices are dropped first.
    """
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_CONSUMPTION: {
                k: v
                for k, v in config_entry.options[CONF_CONSUMPTION].items()
                if k != "prices"
            },
        },
    )
    api = _make_api_mock()
    api.has_tempo_subscription = True
    coordinator.api = api

    await coordinator._async_update_data()

    consumption_call = next(
        call
        for call in api.set_data_fetch.call_args_list
        if call.kwargs["service"] == DAILY_CONSUM
    )
    assert consumption_call.kwargs["prices"] == DEFAULT_CONSUMPTION_TEMPO["prices"]


async def test_async_update_data_migrates_legacy_stats_once(recorder_mock, coordinator):
    """Legacy statistics migration only runs on the first refresh cycle."""
    api = _make_api_mock()
    coordinator.api = api

    with patch(
        "custom_components.myelectricaldata.coordinator.async_migrate_legacy_statistics",
        new=AsyncMock(),
    ) as mock_migrate:
        await coordinator._async_update_data()
        assert mock_migrate.await_count >= 1
        assert coordinator._migrated_legacy_stats is True

        mock_migrate.reset_mock()
        await coordinator._async_update_data()
        mock_migrate.assert_not_called()


async def test_configured_statistic_ids_covers_both_modes(coordinator):
    """Every configured mode contributes its energy + cost statistic ids."""
    ids = coordinator._configured_statistic_ids()
    assert any("consumption" in sid for sid in ids)
    assert any("production" in sid for sid in ids)
    assert all(sid.startswith("sensor.") for sid in ids)


async def test_async_update_data_imports_and_rebuilds_when_api_has_stats(
    recorder_mock, coordinator
):
    """When the API returns collected stats, they are imported then rebuilt."""
    api = _make_api_mock()
    start = dt(2020, 1, 1, tzinfo=UTC)
    api.stats = {
        CONF_CONSUMPTION: [
            {
                "notes": ATTR_STANDARD,
                "date": start,
                "value": 5.0,
                "sum_value": 5.0,
                "price": 1.0,
                "sum_price": 1.0,
            }
        ]
    }
    coordinator.api = api

    data = await coordinator._async_update_data()

    consumption_energy = next(
        payload
        for payload in data.values()
        if payload["mode"] == CONF_CONSUMPTION and payload["kind"] == "energy"
    )
    assert consumption_energy[CONF_SUMMARY] == 5.0
    assert ATTR_PRICE  # keep import referenced


# ---------------------------------------------------------------------------
# _async_sync_offpeak_intervals
# ---------------------------------------------------------------------------

NEW_WINDOWS = {"1": {"rule_start_time": "01:30:00", "rule_end_time": "07:30:00"}}


def _setup(
    hass,
    config_entry,
    coordinator,
    *,
    subscription=ATTR_HPHC,
    auto=True,
    hours="HC (1H30-7H30)",
):
    options = {**config_entry.options}
    options[CONF_AUTH] = {**options[CONF_AUTH], CONF_SUBSCRIPTION: subscription}
    options[CONF_CONSUMPTION] = {
        **options[CONF_CONSUMPTION],
        CONF_AUTO_OFFPEAK: auto,
        ATTR_INTERVALS: DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS],
    }
    hass.config_entries.async_update_entry(config_entry, options=options)
    coordinator.api = _make_api_mock()
    coordinator.api.contract = MagicMock(offpeak_hours=hours) if hours else None


def _issue(hass, config_entry, kind):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{config_entry.entry_id}")


async def test_sync_offpeak_auto_updates_and_raises_issue(
    hass, coordinator, config_entry
):
    """Auto mode applies the contract's windows and informs the user."""
    _setup(hass, config_entry, coordinator)
    with patch.object(hass.config_entries, "async_schedule_reload"):
        coordinator._async_sync_offpeak_intervals()

    assert config_entry.options[CONF_CONSUMPTION][ATTR_INTERVALS] == NEW_WINDOWS
    assert _issue(hass, config_entry, ISSUE_OFFPEAK_UPDATED) is not None
    assert _issue(hass, config_entry, ISSUE_OFFPEAK_MISMATCH) is None


async def test_sync_offpeak_manual_only_raises_fixable_issue(
    hass, coordinator, config_entry
):
    """Without auto mode the windows are kept and a fixable issue is raised."""
    _setup(hass, config_entry, coordinator, auto=False)
    coordinator._async_sync_offpeak_intervals()

    assert (
        config_entry.options[CONF_CONSUMPTION][ATTR_INTERVALS]
        == DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS]
    )
    issue = _issue(hass, config_entry, ISSUE_OFFPEAK_MISMATCH)
    assert issue is not None and issue.is_fixable


async def test_sync_offpeak_clears_mismatch_when_aligned(
    hass, coordinator, config_entry
):
    """The mismatch issue disappears once the windows match the contract."""
    _setup(hass, config_entry, coordinator, auto=False)
    coordinator._async_sync_offpeak_intervals()
    options = {**config_entry.options}
    options[CONF_CONSUMPTION] = {
        **options[CONF_CONSUMPTION],
        ATTR_INTERVALS: NEW_WINDOWS,
    }
    hass.config_entries.async_update_entry(config_entry, options=options)
    coordinator.api.contract = MagicMock(offpeak_hours="HC (1H30-7H30)")
    coordinator._async_sync_offpeak_intervals()

    assert _issue(hass, config_entry, ISSUE_OFFPEAK_MISMATCH) is None


@pytest.mark.parametrize(
    ("subscription", "hours"),
    [("standard", "HC (1H30-7H30)"), (ATTR_HPHC, None)],
)
async def test_sync_offpeak_noop(hass, coordinator, config_entry, subscription, hours):
    """Standard plans and contracts without offpeak hours are left alone."""
    _setup(hass, config_entry, coordinator, subscription=subscription, hours=hours)
    coordinator._async_sync_offpeak_intervals()

    assert (
        config_entry.options[CONF_CONSUMPTION][ATTR_INTERVALS]
        == DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS]
    )
    assert _issue(hass, config_entry, ISSUE_OFFPEAK_UPDATED) is None
    assert _issue(hass, config_entry, ISSUE_OFFPEAK_MISMATCH) is None


# ---------------------------------------------------------------------------
# Activation date handling (issue #143)
# ---------------------------------------------------------------------------

ACTIVATION_MSG = (
    "The requested period cannot be anterior to the meter's last activation date"
)


def _fake_enedis(activation: date) -> MagicMock:
    """Return an Enedis client refusing any period starting before activation."""

    async def fetch(service, pdl, start, end):
        if start.date() < activation:
            raise EnedisException(ACTIVATION_MSG)
        return {}

    client = MagicMock()
    client.async_fetch_datas = AsyncMock(side_effect=fetch)
    return client


async def test_probe_finds_first_accepted_date(recorder_mock, coordinator):
    """The binary search lands exactly on the activation day."""
    today = dt_util.now().date()
    activation = today - timedelta(days=17)
    client = _fake_enedis(activation)
    with patch(
        "custom_components.myelectricaldata.coordinator.Enedis", return_value=client
    ):
        floor = await coordinator._async_probe_first_accepted_date(
            DAILY_CONSUM, today - timedelta(days=1094)
        )

    assert floor == activation
    assert client.async_fetch_datas.await_count <= 13


async def test_probe_returns_none_when_start_accepted(recorder_mock, coordinator):
    """No floor is learnt when the requested start is already accepted."""
    today = dt_util.now().date()
    client = _fake_enedis(today - timedelta(days=100))
    with patch(
        "custom_components.myelectricaldata.coordinator.Enedis", return_value=client
    ):
        floor = await coordinator._async_probe_first_accepted_date(
            DAILY_CONSUM, today - timedelta(days=10)
        )

    assert floor is None
    assert client.async_fetch_datas.await_count == 1


async def test_probe_returns_today_when_yesterday_refused(recorder_mock, coordinator):
    """A meter activated today makes every past period unavailable."""
    today = dt_util.now().date()
    with patch(
        "custom_components.myelectricaldata.coordinator.Enedis",
        return_value=_fake_enedis(today),
    ):
        floor = await coordinator._async_probe_first_accepted_date(
            DAILY_CONSUM, today - timedelta(days=30)
        )

    assert floor == today


async def test_activation_error_moves_next_start(recorder_mock, coordinator):
    """After an activation error, the next cycle starts at the learnt date."""
    today = dt_util.now().date()
    activation = today - timedelta(days=5)
    api = _make_api_mock()
    api.async_update = AsyncMock(side_effect=EnedisException(ACTIVATION_MSG))
    coordinator.api = api

    with (
        patch(
            "custom_components.myelectricaldata.coordinator.Enedis",
            return_value=_fake_enedis(activation),
        ),
        patch(
            "custom_components.myelectricaldata.coordinator.async_track_point_in_time",
            return_value=lambda: None,
        ) as mock_track,
    ):
        await coordinator._async_update_data()

    assert coordinator._start_floor[DAILY_CONSUM] == activation
    mock_track.assert_called_once()

    api.async_update = AsyncMock()
    api.set_data_fetch.reset_mock()
    await coordinator._async_update_data()
    starts = {
        call.kwargs["service"]: call.kwargs["start"]
        for call in api.set_data_fetch.call_args_list
    }
    assert starts[DAILY_CONSUM].date() == activation


async def test_contract_activation_date_bounds_start(recorder_mock, coordinator):
    """The collection never starts before the contract's last activation date."""
    activation = dt_util.now().date() - timedelta(days=20)
    api = _make_api_mock()
    api.contract = MagicMock(last_activation_date=f"{activation.isoformat()}+02:00")
    coordinator.api = api

    await coordinator._async_update_data()

    for call in api.set_data_fetch.call_args_list:
        assert call.kwargs["start"].date() == activation


V2_ACTIVATION_MSG = (
    "ADAM-ERR0123 for 2025-12-17 to 2026-12-17; "
    "ADAM-ERR0123 for 2024-12-17 to 2025-12-17"
)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (ACTIVATION_MSG, True),
        (V2_ACTIVATION_MSG, True),
        ("adam-err0123", True),
        ("No consumption data available for this period", False),
        ("Internal server error", False),
    ],
)
def test_is_activation_error(message, expected):
    """Both the v1 Enedis message and the v2 gateway code are recognised."""
    assert _is_activation_error(EnedisException(message)) is expected


async def test_v2_activation_error_moves_next_start(
    recorder_mock, coordinator, hass_storage, config_entry
):
    """The v2 gateway message (code only) triggers the probe (issue #174)."""
    today = dt_util.now().date()
    activation = today - timedelta(days=12)
    api = _make_api_mock()
    api.async_update = AsyncMock(side_effect=EnedisException(V2_ACTIVATION_MSG))
    coordinator.api = api

    async def fetch(service, pdl, start, end):
        if start.date() < activation:
            raise EnedisException(f"ADAM-ERR0123 for {start.date()} to {end.date()}")
        return {}

    client = MagicMock()
    client.async_fetch_datas = AsyncMock(side_effect=fetch)
    with (
        patch(
            "custom_components.myelectricaldata.coordinator.Enedis",
            return_value=client,
        ),
        patch(
            "custom_components.myelectricaldata.coordinator.async_track_point_in_time",
            return_value=lambda: None,
        ),
    ):
        await coordinator._async_update_data()

    assert coordinator._start_floor[DAILY_CONSUM] == activation
    stored = hass_storage[f"{DOMAIN}.{config_entry.entry_id}.start_floor"]
    assert stored["data"][DAILY_CONSUM] == activation.isoformat()


async def test_start_floor_restored_after_restart(
    recorder_mock, hass, config_entry, hass_storage
):
    """A floor learnt before a restart bounds the first collection after it."""
    activation = dt_util.now().date() - timedelta(days=9)
    hass_storage[f"{DOMAIN}.{config_entry.entry_id}.start_floor"] = {
        "version": 1,
        "key": f"{DOMAIN}.{config_entry.entry_id}.start_floor",
        "data": {DAILY_CONSUM: activation.isoformat(), DAILY_PROD: "garbage"},
    }
    config_entry.add_to_hass(hass)
    coordinator = EnedisDataUpdateCoordinator(hass, config_entry)
    await coordinator._async_load_start_floor()

    assert coordinator._start_floor == {DAILY_CONSUM: activation}

    api = _make_api_mock()
    coordinator.api = api
    await coordinator._async_update_data()
    starts = {
        call.kwargs["service"]: call.kwargs["start"]
        for call in api.set_data_fetch.call_args_list
    }
    assert starts[DAILY_CONSUM].date() == activation
    assert starts[DAILY_PROD].date() < activation


# ---------------------------------------------------------------------------
# Offer prices
# ---------------------------------------------------------------------------


def _use_offer_prices(hass, config_entry, subscription=ATTR_STANDARD):
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_AUTH: {
                **config_entry.options[CONF_AUTH],
                CONF_SUBSCRIPTION: subscription,
            },
            CONF_CONSUMPTION: {
                **config_entry.options[CONF_CONSUMPTION],
                "offer_prices": True,
            },
        },
    )


async def test_async_update_data_offer_mode_passes_no_prices(
    recorder_mock, hass, coordinator, config_entry
):
    """In offer mode the library gets no consumption prices (it uses the offer)."""
    _use_offer_prices(hass, config_entry)
    api = _make_api_mock()
    api.offer = EnergyOffer(id="o1", offer_type="BASE", base_price=0.19)
    coordinator.api = api

    data = await coordinator._async_update_data()

    consumption_call = next(
        call
        for call in api.set_data_fetch.call_args_list
        if call.kwargs["service"] == DAILY_CONSUM
    )
    assert consumption_call.kwargs["prices"] is None
    # Cost sensors still exist.
    assert any(key.endswith("_cost") for key in data)


@pytest.mark.parametrize(
    ("offer", "message"),
    [
        (None, "No offer selected"),
        (EnergyOffer(id="o1", offer_type="HC_HP", name="Bleu"), "does not match"),
    ],
)
async def test_offer_mode_warns_when_offer_cannot_price(
    recorder_mock, hass, coordinator, config_entry, caplog, offer, message
):
    """A missing or mismatching offer is reported."""
    _use_offer_prices(hass, config_entry)
    api = _make_api_mock()
    api.offer = offer
    coordinator.api = api

    await coordinator._async_update_data()

    assert message in caplog.text


async def test_offer_mode_matching_offer_does_not_warn(
    recorder_mock, hass, coordinator, config_entry, caplog
):
    _use_offer_prices(hass, config_entry)
    api = _make_api_mock()
    api.offer = EnergyOffer(id="o1", offer_type="BASE", base_price=0.19)
    coordinator.api = api

    await coordinator._async_update_data()

    assert "MyElectricalData" not in caplog.text


async def test_prices_returns_offer_or_stored_tariff(
    recorder_mock, hass, coordinator, config_entry
):
    """prices() exposes the tariff actually applied."""
    api = _make_api_mock()
    api.consum_prices = Prices(standard=StandardPrice(price=0.19), subscription=15.0)
    coordinator.api = api
    assert coordinator.prices(CONF_CONSUMPTION) == {ATTR_STANDARD: {ATTR_PRICE: 0.174}}

    _use_offer_prices(hass, config_entry)
    assert coordinator.prices(CONF_CONSUMPTION) == {
        ATTR_STANDARD: {ATTR_PRICE: 0.19},
        "subscription": 15.0,
    }
    api.consum_prices = None
    assert coordinator.prices(CONF_CONSUMPTION) == {}
