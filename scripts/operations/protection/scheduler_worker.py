# SPDX-License-Identifier: MIT
"""Process lifecycle for periodically ticking the durable backup scheduler."""
from math import isfinite
from threading import Event
from datetime import datetime
from typing import Callable, Iterable

from .scheduler import ScheduleStore, ScheduledBackupExecutor
from .policy import BackupPolicy


class BackupSchedulerWorker:
    """Call the durable scheduler until the owning process requests shutdown.

    The worker owns no policy or execution state. The schedule store persists
    pending occurrences, while the injected provider and executor supply the
    current configuration and P4/P2 runtime composition.
    """

    def __init__(self, store: ScheduleStore,
                 policies: Callable[[], Iterable[BackupPolicy]],
                 executor: ScheduledBackupExecutor, clock: Callable[[], datetime]):
        self._store = store
        self._policies = policies
        self._executor = executor
        self._clock = clock

    def run_once(self):
        """Refresh saved policies and run due or pending occurrences once."""
        return self._store.tick(tuple(self._policies()), self._clock(), self._executor)

    def run_forever(self, stop_event: Event, interval_seconds: float = 5.0):
        """Tick immediately, then wait between ticks until shutdown is signalled.

        Failures outside an individual scheduled execution propagate to the
        process supervisor. ``ScheduleStore.tick`` records and isolates
        per-policy execution failures for safe retry.
        """
        try:
            valid_interval = (not isinstance(interval_seconds, bool)
                              and isinstance(interval_seconds, (int, float))
                              and isfinite(interval_seconds)
                              and interval_seconds > 0)
        except OverflowError:
            valid_interval = False
        if not valid_interval:
            raise ValueError("interval_seconds must be a positive finite number")

        while not stop_event.is_set():
            self.run_once()
            if stop_event.wait(interval_seconds):
                return
