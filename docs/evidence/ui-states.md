# UI state evidence (headless Edge screenshots, 2026-11-04)

| Case | State | Screenshot | Observed |
|---|---|---|---|
| T-UI-02 | Empty database, serve mode | `ui-02-collecting.png` | Tiles and charts say "no samples recorded yet"; nothing drawn as 0 % (with a running collector the text is "collecting…") |
| T-UI-03 / T-PLAT-02 / AC-08 | `disk_io = unsupported` | `ui-03-disk-unsupported.png` | Disk chart: "Disk I/O unavailable (unsupported)"; tile "read unavailable · write unavailable"; status bar names it; other charts normal |
| T-UI-06 | Window with no rows | `ui-06-13-serve-mode-empty-window.png` | "No data in this range" placeholders, not a zero line |
| T-UI-13 | `resmon serve`, no collector | `ui-06-13-serve-mode-empty-window.png` | Grey dot "collector not running — showing stored history"; no banner; stale value labelled "last sample …" |

## v2 Phase 2 alert delivery panel (headless Edge, 2026-12-22)

Temporary screenshots were used for review and are not kept in the repository.

| Case | State | Observed |
|---|---|---|
| Open local mode, alerts on | Webhook ready, email missing SMTP password | Panel shows `delivery on · warning+ · cooldown 15 min`; webhook `READY`, email `NOT CONFIGURED` with `missing RESMON_SMTP_PASSWORD`; email test button disabled |
| Open local mode, Send test | Local test webhook returns 204 | Action line `Test message sent to webhook.`; history row `test / sent / attempt 1`; webhook receives JSON with no URL or password |
| Open local mode, mute / clear | Mute 1 hour, then clear | Mute text shows local end time; `Clear mute` appears; clear returns `Not muted` and hides the button |
| Open local mode, Send test failure | Unreachable local test webhook | Action line `Test failed: could not send test message to webhook: webhook timed out.`; history row `failed / webhook timed out · attempt 1`; page text has no secret URL |
| Demo guest | Auth on, `public_demo = "sample"`, alerts on | Panel shows only `owner only` and `Sign in as owner to manage alert delivery and see delivery history for this host.`; content hidden; no request to `/api/v1/alerts` in browser resource entries |
| Mobile and light theme | 390 px viewport, light theme | Page width equals viewport (no page horizontal overflow); alert panel width 358 px; channel and history tables scroll inside `.table-scroll`; buttons stay visible |

## v2 Phase 3 threshold editor panel (headless Edge, 2026-12-22)

Temporary screenshots were used for review and are not kept in the repository. Seed database: 43 samples in the last
hour (CPU 75 % for 3 samples, rest 10 %), one open `static_threshold` CPU event, and one open `zscore` memory event.

| Case | State | Observed |
|---|---|---|
| Open local mode, initial load | No config file, no override | Meta `configured values`; CPU 85, memory 90, disk read/write 20 MiB/s, network sent/received 5 MiB/s, trigger 3, clear 5, margin 5 % / 0.2; every field shows `source: built-in default`; manual-close warning visible; inputs and buttons enabled |
| Open local mode, preview | CPU set to 70, window `1h` | Button label `Preview last 1h`; result meta `last 1h · 43 samples`; CPU row `current 0 / proposed 1`; other rows `0 / 0`; action line says `Previewed the last 1h (43 samples). Nothing was changed.` |
| Open local mode, invalid save | CPU set to 0, click Save | Inline error `must be greater than 0 and at most 100`; `aria-invalid="true"`; action line `Check the highlighted values.`; `GET /api/v1/thresholds` still reports `override: null`; browser logs only the expected 422 network error, no JS exception |
| Open local mode, valid save | CPU set to 70, click Save | Action line `Saved. 1 open static episode closed with reason manual.`; meta `saved override active`; CPU source `source: saved override`; `/api/v1/health` thresholds show CPU 70; `static_threshold` CPU event is closed with `end_reason: "manual"`; z-score memory event stays open; CPU chart limit line changes from 85 to 70 |
| Open local mode, reset | Click Reset | Action line `Reset to configured values.`; meta `configured values`; CPU value 85 and source `source: built-in default`; `override: null`; preview hidden; CPU chart limit line returns to 85 |
| Demo guest | Auth on, `public_demo = "sample"`, real configuration available | Meta `owner only`; note `Sign in as owner to edit thresholds for this host.`; content hidden; browser resource entries contain no `/api/v1/thresholds` or `/api/v1/alerts` request; `/api/v1/health` shows fixed sample thresholds (CPU 85, memory 90, rates 20/5 MiB/s, trigger 3, clear 5, margin 5 % / 0.2) |
| Mobile and light theme | 390 px viewport, light theme, preview table visible | Page width equals viewport (390 px); panel client and scroll width both 356 px (no panel overflow); single-column fields; preview table scrolls inside `.table-scroll` (wrapper 330 px, table 420 px); Preview/Save/Reset buttons fit in one row; no browser errors |
| Responsive regression found and fixed | Preview table visible at 390 px before CSS fix | The preview table's grid item expanded past the panel (`panelScrollWidth` 433 px, layout viewport 450 px). Added `min-width: 0` on form children and `#threshold-preview-wrap` plus `max-width: 100%` on its `.table-scroll`; the re-check above shows 356 px panel width and a 390 px page width |

## v2 Phase 5 storage by volume and network by adapter (headless Edge, 2026-12-22)

Temporary screenshots were used for review and are not kept in the repository. Host: 2 local NTFS volumes
(C: 90.0 %, D: 49.2 %) and 7 adapters.

| Case | State | Observed |
|---|---|---|
| `resmon run`, dark theme, 1280 px | Live snapshots | Panels 09 and 10 side by side; C: bar critical (90.0 %), D: accent (49.2 %); meta `checked 03:09:28 · every 150 s`; adapter meta `7 adapters · every 5 s · live only, not stored`; `vEthernet (WSL (Hyper-V firewall))` wraps inside its cell |
| `resmon run`, light theme | Same | Colours follow the light palette; footnote on VPN/virtual double counting and Windows loopback is visible |
| `resmon run`, 390 px (inside a 390 px iframe, because headless Edge enforces a 496 px minimum window) | Same | Both panels full width; long adapter names wrap; no horizontal overflow; Used/Total/Use columns fit |
| First adapter read | `state = warming_up` | API lists adapters with `null` rates and availability `warming_up`; the next read (5 s) has numbers (`Wi-Fi` 968.7 / 43 939.7 B/s) |
| `resmon serve`, dark theme | `state = not_collecting` | Both panels show `Live breakdowns need the collector on this machine. Start with python -m resmon run.`; no table; no `0` values |
| Demo guest, light theme | Auth on, `public_demo = "sample"` | Volumes `/`, `/data`, `/var/log`, `/mnt/backup` (32.8–89.0 %); adapters `eth0`, `lo`, `wg0`, `wlan0`; `wlan0` reads `measuring…`; no real mount or adapter name in the page |

## v2 Phase 6 capacity forecast panel and HTML report (headless Edge, 2026-12-22)

Temporary screenshots were used for review and are not kept in the repository.

| Case | State | Observed |
|---|---|---|
| `resmon run`, dark theme, 1280 px, fresh database | `insufficient_data` | Panel 11 full width: `90.1 %`, `216.9 GiB of 240.7 GiB`, **Not enough data.** with the sample count and the 12 samples / 1.0 h rule; only `Data used` is listed; no trend and no date |
| Demo guest, light theme, 1280 px | `rising` | `47.1 %` of 256.0 GiB; trend `+1.9 GiB per day`; `Reaches 90 %` Feb 17, 2027 (56.9 days); `Reaches 100 %` Mar 2, 2027 (2.3 months); method note under the panel |
| Demo guest, 390 px (iframe wrapper) | Same | Used percent above the state text; list fits; no horizontal overflow in the panel |
| Download row | All modes | `HTML report` link next to `JSON`; points at `/api/v1/report?from=…&to=…` for the selected window |
| HTML report, 1000 px | Owner, 1 h window | Sections Host, Summary, Charts (4 inline SVG, full width, limit lines dashed red, a limit above the axis is noted in the caption), Anomaly episodes, Capacity forecast, Thresholds, Notes; 10.7 KiB; no `http`, `<script>`, `<link>`, `<img>` or `url(` |
| HTML report printed to PDF (headless Edge) | A4 | `--print-to-pdf` produced an 86 KiB PDF without errors; page breaks were not inspected page by page |
| Demo HTML report | Demo guest | `resmon report (sample demo)`, host `demo-node`; the real host name does not occur in the file |
