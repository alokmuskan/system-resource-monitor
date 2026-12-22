"""Host registry for multi-host mode (v2 Phase 10, ROADMAP_V2.md §12).

The server's own database is the host ``local`` and is never listed in the registry file. Every remote host has a
row in ``<server.hosts_dir>/registry.db`` and its own SQLite database (the normal schema) in the same directory, so
every existing repository query works per host. Only a SHA-256 hash of each host token is stored; the token itself
is returned once, at creation.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

LOCAL_HOST_ID = "local"
HOST_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MAX_NAME_LENGTH = 64
MAX_HOSTS = 100
TOKEN_PREFIX = "rmh_"
REGISTRY_FILENAME = "registry.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    id            TEXT    PRIMARY KEY,
    name          TEXT    NOT NULL,
    token_hash    TEXT    NOT NULL UNIQUE,
    created_at_ms INTEGER NOT NULL,
    last_seen_ms  INTEGER,
    db_file       TEXT    NOT NULL
)
"""


class HostError(ValueError):
    """Invalid host id or name, a duplicate, or the host limit; the message is safe to show."""


class UnknownHost(LookupError):
    """No such host (or it was removed)."""


@dataclass(frozen=True)
class Host:
    id: str
    name: str
    db_path: Path
    created_at_ms: int | None
    last_seen_ms: int | None

    @property
    def is_local(self) -> bool:
        return self.id == LOCAL_HOST_ID


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_host_id(host_id: str) -> str:
    if host_id == LOCAL_HOST_ID:
        raise HostError("'local' is the server's own host and cannot be added or removed")
    if not HOST_ID_PATTERN.fullmatch(host_id):
        raise HostError("host id must be 1-32 characters: lowercase letters, digits and '-', "
                        "starting with a letter or digit")
    return host_id


def _validate_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > MAX_NAME_LENGTH or any(ord(ch) < 32 for ch in name):
        raise HostError(f"host name must be 1-{MAX_NAME_LENGTH} printable characters")
    return name


class HostRegistry:
    """Thread-safe access to the registry file; one short SQLite connection per call."""

    def __init__(self, hosts_dir: str | Path, local_db_path: str | Path) -> None:
        self.hosts_dir = Path(hosts_dir)
        self.local_db_path = Path(local_db_path)
        self.path = self.hosts_dir / REGISTRY_FILENAME
        self._lock = threading.Lock()

    # -- storage -------------------------------------------------------------------------
    def _connect(self, *, create: bool) -> sqlite3.Connection | None:
        if not create and not self.path.is_file():
            return None  # no registry yet: only the local host exists
        if create:
            self.hosts_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=5.0)
        con.execute("PRAGMA busy_timeout = 5000")
        if create:
            con.execute(_SCHEMA)
        return con

    def _host(self, row: tuple[object, ...]) -> Host:
        host_id, name, created, seen, db_file = row
        return Host(id=str(host_id), name=str(name), db_path=self.hosts_dir / str(db_file),
                    created_at_ms=int(created) if created is not None else None,  # type: ignore[arg-type]
                    last_seen_ms=int(seen) if seen is not None else None)  # type: ignore[arg-type]

    def local(self) -> Host:
        return Host(id=LOCAL_HOST_ID, name=LOCAL_HOST_ID, db_path=self.local_db_path,
                    created_at_ms=None, last_seen_ms=None)

    # -- queries -------------------------------------------------------------------------
    def remote_hosts(self) -> list[Host]:
        with self._lock:
            con = self._connect(create=False)
            if con is None:
                return []
            try:
                rows = con.execute("SELECT id, name, created_at_ms, last_seen_ms, db_file "
                                   "FROM hosts ORDER BY id").fetchall()
            except sqlite3.OperationalError:
                return []  # file exists but has no table yet
            finally:
                con.close()
        return [self._host(row) for row in rows]

    def all_hosts(self) -> list[Host]:
        return [self.local(), *self.remote_hosts()]

    def get(self, host_id: str | None) -> Host:
        """``None`` or ``local`` is the server's own database; anything else must be registered."""
        if host_id in (None, "", LOCAL_HOST_ID):
            return self.local()
        for host in self.remote_hosts():
            if host.id == host_id:
                return host
        raise UnknownHost(host_id)

    def authenticate(self, token: str | None) -> Host | None:
        """The host owning ``token``, or ``None``. Only hashes are compared, in constant time."""
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        digest = hash_token(token)
        with self._lock:
            con = self._connect(create=False)
            if con is None:
                return None
            try:
                rows = con.execute("SELECT id, name, created_at_ms, last_seen_ms, db_file, "
                                   "token_hash FROM hosts").fetchall()
            except sqlite3.OperationalError:
                return None
            finally:
                con.close()
        match: Host | None = None
        for *fields, stored in rows:
            # Compare against every row, so timing does not reveal how many hosts exist.
            if hmac.compare_digest(str(stored), digest):
                match = self._host(tuple(fields))
        return match

    # -- changes -------------------------------------------------------------------------
    def add(self, host_id: str, name: str | None, *, now_ms: int) -> tuple[Host, str]:
        """Register a host and create its database. Returns the host and its token (shown once)."""
        from resmon.storage.db import connect

        host_id = validate_host_id(host_id)
        display = _validate_name(name if name else host_id)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        db_file = f"{host_id}.db"
        with self._lock:
            con = self._connect(create=True)
            assert con is not None
            try:
                if con.execute("SELECT 1 FROM hosts WHERE id = ?", (host_id,)).fetchone():
                    raise HostError(f"host {host_id!r} already exists")
                if con.execute("SELECT COUNT(*) FROM hosts").fetchone()[0] >= MAX_HOSTS:
                    raise HostError(f"at most {MAX_HOSTS} hosts are supported")
                if (self.hosts_dir / db_file).exists():
                    raise HostError(f"{db_file} already exists in {self.hosts_dir}; move it away "
                                    "or choose another host id")
                connect(self.hosts_dir / db_file).close()  # normal schema, created up front
                with con:
                    con.execute(
                        "INSERT INTO hosts (id, name, token_hash, created_at_ms, db_file) "
                        "VALUES (?, ?, ?, ?, ?)", (host_id, display, hash_token(token), now_ms, db_file))
            finally:
                con.close()
        return self.get(host_id), token

    def remove(self, host_id: str, *, now_ms: int) -> Path | None:
        """Revoke the token and retire the database file (renamed, never deleted).

        Returns the new path of the retired database, or ``None`` if it had no file.
        """
        validate_host_id(host_id)
        host = self.get(host_id)
        stamp = datetime.fromtimestamp(now_ms / 1000, UTC).strftime("%Y%m%dT%H%M%SZ")
        with self._lock:
            con = self._connect(create=True)
            assert con is not None
            try:
                with con:
                    con.execute("DELETE FROM hosts WHERE id = ?", (host_id,))
            finally:
                con.close()
        retired: Path | None = None
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(host.db_path) + suffix)
            if source.exists():
                target = Path(f"{host.db_path}.removed-{stamp}{suffix}")
                source.replace(target)
                if not suffix:
                    retired = target
        return retired

    def touch(self, host_id: str, *, now_ms: int) -> None:
        with self._lock:
            con = self._connect(create=False)
            if con is None:
                return
            try:
                with con:
                    con.execute("UPDATE hosts SET last_seen_ms = ? WHERE id = ?", (now_ms, host_id))
            finally:
                con.close()
