"""Provider refresh helpers for Todo List Sync.

The synchronization engine is generic. Home Assistant 2026.8.x Alexa Devices
currently exposes a lightweight full to-do-list refresh helper on its config-entry
runtime coordinator. Feature detection keeps that optimization isolated so other
providers and future Home Assistant versions fail safely to cache-only behavior.
"""

from __future__ import annotations

import logging
from socket import gaierror
from typing import Any

from aiohttp import ClientConnectionError, ClientResponseError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)

_ALEXA_FAILURES = {
    "CannotAuthenticate": "authentication",
    "CannotConnect": "connection",
    "CannotRetrieveData": "provider_error",
}


def _classify_exception(err: BaseException) -> str | None:
    """Classify only typed evidence from known exception sources."""
    if isinstance(err, TimeoutError):
        return "timeout"
    if isinstance(err, (ConnectionError, ClientConnectionError, gaierror)):
        return "connection"
    if isinstance(err, ConfigEntryAuthFailed):
        return "authentication"
    if isinstance(err, ClientResponseError):
        status = err.status
        if not isinstance(status, int):
            return None
        if status in {401, 403, 407}:
            return "authentication"
        if status == 408:
            return "timeout"
        if status == 429:
            return "rate_limited"
        if 500 <= status < 600:
            return "provider_error"
    # Alexa Devices is optional. Identify these types without importing its SDK.
    if type(err).__module__ == "aioamazondevices.exceptions":
        return _ALEXA_FAILURES.get(type(err).__name__)
    return None


def _failure_details(err: BaseException, stage: str) -> dict[str, str]:
    """Return safe metadata, preferring the innermost explicit cause."""
    seen: set[int] = set()
    classification = None
    while True:
        seen.add(id(err))
        classification = _classify_exception(err) or classification
        cause = err.__cause__
        if cause is None or id(cause) in seen:
            break
        err = cause
    return {
        "stage": stage,
        "exception_type": type(err).__name__,
        "classification": classification
        or ("internal_error" if stage in {"lookup", "notification"} else "unknown"),
    }


async def async_refresh_todo_provider(
    hass: HomeAssistant,
    entity_id: str,
    *,
    allow_config_entry_reload: bool = False,
    attempt: dict[str, Any] | None = None,
) -> str:
    """Try to obtain a fresh provider-side copy of a to-do entity."""

    stage = "lookup"
    try:
        registry_entry = er.async_get(hass).async_get(entity_id)
        if registry_entry is None or not registry_entry.config_entry_id:
            return "cache_only"

        config_entry = hass.config_entries.async_get_entry(
            registry_entry.config_entry_id
        )
        if config_entry is None:
            return "cache_only"

        runtime_data: Any = getattr(config_entry, "runtime_data", None)
        full_sync = getattr(runtime_data, "sync_todo_list_items", None)

        if registry_entry.platform == "alexa_devices" and callable(full_sync):
            stage = "query"
            await full_sync()
            stage = "notification"
            notify = getattr(runtime_data, "async_update_listeners", None)
            if callable(notify):
                notify()
            return "alexa_full_sync"

        if allow_config_entry_reload:
            stage = "reload"
            await hass.config_entries.async_reload(config_entry.entry_id)
            return "config_entry_reload"

        return "cache_only"
    except Exception as err:
        details = _failure_details(err, stage)
        if attempt is not None:
            attempt.update(details)
        if stage in {"query", "notification"}:
            _LOGGER.error(
                "Provider full refresh failed: stage=%s exception_type=%s classification=%s",
                details["stage"],
                details["exception_type"],
                details["classification"],
            )
        raise
