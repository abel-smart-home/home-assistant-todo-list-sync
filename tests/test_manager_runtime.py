"""Focused manager recovery tests without real providers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.todo import TodoItem, TodoItemStatus
from homeassistant.core import CoreState

from custom_components.todo_list_sync import manager as manager_module
from custom_components.todo_list_sync import refresh, timing
from custom_components.todo_list_sync.const import (
    CONF_PRIMARY_ENTITY,
    CONF_SECONDARY_ENTITY,
    CONF_VERIFICATION_INTERVAL,
    SyncStatus,
)
from custom_components.todo_list_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.todo_list_sync.manager import SyncFailure, TodoListSyncManager
from custom_components.todo_list_sync.model import SyncItem


class FakeStorage:
    """Minimal storage double."""

    async def async_load(self):
        return {
            "initialized": True,
            "enabled": True,
            "shadow": {},
            "last_sync": None,
            "last_error_category": None,
            "last_error_operation": None,
            "last_error_side": None,
            "last_error_type": None,
            "last_periodic_verification": None,
            "last_periodic_verification_attempt": None,
            "last_periodic_verification_result": None,
            "last_periodic_refresh_mode": None,
            "periodic_verification_count": 0,
            "retry_count_total": 0,
            "last_retry": None,
            "last_retry_result": None,
        }

    async def async_save(self, **kwargs):
        self.saved = kwargs


def _entry():
    return SimpleNamespace(
        entry_id="entry-1",
        title="Primary ↔ Secondary",
        data={
            CONF_PRIMARY_ENTITY: "todo.primary",
            CONF_SECONDARY_ENTITY: "todo.secondary",
        },
        options={},
    )


def _hass():
    return SimpleNamespace(
        state=CoreState.running,
        data={},
        states=SimpleNamespace(get=lambda _entity_id: None),
        bus=SimpleNamespace(async_listen_once=lambda *_args: lambda: None),
    )


@pytest.mark.asyncio
async def test_running_startup_requests_fresh_secondary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    monkeypatch.setattr(sync_manager, "_bind_state_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_todo_item_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_periodic_verification", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_post_start_verification", lambda: None)
    request = Mock()
    monkeypatch.setattr(sync_manager, "async_request_sync", request)

    await sync_manager.async_setup()

    request.assert_called_once_with(
        "startup", refresh_secondary=True, allow_reload=False, immediate=True
    )


@pytest.mark.asyncio
async def test_failed_reconcile_preserves_shadow_and_schedules_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    sync_manager._initialized = True
    sync_manager._shadow = {"milk": SyncItem("Milk")}
    original_shadow = dict(sync_manager._shadow)

    monkeypatch.setattr(sync_manager, "_notify_entities", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_todo_item_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_update_missing_repairs", lambda: None)
    monkeypatch.setattr(sync_manager, "_is_entity_available", lambda _id: True)
    monkeypatch.setattr(
        sync_manager,
        "_async_reconcile",
        AsyncMock(
            side_effect=SyncFailure(
                "safe failure",
                category="service_call_failed",
                operation="add_item",
                side="secondary",
            )
        ),
    )
    monkeypatch.setattr(sync_manager, "_async_save", AsyncMock())
    schedule_retry = Mock()
    monkeypatch.setattr(sync_manager, "_schedule_retry", schedule_retry)

    await sync_manager._async_sync(
        "test",
        refresh_secondary=False,
        allow_reload=False,
        periodic_verification=False,
    )

    assert sync_manager._shadow == original_shadow
    assert sync_manager.status is SyncStatus.ERROR
    assert sync_manager.diagnostics["last_error_category"] == "service_call_failed"
    schedule_retry.assert_called_once_with(periodic_verification=False)


def test_error_diagnostics_do_not_expose_exception_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    sync_manager._record_error(RuntimeError("PRIVATE-TEST-ITEM-9371"))
    assert "PRIVATE-TEST-ITEM-9371" not in repr(sync_manager.diagnostics)
    assert sync_manager.diagnostics["last_error_category"] == "unexpected_error"
    assert sync_manager.diagnostics["last_error_type"] == "RuntimeError"


def test_initial_extra_change_queues_followup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    desired = {"milk": SyncItem("Milk")}
    primary = object()
    secondary = object()
    monkeypatch.setattr(
        sync_manager,
        "_get_todo_entity",
        lambda entity_id: primary if entity_id == "todo.primary" else secondary,
    )
    monkeypatch.setattr(
        sync_manager,
        "_snapshot_entity",
        lambda entity, **_kwargs: (
            {"milk": SyncItem("Milk"), "bread": SyncItem("Bread")}
            if entity is primary
            else desired
        ),
    )

    sync_manager._queue_followup_for_initial_extras(desired)

    assert sync_manager._rerun_requested is True


@pytest.mark.asyncio
async def test_boot_defers_fresh_startup_pass_until_home_assistant_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    captured = {}
    unsubscribe = Mock()

    def listen_once(_event_type, callback):
        captured["callback"] = callback
        return unsubscribe

    hass = _hass()
    hass.state = CoreState.starting
    hass.bus = SimpleNamespace(async_listen_once=listen_once)
    sync_manager = TodoListSyncManager(hass, _entry())
    monkeypatch.setattr(sync_manager, "_bind_state_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_todo_item_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_periodic_verification", lambda: None)
    request = Mock()
    monkeypatch.setattr(sync_manager, "async_request_sync", request)

    await sync_manager.async_setup()
    request.assert_not_called()
    assert sync_manager._post_start_unsubscribe is unsubscribe

    captured["callback"](SimpleNamespace())
    request.assert_called_once_with(
        "startup", refresh_secondary=True, allow_reload=False, immediate=True
    )
    assert sync_manager._post_start_unsubscribe is None

    await sync_manager.async_shutdown()
    unsubscribe.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_unsubscribes_pending_startup_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    unsubscribe = Mock()

    hass = _hass()
    hass.state = CoreState.starting
    hass.bus = SimpleNamespace(
        async_listen_once=lambda _event_type, _callback: unsubscribe
    )
    sync_manager = TodoListSyncManager(hass, _entry())
    monkeypatch.setattr(sync_manager, "_bind_state_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_todo_item_listeners", lambda: None)
    monkeypatch.setattr(sync_manager, "_bind_periodic_verification", lambda: None)

    await sync_manager.async_setup()
    assert sync_manager._post_start_unsubscribe is unsubscribe

    await sync_manager.async_shutdown()

    unsubscribe.assert_called_once_with()
    assert sync_manager._post_start_unsubscribe is None


def test_temporary_unavailable_state_does_not_create_missing_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    hass = _hass()
    hass.states = SimpleNamespace(
        get=lambda _entity_id: SimpleNamespace(state="unavailable")
    )
    sync_manager = TodoListSyncManager(hass, _entry())
    create = Mock()
    clear = Mock()
    monkeypatch.setattr(manager_module, "create_missing_list_issue", create)
    monkeypatch.setattr(manager_module, "clear_missing_list_issue", clear)

    sync_manager._update_missing_repair("secondary", "todo.secondary")

    create.assert_not_called()
    clear.assert_called_once()


def test_absent_entity_after_start_creates_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    create = Mock()
    monkeypatch.setattr(manager_module, "create_missing_list_issue", create)
    monkeypatch.setattr(manager_module, "clear_missing_list_issue", Mock())

    sync_manager._update_missing_repair("secondary", "todo.secondary")

    create.assert_called_once_with(
        sync_manager.hass,
        entry_id="entry-1",
        entry_title="Primary ↔ Secondary",
        side="secondary",
        entity_id="todo.secondary",
    )


class FakeTask:
    """Small task double used for scheduling tests."""

    def __init__(self) -> None:
        self.cancelled = False

    def done(self) -> bool:
        return False

    def cancel(self) -> None:
        self.cancelled = True


def test_real_event_supersedes_pending_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    hass = _hass()

    def create_task(coro, _name):
        coro.close()
        return FakeTask()

    hass.async_create_task = create_task
    sync_manager = TodoListSyncManager(hass, _entry())
    retry_task = FakeTask()
    sync_manager._retry_task = retry_task
    sync_manager._retry_attempt = 2

    sync_manager.async_request_sync("todo_items_changed")

    assert retry_task.cancelled is True
    assert sync_manager._retry_attempt == 0
    assert sync_manager._last_retry_result == "superseded"


def test_retry_budget_exhaustion_is_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    sync_manager = TodoListSyncManager(_hass(), _entry())
    sync_manager._retry_attempt = 3

    sync_manager._schedule_retry(periodic_verification=False)

    assert sync_manager._retry_task is None
    assert sync_manager._last_retry_result == "exhausted"


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["add_item", "remove_item", "update_item"])
async def test_todo_service_failures_are_structured_and_private(
    service: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    hass = _hass()
    hass.services = SimpleNamespace(
        async_call=AsyncMock(side_effect=RuntimeError("PRIVATE-TEST-ITEM-9371"))
    )
    sync_manager = TodoListSyncManager(hass, _entry())

    with pytest.raises(SyncFailure) as exc_info:
        await sync_manager._call_todo_service(
            service,
            "todo.secondary",
            {"item": "PRIVATE-TEST-ITEM-9371"},
        )

    sync_manager._record_error(exc_info.value)
    diagnostics = repr(sync_manager.diagnostics)
    assert "PRIVATE-TEST-ITEM-9371" not in diagnostics
    assert sync_manager.diagnostics["last_error_category"] == "service_call_failed"
    assert sync_manager.diagnostics["last_error_operation"] == service
    assert sync_manager.diagnostics["last_error_side"] == "secondary"


def test_state_listener_updates_repairs_on_existence_changes_even_if_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    captured = {}

    def track(_hass, _entity_ids, callback):
        captured["callback"] = callback
        return lambda: None

    monkeypatch.setattr(manager_module, "async_track_state_change_event", track)
    sync_manager = TodoListSyncManager(_hass(), _entry())
    repair = Mock()
    request = Mock()
    monkeypatch.setattr(sync_manager, "_update_missing_repair", repair)
    monkeypatch.setattr(sync_manager, "async_request_sync", request)
    sync_manager._bind_state_listeners()

    unavailable = SimpleNamespace(state="unavailable")
    captured["callback"](
        SimpleNamespace(
            data={
                "entity_id": "todo.secondary",
                "old_state": None,
                "new_state": unavailable,
            }
        )
    )
    repair.assert_called_once_with("secondary", "todo.secondary")
    request.assert_not_called()

    repair.reset_mock()
    captured["callback"](
        SimpleNamespace(
            data={
                "entity_id": "todo.secondary",
                "old_state": unavailable,
                "new_state": None,
            }
        )
    )
    repair.assert_called_once_with("secondary", "todo.secondary")


@pytest.fixture
def pair(monkeypatch: pytest.MonkeyPatch):
    """Run the real manager against two simulated to-do lists and a fake clock."""
    shared = TodoItem(uid="milk", summary="Milk", status=TodoItemStatus.NEEDS_ACTION)
    lists = {
        f"todo.{side}": SimpleNamespace(
            todo_items=[shared], supported_features=manager_module._REQUIRED_FEATURES
        )
        for side in ("primary", "secondary")
    }
    clock = SimpleNamespace(seconds=0.0)

    async def call_service(domain, service, payload, *, blocking):
        assert domain == "todo"
        assert blocking is True
        items = lists[payload["entity_id"]].todo_items
        token = payload["item"]
        if service == "add_item":
            items.append(
                TodoItem(uid=token, summary=token, status=TodoItemStatus.NEEDS_ACTION)
            )
        elif service == "remove_item":
            items[:] = [item for item in items if item.uid not in token]
        else:
            assert service == "update_item"
            for index, item in enumerate(items):
                if item.uid == token:
                    items[index] = TodoItem(
                        uid=item.uid, summary=item.summary, status=payload["status"]
                    )
        clock.seconds += 0.25

    async def full_sync():
        clock.seconds += 1.25

    provider = SimpleNamespace(
        sync_todo_list_items=AsyncMock(side_effect=full_sync),
        async_update_listeners=Mock(),
    )
    registry_entry = SimpleNamespace(config_entry_id="cfg", platform="alexa_devices")
    monkeypatch.setattr(
        refresh.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: registry_entry),
    )
    hass = _hass()
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda _entry_id: SimpleNamespace(runtime_data=provider)
    )
    hass.services = SimpleNamespace(async_call=AsyncMock(side_effect=call_service))
    hass.async_create_task = lambda coro, name: asyncio.create_task(coro, name=name)
    monkeypatch.setattr(timing, "monotonic", lambda: clock.seconds)
    monkeypatch.setattr(manager_module, "SyncStorage", lambda *_args: FakeStorage())
    entry = _entry()
    entry.options[CONF_VERIFICATION_INTERVAL] = 60
    sync_manager = TodoListSyncManager(hass, entry)
    entry.runtime_data = sync_manager
    sync_manager._initialized = True
    sync_manager._shadow = {"milk": SyncItem("Milk")}
    monkeypatch.setattr(sync_manager, "_get_todo_entity", lists.get)
    monkeypatch.setattr(sync_manager, "_notify_entities", Mock())
    monkeypatch.setattr(sync_manager, "_bind_todo_item_listeners", Mock())
    monkeypatch.setattr(sync_manager, "_update_missing_repairs", Mock())
    monkeypatch.setattr(sync_manager, "_is_entity_available", lambda _id: True)
    original_match = sync_manager._target_matches

    def timed_match(*args, **kwargs):
        clock.seconds += 0.125
        return original_match(*args, **kwargs)

    monkeypatch.setattr(sync_manager, "_target_matches", timed_match)
    return sync_manager, lists, provider, clock


@pytest.mark.asyncio
async def test_bidirectional_crud_and_operation_timings(pair) -> None:
    sync_manager, lists, provider, _clock = pair
    sync_manager._shadow["bread"] = SyncItem("Bread")
    primary, secondary = lists["todo.primary"], lists["todo.secondary"]
    primary.todo_items = [
        TodoItem(uid="milk", summary="Milk", status=TodoItemStatus.COMPLETED),
        TodoItem(uid="bread", summary="Bread", status=TodoItemStatus.NEEDS_ACTION),
        TodoItem(uid="apples", summary="Apples", status=TodoItemStatus.NEEDS_ACTION),
    ]
    secondary.todo_items.append(
        TodoItem(uid="pears", summary="Pears", status=TodoItemStatus.NEEDS_ACTION)
    )

    await sync_manager._async_sync(
        "periodic_verification",
        refresh_secondary=True,
        allow_reload=False,
        periodic_verification=True,
    )

    expected = {"Milk": "completed", "Apples": "needs_action", "Pears": "needs_action"}
    assert {item.summary: item.status for item in primary.todo_items} == expected
    assert {item.summary: item.status for item in secondary.todo_items} == expected
    assert set(sync_manager._storage.saved["shadow"]) == {"milk", "apples", "pears"}
    assert "operation_timings" not in sync_manager._storage.saved
    assert "operation_timings" not in sync_manager.diagnostics
    assert sync_manager.diagnostics["verification_interval_minutes"] == 60
    assert sync_manager.status is SyncStatus.SYNCHRONIZED
    assert sync_manager.hass.services.async_call.await_count == 4
    provider.sync_todo_list_items.assert_awaited_once()
    provider.async_update_listeners.assert_called_once()

    exported = await async_get_config_entry_diagnostics(
        sync_manager.hass, sync_manager.entry
    )
    operations = exported["runtime"]["operation_timings"]
    assert operations["provider_refresh"]["last_success"]["duration_seconds"] == 1.25
    assert operations["provider_refresh"]["last_success"]["mode"] == "alexa_full_sync"
    for side in ("primary", "secondary"):
        sample = operations["confirmation"][side]["last_success"]
        assert sample["duration_seconds"] == 0.125
        assert (
            sample["sync_started_at"]
            == operations["sync"]["last_success"]["started_at"]
        )
    assert operations["sync"]["last_success"]["duration_seconds"] == 2.5
    assert operations["sync"]["last_attempt"] == operations["sync"]["last_success"]
    assert operations["sync"]["last_failure"] is None


@pytest.mark.asyncio
async def test_provider_failure_retained_after_automatic_recovery(
    pair, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sync_manager, _lists, provider, clock = pair
    original_shadow = sync_manager._shadow.copy()
    private = "PRIVATE-TOKEN-9371"
    original_query = provider.sync_todo_list_items.side_effect

    async def fail_once():
        provider.sync_todo_list_items.side_effect = original_query
        assert (
            sync_manager.operation_timings["provider_refresh"]["last_attempt"][
                "duration_seconds"
            ]
            is None
        )
        clock.seconds += 0.5
        raise ConnectionResetError(private)

    provider.sync_todo_list_items.side_effect = fail_once
    monkeypatch.setattr(manager_module, "next_retry_delay", Mock(return_value=0.0))
    await sync_manager._async_sync(
        "periodic_verification",
        refresh_secondary=True,
        allow_reload=False,
        periodic_verification=True,
    )

    assert sync_manager._shadow == original_shadow
    assert sync_manager._storage.saved["shadow"] == original_shadow
    assert sync_manager.diagnostics["last_error_category"] == "provider_refresh_failed"
    assert (
        sync_manager.operation_timings["confirmation"]["primary"]["last_attempt"]
        is None
    )
    await sync_manager._retry_task
    await sync_manager._debounce_task

    operations = sync_manager.operation_timings
    failed = operations["provider_refresh"]["last_failure"]
    assert failed["duration_seconds"] == 0.5
    assert failed["stage"] == "query"
    assert failed["exception_type"] == "ConnectionResetError"
    assert failed["classification"] == "connection"
    assert operations["provider_refresh"]["last_attempt"]["duration_seconds"] == 1.25
    assert operations["sync"]["last_failure"]["category"] == "provider_refresh_failed"
    assert operations["sync"]["last_success"]["trigger"] == "automatic_retry"
    assert sync_manager.diagnostics["last_retry_result"] == "recovered"
    assert sync_manager.diagnostics["last_error_category"] is None
    assert sync_manager.status is SyncStatus.SYNCHRONIZED
    assert provider.sync_todo_list_items.await_count == 2
    provider.async_update_listeners.assert_called_once()
    sync_manager.hass.services.async_call.assert_not_called()
    assert private not in caplog.text
    assert private not in repr(operations)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ("primary", "secondary"))
async def test_confirmation_timeout_retains_shadow_and_identifies_phase(
    side, pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_manager, lists, provider, _clock = pair
    original_shadow = sync_manager._shadow.copy()
    source = lists["todo.secondary" if side == "primary" else "todo.primary"]
    source.todo_items.append(
        TodoItem(uid="apples", summary="Apples", status=TodoItemStatus.NEEDS_ACTION)
    )
    sync_manager.hass.services.async_call.side_effect = None
    provider.sync_todo_list_items.side_effect = RuntimeError("PRIVATE-TOKEN-9371")
    monkeypatch.setattr(manager_module, "CONFIRM_TIMEOUT_SECONDS", 0)
    schedule_retry = Mock()
    monkeypatch.setattr(sync_manager, "_schedule_retry", schedule_retry)

    await sync_manager._async_sync(
        "todo_items_changed",
        refresh_secondary=False,
        allow_reload=False,
        periodic_verification=False,
    )

    assert sync_manager._shadow == original_shadow
    assert sync_manager._storage.saved["shadow"] == original_shadow
    schedule_retry.assert_called_once_with(periodic_verification=False)
    operations = sync_manager.operation_timings
    failed_sync = operations["sync"]["last_failure"]
    assert failed_sync["category"] == "confirmation_timeout"
    assert failed_sync["side"] == side
    confirmation = operations["confirmation"][side]["last_failure"]
    assert confirmation["operation"] == "reconcile_confirm"
    assert confirmation["result"] == "timeout"
    assert confirmation["duration_seconds"] == (0.125 if side == "primary" else 0.25)
    if side == "primary":
        assert operations["confirmation"]["secondary"]["last_attempt"] is None
        provider.sync_todo_list_items.assert_not_called()
    else:
        provider.sync_todo_list_items.assert_awaited_once()
        failure = operations["provider_refresh"]["last_failure"]
        assert failure["classification"] == "unknown"
        assert failure["trigger"] == "after_confirmation_timeout"
    provider.async_update_listeners.assert_not_called()
