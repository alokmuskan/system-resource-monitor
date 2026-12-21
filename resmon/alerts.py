"""Alert delivery outside the browser (v2 Phase 2).

Transports use only the Python standard library: ``urllib.request`` for webhooks and
``smtplib`` for email. Secrets come from environment variables only. The collector and
detector only plan delivery rows in SQLite; a separate dispatcher thread does the network
calls, so a slow endpoint never delays sampling.
"""

from __future__ import annotations

import json
import logging
import math
import os
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Protocol

from resmon import __version__
from resmon.config import Config
from resmon.storage import repository
from resmon.storage.db import connect

log = logging.getLogger("resmon.alerts")

CHANNELS: tuple[str, ...] = ("webhook", "email")
MAX_ATTEMPTS = 4  # first attempt plus 3 retries
RETRY_BACKOFF_S: tuple[int, ...] = (10, 60, 300)
SMTP_TIMEOUT_S = 5.0
ALERT_TEST_LIMIT = 5
ALERT_TEST_WINDOW_S = 60

METRIC_LABELS = {
    "cpu": "CPU",
    "memory": "MEMORY",
    "disk_read": "DISK READ",
    "disk_write": "DISK WRITE",
    "net_sent": "NET SENT",
    "net_recv": "NET RECV",
}
SEVERITY_RANK = {"warning": 1, "critical": 2}


# --------------------------------------------------------------------------------------
# Errors and helpers
# --------------------------------------------------------------------------------------


class AlertError(Exception):
    """Base error for alert management calls."""


class AlertsDisabledError(AlertError):
    """Alert delivery is off in configuration."""


class ChannelNotConfiguredError(AlertError):
    """The selected channel is disabled or missing its settings or secret."""


class AlertDeliveryError(AlertError):
    """A synchronous test message could not be sent."""

    def __init__(self, channel: str, delivery: dict[str, Any] | None, message: str) -> None:
        super().__init__(message)
        self.channel = channel
        self.delivery = delivery


class AlertTransportError(Exception):
    """Safe transport error whose text contains no URL, password, or host details."""


def sanitize_transport_error(channel: str, exc: BaseException) -> str:
    """Never include a raw exception message: it might contain a secret URL."""
    if isinstance(exc, AlertTransportError):
        return str(exc) or f"{channel} send failed"
    return f"{channel} send failed ({type(exc).__name__})"


def format_bytes(value: float | None) -> str:
    if value is None:
        return "n/a"
    size = float(value)
    if abs(size) < 1024.0:
        return f"{int(size)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024.0
        if abs(size) < 1024.0:
            return f"{size:.1f} {unit}"
    return f"{size / 1024.0:.1f} PiB"


def format_metric_value(metric: str | None, value: float | None) -> str:
    if value is None:
        return "n/a"
    if metric in ("cpu", "memory"):
        return f"{value:.1f} %"
    return f"{format_bytes(value)}/s"


def build_message(trigger: str, event: Mapping[str, Any]) -> str:
    if trigger == "test":
        return "resmon test alert: delivery is working."
    metric = event.get("metric")
    label = METRIC_LABELS.get(str(metric), str(metric or "METRIC"))
    severity = event.get("severity") or "warning"
    peak = format_metric_value(metric, event.get("peak_value"))
    limit = format_metric_value(metric, event.get("threshold_value"))
    if trigger == "open":
        return f"{label} {severity} opened: peak {peak}, limit {limit}"
    if trigger == "escalated":
        return f"{label} escalated to {severity}: peak {peak}, limit {limit}"
    if trigger == "closed":
        reason = event.get("end_reason") or "closed"
        return f"{label} {severity} closed ({reason}): peak {peak}, limit {limit}"
    return f"{label} {severity} alert: peak {peak}, limit {limit}"


def build_subject(trigger: str, event: Mapping[str, Any]) -> str:
    if trigger == "test":
        return "[resmon] test alert"
    metric = event.get("metric")
    label = METRIC_LABELS.get(str(metric), str(metric or "metric"))
    severity = event.get("severity") or "warning"
    return f"[resmon] {label} {severity} ({trigger})"


def _event_payload(trigger: str, event: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    started = event.get("started_at_ms")
    return {
        "event_id": event.get("event_id"),
        "trigger": trigger,
        "rule": event.get("rule"),
        "metric": event.get("metric"),
        "severity": event.get("severity"),
        "started_at_ms": now_ms if started is None and trigger == "test" else started,
        "ended_at_ms": event.get("ended_at_ms"),
        "peak_value": event.get("peak_value"),
        "threshold_value": event.get("threshold_value"),
        "sample_count": event.get("sample_count") or 0,
    }


@dataclass(frozen=True)
class AlertMessage:
    trigger: str
    channel: str
    event_id: int | None
    subject: str
    message: str
    payload: dict[str, Any]
    # (filename, MIME type, bytes); email attaches it. Only reports use it (v2 Phase 6).
    attachment: tuple[str, str, bytes] | None = None


def make_message(
    trigger: str, channel: str, event: Mapping[str, Any], *, now_ms: int
) -> AlertMessage:
    fields = _event_payload(trigger, event, now_ms)
    text = build_message(trigger, event)
    payload = {**fields, "message": text, "app_version": __version__}
    return AlertMessage(
        trigger=trigger,
        channel=channel,
        event_id=fields["event_id"],
        subject=build_subject(trigger, fields),
        message=text,
        payload=payload,
    )


# --------------------------------------------------------------------------------------
# Transports
# --------------------------------------------------------------------------------------


class AlertTransport(Protocol):
    def send(self, message: AlertMessage) -> None: ...


class WebhookTransport:
    """HTTP POST with JSON. The URL is a secret and is never logged or shown."""

    def __init__(self, url: str, *, kind: str = "generic", timeout_s: float = 5.0) -> None:
        self._url = url
        self.kind = kind
        self.timeout_s = float(timeout_s)

    def _body(self, message: AlertMessage) -> dict[str, Any]:
        if self.kind == "slack":
            return {"text": message.message}
        if self.kind == "discord":
            return {"content": message.message}
        return message.payload

    def send(self, message: AlertMessage) -> None:
        data = json.dumps(self._body(message), ensure_ascii=True).encode("utf-8")
        request = urllib.request.Request(
            self._url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"resmon/{__version__}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                status = getattr(response, "status", 200)
                if status >= 400:
                    raise AlertTransportError(f"webhook HTTP {status}")
        except AlertTransportError:
            raise
        except urllib.error.HTTPError as exc:
            raise AlertTransportError(f"webhook HTTP {exc.code}") from None
        except TimeoutError:
            raise AlertTransportError("webhook timed out") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise AlertTransportError("webhook timed out") from None
            raise AlertTransportError("webhook connection failed") from None
        except OSError:
            raise AlertTransportError("webhook connection failed") from None

    def __repr__(self) -> str:
        return f"WebhookTransport(kind={self.kind!r})"


class SmtpTransport:
    """SMTP email through ``smtplib``. The password is never logged or shown."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str | None,
        mail_from: str,
        to: list[str],
        use_tls: bool,
        timeout_s: float = SMTP_TIMEOUT_S,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._username = username
        self._password = password or ""
        self._from = mail_from
        self._to = list(to)
        self._use_tls = bool(use_tls)
        self._timeout_s = float(timeout_s)

    def send(self, message: AlertMessage) -> None:
        mail = EmailMessage()
        mail["Subject"] = message.subject
        mail["From"] = self._from
        mail["To"] = ", ".join(self._to)
        mail.set_content(message.message)
        if message.attachment is not None:
            name, mime, data = message.attachment
            maintype, _, subtype = mime.partition("/")
            mail.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        try:
            if self._use_tls and self._port == 465:
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    self._host, self._port, timeout=self._timeout_s,
                    context=ssl.create_default_context(),
                )
            else:
                server = smtplib.SMTP(self._host, self._port, timeout=self._timeout_s)
            with server:
                if self._use_tls and self._port != 465:
                    server.starttls(context=ssl.create_default_context())
                if self._username:
                    server.login(self._username, self._password)
                server.send_message(mail)
        except AlertTransportError:
            raise
        except smtplib.SMTPException as exc:
            raise AlertTransportError(f"SMTP error ({type(exc).__name__})") from None
        except TimeoutError:
            raise AlertTransportError("SMTP timed out") from None
        except OSError:
            raise AlertTransportError("SMTP connection failed") from None

    def __repr__(self) -> str:
        return f"SmtpTransport(host={self._host!r}, port={self._port})"


# --------------------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------------------


class AlertTestLimiter:
    """In-memory sliding-window limiter for the test-message endpoint."""

    def __init__(
        self,
        *,
        limit: int = ALERT_TEST_LIMIT,
        window_s: float = ALERT_TEST_WINDOW_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock or time.time
        self._events: dict[str, list[float]] = {}

    def retry_after(self, key: str) -> int:
        now = self._clock()
        recent = [t for t in self._events.get(key, []) if now - t < self.window_s]
        if recent:
            self._events[key] = recent
        else:
            self._events.pop(key, None)
        if len(recent) < self.limit:
            return 0
        return max(1, math.ceil(self.window_s - (now - recent[0])))

    def record(self, key: str) -> None:
        now = self._clock()
        recent = [t for t in self._events.get(key, []) if now - t < self.window_s]
        recent.append(now)
        self._events[key] = recent


def _valid_webhook_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class AlertService:
    """Plans delivery rows, sends test messages, and dispatches due rows."""

    def __init__(
        self,
        config: Config,
        *,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], int] | None = None,
        webhook_transport: AlertTransport | None = None,
        email_transport: AlertTransport | None = None,
        wake: threading.Event | None = None,
        db_path: str | None = None,
    ) -> None:
        self.config = config
        self.db_path = db_path or config.storage.path
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._wake = wake
        env = os.environ if environ is None else environ
        alert_config = config.alerts
        self.transports: dict[str, AlertTransport] = {}

        webhook_url = env.get("RESMON_ALERT_WEBHOOK_URL") or None
        smtp_password = env.get("RESMON_SMTP_PASSWORD") or None

        webhook = alert_config.webhook
        webhook_configured = False
        webhook_reason: str | None = None
        if not webhook.enabled:
            pass
        elif webhook_transport is not None:
            webhook_configured = True  # injected transport for tests
        elif not webhook_url:
            webhook_reason = "RESMON_ALERT_WEBHOOK_URL is not set"
        elif not _valid_webhook_url(webhook_url):
            webhook_reason = "RESMON_ALERT_WEBHOOK_URL must be an http or https URL"
        else:
            webhook_configured = True

        email = alert_config.email
        email_configured = False
        email_reason: str | None = None
        if not email.enabled:
            pass
        elif email_transport is not None:
            email_configured = True  # injected transport for tests
        else:
            missing: list[str] = []
            if not email.host.strip():
                missing.append("host")
            if not email.mail_from.strip():
                missing.append("from")
            if not email.to:
                missing.append("to")
            if email.username.strip() and not smtp_password:
                missing.append("RESMON_SMTP_PASSWORD")
            if missing:
                email_reason = "missing " + ", ".join(missing)
            else:
                email_configured = True

        alerts_enabled = bool(alert_config.enabled)

        def status(channel_enabled: bool, configured: bool) -> str:
            if not alerts_enabled or not channel_enabled:
                return "disabled"
            return "ready" if configured else "not_configured"

        webhook_state: dict[str, Any] = {
            "name": "webhook",
            "enabled": bool(webhook.enabled),
            "configured": webhook_configured,
            "status": status(webhook.enabled, webhook_configured),
            "kind": webhook.kind,
            "timeout_s": webhook.timeout_s,
        }
        if webhook_reason:
            webhook_state["reason"] = webhook_reason
        email_state: dict[str, Any] = {
            "name": "email",
            "enabled": bool(email.enabled),
            "configured": email_configured,
            "status": status(email.enabled, email_configured),
            "host": email.host,
            "port": email.port,
            "username": email.username,
            "from": email.mail_from,
            "to": list(email.to),
            "use_tls": bool(email.use_tls),
        }
        if email_reason:
            email_state["reason"] = email_reason
        self._channels: dict[str, dict[str, Any]] = {
            "webhook": webhook_state,
            "email": email_state,
        }

        if alerts_enabled:
            if webhook_state["status"] == "ready":
                self.transports["webhook"] = (
                    webhook_transport if webhook_transport is not None
                    else WebhookTransport(
                        str(webhook_url), kind=webhook.kind, timeout_s=webhook.timeout_s
                    )
                )
            if email_state["status"] == "ready":
                self.transports["email"] = (
                    email_transport if email_transport is not None
                    else SmtpTransport(
                        host=email.host,
                        port=email.port,
                        username=email.username,
                        password=smtp_password,
                        mail_from=email.mail_from,
                        to=list(email.to),
                        use_tls=email.use_tls,
                    )
                )
            for state in self._channels.values():
                if state["enabled"] and not state["configured"]:
                    log.warning(
                        "alert channel %s is enabled but not configured: %s",
                        state["name"], state.get("reason", "missing settings"),
                    )

    def now_ms(self) -> int:
        return int(self._clock())

    def ready_channels(self) -> list[str]:
        return [name for name in CHANNELS if name in self.transports]

    def attach_wake(self, wake: threading.Event) -> None:
        self._wake = wake

    def wake(self) -> None:
        if self._wake is not None:
            self._wake.set()

    # ------------------------------------------------------------------ payloads
    def settings_payload(self, con: Any, *, now_ms: int | None = None) -> dict[str, Any]:
        now = self.now_ms() if now_ms is None else now_ms
        state = repository.get_alert_state(con)
        muted_until = state["muted_until_ms"]
        muted = muted_until is not None and muted_until > now
        channels = []
        for name in CHANNELS:
            item = dict(self._channels[name])
            if "to" in item:
                item["to"] = list(item["to"])
            channels.append(item)
        return {
            "enabled": bool(self.config.alerts.enabled),
            "cooldown_minutes": self.config.alerts.cooldown_minutes,
            "min_severity": self.config.alerts.min_severity,
            "notify_on_close": bool(self.config.alerts.notify_on_close),
            "channels": channels,
            "mute": {
                "muted": muted,
                "muted_until_ms": muted_until,
                "updated_at_ms": state["updated_at_ms"],
            },
            "deliveries": repository.alert_delivery_counts(con),
            "retry": {
                "max_attempts": MAX_ATTEMPTS,
                "backoff_s": list(RETRY_BACKOFF_S),
            },
        }

    # ------------------------------------------------------------------ planning
    def plan_event(
        self,
        con: Any,
        *,
        event: Mapping[str, Any],
        trigger: str,
        now_ms: int | None = None,
    ) -> list[int]:
        """Create delivery rows for one event trigger. No network call happens here."""
        if not self.config.alerts.enabled:
            return []
        if trigger not in ("open", "escalated", "closed"):
            return []
        if trigger == "closed" and not self.config.alerts.notify_on_close:
            return []
        severity = str(event.get("severity") or "warning")
        if SEVERITY_RANK.get(severity, 0) < SEVERITY_RANK.get(
            self.config.alerts.min_severity, 1
        ):
            return []
        ready = [name for name in CHANNELS if name in self.transports]
        if not ready:
            return []
        now = self.now_ms() if now_ms is None else now_ms
        state = repository.get_alert_state(con)
        muted_until = state["muted_until_ms"]
        muted = muted_until is not None and muted_until > now
        cooldown_ms = self.config.alerts.cooldown_minutes * 60_000
        event_id = event.get("event_id")
        created: list[int] = []
        has_pending = False
        for channel in ready:
            status = "pending"
            reason: str | None = None
            if muted:
                status = "suppressed"
                reason = "muted"
            elif (
                trigger == "open"
                and cooldown_ms > 0
                and event_id is not None
                and repository.recent_delivery_in_cooldown(
                    con,
                    channel=channel,
                    rule=str(event.get("rule") or ""),
                    metric=str(event.get("metric") or ""),
                    since_ms=now - cooldown_ms,
                )
            ):
                status = "suppressed"
                reason = "cooldown"
            delivery_id = repository.insert_alert_delivery(
                con,
                event_id=None if event_id is None else int(event_id),
                trigger=trigger,
                channel=channel,
                status=status,
                reason=reason,
                created_at_ms=now,
            )
            if delivery_id is not None:
                created.append(delivery_id)
                if status == "pending":
                    has_pending = True
        if has_pending:
            self.wake()
        return created

    # ------------------------------------------------------------------ dispatch
    def _message_for_delivery(self, con: Any, row: Mapping[str, Any]) -> AlertMessage:
        trigger = str(row["trigger"])
        channel = str(row["channel"])
        if trigger == "test":
            event: dict[str, Any] = {
                "event_id": None,
                "rule": None,
                "metric": None,
                "severity": None,
                "started_at_ms": row["created_at_ms"],
                "ended_at_ms": None,
                "peak_value": None,
                "threshold_value": None,
                "sample_count": 0,
            }
        else:
            event_id = row.get("event_id")
            db_event = repository.get_event(con, int(event_id)) if event_id is not None else None
            if db_event is None:
                event = {
                    "event_id": event_id,
                    "rule": row.get("rule"),
                    "metric": row.get("metric"),
                    "severity": None,
                    "started_at_ms": row["created_at_ms"],
                    "ended_at_ms": None,
                    "peak_value": None,
                    "threshold_value": None,
                    "sample_count": 0,
                }
            else:
                event = {
                    "event_id": db_event["id"],
                    "rule": db_event["rule"],
                    "metric": db_event["metric"],
                    "severity": db_event["severity"],
                    "started_at_ms": db_event["started_at_ms"],
                    "ended_at_ms": db_event["ended_at_ms"],
                    "peak_value": db_event["peak_value"],
                    "threshold_value": db_event["threshold_value"],
                    "sample_count": db_event["sample_count"],
                    "end_reason": db_event.get("end_reason"),
                }
        return make_message(trigger, channel, event, now_ms=int(row["created_at_ms"]))

    def dispatch_due(
        self,
        con: Any,
        *,
        now_ms: int | None = None,
        limit: int = 20,
    ) -> dict[str, int]:
        """Send due pending rows. Network calls happen outside any write transaction."""
        result = {"processed": 0, "sent": 0, "retried": 0, "failed": 0}
        if not self.config.alerts.enabled:
            return result
        now = self.now_ms() if now_ms is None else now_ms
        rows = repository.due_alert_deliveries(con, now_ms=now, limit=limit)
        for row in rows:
            channel = str(row["channel"])
            attempts = int(row["attempts"]) + 1
            transport = self.transports.get(channel)
            status = "pending"
            last_error: str | None = None
            sent_at_ms: int | None = None
            next_retry_at_ms: int | None = None
            if transport is None:
                status = "failed"
                last_error = "channel is not configured"
            else:
                message = self._message_for_delivery(con, row)
                try:
                    transport.send(message)
                except Exception as exc:  # noqa: BLE001 - never let one delivery stop the dispatcher
                    last_error = sanitize_transport_error(channel, exc)
                    if attempts >= MAX_ATTEMPTS:
                        status = "failed"
                    else:
                        status = "pending"
                        backoff = RETRY_BACKOFF_S[min(attempts - 1, len(RETRY_BACKOFF_S) - 1)]
                        next_retry_at_ms = now + backoff * 1000
                else:
                    status = "sent"
                    sent_at_ms = now
            repository.update_alert_delivery(
                con,
                int(row["id"]),
                status=status,
                attempts=attempts,
                last_error=last_error,
                sent_at_ms=sent_at_ms,
                next_retry_at_ms=next_retry_at_ms,
            )
            result["processed"] += 1
            if status == "sent":
                result["sent"] += 1
            elif status == "failed":
                result["failed"] += 1
            else:
                result["retried"] += 1
        return result

    def send_test(
        self, con: Any, channel: str, *, now_ms: int | None = None
    ) -> dict[str, Any]:
        """Send one test message synchronously and record its delivery row."""
        if not self.config.alerts.enabled:
            raise AlertsDisabledError("alerts are disabled")
        if channel not in CHANNELS or channel not in self.transports:
            raise ChannelNotConfiguredError(f"{channel} channel is not configured")
        now = self.now_ms() if now_ms is None else now_ms
        message = make_message(
            "test",
            channel,
            {"started_at_ms": now},
            now_ms=now,
        )
        error: str | None = None
        try:
            self.transports[channel].send(message)
        except Exception as exc:  # noqa: BLE001 - return a safe failure for any transport error
            error = sanitize_transport_error(channel, exc)
        # Insert the final row after the send: the dispatcher never sees a pending test row
        # that is already being sent synchronously by this API request.
        delivery_id = repository.insert_alert_delivery(
            con,
            event_id=None,
            trigger="test",
            channel=channel,
            status="sent" if error is None else "failed",
            attempts=1,
            last_error=error,
            created_at_ms=now,
            sent_at_ms=now if error is None else None,
        )
        assert delivery_id is not None  # event_id NULL is not covered by the unique index
        delivery = repository.get_alert_delivery(con, delivery_id)
        assert delivery is not None
        if error is not None:
            raise AlertDeliveryError(
                channel, delivery, f"could not send test message to {channel}: {error}"
            )
        return delivery


    def send_report(
        self, channel: str, *, subject: str, text: str, html_doc: str, filename: str,
        from_ms: int, to_ms: int,
    ) -> None:
        """Send one HTML report now (``resmon report --deliver``); no delivery row is written.

        Email attaches the file. A ``generic`` webhook gets the HTML in its JSON payload; Slack
        and Discord webhooks get only the text summary, because their incoming webhooks take no
        file. Raises :class:`AlertError` subclasses with a safe message.
        """
        if not self.config.alerts.enabled:
            raise AlertsDisabledError("alerts are disabled; set [alerts] enabled = true")
        if channel not in CHANNELS or channel not in self.transports:
            state = self._channels.get(channel, {})
            reason = state.get("reason") or f"{channel} channel is not enabled"
            raise ChannelNotConfiguredError(f"{channel} channel is not ready: {reason}")
        payload = {
            "trigger": "report",
            "message": text,
            "from_ms": from_ms,
            "to_ms": to_ms,
            "filename": filename,
            "report_html": html_doc,
            "app_version": __version__,
        }
        message = AlertMessage(
            trigger="report", channel=channel, event_id=None, subject=subject, message=text,
            payload=payload,
            attachment=(filename, "text/html", html_doc.encode("utf-8")),
        )
        try:
            self.transports[channel].send(message)
        except Exception as exc:  # noqa: BLE001 - a safe message for any transport error
            raise AlertDeliveryError(
                channel, None, f"could not send report to {channel}: "
                f"{sanitize_transport_error(channel, exc)}"
            ) from None


# --------------------------------------------------------------------------------------
# Background dispatcher
# --------------------------------------------------------------------------------------


class AlertDispatcher(threading.Thread):
    """Separate thread that takes due delivery rows and calls transports."""

    def __init__(
        self,
        service: AlertService,
        *,
        poll_interval_s: float = 1.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__(name="resmon-alerts", daemon=True)
        self.service = service
        self.poll_interval_s = poll_interval_s
        self._stop = stop_event or threading.Event()
        self._wake = threading.Event()
        service.attach_wake(self._wake)

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run_once(self) -> dict[str, int]:
        con = connect(self.service.db_path)
        try:
            return self.service.dispatch_due(con)
        finally:
            con.close()

    def run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.run_once()
            except Exception:
                log.exception("alert dispatcher error")
            self._wake.wait(self.poll_interval_s)
