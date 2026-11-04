# UI state evidence (headless Edge screenshots, 2026-11-04)

| Case | State | Screenshot | Observed |
|---|---|---|---|
| T-UI-02 | Empty database, serve mode | `ui-02-collecting.png` | Tiles and charts say "no samples recorded yet"; nothing drawn as 0 % (with a running collector the text is "collecting…") |
| T-UI-03 / T-PLAT-02 / AC-08 | `disk_io = unsupported` | `ui-03-disk-unsupported.png` | Disk chart: "Disk I/O unavailable (unsupported)"; tile "read unavailable · write unavailable"; status bar names it; other charts normal |
| T-UI-06 | Window with no rows | `ui-06-13-serve-mode-empty-window.png` | "No data in this range" placeholders, not a zero line |
| T-UI-13 | `resmon serve`, no collector | `ui-06-13-serve-mode-empty-window.png` | Grey dot "collector not running — showing stored history"; no banner; stale value labelled "last sample …" |
