"""Phase 7: ``resmon watch`` terminal view (injected clock and sleeper; no real sleep)."""

from __future__ import annotations

import io
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from conftest import make_config
from test_forecast_report import GIB, NOW, reading, seed

from resmon import cli, watch
from resmon.storage import repository
from resmon.storage.db import connect, connect_readonly

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def wall_ms(self) -> int:
        return self.now


class Sleeper:
    def __init__(self, interrupt_on: int | None = None) -> None:
        self.calls: list[float] = []
        self.interrupt_on = interrupt_on

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.interrupt_on is not None and len(self.calls) >= self.interrupt_on:
            raise KeyboardInterrupt


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def seeded_db(tmp_path: Any, *, cpu: float = 20.0, gap: bool = False,
              events: tuple[str, ...] = ("critical", "warning")) -> str:
    path = str(tmp_path / "watch.db")
    rows = [reading(NOW - 10_000, used=40 * GIB), reading(NOW, used=40 * GIB, cpu=cpu, gap=gap)]
    seed(path, rows)
    con = connect(path)
    try:
        # One open episode per (rule, metric) is a schema rule, so each uses its own metric.
        for index, (severity, metric) in enumerate(zip(events, ("cpu", "memory"), strict=False)):
            repository.insert_event(con, rule="static_threshold", metric=metric,
                                    severity=severity, started_at_ms=NOW - 60_000 + index,
                                    peak_value=95.0, threshold_value=85.0, sample_count=3,
                                    detail={"rule": "static_threshold"})
    finally:
        con.close()
    return path


def run_cli(tmp_path: Any, db: str, *args: str, now: int = NOW + 2000,
            sleeper: Sleeper | None = None) -> tuple[int, list[str], Sleeper]:
    config = tmp_path / "watch.toml"
    config.write_text(f'[logging]\npath = "{(tmp_path / "w.log").as_posix()}"\n', encoding="utf-8")
    errors: list[str] = []
    sleeper = sleeper or Sleeper()
    rc = cli.main(["--config", str(config), "--db", db, "watch", *args], clock=Clock(now),
                  stderr=errors.append, sleep=sleeper)
    return rc, errors, sleeper


def test_once_shows_units_counts_and_no_escape_codes(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, errors, sleeper = run_cli(tmp_path, seeded_db(tmp_path), "--once")
    out = capsys.readouterr().out
    assert rc == 0 and errors == [] and sleeper.calls == []
    assert "\x1b" not in out and out.isascii()
    assert out.count("resmon watch  ") == 1 and "Ctrl+C" not in out
    assert re.search(r"CPU\s+20\.0 %", out)
    assert re.search(r"Memory\s+25\.0 %  \(4\.0 GiB of 16\.0 GiB used\)", out)
    assert re.search(r"Disk I/O\s+read 1\.0 KiB/s\s+write 2\.0 KiB/s", out)
    assert re.search(r"Disk space\s+40\.0 %  \(40\.0 GiB of 100\.0 GiB\)", out)
    assert re.search(r"Network\s+sent 512 B/s\s+recv 4\.0 KiB/s", out)
    assert re.search(r"Anomalies\s+2 open \(1 critical, 1 warning\)", out)
    assert "age 2.0 s" in out and "STALE" not in out


def test_stale_warning_after_three_intervals(tmp_path: Any,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    db = seeded_db(tmp_path, events=())
    run_cli(tmp_path, db, "--once", now=NOW + 15_000)  # exactly 3 x 5 s: not stale yet
    assert "STALE" not in capsys.readouterr().out
    run_cli(tmp_path, db, "--once", now=NOW + 312_000)
    out = capsys.readouterr().out
    assert "STALE: no new sample for 5 min 12 s" in out and "none open" in out


def test_gap_row_reads_na(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(tmp_path / "gap.db")
    gap = reading(NOW, used=None, gap=True, cpu=None)
    seed(path, [gap])
    con = connect(path)
    con.execute("UPDATE samples SET disk_read_bps = NULL, disk_write_bps = NULL, "
                "net_sent_bps = NULL, net_recv_bps = NULL")
    con.commit()
    con.close()
    run_cli(tmp_path, path, "--once")
    out = capsys.readouterr().out
    assert "gap row" in out and re.search(r"CPU\s+n/a", out)
    assert re.search(r"read n/a\s+write n/a", out) and "Disk space" not in out


def test_count_frames_and_refresh_floor(tmp_path: Any,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    db = seeded_db(tmp_path)
    rc, errors, sleeper = run_cli(tmp_path, db, "--count", "3")
    out = capsys.readouterr().out
    assert rc == 0 and out.count("resmon watch  ") == 3 and sleeper.calls == [2.0, 2.0]
    assert "\n\nresmon watch  " in out  # frames separated by a blank line when not a TTY
    rc, errors, sleeper = run_cli(tmp_path, db, "--count", "2", "--refresh-ms", "100")
    assert rc == 0 and sleeper.calls == [0.5] and "500 ms minimum" in errors[0]


def test_ctrl_c_stops_cleanly(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    rc, errors, sleeper = run_cli(tmp_path, seeded_db(tmp_path), sleeper=Sleeper(interrupt_on=2))
    out = capsys.readouterr().out
    assert rc == 0 and errors == [] and len(sleeper.calls) == 2
    assert out.count("resmon watch  ") == 2 and "Ctrl+C to stop" in out


@pytest.mark.parametrize("args", [["--once", "--count", "2"], ["--count", "0"],
                                  ["--count", "x"]])
def test_invalid_frame_arguments(tmp_path: Any, args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        run_cli(tmp_path, str(tmp_path / "x.db"), *args)
    assert exc.value.code == 2


def test_missing_empty_and_corrupt_databases(tmp_path: Any,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    rc, errors, _ = run_cli(tmp_path, str(tmp_path / "none" / "x.db"), "--once")
    assert rc == 2 and "database not found" in errors[0] and "--db" in errors[0]

    empty = tmp_path / "empty.db"
    connect(empty).close()
    rc, errors, _ = run_cli(tmp_path, str(empty), "--once")
    assert rc == 2 and "no samples" in errors[0] and "resmon run" in errors[0]

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database" * 100)
    rc, errors, sleeper = run_cli(tmp_path, str(corrupt), "--once")
    assert rc == 2 and errors[0].startswith("error: database cannot be opened")
    assert sleeper.calls == [watch.RETRY_DELAY_S]  # retried once
    assert "Traceback" not in capsys.readouterr().err


def test_locked_database_retries_once(tmp_path: Any) -> None:
    cfg = make_config(tmp_path)
    seed(cfg.storage.path, [reading(NOW, used=GIB)])
    attempts: list[int] = []

    def locked(path: str) -> sqlite3.Connection:
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    errors: list[str] = []
    sleeper = Sleeper()
    rc = watch.run(cfg, out=io.StringIO(), err=errors.append, now_ms=lambda: NOW, sleep=sleeper,
                   count=1, open_db=locked)
    assert rc == 2 and len(attempts) == 2 and sleeper.calls == [watch.RETRY_DELAY_S]
    assert "could not open" in errors[0] and "database is locked" in errors[0]

    def locked_once(path: str) -> sqlite3.Connection:
        attempts.append(1)
        if len(attempts) == 3:
            raise sqlite3.OperationalError("database is locked")
        return connect_readonly(path)

    out = io.StringIO()
    assert watch.run(cfg, out=out, err=errors.append, now_ms=lambda: NOW, sleep=Sleeper(),
                     count=1, open_db=locked_once) == 0
    assert "resmon watch  " in out.getvalue()


def test_transient_read_error_retries_once(tmp_path: Any,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_config(tmp_path)
    seed(cfg.storage.path, [reading(NOW, used=GIB)])
    real = repository.latest_sample
    calls: list[int] = []

    def flaky(con: sqlite3.Connection) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(con)

    monkeypatch.setattr(repository, "latest_sample", flaky)
    out = io.StringIO()
    sleeper = Sleeper()
    assert watch.run(cfg, out=out, err=print, now_ms=lambda: NOW, sleep=sleeper, count=1) == 0
    assert len(calls) == 2 and sleeper.calls == [watch.RETRY_DELAY_S]

    monkeypatch.setattr(repository, "latest_sample",
                        lambda con: (_ for _ in ()).throw(sqlite3.DatabaseError("malformed")))
    errors: list[str] = []
    assert watch.run(cfg, out=io.StringIO(), err=errors.append, now_ms=lambda: NOW,
                     sleep=Sleeper(), count=1) == 2
    assert "could not read" in errors[0] and "malformed" in errors[0]


def test_tty_clears_and_colours_unless_disabled(tmp_path: Any) -> None:
    cfg = make_config(tmp_path)
    seed(cfg.storage.path, [reading(NOW, used=GIB, cpu=97.0)])
    con = connect(cfg.storage.path)
    repository.insert_event(con, rule="static_threshold", metric="cpu", severity="critical",
                            started_at_ms=NOW, peak_value=97.0, threshold_value=85.0,
                            sample_count=3, detail={})
    con.close()

    def frames(*, color: bool) -> str:
        out = FakeTTY()
        assert watch.run(cfg, out=out, err=print, now_ms=lambda: NOW + 1000, sleep=Sleeper(),
                         count=2, ansi=True, color=color) == 0
        return out.getvalue()

    coloured = frames(color=True)
    assert coloured.count("\x1b[H\x1b[2J") == 2 and "\x1b[1m\x1b[31m97.0 %" in coloured
    plain = frames(color=False)
    assert plain.count("\x1b[H\x1b[2J") == 2
    assert ANSI.sub("", plain) == plain.replace("\x1b[H\x1b[2J", "")
    assert "\x1b[31m" not in plain and "\x1b[1m" not in plain
    # Colour never shifts the columns: stripping escapes gives the plain frame exactly.
    assert ANSI.sub("", coloured) == ANSI.sub("", plain)


def test_ansi_detection_and_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    assert watch.ansi_supported(io.StringIO()) is False
    monkeypatch.setenv("TERM", "dumb")
    assert watch.ansi_supported(FakeTTY()) is False
    assert watch.color_disabled(True, {}) is True
    assert watch.color_disabled(False, {"NO_COLOR": "1"}) is True
    assert watch.color_disabled(False, {"NO_COLOR": ""}) is False


@pytest.mark.parametrize(("ms", "text"), [(-5, "0.0 s"), (2_049, "2.0 s"), (59_999, "60.0 s"),
                                          (312_000, "5 min 12 s"), (3_840_000, "1 h 04 min"),
                                          (3 * 86_400_000 + 7_200_000, "3 d 2 h")])
def test_format_age(ms: int, text: str) -> None:
    assert watch.format_age(ms) == text


def test_watch_never_writes_to_the_database(tmp_path: Any) -> None:
    db = seeded_db(tmp_path)
    before = Path(db).stat().st_mtime_ns
    run_cli(tmp_path, db, "--count", "2")
    assert Path(db).stat().st_mtime_ns == before
