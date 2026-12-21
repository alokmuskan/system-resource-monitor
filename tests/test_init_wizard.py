"""Phase 8: ``resmon init`` (injected input/output, fake probe and clock; no real sleep)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import BASE_WALL_MS, FakeClock, ScriptedSource

from resmon import cli, init_wizard
from resmon.config import Config, ConfigError, _get_path, load_config

MIB = 1024 * 1024


def answers(*values: str) -> Any:
    """``input()`` stand-in: returns each answer in turn, then EOF like a closed stdin."""
    queue: Iterator[str] = iter(values)
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        try:
            return next(queue)
        except StopIteration:
            raise EOFError from None

    ask.prompts = prompts  # type: ignore[attr-defined]
    return ask


def run_init(target: Path, *args: str, ask: Any = None, source: Any = None,
             global_config: bool = False) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    err: list[str] = []
    argv = (["--config", str(target), "init", *args] if global_config
            else ["init", "--config", str(target), *args])

    def no_input(prompt: str) -> str:
        raise AssertionError(f"unexpected prompt: {prompt}")

    rc = cli.main(argv, clock=FakeClock(), source=source or ScriptedSource(cpu=[12.5]),
                  stdout=out.append, stderr=err.append, ask=ask or no_input)
    return rc, out, err


def leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def test_non_interactive_writes_defaults_that_load_cleanly(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    rc, out, err = run_init(target, "--non-interactive")
    assert rc == 0 and err == []
    loaded, warnings = load_config(target, environ={})
    assert warnings == []
    defaults = Config()
    for question in init_wizard.QUESTIONS:
        value = _get_path(loaded, question.keys)
        assert value == _get_path(defaults, question.keys), question.key
        assert type(value) is type(_get_path(defaults, question.keys)), question.key
    text = "\n".join(out)
    assert "probe: CPU 12.5 %" in text and "all metric groups available" in text
    assert f"python -m resmon --config {target} run" in text
    assert "calibrate" in text and "RESMON_AUTH_PASSWORD" in text
    assert "RESMON_ALERT_WEBHOOK_URL" in text and "RESMON_SMTP_PASSWORD" in text
    assert leftovers(tmp_path) == []


def test_global_config_flag_is_the_target(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.toml"
    rc, _out, _err = run_init(target, "--non-interactive", global_config=True)
    assert rc == 0 and target.is_file()


def test_interactive_reasks_invalid_answers_and_saves_choices(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    db_path = 'C:\\data\\my "resmon".db'
    ask = answers(
        "0.0.0.0",                   # host: accepted with a warning
        "70000", "abc", "9000",      # port
        "100", "1000",               # interval
        "-1", "14",                  # retention
        "150", "nan", "80",          # cpu
        "",                          # memory: default
        "50",                        # disk read MiB/s
        "x", "",                     # disk write: invalid, then default
        "0", "10.5",                 # net sent
        "",                          # net recv: default
        db_path,                     # database path with backslashes and quotes
    )
    rc, out, err = run_init(target, ask=ask)
    assert rc == 0, err
    text = "\n".join(out)
    assert text.count("  invalid: ") == 8
    assert "api.port must be between 1 and 65535" in text
    assert "collector.interval_ms must be between 500 and 10000" in text
    assert "enter a finite number" in text
    assert "warning: a non-loopback host" in text and "RESMON_AUTH_PASSWORD" in text
    assert "http://127.0.0.1:9000/dashboard" in text
    assert ask.prompts[0] == "Bind host (127.0.0.1 = this computer only) [127.0.0.1]: "
    assert any(p.startswith("Disk read threshold (MiB/s) [20]") for p in ask.prompts)
    assert not any("password" in p.lower() or "token" in p.lower() for p in ask.prompts)

    loaded, warnings = load_config(target, environ={})
    assert warnings == []
    assert (loaded.api.host, loaded.api.port) == ("0.0.0.0", 9000)
    assert loaded.collector.interval_ms == 1000
    assert loaded.storage.retention_days.samples == 14
    assert loaded.anomaly.cpu.threshold_pct == 80.0
    assert loaded.anomaly.memory.threshold_pct == Config().anomaly.memory.threshold_pct
    assert loaded.anomaly.disk.read_threshold_bps == 50 * MIB
    assert loaded.anomaly.disk.write_threshold_bps == Config().anomaly.disk.write_threshold_bps
    assert loaded.anomaly.network.sent_threshold_bps == 10.5 * MIB
    assert loaded.storage.path == db_path


def test_input_ending_early_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    rc, _out, err = run_init(target, ask=answers("127.0.0.1", "8000"))
    assert rc == 2 and "input ended" in err[0] and "--non-interactive" in err[0]
    assert not target.exists() and list(tmp_path.iterdir()) == []


def test_existing_file_is_refused_then_replaced_with_backup(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("[api]\nport = 8123\n", encoding="utf-8")
    rc, _out, err = run_init(target, "--non-interactive")
    assert rc == 2 and "already exists" in err[0] and "--force" in err[0]
    assert target.read_text(encoding="utf-8") == "[api]\nport = 8123\n"

    rc, out, _err = run_init(target, "--non-interactive", "--force")
    # The fake clock moves one interval forward during the probe tick, so the stamp is read back.
    line = next(item for item in out if item.startswith("Backed up the previous file to "))
    backup = Path(line.removeprefix("Backed up the previous file to "))
    stamp = backup.name.removeprefix("config.toml.bak-")
    earliest = datetime.fromtimestamp(BASE_WALL_MS / 1000).strftime("%Y%m%d-%H%M%S")
    assert backup.parent == tmp_path and len(stamp) == 15 and stamp >= earliest
    assert rc == 0 and backup.read_text(encoding="utf-8") == "[api]\nport = 8123\n"
    assert load_config(target, environ={})[0].api.port == 8000

    rc, _out, _err = run_init(target, "--non-interactive", "--force")  # same second
    assert rc == 0 and (tmp_path / f"config.toml.bak-{stamp}-1").is_file()
    assert leftovers(tmp_path) == []


def test_failed_check_leaves_no_partial_file(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(path: Any, environ: Any = None) -> Any:
        raise ConfigError("simulated loader failure")

    monkeypatch.setattr(init_wizard, "load_config", broken)
    target = tmp_path / "config.toml"
    rc, _out, err = run_init(target, "--non-interactive")
    assert rc == 2 and "not valid: simulated loader failure" in err[0]
    assert not target.exists() and leftovers(tmp_path) == []


def test_unwritable_target_fails_cleanly(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    rc, _out, err = run_init(blocker / "config.toml", "--non-interactive")
    assert rc == 2 and err[0].startswith("error: could not write")
    directory = tmp_path / "adir"
    directory.mkdir()
    rc, _out, err = run_init(directory, "--non-interactive", "--force")
    assert rc == 2 and "is a directory" in err[0]


class DeniedDiskSource(ScriptedSource):
    def disk_usage(self, path: str) -> tuple[int, int]:
        raise PermissionError("denied")


class BrokenSource(ScriptedSource):
    def prime_cpu(self) -> float:
        raise RuntimeError("no CPU counters")


def test_probe_problems_are_shown_and_config_is_still_written(tmp_path: Path) -> None:
    target = tmp_path / "a.toml"
    rc, out, _err = run_init(target, "--non-interactive", source=DeniedDiskSource())
    text = "\n".join(out)
    assert rc == 0 and target.is_file()
    assert "disk space n/a" in text and "not available here: disk_space (" in text

    target = tmp_path / "b.toml"
    rc, out, _err = run_init(target, "--non-interactive", source=BrokenSource())
    text = "\n".join(out)
    assert rc == 0 and target.is_file()
    assert "probe failed: RuntimeError: no CPU counters" in text and "resmon probe" in text


@pytest.mark.parametrize(("host", "loopback"), [
    ("127.0.0.1", True), ("127.5.5.5", True), ("::1", True), ("localhost", True),
    ("LOCALHOST", True), ("0.0.0.0", False), ("192.168.1.10", False), ("myhost", False),
])
def test_is_loopback(host: str, loopback: bool) -> None:
    assert init_wizard.is_loopback(host) is loopback


def test_defaults_come_from_config_not_copies() -> None:
    config = Config()
    for question in init_wizard.QUESTIONS:
        _get_path(config, question.keys)  # every key exists in the real Config
    assert init_wizard._shown(init_wizard.QUESTIONS[6], config.anomaly.disk.read_threshold_bps) \
        == f"{config.anomaly.disk.read_threshold_bps / MIB:g}"
