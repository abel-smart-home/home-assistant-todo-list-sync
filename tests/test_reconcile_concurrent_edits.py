"""OBS-011-01 regression tests through the Core todo services and item listeners."""

import asyncio
import os
from collections import Counter
from dataclasses import replace
from itertools import count
from types import SimpleNamespace

import pytest
import pytest_asyncio
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import frontend, todo, websocket_api
from homeassistant.components.todo import TodoItemStatus, TodoListEntity
from homeassistant.components.todo.const import DATA_COMPONENT, TodoListEntityFeature
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import get_internal_store_manager

from custom_components.todo_list_sync.const import (
    CONFIRM_POLL_SECONDS,
    CONFIRM_TIMEOUT_SECONDS,
    DEBOUNCE_SECONDS,
    RETRY_DELAYS_SECONDS,
    SyncStatus,
)
from custom_components.todo_list_sync.manager import TodoListSyncManager

ACTIVE = TodoItemStatus.NEEDS_ACTION
DONE = TodoItemStatus.COMPLETED
BASE = {"Existing A": ACTIVE, "Existing B": ACTIVE, "Untouched": ACTIVE}
HISTORY = "Historical completed"
PROFILES = {
    "adds": (("add", "New A"), ("add", "New B"), ("add", "New C")),
    "completes": (("complete", "Existing A"), ("complete", "Existing B")),
    "mixed": (("add", "New A"), ("complete", "Existing A"), ("add", "New C")),
}


class Provider(TodoListEntity):
    """An offline provider that can gate, delay, drop or fail selected writes."""

    _attr_should_poll = False
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(self, side):
        self.entity_id = f"todo.test_{side}"
        self._attr_name = side
        self._attr_todo_items = []
        self._uids = count(1)
        self.calls = []
        self.before_write = None

    async def _apply(self, action, item, apply):
        self.calls.append((action, item.summary))
        if self.before_write is None or await self.before_write(action, item, apply):
            apply()

    async def async_create_todo_item(self, item):
        new = replace(item, uid=f"{self.entity_id}-{next(self._uids)}", status=ACTIVE)

        def apply():
            self._attr_todo_items = [*self.todo_items, new]
            self.async_write_ha_state()

        await self._apply("add", item, apply)

    async def async_update_todo_item(self, item):
        def apply():
            self._attr_todo_items = [
                item if existing.uid == item.uid else existing
                for existing in self.todo_items
            ]
            self.async_write_ha_state()

        await self._apply("complete", item, apply)

    async def async_delete_todo_items(self, uids):
        for item in self.todo_items:
            if item.uid not in uids:
                continue

            def apply(uid=item.uid):
                self._attr_todo_items = [
                    existing for existing in self.todo_items if existing.uid != uid
                ]
                self.async_write_ha_state()

            await self._apply("remove", item, apply)


class ObservedManager(TodoListSyncManager):
    """Observe completed attempts and entry to confirmation without altering them."""

    def __init__(self, *args):
        super().__init__(*args)
        self.attempts = []
        self.primary_confirm = asyncio.Event()
        self.secondary_confirm = asyncio.Event()

    async def _async_sync(self, reason, **kwargs):
        await super()._async_sync(reason, **kwargs)
        self.attempts.append(
            (self.operation_timings["sync"]["last_attempt"].copy(), self._shadow.copy())
        )

    async def _confirm_target(self, entity_id, desired, *, operation, **kwargs):
        if operation == "reconcile_confirm":
            if entity_id == self.primary_entity_id:
                self.primary_confirm.set()
            else:
                self.secondary_confirm.set()
        return await super()._confirm_target(
            entity_id, desired, operation=operation, **kwargs
        )


class Pair:
    def __init__(self, hass, primary, secondary, manager):
        self.hass = hass
        self.primary = primary
        self.secondary = secondary
        self.manager = manager

    async def edit(self, action, name, entity=None, **fields):
        entity = entity or self.primary
        token = name
        service = "add_item"
        if action != "add":
            token = next(item.uid for item in entity.todo_items if item.summary == name)
            if action == "remove":
                service = "remove_item"
            else:
                service = "update_item"
                fields.setdefault("status", DONE)
        await self.hass.services.async_call(
            "todo",
            service,
            {"entity_id": entity.entity_id, "item": token, **fields},
            blocking=True,
        )

    def gate_secondary(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def gate(_action, _item, _apply):
            self.secondary.before_write = None
            started.set()
            await release.wait()
            return True

        self.secondary.before_write = gate
        return started, release

    def protected(self):
        return [
            [
                (item.uid, item.summary, item.status, item.description)
                for item in entity.todo_items
                if item.summary in {"Untouched", HISTORY}
            ]
            for entity in (self.primary, self.secondary)
        ]

    async def settle(self, count_attempts):
        async with asyncio.timeout(40):
            while len(self.manager.attempts) < count_attempts:
                await asyncio.sleep(0.02)
        await self.manager._debounce_task
        assert len(self.manager.attempts) == count_attempts
        assert self.manager._sync_task is None
        assert self.manager._retry_task is None
        assert not self.manager._rerun_requested
        assert self.manager.status is SyncStatus.SYNCHRONIZED

    async def check(self, expected, protected):
        expected_rows = Counter(
            {(name, status): 1 for name, status in expected.items()}
        )
        expected_rows[HISTORY, DONE] = 1
        for entity in (self.primary, self.secondary):
            assert len({item.uid for item in entity.todo_items}) == len(
                entity.todo_items
            )
            assert (
                Counter((item.summary, item.status) for item in entity.todo_items)
                == expected_rows
            )
        assert self.protected() == protected
        diagnostics = self.manager.diagnostics
        assert not diagnostics["pending_primary_to_secondary"]
        assert not diagnostics["pending_secondary_to_primary"]
        assert diagnostics["last_error_category"] is None
        await self.check_storage(self.manager, expected)

    @staticmethod
    async def check_storage(manager, expected):
        stored = await manager._storage.async_load()
        assert stored["initialized"]
        assert {
            item.summary: item.status for item in stored["shadow"].values()
        } == expected
        assert stored["last_error_category"] is None


@pytest_asyncio.fixture
async def pair(tmp_path, monkeypatch):
    assert (DEBOUNCE_SECONDS, CONFIRM_TIMEOUT_SECONDS, CONFIRM_POLL_SECONDS) == (
        1.5,
        8,
        0.4,
    )
    assert RETRY_DELAYS_SECONDS == (5, 15, 60)
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    assert await async_load_base_functionality(hass)
    monkeypatch.setattr(frontend, "async_register_built_in_panel", lambda *_args: None)
    monkeypatch.setattr(websocket_api, "async_register_command", lambda *_args: None)
    assert await todo.async_setup(hass, {})
    primary = Provider("primary")
    if os.environ.get("TODO_LIST_SYNC_TEST_NATIVE_PRIMARY") == "1":
        # Optional laboratory run with Core's own Local To-do dependency.
        from homeassistant.components.local_todo.store import LocalTodoListStore
        from homeassistant.components.local_todo.todo import LocalTodoListEntity
        from ical.calendar import Calendar

        primary = LocalTodoListEntity(
            LocalTodoListStore(hass, tmp_path / "test.ics"),
            Calendar(),
            "primary",
            "primary",
        )
        primary.entity_id = "todo.test_primary"
    secondary = Provider("secondary")
    await hass.data[DATA_COMPONENT].async_add_entities([primary, secondary])
    if not isinstance(primary, Provider):
        await primary.async_update_ha_state(force_refresh=True)
    entry = SimpleNamespace(
        entry_id="test",
        title="Test lists",
        data={
            "primary_entity": primary.entity_id,
            "secondary_entity": secondary.entity_id,
        },
        options={"conflict_policy": "primary", "verification_interval": 60},
    )
    manager = ObservedManager(hass, entry)
    lists = Pair(hass, primary, secondary, manager)
    try:
        for entity in (primary, secondary):
            for name in (*BASE, HISTORY):
                await lists.edit("add", name, entity, description=f"Keep {name}")
            await lists.edit("complete", HISTORY, entity)
        secondary.calls.clear()
        await manager._async_initial_sync()
        await manager.async_setup()
        assert manager.verification_interval == 60
        yield lists
    finally:
        await manager.async_shutdown()
        await hass.async_stop(force=True)


def outcomes(pair):
    return [
        (attempt["trigger"], attempt["result"]) for attempt, _ in pair.manager.attempts
    ]


def expected_after(edits):
    return BASE | {name: ACTIVE if action == "add" else DONE for action, name in edits}


def check_superseded(pair, old_shadow):
    assert outcomes(pair) == [
        ("todo_items_changed", "superseded"),
        ("todo_items_changed", "success"),
    ]
    assert pair.manager.attempts[0][1] == old_shadow
    assert not pair.manager._reconcile_progress
    assert pair.manager.operation_timings["sync"]["last_failure"] is None
    assert pair.manager.diagnostics["retry_count_total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", PROFILES)
async def test_burst_is_coalesced(pair, profile):
    protected = pair.protected()
    edits = PROFILES[profile]
    for index, edit in enumerate(edits):
        if index:
            await asyncio.sleep(1)
        await pair.edit(*edit)
    await pair.settle(1)
    assert outcomes(pair) == [("todo_items_changed", "success")]
    await pair.check(expected_after(edits), protected)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", PROFILES)
async def test_edits_during_secondary_write(pair, profile):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    edits = PROFILES[profile]
    started, release = pair.gate_secondary()
    await pair.edit(*edits[0])
    await asyncio.wait_for(started.wait(), 5)
    for index, edit in enumerate(edits[1:]):
        if index:
            await asyncio.sleep(1)
        await pair.edit(*edit)
        assert pair.manager._sync_lock.locked()
    release.set()
    await pair.settle(2)
    check_superseded(pair, old_shadow)
    assert pair.secondary.calls == list(edits)
    await pair.check(expected_after(edits), protected)


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap", (False, True), ids=("idle", "overlap"))
async def test_edits_fifteen_seconds_apart(pair, overlap):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    edits = PROFILES["mixed"][:2]
    if overlap:
        started, release = pair.gate_secondary()
    await pair.edit(*edits[0])
    start = asyncio.get_running_loop().time()
    if overlap:
        await asyncio.wait_for(started.wait(), 5)
    else:
        await pair.settle(1)
    await asyncio.sleep(max(0, start + 15 - asyncio.get_running_loop().time()))
    await pair.edit(*edits[1])
    if overlap:
        release.set()
    await pair.settle(2)
    if overlap:
        check_superseded(pair, old_shadow)
    else:
        assert outcomes(pair) == [("todo_items_changed", "success")] * 2
    await pair.check(expected_after(edits), protected)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ("complete", "remove"))
async def test_same_new_item_uses_confirmed_progress(pair, action, tmp_path):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    started, release = pair.gate_secondary()
    await pair.edit("add", "New A")
    await asyncio.wait_for(started.wait(), 5)
    uid = next(item.uid for item in pair.primary.todo_items if item.summary == "New A")
    await pair.edit(action, "New A")
    release.set()
    await pair.settle(2)
    check_superseded(pair, old_shadow)
    expected = BASE.copy()
    if action == "complete":
        expected["New A"] = DONE
        assert [
            item.uid for item in pair.primary.todo_items if item.summary == "New A"
        ] == [uid]
    assert pair.secondary.calls == [("add", "New A"), (action, "New A")]
    await pair.check(expected, protected)

    await pair.manager.async_shutdown()
    reloaded = ObservedManager(pair.hass, pair.manager.entry)
    await reloaded.async_setup()
    try:
        assert reloaded._shadow == pair.manager._shadow
        assert [
            item.uid for item in pair.primary.todo_items if item.summary == "New A"
        ] == ([uid] if action == "complete" else [])
    finally:
        await reloaded.async_shutdown()
    restarted = HomeAssistant(str(tmp_path))
    await get_internal_store_manager(restarted).async_initialize()
    try:
        await pair.check_storage(
            ObservedManager(restarted, pair.manager.entry), expected
        )
    finally:
        await restarted.async_stop(force=True)


@pytest.mark.asyncio
async def test_edit_during_primary_confirmation(pair, monkeypatch):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    original = pair.primary.async_create_todo_item
    cache = []

    async def hold(item):
        if item.summary == "From secondary":
            cache.append(item)
        else:
            await original(item)

    monkeypatch.setattr(pair.primary, "async_create_todo_item", hold)
    await pair.edit("add", "From secondary", pair.secondary)
    await asyncio.wait_for(pair.manager.primary_confirm.wait(), 5)
    await asyncio.sleep(CONFIRM_POLL_SECONDS + 0.05)
    assert cache and not pair.manager.secondary_confirm.is_set()
    assert not pair.manager._sync_task.done()
    await pair.edit("add", "During confirmation")
    await original(cache.pop())
    await pair.settle(2)
    check_superseded(pair, old_shadow)
    await pair.check(
        BASE | {"From secondary": ACTIVE, "During confirmation": ACTIVE}, protected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ("service_call_failed", "confirmation_timeout"))
async def test_real_failure_logs_and_retries(pair, caplog, failure):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()

    async def fail(_action, _item, _apply):
        pair.secondary.before_write = None
        if failure == "service_call_failed":
            raise RuntimeError("Simulated provider failure")
        # A provider notification with stale contents is not an independent edit.
        pair.secondary.async_update_listeners()
        return False

    pair.secondary.before_write = fail
    await pair.edit("add", "Delayed")
    await pair.settle(2)
    assert outcomes(pair) == [
        ("todo_items_changed", "error"),
        ("automatic_retry", "success"),
    ]
    attempt, shadow = pair.manager.attempts[0]
    assert attempt["category"] == failure and attempt["side"] == "secondary"
    assert shadow == old_shadow
    assert pair.manager.diagnostics["last_retry_result"] == "recovered"
    assert pair.manager.diagnostics["retry_count_total"] == 1
    if failure == "confirmation_timeout":
        failed = pair.manager.operation_timings["confirmation"]["secondary"][
            "last_failure"
        ]
        assert failed["duration_seconds"] >= CONFIRM_TIMEOUT_SECONDS
    assert any(f"category={failure}" in message for message in caplog.messages)
    await pair.check(BASE | {"Delayed": ACTIVE}, protected)


@pytest.mark.asyncio
async def test_retry_preserves_confirmed_progress_when_another_write_fails(pair):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    started = asyncio.Event()
    release = asyncio.Event()

    async def fail_second(_action, item, _apply):
        if item.summary == "New B":
            pair.secondary.before_write = None
            started.set()
            await release.wait()
            raise RuntimeError("Another write failed")
        return True

    pair.secondary.before_write = fail_second
    await pair.edit("add", "New A")
    await pair.edit("add", "New B")
    await asyncio.wait_for(started.wait(), 5)
    await pair.edit("complete", "New A")
    release.set()
    await pair.settle(2)
    assert outcomes(pair) == [
        ("todo_items_changed", "error"),
        ("automatic_retry", "success"),
    ]
    attempt, shadow = pair.manager.attempts[0]
    assert attempt["category"] == "service_call_failed"
    assert shadow == old_shadow
    await pair.check(BASE | {"New A": DONE, "New B": ACTIVE}, protected)


@pytest.mark.asyncio
async def test_edit_after_partial_failure_supersedes_pending_retry(pair):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()

    async def fail_second(_action, item, _apply):
        if item.summary == "New B":
            pair.secondary.before_write = None
            raise RuntimeError("Another write failed")
        return True

    pair.secondary.before_write = fail_second
    await pair.edit("add", "New A")
    await pair.edit("add", "New B")
    await pair.manager._debounce_task
    assert pair.manager.status is SyncStatus.ERROR
    assert pair.manager._retry_task and not pair.manager._retry_task.done()
    assert (await pair.manager._storage.async_load())["shadow"] == old_shadow
    await pair.edit("complete", "New A")
    await pair.settle(2)
    assert outcomes(pair) == [
        ("todo_items_changed", "error"),
        ("todo_items_changed", "success"),
    ]
    assert pair.manager.diagnostics["last_retry_result"] == "superseded"
    assert pair.manager.diagnostics["retry_count_total"] == 0
    assert pair.secondary.calls.count(("add", "New A")) == 1
    await pair.check(BASE | {"New A": DONE, "New B": ACTIVE}, protected)


@pytest.mark.asyncio
async def test_superseded_periodic_verification_finishes_on_followup(pair):
    protected = pair.protected()
    started, release = pair.gate_secondary()
    await pair.edit("add", "New A")
    pair.manager.async_request_sync(
        "periodic_verification", refresh_secondary=True, immediate=True
    )
    await asyncio.wait_for(started.wait(), 5)
    await pair.edit("complete", "Existing A")
    release.set()
    await pair.settle(2)
    assert outcomes(pair) == [
        ("periodic_verification", "superseded"),
        ("todo_items_changed", "success"),
    ]
    stored = await pair.manager._storage.async_load()
    assert stored["periodic_verification_count"] == 1
    assert stored["last_periodic_verification_result"] == "synchronized"
    await pair.check(BASE | {"New A": ACTIVE, "Existing A": DONE}, protected)


@pytest.mark.asyncio
async def test_secondary_outage_and_reconnect_keep_primary_edits(pair):
    protected = pair.protected()
    old_shadow = pair.manager._shadow.copy()
    pair.secondary._attr_available = False
    pair.secondary.async_write_ha_state()
    await pair.hass.async_block_till_done()
    await pair.edit("add", "During outage")
    await pair.manager._debounce_task
    assert pair.manager.status is SyncStatus.WAITING_SECONDARY
    assert pair.manager._shadow == old_shadow
    assert pair.secondary.calls == []
    pair.secondary._attr_available = True
    pair.secondary.async_write_ha_state()
    await pair.hass.async_block_till_done()
    await pair.settle(3)
    assert outcomes(pair)[-1] == ("secondary_reconnected", "success")
    await pair.check(BASE | {"During outage": ACTIVE}, protected)


@pytest.mark.asyncio
async def test_stale_view_published_during_own_write_is_not_an_edit(pair):
    protected = pair.protected()
    delayed = []

    async def temporarily_stale(_action, _item, _apply):
        secondary = pair.secondary
        secondary.before_write = None
        delayed.extend(
            item for item in secondary.todo_items if item.summary == "Existing A"
        )
        secondary._attr_todo_items = [
            item for item in secondary.todo_items if item not in delayed
        ]
        secondary.async_write_ha_state()
        return True

    pair.secondary.before_write = temporarily_stale
    await pair.edit("add", "New A")
    await asyncio.wait_for(pair.manager.secondary_confirm.wait(), 5)
    await asyncio.sleep(CONFIRM_POLL_SECONDS + 0.05)
    assert not pair.manager._sync_task.done()
    pair.secondary._attr_todo_items = [*pair.secondary.todo_items, *delayed]
    pair.secondary.async_write_ha_state()
    # The restoration may request a no-op follow-up through normal listeners.
    await pair.settle(2)
    assert outcomes(pair) == [("todo_items_changed", "success")] * 2
    assert pair.secondary.calls == [("add", "New A")]
    await pair.check(BASE | {"New A": ACTIVE}, protected)
