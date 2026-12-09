"""Shared cache for public market data, separate from account ledgers."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from openinvest.core.memory_store import _file_lock
from openinvest.paths import INVEST_ROOT


def utc_now() -> datetime:
    return datetime.now(UTC)


class MarketCache:
    def __init__(self):
        shared = os.getenv("OPENINVEST_SHARED_CACHE_DIR", "").strip()
        root = Path(shared).expanduser() if shared else INVEST_ROOT / "db"
        self.path = root / "market-cache.sqlite3"

    def fill_lock(self, source: str, *key: str):
        """Serialize fills for one key across processes without holding a SQL write lock."""
        name = sha256(json.dumps((source, *key)).encode()).hexdigest()
        return _file_lock(self.path.parent / "market-cache-locks" / name)

    @contextmanager
    def _connect(self):
        exists = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'market_cache'"
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            if not db.execute(exists).fetchone():
                with _file_lock(self.path):
                    if not db.execute(exists).fetchone():
                        mode, = db.execute("PRAGMA journal_mode=WAL").fetchone()
                        if mode != "wal":
                            raise sqlite3.OperationalError(f"market cache could not enable WAL (got {mode})")
                        with db:
                            db.execute("BEGIN IMMEDIATE")
                            db.execute("""CREATE TABLE market_cache (
                                source TEXT NOT NULL, subject TEXT NOT NULL, revision TEXT NOT NULL,
                                scope TEXT NOT NULL, value TEXT NOT NULL, stored_at REAL NOT NULL,
                                expires_at REAL, PRIMARY KEY (source, subject, revision, scope)
                            ) WITHOUT ROWID""")
                            db.execute("CREATE INDEX market_cache_expiry ON market_cache(expires_at)")
            yield db

    def get(self, source: str, subject: str, *, scope: str = "", revision: str = "",
            at: datetime | None = None):
        return self._read(source, subject, revision, scope, at)

    def latest(self, source: str, subject: str, revision: str, *, at: datetime):
        """Find the latest ISO-date scope already written at the requested instant."""
        return self._read(source, subject, revision, None, at)

    def _read(self, source, subject, revision, scope, at):
        try:
            self.path.stat()
        except FileNotFoundError:
            return None
        stamp = (at or utc_now()).timestamp()
        scope_clause = "AND scope = ?" if scope is not None else ""
        args = (source, subject, revision, stamp, stamp)
        if scope is not None:
            args += (scope,)
        with self._connect() as db:
            row = db.execute(f"""SELECT value FROM market_cache
                WHERE source = ? AND subject = ? AND revision = ?
                AND stored_at <= ? AND (expires_at IS NULL OR expires_at > ?) {scope_clause}
                ORDER BY scope DESC LIMIT 1""", args).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, source: str, subject: str, value, *, scope: str = "", revision: str = "",
            ttl: timedelta | None = None, at: datetime | None = None) -> None:
        now = at or utc_now()
        stamp = now.timestamp()
        expiry = stamp + ttl.total_seconds() if ttl is not None else None
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM market_cache WHERE expires_at <= ?", (stamp,))
            db.execute("""INSERT INTO market_cache VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, subject, revision, scope) DO UPDATE SET
                    value = excluded.value, stored_at = excluded.stored_at, expires_at = excluded.expires_at""",
                       (source, subject, revision, scope, encoded, stamp, expiry))
