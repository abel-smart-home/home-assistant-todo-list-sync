"""In-memory timings for the diagnostic download."""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic
from typing import Any

from homeassistant.util import dt as dt_util


class OperationTiming:
    """Keep the latest attempt and the latest success and failure separately."""

    def __init__(self) -> None:
        self._last_attempt: dict[str, Any] | None = None
        self._last_success: dict[str, Any] | None = None
        self._last_failure: dict[str, Any] | None = None

    @contextmanager
    def measure(self, **details: str | None) -> Iterator[dict[str, Any]]:
        """Measure one operation and allow its caller to annotate the outcome."""
        start = monotonic()
        attempt: dict[str, Any] = {
            "started_at": dt_util.utcnow().isoformat(),
            "duration_seconds": None,
            "result": "running",
            **details,
        }
        self._last_attempt = attempt
        try:
            yield attempt
        except CancelledError:
            attempt["result"] = "cancelled"
            raise
        except Exception as err:
            attempt["result"] = "error"
            attempt.setdefault("exception_type", type(err).__name__)
            raise
        finally:
            attempt["duration_seconds"] = round(monotonic() - start, 6)
            if attempt["result"] == "running":
                attempt["result"] = "success"
            if attempt["result"] == "success":
                self._last_success = attempt
            elif attempt["result"] in {"error", "timeout"}:
                self._last_failure = attempt

    @property
    def diagnostics(self) -> dict[str, dict[str, Any] | None]:
        """Return independent snapshots for the diagnostic download."""
        return {
            "last_attempt": None
            if self._last_attempt is None
            else self._last_attempt.copy(),
            "last_success": None
            if self._last_success is None
            else self._last_success.copy(),
            "last_failure": None
            if self._last_failure is None
            else self._last_failure.copy(),
        }
