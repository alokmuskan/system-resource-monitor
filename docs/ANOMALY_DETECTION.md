# Anomaly Detection

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` P-12…P-26, P-32, E-04/E-10/E-11/E-12; `RESOURCE_COLLECTION.md` §2; `DATABASE_DESIGN.md` `anomaly_events` |
| Implements | FR-10, FR-11, FR-21, OBJ-4 |
| Last updated | 2026-10-25 |

---

## 1. What "abnormal" means in this project

The project needs a definition that is **explicit, testable, and explainable in a viva** — not a model that
produces a number nobody can justify.

> **Definition.** Resource consumption is *abnormal* when a metric stays at a level that is either
> (a) **sustained above a configured operational limit** (`static_threshold`), or
> (b) **statistically far from this machine's own recent behaviour** while still being materially large
> (`zscore`), for at least P-18 consecutive samples, and the condition has not yet cleared under the
> hysteresis margin (P-19…P-21).

Two families are used, and each answers a question the other cannot:

| Family | Question it answers | Example it catches | Example it misses |
|---|---|---|---|
| **Static threshold** | "Is the machine past a level we decided is unhealthy?" | CPU pegged at 98 % for a minute | A network burst at 4 MiB/s that is 20× this machine's normal |
| **Rolling z-score** | "Is this unusual *for this machine right now*?" | A quiet laptop suddenly sending 2.5 MiB/s while its baseline is 40 KiB/s | A machine that always runs at 95 % CPU (the baseline *is* the anomaly) |

Neither family is sufficient alone: fixed thresholds ignore machine differences; z-scores ignore absolute
danger. Running both and reporting which one fired is why every episode stores `rule`.

### 1.1 Why not machine learning

| Reason | Detail |
|---|---|
| No labelled data | There is no ground truth for "abnormal" on the developer's laptop; training on self-generated labels proves nothing |
| No evaluation baseline | Precision/recall cannot be reported honestly without a labelled test set, which is out of scope |
| Unexplainable in a viva | "The model said so" is not an acceptable answer in an OS course; a threshold with a unit is |
| Non-deterministic | T-ANOM tests require identical inputs → identical episodes; statistical rules give that, trained models generally do not |
| Requirement mismatch | FR-10 asks for detection with start/end/peak; a probability per sample would satisfy neither the UI nor the report |

This is a **deliberate scope decision**, not a limitation of ambition. If time allows, a moving-average band
is a smaller, explainable addition (`SYSTEM_ARCHITECTURE.md` §10).

---

## 2. Metrics under detection

Metric identifiers are fixed by the `anomaly_events.metric` CHECK constraint and must be used everywhere
(API, UI, database):

| Metric id | Source value | Unit of `peak_value` / `threshold_value` | Static limit default | Z-score floor (P-32) |
|---|---|---|---|---|
| `cpu` | `samples.cpu_percent` | percent 0–100 | **85 %** (P-12) | 25 % |
| `memory` | computed `mem_percent` = (total − available) / total × 100 | percent 0–100 | **90 %** (P-13) | 70 % |
| `disk_read` | `samples.disk_read_bps` | bytes/s | **20 MiB/s** (P-14) | 5 MiB/s |
| `disk_write` | `samples.disk_write_bps` | bytes/s | **20 MiB/s** (P-15) | 5 MiB/s |
| `net_sent` | `samples.net_sent_bps` | bytes/s | **5 MiB/s** (P-16) | 2 MiB/s |
| `net_recv` | `samples.net_recv_bps` | bytes/s | **5 MiB/s** (P-17) | 2 MiB/s |

MiB = 1024² bytes (specification §7, P-28).

Rules that follow from the table:

- `memory` is evaluated on the **same formula** the API and dashboard use. The detector never sees a stored
  percentage, because none is stored (`DATABASE_DESIGN.md` §1).
- A metric whose value is `NULL` (unsupported platform, gap, collector error) is **not evaluated**. It cannot
  open an episode and it cannot close one — a gap is handled explicitly (§6.2).
- Disk space (`disk_space_*`) is **not** an anomaly metric in v1: it is context, and a "disk nearly full"
  alert is a capacity rule with different semantics (no rates, no z-score). Recorded as a non-goal, not
  forgotten.
- Disk and network limits are **throughput** thresholds. They flag unusually high measured bytes/s; they do not
  claim hardware saturation, link capacity, or user-visible slowness. A 20 MiB/s write on a fast NVMe device is
  harmless, and a saturated slow link may look fine. The rule is "more I/O than we decided to expect", expressed
  in bytes/s so the claim is auditable — and the report must say exactly that rather than "the disk is failing".

---

## 3. Episode model

An **episode** is one continuous abnormal period for one `(rule, metric)` pair. It is the unit shown in the UI
and stored in the database.

| Field | Meaning | Set when |
|---|---|---|
| `started_at_ms` | Timestamp of the **first triggering sample** (not the first sample over the limit — the first one that satisfied the full trigger condition) | On open |
| `ended_at_ms` | Timestamp of the **last sample that still satisfied the trigger condition** | On close |
| `peak_value` | Maximum value observed between start and close | Updated on each sample, final on close |
| `threshold_value` | The limit that was in force (percent or bytes/s); for a z-score episode, the absolute value at which the deviation trigger fired (mean + k·σ) | On open |
| `sample_count` | Number of evaluated, non-`NULL` samples with `started_at_ms ≤ ts ≤ ended_at_ms` | Incremented per sample, final on close |
| `severity` | `warning` or `critical` (§5) | Recomputable; stored on open and upgraded if it escalates |
| `end_reason` | `cleared`, `collector_gap`, `shutdown_unknown`, `manual` | On close |
| `detail` | JSON: rule parameters in force, trigger statistics, close statistics | On open, updated on close |

`ended_at_ms` deliberately points at the last **abnormal** sample, not the sample where the condition cleared.
An episode that ran 14:03:01 → 14:03:47 therefore lasts 46 s, and time-to-clear is not misreported as part of
the incident.

**At most one open episode per `(rule, metric)`** — enforced in memory and by the partial unique index
`uq_events_open` (`DATABASE_DESIGN.md` §3). The same metric can have one open `static_threshold` episode and
one open `zscore` episode simultaneously; they are distinct findings and both are shown.

---

## 4. The detector as a state machine

Each `(rule, metric)` pair runs an instance of this state machine. The machine is deliberately tiny: three
states, two counters, one rolling window.

```mermaid
stateDiagram-v2
    [*] --> Warmup
    Warmup --> Normal : min samples reached (P-24), windows seeded from history
    Normal --> Pending : value breaches trigger condition
    Pending --> Normal : value back below trigger (counter reset)
    Pending --> Active : P-18 consecutive breaching samples
    Active --> Active : still breaching (update peak, sample_count)
    Active --> Clearing : value below clear margin
    Clearing --> Active : value breaches again
    Clearing --> Closed : P-19 consecutive clearing samples
    Closed --> Normal : episode written with end_reason='cleared'
    Active --> ClosedGap : collector gap or shutdown
    ClosedGap --> Normal : episode written with end_reason collector_gap or shutdown_unknown
    Normal --> [*] : collector stopped with no open episode
```

Note the asymmetry: **triggering needs 3 consecutive samples** (15 s at the 5 s default, 3 s at 1 s),
**clearing needs 5** (25 s at the default, 5 s at 1 s) plus a margin. That asymmetry is the hysteresis that
prevents the alert-flapping a naive `if value > threshold` produces on a CPU hovering at 85 %. It also sets the
detection timescale: with 5 s sampling, an excursion shorter than ~15 s cannot become an episode (see §10).

### 4.1 Parameters in force (P-12 … P-26, P-32)

| Parameter | Default | Effect if raised | Effect if lowered |
|---|---|---|---|
| Trigger samples (P-18) | 3 | Fewer, longer incidents; slow onset missed | More false positives from single-tick spikes |
| Clear samples (P-19) | 5 | Episodes stay open longer after recovery | Flapping near the boundary |
| Clear margin, percent (P-20) | 5 points | Episodes end only after a clear drop | Episodes end on noise |
| Clear margin, rate (P-21) | 20 % of threshold | Same, for throughput metrics | Same |
| Z window (P-22) | 300 samples | Slower to adapt, catches only sustained deviation | Adapts fast; a new steady state is "normal" within minutes |
| Z multiplier (P-23) | 3.0 | Fewer statistical alerts | More alerts, more noise |
| Z minimum samples (P-24) | 60 | Longer warmup, more stable mean/σ | Noisy σ early on |

---

## 5. Static threshold rule

Evaluated per sample for each metric with a configured limit:

```
breach(value, limit)      = value >= limit
trigger_condition         = breach for P-18 consecutive evaluated samples
clear_condition(value)    = percent metrics: value <  limit - 5          (P-20)
                            rate metrics:    value <  limit * 0.8        (P-21)
clear_needed              = P-19 consecutive samples satisfying clear_condition
```

- Comparison is **inclusive** (`>=`), so a value held exactly at the limit triggers (E-11).
- Any sample that is `NULL` neither advances nor resets the counters; a **gap** resets them (§6.2).
- `threshold_value` is captured at open time so a later configuration change cannot retrospectively rewrite
  what the episode was judged against. The current configuration is also written into `detail.params`.

### 5.1 Severity (P-26)

| Condition | Severity |
|---|---|
| Percent metric ≥ limit + 10 points (e.g. CPU ≥ 95 % with limit 85 %) | `critical` |
| Rate metric ≥ 2 × limit | `critical` |
| Otherwise | `warning` |
| Any `zscore` episode | `warning` (a statistical outlier is not automatically dangerous) |

Severity is evaluated per sample while the episode is open and **upgraded in place** (never downgraded):
an episode that becomes critical stays critical, because the report should reflect the worst observed state.
The upgrade is written to `anomaly_events.severity` immediately, so a crash mid-episode does not lose it.

---

## 6. Rolling z-score rule

### 6.1 Algorithm

For each metric, keep the last **W = 300** evaluated, non-`NULL` values (`collections.deque(maxlen=W)`).

```
W          = P-22 (300)
min_n      = P-24 (60)
k          = P-23 (3.0)
floor      = P-32 for the metric

on each sample with value x (non-NULL):
    if len(window) < min_n:                       # not enough history
        window.append(x); return "not_evaluable"

    mean = fmean(window)                          # window EXCLUDES x
    sd   = pstdev(window)
    sd_floor = max(SIGMA_FLOOR[metric], 0.01 * abs(mean))   # C-02

    if sd < sd_floor:                             # a flat series has no statistical outlier
        window.append(x); return "not_evaluable"

    z = (x - mean) / sd
    trigger = (z >= k) and (x >= floor)           # deviation AND material magnitude

    window.append(x)                              # only after evaluation
    return trigger ? "breach" : "ok"
```

Design decisions embedded here, each of which matters:

1. **The current value is excluded from the window.** If `x` were included, a large spike raises both the
   mean and σ, partially cancelling its own z-score. Excluding it makes the score a statement about
   *departure from the recent past*.
2. **`z >= k` only on the upper side.** The project detects *excess* consumption. Low values (idle CPU) are
   never abnormal here.
3. **Population σ (`pstdev`), not sample σ.** The window is the whole recent population of observations, not
   a sample drawn from a larger one; and with W = 300 the difference is negligible numerically.
4. **`sd_floor` prevents division by ~0.** A perfectly stable series (e.g. an idle disk at 4 KiB/s ± 0) would
   otherwise produce `z = inf` for a 20 KiB/s blip. The floor is C-02 (0.5 percentage points for percent
   metrics, 4096 bytes/s for rate metrics), raised to 1 % of the window mean for wide-ranged series. C-02 is a
   fixed guard constant, not a tuning parameter, because choosing it badly fabricates anomalies rather than
   merely shifting sensitivity.
5. **`x >= floor` (P-32) prevents meaningless alerts.** On a laptop idling at 3 % CPU ± 0.4, a jump to 25 %
   has z ≈ 55 but is not an incident. With the floor at 25 % it is also not reported. This single guard does
   more for usability than any tuning of `k`.
6. **Warmup is real.** No z-score episode can fire until 60 evaluated samples exist (≈5 min at the 5 s default,
   1 min at 1 s); `threshold_value` statistics stabilize only after the full 300 (≈25 min at the default, 5 min
   at 1 s — P-25). This is why the calibration run in §9 idles for 30 minutes. Warmup is **not shown in the
   dashboard in v1** (D-022): the fill level lives in the detector, and the API deliberately has no route into
   collector memory, so a `serve`-only process could not report it honestly. `resmon db stats` reports the
   sample count available for each metric, which is what calibration actually needs.
7. **`W` counts samples, not seconds.** At the 5 s default the window is 25 minutes; at 1 s it is 5 minutes. This is a documented consequence of keeping the implementation independent of clock drift and
   gaps. If a different interval is used, `W` should be scaled (`W = 300 × 1000 / interval_ms`) — documented
   in the config file comments, not silently re-derived.

### 6.2 Gaps, `NULL`s, and resets

| Event | Static rule | Z-score rule |
|---|---|---|
| Value `NULL` (metric unavailable this tick) | Skipped; counters unchanged | Skipped; window unchanged |
| Gap (`is_gap = 1`) | Consecutive counters reset; if an episode is open → close with `collector_gap` | Window **cleared** (the baseline is no longer "recent"); back to warmup |
| Counter reset (rate forced to 0) | Treated as a normal 0 value; a single tick cannot clear an episode (needs 5) | Appended as 0; a single 0 barely moves a 300-sample mean |
| Restart | All open episodes closed with `shutdown_unknown` at startup (FR-21) | Windows seeded from the last 300 stored samples; warmup applies if fewer exist |

Clearing the z-score window on a gap is the honest choice: after a 20-minute suspend, the pre-suspend baseline
describes a different workload state, and using it would generate a burst of false episodes on resume.

### 6.3 Why the z-score cannot replace the threshold

Example from the reference machine: an idle desktop at 3 % CPU has σ ≈ 0.6 %. A browser opening three tabs
produces 30 % CPU — z ≈ 45, ten times the trigger. That is "statistically abnormal" and completely harmless.
The P-32 floor (25 %) reduces but does not eliminate such reports, which is exactly why static thresholds carry
the operational meaning and z-score episodes are severity `warning` only. The dashboard surfaces both, and the
report must explain the trade-off rather than present z-scores as more "advanced".

---

## 7. Lifecycle events

| Event | Detector action | Database action | UI effect |
|---|---|---|---|
| Trigger reached | Create in-memory episode; capture params, stats, severity | `INSERT` (started_at_ms = first triggering sample) | Banner appears on next poll; timeline marker |
| Still breaching | Track peak and count in memory; upgrade severity if the new value crosses the critical band | `UPDATE` only when `peak_value` grows or `severity` escalates — no write for a steady episode | Banner value updates |
| Clearing | Decrement | none | Banner shows "(clearing)" — optional, v1 keeps it simple: still shown as active |
| Cleared | Compute duration; finalize | `UPDATE … WHERE ended_at_ms IS NULL` with `end_reason='cleared'` | Banner clears; marker closes |
| Collector gap | Finalize with last good sample | `UPDATE … end_reason='collector_gap'`, `ended_at_ms =` last abnormal sample | Marker ends at the gap |
| Process stop | Finalize before exit | `UPDATE … end_reason='shutdown_unknown'` | Episode appears closed after restart |
| Startup finds open rows | Do not adopt them | `UPDATE … end_reason='shutdown_unknown'`, `ended_at_ms = MAX(samples.ts_ms)` | No phantom active alert |

Write cost: one `INSERT` per episode, rare monotonic `UPDATE`s for peak/severity while it rises, and one final
`UPDATE` on close. A steady abnormal period (e.g. CPU pinned at 99 % for a minute) writes **nothing** after the
first peak row, so the sampling path stays predictable.

---

## 8. Persisted `detail` JSON (v1)

```json
{
  "rule": "zscore",
  "metric": "net_recv",
  "params": {
    "k": 3.0, "window": 300, "min_samples": 60,
    "min_value": 2097152, "trigger_samples": 3, "clear_samples": 5
  },
  "trigger": {
    "value": 4194304.0,
    "mean": 412876.8,
    "stddev": 620000.0,
    "z": 6.1,
    "samples_in_window": 300
  },
  "close": {
    "value": 900000.0,
    "duration_ms": 46000,
    "samples_evaluated": 46,
    "end_reason": "cleared"
  },
  "platform": "Windows-11-10.0.22631-SP0"
}
```

Rules: **every number is in the metric's own unit**, including `params.min_value` (percent for `cpu` and
`memory`, bytes/s for the four rate metrics) — the same rule as `peak_value` and `threshold_value`, so a
consumer never has to guess a unit from a suffix. `params` is a snapshot (post-mortem analysis must not need
`config.toml` from the past); no user identity, no file paths beyond the platform string. The object is
serialized with `json.dumps(..., separators=(",", ":"))` and truncated to 4 KB with `detail.truncated = true`
if exceeded — it is diagnostic metadata, not a log sink.

---

## 9. Calibration procedure (mandatory before the demo)

Defaults are generic; the acceptance machine is specific. Thresholds must be calibrated and the result
recorded in `DECISIONS.md` (closing O-03) — not left as guesses.

| Step | Action | Record |
|---|---|---|
| 1 | Run `resmon run` idle for **30 min** at the default interval (fills the 300-sample z-window; 10 min at 1 s) | Baseline mean/σ per metric (`resmon db stats --window 30m`) |
| 2 | `python scripts/generate_load.py --cpu 100 --seconds 60` | Observed CPU %, one episode, correct start/end |
| 3 | `--memory 1024 --seconds 60` (allocate 1 GiB) | Observed RAM %, duration, episode |
| 4 | `--disk 512 --seconds 30` (write 512 MiB) | Disk write MiB/s vs. bytes written ÷ seconds (NFR-02 accuracy) |
| 5 | `net --mib 50 --seconds 20` (UDP to TEST-NET-1 on Windows, loopback on Linux) | Network MiB/s; loopback is invisible on Windows (L-04) |
| 6 | Compare with Task Manager / `typeperf` | Any discrepancy > 10 % is investigated before calibration is considered done |
| 7 | Adjust P-12…P-17 in `config.toml` so a deliberately heavy demo load fires but normal use does not | Final values + rationale in `DECISIONS.md` (D-014) |

**Check the arithmetic before expecting an alert.** A step's average rate is simply bytes ÷ seconds, and the
default limits are not small: 512 MiB over 30 s ≈ **17 MiB/s**, which is *below* the 20 MiB/s write limit, and
50 MiB over 20 s ≈ **2.5 MiB/s**, below the 5 MiB/s network limit. Allocating 1 GiB on a 16 GiB machine moves
utilization by only ~6 points, so it cannot approach a 90 % limit. A calibration run that does not breach is
still useful — it validates the measured values against an independent reference — but if an episode is wanted,
either generate load faster (`--disk 512 --seconds 15` ≈ 34 MiB/s) or lower the threshold to a rate this machine
can actually reach. Doing that arithmetic *is* the calibration; discovering it during the demo is risk R-02.

`scripts/generate_load.py` is a **test/demo** utility, not part of the application: it burns CPU in worker
threads, allocates and touches memory, writes a temporary file, and sends network bytes (TEST-NET-1 UDP or loopback). It must
stop cleanly on `Ctrl-C` and leave no large files behind.

Expected outcomes to assert (T-ANOM-02/04): exactly **one** episode per injected load (not dozens), opening
within ~3 × interval of load start and closing within ~5 × interval of load end (15 s / 25 s at the default),
with `peak_value` near the observed maximum.

The load generator exists for **calibration and a live demo**, not as proof. Correctness evidence comes from the
deterministic synthetic sequences (T-ANOM-02/04/12) required by D-028 — they can be run anywhere, they cannot be
spoiled by a busy laptop, and they never exhaust the machine's memory or network to produce an alert.

---

## 10. Known limitations (state these in the report)

| Limitation | Consequence | Mitigation / accepted |
|---|---|---|
| Thresholds are machine-specific | Defaults may never fire on a powerful machine, or always fire on a weak one | Calibration §9; thresholds configurable |
| No seasonality or time-of-day awareness | A nightly backup always alerts | Accepted; z-score adapts after the window fills, static rules do not |
| No per-process attribution in v1 | "CPU is abnormal" without "because of process X" | OE-01 in Phase 6; the episode detail is designed to accept an attribution field |
| Z-score window is in samples | Different interval ⇒ different real-time window | Documented; `W` scaled with the interval |
| Sustained-load bias | A machine that has been at 95 % for 10 minutes has a 95 % baseline | Static threshold still fires — the two families are complementary |
| False positives on legitimate bursts | A game or compile spikes CPU/disk | Severity `warning`; hysteresis; the report presents it as tuning, not as failure |
| Not a security or root-cause tool | Detects resource shape, not cause | Out of scope; explicitly stated |
| The sampling interval sets the detection timescale | At the 5 s default an episode needs ≥ 15 s above the limit and ≥ 25 s below the margin to clear, so a 10 s burst is invisible by design | Documented; switch to 1 s sampling when studying short bursts, and never quote a 1 s result as if it came from the default |
| No alert delivery | Nobody is notified when the tab is closed | Out of scope; OE-05 optional |
| `disk_space` not covered | A filling disk is not announced | Displayed as a KPI with a visual threshold; capacity alerting is a documented non-goal |

---

## 11. Traceability

| Requirement | Section | Code | Tests |
|---|---|---|---|
| FR-10 | §4, §5, §6 | `anomaly/rules.py`, `anomaly/detector.py` | T-ANOM-01…T-ANOM-05 |
| FR-11 | §3, §7 | `detector.py`, `storage/repository.py` | T-ANOM-06, T-DB-06 |
| FR-21 | §7 | `storage/db.py` startup repair | T-ANOM-06, T-DB-07 |
| OBJ-4 | all | — | Demo script evidence |
| NFR-13 | §6.1 | injected clock/snapshots | All detector tests |
