"""Phase 3: dashboard threshold editor, persistence, replay preview, and auth rules."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from conftest import FakeClock, ScriptedSource
from fastapi.testclient import TestClient

from resmon.anomaly.detector import Detector, MemorySink
from resmon.api.app import create_app
from resmon.api.auth import CSRF_HEADER, AuthManager
from resmon.api.demo import DemoData
from resmon.calibrate import replay as calibrate_replay
from resmon.collector.metrics import Reading
from resmon.collector.runner import SamplingLoop
from resmon.config import AnomalyConfig, load_config, load_config_with_sources
from resmon.replay import replay as shared_replay
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, connect, quick_check
from resmon.thresholds import (
    MAX_RATE_BPS,
    THRESHOLD_KEYS,
    ThresholdManager,
    apply_values,
    bounds_payload,
    resolve_anomaly_config,
    settings_payload,
    threshold_sources,
    validate_proposed,
    values_from_anomaly,
)

PASSWORD = "owner-password-123"
SESSION_SECRET = "s" * 32
GIB = 1024**3
MIB = 1024**2
TOTAL_MEM = 16 * GIB
BASE_MS = 1_800_000_000_000


def threshold_config(tmp_path: Any, *, sub: str = "db", **overrides: Any) -> Any:
    base = tmp_path / sub
    base.mkdir(parents=True, exist_ok=True)
    cli = {
        "storage.path": str(base / "resmon.db"),
        "logging.path": str(base / "resmon.log"),
        **overrides,
    }
    cfg, _warnings = load_config(tmp_path / "absent.toml", cli, environ={})
    return cfg


def reading(ts_ms: int, cpu: float, *, mem_pct: float = 50.0) -> Reading:
    return Reading(
        ts_ms=ts_ms,
        interval_ms=1000,
        cpu_percent=cpu,
        mem_total_bytes=TOTAL_MEM,
        mem_used_bytes=int(TOTAL_MEM * mem_pct / 100),
        mem_available_bytes=int(TOTAL_MEM * (100 - mem_pct) / 100),
        swap_used_bytes=0,
        disk_read_bps=1000.0,
        disk_write_bps=1000.0,
        disk_space_used_bytes=None,
        disk_space_total_bytes=None,
        net_sent_bps=10.0,
        net_recv_bps=10.0,
        is_gap=False,
        availability={},
        errors=[],
    )


def cpu_reading(ts_ms: int, cpu: float) -> Reading:
    return Reading(
        ts_ms=ts_ms,
        interval_ms=1000,
        cpu_percent=cpu,
        mem_total_bytes=None,
        mem_used_bytes=None,
        mem_available_bytes=None,
        swap_used_bytes=None,
        disk_read_bps=None,
        disk_write_bps=None,
        disk_space_used_bytes=None,
        disk_space_total_bytes=None,
        net_sent_bps=None,
        net_recv_bps=None,
        is_gap=False,
        availability={"cpu": "ok"},
        errors=[],
    )


def seed_open_event(
    con: sqlite3.Connection,
    *,
    metric: str = "cpu",
    rule: str = "static_threshold",
    started: int = BASE_MS,
    severity: str = "warning",
) -> int:
    rate = metric not in ("cpu", "memory")
    return repository.insert_event(
        con,
        rule=rule,
        metric=metric,
        severity=severity,
        started_at_ms=started,
        peak_value=25.0 * MIB if rate else 95.0,
        threshold_value=20.0 * MIB if rate else 85.0,
        sample_count=3,
        detail={"rule": rule, "metric": metric},
    )


@contextlib.contextmanager
def threshold_api(
    tmp_path: Any,
    cfg: Any,
    *,
    auth_enabled: bool = False,
    demo: str = "off",
) -> Iterator[tuple[TestClient, Any]]:
    con = connect(cfg.storage.path)
    con.close()
    auth = AuthManager(
        password=PASSWORD if auth_enabled else None,
        session_secret=SESSION_SECRET if auth_enabled else None,
        iterations=1000,
    )
    demo_obj = None
    if auth_enabled and demo == "sample":
        demo_dir = tmp_path / "demo-root"
        demo_dir.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=demo_dir)
    app = create_app(cfg, auth=auth, demo=demo_obj, thresholds=ThresholdManager(cfg))
    with TestClient(app, base_url="http://testserver") as client:
        yield client, app


def assert_error(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and body["error"]["code"] == code


# --------------------------------------------------------------------------- pure validation


def test_threshold_values_bounds_and_validation() -> None:
    base = values_from_anomaly(AnomalyConfig())
    assert base["cpu_percent"] == 85.0 and base["memory_percent"] == 90.0
    assert base["trigger_samples"] == 3 and base["clear_samples"] == 5
    assert base["clear_margin_pct"] == 5.0 and base["clear_margin_ratio"] == 0.2

    merged, fields = validate_proposed(
        {"cpu_percent": 80, "trigger_samples": 5}, base_values=base
    )
    assert fields == {}
    assert merged["cpu_percent"] == 80.0 and merged["trigger_samples"] == 5
    assert merged["memory_percent"] == 90.0
    assert isinstance(merged["trigger_samples"], int)

    max_rate, fields = validate_proposed({"disk_read_bps": MAX_RATE_BPS}, base_values=base)
    assert fields == {} and max_rate["disk_read_bps"] == MAX_RATE_BPS

    bad_cases = [
        ({"cpu_percent": 0}, "cpu_percent"),
        ({"cpu_percent": 101}, "cpu_percent"),
        ({"memory_percent": -5}, "memory_percent"),
        ({"disk_read_bps": 0}, "disk_read_bps"),
        ({"net_recv_bps": MAX_RATE_BPS + 1}, "net_recv_bps"),
        ({"trigger_samples": 0}, "trigger_samples"),
        ({"clear_samples": 101}, "clear_samples"),
        ({"clear_samples": 2.5}, "clear_samples"),
        ({"clear_samples": True}, "clear_samples"),
        ({"clear_margin_pct": -1}, "clear_margin_pct"),
        ({"clear_margin_pct": 51}, "clear_margin_pct"),
        ({"clear_margin_ratio": -0.01}, "clear_margin_ratio"),
        ({"clear_margin_ratio": 1}, "clear_margin_ratio"),
        ({"bogus": 1}, "bogus"),
        ({"cpu_percent": float("nan")}, "cpu_percent"),
        ({"disk_read_bps": float("inf")}, "disk_read_bps"),
    ]
    for proposed, key in bad_cases:
        _merged, fields = validate_proposed(proposed, base_values=base)
        assert key in fields, proposed

    # Clear margin percent must stay below every percent threshold.
    _merged, fields = validate_proposed(
        {"cpu_percent": 40, "memory_percent": 60, "clear_margin_pct": 40}, base_values=base
    )
    assert "clear_margin_pct" in fields
    _merged, fields = validate_proposed({"clear_margin_pct": 5}, base_values={
        **base, "cpu_percent": 4.0, "memory_percent": 60.0,
    })
    assert "clear_margin_pct" in fields
    assert validate_proposed([], base_values=base)[1] == {"values": "must be an object"}

    bounds = bounds_payload()
    assert set(bounds) == set(THRESHOLD_KEYS)
    assert bounds["cpu_percent"]["max"] == 100 and bounds["cpu_percent"]["unit"] == "%"
    assert bounds["disk_read_bps"]["max"] == MAX_RATE_BPS
    assert bounds["trigger_samples"] == {
        "min": 1, "max": 100, "min_exclusive": False, "unit": "samples", "type": "integer",
    }
    assert bounds["clear_margin_pct"]["must_be_less_than"] == ["cpu_percent", "memory_percent"]


def test_sources_precedence_config_environment_default(tmp_path: Any) -> None:
    toml = tmp_path / "cfg.toml"
    toml.write_text(
        "[anomaly]\ntrigger_samples = 4\n[anomaly.cpu]\nthreshold_pct = 70\n",
        encoding="utf-8",
    )
    cfg, warnings, sources = load_config_with_sources(toml, environ={})
    assert warnings == []
    assert sources["anomaly.cpu.threshold_pct"] == "config"
    assert sources["anomaly.trigger_samples"] == "config"
    tracked = threshold_sources(cfg.anomaly, sources)
    assert tracked["cpu_percent"] == "config"
    assert tracked["trigger_samples"] == "config"
    assert tracked["memory_percent"] == "default"

    plain, _warnings, plain_sources = load_config_with_sources(
        tmp_path / "absent.toml", environ={}
    )
    assert threshold_sources(plain.anomaly, plain_sources)["cpu_percent"] == "default"

    env_cfg, _warnings, env_sources = load_config_with_sources(
        tmp_path / "absent.toml", environ={"RESMON_LOG_LEVEL": "DEBUG"}
    )
    assert env_cfg.logging.level == "DEBUG"
    assert env_sources["logging.level"] == "environment"

    loaded, _warnings = load_config(toml, environ={})
    fallback = threshold_sources(loaded.anomaly)
    assert fallback["cpu_percent"] == "config" and fallback["memory_percent"] == "default"

    manager = ThresholdManager(loaded)
    override = values_from_anomaly(loaded.anomaly)
    override["cpu_percent"] = 65.0
    version = manager.set_override(override)
    payload = settings_payload(manager.base_anomaly, manager.base_sources, override)
    assert payload["effective"]["cpu_percent"] == 65.0
    assert payload["sources"]["cpu_percent"] == "ui"
    assert payload["base"]["cpu_percent"] == 70.0
    assert manager.set_override(override) == version  # same effective values: no version bump
    changed_version = manager.set_override({**override, "cpu_percent": 64.0})
    assert changed_version == version + 1
    manager.set_override(None)
    no_override = settings_payload(manager.base_anomaly, manager.base_sources, None)
    assert no_override["override"] is None
    assert no_override["sources"]["cpu_percent"] == "config"


# --------------------------------------------------------------------------- schema and detector


def test_schema_v5_migration_keeps_v4_data_and_creates_app_settings(tmp_path: Any) -> None:
    path = tmp_path / "v4.db"
    con = connect(path)
    repository.insert_sample(con, reading(1234, 42.0))
    con.commit()
    event_id = seed_open_event(con, started=1000)
    repository.insert_alert_delivery(
        con, event_id=event_id, trigger="open", channel="webhook", status="sent",
        attempts=1, created_at_ms=1000,
    )
    repository.set_alert_mute(con, muted_until_ms=9999, updated_at_ms=1000)
    con.execute("DROP TABLE app_settings")
    con.execute("PRAGMA user_version = 4")
    con.commit()
    con.close()

    con = connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 5
        assert quick_check(con) == []
        assert repository.table_counts(con)["samples"] == 1
        assert repository.get_event(con, event_id) is not None
        assert repository.alert_delivery_counts(con)["sent"] == 1
        assert repository.get_alert_state(con)["muted_until_ms"] == 9999
        assert repository.get_app_setting(con, "other") is None
        repository.set_app_setting(con, "other", json.dumps({"x": 2}), 2000)
        assert repository.get_app_setting_json(con, "other") == {"x": 2}
        assert repository.delete_app_setting(con, "other") == 1
    finally:
        con.close()


def test_detector_apply_static_config_closes_static_and_keeps_zscore() -> None:
    zcfg = replace(AnomalyConfig().zscore, window=10, min_samples=3, k=1.0)
    base = replace(AnomalyConfig(), trigger_samples=1, clear_samples=1, zscore=zcfg)
    sink = MemorySink()
    detector = Detector(base, sink, platform="test")
    for i, value in enumerate([10.0, 12.0, 14.0, 50.0]):
        detector.process(cpu_reading(BASE_MS + i * 1000, value))
    assert detector.zscore["cpu"].episode is not None
    assert detector.static["cpu"].episode is None  # 50 % is below the 85 % static limit
    detector.process(cpu_reading(BASE_MS + 4 * 1000, 90.0))
    assert detector.static["cpu"].episode is not None
    z_episode = detector.zscore["cpu"].episode
    z_values = list(detector.zscore["cpu"].window.values)

    values = values_from_anomaly(base)
    values.update({"cpu_percent": 60.0, "trigger_samples": 2, "clear_samples": 2})
    detector.apply_static_config(apply_values(base, values))

    closed_static = [
        episode for episode in sink.closed_episodes
        if episode.rule == "static_threshold" and episode.metric == "cpu"
    ]
    assert len(closed_static) == 1
    assert closed_static[0].end_reason == "manual"
    tracker = detector.static["cpu"]
    assert tracker.episode is None and tracker.limit == 60.0
    assert tracker.trigger_samples == 2 and tracker.clear_samples == 2
    assert tracker.breach_count == 0 and tracker.clear_count == 0
    assert detector.zscore["cpu"].episode is z_episode
    assert list(detector.zscore["cpu"].window.values) == z_values
    assert detector.zscore["cpu"].trigger_samples == 2

    opened_before = len(sink.opened_episodes)
    detector.process(cpu_reading(BASE_MS + 5 * 1000, 65.0))
    assert not [
        episode for episode in sink.opened_episodes[opened_before:]
        if episode.rule == "static_threshold" and episode.metric == "cpu"
    ]
    detector.process(cpu_reading(BASE_MS + 6 * 1000, 65.0))
    new_static = [
        episode for episode in sink.opened_episodes[opened_before:]
        if episode.rule == "static_threshold" and episode.metric == "cpu"
    ]
    assert len(new_static) == 1 and new_static[0].threshold_value == 60.0


class _HookSource(ScriptedSource):
    """Set a new effective threshold during the third sample, like an API save."""

    def __init__(self, manager: ThresholdManager) -> None:
        super().__init__([70.0])
        self.manager = manager
        self.cpu_calls = 0

    def cpu_percent(self) -> float:
        value = super().cpu_percent()
        self.cpu_calls += 1
        if self.cpu_calls == 3:
            values = values_from_anomaly(self.manager.base_anomaly)
            values["cpu_percent"] = 60.0
            self.manager.set_override(values)
        return value


def test_collector_applies_saved_thresholds_without_restart(tmp_path: Any) -> None:
    cfg = threshold_config(
        tmp_path, **{"collector.interval_ms": 1000, "anomaly.trigger_samples": 1}
    )
    manager = ThresholdManager(cfg)
    loop = SamplingLoop(
        cfg,
        source=_HookSource(manager),
        clock=FakeClock(),
        max_ticks=5,
        now_ms=lambda: BASE_MS,
        thresholds=manager,
    )
    loop.start()
    loop.join(timeout=30)
    assert not loop.is_alive()
    assert loop.error is None, loop.error
    con = connect(cfg.storage.path)
    try:
        events = repository.list_events(
            con, from_ms=0, to_ms=2_000_000_000_000, metric="cpu", rule="static_threshold"
        )
        assert len(events) == 1
        event = repository.get_event(con, events[0]["id"])
        assert event["threshold_value"] == 60.0
        assert event["detail"]["trigger"]["limit"] == 60.0
    finally:
        con.close()
    assert manager.version() == 1


# --------------------------------------------------------------------------- API and auth


def test_threshold_api_preview_edit_reset_and_health(tmp_path: Any) -> None:
    cfg = threshold_config(tmp_path, **{"anomaly.cpu.threshold_pct": 80.0})
    con = connect(cfg.storage.path)
    now = int(time.time() * 1000)
    start = now - 60_000
    values = [10.0] * 20 + [75.0] * 3 + [10.0] * 20
    for i, cpu in enumerate(values):
        repository.insert_sample(con, reading(start + i * 1000, cpu))
    con.commit()
    latest_ts = start + (len(values) - 1) * 1000
    static_id = seed_open_event(con, metric="cpu", started=latest_ts - 5000)
    zscore_id = seed_open_event(
        con, metric="memory", rule="zscore", started=latest_ts - 5000
    )
    con.close()

    with threshold_api(tmp_path, cfg) as (client, _app):
        body = client.get("/api/v1/thresholds").json()
        assert body["effective"]["cpu_percent"] == 80.0
        assert body["base"]["cpu_percent"] == 80.0
        assert body["override"] is None
        assert body["sources"]["cpu_percent"] == "config"
        assert body["sources"]["memory_percent"] == "default"
        assert set(body["bounds"]) == set(THRESHOLD_KEYS)

        health = client.get("/api/v1/health").json()
        assert health["thresholds"]["cpu_percent"] == 80.0
        assert health["thresholds"]["trigger_samples"] == 3
        assert health["thresholds"]["clear_margin_ratio"] == 0.2

        preview = client.post(
            "/api/v1/thresholds/preview",
            json={"values": {"cpu_percent": 70}, "window": "1h"},
        )
        assert preview.status_code == 200, preview.text
        p = preview.json()
        assert p["window"] == "1h" and p["sample_count"] == len(values)
        assert p["current"]["episodes"]["cpu"] == 0
        assert p["proposed"]["episodes"]["cpu"] == 1
        assert p["current"]["values"]["cpu_percent"] == 80.0
        assert p["proposed"]["values"]["cpu_percent"] == 70.0

        con = connect(cfg.storage.path)
        try:
            rows = list(
                repository.iter_samples(con, from_ms=p["from_ms"], to_ms=p["to_ms"])
            )
            current_config = resolve_anomaly_config(cfg.anomaly, None)
            proposed_config = apply_values(cfg.anomaly, p["proposed"]["values"])
            assert p["current"]["episodes"] == calibrate_replay(rows, current_config)
            assert p["current"]["episodes"] == shared_replay(rows, current_config)
            assert p["proposed"]["episodes"] == shared_replay(rows, proposed_config)
            # Preview is read-only and never touches detector/app settings.
            assert repository.table_counts(con)["samples"] == len(values)
            assert repository.get_app_setting(con, "thresholds") is None
            assert repository.get_event(con, static_id)["is_open"] is True
        finally:
            con.close()

        preview24 = client.post(
            "/api/v1/thresholds/preview", json={"values": {"cpu_percent": 70}}
        )
        assert preview24.status_code == 200 and preview24.json()["window"] == "24h"

        bad_window = client.post(
            "/api/v1/thresholds/preview",
            json={"values": {"cpu_percent": 70}, "window": "2h"},
        )
        assert_error(bad_window, 400, "invalid_parameter")
        bad_prev = client.post(
            "/api/v1/thresholds/preview",
            json={"values": {"cpu_percent": 0}, "window": "1h"},
        )
        assert_error(bad_prev, 422, "invalid_parameter")
        assert "cpu_percent" in bad_prev.json()["error"]["details"]["fields"]

        bad = client.put("/api/v1/thresholds", json={"values": {"cpu_percent": 0}})
        assert_error(bad, 422, "invalid_parameter")
        assert "cpu_percent" in bad.json()["error"]["details"]["fields"]
        con = connect(cfg.storage.path)
        try:
            assert repository.get_app_setting(con, "thresholds") is None
            assert repository.get_event(con, static_id)["is_open"] is True
        finally:
            con.close()
        assert_error(
            client.put("/api/v1/thresholds", json={"values": {}}), 422, "invalid_parameter"
        )

        proposed = {
            "cpu_percent": 70.0,
            "memory_percent": 85.0,
            "disk_read_bps": 10 * MIB,
            "disk_write_bps": 10 * MIB,
            "net_sent_bps": 2 * MIB,
            "net_recv_bps": 2 * MIB,
            "trigger_samples": 2,
            "clear_samples": 4,
            "clear_margin_pct": 5.0,
            "clear_margin_ratio": 0.2,
        }
        saved = client.put("/api/v1/thresholds", json={"values": proposed})
        assert saved.status_code == 200, saved.text
        s = saved.json()
        assert s["ok"] is True and s["closed_events"] == 1
        assert s["effective"]["cpu_percent"] == 70.0
        assert s["effective"]["trigger_samples"] == 2
        assert s["override"]["cpu_percent"] == 70.0
        assert all(source == "ui" for source in s["sources"].values())

        con = connect(cfg.storage.path)
        try:
            static_ev = repository.get_event(con, static_id)
            assert static_ev["end_reason"] == "manual"
            assert static_ev["ended_at_ms"] == latest_ts
            z_ev = repository.get_event(con, zscore_id)
            assert z_ev["is_open"] is True and z_ev["end_reason"] is None
            assert repository.get_app_setting_json(con, "thresholds") == proposed
        finally:
            con.close()

        health = client.get("/api/v1/health").json()
        assert health["thresholds"]["cpu_percent"] == 70.0
        assert health["thresholds"]["trigger_samples"] == 2
        assert health["thresholds"]["clear_samples"] == 4

        # A fresh app over the same database keeps the saved override.
        with threshold_api(tmp_path, cfg) as (client2, _app2):
            again = client2.get("/api/v1/thresholds").json()
            assert again["effective"]["cpu_percent"] == 70.0
            assert again["override"] is not None

        con = connect(cfg.storage.path)
        try:
            new_open = seed_open_event(
                con, metric="disk_read", started=latest_ts
            )
        finally:
            con.close()
        bad2 = client.put("/api/v1/thresholds", json={"values": {"memory_percent": 101}})
        assert_error(bad2, 422, "invalid_parameter")
        con = connect(cfg.storage.path)
        try:
            assert repository.get_app_setting_json(con, "thresholds")["cpu_percent"] == 70.0
            assert repository.get_event(con, new_open)["is_open"] is True
        finally:
            con.close()

        reset = client.delete("/api/v1/thresholds")
        assert reset.status_code == 200, reset.text
        r = reset.json()
        assert r["ok"] is True and r["override"] is None
        assert r["effective"]["cpu_percent"] == 80.0
        assert r["effective"]["memory_percent"] == 90.0
        assert r["closed_events"] == 1
        con = connect(cfg.storage.path)
        try:
            assert repository.get_app_setting(con, "thresholds") is None
            assert repository.get_event(con, new_open)["end_reason"] == "manual"
        finally:
            con.close()
        health = client.get("/api/v1/health").json()
        assert health["thresholds"]["cpu_percent"] == 80.0


def test_threshold_api_auth_csrf_demo_and_locked(tmp_path: Any) -> None:
    demo_path = tmp_path / "demo-case"
    cfg = threshold_config(
        demo_path, **{"api.public_demo": "sample", "anomaly.cpu.threshold_pct": 70.0}
    )
    con = connect(cfg.storage.path)
    owner_values = values_from_anomaly(cfg.anomaly)
    owner_values["cpu_percent"] = 60.0
    repository.apply_thresholds_update(
        con,
        values_json=json.dumps(owner_values),
        updated_at_ms=1,
        close_static=False,
        now_ms=1,
    )
    con.close()

    with threshold_api(demo_path, cfg, auth_enabled=True, demo="sample") as (client, _app):
        for method, path, kwargs in [
            ("get", "/api/v1/thresholds", {}),
            ("put", "/api/v1/thresholds", {"json": {"values": {"cpu_percent": 65}}}),
            ("delete", "/api/v1/thresholds", {}),
            ("post", "/api/v1/thresholds/preview", {"json": {"values": {"cpu_percent": 65}}}),
        ]:
            assert_error(getattr(client, method)(path, **kwargs), 401, "unauthorized")

        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["thresholds"]["cpu_percent"] == 85.0  # demo fixed values

        login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        got = client.get("/api/v1/thresholds")
        assert got.status_code == 200
        assert got.json()["effective"]["cpu_percent"] == 60.0

        for method, path, kwargs in [
            ("put", "/api/v1/thresholds", {"json": {"values": {"cpu_percent": 65}}}),
            ("delete", "/api/v1/thresholds", {}),
            ("post", "/api/v1/thresholds/preview", {"json": {"values": {"cpu_percent": 65}}}),
        ]:
            assert_error(getattr(client, method)(path, **kwargs), 403, "forbidden")

        saved = client.put(
            "/api/v1/thresholds",
            json={"values": {"cpu_percent": 65}},
            headers={CSRF_HEADER: csrf},
        )
        assert saved.status_code == 200 and saved.json()["effective"]["cpu_percent"] == 65.0
        prev = client.post(
            "/api/v1/thresholds/preview",
            json={"values": {"cpu_percent": 64}, "window": "1h"},
            headers={CSRF_HEADER: csrf},
        )
        assert prev.status_code == 200
        reset = client.delete("/api/v1/thresholds", headers={CSRF_HEADER: csrf})
        assert reset.status_code == 200 and reset.json()["override"] is None
        assert client.get("/api/v1/health").json()["thresholds"]["cpu_percent"] == 70.0

    locked_path = tmp_path / "locked-case"
    locked_cfg = threshold_config(locked_path, **{"api.public_demo": "off"})
    with threshold_api(locked_path, locked_cfg, auth_enabled=True, demo="off") as (
        client, _app
    ):
        for method, path, kwargs in [
            ("get", "/api/v1/thresholds", {}),
            ("put", "/api/v1/thresholds", {"json": {"values": {"cpu_percent": 65}}}),
            ("delete", "/api/v1/thresholds", {}),
            ("post", "/api/v1/thresholds/preview", {"json": {"values": {"cpu_percent": 65}}}),
        ]:
            assert_error(getattr(client, method)(path, **kwargs), 401, "unauthorized")
        locked_health = client.get("/api/v1/health").json()
        assert locked_health == {"status": "ok", "app_version": locked_health["app_version"]}


def test_corrupt_saved_thresholds_are_ignored(tmp_path: Any) -> None:
    cfg = threshold_config(tmp_path)
    con = connect(cfg.storage.path)
    repository.set_app_setting(con, "thresholds", json.dumps({"cpu_percent": -1}), 1)
    con.close()
    with threshold_api(tmp_path, cfg) as (client, _app):
        body = client.get("/api/v1/thresholds").json()
        assert body["override"] is None
        assert body["effective"]["cpu_percent"] == 85.0
        health = client.get("/api/v1/health").json()
        assert health["thresholds"]["cpu_percent"] == 85.0
