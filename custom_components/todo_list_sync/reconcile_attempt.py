"""Track observed edits and confirmed progress during one reconciliation."""

from __future__ import annotations

from .model import SyncItem
from .sync_engine import semantic_state


class ReconcileAttempt:
    """Distinguish changes outside our writes from unconfirmed provider writes."""

    def __init__(
        self,
        desired: dict[str, SyncItem],
        tracked_keys: set[str],
        snapshots: dict[str, dict[str, SyncItem]],
    ) -> None:
        self.desired = desired
        self.tracked_keys = tracked_keys
        self._observed = snapshots
        self._write_keys = {
            entity_id: self._changed_keys(current, desired)
            for entity_id, current in snapshots.items()
        }
        self._edits: dict[str, dict[str, str | None]] = {
            entity_id: {} for entity_id in snapshots
        }

    @staticmethod
    def _changed_keys(
        before: dict[str, SyncItem], after: dict[str, SyncItem]
    ) -> set[str]:
        return {
            key
            for key in before.keys() | after.keys()
            if semantic_state(before.get(key)) != semantic_state(after.get(key))
        }

    def observe(
        self,
        entity_id: str,
        current: dict[str, SyncItem],
        *,
        from_provider_operation: bool,
    ) -> bool:
        """Record independent item notification changes outside our write plan."""
        changed = self._changed_keys(self._observed[entity_id], current)
        self._observed[entity_id] = current
        edits = self._edits[entity_id]
        for key in changed:
            edits.pop(key, None)
        # A notification that changes one of our own keys may be a partial or
        # stale provider response. Do not infer independent edits from it.
        if from_provider_operation or changed & self._write_keys[entity_id]:
            return False
        independent = False
        for key in changed:
            status = semantic_state(current.get(key))
            if status != semantic_state(self.desired.get(key)):
                edits[key] = status
                independent = True
        return independent

    def _matches_key(
        self,
        entity_id: str,
        current: dict[str, SyncItem],
        key: str,
        expected: str | None,
    ) -> bool:
        status = semantic_state(current.get(key))
        edits = self._edits[entity_id]
        return status == expected or (key in edits and status == edits[key])

    def confirms(
        self, entity_id: str, current: dict[str, SyncItem], target: dict[str, SyncItem]
    ) -> bool:
        """Allow only mismatches corroborated by an independent notification."""
        return all(
            self._matches_key(entity_id, current, key, semantic_state(target.get(key)))
            for key in self._changed_keys(current, target)
        )

    def confirmed_progress(
        self,
        snapshots: dict[str, dict[str, SyncItem]],
        base: dict[str, SyncItem | None],
    ) -> dict[str, SyncItem | None]:
        """Preserve changed target values corroborated by both sides."""
        return {
            key: self.desired.get(key)
            for key in self.desired.keys() | base.keys()
            if semantic_state(base.get(key)) != semantic_state(self.desired.get(key))
            if all(
                self._matches_key(
                    entity_id, current, key, semantic_state(self.desired.get(key))
                )
                for entity_id, current in snapshots.items()
            )
        }
