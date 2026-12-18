"""Diagnostics support for MyElectricalData."""

from __future__ import annotations

from datetime import date, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_TOKEN
from homeassistant.core import HomeAssistant
from myelectricaldatapy.const import ATTR_END, ATTR_FN, ATTR_INTERVALS, ATTR_START
from pydantic import BaseModel

from .const import CONF_PDL

if TYPE_CHECKING:
    from . import MyElectricalDataConfigEntry
    from .coordinator import EnedisDataUpdateCoordinator

REDACTED = "**REDACTED**"

# Credentials and personal data: never part of a diagnostics file.
TO_REDACT = {
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_TOKEN,
    CONF_PDL,
    "usage_point_id",
    "customer_id",
    "title",
    "unique_id",
    "street",
    "locality",
    "postal_code",
    "insee_code",
    "city",
    "firstname",
    "lastname",
}


def _library_version() -> str | None:
    """Return the installed myelectricaldatapy version."""
    try:
        return version("myelectricaldatapy")
    except PackageNotFoundError:
        return None


def _jsonable(value: Any) -> Any:
    """Convert models, dates and containers to JSON-serializable data."""
    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump(exclude_none=True))
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return repr(value)


def _mask_pdl(value: Any, pdl: str) -> Any:
    """Hide the PDL wherever it appears (entity ids, unique ids, messages)."""
    if not pdl:
        return value
    if isinstance(value, str):
        return value.replace(pdl, REDACTED)
    if isinstance(value, dict):
        return {
            _mask_pdl(key, pdl): _mask_pdl(item, pdl) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_pdl(item, pdl) for item in value]
    return value


def _collect_params(api: Any) -> dict[str, Any]:
    """Describe the collections handed to the library (range, state, size).

    Reads the library's private ``_params``: the collected readings themselves
    are left out, only their count is kept.
    """
    params: dict[str, Any] = {}
    for mode, attr in (getattr(api, "_params", None) or {}).items():
        fn = attr.get(ATTR_FN)
        params[str(mode)] = {
            "function": getattr(fn, "__name__", repr(fn)) if fn else None,
            "start": attr.get(ATTR_START),
            "end": attr.get(ATTR_END),
            "collected": attr.get("collected", False),
            "readings": len(attr.get("data") or []),
            "intervals": attr.get(ATTR_INTERVALS),
        }
    return params


def _api_diagnostics(coordinator: EnedisDataUpdateCoordinator) -> dict[str, Any]:
    """Return the state of the EnedisByPDL client."""
    api = getattr(coordinator, "api", None)
    if api is None:
        return {"error": "API client not initialised"}
    return {
        "subscription": getattr(api.subscription, "name", api.subscription),
        "is_connected": api.is_connected,
        "has_parameters": api.has_parameters,
        "has_collected": api.has_collected,
        "ecowatt_subscription": api.has_ecowatt_subscription,
        "maxpower_subscription": api.has_maxpower_subscription,
        "last_access": api.last_access,
        "last_refresh": api.last_refresh,
        "access": api.access,
        "usage_stats": api.usage_stats,
        "contract": api.contract,
        "offer": api.offer,
        "offpeak_intervals": api.offpeak_intervals,
        "collections": _collect_params(api),
    }


def _coordinator_diagnostics(
    coordinator: EnedisDataUpdateCoordinator,
) -> dict[str, Any]:
    """Return the state of the update coordinator."""
    return {
        "last_update_success": coordinator.last_update_success,
        "last_exception": repr(coordinator.last_exception)
        if coordinator.last_exception
        else None,
        "update_interval": str(coordinator.update_interval),
        "throttle_retry_scheduled": coordinator._throttle_retry_unsub is not None,
        "start_floor": coordinator._start_floor,
        "start_floor_per_service": {
            service: coordinator._start_floor_for(service)
            for service in coordinator._start_floor
        },
        "last_stat": coordinator.last_stat,
        "sensors": {
            item.get("entity_id", key): {
                "mode": item.get("mode"),
                "kind": item.get("kind"),
                "note": item.get("note"),
                "summary": item.get("summary"),
            }
            for key, item in (coordinator.data or {}).items()
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MyElectricalDataConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = getattr(entry, "runtime_data", None)
    pdl = entry.data.get(CONF_PDL, "")

    data: dict[str, Any] = {
        "library_version": _library_version(),
        "entry": {
            "version": entry.version,
            "minor_version": entry.minor_version,
            "state": entry.state.value,
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
    }
    if coordinator is not None:
        data["coordinator"] = _coordinator_diagnostics(coordinator)
        data["api"] = _api_diagnostics(coordinator)

    return _mask_pdl(async_redact_data(_jsonable(data), TO_REDACT), pdl)
