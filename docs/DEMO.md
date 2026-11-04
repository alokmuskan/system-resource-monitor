# Demo script (≈ 5 minutes)

Written so that someone who has never seen the project can run it. Each step says **what to do** and **what
you should see**. If what you see differs, the "If not" column says why.

## Before the audience arrives (2 minutes, once)

```bash
python -m pip install -r requirements.txt     # first time only
python -m resmon db check                     # "ok: quick_check passed ..." (or run 'resmon db init' first)
```

Open two terminals in the project folder (**A** and **B**) and a browser. Close heavy apps so the CPU is calm.

## The demo

| # | Time | Do | You should see | If not |
|---|---|---|---|---|
| 1 | 0:00 | **A:** `python -m resmon run --interval-ms 1000 --processes` | `collector running ...`, `process monitor on ...`, `dashboard: http://127.0.0.1:8000/` | Port busy → add `--port 8001` and use that port |
| 2 | 0:10 | Open **http://127.0.0.1:8000** | Green "● live · just now" top right; four tiles with real values; charts start filling | "collecting…" for 1–2 s is normal (first sample needs one interval) |
| 3 | 0:20 | Point at the parts | **Tiles**: CPU (with process count and context switches/s), memory, disk space, network. **Charts**: dashed grey lines are the anomaly thresholds. **Kernel activity**: context switches, interrupts, system calls per second. **Per-core heatmap**: one row per logical CPU. **Top processes**: heaviest programs right now | — |
| 4 | 0:50 | **B:** `python scripts/generate_load.py cpu --seconds 30` | Within ~3 s: CPU chart jumps to ~100 %; heatmap columns turn dark for every core; red **"ACTIVE: CPU critical"** banner; `python.exe` workers top the process table | Banner needs 3 consecutive samples ≥ 85 % (3 s at 1 s sampling) |
| 5 | 1:30 | Wait for the load to end (30 s) | ~5 s after the load stops, the banner disappears; the CPU chart keeps a red band over the episode; the events table shows one CPU `critical` row with its duration | Clearing needs 5 samples below 80 % |
| 6 | 1:45 | Click the CPU row in **Anomaly events** | Detail: rule, start/end, peak, threshold, and **"Heaviest processes when it started"** listing the load generator's `python.exe` workers | No process list → step 1 was started without `--processes` |
| 7 | 2:05 | **B:** `python scripts/generate_load.py net --seconds 15 --mib 120` | Network chart "Sent" (dashed magenta) rises to ~8 MiB/s, above the 5 MiB/s threshold line; a `NET SENT` event opens | On Windows this sends UDP to 192.0.2.1, a reserved address no host uses; the router drops it |
| 8 | 2:35 | Click **15m**, then **1h** | All charts, the heatmap, events and statistics switch to the longer window; the events from steps 4–7 are still there | — |
| 9 | 2:50 | Click **samples CSV** under *Window statistics* | A CSV downloads (`timestamp, ts_ms, is_gap, metric, value, unit`) | — |
| 10 | 3:00 | **A:** press **Ctrl+C** | Terminal prints `collector stopped: N samples written`; the browser turns red: **"disconnected — retrying"**, charts keep their last data | — |
| 11 | 3:15 | Wait ~10 s, then **A:** run the step-1 command again | Browser reconnects by itself (green again). In the charts the line **breaks** where the collector was down — the gap is shown, not bridged | Gap needs > 3 s downtime at 1 s sampling |
| 12 | 3:45 | Click **☾ / ☀ theme** button, then **⎙ Report** | Theme switches; the print preview shows a clean report of the window (save as PDF for the report) | — |
| 13 | 4:15 | **B:** `python -m resmon db stats` | Row counts, time range, events, and a per-metric baseline (mean / σ / max) | — |
| 14 | 4:35 | Close: **A:** Ctrl+C | Clean shutdown; nothing left running | — |

## Talking points (one sentence each)

- **Where the numbers come from**: rates are the difference of two kernel counter readings divided by the
  monotonic time between them — that is why the first sample after start has no rates and a gap breaks the line.
- **Why an episode and not an alert per sample**: 3 samples to open, 5 to close, with a margin — hysteresis
  stops a CPU hovering at 85 % from flapping.
- **Which program**: the event stores the top processes at the moment it opened (CPU and RSS only — no command
  lines).
- **Kernel activity**: thousands of context switches per second at idle; the heatmap shows Windows preferring
  one hardware thread per physical core under light load.
- **Honest limitations**: Windows does not count loopback traffic (measured), received network bytes cannot be
  verified offline, and the thresholds must be calibrated per machine (`resmon calibrate`).
- **Measured, not claimed**: `docs/evidence/measurements.md` — collector CPU ≈ 0.2 % of one core, API p95 ≈ 84 ms,
  7 days of history ≈ 25 MiB.

## Reset after the demo

```bash
python -m resmon db prune --dry-run   # shows what retention would remove
```

To start from an empty history: stop the app, delete `data/resmon.db*`, run `python -m resmon db init`.
