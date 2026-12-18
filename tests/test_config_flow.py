"""Tests for custom_components.myelectricaldata.config_flow."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.data_entry_flow import FlowResultType
from myelectricaldatapy import (
    ATTR_HPHC,
    ATTR_INTERVALS,
    ATTR_OFFPEAK,
    ATTR_PRICE,
    ATTR_PRICES,
    ATTR_STANDARD,
    ATTR_TEMPO,
    DAILY_CONSUM,
    DETAIL_CONSUM,
    AuthenticationError,
    EnedisException,
    EnergyOffer,
)

from custom_components.myelectricaldata.config_flow import default_settings
from custom_components.myelectricaldata.const import (
    CONF_AUTH,
    CONF_AUTO_OFFPEAK,
    CONF_CONSUMPTION,
    CONF_ECOWATT,
    CONF_PDL,
    CONF_PRODUCTION,
    CONF_RULE_END_TIME,
    CONF_RULE_ID,
    CONF_RULE_NEW_ID,
    CONF_RULE_START_TIME,
    CONF_SERVICE,
    CONF_SUBSCRIPTION,
    DEFAULT_CONSUMPTION_TEMPO,
    DEFAULT_HP_PRICE,
    DOMAIN,
)


@pytest.fixture(autouse=True)
def auto_setup(recorder_mock, enable_custom_integrations):
    """Make the custom component (and its recorder dep) loadable.

    ``recorder_mock`` is resolved before ``hass`` is fully initialized since
    pytest resolves this fixture's dependency subtree first.
    """
    return


@pytest.fixture(autouse=True)
def mock_setup_entry():
    """Keep entry setup inert: the flow tests only care about the flow itself."""
    with patch(
        "custom_components.myelectricaldata.async_setup_entry", return_value=True
    ):
        yield


@pytest.fixture(autouse=True)
def mock_enedis():
    """Patch the Enedis client used by the config/options flow."""
    with patch("custom_components.myelectricaldata.config_flow.Enedis") as mock_cls:
        instance = mock_cls.return_value
        instance.async_has_access = AsyncMock(return_value=True)
        instance.async_get_tempo_prices = AsyncMock(return_value=None)
        instance.async_get_selected_offer = AsyncMock(return_value=None)
        instance.async_get_contract = AsyncMock(return_value=None)
        instance.offpeaks = []
        yield instance


USER_INPUT = {
    CONF_ECOWATT: False,
    CONF_PRODUCTION: False,
    CONF_CONSUMPTION: False,
    CONF_SUBSCRIPTION: ATTR_STANDARD,
}


# ---------------------------------------------------------------------------
# User step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side_effect", "has_access", "error"),
    [
        (AuthenticationError("invalid_client"), True, "invalid_auth"),
        (None, False, "invalid_pdl"),
    ],
)
async def test_user_step_validation_errors(
    hass, pdl, mock_enedis, side_effect, has_access, error
):
    """Rejected credentials and unknown PDL surface their own error."""
    mock_enedis.async_has_access = AsyncMock(
        side_effect=side_effect, return_value=has_access
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            **USER_INPUT,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


# ---------------------------------------------------------------------------
# Reauth
# ---------------------------------------------------------------------------


async def test_reauth_updates_credentials(hass, config_entry, mock_enedis):
    """The reauth flow stores the new credentials and keeps other options."""
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    mock_enedis.async_has_access = AsyncMock(
        side_effect=[AuthenticationError("invalid_client"), True]
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "new-id", CONF_CLIENT_SECRET: "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CLIENT_ID: "new-id", CONF_CLIENT_SECRET: "good"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    auth = config_entry.options[CONF_AUTH]
    assert auth[CONF_CLIENT_ID] == "new-id"
    assert auth[CONF_CLIENT_SECRET] == "good"
    assert auth[CONF_SUBSCRIPTION] == ATTR_STANDARD
    assert config_entry.options[CONF_CONSUMPTION]


async def test_user_step_shows_form_initially(hass):
    """Without input, the user step just shows the form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_user_step_creates_entry(hass, pdl):
    """A standard-subscription flow walks pricing + production pricing to an entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: True,
            CONF_CONSUMPTION: True,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pricing"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {ATTR_STANDARD: 0.17}
    )
    assert result["step_id"] == "production_pricing"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {ATTR_STANDARD: 0.06}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_PDL: pdl}
    assert result["options"][CONF_AUTH][CONF_CLIENT_ID] == "an-id"
    assert result["options"][CONF_AUTH][CONF_CLIENT_SECRET] == "a-secret"
    assert result["options"][CONF_PRODUCTION][CONF_SERVICE] == "daily_production"
    assert result["options"][CONF_CONSUMPTION][CONF_SERVICE] == "daily_consumption"


async def test_user_step_connection_error_shows_form_with_error(hass, pdl, mock_enedis):
    """A connection failure surfaces cannot_connect and re-shows the form."""
    mock_enedis.async_has_access = AsyncMock(
        side_effect=EnedisException(500, {"detail": "boom"})
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: False,
            CONF_CONSUMPTION: False,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_step_aborts_on_duplicate_pdl(hass, pdl, config_entry):
    """A PDL matching an already-configured entry aborts the flow."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: False,
            CONF_CONSUMPTION: False,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_step_tempo_subscription_goes_through_intervals(hass, pdl):
    """A Tempo consumption flow inserts the offpeak-intervals review step."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: False,
            CONF_CONSUMPTION: True,
            CONF_SUBSCRIPTION: ATTR_TEMPO,
        },
    )
    assert result["step_id"] == "pricing"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "s_blue": 0.1,
            "s_white": 0.2,
            "s_red": 0.6,
            "o_blue": 0.09,
            "o_white": 0.15,
            "o_red": 0.5,
        },
    )
    # No offpeak hours known by MyElectricalData: straight to the manual ranges.
    assert result["step_id"] == "intervals"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_CONSUMPTION][CONF_SERVICE] == DETAIL_CONSUM
    assert (
        result["options"][CONF_CONSUMPTION][ATTR_INTERVALS]
        == DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS]
    )
    assert result["options"][CONF_CONSUMPTION][CONF_AUTO_OFFPEAK] is False


CONTRACT_HOURS = {
    "1": {CONF_RULE_START_TIME: "22:30:00", CONF_RULE_END_TIME: "06:30:00"}
}


@pytest.mark.parametrize(("choice", "auto"), [("auto", True), ("manual", False)])
async def test_user_step_offpeak_source(hass, pdl, mock_enedis, choice, auto):
    """Offpeak hours known by MyElectricalData: follow them or set own ranges."""
    mock_enedis.async_get_contract = AsyncMock(
        return_value=SimpleNamespace(offpeak_hours="HC (22H30-06H30)")
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: False,
            CONF_CONSUMPTION: True,
            CONF_SUBSCRIPTION: ATTR_HPHC,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"standard": 0.18, "offpeak": 0.14}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "offpeak_source"
    assert result["description_placeholders"] == {"hours": "22:30-06:30"}
    # The hours of MyElectricalData are preselected.
    assert _schema_default(result, "offpeak_source") == "auto"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"offpeak_source": choice}
    )
    if choice == "manual":
        assert result["step_id"] == "intervals"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    consumption = result["options"][CONF_CONSUMPTION]
    assert consumption[CONF_AUTO_OFFPEAK] is auto
    # Manual ranges are pre-filled with the hours of MyElectricalData.
    assert consumption[ATTR_INTERVALS] == CONTRACT_HOURS


async def _options_consumption_hphc(hass, config_entry):
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_AUTH: {
                **config_entry.options[CONF_AUTH],
                CONF_SUBSCRIPTION: ATTR_HPHC,
            },
        },
    )
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_CONSUMPTION}
    )


async def test_options_offpeak_auto(hass, config_entry, mock_enedis):
    """The options flow switches to the offpeak hours of MyElectricalData."""
    mock_enedis.async_get_contract = AsyncMock(
        return_value=SimpleNamespace(offpeak_hours="HC (22H30-06H30)")
    )
    result = await _options_consumption_hphc(hass, config_entry)
    assert result["step_id"] == "offpeak_source"
    assert result["description_placeholders"] == {
        "hours": "22:30-06:30",
        "current": "-",
    }
    assert _schema_default(result, "offpeak_source") == "auto"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"offpeak_source": "auto"}
    )
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    consumption = result["data"][CONF_CONSUMPTION]
    assert consumption[CONF_AUTO_OFFPEAK] is True
    assert consumption[ATTR_INTERVALS] == CONTRACT_HOURS
    assert consumption[CONF_SERVICE] == DETAIL_CONSUM


async def test_options_offpeak_manual(hass, config_entry, mock_enedis):
    """Own ranges disable the automatic mode and keep the edit form."""
    mock_enedis.async_get_contract = AsyncMock(
        return_value=SimpleNamespace(offpeak_hours="HC (22H30-06H30)")
    )
    result = await _options_consumption_hphc(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"offpeak_source": "manual"}
    )
    assert result["step_id"] == CONF_CONSUMPTION
    # Editing a range comes back to the form, not to the menu.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ATTR_INTERVALS: CONF_RULE_NEW_ID}
    )
    assert result["step_id"] == "rules"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "step_id": CONF_CONSUMPTION,
            CONF_RULE_ID: "2",
            CONF_RULE_START_TIME: "12:00:00",
            CONF_RULE_END_TIME: "14:00:00",
        },
    )
    assert result["step_id"] == CONF_CONSUMPTION
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    consumption = result["data"][CONF_CONSUMPTION]
    assert consumption[CONF_AUTO_OFFPEAK] is False
    assert consumption[ATTR_INTERVALS]["1"] == CONTRACT_HOURS["1"]
    assert consumption[ATTR_INTERVALS]["2"][CONF_RULE_START_TIME] == "12:00:00"


# ---------------------------------------------------------------------------
# default_settings
# ---------------------------------------------------------------------------


def test_default_settings_untouched_for_standard_subscription():
    """A Standard subscription leaves the consumption service untouched."""
    data = {
        CONF_AUTH: {CONF_SUBSCRIPTION: ATTR_STANDARD},
        CONF_CONSUMPTION: {CONF_SERVICE: DAILY_CONSUM},
    }
    result = default_settings(data)
    assert result[CONF_CONSUMPTION][CONF_SERVICE] == DAILY_CONSUM


def test_default_settings_drops_windows_for_standard_subscription():
    """A Standard subscription keeps no offpeak windows (issue #176)."""
    data = {
        CONF_AUTH: {CONF_SUBSCRIPTION: ATTR_STANDARD},
        CONF_CONSUMPTION: {
            CONF_SERVICE: DETAIL_CONSUM,
            ATTR_INTERVALS: {"1": {"a": 1}},
            CONF_AUTO_OFFPEAK: False,
        },
    }
    result = default_settings(data)
    assert result[CONF_CONSUMPTION] == {CONF_SERVICE: DETAIL_CONSUM}


@pytest.mark.parametrize("subscription", [ATTR_HPHC, ATTR_TEMPO])
def test_default_settings_forces_detail_service(subscription):
    """HP/HC and Tempo force the detail service with default offpeak intervals."""
    data = {
        CONF_AUTH: {CONF_SUBSCRIPTION: subscription},
        CONF_CONSUMPTION: {CONF_SERVICE: DAILY_CONSUM},
    }
    result = default_settings(data)
    assert result[CONF_CONSUMPTION][CONF_SERVICE] == DETAIL_CONSUM
    assert (
        result[CONF_CONSUMPTION][ATTR_INTERVALS]
        == DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS]
    )


def test_default_settings_noop_when_already_detail():
    """Already-detail consumption keeps its own intervals untouched."""
    data = {
        CONF_AUTH: {CONF_SUBSCRIPTION: ATTR_TEMPO},
        CONF_CONSUMPTION: {
            CONF_SERVICE: DETAIL_CONSUM,
            ATTR_INTERVALS: {"1": {"a": 1}},
        },
    }
    result = default_settings(data)
    assert result[CONF_CONSUMPTION][ATTR_INTERVALS] == {"1": {"a": 1}}


def test_default_settings_noop_without_consumption():
    """No consumption configured at all: nothing to force."""
    data = {CONF_AUTH: {CONF_SUBSCRIPTION: ATTR_TEMPO}}
    result = default_settings(data)
    assert CONF_CONSUMPTION not in result


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------


async def test_options_flow_init_shows_menu(hass, config_entry):
    """The options flow entry point is a menu."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"


async def test_options_flow_authentication_then_pricing_returns_to_menu(
    hass, config_entry
):
    """Authentication chains into the pricing form, which returns to the menu."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_AUTH}
    )
    assert result["step_id"] == CONF_AUTH

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CLIENT_ID: "new-id",
            CONF_CLIENT_SECRET: "new-secret",
            CONF_ECOWATT: True,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["step_id"] == "pricing"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ATTR_STANDARD: 0.2}
    )
    assert result["type"] is FlowResultType.MENU


async def test_options_flow_authentication_does_not_send_secret(
    hass, config_entry, mock_enedis
):
    """The stored secret is never a form default; left empty, it is kept."""
    config_entry.add_to_hass(hass)
    stored = config_entry.options[CONF_AUTH]
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_AUTH}
    )
    secret_key = next(
        key for key in result["data_schema"].schema if key == CONF_CLIENT_SECRET
    )
    assert secret_key.default is vol.UNDEFINED
    assert stored[CONF_CLIENT_SECRET] not in str(result)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CLIENT_ID: stored[CONF_CLIENT_ID],
            CONF_ECOWATT: False,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["step_id"] == "pricing"
    mock_enedis.async_has_access.assert_not_called()

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ATTR_STANDARD: 0.2}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_AUTH][CONF_CLIENT_SECRET] == stored[CONF_CLIENT_SECRET]


async def test_options_flow_authentication_validates_new_credentials(
    hass, config_entry, mock_enedis
):
    """Changed credentials are checked before moving on."""
    config_entry.add_to_hass(hass)
    mock_enedis.async_has_access = AsyncMock(
        side_effect=AuthenticationError("invalid_client")
    )
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_AUTH}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CLIENT_ID: "new-id",
            CONF_CLIENT_SECRET: "bad",
            CONF_ECOWATT: False,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )
    assert result["step_id"] == CONF_AUTH
    assert result["errors"] == {"base": "invalid_auth"}


async def test_options_flow_save_creates_entry(hass, config_entry):
    """The save step commits the accumulated options."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "last_update" in result["data"]


async def test_options_flow_consumption_step_updates_service(hass, config_entry):
    """Submitting the consumption step (without an interval) returns to the menu."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_CONSUMPTION}
    )
    assert result["step_id"] == CONF_CONSUMPTION

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SERVICE: DETAIL_CONSUM}
    )
    assert result["type"] is FlowResultType.MENU


def _add_hphc_entry(hass, config_entry) -> None:
    """Add the entry to hass as an HP/HC subscription, without contract hours."""
    config_entry.add_to_hass(hass)
    options = dict(config_entry.options)
    options[CONF_AUTH] = {**options[CONF_AUTH], CONF_SUBSCRIPTION: ATTR_HPHC}
    hass.config_entries.async_update_entry(config_entry, options=options)


async def test_options_flow_standard_has_no_interval_selector(hass, config_entry):
    """A Standard subscription offers no offpeak windows (issue #176)."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_CONSUMPTION}
    )
    assert result["step_id"] == CONF_CONSUMPTION
    assert ATTR_INTERVALS not in result["data_schema"].schema


@patch(
    "custom_components.myelectricaldata.config_flow._async_contract_intervals",
    AsyncMock(return_value={}),
)
async def test_options_flow_add_new_interval_shows_rules_form(hass, config_entry):
    """Selecting the 'add new interval' entry shows the rules form."""
    _add_hphc_entry(hass, config_entry)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_CONSUMPTION}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SERVICE: DETAIL_CONSUM, ATTR_INTERVALS: CONF_RULE_NEW_ID},
    )
    assert result["step_id"] == "rules"


@patch(
    "custom_components.myelectricaldata.config_flow._async_contract_intervals",
    AsyncMock(return_value={}),
)
async def test_options_flow_rules_add_then_delete_interval(hass, config_entry):
    """A new interval can be added, then deleted, via the rules form."""
    _add_hphc_entry(hass, config_entry)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_CONSUMPTION}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SERVICE: DETAIL_CONSUM, ATTR_INTERVALS: CONF_RULE_NEW_ID},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "step_id": CONF_CONSUMPTION,
            CONF_RULE_ID: "3",
            CONF_RULE_START_TIME: "01:00:00",
            CONF_RULE_END_TIME: "06:00:00",
        },
    )
    assert result["step_id"] == CONF_CONSUMPTION

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SERVICE: DETAIL_CONSUM, ATTR_INTERVALS: "3"},
    )
    assert result["step_id"] == "rules"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "step_id": CONF_CONSUMPTION,
            CONF_RULE_START_TIME: "01:00:00",
            CONF_RULE_END_TIME: "06:00:00",
            "rule_delete": True,
        },
    )
    assert result["step_id"] == CONF_CONSUMPTION


# ---------------------------------------------------------------------------
# Offer catalogue defaults and monthly subscription
# ---------------------------------------------------------------------------


def _schema_default(result, key):
    """Return the default (or suggested value) of a form field."""
    for marker in result["data_schema"].schema:
        if marker == key:
            if (
                suggested := (marker.description or {}).get("suggested_value")
            ) is not None:
                return suggested
            if marker.default is vol.UNDEFINED:
                return None
            return marker.default()
    raise KeyError(key)


async def _start_hphc_flow(hass, pdl):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            CONF_ECOWATT: False,
            CONF_PRODUCTION: False,
            CONF_CONSUMPTION: True,
            CONF_SUBSCRIPTION: ATTR_HPHC,
        },
    )


async def test_pricing_defaults_from_selected_offer(hass, pdl, mock_enedis):
    """The HP/HC prices of the offer selected on MyElectricalData are suggested."""
    mock_enedis.async_get_selected_offer = AsyncMock(
        return_value=EnergyOffer(
            id="o1",
            offer_type="HC_HP",
            hp_price=0.2146,
            hc_price=0.1696,
            subscription_price=15.65,
        )
    )
    result = await _start_hphc_flow(hass, pdl)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "pricing_source"
    assert result["description_placeholders"] == {"offer": "HC_HP"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "pricing"}
    )
    assert result["step_id"] == "pricing"
    assert _schema_default(result, ATTR_STANDARD) == 0.2146
    assert _schema_default(result, ATTR_OFFPEAK) == 0.1696
    # Left empty: the library follows the selected offer's subscription.
    assert _schema_default(result, "subscription") is None


async def test_pricing_ignores_offer_of_another_type(hass, pdl, mock_enedis):
    """A BASE offer does not seed HP/HC prices: static defaults apply."""
    mock_enedis.async_get_selected_offer = AsyncMock(
        return_value=EnergyOffer(id="o1", offer_type="BASE", base_price=0.25)
    )
    result = await _start_hphc_flow(hass, pdl)

    assert _schema_default(result, ATTR_STANDARD) == DEFAULT_HP_PRICE


async def test_pricing_offer_lookup_error_falls_back(hass, pdl, mock_enedis):
    """A catalogue error does not break the flow."""
    mock_enedis.async_get_selected_offer = AsyncMock(
        side_effect=EnedisException("boom")
    )
    result = await _start_hphc_flow(hass, pdl)

    assert _schema_default(result, ATTR_STANDARD) == DEFAULT_HP_PRICE


@pytest.mark.parametrize(
    ("user_subscription", "stored"),
    [({}, None), ({"subscription": 0}, 0), ({"subscription": 12.5}, 12.5)],
)
async def test_pricing_stores_monthly_subscription(
    hass, pdl, user_subscription, stored
):
    """Only an entered subscription is stored (empty = follow the offer)."""
    result = await _start_hphc_flow(hass, pdl)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {ATTR_STANDARD: 0.2, ATTR_OFFPEAK: 0.15, **user_subscription},
    )
    assert result["step_id"] == "intervals"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    prices = result["options"][CONF_CONSUMPTION][ATTR_PRICES]
    assert prices[ATTR_STANDARD] == {ATTR_PRICE: 0.2}
    assert prices.get("subscription") == stored


HCHP_OFFER = EnergyOffer(
    id="o1",
    name="Tarif Bleu",
    offer_type="HC_HP",
    hp_price=0.2146,
    hc_price=0.1696,
    subscription_price=15.65,
)


async def test_offer_pricing_creates_entry_without_prices(hass, pdl, mock_enedis):
    """Choosing the offer stores the offer mode and no prices."""
    mock_enedis.async_get_selected_offer = AsyncMock(return_value=HCHP_OFFER)
    result = await _start_hphc_flow(hass, pdl)
    assert result["description_placeholders"] == {"offer": "Tarif Bleu (HC_HP)"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "offer_pricing"}
    )
    assert result["step_id"] == "intervals"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    consumption = result["options"][CONF_CONSUMPTION]
    assert consumption["offer_prices"] is True
    assert ATTR_PRICES not in consumption


async def test_no_menu_without_consumption(hass, pdl, mock_enedis):
    """Without consumption there is nothing to price with the offer."""
    mock_enedis.async_get_selected_offer = AsyncMock(return_value=HCHP_OFFER)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PDL: pdl,
            CONF_CLIENT_ID: "an-id",
            CONF_CLIENT_SECRET: "a-secret",
            **USER_INPUT,
        },
    )
    assert result["step_id"] == "pricing"


async def _options_to_pricing_source(hass, config_entry):
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": CONF_AUTH}
    )
    return await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CLIENT_ID: "fake-id",
            CONF_CLIENT_SECRET: "fake-secret",
            CONF_ECOWATT: False,
            CONF_SUBSCRIPTION: ATTR_STANDARD,
        },
    )


async def test_options_switch_to_offer_then_back_to_own_prices(
    hass, config_entry, mock_enedis
):
    """The options flow toggles between the offer and the user's prices."""
    mock_enedis.async_get_selected_offer = AsyncMock(
        return_value=EnergyOffer(id="o2", offer_type="BASE", base_price=0.1952)
    )
    result = await _options_to_pricing_source(hass, config_entry)
    assert result["step_id"] == "pricing_source"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "offer_pricing"}
    )
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    consumption = result["data"][CONF_CONSUMPTION]
    assert consumption["offer_prices"] is True
    # Previous prices kept for a later switch back.
    assert consumption[ATTR_PRICES][ATTR_STANDARD] == {ATTR_PRICE: 0.174}

    result = await _options_to_pricing_source(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pricing"}
    )
    # The offer price is suggested only when nothing is stored.
    assert _schema_default(result, ATTR_STANDARD) == 0.174
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ATTR_STANDARD: 0.2}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    consumption = result["data"][CONF_CONSUMPTION]
    assert "offer_prices" not in consumption
    assert consumption[ATTR_PRICES][ATTR_STANDARD] == {ATTR_PRICE: 0.2}


async def test_options_offpeak_keeps_manual_choice_preselected(
    hass, config_entry, mock_enedis
):
    """Own ranges already set: the manual choice stays preselected."""
    mock_enedis.async_get_contract = AsyncMock(
        return_value=SimpleNamespace(offpeak_hours="HC (22H30-06H30)")
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_CONSUMPTION: {
                **config_entry.options[CONF_CONSUMPTION],
                CONF_AUTO_OFFPEAK: False,
                ATTR_INTERVALS: {
                    "1": {
                        CONF_RULE_START_TIME: "01:00:00",
                        CONF_RULE_END_TIME: "07:00:00",
                    }
                },
            },
        },
    )
    result = await _options_consumption_hphc(hass, config_entry)

    assert _schema_default(result, "offpeak_source") == "manual"
    assert result["description_placeholders"]["current"] == "01:00-07:00"
