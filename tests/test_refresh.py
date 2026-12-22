"""Provider refresh adapter tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientResponseError
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from custom_components.todo_list_sync import refresh

_PRIVATE = "PRIVATE-TOKEN-9371 someone@example.test milk-payload"


@pytest.fixture
def alexa_provider(monkeypatch: pytest.MonkeyPatch):
    """Provide one Alexa config entry and two observable refresh phases."""
    runtime = SimpleNamespace(
        sync_todo_list_items=AsyncMock(), async_update_listeners=Mock()
    )
    config_entry = SimpleNamespace(entry_id="cfg", runtime_data=runtime)
    registry_entry = SimpleNamespace(config_entry_id="cfg", platform="alexa_devices")
    registry = SimpleNamespace(async_get=lambda _entity_id: registry_entry)
    monkeypatch.setattr(refresh.er, "async_get", lambda _hass: registry)
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=lambda _entry_id: config_entry)
    )
    return hass, runtime


@pytest.mark.asyncio
async def test_unknown_provider_falls_back_to_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SimpleNamespace(async_get=lambda _entity_id: None)
    monkeypatch.setattr(refresh.er, "async_get", lambda _hass: registry)
    hass = SimpleNamespace()
    assert (
        await refresh.async_refresh_todo_provider(hass, "todo.generic") == "cache_only"
    )


@pytest.mark.asyncio
async def test_alexa_runtime_helper_is_feature_detected(
    alexa_provider,
) -> None:
    hass, runtime = alexa_provider
    mode = await refresh.async_refresh_todo_provider(hass, "todo.alexa")

    assert mode == "alexa_full_sync"
    runtime.sync_todo_list_items.assert_awaited_once()
    runtime.async_update_listeners.assert_called_once()


@pytest.mark.asyncio
async def test_alexa_without_known_runtime_helper_falls_back_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = SimpleNamespace()
    config_entry = SimpleNamespace(entry_id="cfg", runtime_data=runtime)
    registry_entry = SimpleNamespace(
        config_entry_id="cfg",
        platform="alexa_devices",
    )
    registry = SimpleNamespace(async_get=lambda _entity_id: registry_entry)
    monkeypatch.setattr(refresh.er, "async_get", lambda _hass: registry)
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=lambda _entry_id: config_entry)
    )

    mode = await refresh.async_refresh_todo_provider(hass, "todo.alexa")

    assert mode == "cache_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "classification"),
    [
        (TimeoutError(_PRIVATE), "timeout"),
        (ConnectionResetError(_PRIVATE), "connection"),
        (ConfigEntryAuthFailed(_PRIVATE), "authentication"),
        (ClientResponseError(None, (), status=429, message=_PRIVATE), "rate_limited"),
        (ClientResponseError(None, (), status=503, message=_PRIVATE), "provider_error"),
        (RuntimeError(f"429 {_PRIVATE}"), "unknown"),
    ],
)
async def test_query_failure_classifies_explicit_cause_and_keeps_it_private(
    alexa_provider, caplog, error, classification
) -> None:
    hass, runtime = alexa_provider
    attempt = {}
    wrapped = ConfigEntryNotReady(_PRIVATE)
    wrapped.__cause__ = error
    runtime.sync_todo_list_items.side_effect = wrapped

    with pytest.raises(ConfigEntryNotReady) as raised:
        await refresh.async_refresh_todo_provider(hass, "todo.alexa", attempt=attempt)

    assert raised.value is wrapped
    assert attempt == {
        "stage": "query",
        "exception_type": type(error).__name__,
        "classification": classification,
    }
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "ERROR"
    assert f"classification={classification}" in caplog.text
    assert _PRIVATE not in caplog.text
    assert caplog.records[0].exc_info is None
    runtime.sync_todo_list_items.assert_awaited_once()
    runtime.async_update_listeners.assert_not_called()


@pytest.mark.asyncio
async def test_notification_failure_is_distinct(alexa_provider, caplog) -> None:
    hass, runtime = alexa_provider
    attempt = {}
    runtime.async_update_listeners.side_effect = RuntimeError(_PRIVATE)

    with pytest.raises(RuntimeError):
        await refresh.async_refresh_todo_provider(hass, "todo.alexa", attempt=attempt)

    assert attempt == {
        "stage": "notification",
        "exception_type": "RuntimeError",
        "classification": "internal_error",
    }
    assert "stage=notification" in caplog.text
    assert _PRIVATE not in caplog.text
    runtime.sync_todo_list_items.assert_awaited_once()
    runtime.async_update_listeners.assert_called_once()
