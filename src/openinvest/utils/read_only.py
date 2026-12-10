"""Storage access for analyses that must leave the ledger and its caches untouched."""
from __future__ import annotations

import os
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

_READ_ONLY = ContextVar[ExitStack | None]("openinvest_read_only_storage", default=None)


class ReadOnlyWalUnavailable(sqlite3.OperationalError):
    """SQLite cannot read the current WAL with its read-only access."""


def storage_is_read_only() -> bool:
    return _READ_ONLY.get() is not None


@contextmanager
def read_only_storage():
    with ExitStack() as snapshots:
        token = _READ_ONLY.set(snapshots)
        try:
            yield
        finally:
            _READ_ONLY.reset(token)


def _wal_unavailable(path: Path, error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code in {sqlite3.SQLITE_READONLY_RECOVERY, sqlite3.SQLITE_READONLY_CANTLOCK,
                sqlite3.SQLITE_READONLY_CANTINIT, sqlite3.SQLITE_CANTOPEN_DIRTYWAL}:
        return True
    if code not in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR_SHMOPEN} or os.access(path.parent, os.W_OK):
        return False
    if not path.is_file() or not os.access(path, os.R_OK):
        return False
    # Some VFSes report CANTOPEN when the read-only directory prevents SHM creation.
    with path.open("rb") as file:
        header = file.read(20)
    return header.startswith(b"SQLite format 3\x00") and header[18:20] == b"\x02\x02"


@contextmanager
def sqlite_snapshot(path: Path, **options):
    """Read a snapshot without creating sidecars on checkpointed databases."""
    path = path.resolve()
    try:
        path.stat()
    except FileNotFoundError:
        yield None
        return
    try:
        has_wal = path.with_name(path.name + "-wal").stat().st_size > 0
    except FileNotFoundError:
        has_wal = False
    uri = path.as_uri() + ("?mode=ro" if has_wal else "?mode=ro&immutable=1")
    with ExitStack() as opened:
        try:
            db = opened.enter_context(closing(sqlite3.connect(uri, uri=True, **options)))
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            # BEGIN is deferred. Establish the snapshot here to classify WAL access failures.
            db.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            if has_wal and _wal_unavailable(path, exc):
                raise ReadOnlyWalUnavailable("The current SQLite WAL is unavailable to the read-only reader") from exc
            raise
        yield db


@contextmanager
def sqlite_reader(path: Path):
    """Open the usual reader, or hold a read-only transaction for an analysis."""
    if storage_is_read_only():
        with sqlite_snapshot(path) as db:
            yield db
        return
    with closing(connect_sqlite_reader(path)) as db:
        yield db


def connect_sqlite_reader(path: Path, **options):
    """Open a reader for stores that already manage their own connection lifetime."""
    snapshots = _READ_ONLY.get()
    if snapshots is not None:
        connection = snapshots.enter_context(sqlite_snapshot(path, **options))
        if connection is None:
            raise sqlite3.OperationalError("SQLite cache is missing")
        return connection
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, **options)
