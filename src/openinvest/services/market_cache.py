"""Shared cache for public market data, separate from account ledgers."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

from openinvest.core.memory_store import _file_lock
from openinvest.paths import INVEST_ROOT


def utc_now() -> datetime:
    return datetime.now(UTC)


class _CacheEntry(NamedTuple):
    value: Any
    stored_at: float
    expires_at: float | None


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
        entry = self._read(source, subject, revision, scope, at)
        return entry.value if entry else None

    def latest(self, source: str, subject: str, revision: str, *, at: datetime,
               scope_prefix: str | None = None, after: float | None = None,
               include_expired: bool = False) -> _CacheEntry | None:
        """Find the latest visible time-ordered scope, optionally after an invalidation."""
        return self._read(source, subject, revision, None, at, scope_prefix=scope_prefix,
                          after=after, include_expired=include_expired)

    def _read(self, source, subject, revision, scope, at, *, scope_prefix=None, after=None, include_expired=False):
        try:
            self.path.stat()
        except FileNotFoundError:
            return None
        stamp = (at or utc_now()).timestamp()
        where = ["source = ?", "subject = ?", "revision = ?", "stored_at <= ?"]
        args = [source, subject, revision, stamp]
        if scope is not None:
            where.append("scope = ?")
            args.append(scope)
        if scope_prefix is not None:
            where.append("substr(scope, 1, length(?)) = ?")
            args.extend((scope_prefix, scope_prefix))
        if after is not None:
            where.append("stored_at > ?")
            args.append(after)
        if not include_expired:
            where.append("(expires_at IS NULL OR expires_at > ?)")
            args.append(stamp)
        with self._connect() as db:
            row = db.execute(f"""SELECT value, stored_at, expires_at FROM market_cache
                WHERE {" AND ".join(where)}
                ORDER BY scope DESC LIMIT 1""", args).fetchone()
        return _CacheEntry(json.loads(row[0]), row[1], row[2]) if row else None

    def put(self, source: str, subject: str, value, *, scope: str = "", revision: str = "",
            ttl: timedelta | None = None, at: datetime | None = None) -> None:
        now = at or utc_now()
        stamp = now.timestamp()
        expiry = stamp + ttl.total_seconds() if ttl is not None else None
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            # Only TTL writers collect their own source. Older Chronos TTL rows
            # still mark a historical invalidation after their retry window ends.
            if ttl is not None:
                db.execute("DELETE FROM market_cache WHERE source = ? AND expires_at <= ?", (source, stamp))
            db.execute("""INSERT INTO market_cache VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, subject, revision, scope) DO UPDATE SET
                    value = excluded.value, stored_at = excluded.stored_at, expires_at = excluded.expires_at""",
                       (source, subject, revision, scope, encoded, stamp, expiry))
