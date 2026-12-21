"""Sampling cadence and the collector thread (RESOURCE_COLLECTION.md §3, §5, §7; SYSTEM_ARCHITECTURE.md §4.1).

``SamplingSession`` is the cadence core shared by ``resmon probe`` and the ``SamplingLoop`` thread:
priming, absolute monotonic deadlines and the rate baseline exist in exactly one place.
``SamplingLoop`` adds persistence, anomaly detection, retention and the run record.

Deadlines are absolute and taken from the monotonic clock, so a slow tick does not shift the
cadence (RESOURCE_COLLECTION.md §3): a tick that lands a full interval or more late is skipped,
never replayed as a burst.
"""

from __future__ import annotations

import logging
import platform as platform_module
import socket
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import psutil

from resmon import __version__
from resmon.alerts import AlertService
from resmon.anomaly.detector import Detector, Episode
from resmon.collector.metrics import (
    Clock,
    PsutilSource,
    Reading,
    Snapshot,
    SystemClock,
    collect,
    prime_cpu,
    resolve_sample_ts_ms,
)
from resmon.collector.processes import ProcessMonitor, attribution
from resmon.collector.rates import derive
from resmon.config import Config
from resmon.storage import repository
from resmon.storage.db import connect
from resmon.thresholds import ThresholdManager, resolve_anomaly_config, resolve_override

log = logging.getLogger("resmon.collector")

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




# --------------------------------------------------------------------------------------
# Collector thread (Phase 2/3)
# --------------------------------------------------------------------------------------


@dataclass
class CollectorStatus:
    """Per-process counters read by ``/api/v1/health`` (API_SPECIFICATION.md §4.1).

    Written only by the collector thread; readers see plain ints/strings, which are replaced
    atomically under the GIL, so no lock is needed for a monitoring snapshot.
    """

    expected: bool = False
    state: str = "stopped"  # starting | running | stopped | failed
    run_id: int | None = None
    interval_ms: int = 0
    samples_written: int = 0
    samples_skipped: int = 0
    write_errors: int = 0
    metric_errors: int = 0
    last_sample_ts_ms: int | None = None
    last_prune_ts_ms: int | None = None
    last_error: str | None = None
    overhead: dict[str, float | int | None] = field(default_factory=dict)


class CollectorConflict(RuntimeError):
    """A second collector on the same database (D-023). The CLI exits with code 3."""

    exit_code = 3


class _InterruptibleClock:
    """Delegates to a real clock but returns from ``wait_until`` as soon as ``stop`` is set."""

    def __init__(self, clock: Clock, stop: threading.Event) -> None:
        self._clock = clock
        self._stop = stop

    def monotonic_ns(self) -> int:
        return self._clock.monotonic_ns()

    def wall_ms(self) -> int:
        return self._clock.wall_ms()

    def wait_until(self, deadline_ns: int) -> None:
        if not isinstance(self._clock, SystemClock):
            self._clock.wait_until(deadline_ns)  # fake clocks advance instantly
            return
        remaining = (deadline_ns - self._clock.monotonic_ns()) / 1e9
        if remaining > 0:
            self._stop.wait(remaining)


class DatabaseSink:
    """Persists detector episodes through the repository (ANOMALY_DETECTION.md §7)."""

    def __init__(
        self,
        con: sqlite3.Connection,
        processes: ProcessMonitor | None = None,
        alerts: AlertService | None = None,
    ) -> None:
        self.con = con
        self.processes = processes
        self.alerts = alerts
        self._severity_by_event: dict[int, str] = {}

    def _notify(self, episode: Episode, trigger: str) -> None:
        """Queue delivery rows only; network work belongs to the dispatcher thread."""
        if self.alerts is None or episode.event_id is None:
            return
        event = {
            "event_id": episode.event_id,
            "rule": episode.rule,
            "metric": episode.metric,
            "severity": episode.severity,
            "started_at_ms": episode.started_at_ms,
            "ended_at_ms": episode.ended_at_ms,
            "peak_value": episode.peak_value,
            "threshold_value": episode.threshold_value,
            "sample_count": episode.sample_count,
            "end_reason": episode.end_reason,
        }
        try:
            self.alerts.plan_event(self.con, event=event, trigger=trigger)
        except Exception as exc:  # noqa: BLE001 - alert planning must not block sampling
            log.error("alert delivery planning failed: %s", type(exc).__name__)

    def opened(self, episode: Episode) -> None:
        # OE-01: record which processes were the heaviest when the episode opened, so the
        # event answers "which program?" and not only "which resource?".
        if self.processes is not None:
            top = attribution(self.processes.latest, episode.metric)
            if top is not None:
                episode.detail["attribution"] = top
        try:
            episode.event_id = self._insert(episode)
        except sqlite3.IntegrityError as exc:
            # uq_events_open: a stale open row exists for this (rule, metric); close and retry.
            log.error("open episode conflict rule=%s metric=%s: %s",
                      episode.rule, episode.metric, exc)
            repository.repair_orphans(self.con)
            episode.event_id = self._insert(episode)
        if episode.event_id is not None:
            self._severity_by_event[episode.event_id] = episode.severity
            self._notify(episode, "open")

    def _insert(self, episode: Episode) -> int:
        return repository.insert_event(
            self.con,
            rule=episode.rule,
            metric=episode.metric,
            severity=episode.severity,
            started_at_ms=episode.started_at_ms,
            peak_value=episode.peak_value,
            threshold_value=episode.threshold_value,
            sample_count=episode.sample_count,
            detail=episode.detail,
        )

    def progressed(self, episode: Episode) -> None:
        if episode.event_id is not None:
            repository.update_event_progress(
                self.con, episode.event_id, peak_value=episode.peak_value,
                severity=episode.severity, sample_count=episode.sample_count,
            )
            previous = self._severity_by_event.get(episode.event_id)
            if previous is not None and previous != "critical" and episode.severity == "critical":
                self._notify(episode, "escalated")
            self._severity_by_event[episode.event_id] = episode.severity

    def closed(self, episode: Episode) -> None:
        if episode.event_id is None or episode.ended_at_ms is None:
            return
        repository.close_event(
            self.con,
            episode.event_id,
            ended_at_ms=episode.ended_at_ms,
            end_reason=episode.end_reason or "shutdown_unknown",
            peak_value=episode.peak_value,
            severity=episode.severity,
            sample_count=episode.sample_count,
            detail=episode.detail,
        )
        self._notify(episode, "closed")
        self._severity_by_event.pop(episode.event_id, None)


def host_facts() -> dict[str, str]:
    return {
        "host": socket.gethostname(),
        "platform": platform_module.platform(),
        "python_version": platform_module.python_version(),
        "psutil_version": psutil.__version__,
        "app_version": __version__,
    }


class SamplingLoop(threading.Thread):
    """The collector thread: sample -> store -> detect, once per interval.

    Owns the only write connection, created inside the thread (DATABASE_DESIGN.md §4), so the
    ``sqlite3`` same-thread rule is never bypassed. ``stop()`` interrupts the wait immediately;
    the thread then closes open episodes (``shutdown_unknown``) and its run (``signal``).
    """

    def __init__(
        self,
        config: Config,
        *,
        source: Any | None = None,
        clock: Clock | None = None,
        status: CollectorStatus | None = None,
        max_ticks: int | None = None,
        now_ms: Callable[[], int] | None = None,
        processes: ProcessMonitor | None = None,
        alerts: AlertService | None = None,
        thresholds: ThresholdManager | None = None,
    ) -> None:
        super().__init__(name="resmon-collector", daemon=True)
        self.processes = processes
        self.config = config
        if alerts is None and config.alerts.enabled:
            alerts = AlertService(config)
        self.alerts = alerts
        self.thresholds = thresholds
        self._threshold_version = 0
        self.db_path = config.storage.path
        self.status = status or CollectorStatus()
        self.status.expected = True
        self.status.state = "starting"
        self.status.interval_ms = config.collector.interval_ms
        self._stop_event = threading.Event()
        self._source = source if source is not None else PsutilSource()
        self._clock = _InterruptibleClock(clock or SystemClock(), self._stop_event)
        self._max_ticks = max_ticks
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._overhead_window: deque[int] = deque(maxlen=60)
        self.ready = threading.Event()
        self.error: BaseException | None = None

    def stop(self) -> None:
        self._stop_event.set()

    # -- lifecycle ------------------------------------------------------------------------
    def run(self) -> None:
        con: sqlite3.Connection | None = None
        detector: Detector | None = None
        exit_reason = "signal"
        try:
            # NFR-05: prime CPU and anchor the first deadline *before* the database setup, so
            # migration / repair / pruning / z-score seeding overlap the first interval instead of
            # delaying the first sample. RC-07 still holds: the first read is one interval after priming.
            session = SamplingSession(
                self._source,
                self._clock,
                configured_interval_ms=self.config.collector.interval_ms,
                gap_factor=self.config.collector.gap_factor,
                disk_space_path=self.config.effective_disk_space_path,
            )
            session.start()
            con = connect(self.db_path)
            self._refuse_if_another_collector(con)
            runs, events = repository.repair_orphans(con)
            if runs or events:
                log.warning("startup repair: closed %d run(s) and %d episode(s) left open",
                            runs, events)
            self._prune(con)
            facts = host_facts()
            run_id = repository.open_run(
                con, started_at_ms=self._now_ms(),
                sample_interval_ms=self.config.collector.interval_ms, **facts,
            )
            self.status.run_id = run_id
            raw_override = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
            override = resolve_override(raw_override, self.config.anomaly)
            if self.thresholds is not None:
                self._threshold_version = self.thresholds.sync_override(override)
                anomaly_config = self.thresholds.effective_anomaly()
            else:
                anomaly_config = resolve_anomaly_config(self.config.anomaly, override)
            detector = Detector(
                anomaly_config,
                DatabaseSink(con, self.processes, self.alerts),
                platform=facts["platform"],
            )
            seeded = detector.seed(
                repository.recent_metric_rows(con, self.config.anomaly.zscore.window))
            log.info("collector started run_id=%d interval_ms=%d db=%s zscore_seed=%d",
                     run_id, self.config.collector.interval_ms, self.db_path, seeded)
            self._loop(con, detector, session)
        except Exception as exc:  # recorded, logged and surfaced via status
            exit_reason = "error"
            self.error = exc
            self.status.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("collector failed")
        finally:
            self.ready.set()
            if con is not None:
                try:
                    if detector is not None:
                        detector.shutdown()
                    if self.status.run_id is not None:
                        repository.close_run(
                            con, self.status.run_id,
                            ended_at_ms=self.status.last_sample_ts_ms or self._now_ms(),
                            exit_reason=exit_reason,
                        )
                except sqlite3.Error:
                    log.exception("collector shutdown bookkeeping failed")
                con.close()
            self.status.state = "failed" if exit_reason == "error" else "stopped"
            log.info("collector stopped (%s)", exit_reason)

    def _refuse_if_another_collector(self, con: sqlite3.Connection) -> None:
        """D-023 / E-09: an open run whose newest sample is fresh means a live collector.

        Checked *before* orphan repair: repair closes every open run, so afterwards a live
        instance would be indistinguishable from a crashed one. A run left open by a killed
        process fails the freshness test once 3 x its interval has passed, and is then repaired.
        """
        other = repository.current_run(con)
        last = repository.last_sample_ts(con)
        if other is None or last is None:
            return
        window = 3 * max(other["sample_interval_ms"], self.config.collector.interval_ms)
        age = self._now_ms() - last
        if age <= window:
            raise CollectorConflict(
                f"another collector is writing to {self.db_path} (run {other['id']} on "
                f"{other['host']}, last sample {max(age, 0) / 1000:.1f} s ago). Stop it first, or use "
                f"--db for a separate database. If it was killed, start again after "
                f"{window / 1000:.0f} s."
            )

    def _loop(self, con: sqlite3.Connection, detector: Detector, session: SamplingSession) -> None:
        self.status.state = "running"
        self.ready.set()
        last_ts = repository.last_sample_ts(con)
        prune_every_ms = self.config.storage.prune_interval_s * 1000
        last_prune = self._now_ms()
        ticks = 0

        while not self._stop_event.is_set():
            # thread_time counts only this thread's CPU, so the idle wait inside tick() is free
            # and psutil's own cost is included (NFR-01).
            started_cpu = time.thread_time_ns()
            reading = session.tick()
            if self._stop_event.is_set():
                break
            if ticks == 0 and last_ts is not None:
                reading = self._mark_restart_gap(reading, last_ts)
            reading =             self._store(con, reading, last_ts)
            last_ts = self.status.last_sample_ts_ms or last_ts

            self._apply_thresholds(detector)
            try:
                detector.process(reading)
            except sqlite3.Error as exc:
                self.status.write_errors += 1
                log.error("anomaly event write failed: %s", exc)

            if prune_every_ms > 0 and reading.ts_ms - last_prune >= prune_every_ms:
                self._prune(con)
                last_prune = reading.ts_ms

            self._record_overhead(time.thread_time_ns() - started_cpu)
            ticks += 1
            if self._max_ticks is not None and ticks >= self._max_ticks:
                break

    def _apply_thresholds(self, detector: Detector) -> None:
        """Swap rules once the API has saved a new effective value set (v2 Phase 3)."""
        if self.thresholds is None:
            return
        version, anomaly = self.thresholds.snapshot()
        if version == self._threshold_version:
            return
        detector.apply_static_config(anomaly)
        self._threshold_version = version
        log.info("thresholds applied from saved settings (static episodes closed with manual)")

    def _mark_restart_gap(self, reading: Reading, last_ts: int) -> Reading:
        """AC-07: the first row after downtime longer than the gap threshold is a gap row.

        Within one run a gap is detected from the monotonic clock (RC-08). Across a restart there
        is no previous snapshot, so the wall-clock distance to the last *stored* sample decides.
        Its rates are already NULL (first tick, RC-04); flagging it breaks the chart line and
        makes the detector reset its counters and z-score baseline, as after a suspend.
        """
        threshold_ms = self.config.collector.gap_factor * self.config.collector.interval_ms
        downtime = reading.ts_ms - last_ts
        if downtime <= threshold_ms:
            return reading
        log.warning("collection_gap duration=%.1fs reason=collector_restart", downtime / 1000)
        return replace(reading, is_gap=True)

    def _store(self, con: sqlite3.Connection, reading: Reading, last_ts: int | None) -> Reading:
        ts_ms, regressed = resolve_sample_ts_ms(last_ts, reading.ts_ms)
        if regressed and last_ts is not None:
            log.warning("clock_regression step_ms=%d", last_ts - reading.ts_ms + 1)
            reading = replace(reading, ts_ms=ts_ms)
        if reading.errors:
            self.status.metric_errors += len(reading.errors)
        try:
            repository.insert_sample(con, reading)
            con.commit()
            self.status.samples_written += 1
            self.status.last_sample_ts_ms = reading.ts_ms
        except sqlite3.IntegrityError:
            con.rollback()
            self.status.samples_skipped += 1
            log.warning("duplicate sample ts_ms=%d skipped (E-08)", reading.ts_ms)
        except sqlite3.Error as exc:
            con.rollback()
            self.status.write_errors += 1
            self.status.last_error = f"write failed: {exc}"
            log.error("sample write failed: %s", exc)
        return reading

    def _prune(self, con: sqlite3.Connection) -> None:
        retention = self.config.storage.retention_days
        try:
            deleted = repository.prune(
                con, samples_days=retention.samples, events_days=retention.events,
                runs_days=retention.runs, now_ms=self._now_ms(),
            )
            self.status.last_prune_ts_ms = self._now_ms()
            if any(deleted.values()):
                log.info("retention pruned %s", deleted)
        except sqlite3.Error as exc:
            log.error("prune failed: %s", exc)

    def _record_overhead(self, cpu_ns: int) -> None:
        """NFR-01: CPU time of the collector thread per cycle (excludes the API threads)."""
        self._overhead_window.append(cpu_ns)
        mean_ns = sum(self._overhead_window) / len(self._overhead_window)
        interval_ns = self.config.collector.interval_ms * 1_000_000
        self.status.overhead = {
            "cycles": len(self._overhead_window),
            "sample_overhead_ms_mean": round(mean_ns / 1e6, 4),
            "cpu_share_pct_of_one_core": round(mean_ns / interval_ns * 100, 4),
        }
        if self.status.samples_written and self.status.samples_written % 60 == 0:
            log.info("overhead %s", self.status.overhead)
