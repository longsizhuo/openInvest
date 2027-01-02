"""Shared cache for public market data, separate from account ledgers."""
from __future__ import annotations

import json
import ntpath
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

from openinvest.core.memory_store import _file_lock
from openinvest.paths import INVEST_ROOT


CHRONOS_SOURCE = "chronos_bolt"
CHRONOS_MISSING_SOURCE = "chronos_bolt_missing"
_UPSERT = """INSERT INTO market_cache VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(source, subject, revision, scope) DO UPDATE SET
        value = excluded.value, stored_at = excluded.stored_at, expires_at = excluded.expires_at"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def _windows_fill_path(path: str) -> str:
    """只对会超过传统路径上限的行情填充锁使用扩展路径，保留原目录和完整键名。"""
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    # 扩展路径不解析相对目录。先正规化，计入 _file_lock 追加的后缀和末尾空字符。
    absolute = ntpath.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return absolute
    if len((absolute + ".lock").encode("utf-16-le", "surrogatepass")) < 260 * 2:
        return (path if len((path + ".lock").encode("utf-16-le", "surrogatepass")) < 260 * 2
                else absolute)
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


class _CacheEntry(NamedTuple):
    value: Any
    stored_at: float
    expires_at: float | None


class MarketCache:
    def __init__(self, *, path: Path | None = None):
        shared = os.getenv("OPENINVEST_SHARED_CACHE_DIR", "").strip()
        root = Path(shared).expanduser() if shared else INVEST_ROOT / "db"
        self.path = path if path is not None else root / "market-cache.sqlite3"

    def fill_lock(self, source: str, *key: str):
        """Serialize fills for one key across processes without holding a SQL write lock."""
        name = sha256(json.dumps((source, *key)).encode()).hexdigest()
        target = self.path.parent / "market-cache-locks" / name
        if os.name == "nt":
            target = Path(_windows_fill_path(str(target)))
        return _file_lock(target)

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
        with self._connect() as db:
            row = self._select_visible_row(db, source, subject, revision, stamp, scope=scope,
                                           scope_prefix=scope_prefix, after=after, include_expired=include_expired)
        if row is None:
            return None
        _, value, stored_at, expires_at = row
        return _CacheEntry(json.loads(value), stored_at, expires_at)

    @staticmethod
    def _select_visible_row(db, source, subject, revision, stamp, *, scope=None, scope_prefix=None,
                            after=None, include_expired=False):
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
        return db.execute(f"""SELECT scope, value, stored_at, expires_at FROM market_cache
            WHERE {" AND ".join(where)}
            ORDER BY scope DESC, stored_at DESC LIMIT 1""", args).fetchone()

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
            db.execute(_UPSERT, (source, subject, revision, scope, encoded, stamp, expiry))

    def export_chronos_rows(self, revision: str, *, at: datetime, symbols: set[str] | None) -> list[dict]:
        """Read one visible Chronos vintage per listing from a single snapshot."""
        try:
            self.path.stat()
        except FileNotFoundError:
            return []
        stamp = at.timestamp()
        rows = []
        with self._connect() as db, db:
            db.execute("BEGIN")
            subjects = db.execute(
                """SELECT DISTINCT subject FROM market_cache
                    WHERE source = ? AND revision = ? AND stored_at <= ?
                        AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY subject""",
                (CHRONOS_SOURCE, revision, stamp, stamp),
            )
            for (subject,) in subjects:
                if symbols is not None and subject not in symbols:
                    continue
                digest = sha256(subject.encode()).hexdigest()
                marker = self._select_visible_row(db, CHRONOS_MISSING_SOURCE, digest, revision, stamp,
                                                  include_expired=True)
                invalidated_at = None
                if marker is not None:
                    _, _, invalidated_at, _ = marker
                candidate = self._select_visible_row(db, CHRONOS_SOURCE, subject, revision, stamp,
                                                     after=invalidated_at)
                if candidate is None:
                    continue
                scope, value, stored_at, _ = candidate
                rows.append({"source": CHRONOS_SOURCE, "subject": subject, "revision": revision, "scope": scope,
                             "stored_at": stored_at, "expires_at": None, "value": json.loads(value)})
        return rows

    def merge_chronos_rows(self, rows: list[dict], *, revision: str, at: datetime) -> dict:
        """Merge validated rows while preserving existing Chronos vintages."""
        prepared = [
            (row["subject"], row["scope"], float(row["stored_at"]),
             json.dumps(row["value"], ensure_ascii=False, allow_nan=False), sha256(row["subject"].encode()).hexdigest())
            for row in rows
        ]
        stats = {"merged": 0, "skipped_stale": 0, "skipped_invalidated": 0,
                 "total_rows": len(rows), "symbols": sorted({row["subject"] for row in rows})}
        if not prepared:
            return stats
        stamp = at.timestamp()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            for subject, scope, stored_at, value, digest in prepared:
                latest_missing = db.execute(
                    """SELECT stored_at FROM market_cache
                        WHERE source = ? AND subject = ? AND revision = ? AND stored_at <= ?
                        ORDER BY scope DESC, stored_at DESC LIMIT 1""",
                    (CHRONOS_MISSING_SOURCE, digest, revision, stamp),
                ).fetchone()
                latest_missing_stored_at = latest_missing[0] if latest_missing is not None else None
                existing = db.execute(
                    """SELECT scope FROM market_cache
                        WHERE source = ? AND subject = ? AND revision = ? AND stored_at <= ?
                            AND (? IS NULL OR stored_at > ?)
                        ORDER BY scope DESC LIMIT 1""",
                    (CHRONOS_SOURCE, subject, revision, stamp, latest_missing_stored_at, latest_missing_stored_at),
                ).fetchone()
                # The primary key also covers vintages stored after the merge time.
                pk_row = db.execute(
                    """SELECT stored_at FROM market_cache
                        WHERE source = ? AND subject = ? AND revision = ? AND scope = ? LIMIT 1""",
                    (CHRONOS_SOURCE, subject, revision, scope),
                ).fetchone()
                # Equal scopes identify the same immutable forecast vintage.
                if existing is not None and existing[0] >= scope:
                    stats["skipped_stale"] += 1
                    continue
                if pk_row is not None:
                    if (latest_missing_stored_at is not None and pk_row[0] <= latest_missing_stored_at
                            and stored_at <= latest_missing_stored_at):
                        stats["skipped_invalidated"] += 1
                    else:
                        stats["skipped_stale"] += 1
                    continue
                if latest_missing_stored_at is not None and stored_at <= latest_missing_stored_at:
                    stats["skipped_invalidated"] += 1
                    continue
                db.execute(
                    """INSERT INTO market_cache VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source, subject, revision, scope) DO NOTHING""",
                    (CHRONOS_SOURCE, subject, revision, scope, value, stored_at, None),
                )
                stats["merged"] += 1
        return stats
