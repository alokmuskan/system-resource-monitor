"""Editable dashboard thresholds and their precedence rules (v2 Phase 3).

The owner can change the ten static/hysteresis settings from the dashboard. A saved override
lives in ``app_settings`` under key ``thresholds`` and wins over environment, ``config.toml``,
and built-in defaults. Z-score parameters stay in the configuration file for this phase.

This module is pure: validation, value conversion, source labels, and the thread-safe
:class:`ThresholdManager` that the collector checks before each detection step.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import replace
from typing import Any

from resmon.config import MAX_THRESHOLD_RATE_BPS, AnomalyConfig, Config

log = logging.getLogger("resmon.thresholds")

THRESHOLDS_KEY = "thresholds"
MIB = 1024 * 1024
GIB = 1024 * MIB
MAX_RATE_BPS = MAX_THRESHOLD_RATE_BPS  # C-01: 10 GiB/s

THRESHOLD_KEYS: tuple[str, ...] = (
    "cpu_percent",
    "memory_percent",
    "disk_read_bps",
    "disk_write_bps",
    "net_sent_bps",
    "net_recv_bps",
    "trigger_samples",
    "clear_samples",
    "clear_margin_pct",
    "clear_margin_ratio",
)
PERCENT_KEYS = frozenset({"cpu_percent", "memory_percent"})
RATE_KEYS = frozenset({"disk_read_bps", "disk_write_bps", "net_sent_bps", "net_recv_bps"})
INT_KEYS = frozenset({"trigger_samples", "clear_samples"})

CONFIG_PATHS: dict[str, str] = {
    "cpu_percent": "anomaly.cpu.threshold_pct",
    "memory_percent": "anomaly.memory.threshold_pct",
    "disk_read_bps": "anomaly.disk.read_threshold_bps",
    "disk_write_bps": "anomaly.disk.write_threshold_bps",
    "net_sent_bps": "anomaly.network.sent_threshold_bps",
    "net_recv_bps": "anomaly.network.recv_threshold_bps",
    "trigger_samples": "anomaly.trigger_samples",
    "clear_samples": "anomaly.clear_samples",
    "clear_margin_pct": "anomaly.clear_margin_pct",
    "clear_margin_ratio": "anomaly.clear_margin_ratio",
}

THRESHOLD_WINDOWS_MS: dict[str, int] = {
    "1h": 3_600_000,
    "6h": 6 * 3_600_000,
    "24h": 24 * 3_600_000,
    "7d": 7 * 24 * 3_600_000,
}
DEFAULT_PREVIEW_WINDOW = "24h"


def values_from_anomaly(anomaly: AnomalyConfig) -> dict[str, float | int]:
    """The ten editable values of an :class:`AnomalyConfig`."""
    return {
        "cpu_percent": anomaly.cpu.threshold_pct,
        "memory_percent": anomaly.memory.threshold_pct,
        "disk_read_bps": anomaly.disk.read_threshold_bps,
        "disk_write_bps": anomaly.disk.write_threshold_bps,
        "net_sent_bps": anomaly.network.sent_threshold_bps,
        "net_recv_bps": anomaly.network.recv_threshold_bps,
        "trigger_samples": anomaly.trigger_samples,
        "clear_samples": anomaly.clear_samples,
        "clear_margin_pct": anomaly.clear_margin_pct,
        "clear_margin_ratio": anomaly.clear_margin_ratio,
    }


def apply_values(anomaly: AnomalyConfig, values: dict[str, Any]) -> AnomalyConfig:
    """Return a copy of ``anomaly`` with all ten editable values replaced."""
    return replace(
        anomaly,
        trigger_samples=int(values["trigger_samples"]),
        clear_samples=int(values["clear_samples"]),
        clear_margin_pct=float(values["clear_margin_pct"]),
        clear_margin_ratio=float(values["clear_margin_ratio"]),
        cpu=replace(anomaly.cpu, threshold_pct=float(values["cpu_percent"])),
        memory=replace(anomaly.memory, threshold_pct=float(values["memory_percent"])),
        disk=replace(
            anomaly.disk,
            read_threshold_bps=float(values["disk_read_bps"]),
            write_threshold_bps=float(values["disk_write_bps"]),
        ),
        network=replace(
            anomaly.network,
            sent_threshold_bps=float(values["net_sent_bps"]),
            recv_threshold_bps=float(values["net_recv_bps"]),
        ),
    )


def _number(raw: Any) -> tuple[float | None, str | None]:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None, "must be a number"
    value = float(raw)
    if not math.isfinite(value):
        return None, "must be a finite number"
    return value, None


def _validate_field(key: str, raw: Any) -> tuple[float | int | None, str | None]:
    value, error = _number(raw)
    if error is not None or value is None:
        return None, error
    if key in PERCENT_KEYS:
        if not 0 < value <= 100:
            return None, "must be greater than 0 and at most 100"
        return value, None
    if key in RATE_KEYS:
        if not 0 < value <= MAX_RATE_BPS:
            return None, "must be greater than 0 and at most 10 GiB/s"
        return value, None
    if key in INT_KEYS:
        if not value.is_integer():
            return None, "must be a whole number"
        whole = int(value)
        if not 1 <= whole <= 100:
            return None, "must be between 1 and 100"
        return whole, None
    if key == "clear_margin_pct":
        if not 0 <= value <= 50:
            return None, "must be between 0 and 50"
        return value, None
    if key == "clear_margin_ratio":
        if not 0 <= value <= 0.99:
            return None, "must be between 0 and 0.99"
        return value, None
    return None, f"unknown threshold {key!r}"


def validate_proposed(
    raw: Any, *, base_values: dict[str, float | int]
) -> tuple[dict[str, float | int], dict[str, str]]:
    """Merge proposed values over ``base_values`` and validate every field.

    Returns ``(merged, fields)``; ``fields`` maps the threshold key to a short plain-English
    message. Any field error means the whole proposal is rejected.
    """
    if not isinstance(raw, dict):
        return dict(base_values), {"values": "must be an object"}
    merged: dict[str, Any] = dict(base_values)
    fields: dict[str, str] = {}
    for key, value in raw.items():
        if key not in THRESHOLD_KEYS:
            fields[str(key)] = f"unknown threshold {str(key)!r}"
            continue
        checked, error = _validate_field(key, value)
        if error is not None:
            fields[key] = error
        else:
            merged[key] = checked
    if "clear_margin_pct" in merged and "cpu_percent" in merged and "memory_percent" in merged:
        low = min(float(merged["cpu_percent"]), float(merged["memory_percent"]))
        if float(merged["clear_margin_pct"]) >= low:
            fields.setdefault(
                "clear_margin_pct",
                f"must be less than every percent threshold (lowest is {low:g})",
            )
    return {key: merged[key] for key in THRESHOLD_KEYS}, fields


def bounds_payload() -> dict[str, dict[str, Any]]:
    """Validation bounds and units for the API and the dashboard form."""
    bounds: dict[str, dict[str, Any]] = {}
    for key in THRESHOLD_KEYS:
        if key in PERCENT_KEYS:
            bounds[key] = {"min": 0, "max": 100, "min_exclusive": True, "unit": "%",
                           "type": "number"}
        elif key in RATE_KEYS:
            bounds[key] = {"min": 0, "max": MAX_RATE_BPS, "min_exclusive": True,
                           "unit": "bytes/s", "type": "number"}
        elif key in INT_KEYS:
            bounds[key] = {"min": 1, "max": 100, "min_exclusive": False,
                           "unit": "samples", "type": "integer"}
        elif key == "clear_margin_pct":
            bounds[key] = {"min": 0, "max": 50, "min_exclusive": False, "unit": "%",
                           "type": "number",
                           "must_be_less_than": ["cpu_percent", "memory_percent"]}
        else:
            bounds[key] = {"min": 0, "max": 0.99, "min_exclusive": False, "unit": "ratio",
                           "type": "number"}
    return bounds


def threshold_sources(
    anomaly: AnomalyConfig, config_sources: dict[str, str] | None = None
) -> dict[str, str]:
    """Base source label per editable value: environment, config, cli or default.

    ``config_sources`` comes from :func:`resmon.config.load_config_with_sources`. When it is
    absent (for example a test builds ``Config()`` directly), a non-default value is labelled
    ``config`` and an unchanged value is labelled ``default``.
    """
    defaults = values_from_anomaly(AnomalyConfig())
    values = values_from_anomaly(anomaly)
    out: dict[str, str] = {}
    for key, path in CONFIG_PATHS.items():
        source = (config_sources or {}).get(path)
        if source in ("environment", "config"):
            out[key] = source
        elif values[key] != defaults[key]:
            out[key] = "config"
        else:
            out[key] = "default"
    return out


def resolve_override(raw: Any, base_anomaly: AnomalyConfig) -> dict[str, float | int] | None:
    """Validate a stored override mapping against ``base_anomaly``; ignore bad rows safely."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        log.warning("ignoring saved thresholds: value is not a JSON object")
        return None
    base_values = values_from_anomaly(base_anomaly)
    merged, fields = validate_proposed(raw, base_values=base_values)
    if fields:
        log.warning("ignoring invalid saved thresholds: %s", sorted(fields))
        return None
    override = {key: merged[key] for key in THRESHOLD_KEYS if key in raw}
    return override or None


def effective_values(
    base_values: dict[str, float | int], override: dict[str, float | int] | None
) -> dict[str, float | int]:
    values = dict(base_values)
    if override:
        for key in THRESHOLD_KEYS:
            if key in override:
                values[key] = override[key]
    return values


def resolve_anomaly_config(
    base_anomaly: AnomalyConfig, override: dict[str, float | int] | None
) -> AnomalyConfig:
    """The live anomaly configuration after applying a saved override."""
    values = effective_values(values_from_anomaly(base_anomaly), override)
    return apply_values(base_anomaly, values)


def settings_payload(
    base_anomaly: AnomalyConfig,
    base_sources: dict[str, str],
    override: dict[str, float | int] | None,
) -> dict[str, Any]:
    """Response shape of ``GET /api/v1/thresholds``."""
    base_values = values_from_anomaly(base_anomaly)
    values = effective_values(base_values, override)
    sources = {
        key: ("ui" if override and key in override else base_sources.get(key, "default"))
        for key in THRESHOLD_KEYS
    }
    return {
        "effective": values,
        "base": base_values,
        "override": override,
        "sources": sources,
        "bounds": bounds_payload(),
    }


class ThresholdManager:
    """Thread-safe holder of the effective thresholds shared by API and collector.

    The API saves a validated override and calls :meth:`set_override`. The version changes
    only when effective values change. The collector compares that version before each
    detection step and applies the new rules atomically in its own thread.
    """

    def __init__(self, config: Config, *, sources: dict[str, str] | None = None) -> None:
        self.config = config
        self.base_anomaly = config.anomaly
        self.base_sources = threshold_sources(config.anomaly, sources)
        self._lock = threading.Lock()
        self._override: dict[str, float | int] | None = None
        self._version = 0

    def set_override(self, override: dict[str, float | int] | None) -> int:
        new = dict(override) if override else None
        with self._lock:
            old_values = effective_values(values_from_anomaly(self.base_anomaly), self._override)
            new_values = effective_values(values_from_anomaly(self.base_anomaly), new)
            self._override = new
            if new_values != old_values:
                self._version += 1
            return self._version

    def sync_override(self, override: dict[str, float | int] | None) -> int:
        """Load a persisted override at collector startup; returns the current version."""
        return self.set_override(override)

    def version(self) -> int:
        with self._lock:
            return self._version

    def effective_values(self) -> dict[str, float | int]:
        with self._lock:
            return effective_values(values_from_anomaly(self.base_anomaly), self._override)

    def effective_anomaly(self) -> AnomalyConfig:
        with self._lock:
            return resolve_anomaly_config(self.base_anomaly, self._override)

    def snapshot(self) -> tuple[int, AnomalyConfig]:
        with self._lock:
            return self._version, resolve_anomaly_config(self.base_anomaly, self._override)
