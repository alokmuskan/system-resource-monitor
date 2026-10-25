"""Rule parameters and the fixed guard constant C-02 (ANOMALY_DETECTION.md §6.1).

C-02 is the z-score sigma floor: without it a near-constant series has sigma ~ 0 and a trivial
blip produces ``z = inf``. The floor is a **fixed guard constant** from
``PROJECT_SPECIFICATION.md`` §6.1, deliberately not a configuration key — choosing it badly
fabricates anomalies instead of merely shifting sensitivity.

The rolling z-score, the static thresholds and the episode state machine are Phase 3
deliverables. ``SIGMA_FLOOR`` is defined here now only because the specification fixes both
its name and its home.

Implementation note for Phase 3: the effective floor is
``max(SIGMA_FLOOR[metric], 0.01 * abs(mean))`` — the 1 %-of-mean term stops the guard from
hiding real variance on wide-range metrics.
"""

# Values are in the metric's own unit (ANOMALY_DETECTION.md §2): percentage points for the two
# percent metrics, bytes/s for the four throughput metrics.
SIGMA_FLOOR: dict[str, float] = {
    "cpu": 0.5,
    "memory": 0.5,
    "disk_read": 4096.0,
    "disk_write": 4096.0,
    "net_sent": 4096.0,
    "net_recv": 4096.0,
}
