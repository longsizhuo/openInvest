"""Storage access for analyses that must leave the ledger and its caches untouched."""
from __future__ import annotations

import sqlite3
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import NamedTuple

_READ_ONLY = ContextVar[ExitStack | None]("openinvest_read_only_storage", default=None)


class _FileVersion(NamedTuple):
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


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


def _file_version(path: Path) -> _FileVersion | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return _FileVersion(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _checkpoint_version(path: Path) -> bytes:
    journal = _file_version(path.with_name(path.name + "-journal"))
    if journal and journal.size:
        raise sqlite3.OperationalError("SQLite cache has an active rollback journal")
    wal = _file_version(path.with_name(path.name + "-wal"))
    if not wal or not wal.size:
        return b""
    try:
        with path.with_name(path.name + "-shm").open("rb", buffering=0) as index:
            header = index.read(100)
            index.seek(128)  # Skip shared lock bytes, which can be mandatory locks on Windows.
            backfill_attempted = index.read(4)
    except FileNotFoundError as exc:
        raise sqlite3.OperationalError("SQLite cache checkpoint state is unavailable") from exc
    # https://sqlite.org/walformat.html#the_wal_index_header
    # Check nBackfill against nBackfillAttempted so an interrupted checkpoint
    # cannot be mistaken for a complete main-file snapshot.
    if len(header) != 100 or header[12] != 1 or header[96:100] != backfill_attempted:
        raise sqlite3.OperationalError("SQLite cache checkpoint is incomplete")
    return header[32:40] + header[96:100]


@contextmanager
def cached_sqlite(path: Path, **options):
    """Read checkpointed pages without opening WAL or shared-memory sidecars.

    Reject a snapshot if a checkpoint or replacement changed the main file
    during the read. Missing databases have no cached rows.
    """
    path = path.resolve()
    version = _file_version(path)
    if version is None:
        yield None
        return
    checkpoint = _checkpoint_version(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, **options)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        yield db
    if version != _file_version(path) or checkpoint != _checkpoint_version(path):
        raise sqlite3.OperationalError("SQLite cache changed during the read")


@contextmanager
def sqlite_reader(path: Path):
    """Open the usual live reader, or a checkpointed reader for read-only analyses."""
    if storage_is_read_only():
        with cached_sqlite(path) as db:
            yield db
        return
    with closing(connect_sqlite_reader(path)) as db:
        yield db


def connect_sqlite_reader(path: Path, **options):
    """Open a reader for stores that already manage their own connection lifetime."""
    snapshots = _READ_ONLY.get()
    if snapshots is not None:
        connection = snapshots.enter_context(cached_sqlite(path, **options))
        if connection is None:
            raise sqlite3.OperationalError("SQLite cache is missing")
        return connection
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, **options)
