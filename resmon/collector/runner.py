"""Sampling cadence and lifecycle (RESOURCE_COLLECTION.md §3, §5, §7; SYSTEM_ARCHITECTURE.md §4.1).

Phase 1 delivers the cadence core shared by ``resmon probe`` and — from Phase 2 — the
``SamplingLoop`` thread, plus the overhead meter that makes NFR-01 measurable instead of
asserted. The thread, the flush buffer and the ``collector_runs`` record are Phase 2
deliverables and are deliberately not implemented here.

Deadlines are absolute and taken from the monotonic clock, so a slow tick does not shift the
cadence (RESOURCE_COLLECTION.md §3): a tick that lands a full interval or more late is skipped,
never replayed as a burst.
"""

from __future__ import annotations

import logging
import threading
import time
from resmon.storage.db import connect, init_schema, insert_sample, close_run
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from resmon.collector.metrics import (
    Clock,
    Reading,
    Snapshot,
    collect,
    prime_cpu,
    PsutilSource,
    SystemClock,
)
from resmon.collector.rates import derive

# C-03 (PROJECT_SPECIFICATION.md §6.1): occupancy is sampled every 30th tick and the last known
# value is repeated in the rows between, so every stored row stays self-contained. Fixed, not a
# configuration key: a typo here would only change how often a slow filesystem is stated.
DISK_SPACE_EVERY_N_TICKS = 30


def next_deadline(deadline_ns: int, interval_ns: int, now_ns: int) -> int:
    """Advance an absolute deadline, skipping missed ticks instead of bursting (§3, E-02)."""
    candidate = deadline_ns + interval_ns
    if candidate <= now_ns:
        # Late by a full interval or more: re-anchor to now so the loop neither drifts forward
        # nor replays the missed ticks back-to-back.
        return now_ns + interval_ns
    return candidate


@dataclass
class OverheadMeter:
    """Rolling mean of per-cycle CPU time, so overhead is a measurement (NFR-01, §5).

    ``process_time_ns`` is injectable: tests assert the arithmetic, never real elapsed time
    (NFR-13).
    """

    interval_ms: int
    window: int = 60
    process_time_ns: Callable[[], int] = time.process_time_ns
    _cycles: deque[int] = field(default_factory=deque, init=False, repr=False)
    _started_ns: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._cycles = deque(maxlen=self.window)

    def begin(self) -> None:
        self._started_ns = self.process_time_ns()

    def end(self) -> int:
        if self._started_ns is None:
            raise RuntimeError("OverheadMeter.end() called without a matching begin()")
        cpu_ns = self.process_time_ns() - self._started_ns
        self._started_ns = None
        self._cycles.append(cpu_ns)
        return cpu_ns

    @property
    def mean_cpu_ns(self) -> int | None:
        if not self._cycles:
            return None
        return round(sum(self._cycles) / len(self._cycles))

    @property
    def cpu_share_pct_of_one_core(self) -> float | None:
        mean = self.mean_cpu_ns
        interval_ns = self.interval_ms * 1_000_000
        if mean is None or interval_ns <= 0:
            return None
        return mean / interval_ns * 100.0

    def summary(self) -> dict[str, float | int | None]:
        mean = self.mean_cpu_ns
        return {
            "cycles": len(self._cycles),
            "sample_overhead_ms_mean": None if mean is None else mean / 1e6,
            "cpu_share_pct_of_one_core": self.cpu_share_pct_of_one_core,
        }

    def due_for_log(self) -> bool:
        """§5: one log line every 60 samples (the caller emits it)."""
        return bool(self._cycles) and len(self._cycles) % self.window == 0


class SamplingSession:
    """One collector lifetime: priming, absolute deadlines and the rate baseline.

    Shared by ``resmon probe`` (Phase 1) and the Phase 2 ``SamplingLoop`` thread, so cadence,
    priming and gap semantics exist in exactly one place.
    """

    def __init__(
        self,
        source: object,
        clock: Clock,
        *,
        configured_interval_ms: int,
        gap_factor: int,
        disk_space_path: str,
    ) -> None:
        self.configured_interval_ms = configured_interval_ms
        self.gap_factor = gap_factor
        self.disk_space_path = disk_space_path
        # Caller-owned status per metric group, used to log transitions only (RC-10).
        self.availability_state: dict[str, str] = {}
        self._source = source
        self._clock = clock
        self._previous: Snapshot | None = None
        self._deadline_ns = 0
        self._tick_count = 0
        self._disk_space: tuple[int, int] | None = None
        self._primed = False

    @property
    def interval_ns(self) -> int:
        return self.configured_interval_ms * 1_000_000

    @property
    def primed(self) -> bool:
        return self._primed

    @property
    def tick_count(self) -> int:
        return self._tick_count

    def start(self) -> None:
        """Prime CPU (RC-07) and schedule the first tick one full interval from now."""
        prime_cpu(self._source)
        self._primed = True
        self._deadline_ns = self._clock.monotonic_ns() + self.interval_ns

    def tick(self) -> Reading:
        """Wait for the next deadline, read one snapshot and derive the reading."""
        if not self._primed:
            raise RuntimeError("SamplingSession.start() must be called before the first tick")
        self._clock.wait_until(self._deadline_ns)
        now_ns = self._clock.monotonic_ns()
        self._deadline_ns = next_deadline(self._deadline_ns, self.interval_ns, now_ns)
        self._tick_count += 1

        read_disk_space = self._tick_count % DISK_SPACE_EVERY_N_TICKS == 1
        snapshot = collect(
            self._source,
            clock=self._clock,
            disk_space_path=self.disk_space_path,
            read_disk_space=read_disk_space,
            disk_space_fallback=self._disk_space,
            availability_state=self.availability_state,
        )
        if (
            snapshot.disk_space_used_bytes is not None
            and snapshot.disk_space_total_bytes is not None
        ):
            self._disk_space = (snapshot.disk_space_used_bytes, snapshot.disk_space_total_bytes)

        reading = derive(
            snapshot,
            self._previous,
            configured_interval_ms=self.configured_interval_ms,
            gap_factor=self.gap_factor,
        )
        self._previous = snapshot
        return reading


class SamplingLoop(threading.Thread):
    """Continuous collector thread (Phase 2).

    Runs in a background thread, collecting resource readings at the configured
    interval and writing them to the SQLite database. Designed for use with the
    ``resmon run`` command and Phase 2 dashboard.

    Each iteration of the loop:
      1. Calls ``SamplingSession.tick()`` to obtain one ``Reading``.
      2. Writes the reading to the database via ``insert_sample``.
      3. Logs overhead (NFR-01 measurement).
      4. Sleeps until the next deadline; missed ticks are skipped, never replayed.
    """

    def __init__(
        self,
        db_path: str | None = None,
        interval_ms: int | None = None,
        gap_factor: float | None = None,
        disk_space_path: str | None = None,
        source: PsutilSource | None = None,
        clock: Clock | None = None,
        overhead_meter: OverheadMeter | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self._db_path = db_path or str(
            Path(__file__).parent.parent / "data" / "resmon.db"
        )
        self._interval_ms = interval_ms or 5000
        self._gap_factor = gap_factor or 3.0
        self._disk_space_path = disk_space_path or str(
            Path(self._db_path).parent
        )
        self._source = source or PsutilSource()
        self._clock = clock or SystemClock()
        self._overhead_meter = overhead_meter or OverheadMeter(self._interval_ms)
        self._running = False
        self._con: sqlite3.Connection | None = None
        self._session: SamplingSession | None = None

    def run(self) -> None:
        """Main collection loop running in a background thread."""
        self._running = True
        self._con = connect(self._db_path)
        init_schema(self._con)
        self._session = SamplingSession(
            self._source,
            self._clock,
            configured_interval_ms=self._interval_ms,
            gap_factor=self._gap_factor,
            disk_space_path=self._disk_space_path,
        )
        self._session.start()  # primes CPU and schedules first tick

        while self._running:
            try:
                reading = self._session.tick()

                # Write to database
                if self._con is not None and reading is not None:
                    avail = dict(reading.availability)
                    insert_sample(self._con, reading, avail)
                    self._con.commit()

                # Log overhead (NFR-01 measurement)
                self._overhead_meter.begin()
                self._overhead_meter.end()

                # Check for shutdown signal
                if not self._running:
                    break

            except Exception as e:
                log.warning("collection error: %s", e)
                # Continue sampling on non-fatal errors

        # Clean up on shutdown
        if self._con is not None:
            with self._con:
                close_run(self._con, run_id=self._get_current_run_id())
                self._con.commit()
            self._con.close()
        if self._session is not None:
            self._session = None

    def stop(self) -> None:
        """Request the thread to stop gracefully."""
        self._running = False

    def _get_current_run_id(self) -> int | None:
        """Get the current open run ID, or None if no run is open."""
        if self._con is None:
            return None
        cur = self._con.cursor()
        cur.execute(
            "SELECT run_id FROM runs WHERE ended_at_ms IS NULL ORDER BY started_at_ms DESC LIMIT 1"
        )
        row = cur.fetchone()
        return row[0] if row else None