"""Configuration loading: TOML file, environment and CLI flags (D-007, FR-18).

Precedence is normative (``PROJECT_SPECIFICATION.md`` §6, ``TECH_STACK.md`` §7):

    CLI flag  >  environment variable  >  config.toml  >  built-in default

Every default below equals the value in ``PROJECT_SPECIFICATION.md`` §6; ``tests/test_config.py``
asserts that equality for each parameter, so the two cannot drift apart silently. Guard constants
(C-01…C-03) are deliberately absent here: they are fixed code constants (specification §6.1).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any

MIN_INTERVAL_MS = 500
MAX_INTERVAL_MS = 10000
DEFAULT_CONFIG_FILENAME = "config.toml"

# The only environment overrides that exist, on purpose (TECH_STACK.md §7, DEPLOYMENT.md §3.3).
ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "RESMON_DB_PATH": ("storage", "path"),
    "RESMON_HOST": ("api", "host"),
    "RESMON_PORT": ("api", "port"),
    "RESMON_PUBLIC_DEMO": ("api", "public_demo"),
    "RESMON_LOG_LEVEL": ("logging", "level"),
    "RESMON_CONTAINER_MODE": ("collector", "container_mode"),
    "RESMON_HOSTS_DIR": ("server", "hosts_dir"),
}

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
CONTAINER_MODES = ("auto", "off")
ALERT_SEVERITIES = ("warning", "critical")
ALERT_WEBHOOK_KINDS = ("generic", "slack", "discord")
# Same ceiling as C-01 (10 GiB/s); rate thresholds above it are rejected at startup and in the
# dashboard editor so a value can never sit above the rate guard.
MAX_THRESHOLD_RATE_BPS = 10 * 1024**3


class ConfigError(Exception):
    """Invalid configuration; the CLI prints the message and exits with code 2."""

    exit_code = 2


# --------------------------------------------------------------------------------------
# Parameter sections. Structure mirrors config.example.toml / DEPLOYMENT.md §3.2.
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectorConfig:
    interval_ms: int = 5000  # P-01 default 5 s (D-026); 1000 ms for demonstrations
    gap_factor: int = 3  # P-11
    disk_space_path: str = ""  # P-31: empty = volume containing the database
    container_mode: str = "auto"  # v2 Phase 9: "auto" uses Linux cgroup limits, "off" = host view


@dataclass(frozen=True)
class RetentionConfig:
    samples: int = 7  # P-06
    events: int = 90  # P-07
    runs: int = 90  # P-08


@dataclass(frozen=True)
class StorageConfig:
    path: str = "data/resmon.db"  # P-02
    prune_interval_s: int = 3600  # P-09
    retention_days: RetentionConfig = field(default_factory=RetentionConfig)


@dataclass(frozen=True)
class ApiConfig:
    host: str = "127.0.0.1"  # P-03
    port: int = 8000  # P-03
    ui_refresh_ms: int = 5000  # P-04
    max_points: int = 1200  # P-10
    docs_enabled: bool = True  # /api/docs (Swagger UI) and /openapi.json
    expose_processes: bool = False  # OE-01, off by default (SYSTEM_ARCHITECTURE.md §9)
    public_demo: str = "off"  # v2 Phase 1: "off" or "sample" (needs RESMON_AUTH_PASSWORD)


@dataclass(frozen=True)
class AnomalyCpuConfig:
    threshold_pct: float = 85.0  # P-12


@dataclass(frozen=True)
class AnomalyMemoryConfig:
    threshold_pct: float = 90.0  # P-13


@dataclass(frozen=True)
class AnomalyDiskConfig:
    read_threshold_bps: float = 20 * 1024 * 1024  # P-14, 20 MiB/s
    write_threshold_bps: float = 20 * 1024 * 1024  # P-15


@dataclass(frozen=True)
class AnomalyNetworkConfig:
    sent_threshold_bps: float = 5 * 1024 * 1024  # P-16, 5 MiB/s
    recv_threshold_bps: float = 5 * 1024 * 1024  # P-17


@dataclass(frozen=True)
class ZScoreMinValueConfig:
    cpu: float = 25.0  # P-32, percent
    memory: float = 70.0  # P-32, percent
    disk_read: float = 5 * 1024 * 1024  # P-32, bytes/s
    disk_write: float = 5 * 1024 * 1024  # P-32, bytes/s
    net_sent: float = 2 * 1024 * 1024  # P-32, bytes/s
    net_recv: float = 2 * 1024 * 1024  # P-32, bytes/s


@dataclass(frozen=True)
class ZScoreConfig:
    window: int = 300  # P-22
    k: float = 3.0  # P-23
    min_samples: int = 60  # P-24
    # P-25 warmup is implied by P-22/P-24 and therefore not a key here.
    min_value: ZScoreMinValueConfig = field(default_factory=ZScoreMinValueConfig)


@dataclass(frozen=True)
class AnomalyConfig:
    trigger_samples: int = 3  # P-18
    clear_samples: int = 5  # P-19
    clear_margin_pct: float = 5.0  # P-20
    clear_margin_ratio: float = 0.2  # P-21
    cpu: AnomalyCpuConfig = field(default_factory=AnomalyCpuConfig)
    memory: AnomalyMemoryConfig = field(default_factory=AnomalyMemoryConfig)
    disk: AnomalyDiskConfig = field(default_factory=AnomalyDiskConfig)
    network: AnomalyNetworkConfig = field(default_factory=AnomalyNetworkConfig)
    zscore: ZScoreConfig = field(default_factory=ZScoreConfig)


@dataclass(frozen=True)
class AlertWebhookConfig:
    enabled: bool = False
    kind: str = "generic"  # generic | slack | discord
    timeout_s: float = 5.0


@dataclass(frozen=True)
class AlertEmailConfig:
    enabled: bool = False
    host: str = ""
    port: int = 587
    username: str = ""
    mail_from: str = ""  # TOML key is "from"
    to: list[str] = field(default_factory=list)
    use_tls: bool = True


@dataclass(frozen=True)
class AlertsConfig:
    enabled: bool = False  # outbound delivery is off by default (V2-D06)
    cooldown_minutes: int = 15
    min_severity: str = "warning"  # warning | critical
    notify_on_close: bool = False
    webhook: AlertWebhookConfig = field(default_factory=AlertWebhookConfig)
    email: AlertEmailConfig = field(default_factory=AlertEmailConfig)


@dataclass(frozen=True)
class MetricsConfig:
    # v2 Phase 4: Prometheus /metrics endpoint, off by default. The bearer token is the
    # RESMON_METRICS_TOKEN secret and never lives in config.
    enabled: bool = False


@dataclass(frozen=True)
class ForecastConfig:
    # v2 Phase 6: below either limit the disk forecast state is "insufficient_data".
    min_samples: int = 12
    min_span_hours: float = 1.0


@dataclass(frozen=True)
class ServerConfig:
    """v2 Phase 10: one SQLite database per remote host, plus the host registry, live here."""

    hosts_dir: str = "data/hosts"


@dataclass(frozen=True)
class LoggingConfig:
    path: str = "logs/resmon.log"  # P-30
    level: str = "INFO"


@dataclass(frozen=True)
class Config:
    collector: CollectorConfig = field(default_factory=CollectorConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    anomaly: AnomalyConfig = field(default_factory=AnomalyConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    forecast: ForecastConfig = field(default_factory=ForecastConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)

    @property
    def effective_disk_space_path(self) -> str:
        """P-31: the configured path, else the volume containing the database file.

        The volume root always exists (unlike a not-yet-created data directory), so
        ``psutil.disk_usage`` cannot fail merely because the database has not been written yet.
        """
        if self.collector.disk_space_path:
            return self.collector.disk_space_path
        resolved = Path(self.storage.path).resolve()
        return resolved.anchor or str(resolved.parent) or "/"


# --------------------------------------------------------------------------------------
# Merging and coercion
# --------------------------------------------------------------------------------------


def _coerce(current: Any, value: Any, dotted: str, *, from_text: bool = False) -> Any:
    """Convert an incoming value to the type of the default it replaces, or raise ConfigError."""
    if from_text and isinstance(value, str):
        if isinstance(current, bool):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
            raise ConfigError(f"{dotted} must be true or false, got {value!r}")
        if isinstance(current, int):
            try:
                return int(value)
            except ValueError as exc:
                raise ConfigError(f"{dotted} must be a whole number, got {value!r}") from exc
        if isinstance(current, float):
            try:
                return float(value)
            except ValueError as exc:
                raise ConfigError(f"{dotted} must be a number, got {value!r}") from exc

    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        raise ConfigError(f"{dotted} must be true or false, got {value!r}")
    if isinstance(current, int):
        if isinstance(value, bool):
            raise ConfigError(f"{dotted} must be a whole number, got {value!r}")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        raise ConfigError(f"{dotted} must be a whole number, got {value!r}")
    if isinstance(current, float):
        if isinstance(value, bool):
            raise ConfigError(f"{dotted} must be a number, got {value!r}")
        if isinstance(value, int | float):
            return float(value)
        raise ConfigError(f"{dotted} must be a number, got {value!r}")
    if isinstance(current, str):
        if isinstance(value, str):
            return value
        raise ConfigError(f"{dotted} must be text, got {value!r}")
    if isinstance(current, list):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{dotted} must be a list of text values, got {value!r}")
        return list(value)
    raise ConfigError(f"{dotted}: unsupported parameter type {type(current).__name__}")


def _merge(
    section: Any,
    data: dict[str, Any],
    prefix: str,
    unknown: list[str],
    sources: dict[str, str] | None = None,
) -> Any:
    """Merge one TOML table into its dataclass section, collecting unknown keys as warnings."""
    valid = {f.name: f for f in fields(section)}
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if key not in valid:
            unknown.append(dotted)
            continue
        current = getattr(section, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ConfigError(f"{dotted} must be a [table] in TOML, got {type(value).__name__}")
            kwargs[key] = _merge(current, value, dotted, unknown, sources)
        else:
            kwargs[key] = _coerce(current, value, dotted)
            if sources is not None:
                sources[dotted] = "config"
    return replace(section, **kwargs) if kwargs else section


def _normalize_aliases(data: dict[str, Any]) -> dict[str, Any]:
    """Map TOML keys that are Python keywords (``alerts.email.from``)."""
    alerts = data.get("alerts")
    if not isinstance(alerts, dict):
        return data
    email = alerts.get("email")
    if not isinstance(email, dict) or "from" not in email:
        return data
    email = dict(email)
    email["mail_from"] = email.pop("from")
    return {**data, "alerts": {**alerts, "email": email}}


def _get_path(config: Config, keys: tuple[str, ...]) -> Any:
    value: Any = config
    for key in keys:
        value = getattr(value, key)
    return value


def _set_path(config: Config, keys: tuple[str, ...], value: Any) -> Config:
    if len(keys) == 1:
        return replace(config, **{keys[0]: value})
    parent_keys = keys[:-1]
    parent = _get_path(config, parent_keys)
    return _set_path(config, parent_keys, replace(parent, **{keys[-1]: value}))


# --------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------


def validate(config: Config) -> None:
    """Reject impossible values at startup, before any collection (DEPLOYMENT.md §3.4)."""
    interval = config.collector.interval_ms
    if not MIN_INTERVAL_MS <= interval <= MAX_INTERVAL_MS:
        raise ConfigError(
            f"collector.interval_ms must be between {MIN_INTERVAL_MS} and {MAX_INTERVAL_MS}, got {interval}"
        )
    if config.collector.container_mode not in CONTAINER_MODES:
        raise ConfigError(
            f"collector.container_mode must be one of {', '.join(CONTAINER_MODES)}, "
            f"got {config.collector.container_mode!r}"
        )
    if config.collector.gap_factor < 1:
        raise ConfigError(
            f"collector.gap_factor must be at least 1, got {config.collector.gap_factor}"
        )
    port = config.api.port
    if not 1 <= port <= 65535:
        raise ConfigError(f"api.port must be between 1 and 65535, got {port}")
    if config.api.max_points < 1:
        raise ConfigError(f"api.max_points must be at least 1, got {config.api.max_points}")
    if config.api.ui_refresh_ms < 200:
        raise ConfigError(f"api.ui_refresh_ms must be at least 200, got {config.api.ui_refresh_ms}")
    if config.api.public_demo not in ("off", "sample"):
        raise ConfigError(
            f"api.public_demo must be 'off' or 'sample', got {config.api.public_demo!r}"
        )
    if config.storage.prune_interval_s < 0:
        raise ConfigError(
            f"storage.prune_interval_s must be 0 or more, got {config.storage.prune_interval_s}"
        )
    for name, days in fields_of_retention(config):
        if days < 0:
            raise ConfigError(
                f"storage.retention_days.{name} must be 0 or more (0 disables pruning), got {days}"
            )
    level = config.logging.level.upper()
    if level not in LOG_LEVELS:
        raise ConfigError(f"logging.level must be one of {', '.join(LOG_LEVELS)}, got {config.logging.level!r}")
    anomaly = config.anomaly
    for dotted, value in (
        ("anomaly.cpu.threshold_pct", anomaly.cpu.threshold_pct),
        ("anomaly.memory.threshold_pct", anomaly.memory.threshold_pct),
    ):
        if not 0 < value <= 100:
            raise ConfigError(
                f"{dotted} must be greater than 0 and at most 100, got {value}"
            )
    for dotted, value in (
        ("anomaly.disk.read_threshold_bps", anomaly.disk.read_threshold_bps),
        ("anomaly.disk.write_threshold_bps", anomaly.disk.write_threshold_bps),
        ("anomaly.network.sent_threshold_bps", anomaly.network.sent_threshold_bps),
        ("anomaly.network.recv_threshold_bps", anomaly.network.recv_threshold_bps),
    ):
        if not 0 < value <= MAX_THRESHOLD_RATE_BPS:
            raise ConfigError(
                f"{dotted} must be greater than 0 and at most 10 GiB/s, got {value}"
            )
    if not 1 <= anomaly.trigger_samples <= 100:
        raise ConfigError(
            f"anomaly.trigger_samples must be between 1 and 100, got {anomaly.trigger_samples}"
        )
    if not 1 <= anomaly.clear_samples <= 100:
        raise ConfigError(
            f"anomaly.clear_samples must be between 1 and 100, got {anomaly.clear_samples}"
        )
    if not 0 <= anomaly.clear_margin_pct <= 50:
        raise ConfigError(
            f"anomaly.clear_margin_pct must be between 0 and 50, got {anomaly.clear_margin_pct}"
        )
    if not 0 <= anomaly.clear_margin_ratio <= 0.99:
        raise ConfigError(
            f"anomaly.clear_margin_ratio must be between 0 and 0.99, got "
            f"{anomaly.clear_margin_ratio}"
        )
    lowest_pct = min(anomaly.cpu.threshold_pct, anomaly.memory.threshold_pct)
    if anomaly.clear_margin_pct >= lowest_pct:
        raise ConfigError(
            "anomaly.clear_margin_pct must be less than every percent threshold, "
            f"got {anomaly.clear_margin_pct} (lowest is {lowest_pct})"
        )
    if config.alerts.cooldown_minutes < 0:
        raise ConfigError(
            f"alerts.cooldown_minutes must be 0 or more, got {config.alerts.cooldown_minutes}"
        )
    if config.alerts.min_severity not in ALERT_SEVERITIES:
        raise ConfigError(
            "alerts.min_severity must be 'warning' or 'critical', got "
            f"{config.alerts.min_severity!r}"
        )
    if config.alerts.webhook.kind not in ALERT_WEBHOOK_KINDS:
        raise ConfigError(
            f"alerts.webhook.kind must be one of {', '.join(ALERT_WEBHOOK_KINDS)}, "
            f"got {config.alerts.webhook.kind!r}"
        )
    if config.alerts.webhook.timeout_s <= 0:
        raise ConfigError(
            "alerts.webhook.timeout_s must be greater than 0, "
            f"got {config.alerts.webhook.timeout_s}"
        )
    email = config.alerts.email
    if not 1 <= email.port <= 65535:
        raise ConfigError(f"alerts.email.port must be between 1 and 65535, got {email.port}")
    if any(not address.strip() for address in email.to):
        raise ConfigError("alerts.email.to entries must not be empty")
    if config.forecast.min_samples < 2:
        raise ConfigError(
            f"forecast.min_samples must be at least 2, got {config.forecast.min_samples}"
        )
    if not config.forecast.min_span_hours > 0:
        raise ConfigError(
            f"forecast.min_span_hours must be greater than 0, got {config.forecast.min_span_hours}"
        )
    if not config.server.hosts_dir.strip():
        raise ConfigError("server.hosts_dir must not be empty")


def fields_of_retention(config: Config) -> list[tuple[str, int]]:
    retention = config.storage.retention_days
    return [(f.name, getattr(retention, f.name)) for f in fields(retention)]


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc}") from exc


def load_config_with_sources(
    config_path: str | Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> tuple[Config, list[str], dict[str, str]]:
    """Build the effective configuration and report where each leaf value came from.

    Source labels are ``environment``, ``config``, ``cli`` or ``default``. The thresholds
    editor uses this map to report whether a base value came from the environment, the TOML
    file, or the built-in defaults (v2 Phase 3).
    """
    warnings: list[str] = []
    sources: dict[str, str] = {}
    config = Config()

    path = Path(config_path) if config_path is not None else Path(DEFAULT_CONFIG_FILENAME)
    if path.exists():
        data = _read_toml(path)
        if data:
            config = _merge(config, _normalize_aliases(data), "", warnings, sources)

    env = os.environ if environ is None else environ
    for name, keys in ENV_OVERRIDES.items():
        if name in env:
            current = _get_path(config, keys)
            config = _set_path(
                config, keys, _coerce(current, env[name], name, from_text=True)
            )
            sources[".".join(keys)] = "environment"

    for dotted, value in (cli_overrides or {}).items():
        if value is None:
            continue
        if dotted == "alerts.email.from":
            dotted = "alerts.email.mail_from"
        keys = tuple(dotted.split("."))
        current = _get_path(config, keys)
        config = _set_path(config, keys, _coerce(current, value, dotted))
        sources[dotted] = "cli"

    validate(config)
    return config, warnings, sources


def load_config(
    config_path: str | Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> tuple[Config, list[str]]:
    """Build the effective configuration.

    Returns ``(config, warnings)``; unknown keys are warnings, not errors (DEPLOYMENT.md §3.4:
    a typo in an optional key must not block a demo, but must not pass silently either).
    """
    config, warnings, _sources = load_config_with_sources(
        config_path, cli_overrides, environ=environ
    )
    return config, warnings
