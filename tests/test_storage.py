"""Storage safety and migration tests."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.todo_list_sync import storage


class FakeStore:
    """Capture Store construction and data calls."""

    created_kwargs = None

    def __init__(self, *args, **kwargs):
        type(self).created_kwargs = kwargs
        self.data = None
        self.removed = False

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    async def async_remove(self):
        self.removed = True


def test_storage_uses_atomic_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "Store", FakeStore)
    storage.SyncStorage(SimpleNamespace(), "entry-id")
    assert FakeStore.created_kwargs["private"] is True
    assert FakeStore.created_kwargs["atomic_writes"] is True


@pytest.mark.asyncio
async def test_legacy_raw_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "Store", FakeStore)
    sync_storage = storage.SyncStorage(SimpleNamespace(), "entry-id")
    sync_storage._store.data = {"last_error": "PRIVATE-TEST-ITEM-9371 failed"}
    loaded = await sync_storage.async_load()
    assert loaded["last_error_category"] == "legacy_error_redacted"
    assert "PRIVATE-TEST-ITEM-9371" not in repr(loaded)


@pytest.mark.asyncio
async def test_storage_can_be_removed_with_config_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage, "Store", FakeStore)
    sync_storage = storage.SyncStorage(SimpleNamespace(), "entry-id")
    await sync_storage.async_remove()
    assert sync_storage._store.removed is True


@pytest.mark.asyncio
async def test_v0110_storage_round_trips_without_schema_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_factory = Mock(side_effect=FakeStore)
    monkeypatch.setattr(storage, "Store", store_factory)
    hass = SimpleNamespace()
    sync_storage = storage.SyncStorage(hass, "entry-id")
    stable_record = {
        "initialized": True,
        "enabled": False,
        "shadow": {"milk": {"summary": "Milk", "status": "completed"}},
        "last_sync": "2026-12-16T01:02:03+00:00",
        "last_error": None,
        "last_error_category": None,
        "last_error_operation": None,
        "last_error_side": None,
        "last_error_type": None,
        "last_periodic_verification": "2026-12-16T01:02:03+00:00",
        "last_periodic_verification_attempt": "2026-12-16T01:02:02+00:00",
        "last_periodic_verification_result": "synchronized",
        "last_periodic_refresh_mode": "alexa_full_sync",
        "periodic_verification_count": 2431,
        "retry_count_total": 47,
        "last_retry": "2026-12-16T01:02:02+00:00",
        "last_retry_result": "recovered",
    }
    sync_storage._store.data = stable_record

    await sync_storage.async_save(**await sync_storage.async_load())

    assert sync_storage._store.data == stable_record
    store_factory.assert_called_once_with(
        hass, 1, "todo_list_sync.entry-id", private=True, atomic_writes=True
    )
