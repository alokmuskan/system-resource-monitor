"""v2 Phase 10 Part A: host registry, POST /ingest, /hosts, ``?host=`` on read routes, ``resmon host``."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import make_config
from fastapi.testclient import TestClient
from test_auth_demo import PASSWORD, make_auth, seed_real_db

from resmon.api.app import create_app
from resmon.api.auth import CSRF_HEADER
from resmon.cli import main
from resmon.hosts import (
    LOCAL_HOST_ID,
    REGISTRY_FILENAME,
    HostError,
    HostRegistry,
    UnknownHost,
    hash_token,
)
from resmon.ingest import MAX_SAMPLES
from resmon.storage import repository
from resmon.storage.db import connect

LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("192.0.2.10", 50000)


def now_ms() -> int:
    return int(time.time() * 1000)


def sample(ts_ms: int, *, cpu: float = 42.0, interval_ms: int = 10_000) -> dict[str, Any]:
    return {
        "ts_ms": ts_ms, "interval_ms": interval_ms, "cpu_percent": cpu,
        "mem_total_bytes": 8 * 2**30, "mem_used_bytes": 2 * 2**30,
        "mem_available_bytes": 6 * 2**30, "swap_used_bytes": 0,
        "disk_read_bps": 10.0, "disk_write_bps": 20.0,
        "disk_space_used_bytes": 50 * 2**30, "disk_space_total_bytes": 100 * 2**30,
        "net_sent_bps": 1.0, "net_recv_bps": 2.0, "is_gap": False,
        "availability": {"cpu": "ok"}, "cpu_per_core": [40.0, 44.0], "process_count": 99,
    }


def event(started: int, *, ended: int | None = None, peak: float = 95.0,
          metric: str = "cpu") -> dict[str, Any]:
    return {
        "rule": "static_threshold", "metric": metric, "severity": "warning",
        "started_at_ms": started, "ended_at_ms": ended,
        "end_reason": "cleared" if ended is not None else None,
        "peak_value": peak, "threshold_value": 90.0, "sample_count": 3, "detail": {"k": 1},
    }


def batch(host_id: str, **parts: Any) -> dict[str, Any]:
    return {"host_id": host_id, **parts}


@contextmanager
def client_for(tmp_path: Path, *, auth_enabled: bool = False, demo: str = "off",
               client: tuple[str, int] = LOOPBACK) -> Iterator[tuple[TestClient, Any, Any]]:
    cfg = make_config(tmp_path, **{"api.public_demo": demo})
    seed_real_db(cfg)
    app = create_app(cfg, auth=make_auth(enabled=auth_enabled))
    with TestClient(app, client=client) as test_client:
        yield test_client, cfg, app


def add_host(app: Any, host_id: str = "web-1") -> str:
    _host, token = app.state.hosts.add(host_id, None, now_ms=now_ms())
    return token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------------------ registry


def test_registry_add_get_authenticate_remove(tmp_path: Path) -> None:
    registry = HostRegistry(tmp_path / "hosts", tmp_path / "resmon.db")
    assert [h.id for h in registry.all_hosts()] == [LOCAL_HOST_ID]
    assert registry.get(None).is_local and registry.get("local").is_local

    host, token = registry.add("web-1", "Web server", now_ms=1_000)
    assert token.startswith("rmh_") and len(token) > 40
    assert host.db_path == tmp_path / "hosts" / "web-1.db" and host.db_path.is_file()
    assert [h.id for h in registry.all_hosts()] == ["local", "web-1"]
    assert registry.authenticate(token) == registry.get("web-1")
    assert registry.authenticate(token + "x") is None
    assert registry.authenticate("") is None and registry.authenticate(None) is None

    # Only the hash is stored.
    con = sqlite3.connect(tmp_path / "hosts" / REGISTRY_FILENAME)
    stored = con.execute("SELECT token_hash FROM hosts").fetchall()
    con.close()
    assert stored == [(hash_token(token),)]
    assert token.encode() not in (tmp_path / "hosts" / REGISTRY_FILENAME).read_bytes()

    retired = registry.remove("web-1", now_ms=1_700_000_000_000)
    assert retired is not None and retired.name.startswith("web-1.db.removed-")
    assert retired.is_file() and not host.db_path.exists()
    assert registry.authenticate(token) is None
    with pytest.raises(UnknownHost):
        registry.get("web-1")


@pytest.mark.parametrize("bad", ["local", "", "Web", "-x", "a" * 33, "a_b", "a b", "../x"])
def test_registry_rejects_bad_ids(tmp_path: Path, bad: str) -> None:
    registry = HostRegistry(tmp_path / "hosts", tmp_path / "resmon.db")
    with pytest.raises(HostError):
        registry.add(bad, None, now_ms=1)


def test_registry_rejects_duplicates_and_existing_files(tmp_path: Path) -> None:
    registry = HostRegistry(tmp_path / "hosts", tmp_path / "resmon.db")
    registry.add("db-1", None, now_ms=1)
    with pytest.raises(HostError, match="already exists"):
        registry.add("db-1", None, now_ms=2)
    (tmp_path / "hosts" / "db-2.db").write_bytes(b"keep me")
    with pytest.raises(HostError, match="already exists"):
        registry.add("db-2", None, now_ms=3)
    assert (tmp_path / "hosts" / "db-2.db").read_bytes() == b"keep me"
    with pytest.raises(HostError, match="name"):
        registry.add("db-3", "x" * 65, now_ms=4)
    with pytest.raises(HostError, match="local"):
        registry.remove("local", now_ms=5)


# ------------------------------------------------------------------------------ ingest


def test_ingest_writes_host_db_and_is_idempotent(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, cfg, app):
        token = add_host(app)
        base = now_ms() - 60_000
        body = batch("web-1", samples=[sample(base), sample(base + 10_000)],
                     events=[event(base)],
                     runs=[{"started_at_ms": base, "host": "web-1.example", "platform": "Linux",
                            "python_version": "3.12", "psutil_version": "7.2.2",
                            "app_version": "2.0", "sample_interval_ms": 10_000}],
                     system={"host": "web-1.example", "platform": "Linux"},
                     thresholds={"cpu_percent": 80})
        first = client.post("/api/v1/ingest", json=body, headers=bearer(token))
        assert first.status_code == 200, first.text
        result = first.json()
        assert result["accepted"] == 2 and result["duplicates"] == 0
        assert result["events_inserted"] == 1 and result["last_ts_ms"] == base + 10_000

        again = client.post("/api/v1/ingest", json=body, headers=bearer(token)).json()
        assert again["accepted"] == 0 and again["duplicates"] == 2
        assert again["events_unchanged"] == 1 and again["events_inserted"] == 0

        # Closing the episode later updates the same row.
        closed = batch("web-1", events=[event(base, ended=base + 20_000, peak=99.0)])
        update = client.post("/api/v1/ingest", json=closed, headers=bearer(token)).json()
        assert update["events_updated"] == 1

        con = connect(app.state.hosts.get("web-1").db_path)
        try:
            assert repository.count_samples(con) == 2
            rows = con.execute("SELECT ended_at_ms, peak_value, end_reason FROM anomaly_events"
                               ).fetchall()
            assert rows == [(base + 20_000, 99.0, "cleared")]
            assert con.execute("SELECT COUNT(*) FROM collector_runs").fetchone()[0] == 1
            override = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
            assert override["cpu_percent"] == 80
        finally:
            con.close()
        # The local database is untouched.
        local = connect(cfg.storage.path)
        try:
            assert repository.count_samples(local) == 1
        finally:
            local.close()
        assert app.state.hosts.get("web-1").last_seen_ms is not None


def test_ingest_new_open_episode_closes_a_stale_one(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        token = add_host(app)
        base = now_ms() - 600_000
        client.post("/api/v1/ingest", json=batch("web-1", events=[event(base)]),
                    headers=bearer(token))
        response = client.post("/api/v1/ingest", json=batch("web-1", events=[event(base + 300_000)]),
                               headers=bearer(token))
        assert response.status_code == 200, response.text
        con = connect(app.state.hosts.get("web-1").db_path)
        try:
            rows = con.execute("SELECT started_at_ms, ended_at_ms, end_reason FROM anomaly_events "
                               "ORDER BY started_at_ms").fetchall()
        finally:
            con.close()
        assert rows == [(base, base + 300_000, "shutdown_unknown"), (base + 300_000, None, None)]


def test_ingest_requires_a_valid_host_token_even_with_auth_off(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        token = add_host(app)
        add_host(app, "web-2")
        body = batch("web-1", samples=[sample(now_ms())])
        missing = client.post("/api/v1/ingest", json=body)
        assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer"
        assert client.post("/api/v1/ingest", json=body,
                           headers=bearer("rmh_wrong")).status_code == 401
        other = client.post("/api/v1/ingest", json=batch("web-2", samples=[sample(now_ms())]),
                            headers=bearer(token))
        assert other.status_code == 403
        app.state.hosts.remove("web-1", now_ms=now_ms())
        assert client.post("/api/v1/ingest", json=body, headers=bearer(token)).status_code == 401


def test_ingest_skips_owner_login_and_csrf_when_auth_is_on(tmp_path: Path) -> None:
    with client_for(tmp_path, auth_enabled=True) as (client, _cfg, app):
        token = add_host(app)
        response = client.post("/api/v1/ingest", json=batch("web-1", samples=[sample(now_ms())]),
                               headers=bearer(token))
        assert response.status_code == 200, response.text
        # A guest still cannot read that host.
        assert client.get("/api/v1/samples/latest?host=web-1").status_code == 401


@pytest.mark.parametrize(("mutate", "path"), [
    (lambda s: s.update(cpu_percent=101), "samples[0].cpu_percent"),
    (lambda s: s.update(cpu_percent="high"), "samples[0].cpu_percent"),
    (lambda s: s.update(cpu_percent=float("nan")), "samples[0].cpu_percent"),
    (lambda s: s.update(ts_ms=5), "samples[0].ts_ms"),
    (lambda s: s.update(ts_ms=now_ms() + 3_600_000), "samples[0].ts_ms"),
    (lambda s: s.update(interval_ms=0), "samples[0].interval_ms"),
    (lambda s: s.update(is_gap="no"), "samples[0].is_gap"),
    (lambda s: s.update(cpu_per_core=[200]), "samples[0].cpu_per_core[0]"),
    (lambda s: s.update(availability={"cpu": 1}), "samples[0].availability"),
    (lambda s: s.update(mem_used_bytes=1.5), "samples[0].mem_used_bytes"),
])
def test_ingest_rejects_invalid_samples(tmp_path: Path, mutate: Any, path: str) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        token = add_host(app)
        bad = sample(now_ms() - 1000)
        mutate(bad)
        response = client.post("/api/v1/ingest", content=_json(batch("web-1", samples=[bad])),
                               headers={**bearer(token), "Content-Type": "application/json"})
        assert response.status_code == 422, response.text
        assert response.json()["error"]["details"]["path"] == path
        con = connect(app.state.hosts.get("web-1").db_path)
        try:
            assert repository.count_samples(con) == 0  # nothing from a rejected batch
        finally:
            con.close()


def _json(value: Any) -> bytes:
    import json
    return json.dumps(value, allow_nan=True).encode()


def test_ingest_rejects_bad_events_batches_and_bodies(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        token = add_host(app)
        headers = bearer(token)
        start = now_ms() - 10_000

        def post(body: Any) -> Any:
            return client.post("/api/v1/ingest", json=body, headers=headers)

        assert post(batch("web-1", events=[{**event(start), "metric": "gpu"}])).status_code == 422
        assert post(batch("web-1", events=[event(start, ended=start - 1)])).status_code == 422
        assert post(batch("web-1", events=[{**event(start), "end_reason": "cleared"}])
                    ).status_code == 422
        dup = post(batch("web-1", samples=[sample(start), sample(start)]))
        assert dup.status_code == 422 and "twice" in dup.json()["error"]["message"]
        many = post(batch("web-1", samples=[sample(start - i) for i in range(MAX_SAMPLES + 1)]))
        assert many.status_code == 422
        assert post(batch("web-1", thresholds={"cpu_percent": 500})).status_code == 422
        assert post([1, 2]).status_code == 422
        assert client.post("/api/v1/ingest", content=b"{nope", headers=headers).status_code == 400
        huge = client.post("/api/v1/ingest", content=b" " * (4 * 1024 * 1024 + 1),
                           headers=headers)
        assert huge.status_code == 413


# ------------------------------------------------------------------------------ ?host= reads


def test_read_routes_follow_the_host_parameter(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        token = add_host(app)
        base = now_ms() - 30_000
        client.post("/api/v1/ingest", headers=bearer(token), json=batch(
            "web-1", samples=[sample(base, cpu=11.0), sample(base + 10_000, cpu=12.0)],
            events=[event(base)], system={"host": "web-1.example", "platform": "Linux",
                                          "cpu": {"logical": 2}},
            runs=[{"started_at_ms": base - 5000, "host": "web-1.example", "platform": "Linux",
                   "python_version": "3.12", "psutil_version": "7.2.2", "app_version": "2.0",
                   "sample_interval_ms": 10_000}]))

        local = client.get("/api/v1/samples/latest").json()
        remote = client.get("/api/v1/samples/latest?host=web-1").json()
        assert remote["cpu_percent"] == 12.0 and remote["ts_ms"] == base + 10_000
        assert local["cpu_percent"] != 12.0
        assert client.get("/api/v1/samples/latest?host=local").json() == local

        events = client.get(f"/api/v1/events?host=web-1&from={base - 1000}").json()
        assert [e["metric"] for e in events["events"]] == ["cpu"]
        assert client.get("/api/v1/summary?host=web-1&window=5m").status_code == 200
        series = client.get(f"/api/v1/samples?host=web-1&from={base - 1000}").json()
        assert series["interval_ms"] == 10_000  # the agent's interval, not the local one
        assert [p["cpu_percent"] for p in series["points"]] == [11.0, 12.0]
        export = client.get(
            f"/api/v1/export?host=web-1&from={base - 1000}&to={now_ms()}&format=json")
        assert export.status_code == 200 and "11.0" in export.text
        report = client.get("/api/v1/report?host=web-1&window=1h")
        assert report.status_code == 200 and "web-1.example" in report.text

        system = client.get("/api/v1/system?host=web-1").json()
        assert system["host"] == "web-1.example" and system["host_id"] == "web-1"
        assert system["container"]["detected"] is False
        health = client.get("/api/v1/health?host=web-1").json()
        assert health["host"] == {"id": "web-1", "kind": "agent"}
        assert health["collector"]["state"] == "running"
        assert client.get("/api/v1/health").json()["host"]["kind"] == "local"

        # Unknown hosts are 404 everywhere; local-only features say so.
        for path in ("/api/v1/samples/latest?", "/api/v1/events?", "/api/v1/summary?",
                     "/api/v1/export?from=1&to=2&", "/api/v1/report?", "/api/v1/forecast?",
                     "/api/v1/system?", "/api/v1/health?", "/api/v1/volumes?",
                     "/api/v1/processes?"):
            response = client.get(f"{path}host=nope")
            assert response.status_code == 404, (path, response.text)
        assert client.get("/api/v1/thresholds?host=web-1").status_code == 400
        assert client.get("/api/v1/alerts?host=web-1").status_code == 400
        assert client.get("/api/v1/processes?host=web-1").status_code == 404
        volumes = client.get("/api/v1/volumes?host=web-1").json()
        assert volumes["volumes"] == [] and "local host" in volumes["reason"]


def test_system_for_a_host_without_reported_facts_is_404(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        add_host(app)
        assert client.get("/api/v1/system?host=web-1").status_code == 404
        missing = client.get("/api/v1/samples/latest?host=web-1")
        assert missing.status_code == 404 and "no samples" in missing.json()["error"]["message"]


# ------------------------------------------------------------------------------ /hosts


def test_hosts_api_lists_adds_and_removes_from_loopback(tmp_path: Path) -> None:
    with client_for(tmp_path) as (client, _cfg, app):
        listing = client.get("/api/v1/hosts").json()["hosts"]
        assert [h["id"] for h in listing] == ["local"] and listing[0]["sample_count"] == 1

        created = client.post("/api/v1/hosts", json={"id": "db-1", "name": "Database"})
        assert created.status_code == 201, created.text
        token = created.json()["token"]
        assert app.state.hosts.authenticate(token).id == "db-1"
        assert "token" not in str(client.get("/api/v1/hosts").json())
        entry = client.get("/api/v1/hosts").json()["hosts"][1]
        assert entry["id"] == "db-1" and entry["status"] == "waiting"

        assert client.post("/api/v1/hosts", json={"id": "db-1"}).status_code == 409
        assert client.post("/api/v1/hosts", json={"id": "Bad Id"}).status_code == 422
        assert client.post("/api/v1/hosts", json={"name": "x"}).status_code == 422
        assert client.delete("/api/v1/hosts/local").status_code == 400
        assert client.delete("/api/v1/hosts/nope").status_code == 404
        removed = client.delete("/api/v1/hosts/db-1").json()
        assert removed["removed"] == "db-1" and removed["retired_db"].startswith("db-1.db.removed-")


def test_hosts_api_refuses_remote_clients_when_auth_is_off(tmp_path: Path) -> None:
    with client_for(tmp_path, client=REMOTE) as (client, _cfg, _app):
        assert client.get("/api/v1/hosts").status_code == 200
        assert client.post("/api/v1/hosts", json={"id": "db-1"}).status_code == 403
        assert client.delete("/api/v1/hosts/db-1").status_code == 403


def test_hosts_api_needs_owner_and_csrf_when_auth_is_on(tmp_path: Path) -> None:
    with client_for(tmp_path, auth_enabled=True, client=REMOTE) as (client, _cfg, _app):
        assert client.get("/api/v1/hosts").status_code == 401
        assert client.post("/api/v1/hosts", json={"id": "db-1"}).status_code == 401
        csrf = client.post("/api/v1/auth/login", json={"password": PASSWORD}).json()["csrf_token"]
        assert client.post("/api/v1/hosts", json={"id": "db-1"}).status_code == 403
        created = client.post("/api/v1/hosts", json={"id": "db-1"}, headers={CSRF_HEADER: csrf})
        assert created.status_code == 201
        assert [h["id"] for h in client.get("/api/v1/hosts").json()["hosts"]] == ["local", "db-1"]


def test_demo_guests_see_only_the_fictional_host(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, **{"api.public_demo": "sample"})
    seed_real_db(cfg)
    from resmon.api.demo import DemoData
    demo_dir = tmp_path / "demo-root"
    demo_dir.mkdir()
    app = create_app(cfg, auth=make_auth(enabled=True), demo=DemoData(cfg, base_dir=demo_dir))
    app.state.hosts.add("secret-db", None, now_ms=now_ms())
    with TestClient(app) as client:
        hosts = client.get("/api/v1/hosts").json()["hosts"]
        assert [h["name"] for h in hosts] == ["demo-node"]
        assert "secret-db" not in client.get("/api/v1/hosts").text
        assert client.get("/api/v1/samples/latest?host=secret-db").status_code == 404
        assert client.get("/api/v1/samples/latest").status_code == 200
        assert client.post("/api/v1/hosts", json={"id": "x"}).status_code == 401


# ------------------------------------------------------------------------------ CLI


def test_cli_host_add_list_remove(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hosts_dir = tmp_path / "hosts"
    monkeypatch.setenv("RESMON_HOSTS_DIR", str(hosts_dir))
    db = str(tmp_path / "resmon.db")
    out: list[str] = []
    err: list[str] = []
    assert main(["--db", db, "host", "add", "web-1", "--name", "Web"], stdout=out.append,
                stderr=err.append) == 0
    token_lines = [line for line in out if "token:" in line]
    assert len(token_lines) == 1
    token = token_lines[0].split("token:")[1].strip()
    assert HostRegistry(hosts_dir, db).authenticate(token).id == "web-1"

    out.clear()
    assert main(["--db", db, "host", "list"], stdout=out.append, stderr=err.append) == 0
    text = "\n".join(out)
    assert "local" in text and "web-1" in text and token not in text

    assert main(["--db", db, "host", "add", "web-1"], stdout=out.append,
                stderr=err.append) == 2
    assert main(["--db", db, "host", "remove", "local"], stdout=out.append,
                stderr=err.append) == 2
    assert main(["--db", db, "host", "remove", "nope"], stdout=out.append,
                stderr=err.append) == 2
    out.clear()
    assert main(["--db", db, "host", "remove", "web-1"], stdout=out.append,
                stderr=err.append) == 0
    assert "database kept as" in "\n".join(out)
    assert list(hosts_dir.glob("web-1.db.removed-*"))
