"""Phase 2: webhook/email alert delivery, mute, history, and management API."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import urllib.error
from collections.abc import Iterator
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient

from resmon.alerts import (
    MAX_ATTEMPTS,
    AlertDeliveryError,
    AlertDispatcher,
    AlertsDisabledError,
    AlertService,
    AlertTestLimiter,
    ChannelNotConfiguredError,
    SmtpTransport,
    WebhookTransport,
    make_message,
    sanitize_transport_error,
)
from resmon.anomaly.detector import Detector
from resmon.api.app import create_app
from resmon.api.auth import CSRF_HEADER, AuthManager
from resmon.collector.metrics import Reading
from resmon.collector.runner import DatabaseSink
from resmon.config import ConfigError, load_config
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, connect, quick_check

PASSWORD = "owner-password-123"
SESSION_SECRET = "s" * 32
SECRET_URL = "https://hooks.example.test/services/TOPSECRET-WEBHOOK-TOKEN"
SECRET_PASSWORD = "SMTP-SECRET-PASSWORD-123"
BASE_MS = 1_800_000_000_000


class FakeTransport:
    """No network. Optional failures and a captured message list."""

    def __init__(self, *, fail_times: int = 0, error: BaseException | None = None) -> None:
        self.fail_times = fail_times
        self.error = error or RuntimeError("transport failure with " + SECRET_URL)
        self.calls = 0
        self.messages: list[Any] = []

    def send(self, message: Any) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        self.messages.append(message)


def make_alert_config(
    tmp_path: Any,
    *,
    alerts_enabled: bool = True,
    webhook_enabled: bool = True,
    email_enabled: bool = False,
    **overrides: Any,
) -> Any:
    cli: dict[str, Any] = {
        "storage.path": str(tmp_path / "resmon.db"),
        "logging.path": str(tmp_path / "resmon.log"),
        "alerts.enabled": alerts_enabled,
        "alerts.webhook.enabled": webhook_enabled,
        "alerts.email.enabled": email_enabled,
        "alerts.cooldown_minutes": 15,
        "alerts.min_severity": "warning",
        "alerts.notify_on_close": False,
        **overrides,
    }
    cfg, _warnings = load_config(tmp_path / "absent.toml", cli, environ={})
    return cfg


def make_service(
    cfg: Any,
    *,
    webhook: FakeTransport | None = None,
    email: FakeTransport | None = None,
    now: list[int] | None = None,
    environ: dict[str, str] | None = None,
) -> AlertService:
    clock = (lambda: now[0]) if now is not None else None
    return AlertService(
        cfg,
        environ=environ if environ is not None else {},
        clock=clock,
        webhook_transport=webhook,
        email_transport=email,
    )


def event_dict(
    event_id: int | None,
    *,
    metric: str = "cpu",
    severity: str = "warning",
    rule: str = "static_threshold",
    started: int = BASE_MS,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "rule": rule,
        "metric": metric,
        "severity": severity,
        "started_at_ms": started,
        "ended_at_ms": None,
        "peak_value": 95.0 if metric == "cpu" else 25 * 1024 * 1024,
        "threshold_value": 85.0 if metric == "cpu" else 20 * 1024 * 1024,
        "sample_count": 3,
    }


def seed_event(
    con: sqlite3.Connection,
    *,
    metric: str = "cpu",
    severity: str = "warning",
    started: int = BASE_MS,
    detail: dict[str, Any] | None = None,
) -> int:
    return repository.insert_event(
        con,
        rule="static_threshold",
        metric=metric,
        severity=severity,
        started_at_ms=started,
        peak_value=95.0 if metric == "cpu" else 25 * 1024 * 1024,
        threshold_value=85.0 if metric == "cpu" else 20 * 1024 * 1024,
        sample_count=3,
        detail=detail or {"rule": "static_threshold"},
    )


def close_seeded(con: sqlite3.Connection, event_id: int) -> None:
    with con:
        con.execute(
            "UPDATE anomaly_events SET ended_at_ms = started_at_ms + 1000 WHERE id = ?",
            (event_id,),
        )


def reading(ts_ms: int, cpu: float | None) -> Reading:
    return Reading(
        ts_ms=ts_ms,
        interval_ms=5000,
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


@contextlib.contextmanager
def alert_api(
    tmp_path: Any,
    cfg: Any,
    *,
    auth_enabled: bool = False,
    demo: str = "off",
    service: AlertService | None = None,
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
        from resmon.api.demo import DemoData

        demo_dir = tmp_path / "demo-root"
        demo_dir.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=demo_dir)
    app = create_app(cfg, auth=auth, demo=demo_obj, alerts=service)
    with TestClient(app, base_url="http://testserver") as client:
        yield client, app


def assert_error(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and body["error"]["code"] == code


# --------------------------------------------------------------------------- config / schema


def test_alert_config_defaults_toml_and_validation(tmp_path: Any) -> None:
    cfg, warnings = load_config(environ={})
    assert warnings == []
    assert cfg.alerts.enabled is False
    assert cfg.alerts.cooldown_minutes == 15
    assert cfg.alerts.min_severity == "warning"
    assert cfg.alerts.notify_on_close is False
    assert cfg.alerts.webhook.enabled is False
    assert cfg.alerts.webhook.kind == "generic"
    assert cfg.alerts.webhook.timeout_s == 5.0
    assert cfg.alerts.email.enabled is False
    assert cfg.alerts.email.port == 587
    assert cfg.alerts.email.to == []
    assert cfg.alerts.email.use_tls is True

    toml = tmp_path / "alerts.toml"
    toml.write_text(
        "[alerts]\n"
        "enabled = true\n"
        "cooldown_minutes = 20\n"
        "min_severity = \"critical\"\n"
        "notify_on_close = true\n"
        "[alerts.webhook]\n"
        "enabled = true\n"
        "kind = \"slack\"\n"
        "timeout_s = 3\n"
        "[alerts.email]\n"
        "enabled = true\n"
        "host = \"smtp.example.test\"\n"
        "port = 465\n"
        "username = \"alerts@example.test\"\n"
        "from = \"resmon@example.test\"\n"
        "to = [\"owner@example.test\", \"oncall@example.test\"]\n"
        "use_tls = false\n",
        encoding="utf-8",
    )
    cfg, warnings = load_config(toml, environ={})
    assert warnings == []
    assert cfg.alerts.enabled is True
    assert cfg.alerts.cooldown_minutes == 20
    assert cfg.alerts.min_severity == "critical"
    assert cfg.alerts.notify_on_close is True
    assert cfg.alerts.webhook.kind == "slack"
    assert cfg.alerts.webhook.timeout_s == 3.0
    assert cfg.alerts.email.mail_from == "resmon@example.test"
    assert cfg.alerts.email.to == ["owner@example.test", "oncall@example.test"]
    assert cfg.alerts.email.use_tls is False
    assert "RESMON_ALERT_WEBHOOK_URL" not in repr(cfg)

    for overrides, match in [
        ({"alerts.cooldown_minutes": -1}, "cooldown_minutes"),
        ({"alerts.min_severity": "info"}, "min_severity"),
        ({"alerts.webhook.kind": "teams"}, "webhook.kind"),
        ({"alerts.webhook.timeout_s": 0}, "timeout_s"),
        ({"alerts.email.port": 70000}, "email.port"),
        ({"alerts.email.to": [""]}, "email.to"),
    ]:
        with pytest.raises(ConfigError, match=match):
            load_config(tmp_path / "absent.toml", overrides, environ={})
    with pytest.raises(ConfigError, match="list of text"):
        load_config(tmp_path / "absent.toml", {"alerts.email.to": "not-a-list"}, environ={})


def test_schema_v4_migration_keeps_samples_and_events(tmp_path: Any) -> None:
    path = tmp_path / "v3.db"
    con = connect(path)
    repository.insert_sample(
        con,
        Reading(
            ts_ms=1234, interval_ms=5000, cpu_percent=42.0, mem_total_bytes=100,
            mem_used_bytes=40, mem_available_bytes=60, swap_used_bytes=0,
            disk_read_bps=1.0, disk_write_bps=2.0, disk_space_used_bytes=10,
            disk_space_total_bytes=20, net_sent_bps=3.0, net_recv_bps=4.0,
            is_gap=False, availability={"cpu": "ok"}, errors=[],
        ),
    )
    event_id = seed_event(con, started=1000)
    con.execute("DROP TABLE alert_deliveries")
    con.execute("DROP TABLE alert_state")
    con.execute("PRAGMA user_version = 3")
    con.commit()
    con.close()

    con = connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 5
        assert repository.table_counts(con)["samples"] == 1
        assert repository.get_event(con, event_id) is not None
        assert quick_check(con) == []
        assert repository.alert_delivery_counts(con)["total"] == 0
        assert repository.get_alert_state(con) == {"muted_until_ms": None, "updated_at_ms": None}
    finally:
        con.close()


# --------------------------------------------------------------------------- service / planning


def test_alerts_disabled_creates_no_transport_and_no_rows(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_alert_config(tmp_path, alerts_enabled=False, webhook_enabled=True)
    # Fail if a real transport is ever constructed while alerts are disabled.
    monkeypatch.setattr(
        "resmon.alerts.WebhookTransport",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("transport created")),
    )
    service = AlertService(cfg, environ={"RESMON_ALERT_WEBHOOK_URL": SECRET_URL})
    assert service.transports == {}
    con = connect(cfg.storage.path)
    try:
        payload = service.settings_payload(con)
        assert payload["enabled"] is False
        assert payload["channels"][0]["status"] == "disabled"
        event_id = seed_event(con)
        assert service.plan_event(con, event=event_dict(event_id), trigger="open") == []
        assert repository.alert_delivery_counts(con)["total"] == 0
        assert service.dispatch_due(con)["processed"] == 0
        with pytest.raises(AlertsDisabledError):
            service.send_test(con, "webhook")
    finally:
        con.close()


def test_channel_states_and_secrets_stay_out_of_payload(tmp_path: Any, caplog: Any) -> None:
    cfg = make_alert_config(
        tmp_path,
        email_enabled=True,
        **{
            "alerts.email.host": "smtp.example.test",
            "alerts.email.username": "alerts@example.test",
            "alerts.email.mail_from": "resmon@example.test",
            "alerts.email.to": ["owner@example.test"],
        },
    )
    # The "from" key is normalised from TOML; set the dataclass field directly through TOML.
    con = connect(cfg.storage.path)
    try:
        with caplog.at_level("WARNING"):
            missing = AlertService(cfg, environ={})
        assert "not configured" in caplog.text
        assert SECRET_URL not in caplog.text and SECRET_PASSWORD not in caplog.text
        assert "TOPSECRET" not in caplog.text
        payload = missing.settings_payload(con)
        by_name = {c["name"]: c for c in payload["channels"]}
        assert by_name["webhook"]["status"] == "not_configured"
        assert "RESMON_ALERT_WEBHOOK_URL" in by_name["webhook"]["reason"]
        assert by_name["email"]["status"] == "not_configured"
        assert "RESMON_SMTP_PASSWORD" in by_name["email"]["reason"]
        assert missing.transports == {}

        fake_webhook = FakeTransport()
        fake_email = FakeTransport()
        service = AlertService(
            cfg,
            environ={
                "RESMON_ALERT_WEBHOOK_URL": SECRET_URL,
                "RESMON_SMTP_PASSWORD": SECRET_PASSWORD,
            },
            webhook_transport=fake_webhook,
            email_transport=fake_email,
        )
        payload = service.settings_payload(con)
        text = json.dumps(payload)
        assert SECRET_URL not in text
        assert SECRET_PASSWORD not in text
        assert "TOPSECRET" not in text
        assert SECRET_URL not in repr(WebhookTransport(SECRET_URL))
        assert SECRET_PASSWORD not in repr(
            SmtpTransport(
                host="h", port=587, username="u", password=SECRET_PASSWORD,
                mail_from="a@b", to=["c@d"], use_tls=True,
            )
        )
    finally:
        con.close()


def test_open_escalation_close_and_min_severity(tmp_path: Any) -> None:
    cfg = make_alert_config(
        tmp_path,
        email_enabled=True,
        **{
            "alerts.notify_on_close": True,
            "alerts.email.host": "smtp.example.test",
            "alerts.email.mail_from": "resmon@example.test",
            "alerts.email.to": ["owner@example.test"],
        },
    )
    webhook = FakeTransport()
    email = FakeTransport()
    service = make_service(cfg, webhook=webhook, email=email)
    con = connect(cfg.storage.path)
    try:
        event_id = seed_event(con)
        ev = event_dict(event_id)
        assert len(service.plan_event(con, event=ev, trigger="open", now_ms=BASE_MS)) == 2
        # Duplicate planning of the same event/trigger/channel is ignored by the unique key.
        assert service.plan_event(con, event=ev, trigger="open", now_ms=BASE_MS) == []
        assert len(service.plan_event(con, event=ev, trigger="escalated", now_ms=BASE_MS + 1000)) == 2
        closed = {**ev, "ended_at_ms": BASE_MS + 5000, "end_reason": "cleared"}
        assert len(service.plan_event(con, event=closed, trigger="closed", now_ms=BASE_MS + 6000)) == 2
        assert repository.alert_delivery_counts(con) == {
            "pending": 6, "sent": 0, "failed": 0, "suppressed": 0, "total": 6,
        }
        result = service.dispatch_due(con, now_ms=BASE_MS + 7000)
        assert result == {"processed": 6, "sent": 6, "retried": 0, "failed": 0}
        assert len(webhook.messages) == 3 and len(email.messages) == 3
        generic = webhook.messages[0].payload
        assert set(generic) == {
            "event_id", "trigger", "rule", "metric", "severity", "started_at_ms",
            "ended_at_ms", "peak_value", "threshold_value", "sample_count", "message",
            "app_version",
        }
        assert generic["trigger"] == "open" and generic["event_id"] == event_id
        assert [m.payload["trigger"] for m in webhook.messages] == ["open", "escalated", "closed"]
        assert email.messages[0].subject == "[resmon] CPU warning (open)"
        assert "closed" in webhook.messages[2].message
    finally:
        con.close()

    critical_cfg = make_alert_config(tmp_path / "critical", **{"alerts.min_severity": "critical"})
    critical_service = make_service(critical_cfg, webhook=FakeTransport())
    con = connect(critical_cfg.storage.path)
    try:
        event_id = seed_event(con, severity="warning")
        assert critical_service.plan_event(con, event=event_dict(event_id), trigger="open") == []
        close_seeded(con, event_id)
        critical_id = seed_event(con, severity="critical", started=BASE_MS + 1000)
        assert len(
            critical_service.plan_event(
                con, event=event_dict(critical_id, severity="critical"), trigger="open"
            )
        ) == 1
    finally:
        con.close()


def test_detector_sink_queues_open_and_escalation_once(tmp_path: Any) -> None:
    cfg = make_alert_config(
        tmp_path,
        **{"anomaly.trigger_samples": 1, "alerts.cooldown_minutes": 0},
    )
    transport = FakeTransport()
    service = make_service(cfg, webhook=transport)
    con = connect(cfg.storage.path)
    try:
        sink = DatabaseSink(con, None, service)
        detector = Detector(cfg.anomaly, sink, platform="test")
        detector.process(reading(BASE_MS, 90.0))  # opens a warning CPU episode
        detector.process(reading(BASE_MS + 5000, 96.0))  # escalates to critical once
        detector.process(reading(BASE_MS + 10000, 97.0))  # still critical: no new row
        rows = repository.list_alert_deliveries(con, limit=20)
        triggers = sorted((r["trigger"], r["status"]) for r in rows)
        assert triggers == [("escalated", "pending"), ("open", "pending")]
        # Delivery happens only on the dispatcher path, never inside detector.process().
        assert transport.calls == 0
        service.dispatch_due(con, now_ms=BASE_MS + 11000)
        assert len(transport.messages) == 2
    finally:
        con.close()


def test_cooldown_mute_and_clear_change_delivery(tmp_path: Any) -> None:
    cfg = make_alert_config(tmp_path, **{"alerts.cooldown_minutes": 15})
    transport = FakeTransport()
    service = make_service(cfg, webhook=transport)
    con = connect(cfg.storage.path)
    try:
        first = seed_event(con, started=BASE_MS)
        service.plan_event(con, event=event_dict(first), trigger="open", now_ms=BASE_MS)
        service.dispatch_due(con, now_ms=BASE_MS)
        close_seeded(con, first)
        second = seed_event(con, started=BASE_MS + 300_000)
        service.plan_event(con, event=event_dict(second), trigger="open", now_ms=BASE_MS + 300_000)
        close_seeded(con, second)
        third_metric = seed_event(con, metric="disk_read", started=BASE_MS + 301_000)
        service.plan_event(
            con, event=event_dict(third_metric, metric="disk_read"), trigger="open",
            now_ms=BASE_MS + 301_000,
        )
        after = seed_event(con, started=BASE_MS + 16 * 60_000)
        service.plan_event(con, event=event_dict(after), trigger="open", now_ms=BASE_MS + 16 * 60_000)

        rows = repository.list_alert_deliveries(con, limit=20)
        suppressed = [r for r in rows if r["status"] == "suppressed"]
        assert len(suppressed) == 1
        assert suppressed[0]["reason"] == "cooldown" and suppressed[0]["event_id"] == second
        assert len([r for r in rows if r["status"] == "pending"]) == 2

        # Mute suppresses even a fresh metric/event and leaves a visible row.
        repository.set_alert_mute(con, muted_until_ms=BASE_MS + 50 * 60_000, updated_at_ms=BASE_MS)
        muted_event = seed_event(con, metric="memory", started=BASE_MS + 20 * 60_000)
        service.plan_event(
            con, event=event_dict(muted_event, metric="memory"), trigger="open",
            now_ms=BASE_MS + 20 * 60_000,
        )
        muted_rows = [
            r for r in repository.list_alert_deliveries(con, limit=50)
            if r["event_id"] == muted_event
        ]
        assert len(muted_rows) == 1
        assert muted_rows[0]["status"] == "suppressed" and muted_rows[0]["reason"] == "muted"
        assert service.settings_payload(con, now_ms=BASE_MS + 20 * 60_000)["mute"]["muted"] is True

        repository.set_alert_mute(con, muted_until_ms=None, updated_at_ms=BASE_MS + 21 * 60_000)
        assert service.settings_payload(con, now_ms=BASE_MS + 21 * 60_000)["mute"]["muted"] is False
        clear_event = seed_event(con, metric="net_sent", started=BASE_MS + 22 * 60_000)
        service.plan_event(
            con, event=event_dict(clear_event, metric="net_sent"), trigger="open",
            now_ms=BASE_MS + 22 * 60_000,
        )
        clear_row = repository.list_alert_deliveries(con, event_id=clear_event, limit=5)[0]
        assert clear_row["status"] == "pending"
    finally:
        con.close()


def test_retry_backoff_final_failure_and_successful_retry(tmp_path: Any) -> None:
    cfg = make_alert_config(tmp_path, **{"alerts.cooldown_minutes": 0})
    failing = FakeTransport(fail_times=99)
    service = make_service(cfg, webhook=failing)
    con = connect(cfg.storage.path)
    try:
        event_id = seed_event(con)
        service.plan_event(con, event=event_dict(event_id), trigger="open", now_ms=BASE_MS)
        result = service.dispatch_due(con, now_ms=BASE_MS)
        assert result["retried"] == 1 and failing.calls == 1
        row = repository.list_alert_deliveries(con)[0]
        assert row["status"] == "pending" and row["attempts"] == 1
        assert row["next_retry_at_ms"] == BASE_MS + 10_000
        assert SECRET_URL not in (row["last_error"] or "")
        assert "TOPSECRET" not in (row["last_error"] or "")

        # Not due yet: no extra call.
        assert service.dispatch_due(con, now_ms=BASE_MS + 9_999)["processed"] == 0
        expected_times = [BASE_MS + 10_000, BASE_MS + 70_000, BASE_MS + 370_000]
        for index, when in enumerate(expected_times, start=2):
            result = service.dispatch_due(con, now_ms=when)
            row = repository.list_alert_deliveries(con)[0]
            assert row["attempts"] == index
            if index < MAX_ATTEMPTS:
                assert result["processed"] == 1 and row["status"] == "pending"
            else:
                assert result["failed"] == 1 and row["status"] == "failed"
                assert row["next_retry_at_ms"] is None
                assert SECRET_URL not in (row["last_error"] or "")
        assert failing.calls == MAX_ATTEMPTS
        assert service.dispatch_due(con, now_ms=BASE_MS + 999_999)["processed"] == 0
    finally:
        con.close()

    retry_cfg = make_alert_config(tmp_path / "retry", **{"alerts.cooldown_minutes": 0})
    transport = FakeTransport(fail_times=1)
    retry_service = make_service(retry_cfg, webhook=transport)
    con = connect(retry_cfg.storage.path)
    try:
        event_id = seed_event(con)
        retry_service.plan_event(con, event=event_dict(event_id), trigger="open", now_ms=BASE_MS)
        retry_service.dispatch_due(con, now_ms=BASE_MS)
        retry_service.dispatch_due(con, now_ms=BASE_MS + 10_000)
        row = repository.list_alert_deliveries(con)[0]
        assert row["status"] == "sent" and row["attempts"] == 2
        assert row["sent_at_ms"] == BASE_MS + 10_000 and len(transport.messages) == 1
    finally:
        con.close()


def test_pending_rows_resume_after_restart_without_duplicates(tmp_path: Any) -> None:
    cfg = make_alert_config(tmp_path)
    con = connect(cfg.storage.path)
    event_id = seed_event(con)
    first = make_service(cfg, webhook=FakeTransport())
    assert len(first.plan_event(con, event=event_dict(event_id), trigger="open", now_ms=BASE_MS)) == 1
    con.close()

    transport = FakeTransport()
    restarted = make_service(cfg, webhook=transport)
    con = connect(cfg.storage.path)
    try:
        assert restarted.dispatch_due(con, now_ms=BASE_MS + 1000)["sent"] == 1
        assert len(transport.messages) == 1
        assert restarted.dispatch_due(con, now_ms=BASE_MS + 2000)["processed"] == 0
        # Replaying the same event/trigger does not create a duplicate row.
        assert restarted.plan_event(con, event=event_dict(event_id), trigger="open", now_ms=BASE_MS + 2000) == []
        assert len(repository.list_alert_deliveries(con)) == 1
    finally:
        con.close()


def test_test_message_and_transport_payloads(tmp_path: Any) -> None:
    cfg = make_alert_config(tmp_path)
    transport = FakeTransport()
    service = make_service(cfg, webhook=transport, now=[BASE_MS])
    con = connect(cfg.storage.path)
    try:
        delivery = service.send_test(con, "webhook")
        assert delivery["status"] == "sent" and delivery["trigger"] == "test"
        assert delivery["attempts"] == 1 and delivery["event_id"] is None
        assert transport.messages[-1].payload["trigger"] == "test"
        assert set(transport.messages[-1].payload) == {
            "event_id", "trigger", "rule", "metric", "severity", "started_at_ms",
            "ended_at_ms", "peak_value", "threshold_value", "sample_count", "message",
            "app_version",
        }
        # A second test row is allowed because event_id is NULL.
        assert service.send_test(con, "webhook")["status"] == "sent"
        with pytest.raises(ChannelNotConfiguredError):
            service.send_test(con, "email")
    finally:
        con.close()

    failing = FakeTransport(fail_times=1)
    fail_service = make_service(cfg, webhook=failing, now=[BASE_MS])
    con = connect(cfg.storage.path)
    try:
        with pytest.raises(AlertDeliveryError) as excinfo:
            fail_service.send_test(con, "webhook")
        assert SECRET_URL not in str(excinfo.value)
        assert "TOPSECRET" not in str(excinfo.value)
        failed = repository.list_alert_deliveries(con)[0]
        assert failed["status"] == "failed" and failed["attempts"] == 1
        assert SECRET_URL not in json.dumps(failed)
    finally:
        con.close()


def test_webhook_and_smtp_transports_use_stdlib_with_timeouts_and_safe_errors(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    # Webhook generic body and safe HTTP error (the exception message contains the secret URL).
    captured: list[dict[str, Any]] = []

    class FakeResponse:
        status = 204

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        captured.append({
            "url": request.full_url,
            "timeout": timeout,
            "data": json.loads(request.data.decode("utf-8")),
        })
        return FakeResponse()

    payload_message = make_message(
        "open", "webhook", event_dict(7), now_ms=BASE_MS
    )
    monkeypatch.setattr("resmon.alerts.urllib.request.urlopen", fake_urlopen)
    WebhookTransport(SECRET_URL, kind="generic", timeout_s=5).send(payload_message)
    assert captured[0]["timeout"] == 5.0
    assert captured[0]["data"]["trigger"] == "open" and captured[0]["data"]["event_id"] == 7

    WebhookTransport(SECRET_URL, kind="slack").send(payload_message)
    WebhookTransport(SECRET_URL, kind="discord").send(payload_message)
    assert captured[1]["data"] == {"text": payload_message.message}
    assert captured[2]["data"] == {"content": payload_message.message}

    def failing_urlopen(request: Any, timeout: float) -> None:
        raise urllib.error.URLError(SECRET_URL)

    monkeypatch.setattr("resmon.alerts.urllib.request.urlopen", failing_urlopen)
    with pytest.raises(Exception) as excinfo:
        WebhookTransport(SECRET_URL).send(payload_message)
    assert "TOPSECRET" not in str(excinfo.value)
    assert isinstance(sanitize_transport_error("webhook", excinfo.value), str)

    # SMTP: STARTTLS, login with env password, send_message, and no real network.
    smtp_calls: list[tuple[str, Any]] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            smtp_calls.append(("connect", (host, port, timeout)))

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def starttls(self, context: Any) -> None:
            smtp_calls.append(("starttls", context is not None))

        def login(self, username: str, password: str) -> None:
            smtp_calls.append(("login", (username, password)))

        def send_message(self, mail: Any) -> None:
            smtp_calls.append(("send", (mail["From"], mail["To"], mail["Subject"])))

    monkeypatch.setattr("resmon.alerts.smtplib.SMTP", FakeSMTP)
    SmtpTransport(
        host="smtp.example.test", port=587, username="user", password=SECRET_PASSWORD,
        mail_from="resmon@example.test", to=["owner@example.test"], use_tls=True,
    ).send(payload_message)
    assert smtp_calls[0] == ("connect", ("smtp.example.test", 587, 5.0))
    assert smtp_calls[1] == ("starttls", True)
    assert smtp_calls[2] == ("login", ("user", SECRET_PASSWORD))
    assert smtp_calls[3][0] == "send"
    assert smtp_calls[3][1][0] == "resmon@example.test"
    assert "owner@example.test" in smtp_calls[3][1][1]


def test_dispatcher_run_once_and_stop_without_collector(tmp_path: Any) -> None:
    cfg = make_alert_config(tmp_path, **{"alerts.cooldown_minutes": 0})
    transport = FakeTransport()
    service = make_service(cfg, webhook=transport)
    dispatcher = AlertDispatcher(service, poll_interval_s=0.01)
    assert dispatcher.name == "resmon-alerts"
    con = connect(cfg.storage.path)
    try:
        event_id = seed_event(con)
        service.plan_event(con, event=event_dict(event_id), trigger="open", now_ms=BASE_MS)
    finally:
        con.close()
    # The dispatcher has its own DB connection and is not the collector thread.
    result = dispatcher.run_once()
    assert result["sent"] == 1 and len(transport.messages) == 1
    dispatcher.start()
    dispatcher.stop()
    dispatcher.join(timeout=2)
    assert not dispatcher.is_alive()


# --------------------------------------------------------------------------- API and auth


def test_alert_api_open_mode_mute_test_history_and_secrets(tmp_path: Any) -> None:
    cfg = make_alert_config(
        tmp_path,
        **{
            "alerts.email.enabled": True,
            "alerts.email.host": "smtp.example.test",
            "alerts.email.mail_from": "resmon@example.test",
            "alerts.email.to": ["owner@example.test"],
        },
    )
    webhook = FakeTransport()
    email = FakeTransport()
    service = AlertService(
        cfg,
        environ={"RESMON_ALERT_WEBHOOK_URL": SECRET_URL, "RESMON_SMTP_PASSWORD": SECRET_PASSWORD},
        webhook_transport=webhook,
        email_transport=email,
        clock=lambda: BASE_MS,
    )
    with alert_api(tmp_path, cfg, service=service) as (client, _app):
        settings = client.get("/api/v1/alerts")
        assert settings.status_code == 200
        body = settings.json()
        text = settings.text
        assert body["enabled"] is True
        assert {c["name"]: c["status"] for c in body["channels"]} == {
            "webhook": "ready", "email": "ready",
        }
        assert body["mute"]["muted"] is False
        assert body["deliveries"]["total"] == 0
        assert SECRET_URL not in text and SECRET_PASSWORD not in text and "TOPSECRET" not in text

        mute = client.post("/api/v1/alerts/mute", json={"minutes": 60})
        assert mute.status_code == 200, mute.text
        assert mute.json()["ok"] is True
        assert mute.json()["mute"]["muted"] is True
        assert mute.json()["mute"]["muted_until_ms"] == BASE_MS + 60 * 60_000
        assert client.get("/api/v1/alerts").json()["mute"]["muted"] is True

        cleared = client.delete("/api/v1/alerts/mute")
        assert cleared.status_code == 200
        assert cleared.json()["mute"]["muted"] is False
        assert cleared.json()["mute"]["muted_until_ms"] is None

        bad = client.post("/api/v1/alerts/mute", json={})
        assert_error(bad, 400, "invalid_parameter")
        bad = client.post("/api/v1/alerts/mute", json={"minutes": 0})
        assert_error(bad, 400, "invalid_parameter")
        bad = client.post("/api/v1/alerts/mute", json={"minutes": 5, "until_ms": BASE_MS + 1})
        assert_error(bad, 400, "invalid_parameter")

        sent = client.post("/api/v1/alerts/test", json={"channel": "webhook"})
        assert sent.status_code == 200, sent.text
        assert sent.json()["ok"] is True
        assert sent.json()["delivery"]["status"] == "sent"
        history = client.get("/api/v1/alerts/deliveries").json()
        assert history["count"] == 1
        assert history["deliveries"][0]["trigger"] == "test"
        assert history["deliveries"][0]["channel"] == "webhook"
        assert SECRET_URL not in json.dumps(history)

        bad_channel = client.post("/api/v1/alerts/test", json={"channel": "sms"})
        assert_error(bad_channel, 400, "invalid_parameter")
        bad_json = client.post("/api/v1/alerts/test", content="{}", headers={"content-type": "text/plain"})
        assert_error(bad_json, 400, "invalid_request")

    # Deliveries limit cap and event filter.
    con = connect(cfg.storage.path)
    try:
        for _ in range(205):
            repository.insert_alert_delivery(
                con, event_id=None, trigger="test", channel="webhook", status="sent",
                attempts=1, created_at_ms=BASE_MS,
            )
        event_id = seed_event(con)
        repository.insert_alert_delivery(
            con, event_id=event_id, trigger="open", channel="webhook", status="pending",
            created_at_ms=BASE_MS + 100,
        )
    finally:
        con.close()
    with alert_api(tmp_path, cfg, service=service) as (client, _app):
        capped = client.get("/api/v1/alerts/deliveries?limit=500")
        assert capped.status_code == 200
        assert capped.json()["limit"] == 200 and capped.json()["count"] == 200
        filtered = client.get(f"/api/v1/alerts/deliveries?event_id={event_id}")
        assert filtered.json()["count"] == 1
        assert filtered.json()["deliveries"][0]["trigger"] == "open"


def test_alert_api_auth_owner_csrf_and_demo_locked(tmp_path: Any) -> None:
    cfg = make_alert_config(
        tmp_path,
        **{
            "api.public_demo": "sample",
        },
    )
    webhook = FakeTransport()
    service = make_service(cfg, webhook=webhook)
    with alert_api(tmp_path, cfg, auth_enabled=True, demo="sample", service=service) as (client, _app):
        # Demo guests cannot read or change alert management, even with GET.
        for method, path in [
            ("get", "/api/v1/alerts"),
            ("get", "/api/v1/alerts/deliveries"),
            ("post", "/api/v1/alerts/test"),
            ("post", "/api/v1/alerts/mute"),
            ("delete", "/api/v1/alerts/mute"),
        ]:
            response = getattr(client, method)(path)
            assert_error(response, 401, "unauthorized")

        login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        assert client.get("/api/v1/alerts").status_code == 200
        assert_error(
            client.post("/api/v1/alerts/mute", json={"minutes": 1}),
            403,
            "forbidden",
        )
        assert_error(
            client.post("/api/v1/alerts/test", json={"channel": "webhook"}),
            403,
            "forbidden",
        )
        assert_error(client.delete("/api/v1/alerts/mute"), 403, "forbidden")
        ok = client.post(
            "/api/v1/alerts/test", json={"channel": "webhook"}, headers={CSRF_HEADER: csrf}
        )
        assert ok.status_code == 200 and ok.json()["delivery"]["status"] == "sent"
        muted = client.post(
            "/api/v1/alerts/mute", json={"until_ms": BASE_MS + 1000}, headers={CSRF_HEADER: csrf}
        )
        assert muted.status_code == 200 and muted.json()["mute"]["muted"] is True
        cleared = client.delete("/api/v1/alerts/mute", headers={CSRF_HEADER: csrf})
        assert cleared.status_code == 200 and cleared.json()["mute"]["muted"] is False

    locked_cfg = make_alert_config(tmp_path / "locked")
    locked_service = make_service(locked_cfg, webhook=FakeTransport())
    with alert_api(tmp_path / "locked-api", locked_cfg, auth_enabled=True, demo="off",
                   service=locked_service) as (client, _app):
        for path in ("/api/v1/alerts", "/api/v1/alerts/deliveries"):
            assert_error(client.get(path), 401, "unauthorized")
        assert_error(client.post("/api/v1/alerts/mute", json={"minutes": 1}), 401, "unauthorized")


def test_alert_api_rate_limit_test_endpoint_and_failure_state(tmp_path: Any) -> None:
    now = [BASE_MS / 1000.0]
    cfg = make_alert_config(tmp_path)
    failing = FakeTransport(fail_times=1)
    service = make_service(cfg, webhook=failing, now=[BASE_MS])
    # Use the same clock as the service for deterministic rate-limit recovery.
    limiter = AlertTestLimiter(clock=lambda: now[0])
    con = connect(cfg.storage.path)
    con.close()
    auth = AuthManager(password=None)
    app = create_app(
        cfg, auth=auth, alerts=service, alert_test_limiter=limiter,
    )
    with TestClient(app, base_url="http://testserver") as client:
        failed = client.post("/api/v1/alerts/test", json={"channel": "webhook"})
        assert_error(failed, 502, "delivery_failed")
        assert SECRET_URL not in failed.text and "TOPSECRET" not in failed.text
        history = client.get("/api/v1/alerts/deliveries").json()["deliveries"]
        assert history[0]["status"] == "failed" and history[0]["last_error"]

        for _ in range(4):
            assert client.post("/api/v1/alerts/test", json={"channel": "webhook"}).status_code == 200
        blocked = client.post("/api/v1/alerts/test", json={"channel": "webhook"})
        assert_error(blocked, 429, "rate_limited")
        assert int(blocked.headers["retry-after"]) >= 1
        now[0] += 61
        assert client.post("/api/v1/alerts/test", json={"channel": "webhook"}).status_code == 200

    # Disabled alerts: test endpoint returns alerts_disabled, no outbound call.
    disabled_cfg = make_alert_config(tmp_path / "disabled", alerts_enabled=False)
    disabled_service = make_service(disabled_cfg, webhook=FakeTransport())
    with alert_api(tmp_path / "disabled-api", disabled_cfg, service=disabled_service) as (client, _app):
        body = client.get("/api/v1/alerts").json()
        assert body["enabled"] is False
        assert all(c["status"] == "disabled" for c in body["channels"])
        assert_error(
            client.post("/api/v1/alerts/test", json={"channel": "webhook"}),
            400,
            "alerts_disabled",
        )
        assert_error(
            client.post("/api/v1/alerts/test", json={}),
            400,
            "alerts_disabled",
        )
