# Architecture

## Goal

Synchronize two existing Home Assistant `todo` entities while preserving an authoritative Primary list and surviving temporary provider outages without blindly overwriting either side.

Todo List Sync is provider-agnostic at the synchronization layer. Its principal design and validation target is **Home Assistant Local To-do ↔ Alexa Devices**, but any pair of Home Assistant `todo.*` entities can be used when both support create, update and delete operations.

## Core model

Todo List Sync stores a persistent **shadow**: the last logical state that was confirmed on both sides.

```text
Primary current ─┐
                 ├─ three-way reconcile ─ desired common state
Shadow ──────────┤
                 │
Secondary current┘
```

The shadow advances only after both sides confirm convergence.

A logical item is keyed by a normalized summary. The shadow stores only:

- display summary;
- `needs_action` / `completed` status.

Provider UIDs are not persisted because they are provider-specific and can change when an item is recreated.

## Normalization

`normalize_summary()` applies trim, Unicode NFKD decomposition, combining-mark removal, whitespace collapsing and case folding.

This is especially useful for spoken shopping-list input where capitalization and accents can vary.

## Change classification

For each logical key:

1. Neither side changed → keep state.
2. Only Primary changed → propagate Primary.
3. Only Secondary changed → propagate Secondary.
4. Both changed to the same semantic state → accept it.
5. Both changed differently → true conflict; configured policy decides.

## Initial synchronization

The first synchronization uses active items only and performs a union. It never deletes active items.

Historical completed items are intentionally excluded.

The initial confirmation is subset-based for safety. A final semantic check after the writes queues a follow-up reconciliation immediately if a user added an active item during that window.

## Completed items after initialization

A completed item is read when its normalized key is tracked by the persistent
shadow, the current reconciliation target or confirmed progress from a preceding
pass. This propagates completion of newly copied active items and keeps unrelated
historical completed entries out of reconciliation.

If a provider contains both a completed and an active item with the same normalized name, the active item wins the logical snapshot.

## Event model

The manager subscribes directly to each loaded `TodoListEntity.async_subscribe_updates()` callback and tracks normal Home Assistant state changes only for availability transitions.

Semantic signatures suppress provider/coordinator notifications when membership and active/completed state did not change.

Events are debounced. A synchronization already in progress is never cancelled; new changes are coalesced into one follow-up pass.

During reconciliation, the manager records semantic transitions from item
notifications on both lists. A transition is evidence of an independent edit
when it occurs outside that provider's own service or refresh operation and
the notification does not change keys the reconciliation planned to write on
that list. This includes a local change arriving while the secondary writes.
The live item state must still match the observed transition when confirmed.

## Startup and provider verification

If Home Assistant is still booting, the manager registers a one-shot post-start verification. Once Home Assistant reaches the running state, the startup pass asks the Secondary provider for a fresh lightweight snapshot when a compatible helper is available.

### Alexa Devices

Alexa Devices exposes a runtime `sync_todo_list_items()` helper in the Home Assistant versions targeted by this integration. Todo List Sync detects the method dynamically instead of importing private Alexa implementation classes.

When available, this returns diagnostic refresh mode:

```text
alexa_full_sync
```

### Generic providers

If no safe lightweight refresh is known, the adapter returns:

```text
cache_only
```

The synchronization engine remains fully generic. A full config-entry reload is reserved for configured reconnect recovery and is never repeated automatically by the retry sequence or periodic verification.

## Periodic safety verification

Periodic verification has a hard minimum of 30 minutes. It is independent from normal event-driven synchronization and has its own persistent diagnostics.

Its purpose is recovery from a provider-side change whose event was missed.

## Write confirmation and partial failures

Cloud-backed list writes can be eventually consistent. After mutations, Todo List Sync waits for the Home Assistant entity cache to confirm the desired semantic state.

For Secondary confirmation timeouts, the provider refresh adapter receives one lightweight refresh opportunity.

Debounce is 1.5 seconds, confirmation is 8 seconds and confirmation polls
at 0.4 seconds.

A pass whose target was superseded is recorded as `superseded` and queues a
debounced follow-up. Confirmations still require evidence of all unaffected
writes. Each changed key retains its prior target in memory when the two fresh
snapshots corroborate that target or the observed independent edit. A follow-up
or retry uses this progress in its merge. This prevents the active peer copy
from looking like a new peer addition after the source completes or deletes it.

The persistent shadow advances only once both lists confirm the same target.
An unexplained mismatch retains the confirmation and retry behavior, including
the secondary refresh fallback. A mismatch found after one side confirmed and
before the result is saved is logged as `confirmation_changed` if there is no
corroborating edit. Progress for an interrupted pass lives in memory and is
lost on reload or Core restart. Notifications that mix changes to planned
write keys or run during that same provider's operation are treated conservatively.

## Bounded retry model

Transient synchronization exceptions use this retry schedule:

```text
initial failure
  └─ 5 s  → retry 1
      └─ 15 s → retry 2
          └─ 60 s → retry 3
              └─ ERROR / exhausted
```

Retries are bounded and never loop indefinitely.

A real item event, reconnect, enable action or manual synchronization supersedes a sleeping retry. Automatic retries request a fresh Secondary snapshot when a lightweight helper exists but never repeat a heavy generic config-entry reload.

## Missing-list Repairs

`unavailable` and `unknown` states represent temporary provider conditions and keep the manager in `waiting_primary` / `waiting_secondary` without a Repair.

After Home Assistant is running, a configured entity that is genuinely absent (`hass.states.get(entity_id) is None`) creates a Home Assistant Repairs issue. The issue is automatically cleared when the entity returns.

## Storage

Each config entry uses a private Home Assistant `Store` key:

```text
todo_list_sync.<config_entry_id>
```

The store uses `atomic_writes=True`.

Stored data includes the shadow, enabled/initialized flags, successful synchronization timestamp, periodic-verification diagnostics, privacy-safe error metadata and aggregate retry diagnostics.

Deleting the config entry removes this private storage key and stale missing-list Repairs.

## Diagnostics privacy

Exported/status diagnostics deliberately omit list summaries and raw shadow contents.

v0.1.6 no longer persists raw exception messages. Only structured fields are retained:

- error category;
- operation;
- side;
- exception type.

Legacy v0.1.5 raw `last_error` values are replaced with `legacy_error_redacted` on load rather than being exposed again.

## Operation timing diagnostics in 0.1.11

`refresh.py` classifies refresh exceptions using typed evidence, including
the explicit cause chain. It records lookup, query or notification phase
when available, exception type and classification; ambiguous exceptions
remain unknown. The manager retains the existing synchronization error
category and retry behavior.

`OperationTiming` measures elapsed seconds using a monotonic clock and
retains the last attempt, last success and last failure separately. A
running attempt has no final duration. The diagnostic download includes
these under `runtime.operation_timings.sync`, `provider_refresh` and
`confirmation.primary` / `confirmation.secondary`. Secondary confirmation
can include its existing lightweight fallback refresh. The timing metadata
resets at integration reload or Core restart. Counters such as periodic
verification and total retries continue to persist via storage version 1.

The separate storage observation remains open: the in-memory shadow
assignment follows both confirmations and precedes the Store write. A
write failure could leave the in-memory reference ahead of the last saved
shadow. Its impact requires a focused injected-failure regression test
before considering a change. VF-05-A and provider timeout causes are
documented in the [physical validation record](TEST_PLAN.md#0111-physical-validation).
