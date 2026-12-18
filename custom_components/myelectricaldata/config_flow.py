"""Config flow to configure integration."""

import logging
from collections.abc import Mapping
from datetime import datetime as dt
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryBaseFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
    TimeSelectorConfig,
)
from myelectricaldatapy import (
    AuthenticationError,
    Enedis,
    EnedisException,
    EnergyOffer,
    Prices,
    StandardPrice,
    TempoPrice,
)
from myelectricaldatapy.const import (
    ATTR_HPHC,
    ATTR_INTERVALS,
    ATTR_OFFPEAK,
    ATTR_PRICE,
    ATTR_PRICES,
    ATTR_STANDARD,
    ATTR_TEMPO,
    CONF_ECOWATT,
    DAILY_CONSUM,
    DAILY_PROD,
    DETAIL_CONSUM,
    DETAIL_PROD,
    TEMPO_B,
    TEMPO_DAYS,
    TEMPO_R,
    TEMPO_W,
)

from .const import (
    CONF_AUTH,
    CONF_AUTO_OFFPEAK,
    CONF_CONSUMPTION,
    CONF_OFFER_PRICES,
    CONF_PDL,
    CONF_PRODUCTION,
    CONF_RULE_DELETE,
    CONF_RULE_END_TIME,
    CONF_RULE_ID,
    CONF_RULE_NEW_ID,
    CONF_RULE_START_TIME,
    CONF_SERVICE,
    CONF_SUBSCRIPTION,
    CONF_SUBSCRIPTION_PRICE,
    DEFAULT_CC_PRICE,
    DEFAULT_CONSUMPTION_TEMPO,
    DEFAULT_HC_PRICE,
    DEFAULT_HP_PRICE,
    DEFAULT_PC_PRICE,
    DOMAIN,
    OFFER_TYPES,
    SAVE,
    URL,
)
from .helpers import format_offpeak, parse_offpeak_hours

# Plain value lists so the frontend resolves each label through the
# selector's translation_key (an explicit SelectOptionDict label would be
# shown verbatim instead).
PRODUCTION_CHOICE = [DAILY_PROD, DETAIL_PROD]
CONSUMPTION_CHOICE = [DAILY_CONSUM, DETAIL_CONSUM]
SUBSCRIBER_CHOICE = [ATTR_STANDARD, ATTR_HPHC, ATTR_TEMPO]

SECRET_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PDL): str,
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): SECRET_SELECTOR,
        vol.Required(CONF_ECOWATT, default=False): bool,
        vol.Required(CONF_PRODUCTION, default=False): bool,
        vol.Required(CONF_CONSUMPTION, default=False): bool,
        vol.Required(CONF_SUBSCRIPTION, default=ATTR_STANDARD): SelectSelector(
            SelectSelectorConfig(
                options=SUBSCRIBER_CHOICE, translation_key="subscriber"
            )
        ),
    }
)

CONF_OFFPEAK_SOURCE = "offpeak_source"
OFFPEAK_AUTO = "auto"
OFFPEAK_MANUAL = "manual"


def _offpeak_source_schema(default: str) -> vol.Schema:
    """Return the off-peak hours choice, ``default`` preselected."""
    return vol.Schema(
        {
            vol.Required(CONF_OFFPEAK_SOURCE, default=default): SelectSelector(
                SelectSelectorConfig(
                    options=[OFFPEAK_AUTO, OFFPEAK_MANUAL],
                    mode=SelectSelectorMode.LIST,
                    translation_key=CONF_OFFPEAK_SOURCE,
                )
            )
        }
    )


_LOGGER = logging.getLogger(__name__)


def _create_api(hass: HomeAssistant, client_id: str, client_secret: str) -> Enedis:
    """Return a MyElectricalData client for the given OAuth 2.0 credentials."""
    return Enedis(
        client_id=client_id,
        client_secret=client_secret,
        session=async_create_clientsession(hass),
        timeout=30,
    )


async def _async_validate_access(api: Enedis, pdl: str) -> str | None:
    """Check the credentials and the PDL, returning an error key on failure."""
    try:
        has_access = await api.async_has_access(pdl)
    except AuthenticationError as error:
        _LOGGER.error(error)
        return "invalid_auth"
    except EnedisException as error:
        _LOGGER.error(error)
        return "cannot_connect"
    if not has_access:
        return "invalid_pdl"
    return None


async def _async_offer_prices(
    api: Enedis, pdl: str, subscription: str
) -> tuple[EnergyOffer | None, dict[str, Any] | None]:
    """Return the usable selected offer and the kWh prices to suggest.

    The offer is the one selected for the PDL on MyElectricalData, kept only
    when its type matches ``subscription`` and it maps onto prices: it can
    then price the consumption on its own (see CONF_OFFER_PRICES).

    The suggested prices are the offer's, else (Tempo only) the ones of the
    current EDF Tempo offer of the catalogue; None lets the form fall back to
    static defaults. The monthly subscription is left out: when none is
    stored, myelectricaldatapy follows the selected offer on its own.
    """
    offer: EnergyOffer | None = None
    prices = None
    try:
        selected = await api.async_get_selected_offer(pdl)
        if selected is not None and selected.offer_type == OFFER_TYPES[subscription]:
            prices = selected.to_prices()
            offer = selected if prices is not None else None
        if prices is None and subscription == ATTR_TEMPO:
            prices = await api.async_get_tempo_prices()
    except EnedisException as error:
        _LOGGER.debug("Offer prices unavailable: %s", error)
    if prices is None or (subscription != ATTR_STANDARD and prices.offpeak is None):
        return None, None
    return offer, prices.model_dump(
        exclude_none=True, exclude={CONF_SUBSCRIPTION_PRICE}
    )


def _offer_label(offer: EnergyOffer) -> str:
    """Return the offer name shown in the pricing source menu."""
    return f"{offer.name} ({offer.offer_type})" if offer.name else offer.offer_type


def _copy_intervals(
    intervals: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, str]]:
    """Return a copy of ``intervals`` that can be edited in place."""
    return {key: dict(value) for key, value in intervals.items()}


def _default_intervals() -> dict[str, dict[str, str]]:
    """Return a fresh copy of the built-in off-peak windows (22:00 -> 06:00)."""
    return _copy_intervals(DEFAULT_CONSUMPTION_TEMPO[ATTR_INTERVALS])


async def _async_contract_intervals(
    api: Enedis, pdl: str
) -> dict[str, dict[str, str]] | None:
    """Return the offpeak windows known by MyElectricalData, if any.

    myelectricaldatapy reads them from the Enedis contract, else from the
    offpeak hours set on the PDL of the MyElectricalData account.
    """
    contract = None
    try:
        contract = await api.async_get_contract(pdl)
    except EnedisException as error:
        _LOGGER.debug("Contract unavailable: %s", error)
    return parse_offpeak_hours(contract.offpeak_hours if contract else None) or None


def _subscription_pricing_schema(
    subscription: str,
    current: dict[str, Any],
    defaults: dict[str, Any] | None = None,
) -> vol.Schema:
    """Return the tariff fields relevant to the given subscription type.

    Stored prices come first, then ``defaults`` (see _async_offer_prices),
    then the static defaults. The monthly subscription is optional: left
    empty, the one of the offer selected on MyElectricalData applies.
    """
    prices = current.get(ATTR_PRICES, {})
    defaults = defaults or {}
    schema: dict[Any, Any] = {}
    if subscription == ATTR_TEMPO:
        tempo = defaults or DEFAULT_CONSUMPTION_TEMPO[ATTR_PRICES]
        for note, prefix in ((ATTR_STANDARD, "s"), (ATTR_OFFPEAK, "o")):
            for color in (TEMPO_B, TEMPO_W, TEMPO_R):
                default = prices.get(note, {}).get(color, tempo[note][color])
                schema[vol.Required(f"{prefix}_{color}", default=default)] = vol.Coerce(
                    float
                )
    else:
        notes = [(ATTR_STANDARD, DEFAULT_CC_PRICE)]
        if subscription == ATTR_HPHC:
            notes = [
                (ATTR_STANDARD, DEFAULT_HP_PRICE),
                (ATTR_OFFPEAK, DEFAULT_HC_PRICE),
            ]
        for note, fallback in notes:
            default = prices.get(note, {}).get(
                ATTR_PRICE, defaults.get(note, {}).get(ATTR_PRICE, fallback)
            )
            schema[vol.Required(note, default=default)] = vol.Coerce(float)
    schema[
        vol.Optional(
            CONF_SUBSCRIPTION_PRICE,
            description={"suggested_value": prices.get(CONF_SUBSCRIPTION_PRICE)},
        )
    ] = vol.All(vol.Coerce(float), vol.Range(min=0))
    return vol.Schema(schema)


def _extract_subscription_prices(
    subscription: str, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Build the Prices payload from a submitted pricing form.

    Returns a mapping shaped like myelectricaldatapy's Prices model: a
    ``standard`` mapping and, when the subscription splits peak/offpeak, a
    matching ``offpeak`` one. The caller stores it under ATTR_PRICES.
    """
    if subscription == ATTR_HPHC:
        prices = Prices(
            standard=StandardPrice(price=user_input[ATTR_STANDARD]),
            offpeak=StandardPrice(price=user_input[ATTR_OFFPEAK]),
        )
    elif subscription == ATTR_TEMPO:
        prices = Prices(
            standard=TempoPrice(**{c: user_input[f"s_{c}"] for c in TEMPO_DAYS}),
            offpeak=TempoPrice(**{c: user_input[f"o_{c}"] for c in TEMPO_DAYS}),
        )
    else:
        prices = Prices(standard=StandardPrice(price=user_input[ATTR_STANDARD]))
    prices.subscription = user_input.get(CONF_SUBSCRIPTION_PRICE)
    return prices.model_dump(exclude_none=True)


def _standard_prices(price: float) -> dict[str, Any]:
    """Return a single-rate Prices payload holding only the standard bucket."""
    return Prices(standard=StandardPrice(price=price)).model_dump(exclude_none=True)


def _read_standard_price(prices: dict[str, Any], default: float) -> float:
    """Return the standard single-rate price from a Prices payload."""
    return prices.get(ATTR_STANDARD, {}).get(ATTR_PRICE, default)


class _RulesFlowMixin(ConfigEntryBaseFlow):
    """Shared off-peak interval (rules) editing sub-flow.

    Subclasses expose ``_intervals_for(step_id)`` (the mutable id -> window
    map to edit) and ``_after_rules(step_id)`` (the step to resume once a
    window has been saved or deleted).
    """

    _conf_rule_id: str | None = None

    def _intervals_for(self, step_id: str | None) -> dict[str, dict[str, str]]:
        """Return the mutable interval map for the given section."""
        raise NotImplementedError

    async def _after_rules(self, step_id: str | None) -> ConfigFlowResult:
        """Return the step to resume after the rules form."""
        raise NotImplementedError

    async def async_step_rules(
        self,
        user_input: dict[str, Any] | None = None,
        rule_id: str | None = None,
        step_id: str | None = None,
    ) -> ConfigFlowResult:
        """Add, edit or delete a single off-peak window."""
        if rule_id is not None:
            self._conf_rule_id = rule_id if rule_id != CONF_RULE_NEW_ID else None
            return self._async_rules_form(rule_id, step_id)

        if user_input is not None:
            rule_id = user_input.get(CONF_RULE_ID, self._conf_rule_id)
            step_id = user_input["step_id"]
            if rule_id:
                rules = self._intervals_for(step_id)
                if user_input.get(CONF_RULE_DELETE, False):
                    rules.pop(str(rule_id), None)
                else:
                    rules[str(rule_id)] = {
                        CONF_RULE_START_TIME: user_input[CONF_RULE_START_TIME],
                        CONF_RULE_END_TIME: user_input[CONF_RULE_END_TIME],
                    }

        return await self._after_rules(step_id)

    @callback
    def _async_rules_form(self, rule_id: str, step_id: str | None) -> ConfigFlowResult:
        """Return the configuration form for a single off-peak window."""
        intervals = self._intervals_for(step_id)
        schema = {
            vol.Required("step_id"): step_id,
            vol.Required(CONF_RULE_START_TIME): TimeSelector(TimeSelectorConfig()),
            vol.Required(CONF_RULE_END_TIME): TimeSelector(TimeSelectorConfig()),
        }

        if rule_id == CONF_RULE_NEW_ID:
            r_id = int(max(intervals.keys())) + 1 if intervals.keys() else 1
            data_schema = vol.Schema({vol.Required(CONF_RULE_ID): str(r_id), **schema})
        else:
            data_schema = vol.Schema(
                {**schema, vol.Required(CONF_RULE_DELETE, default=False): bool}
            )

        return self.async_show_form(
            step_id="rules",
            data_schema=self.add_suggested_values_to_schema(
                data_schema, intervals.get(rule_id, {})
            ),
            last_step=False,
        )

    def get_intervals(self, step_id: str | None) -> list[SelectOptionDict]:
        """Return the interval picker options plus an 'add new' entry."""
        intervals = self._intervals_for(step_id)
        list_intervals = [
            SelectOptionDict(
                value=rule_id,
                label=f"{v.get(CONF_RULE_START_TIME)} - {v.get(CONF_RULE_END_TIME)}",
            )
            for rule_id, v in intervals.items()
        ]
        list_intervals.append(
            SelectOptionDict(value=CONF_RULE_NEW_ID, label=CONF_RULE_NEW_ID)
        )
        return list_intervals


class MyElectricalFlowHandler(
    _RulesFlowMixin, config_entries.ConfigFlow, domain=DOMAIN
):
    """Handle a config flow."""

    VERSION = 5

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}
        self._prices: dict[str, Any] = {}
        self._production_price: float = DEFAULT_PC_PRICE
        self._price_defaults: dict[str, Any] | None = None
        self._offer: EnergyOffer | None = None
        self._use_offer = False
        self._intervals: dict[str, dict[str, str]] = {}
        self._contract_intervals: dict[str, dict[str, str]] | None = None
        self._auto_offpeak = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Get option flow."""
        return MyElectricalDataOptionsFlowHandler(config_entry)

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors = {}
        if user_input is not None:
            self._async_abort_entries_match({CONF_PDL: user_input[CONF_PDL]})
            api = _create_api(
                self.hass, user_input[CONF_CLIENT_ID], user_input[CONF_CLIENT_SECRET]
            )
            if error := await _async_validate_access(api, user_input[CONF_PDL]):
                errors["base"] = error
            else:
                self._data = user_input
                self._offer, self._price_defaults = await _async_offer_prices(
                    api, user_input[CONF_PDL], user_input[CONF_SUBSCRIPTION]
                )
                if user_input[CONF_CONSUMPTION] and user_input[CONF_SUBSCRIPTION] in (
                    ATTR_HPHC,
                    ATTR_TEMPO,
                ):
                    self._contract_intervals = await _async_contract_intervals(
                        api, user_input[CONF_PDL]
                    )
                    self._intervals = _copy_intervals(
                        self._contract_intervals or _default_intervals()
                    )
                return await self.async_step_pricing_source()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(DATA_SCHEMA, user_input),
            description_placeholders={"url": URL},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Ask for new client credentials.

        Started when the credentials are rejected, or missing on an entry
        migrated from the token-based API.
        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate and store the new client credentials."""
        entry = self._get_reauth_entry()
        auth = entry.options.get(CONF_AUTH, {})
        errors: dict[str, str] = {}
        if user_input is not None:
            api = _create_api(
                self.hass, user_input[CONF_CLIENT_ID], user_input[CONF_CLIENT_SECRET]
            )
            if error := await _async_validate_access(api, entry.data[CONF_PDL]):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    options={
                        **entry.options,
                        CONF_AUTH: {
                            **auth,
                            CONF_CLIENT_ID: user_input[CONF_CLIENT_ID],
                            CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET],
                        },
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CLIENT_ID,
                        default=(user_input or auth).get(CONF_CLIENT_ID, ""),
                    ): str,
                    vol.Required(CONF_CLIENT_SECRET): SECRET_SELECTOR,
                }
            ),
            description_placeholders={"pdl": entry.data[CONF_PDL], "url": URL},
            errors=errors,
        )

    async def async_step_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the tariff(s) matching the chosen subscription."""
        subscription = self._data[CONF_SUBSCRIPTION]
        has_intervals_step = self._data[CONF_CONSUMPTION] and subscription in (
            ATTR_HPHC,
            ATTR_TEMPO,
        )
        if user_input is not None:
            self._prices = _extract_subscription_prices(subscription, user_input)
            self._use_offer = False
            return await self._async_after_pricing()

        return self.async_show_form(
            step_id="pricing",
            data_schema=_subscription_pricing_schema(
                subscription, {}, self._price_defaults
            ),
            last_step=not has_intervals_step and not self._data[CONF_PRODUCTION],
        )

    async def async_step_pricing_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to price the consumption with the MyElectricalData offer.

        Only when an offer matching the subscription is selected for the PDL;
        otherwise the prices are entered by hand.
        """
        if not self._data[CONF_CONSUMPTION] or self._offer is None:
            return await self.async_step_pricing()
        return self.async_show_menu(
            step_id="pricing_source",
            menu_options=["offer_pricing", "pricing"],
            description_placeholders={"offer": _offer_label(self._offer)},
        )

    async def async_step_offer_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Price the consumption with the offer selected on MyElectricalData."""
        self._prices = {}
        self._use_offer = True
        return await self._async_after_pricing()

    async def _async_after_pricing(self) -> ConfigFlowResult:
        """Move on once the consumption pricing is chosen."""
        if self._data[CONF_CONSUMPTION] and self._data[CONF_SUBSCRIPTION] in (
            ATTR_HPHC,
            ATTR_TEMPO,
        ):
            return await self.async_step_offpeak_source()
        return await self._async_after_intervals()

    async def _async_after_intervals(self) -> ConfigFlowResult:
        """Move on once the offpeak windows are chosen."""
        if self._data[CONF_PRODUCTION]:
            return await self.async_step_production_pricing()
        return self._async_create_entry()

    async def async_step_offpeak_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to follow the offpeak hours known by MyElectricalData.

        Only when MyElectricalData has offpeak hours for the PDL; otherwise
        the windows are set by hand (22:00 -> 06:00 by default).
        """
        if not self._contract_intervals:
            return await self.async_step_intervals()
        if user_input is not None:
            if user_input[CONF_OFFPEAK_SOURCE] == OFFPEAK_AUTO:
                return await self.async_step_offpeak_auto()
            return await self.async_step_intervals()
        return self.async_show_form(
            step_id=CONF_OFFPEAK_SOURCE,
            data_schema=_offpeak_source_schema(OFFPEAK_AUTO),
            description_placeholders={
                "hours": format_offpeak(self._contract_intervals)
            },
            last_step=False,
        )

    async def async_step_offpeak_auto(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Follow the offpeak hours of MyElectricalData (automatic mode)."""
        assert self._contract_intervals is not None
        self._intervals = _copy_intervals(self._contract_intervals)
        self._auto_offpeak = True
        return await self._async_after_intervals()

    async def async_step_intervals(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set the off-peak windows applied to the load curve by hand.

        HP/HC and Tempo split the load curve into full/offpeak buckets using
        these windows, pre-filled with the ones of MyElectricalData (22:00 ->
        06:00 when unavailable). They are then kept as entered (no automatic
        sync). Submitting without a selection keeps the windows and moves on.
        """
        if user_input is not None:
            self._auto_offpeak = False
            if selected := user_input.get(ATTR_INTERVALS):
                return await self.async_step_rules(None, selected, CONF_CONSUMPTION)
            return await self._async_after_intervals()

        return self.async_show_form(
            step_id="intervals",
            data_schema=vol.Schema(
                {
                    vol.Optional(ATTR_INTERVALS): SelectSelector(
                        SelectSelectorConfig(
                            options=self.get_intervals(CONF_CONSUMPTION),
                            mode=SelectSelectorMode.LIST,
                            translation_key="interval_key",
                        )
                    ),
                }
            ),
            last_step=not self._data[CONF_PRODUCTION],
        )

    def _intervals_for(self, step_id: str | None) -> dict[str, dict[str, str]]:
        """Return the single interval map tracked across the config flow."""
        return self._intervals

    async def _after_rules(self, step_id: str | None) -> ConfigFlowResult:
        """Return to the interval review screen after editing a window."""
        return await self.async_step_intervals()

    async def async_step_production_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the cost per kWh of the energy the user produces."""
        if user_input is not None:
            self._production_price = user_input[ATTR_STANDARD]
            return self._async_create_entry()

        return self.async_show_form(
            step_id="production_pricing",
            data_schema=vol.Schema(
                {
                    vol.Required(ATTR_STANDARD, default=DEFAULT_PC_PRICE): vol.Coerce(
                        float
                    )
                }
            ),
        )

    @callback
    def _async_create_entry(self) -> ConfigFlowResult:
        """Create the config entry from the data collected across the flow."""
        data = {CONF_PDL: self._data[CONF_PDL]}
        opts: dict[str, Any] = {
            CONF_AUTH: {
                CONF_CLIENT_ID: self._data[CONF_CLIENT_ID],
                CONF_CLIENT_SECRET: self._data[CONF_CLIENT_SECRET],
                CONF_ECOWATT: self._data[CONF_ECOWATT],
                CONF_SUBSCRIPTION: self._data[CONF_SUBSCRIPTION],
            }
        }
        if self._data[CONF_PRODUCTION]:
            opts[CONF_PRODUCTION] = {
                CONF_SERVICE: DAILY_PROD,
                ATTR_PRICES: _standard_prices(self._production_price),
            }

        if self._data[CONF_CONSUMPTION]:
            consumption: dict[str, Any] = {CONF_SERVICE: DAILY_CONSUM}
            if self._use_offer:
                consumption[CONF_OFFER_PRICES] = True
            else:
                consumption[ATTR_PRICES] = self._prices
            if self._intervals:
                consumption[ATTR_INTERVALS] = self._intervals
                consumption[CONF_AUTO_OFFPEAK] = self._auto_offpeak
            opts[CONF_CONSUMPTION] = consumption

        options = default_settings(opts)
        return self.async_create_entry(
            title=f"Linky ({self._data[CONF_PDL]})", data=data, options=options
        )


class MyElectricalDataOptionsFlowHandler(_RulesFlowMixin, config_entries.OptionsFlow):
    """Handle option."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        _auth: dict[str, Any] = config_entry.options.get(CONF_AUTH, {})
        _production: dict[str, Any] = config_entry.options.get(CONF_PRODUCTION, {})
        _consumption: dict[str, Any] = config_entry.options.get(CONF_CONSUMPTION, {})
        self._data = {
            CONF_AUTH: _auth.copy(),
            CONF_PRODUCTION: _production.copy(),
            CONF_CONSUMPTION: _consumption.copy(),
        }
        self._conf_rule_id: str | None = None
        self._price_defaults: dict[str, Any] | None = None
        self._contract_intervals: dict[str, dict[str, str]] | None = None
        self._offpeak_manual = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle options flow."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[CONF_AUTH, CONF_PRODUCTION, CONF_CONSUMPTION, SAVE],
        )

    async def async_step_authentication(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Authenticate step."""
        step_id = CONF_AUTH
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CLIENT_ID,
                    default=self._data[step_id].get(CONF_CLIENT_ID, ""),
                ): str,
                # Never sent back to the browser: left empty, the stored
                # secret is kept.
                vol.Optional(CONF_CLIENT_SECRET): SECRET_SELECTOR,
                vol.Required(
                    CONF_ECOWATT,
                    default=self._data[step_id].get(CONF_ECOWATT, False),
                ): bool,
                vol.Required(
                    CONF_SUBSCRIPTION,
                    default=self._data[step_id].get(CONF_SUBSCRIPTION, ATTR_STANDARD),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=SUBSCRIBER_CHOICE, translation_key="subscriber"
                    )
                ),
            }
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = {
                **user_input,
                CONF_CLIENT_SECRET: user_input.get(CONF_CLIENT_SECRET)
                or self._data[step_id].get(CONF_CLIENT_SECRET, ""),
            }
        if user_input is not None and (
            user_input[CONF_CLIENT_ID] != self._data[step_id].get(CONF_CLIENT_ID)
            or user_input[CONF_CLIENT_SECRET]
            != self._data[step_id].get(CONF_CLIENT_SECRET)
        ):
            api = _create_api(
                self.hass, user_input[CONF_CLIENT_ID], user_input[CONF_CLIENT_SECRET]
            )
            if error := await _async_validate_access(
                api, self.config_entry.data[CONF_PDL]
            ):
                errors["base"] = error
        if user_input is not None and not errors:
            previous = self._data[step_id].get(CONF_SUBSCRIPTION)
            self._data[step_id].update(**user_input)
            new = user_input[CONF_SUBSCRIPTION]
            if new != previous and self._data[CONF_CONSUMPTION]:
                # Standard bills a single rate, so it carries no windows; HP/HC
                # and Tempo split the load curve and fall back to 22:00 -> 06:00.
                if new == ATTR_STANDARD:
                    self._data[CONF_CONSUMPTION].pop(ATTR_INTERVALS, None)
                    self._data[CONF_CONSUMPTION].pop(CONF_AUTO_OFFPEAK, None)
                else:
                    self._data[CONF_CONSUMPTION][ATTR_INTERVALS] = _default_intervals()
            return await self.async_step_pricing_source()
        return self.async_show_form(
            step_id=step_id, data_schema=schema, errors=errors, last_step=False
        )

    async def async_step_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the tariff(s) matching the chosen subscription."""
        auth = self._data[CONF_AUTH]
        consumption = self._data[CONF_CONSUMPTION]
        subscription = auth[CONF_SUBSCRIPTION]
        if user_input is not None:
            consumption[ATTR_PRICES] = _extract_subscription_prices(
                subscription, user_input
            )
            consumption.pop(CONF_OFFER_PRICES, None)
            return await self.async_step_init()

        return self.async_show_form(
            step_id="pricing",
            data_schema=_subscription_pricing_schema(
                subscription, consumption, self._price_defaults
            ),
            last_step=False,
        )

    async def async_step_pricing_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to price the consumption with the MyElectricalData offer."""
        auth = self._data[CONF_AUTH]
        api = _create_api(self.hass, auth[CONF_CLIENT_ID], auth[CONF_CLIENT_SECRET])
        offer, self._price_defaults = await _async_offer_prices(
            api, self.config_entry.data[CONF_PDL], auth[CONF_SUBSCRIPTION]
        )
        if not self._data[CONF_CONSUMPTION] or offer is None:
            return await self.async_step_pricing()
        return self.async_show_menu(
            step_id="pricing_source",
            menu_options=["offer_pricing", "pricing"],
            description_placeholders={"offer": _offer_label(offer)},
        )

    async def async_step_offer_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Price the consumption with the offer selected on MyElectricalData.

        Prices entered before are kept for a later switch back, but ignored.
        """
        self._data[CONF_CONSUMPTION][CONF_OFFER_PRICES] = True
        return await self.async_step_init()

    async def async_step_production(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Production step."""
        step_id = CONF_PRODUCTION
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SERVICE,
                    description={
                        "suggested_value": self._data[step_id].get(CONF_SERVICE)
                    },
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=PRODUCTION_CHOICE,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="production_choice",
                    )
                ),
                vol.Required(
                    ATTR_STANDARD,
                    default=_read_standard_price(
                        self._data[step_id].get(ATTR_PRICES, {}), DEFAULT_PC_PRICE
                    ),
                ): vol.Coerce(float),
            }
        )
        if user_input is not None:
            self._data[step_id].update(
                {
                    CONF_SERVICE: user_input.get(CONF_SERVICE),
                    ATTR_PRICES: _standard_prices(user_input[ATTR_STANDARD]),
                }
            )
            return await self.async_step_init()
        return self.async_show_form(
            step_id=step_id, data_schema=schema, last_step=False
        )

    async def async_step_consumption(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Consumption step."""
        step_id = CONF_CONSUMPTION
        consumption = self._data[step_id]
        # HP/HC and Tempo can only be billed from the load curve, so they don't
        # get the daily/detail choice: default_settings() would force it back
        # to detail on save anyway (see there).
        forces_detail = self._data[CONF_AUTH].get(CONF_SUBSCRIPTION) in (
            ATTR_HPHC,
            ATTR_TEMPO,
        )
        if forces_detail and not self._offpeak_manual:
            auth = self._data[CONF_AUTH]
            if auth.get(CONF_CLIENT_ID) and auth.get(CONF_CLIENT_SECRET):
                api = _create_api(
                    self.hass, auth[CONF_CLIENT_ID], auth[CONF_CLIENT_SECRET]
                )
                self._contract_intervals = await _async_contract_intervals(
                    api, self.config_entry.data[CONF_PDL]
                )
            # else: entry migrated from the token API, not re-authenticated.
            if self._contract_intervals:
                return await self.async_step_offpeak_source()
        if forces_detail and not consumption.get(ATTR_INTERVALS):
            consumption[ATTR_INTERVALS] = _default_intervals()
        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SERVICE,
                    description={
                        "suggested_value": DETAIL_CONSUM
                        if forces_detail
                        else self._data[step_id].get(CONF_SERVICE)
                    },
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[DETAIL_CONSUM]
                        if forces_detail
                        else CONSUMPTION_CHOICE,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="consumption_choice",
                    )
                ),
            }
        )
        # Standard bills a single rate: offpeak windows would only split the
        # data into sensors it does not have (issue #176).
        if forces_detail:
            data_schema = data_schema.extend(
                {
                    vol.Optional(ATTR_INTERVALS): SelectSelector(
                        SelectSelectorConfig(
                            options=self.get_intervals(step_id),
                            mode=SelectSelectorMode.LIST,
                            translation_key="interval_key",
                        )
                    ),
                }
            )
        if user_input is not None:
            self._data[step_id].update({CONF_SERVICE: user_input.get(CONF_SERVICE)})
            if sel_interval := user_input.get(ATTR_INTERVALS):
                return await self.async_step_rules(None, sel_interval, step_id)
            return await self.async_step_init()
        return self.async_show_form(
            step_id=step_id, data_schema=data_schema, last_step=False
        )

    async def async_step_offpeak_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to follow the offpeak hours known by MyElectricalData.

        Preselected, unless the user already set own ranges (automatic mode
        explicitly off).
        """
        assert self._contract_intervals is not None
        consumption = self._data[CONF_CONSUMPTION]
        if user_input is not None:
            if user_input[CONF_OFFPEAK_SOURCE] == OFFPEAK_AUTO:
                return await self.async_step_offpeak_auto()
            return await self.async_step_offpeak_manual()
        current = consumption.get(ATTR_INTERVALS) or {}
        manual = consumption.get(CONF_AUTO_OFFPEAK) is False and current
        return self.async_show_form(
            step_id=CONF_OFFPEAK_SOURCE,
            data_schema=_offpeak_source_schema(
                OFFPEAK_MANUAL if manual else OFFPEAK_AUTO
            ),
            description_placeholders={
                "hours": format_offpeak(self._contract_intervals),
                "current": format_offpeak(current) or "-",
            },
            last_step=False,
        )

    async def async_step_offpeak_auto(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Follow the offpeak hours of MyElectricalData (automatic mode)."""
        assert self._contract_intervals is not None
        self._data[CONF_CONSUMPTION].update(
            {
                CONF_SERVICE: DETAIL_CONSUM,
                CONF_AUTO_OFFPEAK: True,
                ATTR_INTERVALS: _copy_intervals(self._contract_intervals),
            }
        )
        return await self.async_step_init()

    async def async_step_offpeak_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the offpeak windows by hand (no automatic sync)."""
        self._offpeak_manual = True
        consumption = self._data[CONF_CONSUMPTION]
        consumption[CONF_AUTO_OFFPEAK] = False
        if not consumption.get(ATTR_INTERVALS):
            consumption[ATTR_INTERVALS] = _copy_intervals(
                self._contract_intervals or _default_intervals()
            )
        return await self.async_step_consumption()

    async def async_step_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save the updated options."""
        self._data = default_settings(self._data)
        self._data.update({"last_update": dt.now()})
        return self.async_create_entry(title="", data=self._data)

    def _intervals_for(self, step_id: str | None) -> dict[str, dict[str, str]]:
        """Return the mutable interval map for the given section."""
        if step_id is None:
            raise ValueError("step_id is required to edit off-peak windows")
        return self._data[step_id].setdefault(ATTR_INTERVALS, {})

    async def _after_rules(self, step_id: str | None) -> ConfigFlowResult:
        """Return to the edited section after saving a window."""
        if step_id == CONF_CONSUMPTION:
            return await self.async_step_consumption()
        return await self.async_step_production()


def default_settings(data: dict[str, Any]):
    """Set default data if missing.

    Consumption tariffs live under CONF_CONSUMPTION and production tariffs
    under CONF_PRODUCTION (both shaped like myelectricaldatapy's Prices
    model), entered via the config/options flow and mirrored read-only by the
    price sensors (see sensor.py). This only takes care of forcing the detail
    service with its default offpeak windows once HP/HC or Tempo data
    collection is enabled, since both need the load curve split into
    standard/offpeak buckets; daily_consumption would collapse them to a
    single value, which is what the Standard subscription is for. The stored
    tariff is left untouched.
    """
    auth = data.get(CONF_AUTH, {})
    consumption = data.get(CONF_CONSUMPTION)
    if (
        consumption
        and consumption.get(CONF_SERVICE)
        and auth.get(CONF_SUBSCRIPTION) in (ATTR_HPHC, ATTR_TEMPO)
        and consumption.get(CONF_SERVICE) != DETAIL_CONSUM
    ):
        data[CONF_CONSUMPTION] = {
            **consumption,
            CONF_SERVICE: DETAIL_CONSUM,
            ATTR_INTERVALS: consumption.get(ATTR_INTERVALS) or _default_intervals(),
        }
    elif consumption and auth.get(CONF_SUBSCRIPTION) == ATTR_STANDARD:
        # Single rate: no offpeak windows to split by (issue #176).
        data[CONF_CONSUMPTION] = {
            key: value
            for key, value in consumption.items()
            if key not in (ATTR_INTERVALS, CONF_AUTO_OFFPEAK)
        }

    return data
