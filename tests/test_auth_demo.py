"""Phase 1: owner login, signed sessions, CSRF, and public sample demo mode."""

from __future__ import annotations

import contextlib
import socket
import time
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import make_config
from fastapi.testclient import TestClient

from resmon.api.app import create_app
from resmon.api.auth import (
    CSRF_HEADER,
    SESSION_COOKIE,
    AuthConfigError,
    AuthManager,
)
from resmon.api.demo import DemoData
from resmon.collector.metrics import Reading
from resmon.config import ConfigError, load_config
from resmon.storage import repository
from resmon.storage.db import connect

GIB = 1024**3
PASSWORD = "owner-password-123"
SECRET = "s" * 32
REAL_CPU = 77.7
REAL_MARKER = "REAL-HOST-ONLY-EVENT-MARKER"


def make_auth(
    *,
    enabled: bool = True,
    password: str | None = PASSWORD,
    secret: str | None = SECRET,
    clock: Any = None,
) -> AuthManager:
    return AuthManager(
        password=password if enabled else None,
        session_secret=secret if enabled else None,
        iterations=1000,
        clock=clock,
    )


def seed_real_db(cfg: Any) -> None:
    con = connect(cfg.storage.path)
    try:
        now = int(time.time() * 1000)
        repository.insert_sample(
            con,
            Reading(
                ts_ms=now - 1000,
                interval_ms=5000,
                cpu_percent=REAL_CPU,
                mem_total_bytes=16 * GIB,
                mem_used_bytes=4 * GIB,
                mem_available_bytes=12 * GIB,
                swap_used_bytes=0,
                disk_read_bps=10.0,
                disk_write_bps=None,
                disk_space_used_bytes=GIB,
                disk_space_total_bytes=2 * GIB,
                net_sent_bps=1.0,
                net_recv_bps=2.0,
                is_gap=False,
                availability={
                    "cpu": "ok",
                    "memory": "ok",
                    "disk_io": "ok",
                    "disk_space": "ok",
                    "network": "ok",
                },
                errors=[],
            ),
        )
        con.commit()
        repository.insert_event(
            con,
            rule="static_threshold",
            metric="cpu",
            severity="warning",
            started_at_ms=now - 30 * 60_000,
            peak_value=90.0,
            threshold_value=85.0,
            sample_count=5,
            detail={"rule": "static_threshold", "note": REAL_MARKER},
        )
    finally:
        con.close()


@contextlib.contextmanager
def api_client(
    tmp_path: Any,
    *,
    auth_enabled: bool = True,
    demo: str = "off",
    seed: bool = True,
    auth: AuthManager | None = None,
    base_url: str = "http://testserver",
) -> Iterator[tuple[TestClient, Any, Any]]:
    cfg = make_config(tmp_path, **{"api.public_demo": demo})
    if seed:
        seed_real_db(cfg)
    auth_obj = auth if auth is not None else make_auth(enabled=auth_enabled)
    demo_obj = None
    if auth_enabled and demo == "sample":
        demo_dir = tmp_path / "demo-root"
        demo_dir.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=demo_dir)
    app = create_app(cfg, auth=auth_obj, demo=demo_obj)
    with TestClient(app, base_url=base_url) as client:
        yield client, cfg, app


def assert_error(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and body["error"]["code"] == code
    assert "message" in body["error"]


# --------------------------------------------------------------------------- config / manager


def test_public_demo_config_default_env_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = load_config(environ={})
    assert cfg.api.public_demo == "off"
    cfg, _ = load_config(environ={"RESMON_PUBLIC_DEMO": "sample"})
    assert cfg.api.public_demo == "sample"
    with pytest.raises(ConfigError, match="api.public_demo"):
        load_config(environ={"RESMON_PUBLIC_DEMO": "live"})


def test_auth_manager_validation() -> None:
    assert not make_auth(enabled=False).enabled
    with pytest.raises(AuthConfigError, match="RESMON_AUTH_PASSWORD"):
        make_auth(password="short")
    with pytest.raises(AuthConfigError, match="RESMON_SESSION_SECRET"):
        make_auth(secret="too-short")


def test_auth_manager_sessions_expire_and_tamper_is_rejected() -> None:
    now = [1000.0]
    auth = AuthManager(
        password=PASSWORD,
        session_secret=SECRET,
        iterations=1000,
        clock=lambda: now[0],
        ttl_s=10,
    )
    assert auth.verify_password(PASSWORD)
    assert not auth.verify_password("wrong")
    cookie, csrf, max_age = auth.create_session()
    assert max_age == 10
    session = auth.session_for_cookie(cookie)
    assert session is not None and session["csrf"] == csrf
    assert auth.csrf_matches(cookie, csrf)
    assert not auth.csrf_matches(cookie, "wrong")
    assert not auth.csrf_matches(cookie + "x", csrf)

    tampered = cookie[:-1] + ("0" if cookie[-1] != "0" else "1")
    assert auth.session_for_cookie(tampered) is None

    now[0] += 11
    assert auth.session_for_cookie(cookie) is None


def test_auth_manager_from_env_disabled_without_password() -> None:
    auth = AuthManager.from_env({})
    assert not auth.enabled


# --------------------------------------------------------------------------- locked mode


def test_locked_mode_hides_dashboard_and_api(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=True, demo="off") as (client, _cfg, _app):
        assert client.get("/").status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/login").status_code == 200
        assert "Sign in" in client.get("/login").text
        assert client.get("/static/login.js").status_code == 200

        dash = client.get("/dashboard", follow_redirects=False)
        assert dash.status_code == 302
        assert dash.headers["location"] == "/login?next=/dashboard"

        session = client.get("/api/v1/auth/session").json()
        assert session["mode"] == "locked"
        assert session["authenticated"] is False
        assert session["auth_enabled"] is True
        assert session["demo_enabled"] is False
        assert session["csrf_token"] is None

        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert set(health.json()) == {"status", "app_version"}

        protected = [
            "/api/v1/system",
            "/api/v1/samples/latest",
            "/api/v1/samples",
            "/api/v1/events",
            "/api/v1/events/1",
            "/api/v1/summary",
            "/api/v1/processes",
            "/api/v1/cores",
            "/api/v1/export?from=1000&to=2000&format=csv",
        ]
        for path in protected:
            assert_error(client.get(path), 401, "unauthorized")

        assert_error(client.get("/openapi.json"), 401, "unauthorized")
        docs = client.get("/api/docs", follow_redirects=False)
        assert docs.status_code == 303
        assert docs.headers["location"] == "/login?next=/api/docs"


# --------------------------------------------------------------------------- owner login


def test_login_logout_and_csrf_flow(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=True, demo="off") as (client, _cfg, _app):
        assert_error(
            client.post("/api/v1/auth/login", data={"password": PASSWORD}),
            400,
            "invalid_request",
        )
        assert_error(
            client.post("/api/v1/auth/login", json={"password": "wrong-password"}),
            401,
            "unauthorized",
        )

        login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        body = login.json()
        assert body["ok"] and body["mode"] == "owner"
        csrf = body["csrf_token"]
        cookie_header = login.headers["set-cookie"].lower()
        assert "httponly" in cookie_header and "samesite=lax" in cookie_header
        assert "path=/" in cookie_header and "max-age=604800" in cookie_header
        assert "secure" not in cookie_header

        session = client.get("/api/v1/auth/session").json()
        assert session["mode"] == "owner" and session["authenticated"] is True
        assert session["csrf_token"] == csrf

        assert client.get("/dashboard", follow_redirects=False).status_code == 200
        assert client.get("/api/docs", follow_redirects=False).status_code == 200
        assert client.get("/openapi.json").status_code == 200
        latest = client.get("/api/v1/samples/latest").json()
        assert latest["cpu_percent"] == REAL_CPU
        assert client.get("/api/v1/system").json()["host"] != "demo-node"

        assert_error(client.post("/api/v1/auth/logout"), 403, "forbidden")
        assert_error(
            client.post("/api/v1/auth/logout", headers={CSRF_HEADER: "wrong"}),
            403,
            "forbidden",
        )
        logout = client.post("/api/v1/auth/logout", headers={CSRF_HEADER: csrf})
        assert logout.status_code == 200 and logout.json() == {"ok": True}
        assert SESSION_COOKIE not in client.cookies
        assert client.get("/api/v1/auth/session").json()["mode"] == "locked"
        assert_error(client.get("/api/v1/samples/latest"), 401, "unauthorized")


def test_login_rotates_session_and_secure_cookie_over_https(tmp_path: Any) -> None:
    with api_client(
        tmp_path, auth_enabled=True, demo="off", base_url="https://testserver"
    ) as (client, _cfg, _app):
        first = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert first.status_code == 200
        assert "secure" in first.headers["set-cookie"].lower()
        old_cookie = client.cookies.get(SESSION_COOKIE)
        assert old_cookie

        second = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert second.status_code == 200
        new_cookie = client.cookies.get(SESSION_COOKIE)
        assert new_cookie and new_cookie != old_cookie

        client.cookies.set(SESSION_COOKIE, old_cookie)
        assert client.get("/api/v1/auth/session").json()["mode"] == "locked"
        client.cookies.set(SESSION_COOKIE, new_cookie)
        assert client.get("/api/v1/auth/session").json()["mode"] == "owner"


def test_login_rate_limit_and_recovery(tmp_path: Any) -> None:
    now = [1000.0]
    auth = make_auth(clock=lambda: now[0])
    with api_client(tmp_path, auth_enabled=True, demo="off", auth=auth) as (client, _cfg, _app):
        for _ in range(10):
            assert client.post(
                "/api/v1/auth/login", json={"password": "wrong-password"}
            ).status_code == 401
        blocked = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert_error(blocked, 429, "rate_limited")
        assert int(blocked.headers["retry-after"]) >= 1
        assert client.get("/api/v1/auth/session").json()["mode"] == "locked"

        now[0] += 61
        ok = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert ok.status_code == 200 and ok.json()["mode"] == "owner"


def test_tampered_cookie_is_rejected(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=True, demo="off") as (client, _cfg, _app):
        login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        cookie = client.cookies.get(SESSION_COOKIE)
        assert cookie and login.status_code == 200
        replacement = "1" if cookie[-1] != "1" else "0"
        client.cookies.set(SESSION_COOKIE, cookie[:-1] + replacement)
        assert client.get("/api/v1/auth/session").json()["mode"] == "locked"
        assert_error(client.get("/api/v1/samples/latest"), 401, "unauthorized")


# --------------------------------------------------------------------------- demo mode


def test_demo_guest_gets_only_sample_data(tmp_path: Any) -> None:
    real_host = socket.gethostname()
    with api_client(tmp_path, auth_enabled=True, demo="sample") as (client, cfg, _app):
        assert client.get("/").status_code == 200
        assert client.get("/docs").status_code == 200
        assert client.get("/dashboard", follow_redirects=False).status_code == 200
        login_page = client.get("/login")
        assert login_page.status_code == 200 and "Sign in" in login_page.text

        session = client.get("/api/v1/auth/session").json()
        assert session["mode"] == "demo"
        assert session["authenticated"] is False
        assert session["demo_enabled"] is True

        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["collector"]["state"] == "running"
        assert health.json()["storage"]["sample_rows"] > 100

        system = client.get("/api/v1/system").json()
        assert system["host"] == "demo-node" and system["demo"] is True
        assert system["processes_enabled"] is True
        assert system["monitored_disk_space_path"] != cfg.effective_disk_space_path

        latest = client.get("/api/v1/samples/latest").json()
        assert latest["cpu_percent"] != REAL_CPU
        now = int(time.time() * 1000)
        from_ms = now - 3600_000
        checks = [
            f"/api/v1/samples?from={from_ms}&to={now}",
            f"/api/v1/events?from={now - 6 * 3600_000}&to={now}",
            "/api/v1/events/1",
            "/api/v1/summary?window=1h",
            "/api/v1/processes",
            f"/api/v1/cores?from={from_ms}&to={now}",
            f"/api/v1/export?from={from_ms}&to={now}&format=csv&layout=long",
            "/api/v1/health",
            "/api/v1/system",
            "/api/v1/samples/latest",
        ]
        for path in checks:
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
            text = response.text
            assert REAL_MARKER not in text, path
            assert real_host not in text, (path, "real host leaked")
            assert str(cfg.storage.path) not in text, (path, "real DB path leaked")

        # Series must use the demo interval so the dashboard draws continuous lines.
        series = client.get(f"/api/v1/samples?from={from_ms}&to={now}").json()
        assert series["interval_ms"] == 5000
        assert series["bucket_applied_ms"] == 5000
        assert series["point_count"] >= 55
        for prev, cur in zip(series["points"], series["points"][1:]):
            assert cur["ts_ms"] - prev["ts_ms"] <= 2.5 * series["bucket_applied_ms"]

        processes = client.get("/api/v1/processes").json()
        assert all(p["name"].startswith("demo-") for p in processes["top_cpu"])

        # Write methods are not allowed for demo guests.
        for method, path in [
            ("post", "/api/v1/auth/logout"),
            ("post", "/api/v1/samples"),
            ("delete", "/api/v1/thresholds"),
        ]:
            response = getattr(client, method)(path)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"

        # Owner sign in switches to the real database; sign out returns to the demo.
        login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        assert client.get("/api/v1/samples/latest").json()["cpu_percent"] == REAL_CPU
        assert client.get("/api/v1/system").json() != system
        logout = client.post(
            "/api/v1/auth/logout", headers={CSRF_HEADER: login.json()["csrf_token"]}
        )
        assert logout.status_code == 200
        assert client.get("/api/v1/auth/session").json()["mode"] == "demo"
        assert client.get("/api/v1/samples/latest").json()["cpu_percent"] != REAL_CPU


def test_demo_health_and_system_have_no_real_process_names(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=True, demo="sample") as (client, _cfg, _app):
        text = client.get("/api/v1/health").text + client.get("/api/v1/system").text
        assert "System Resource Monitor" not in text
        assert "demo-node" in text
        assert client.get("/api/v1/auth/session").json()["csrf_token"] is None


def test_demo_data_tops_up_samples_over_time(tmp_path: Any) -> None:
    cfg = make_config(tmp_path, **{"api.public_demo": "sample"})
    now = [1_800_000_000_000]
    demo = DemoData(cfg, clock=lambda: now[0], base_dir=tmp_path)
    try:
        con = connect(demo.path)
        try:
            first = repository.last_sample_ts(con)
        finally:
            con.close()
        assert first == now[0] // 5000 * 5000
        now[0] += 15_000
        demo.ensure_current()
        con = connect(demo.path)
        try:
            last = repository.last_sample_ts(con)
            count = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        finally:
            con.close()
        assert last == first + 15_000
        assert count > 4000
        payload = demo.health_payload()
        assert payload["collector"]["last_sample_age_ms"] <= 5000
    finally:
        demo.cleanup()


def test_app_shutdown_removes_demo_temp_directory(tmp_path: Any) -> None:
    # The lifespan handler must run DemoData.cleanup on shutdown (Starlette 1.x has no
    # shutdown event hook, so this guards the replacement).
    with api_client(tmp_path, demo="sample") as (client, _cfg, app):
        assert client.get("/api/v1/health").status_code == 200
        demo_dir = app.state.demo.path.parent
        assert demo_dir.exists()
    assert not demo_dir.exists()


def test_no_password_keeps_open_mode_even_if_public_demo_set(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=False, demo="sample") as (client, _cfg, _app):
        session = client.get("/api/v1/auth/session").json()
        assert session["mode"] == "open" and session["auth_enabled"] is False
        assert session["demo_enabled"] is False
        assert client.get("/login", follow_redirects=False).status_code == 302
        assert client.get("/api/v1/samples/latest").json()["cpu_percent"] == REAL_CPU
        assert client.get("/api/v1/system").json()["host"] != "demo-node"
        assert client.get("/api/v1/auth/logout").status_code == 405
