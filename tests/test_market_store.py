import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from openinvest.db import market_store
from openinvest.utils.read_only import read_only_storage, sqlite_snapshot

def test_wal_truncated_on_new_connection(tmp_path, monkeypatch):
    """#104：进程启动（新 MarketStore）自动 wal_checkpoint(TRUNCATE) 回收膨胀。"""
    import os
    import openinvest.db.market_store as ms_mod
    db = tmp_path / "m.db"
    monkeypatch.setattr(ms_mod, "DB_PATH", str(db))
    s1 = ms_mod.MarketStore()
    for i in range(300):
        s1.save_generic_price("T", f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}", 1.0 + i)
    wal = db.with_name(db.name + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    s2 = ms_mod.MarketStore()  # 新连接 init 应截断 WAL
    assert wal.stat().st_size == 0


def test_close_only_write_keeps_backfilled_ohlcv(tmp_path, monkeypatch):
    """#231：只传 close 的写入（gold_price 现价缓存 / betashares NAV 兜底）不得把
    同日已回填的 high/low/volume 冲成 NULL（旧 INSERT OR REPLACE 会，ATR/RVOL 静默退化）。"""
    import openinvest.db.market_store as ms_mod
    monkeypatch.setattr(ms_mod, "DB_PATH", str(tmp_path / "m.db"))
    s = ms_mod.MarketStore()
    s.save_generic_price("GC=F", "2026-10-06", 4189.6, high=4212.4, low=4130.7, volume=119331.0)
    s.save_generic_price("GC=F", "2026-10-06", 4190.0)  # gold_price 同日 close-only 刷新
    s.save_ndq_snapshot("2026-10-06", 55.0, {}, [], [])  # betashares NAV 同款
    s.save_generic_price("NDQ.AX", "2026-10-06", 54.9, high=55.5, low=54.1, volume=1e5)
    s.save_ndq_snapshot("2026-10-06", 55.0, {}, [], [])
    rows = dict(
        (r[0], r[1:]) for r in s.conn.execute(
            "SELECT symbol, close, source, high, low, volume FROM daily_prices")
    )
    assert rows["GC=F"] == (4190.0, "yfinance", 4212.4, 4130.7, 119331.0)  # close 后写者赢，OHLCV 保留
    assert rows["NDQ.AX"] == (55.0, "betashares_scraper", 55.5, 54.1, 1e5)
    # 新值非 NULL 时照常覆盖（日常全 OHLCV 刷新）
    s.save_generic_price("GC=F", "2026-10-06", 4191.0, high=4220.0, low=4100.0, volume=2.0)
    assert s.conn.execute(
        "SELECT close, high, low, volume FROM daily_prices WHERE symbol='GC=F'"
    ).fetchone() == (4191.0, 4220.0, 4100.0, 2.0)


def test_wal_checkpoint_errors_propagate(tmp_path, monkeypatch):
    monkeypatch.setattr(market_store, "DB_PATH", str(tmp_path / "m.db"))
    connection = Mock()
    error = sqlite3.OperationalError("checkpoint I/O error")

    def execute(statement):
        if statement == "PRAGMA wal_checkpoint(TRUNCATE)":
            raise error
        return Mock()

    connection.execute.side_effect = execute
    monkeypatch.setattr(market_store.sqlite3, "connect", lambda *args, **kwargs: connection)
    with pytest.raises(sqlite3.OperationalError) as caught:
        market_store.MarketStore()
    assert caught.value is error
    connection.close.assert_called_once()


@pytest.mark.parametrize(("column_added", "error_text", "migration_succeeds"), [
    (True, None, True),
    (False, "duplicate column name: high", False),
    (False, "disk I/O error", False),
    (True, "disk I/O error", False),
])
def test_migration_only_ignores_a_verified_concurrent_addition(tmp_path, column_added, error_text, migration_succeeds):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as connection, closing(sqlite3.connect(path)) as competing_writer:
        connection.execute("CREATE TABLE daily_prices (symbol TEXT, date TEXT, close REAL)")
        connection.commit()
        cursor = connection.cursor()

        def execute(statement):
            if statement == "ALTER TABLE daily_prices ADD COLUMN high REAL":
                if column_added:
                    competing_writer.execute(statement)
                    competing_writer.commit()
                if error_text is not None:
                    raise sqlite3.OperationalError(error_text)
            return cursor.execute(statement)

        hooked_cursor = Mock(wraps=cursor)
        hooked_cursor.execute.side_effect = execute
        store = market_store.MarketStore(lazy=True)
        store._connection = Mock(wraps=connection)
        store._connection.cursor.return_value = hooked_cursor
        if migration_succeeds:
            store._migrate_ohlcv_columns()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(daily_prices)")}
            assert {"high", "low", "volume", "close_raw"} <= columns
        else:
            with pytest.raises(sqlite3.OperationalError, match=error_text):
                store._migrate_ohlcv_columns()


def test_snapshot_reader_supports_legacy_close_schema_without_migrating(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(market_store, "DB_PATH", str(path))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE daily_prices (symbol TEXT, date TEXT, close REAL)")
        connection.execute("INSERT INTO daily_prices VALUES ('AAA', '2026-01-05', 12.5)")
    before = path.read_bytes()
    with read_only_storage(), market_store.market_price_snapshot() as prices:
        frame = prices.get_history_df("AAA")
        assert tuple(frame.columns) == ("Close",) and frame["Close"].tolist() == [12.5]
        assert prices.get_close_pair_df("AAA").empty
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


def test_snapshot_reader_reads_committed_wal_and_holds_a_consistent_view(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    monkeypatch.setattr(market_store, "DB_PATH", str(path))
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL").fetchall()
        with writer:
            writer.execute("CREATE TABLE daily_prices (symbol TEXT, date TEXT, close REAL)")
            writer.execute("INSERT INTO daily_prices VALUES ('AAA', '2026-01-05', 12.5)")
        with market_store.market_price_snapshot() as prices:
            assert prices.get_history_df("AAA")["Close"].tolist() == [12.5]
            with writer:
                writer.execute("UPDATE daily_prices SET close=13.0")
            assert prices.get_history_df("AAA")["Close"].tolist() == [12.5]
        with market_store.market_price_snapshot() as prices:
            assert prices.get_history_df("AAA")["Close"].tolist() == [13.0]


def test_snapshot_stays_consistent_when_empty_wal_gets_concurrent_commit_and_checkpoint(tmp_path):
    path = tmp_path / "pair.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL").fetchall()
        with writer:
            writer.execute("CREATE TABLE first_value (value INTEGER)")
            writer.execute("CREATE TABLE second_value (value INTEGER)")
            writer.execute("INSERT INTO first_value VALUES (1)")
            writer.execute("INSERT INTO second_value VALUES (1)")
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        assert path.with_name(path.name + "-wal").stat().st_size == 0

        with sqlite_snapshot(path) as reader:
            first = reader.execute("SELECT value FROM first_value").fetchone()[0]
            with writer:
                writer.execute("UPDATE first_value SET value=2")
                writer.execute("UPDATE second_value SET value=2")
            writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            second = reader.execute("SELECT value FROM second_value").fetchone()[0]
            assert (first, second) == (1, 1)

        with sqlite_snapshot(path) as reader:
            assert reader.execute("SELECT first_value.value, second_value.value FROM first_value, second_value").fetchone() == (2, 2)


def test_snapshot_enables_query_only_and_leaves_tables_unchanged(tmp_path):
    path = tmp_path / "market.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE daily_prices (symbol TEXT, date TEXT, close REAL)")
    before = path.read_bytes()
    with sqlite_snapshot(path) as reader:
        assert reader.execute("PRAGMA query_only").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM daily_prices")
    assert path.read_bytes() == before


def test_snapshot_propagates_corrupt_database_errors(tmp_path):
    path = tmp_path / "market.db"
    path.write_bytes(b"not a SQLite database\n" * 200)
    with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
        with sqlite_snapshot(path):
            pytest.fail("An invalid database was used")
