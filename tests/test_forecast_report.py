"""Phase 6: capacity forecast, standalone HTML report, CLI, API, demo, and delivery."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest
from conftest import make_config
from fastapi.testclient import TestClient
from test_auth_demo import PASSWORD, make_auth

from resmon import alerts, cli, report
from resmon.api import routes
from resmon.api.app import create_app
from resmon.api.demo import DemoData
from resmon.collector.metrics import METRIC_GROUPS, Reading
from resmon.config import ConfigError, ForecastConfig, load_config
from resmon.forecast import (
    INSUFFICIENT,
    NOT_RISING,
    RISING,
    forecast_range,
    forecast_window,
)
from resmon.storage import repository
from resmon.storage.db import connect, connect_readonly

GIB = 1024**3
MIN = 60_000
HOUR = 3_600_000
DAY = 86_400_000
NOW = 1_800_000_000_000  # fixed clock for every test
REAL_HOST = "REAL-HOST-ONLY-NAME"
SETTINGS = ForecastConfig()


def reading(ts_ms: int, *, used: int | None, total: int = 100 * GIB, gap: bool = False,
            cpu: float | None = 20.0) -> Reading:
    return Reading(
        ts_ms=ts_ms, interval_ms=5000, cpu_percent=cpu,
        mem_total_bytes=16 * GIB, mem_used_bytes=4 * GIB, mem_available_bytes=12 * GIB,
        swap_used_bytes=0, disk_read_bps=1024.0, disk_write_bps=2048.0,
        disk_space_used_bytes=used, disk_space_total_bytes=total,
        net_sent_bps=512.0, net_recv_bps=4096.0, is_gap=gap,
        availability={g: "ok" for g in METRIC_GROUPS}, errors=[],
    )


def seed(path: str, rows: list[Reading], *, host: str | None = REAL_HOST) -> None:
    con = connect(path)
    try:
        for row in rows:
            repository.insert_sample(con, row)
        con.commit()
        if host is not None and rows:
            repository.open_run(con, started_at_ms=rows[0].ts_ms - 1000, host=host,
                                platform="TestOS-1", python_version="3.13.0",
                                psutil_version="7.2.2", app_version="1.0.0",
                                sample_interval_ms=5000)
    finally:
        con.close()


def linear(*, start_used: int, per_day: float, hours: float, step_ms: int = 10 * MIN,
           end_ms: int = NOW, total: int = 100 * GIB) -> list[Reading]:
    count = int(hours * HOUR // step_ms)
    first = end_ms - count * step_ms
    return [reading(first + i * step_ms, used=round(start_used + per_day * i * step_ms / DAY),
                    total=total) for i in range(count + 1)]


def run_forecast(tmp_path: Any, rows: list[Reading], *, window_ms: int = 7 * DAY,
                 settings: ForecastConfig = SETTINGS, name: str = "fc") -> dict[str, Any]:
    path = str(tmp_path / f"{name}.db")
    seed(path, rows)
    con = connect_readonly(path)
    try:
        return forecast_range(con, from_ms=NOW - window_ms, to_ms=NOW, settings=settings)
    finally:
        con.close()


# --------------------------------------------------------------------------- forecast


def test_rising_slope_gives_expected_eta(tmp_path: Any) -> None:
    fc = run_forecast(tmp_path, linear(start_used=50 * GIB, per_day=GIB, hours=24))
    assert fc["state"] == RISING
    assert fc["trend_bytes_per_day"] == pytest.approx(GIB, rel=1e-6)
    assert fc["current"]["used_bytes"] == 51 * GIB and fc["current"]["used_percent"] == 51.0
    assert fc["samples"] == 145 and fc["span_hours"] == 24.0
    ninety, full = fc["targets"]
    # 90 GiB - 51 GiB at 1 GiB/day = 39 days; 100 GiB = 49 days, from the newest sample.
    assert ninety["state"] == "estimated" and ninety["days"] == pytest.approx(39, abs=0.01)
    assert ninety["eta_ms"] == pytest.approx(NOW + 39 * DAY, abs=MIN)
    assert full["days"] == pytest.approx(49, abs=0.01)


def test_seven_day_window_keeps_precision(tmp_path: Any) -> None:
    fc = run_forecast(tmp_path, linear(start_used=200 * GIB, per_day=3 * GIB, hours=7 * 24,
                                       step_ms=MIN, total=1024 * GIB))
    assert fc["state"] == RISING and fc["samples"] == 7 * 24 * 60 + 1
    assert fc["trend_bytes_per_day"] == pytest.approx(3 * GIB, rel=1e-6)


@pytest.mark.parametrize("per_day", [0.0, -2 * GIB])
def test_flat_or_falling_gives_no_eta(tmp_path: Any, per_day: float) -> None:
    fc = run_forecast(tmp_path, linear(start_used=60 * GIB, per_day=per_day, hours=12))
    assert fc["state"] == NOT_RISING and fc["targets"] == []
    assert "no fill-up estimate" in fc["message"]


def test_sparse_data_honours_min_samples_and_span(tmp_path: Any) -> None:
    few = linear(start_used=50 * GIB, per_day=GIB, hours=2, step_ms=12 * MIN)  # 11 samples
    fc = run_forecast(tmp_path, few)
    assert fc["state"] == INSUFFICIENT and fc["samples"] == 11 and fc["targets"] == []
    assert "At least 12 samples" in fc["message"]

    short = linear(start_used=50 * GIB, per_day=GIB, hours=0.5, step_ms=MIN)  # 31 over 30 min
    fc = run_forecast(tmp_path, short, name="short")
    assert fc["state"] == INSUFFICIENT and fc["span_hours"] == 0.5
    loose = ForecastConfig(min_samples=5, min_span_hours=0.25)
    assert run_forecast(tmp_path, short, settings=loose, name="loose")["state"] == RISING


def test_gaps_nulls_and_other_volume_rows_are_ignored(tmp_path: Any) -> None:
    clean = linear(start_used=50 * GIB, per_day=GIB, hours=24)
    noisy = list(clean)
    noisy += [reading(r.ts_ms + 1, used=99 * GIB, gap=True) for r in clean[::10]]
    noisy += [reading(r.ts_ms + 2, used=None) for r in clean[::7]]
    noisy += [reading(r.ts_ms + 3, used=5 * GIB, total=10 * GIB) for r in clean[:-1:9]]
    fc = run_forecast(tmp_path, noisy)
    assert fc["samples"] == len(clean)
    assert fc["trend_bytes_per_day"] == pytest.approx(GIB, rel=1e-6)


def test_empty_beyond_horizon_and_reached(tmp_path: Any) -> None:
    assert run_forecast(tmp_path, [])["state"] == INSUFFICIENT
    slow = run_forecast(tmp_path, linear(start_used=10 * GIB, per_day=1024, hours=24),
                        name="slow")
    assert slow["state"] == RISING
    assert [t["state"] for t in slow["targets"]] == ["beyond_horizon", "beyond_horizon"]
    assert all(t["eta_ms"] is None and "10 years" in t["message"] for t in slow["targets"])
    full = run_forecast(tmp_path, linear(start_used=95 * GIB, per_day=GIB, hours=24),
                        name="full")
    assert [t["state"] for t in full["targets"]] == ["reached", "estimated"]


def test_forecast_window_wrapper(tmp_path: Any) -> None:
    path = str(tmp_path / "w.db")
    seed(path, linear(start_used=50 * GIB, per_day=GIB, hours=3))
    con = connect_readonly(path)
    try:
        fc = forecast_window(con, window="1h", now_ms=NOW, settings=SETTINGS)
    finally:
        con.close()
    assert fc["window"] == "1h" and fc["from_ms"] == NOW - HOUR and fc["samples"] == 7


def test_forecast_config_validation(tmp_path: Any) -> None:
    toml = tmp_path / "config.toml"
    toml.write_text("[forecast]\nmin_samples = 30\nmin_span_hours = 0.5\n", encoding="utf-8")
    cfg, warnings = load_config(toml, environ={})
    assert cfg.forecast == ForecastConfig(min_samples=30, min_span_hours=0.5) and not warnings
    with pytest.raises(ConfigError, match="forecast.min_samples"):
        make_config(tmp_path, **{"forecast.min_samples": 1})
    with pytest.raises(ConfigError, match="forecast.min_span_hours"):
        make_config(tmp_path, **{"forecast.min_span_hours": 0.0})


# --------------------------------------------------------------------------- report document

EXTERNAL = re.compile(r"(?i)https?:|<script|<link|<img|<iframe|url\(|@import|src=|href=")


def build_for(cfg: Any, *, from_ms: int = NOW - DAY, to_ms: int = NOW) -> str:
    con = connect_readonly(cfg.storage.path)
    try:
        inputs = report.owner_inputs(con, cfg, from_ms=from_ms, to_ms=to_ms, now_ms=NOW)
        return report.build(con, inputs)
    finally:
        con.close()


def seeded_config(tmp_path: Any, *, host: str = REAL_HOST, **overrides: Any) -> Any:
    cfg = make_config(tmp_path, **overrides)
    rows = linear(start_used=50 * GIB, per_day=GIB, hours=24, step_ms=5 * MIN)
    rows.insert(100, reading(rows[100].ts_ms + 1, used=None, gap=True, cpu=None))
    seed(cfg.storage.path, rows, host=host)
    con = connect(cfg.storage.path)
    try:
        repository.insert_event(con, rule="static_threshold", metric="cpu", severity="warning",
                                started_at_ms=NOW - 2 * HOUR, peak_value=91.0,
                                threshold_value=85.0, sample_count=4,
                                detail={"rule": "static_threshold"})
    finally:
        con.close()
    return cfg


def test_report_is_standalone_and_complete(tmp_path: Any) -> None:
    cfg = seeded_config(tmp_path)
    doc = build_for(cfg)
    assert doc.startswith("<!DOCTYPE html>")
    assert doc.isascii()
    assert not EXTERNAL.search(doc), EXTERNAL.search(doc)
    for heading in ("Host", "Summary", "Charts", "Anomaly episodes", "Capacity forecast",
                    "Thresholds", "Notes and limitations"):
        assert f"<h2>{heading}</h2>" in doc
    assert doc.count("<svg ") == 4 and "@page { size: A4" in doc
    assert REAL_HOST in doc and "TestOS-1" in doc
    assert "static_threshold" in doc and "91.0 %" in doc and "still open" in doc
    assert "<strong>Rising.</strong>" in doc and "Reaches 90 %" in doc
    assert "1 gap rows" in doc
    # At most 240 points per line (24 h at 5 min = 289 rows -> bucketed).
    for points in re.findall(r'<polyline points="([^"]+)"', doc):
        assert len(points.split()) <= report.MAX_CHART_POINTS
    assert build_for(cfg) == doc  # deterministic for the same data, range and clock


def test_report_escapes_and_encodes_host_text(tmp_path: Any) -> None:
    doc = build_for(seeded_config(tmp_path, host='<b>höst</b>"'))
    assert "<b>" not in doc and "&lt;b&gt;h&#246;st&lt;/b&gt;&quot;" in doc
    assert doc.isascii()


def test_report_marks_missing_metrics_and_empty_ranges(tmp_path: Any) -> None:
    cfg = make_config(tmp_path)
    seed(cfg.storage.path, [reading(NOW - HOUR + i * 5 * MIN, used=GIB, cpu=None)
                            for i in range(12)])
    doc = build_for(cfg)
    assert "CPU: no values in this window" in doc
    assert "No values recorded in this window" in doc  # the CPU chart placeholder
    assert "Not enough data" in doc and "Reaches 90 %" not in doc
    empty = build_for(cfg, from_ms=NOW - 10 * DAY, to_ms=NOW - 9 * DAY)
    assert "No anomaly episodes overlap this window." in empty
    assert empty.count("<svg ") == 0


def test_resolve_range_rules() -> None:
    assert report.resolve_range(window=None, from_ms=None, to_ms=None, now_ms=NOW) == (
        NOW - DAY, NOW)
    assert report.resolve_range(window="7d", from_ms=None, to_ms=None, now_ms=NOW)[0] == (
        NOW - 7 * DAY)
    assert report.resolve_range(window=None, from_ms=NOW - HOUR, to_ms=None, now_ms=NOW) == (
        NOW - HOUR, NOW)
    for kwargs, message in [
        ({"window": "2h"}, "window must be"),
        ({"window": "1h", "from_ms": 1}, "either window"),
        ({"to_ms": NOW}, "from is required"),
        ({"from_ms": NOW, "to_ms": NOW - 1}, "earlier"),
        ({"from_ms": NOW - 40 * DAY, "to_ms": NOW}, "range too large"),
    ]:
        with pytest.raises(report.ReportError, match=message):
            report.resolve_range(**{"window": None, "from_ms": None, "to_ms": None, **kwargs},
                                 now_ms=NOW)
    assert report.filename(NOW - DAY, NOW) == (
        "resmon-report-20270114-080000Z-20270115-080000Z.html")


# --------------------------------------------------------------------------- API


@contextlib.contextmanager
def api(tmp_path: Any, cfg: Any, *, auth_enabled: bool = False, demo: bool = False,
        monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(routes, "_now_ms", lambda: NOW)
    demo_obj = None
    if auth_enabled and demo:
        cfg = make_config(tmp_path, **{"api.public_demo": "sample"})
        root = tmp_path / "demo-root"
        root.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=root, clock=lambda: NOW)
    app = create_app(cfg, auth=make_auth(enabled=auth_enabled), demo=demo_obj)
    with TestClient(app) as client:
        yield client


def test_api_report_headers_and_cli_parity(tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    cfg = seeded_config(tmp_path)
    with api(tmp_path, cfg, monkeypatch=monkeypatch) as client:
        response = client.get("/api/v1/report", params={"from": NOW - DAY, "to": NOW})
        by_window = client.get("/api/v1/report", params={"window": "24h"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{report.filename(NOW - DAY, NOW)}"')
    assert by_window.text == response.text

    class Clock:
        def wall_ms(self) -> int:
            return NOW

    rc = cli.main(["--db", cfg.storage.path, "--config", str(tmp_path / "none.toml"),
                   "report", "--last", "24h"], clock=Clock(), stderr=lambda _t="": None)
    assert rc == 0
    assert capsys.readouterr().out == response.text  # same HTML for same range and clock


def test_api_report_range_errors(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = seeded_config(tmp_path)
    with api(tmp_path, cfg, monkeypatch=monkeypatch) as client:
        cases = [
            ({"window": "2h"}, "invalid_parameter"),
            ({"window": "24h", "from": 1}, "invalid_parameter"),
            ({"from": NOW, "to": NOW - 1}, "invalid_range"),
            ({"from": NOW - 40 * DAY, "to": NOW}, "invalid_range"),
            ({"to": NOW}, "invalid_range"),
        ]
        for params, code in cases:
            response = client.get("/api/v1/report", params=params)
            assert response.status_code == 400, params
            assert response.json()["error"]["code"] == code, params
        assert client.get("/api/v1/forecast", params={"window": "3d"}).status_code == 422


def test_api_forecast_default_window(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = seeded_config(tmp_path)
    with api(tmp_path, cfg, monkeypatch=monkeypatch) as client:
        fc = client.get("/api/v1/forecast").json()
    assert fc["window"] == "7d" and fc["state"] == RISING and fc["from_ms"] == NOW - 7 * DAY
    assert fc["targets"][0]["percent"] == 90


def test_demo_locked_owner_and_csrf_rules(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = seeded_config(tmp_path)
    with api(tmp_path, cfg, auth_enabled=True, demo=True, monkeypatch=monkeypatch) as client:
        guest = client.get("/api/v1/report", params={"window": "6h"})
        assert guest.status_code == 200
        assert "sample demo" in guest.text and "demo-node" in guest.text
        assert REAL_HOST not in guest.text and "TestOS-1" not in guest.text
        demo_fc = client.get("/api/v1/forecast").json()
        assert demo_fc["state"] == RISING  # the sample disk rises slowly
        assert demo_fc["current"]["total_bytes"] == 256 * GIB
        # Guests cannot write anything, and these routes accept no writes.
        assert client.post("/api/v1/report").status_code == 401
        assert client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 200
        owner = client.get("/api/v1/report", params={"window": "24h"})
        assert REAL_HOST in owner.text and "sample demo" not in owner.text
        assert client.post("/api/v1/report").status_code == 403  # CSRF gate runs first
    with api(tmp_path, cfg, auth_enabled=True, monkeypatch=monkeypatch) as client:
        for path in ("/api/v1/report", "/api/v1/forecast"):
            assert client.get(path).status_code == 401


# --------------------------------------------------------------------------- CLI and delivery


def cli_run(tmp_path: Any, db: str, *extra: str, toml: str = "") -> tuple[int, list[str]]:
    config = tmp_path / "cli.toml"
    config.write_text(toml + f'\n[logging]\npath = "{(tmp_path / "cli.log").as_posix()}"\n',
                      encoding="utf-8")
    errors: list[str] = []

    class Clock:
        def wall_ms(self) -> int:
            return NOW

    rc = cli.main(["--config", str(config), "--db", db, "report", *extra], clock=Clock(),
                  stderr=errors.append)
    return rc, errors


def test_cli_writes_file_and_validates(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = seeded_config(tmp_path)
    out = tmp_path / "r.html"
    rc, errors = cli_run(tmp_path, cfg.storage.path, "--from=-6h", "--out", str(out))
    assert rc == 0 and out.read_text("ascii").startswith("<!DOCTYPE html>")
    assert capsys.readouterr().out == "" and "written to" in errors[-1]
    assert cli_run(tmp_path, cfg.storage.path, "--to", "now")[0] == 2
    assert cli_run(tmp_path, cfg.storage.path, "--last", "40d")[0] == 2
    assert cli_run(tmp_path, str(tmp_path / "missing" / "x.db"))[0] == 1


class FakeTransport:
    sent: ClassVar[list[alerts.AlertMessage]] = []
    fail: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def send(self, message: alerts.AlertMessage) -> None:
        if FakeTransport.fail:
            raise OSError("boom")
        FakeTransport.sent.append(message)


WEBHOOK_TOML = "[alerts]\nenabled = true\n[alerts.webhook]\nenabled = true\n"
EMAIL_TOML = ('[alerts]\nenabled = true\n[alerts.email]\nenabled = true\nhost = "smtp.test"\n'
              'from = "r@test"\nto = ["o@test"]\n')


@pytest.fixture
def fake_transports(monkeypatch: pytest.MonkeyPatch) -> type[FakeTransport]:
    FakeTransport.sent = []
    FakeTransport.fail = False
    monkeypatch.setattr(alerts, "WebhookTransport", FakeTransport)
    monkeypatch.setattr(alerts, "SmtpTransport", FakeTransport)
    monkeypatch.setenv("RESMON_ALERT_WEBHOOK_URL", "https://hooks.test/secret")
    return FakeTransport


def test_cli_delivery_webhook_and_email(tmp_path: Any, fake_transports: type[FakeTransport]) -> None:
    cfg = seeded_config(tmp_path)
    out = tmp_path / "r.html"
    rc, errors = cli_run(tmp_path, cfg.storage.path, "--out", str(out), "--deliver", "webhook",
                         toml=WEBHOOK_TOML)
    assert rc == 0 and errors[-1] == "report delivered via webhook"
    message = fake_transports.sent[-1]
    assert message.trigger == "report" and message.payload["report_html"] == out.read_text("ascii")
    assert "CPU avg" in message.message and "secret" not in message.message
    rc, _ = cli_run(tmp_path, cfg.storage.path, "--out", str(out), "--deliver", "email",
                    toml=EMAIL_TOML)
    assert rc == 0
    name, mime, data = fake_transports.sent[-1].attachment
    assert name.endswith(".html") and mime == "text/html" and data == out.read_bytes()


def test_cli_delivery_failures_exit_non_zero_after_writing(
    tmp_path: Any, fake_transports: type[FakeTransport]
) -> None:
    cfg = seeded_config(tmp_path)
    out = tmp_path / "r.html"
    fake_transports.fail = True
    rc, errors = cli_run(tmp_path, cfg.storage.path, "--out", str(out), "--deliver", "webhook",
                         toml=WEBHOOK_TOML)
    assert rc == 1 and out.exists() and "webhook send failed (OSError)" in errors[-1]
    assert "hooks.test" not in errors[-1]
    out.unlink()
    rc, errors = cli_run(tmp_path, cfg.storage.path, "--out", str(out), "--deliver", "email",
                         toml=WEBHOOK_TOML)
    assert rc == 1 and out.exists() and "email channel is not ready" in errors[-1]
    rc, errors = cli_run(tmp_path, cfg.storage.path, "--out", str(out), "--deliver", "webhook")
    assert rc == 1 and "alerts are disabled" in errors[-1]


def test_smtp_transport_attaches_report() -> None:
    message = alerts.AlertMessage(trigger="report", channel="email", event_id=None,
                                  subject="s", message="text", payload={},
                                  attachment=("r.html", "text/html", b"<p>x</p>"))
    sent: list[Any] = []

    class FakeSMTP:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def send_message(self, mail: Any) -> None:
            sent.append(mail)

    original = alerts.smtplib.SMTP
    alerts.smtplib.SMTP = FakeSMTP  # type: ignore[misc]
    try:
        alerts.SmtpTransport(host="h", port=25, username="", password=None, mail_from="a@b",
                             to=["c@d"], use_tls=False).send(message)
    finally:
        alerts.smtplib.SMTP = original  # type: ignore[misc]
    parts = list(sent[0].iter_attachments())
    assert len(parts) == 1 and parts[0].get_filename() == "r.html"
    assert parts[0].get_content_type() == "text/html"


def test_report_does_not_write_to_the_database(tmp_path: Any) -> None:
    cfg = seeded_config(tmp_path)
    before = Path(cfg.storage.path).stat().st_mtime_ns
    build_for(cfg)
    assert Path(cfg.storage.path).stat().st_mtime_ns == before
