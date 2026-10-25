"""Tests for resmon configuration loading and validation."""

from __future__ import annotations

import pytest

from resmon.config import ConfigError, load_config

# ---------------------------------------------------------------------------
# Config loading tests
# ---------------------------------------------------------------------------


def test_load_config_default() -> None:
    """Default config loads with 5 s interval."""
    cfg, warnings = load_config()
    assert cfg.collector.interval_ms == 5000
    assert len(warnings) == 0


def test_load_config_interval_1s() -> None:
    """Config with --interval-ms 1000 loads with 1 s interval."""
    cfg, warnings = load_config(cli_overrides={"collector.interval_ms": 1000})
    assert cfg.collector.interval_ms == 1000
    assert len(warnings) == 0


def test_load_config_interval_500() -> None:
    """Config with 500 ms interval (minimum allowed)."""
    cfg, _warnings = load_config(cli_overrides={"collector.interval_ms": 500})
    assert cfg.collector.interval_ms == 500


def test_load_config_interval_10000() -> None:
    """Config with 10000 ms interval (maximum allowed)."""
    cfg, _warnings = load_config(cli_overrides={"collector.interval_ms": 10000})
    assert cfg.collector.interval_ms == 10000


def test_load_config_invalid_interval_too_low() -> None:
    """Interval below 500 ms is rejected."""
    with pytest.raises(ConfigError):
        load_config(cli_overrides={"collector.interval_ms": 25})


def test_load_config_invalid_interval_too_high() -> None:
    """Interval above 10000 ms is rejected."""
    with pytest.raises(ConfigError):
        load_config(cli_overrides={"collector.interval_ms": 15000})


def test_load_config_invalid_port() -> None:
    """Port out of range is rejected."""
    with pytest.raises(ConfigError):
        load_config(cli_overrides={"api.port": 70000})


def test_load_config_valid_port() -> None:
    """Valid port is accepted."""
    cfg, _ = load_config(cli_overrides={"api.port": 9000})
    assert cfg.api.port == 9000


# ---------------------------------------------------------------------------
# Config validation tests
# ---------------------------------------------------------------------------


def test_load_config_validates_gap_factor_rejects_zero() -> None:
    """load_config rejects gap_factor < 1 via ConfigError."""
    with pytest.raises(ConfigError, match="collector.gap_factor must be at least 1"):
        load_config(cli_overrides={"collector.gap_factor": 0})


def test_load_config_validates_gap_factor_positive() -> None:
    """load_config accepts gap_factor = 1."""
    cfg, _ = load_config(cli_overrides={"collector.gap_factor": 1})
    assert cfg.collector.gap_factor == 1


# ---------------------------------------------------------------------------
# Environment variable overrides
# ---------------------------------------------------------------------------


def test_env_override_db_path() -> None:
    """RESMON_DB_PATH environment variable overrides storage path."""
    import os
    old = os.environ.pop("RESMON_DB_PATH", None)
    try:
        os.environ["RESMON_DB_PATH"] = "/tmp/test_resmon.db"
        cfg, _ = load_config()
        assert cfg.storage.path == "/tmp/test_resmon.db"
    finally:
        if old is not None:
            os.environ["RESMON_DB_PATH"] = old


def test_env_override_host() -> None:
    """RESMON_HOST environment variable overrides API host."""
    import os
    old = os.environ.pop("RESMON_HOST", None)
    try:
        os.environ["RESMON_HOST"] = "0.0.0.0"
        cfg, _ = load_config()
        assert cfg.api.host == "0.0.0.0"
    finally:
        if old is not None:
            os.environ["RESMON_HOST"] = old


def test_env_override_port() -> None:
    """RESMON_PORT environment variable overrides API port."""
    import os
    old = os.environ.pop("RESMON_PORT", None)
    try:
        os.environ["RESMON_PORT"] = "8080"
        cfg, _ = load_config()
        assert cfg.api.port == 8080
    finally:
        if old is not None:
            os.environ["RESMON_PORT"] = old


def test_env_override_log_level() -> None:
    """RESMON_LOG_LEVEL environment variable overrides logging level."""
    import os
    old = os.environ.pop("RESMON_LOG_LEVEL", None)
    try:
        os.environ["RESMON_LOG_LEVEL"] = "DEBUG"
        cfg, _ = load_config()
        assert cfg.logging.level == "DEBUG"
    finally:
        if old is not None:
            os.environ["RESMON_LOG_LEVEL"] = old


# ---------------------------------------------------------------------------
# TOML config merging
# ---------------------------------------------------------------------------


def test_toml_config_loading_known_keys(tmp_path) -> None:
    """TOML config file with known keys is loaded and merged correctly."""
    toml_path = tmp_path / "custom.toml"
    toml_path.write_text(
        "[collector]\ninterval_ms = 2000\n"
        "[anomaly]\ntrigger_samples = 5\n"
    )
    cfg, _warnings = load_config(config_path=str(toml_path))
    assert cfg.collector.interval_ms == 2000
    assert cfg.anomaly.trigger_samples == 5
    # No unknown keys in this TOML, so _warnings should be empty
    assert _warnings == []


def test_toml_unknown_key_warning(tmp_path) -> None:
    """Unknown TOML keys produce warnings, not errors."""
    toml_path = tmp_path / "unknown.toml"
    toml_path.write_text(
        "[collector]\ninterval_ms = 5000\n"
        'unknown_key = "should_be_warning"\n'
    )
    cfg, _warnings = load_config(config_path=str(toml_path))
    # Unknown key should be in warnings
    assert any("unknown" in w.lower() for w in _warnings)
    # Config should still load with default values for unknown key
    assert cfg.collector.interval_ms == 5000