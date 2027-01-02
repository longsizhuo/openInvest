"""Bind only the paths of a pre-imported pytest process to its temporary tree.

The CLI integration tests exercise the actual pre-import boundary in clean
child interpreters. No application guard or price reader is patched here.
"""

from openinvest import paths
from openinvest.core import memory_store
from openinvest.db import market_store, trades_db, insights_db
from openinvest.utils import exchange_fee
from scripts.backtest_runner import prepare_workspace


def bind_workspace(monkeypatch, tmp_path):
    for key in (
        "INVEST_HOME",
        "OPENINVEST_BACKTEST_ROOT",
        "PYTHON_DOTENV_DISABLED",
        "INVEST_EMBEDDED_SCHEDULER",
    ):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv(key, "")
    # conftest creates a live-cache path below tmp_path for ordinary tests.
    monkeypatch.delenv("OPENINVEST_SHARED_CACHE_DIR", raising=False)
    for module in (paths, memory_store, market_store, trades_db, insights_db):
        monkeypatch.setattr(module, "INVEST_ROOT", tmp_path)
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setattr(market_store, "DB_PATH", str(tmp_path / "db/market_data.db"))
    monkeypatch.setattr(trades_db, "DB_PATH", str(tmp_path / "db/trades.db"))
    monkeypatch.setattr(insights_db, "DEFAULT_DB_PATH", str(tmp_path / "db/insights.db"))
    monkeypatch.setattr(exchange_fee, "_STORE", market_store.MarketStore(lazy=True))
    prepare_workspace(tmp_path)
    return exchange_fee._STORE


def date_fixture_prices(store):
    """Synthetic prices in these tests are stipulated to be visible on their stated dates."""
    with store.conn:
        store.conn.execute("UPDATE daily_price_versions SET observed_at=date || 'T18:00:00+00:00'")
