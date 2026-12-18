"""Tests for the MyElectricalData diagnostics."""

from __future__ import annotations

import json
from datetime import date
from datetime import datetime as dt
from unittest.mock import MagicMock

from myelectricaldatapy import DAILY_CONSUM, Subscription
from myelectricaldatapy.types import AccessResponse, Contract

from custom_components.myelectricaldata.coordinator import (
    EnedisDataUpdateCoordinator,
)
from custom_components.myelectricaldata.diagnostics import (
    REDACTED,
    async_get_config_entry_diagnostics,
)


def _api(pdl: str) -> MagicMock:
    api = MagicMock()
    api.subscription = Subscription.STANDARD
    api.is_connected = True
    api.has_parameters = True
    api.has_collected = False
    api.has_ecowatt_subscription = False
    api.has_maxpower_subscription = False
    api.last_access = dt(2026, 12, 18, 9, 0)
    api.last_refresh = None
    api.access = AccessResponse(valid=True, call_number=12, quota_limit=50)
    api.usage_stats = None
    api.contract = Contract(last_activation_date="2026-12-02+01:00")
    api.offer = None
    api.offpeak_intervals = [("22:00:00", "06:00:00")]

    async def fetch():  # pragma: no cover - only its name is reported
        return None

    api._params = {
        "consumption": {
            "function": fetch,
            "start": dt(2023, 12, 19),
            "end": dt(2026, 12, 19),
            "collected": False,
            "data": [{"value": 1}, {"value": 2}],
        }
    }
    return api


async def test_diagnostics_redacts_and_reports_state(
    recorder_mock, hass, config_entry, pdl
):
    """Diagnostics expose the collection state without credentials nor PDL."""
    config_entry.add_to_hass(hass)
    coordinator = EnedisDataUpdateCoordinator(hass, config_entry)
    coordinator.api = _api(pdl)
    coordinator._start_floor = {DAILY_CONSUM: date(2026, 12, 2)}
    coordinator.data = {
        f"{pdl}_consumption_full": {
            "entity_id": f"sensor.linky_{pdl}_consumption",
            "mode": "consumption",
            "kind": "energy",
            "note": "full",
            "summary": 22.1,
        }
    }
    config_entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, config_entry)
    dumped = json.dumps(result)

    assert pdl not in dumped
    assert "fake-secret" not in dumped
    assert "fake-id" not in dumped
    assert result["entry"]["options"]["authentication"]["client_secret"] == REDACTED
    assert result["coordinator"]["start_floor"] == {DAILY_CONSUM: "2026-12-02"}
    assert result["api"]["contract"]["last_activation_date"] == "2026-12-02+01:00"
    assert result["api"]["access"]["call_number"] == 12
    collection = result["api"]["collections"]["consumption"]
    assert collection == {
        "function": "fetch",
        "start": "2023-12-19T00:00:00",
        "end": "2026-12-19T00:00:00",
        "collected": False,
        "readings": 2,
        "intervals": None,
    }
    assert f"sensor.linky_{REDACTED}_consumption" in result["coordinator"]["sensors"]


async def test_diagnostics_without_coordinator(hass, config_entry):
    """An entry that failed to set up still yields its configuration."""
    config_entry.add_to_hass(hass)

    result = await async_get_config_entry_diagnostics(hass, config_entry)

    assert "coordinator" not in result
    assert result["entry"]["data"]["pdl"] == REDACTED
