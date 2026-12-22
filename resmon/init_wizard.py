"""``resmon init``: guided creation of ``config.toml`` (v2 Phase 8, ROADMAP_V2.md §10).

Every prompt's default and validation comes from the real :class:`~resmon.config.Config` and
:func:`~resmon.config.validate`, so this file never holds a second copy of a default or a limit. No password or
token is asked for: secrets stay in environment variables. The finished file is checked by the real loader before it
atomically replaces the target, so a failure never leaves a partial config behind.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from resmon.config import (
    DEFAULT_CONFIG_FILENAME,
    Config,
    ConfigError,
    _get_path,
    _set_path,
    load_config,
    validate,
)

MIB = 1024 * 1024
EXIT_OK = 0
EXIT_ERROR = 2


class InitAborted(Exception):
    """Input ended or the file could not be written; the message is shown as is."""


@dataclass(frozen=True)
class Question:
    key: str  # dotted config key
    label: str
    kind: str  # "str" | "int" | "float" | "mib" (asked in MiB/s, stored in bytes/s)
    hint: str = ""

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self.key.split("."))


QUESTIONS: tuple[Question, ...] = (
    Question("api.host", "Bind host", "str", "127.0.0.1 = this computer only"),
    Question("api.port", "Port", "int"),
    Question("collector.interval_ms", "Sampling interval (ms)", "int", "500-10000"),
    Question("storage.retention_days.samples", "Keep samples for (days)", "int", "0 = never prune"),
    Question("anomaly.cpu.threshold_pct", "CPU alert threshold (%)", "float"),
    Question("anomaly.memory.threshold_pct", "Memory alert threshold (%)", "float"),
    Question("anomaly.disk.read_threshold_bps", "Disk read threshold (MiB/s)", "mib"),
    Question("anomaly.disk.write_threshold_bps", "Disk write threshold (MiB/s)", "mib"),
    Question("anomaly.network.sent_threshold_bps", "Network sent threshold (MiB/s)", "mib"),
    Question("anomaly.network.recv_threshold_bps", "Network received threshold (MiB/s)", "mib"),
    Question("storage.path", "Database path", "str"),
)


# ------------------------------------------------------------------------------ values


def _shown(question: Question, value: Any) -> str:
    """Default as the user types it (MiB/s for rates)."""
    if question.kind == "mib":
        return f"{value / MIB:g}"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _parse(question: Question, text: str) -> Any:
    """Typed value from the answer; raises ``ValueError`` with a short reason."""
    text = text.strip()
    if question.kind == "str":
        if not text:
            raise ValueError("a value is required")
        return text
    if question.kind == "int":
        try:
            return int(text)
        except ValueError:
            raise ValueError("enter a whole number") from None
    try:
        number = float(text)
    except ValueError:
        raise ValueError("enter a number") from None
    if not math.isfinite(number):
        raise ValueError("enter a finite number")
    if question.kind == "mib":
        bps = number * MIB
        return int(bps) if bps.is_integer() else bps
    return number


def _apply(config: Config, question: Question, value: Any) -> Config:
    """Set one value and run the real validation; raises :class:`ConfigError`."""
    candidate = _set_path(config, question.keys, value)
    validate(candidate)
    return candidate


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a host name other than localhost may resolve anywhere


# ------------------------------------------------------------------------------ TOML


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)  # keeps the float type: 85.0, 20971520.5
    return json.dumps(str(value), ensure_ascii=False)  # JSON escapes are valid TOML basic strings


def render_toml(config: Config, *, generated_at: str) -> str:
    """The chosen values only; everything else keeps its built-in default."""

    def v(key: str) -> str:
        return _toml_value(_get_path(config, tuple(key.split("."))))

    return f"""# resmon configuration, written by `resmon init` on {generated_at}.
# Only the values chosen in the wizard are listed; every other key keeps its default.
# See config.example.toml for all keys. Secrets (passwords, tokens, webhook URLs) never go
# in this file: use the RESMON_* environment variables described in docs/DEPLOYMENT.md.

[collector]
interval_ms = {v("collector.interval_ms")}

[storage]
path = {v("storage.path")}

[storage.retention_days]
samples = {v("storage.retention_days.samples")}

[api]
host = {v("api.host")}
port = {v("api.port")}

[anomaly.cpu]
threshold_pct = {v("anomaly.cpu.threshold_pct")}

[anomaly.memory]
threshold_pct = {v("anomaly.memory.threshold_pct")}

[anomaly.disk]
read_threshold_bps = {v("anomaly.disk.read_threshold_bps")}     # bytes/s
write_threshold_bps = {v("anomaly.disk.write_threshold_bps")}    # bytes/s

[anomaly.network]
sent_threshold_bps = {v("anomaly.network.sent_threshold_bps")}     # bytes/s
recv_threshold_bps = {v("anomaly.network.recv_threshold_bps")}     # bytes/s
"""


def _write_checked(target: Path, text: str, config: Config) -> None:
    """Write a temp file next to ``target``, check it with the real loader, then replace atomically."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        loaded, warnings = load_config(temp, environ={})
        if warnings:
            raise InitAborted(f"generated file has unknown keys: {', '.join(warnings)}")
        for question in QUESTIONS:
            if _get_path(loaded, question.keys) != _get_path(config, question.keys):
                raise InitAborted(f"generated file does not round-trip {question.key}")
        os.replace(temp, target)
    except ConfigError as exc:
        raise InitAborted(f"generated file is not valid: {exc}") from None
    finally:
        if temp.exists():
            temp.unlink()


def _backup_path(target: Path, stamp: str) -> Path:
    candidate = target.with_name(f"{target.name}.bak-{stamp}")
    index = 1
    while candidate.exists():
        candidate = target.with_name(f"{target.name}.bak-{stamp}-{index}")
        index += 1
    return candidate


# ------------------------------------------------------------------------------ probe


def probe_summary(config: Config, *, source: object | None, clock: object | None) -> list[str]:
    """One real reading with the chosen settings; never raises (the config is still written)."""
    from resmon.collector.container import build_source
    from resmon.collector.metrics import SystemClock
    from resmon.collector.runner import SamplingSession

    try:
        session = SamplingSession(
            source if source is not None else build_source(config)[0],
            clock if clock is not None else SystemClock(),
            configured_interval_ms=config.collector.interval_ms,
            gap_factor=config.collector.gap_factor,
            disk_space_path=config.effective_disk_space_path,
        )
        session.start()
        reading = session.tick()
    except Exception as exc:  # noqa: BLE001 - shown to the user; the config is still written
        return [
            f"probe failed: {type(exc).__name__}: {exc}",
            "The config can still be used; run 'python -m resmon probe' later to check.",
        ]

    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.1f} %"

    mem = None
    if reading.mem_total_bytes and reading.mem_available_bytes is not None:
        mem = (1 - reading.mem_available_bytes / reading.mem_total_bytes) * 100
    space = None
    if reading.disk_space_used_bytes is not None and reading.disk_space_total_bytes:
        space = reading.disk_space_used_bytes / reading.disk_space_total_bytes * 100
    lines = [(f"probe: CPU {pct(reading.cpu_percent)}, memory {pct(mem)}, "
              f"disk space {pct(space)} on {config.effective_disk_space_path}")]
    problems = {name: status for name, status in reading.availability.items() if status != "ok"}
    if problems:
        lines.append("probe: not available here: " + ", ".join(
            f"{name} ({status})" for name, status in sorted(problems.items())))
        lines.append("These metrics will show as unavailable; everything else is collected.")
    else:
        lines.append("probe: all metric groups available")
    return lines


# ------------------------------------------------------------------------------ wizard


def _ask_all(ask: Callable[[str], str], say: Callable[[str], None]) -> Config:
    config = Config()
    for question in QUESTIONS:
        default = _get_path(config, question.keys)
        hint = f" ({question.hint})" if question.hint else ""
        while True:
            try:
                answer = ask(f"{question.label}{hint} [{_shown(question, default)}]: ")
            except EOFError:
                raise InitAborted("input ended before all answers were given; nothing was "
                                  "written (use --non-interactive for defaults)") from None
            try:
                value = default if not answer.strip() else _parse(question, answer)
                config = _apply(config, question, value)
            except (ValueError, ConfigError) as exc:
                say(f"  invalid: {exc}")
                continue
            break
        if question.key == "api.host" and not is_loopback(str(_get_path(config, question.keys))):
            say("  warning: a non-loopback host makes the dashboard reachable from other machines."
                " Set RESMON_AUTH_PASSWORD and RESMON_SESSION_SECRET first (docs/DEPLOYMENT.md).")
    return config


def run(
    *,
    target: str | Path | None,
    force: bool,
    interactive: bool,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    err: Callable[[str], None],
    now: Callable[[], datetime],
    source: object | None = None,
    clock: object | None = None,
) -> int:
    path = Path(target) if target else Path(DEFAULT_CONFIG_FILENAME)
    if path.exists() and not force:
        err(f"error: {path} already exists; nothing was changed. Use --force to replace it "
            "(a backup is kept), or --config PATH to write somewhere else.")
        return EXIT_ERROR
    if path.exists() and path.is_dir():
        err(f"error: {path} is a directory")
        return EXIT_ERROR

    try:
        if interactive:
            say(f"Creating {path}. Press Enter to keep the value in [brackets].")
            config = _ask_all(ask, say)
        else:
            config = Config()
            validate(config)

        say(f"Checking collection with one reading (about "
            f"{config.collector.interval_ms / 1000:g} s)...")
        for line in probe_summary(config, source=source, clock=clock):
            say(line)

        moment = now()
        text = render_toml(config, generated_at=moment.strftime("%Y-%m-%d %H:%M:%S"))
        backup = None
        if path.exists():
            backup = _backup_path(path, moment.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(path, backup)
        _write_checked(path, text, config)
    except InitAborted as exc:
        err(f"error: {exc}")
        return EXIT_ERROR
    except OSError as exc:
        err(f"error: could not write {path}: {exc.strerror or exc}")
        return EXIT_ERROR

    if backup is not None:
        say(f"Backed up the previous file to {backup}")
    say(f"Wrote {path}")
    say("")
    say("Next steps:")
    config_flag = "" if path == Path(DEFAULT_CONFIG_FILENAME) else f" --config {path}"
    say(f"  python -m resmon{config_flag} run")
    say(f"      start collecting, then open "
        f"http://{_url_host(config.api.host)}:{config.api.port}/dashboard")
    say(f"  python -m resmon{config_flag} calibrate")
    say("      later: suggest thresholds from a few days of normal use")
    say("  Owner login: set RESMON_AUTH_PASSWORD (and RESMON_SESSION_SECRET) in the environment.")
    say("  Alerts: set [alerts] enabled = true and a channel in the config; put the webhook URL in")
    say("          RESMON_ALERT_WEBHOOK_URL and the SMTP password in RESMON_SMTP_PASSWORD.")
    return EXIT_OK


def _url_host(host: str) -> str:
    if host in ("0.0.0.0", "::"):
        return "127.0.0.1"
    return f"[{host}]" if ":" in host else host
