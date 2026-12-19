"""Background upkeep, run by the backend every few minutes.

* index the policy PDF once per backend start (rebuilt only if the PDF changed)
* expire plans past their validity and update freeze states
* close requests that can no longer be decided (and update the manager's cards)
* keep the 14-day booking window seeded
* sync the Google calendars once per month, and purge past events from personal calendars daily
"""

import logging
import threading
from collections.abc import Callable
from datetime import date
from typing import Optional

from app.clock import club_today
from app.runtime import Runtime

logger = logging.getLogger(__name__)
RETRY_SECONDS = 60


class Maintenance:
    """A background thread that keeps the data current (see run_once)."""

    def __init__(self, runtime: Runtime, interval_minutes: int):
        """Prepare the thread; it starts with start()."""
        self._runtime = runtime
        self._interval_seconds = interval_minutes * 60
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._purged_on: Optional[date] = None
        self._indexed = False

    def start(self) -> None:
        """Start the background thread."""
        self._thread = threading.Thread(target=self._loop, name="maintenance", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to stop and wait for it briefly."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def run_once(self) -> bool:
        """Run every task; a failing task is logged and does not stop the others. Returns True if all succeeded."""
        runtime = self._runtime
        results = []
        if not self._indexed:  # retried on the next run if ChromaDB or Ollama was not ready yet
            self._indexed = self._step("policy index", runtime.knowledge_base.ensure_indexed)
            results.append(self._indexed)

        with runtime.services_scope() as services:
            results += [
                self._step("plan statuses", services.members.refresh_all_statuses),
                self._step("stale requests", services.freezes.expire_stale_requests),
                self._step("booking window", services.schedule.ensure_booking_window_seeded),
                self._step("monthly calendar sync", services.calendar_sync.sync_current_month_if_due),
            ]
            if self._purged_on != club_today() and self._step("past calendar events", services.calendar_sync.purge_past_member_events):
                self._purged_on = club_today()
        results.append(self._step("approval cards", runtime.deps.approvals.close_resolved))
        return all(results)

    def _loop(self) -> None:
        """Run the tasks every interval, or sooner after a failure, until stopped."""
        while not self._stop.is_set():
            succeeded = self.run_once()
            # Retry soon after a failure (e.g. Ollama or ChromaDB still starting up).
            self._stop.wait(self._interval_seconds if succeeded else RETRY_SECONDS)

    @staticmethod
    def _step(name: str, task: Callable[[], object]) -> bool:
        """Run one task; log a failure instead of raising, so the other tasks still run."""
        try:
            task()
            return True
        except Exception:
            logger.exception("Maintenance step '%s' failed", name)
            return False
