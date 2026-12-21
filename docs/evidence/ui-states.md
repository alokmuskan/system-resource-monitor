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
