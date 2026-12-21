# Prometheus and Grafana

resmon can expose its current readings at `GET /metrics` in the Prometheus text format, so Prometheus,
Grafana Agent, VictoriaMetrics, or any compatible scraper can read them without custom code. The endpoint is
**off by default** and adds no dependency. Each scrape opens one read-only SQLite connection and reads the newest
sample plus two row counts.

## 1. Turn it on

`config.toml`:

```toml
[metrics]
enabled = true
```

Set a scrape token as an environment variable (a long random string; it is a secret and is never written to
config, logs, or API responses):

```bash
# Linux / macOS
export RESMON_METRICS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
# Windows PowerShell
$env:RESMON_METRICS_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Restart `python -m resmon run`, then confirm the endpoint:

```bash
curl -H "Authorization: Bearer $RESMON_METRICS_TOKEN" http://127.0.0.1:8000/metrics
```

You should see `# HELP` / `# TYPE` lines and values such as `resmon_cpu_percent 12.5`.

## 2. Who can read `/metrics`

| Situation | Result |
|---|---|
| `[metrics] enabled = false` (default) | `404`, whatever the credentials |
| `Authorization: Bearer <token>` matches `RESMON_METRICS_TOKEN` | `200` (constant-time compare) |
| A bearer token that does not match, or a bearer token when no token is configured | `401` |
| No bearer, auth off (`RESMON_AUTH_PASSWORD` unset), no token configured | `200` (local single-machine use) |
| No bearer, auth off, token configured | `401` |
| No bearer, auth on, owner session cookie | `200` |
| Public demo guest or locked visitor | `401`: guests never get `/metrics`, real or sample |

A `401` carries `WWW-Authenticate: Bearer realm="resmon"` and the usual JSON error envelope. The bearer token
always returns the real host's readings, even when the public sample demo is on.

## 3. Metrics

All metrics are gauges with the current value from the newest stored sample.

| Metric | Unit / meaning |
|---|---|
| `resmon_info{version="…"}` | Always `1`; the label carries the app version |
| `resmon_cpu_percent` | Total CPU, percent |
| `resmon_memory_used_bytes`, `resmon_memory_total_bytes`, `resmon_memory_available_bytes` | Bytes |
| `resmon_swap_used_bytes` | Bytes |
| `resmon_disk_read_bytes_per_second`, `resmon_disk_write_bytes_per_second` | Bytes per second |
| `resmon_disk_space_used_bytes`, `resmon_disk_space_total_bytes` | Bytes on the monitored volume |
| `resmon_network_sent_bytes_per_second`, `resmon_network_received_bytes_per_second` | Bytes per second |
| `resmon_context_switches_per_second`, `resmon_interrupts_per_second`, `resmon_syscalls_per_second` | Per second (kernel counters; omitted where the OS has none) |
| `resmon_process_count` | Running processes |
| `resmon_sample_age_seconds` | Seconds since the newest sample |
| `resmon_collector_running` | `1` when the collector is running and current, else `0` (same rule as `/api/v1/health`) |
| `resmon_storage_writable` | `1` when the database opens and is writable |
| `resmon_anomaly_events_open` | Open anomaly episodes |
| `resmon_samples_stored` | Sample rows in the database |
| `resmon_metric_available{metric="cpu\|memory\|disk_io\|disk_space\|network"}` | `1` when that group was collected in the newest sample |

Rules:

- **No fake zeros.** When a value is missing (unsupported, access denied, error, gap row, or no sample yet), its
  sample line is omitted and `resmon_metric_available` for its group is `0`. A measured `0` is still reported.
  If the database cannot be opened, `resmon_storage_writable` is `0` and the count metrics are omitted.
- **Bounded labels.** The only labels are `version` and the five fixed `metric` group names. Host names, paths,
  interface names, and process names never appear.
- Rates are the collector's own per-interval averages. Use them as gauges; do not wrap them in `rate()`.

## 4. Prometheus scrape configuration

Put the token in a file readable by Prometheus only (for example `/etc/prometheus/resmon.token`), then:

```yaml
scrape_configs:
  - job_name: resmon
    scrape_interval: 15s          # resmon samples every 5 s by default; 15 s is plenty
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/resmon.token
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

For a resmon instance behind HTTPS (for example on Render), add `scheme: https` and use the public host name as
the target. Older Prometheus versions use `bearer_token_file:` instead of the `authorization:` block.

Check the target at Prometheus → **Status → Targets**; it should be `UP`. Try the query `resmon_cpu_percent`.

## 5. Grafana dashboard

[`examples/grafana-resmon.json`](examples/grafana-resmon.json) is a small dashboard that uses only the metric names
above.

1. In Grafana, add your Prometheus server as a data source if it is not there yet.
2. **Dashboards → New → Import**, upload `grafana-resmon.json`.
3. Pick your Prometheus data source for the `DS_PROMETHEUS` input and click **Import**.

Panels: CPU and memory percent, disk and network rates, collector running, sample age, open anomaly episodes,
and metric availability.

## 6. Limitations

- One host per resmon instance; the job and instance labels come from Prometheus, not resmon.
- Values are current readings only. History stays in resmon's own database and `/api/v1/samples`.
- On free Render, scrapes are ordinary inbound requests: they keep an idle service awake. Time the service spent
  asleep shows as missing scrapes in Prometheus, never as zeros.
