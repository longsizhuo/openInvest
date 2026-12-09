from contextlib import closing
import sqlite3

import pytest

from openinvest.services import chronos_cache, market_cache
from openinvest.utils import equibles


def test_default_cache_location_uses_wal_and_corrupt_database_errors_are_visible(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("OPENINVEST_SHARED_CACHE_DIR")
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path)
    cache = market_cache.MarketCache()
    assert cache.path.parent == tmp_path / "db"
    assert cache.get("jawz", "2026-12-05") is None and not cache.path.exists()
    cache.put("jawz", "2026-12-05", {"dashboard": {}})
    with closing(sqlite3.connect(cache.path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    cache.path.write_bytes(b"a corrupt cache file")
    with pytest.raises(sqlite3.DatabaseError):
        cache.get("jawz", "2026-12-05")
    assert chronos_cache.lookup_chronos_risk("AAA").summary() == {"status": "unavailable", "reason": "cache_error"}
    assert "Chronos cache lookup/fill failed (DatabaseError)" in caplog.text
    monkeypatch.setenv("EQUIBLES_API_KEY", "test-key")
    assert equibles.build_fundamentals_brief("600519.SS") == ""
    assert "Equibles GetFinancialStatement XSHG:600519 skipped (DatabaseError)" in caplog.text
