"""MCP account analytics and corrections against a disposable ledger."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

import pandas as pd
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from openinvest.connectors import mcp_server as tools
from openinvest.core import memory_store
from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.db.market_store import MarketStore
from openinvest.services import account_performance, agent_queue
from openinvest.services.news_collection import RawCollection


def _holding(symbol: str, **fields) -> dict:
    return {"symbol": symbol, "kind": "equity", "units": 10, "avg_cost": 10,
            "unit_label": "share", "cost_currency": "CNY", **fields}


def _ledger(*holdings, cash=None, watchlist=()) -> MemoryStore:
    store = MemoryStore()
    store.write("user", "user", {"display_name": "Synthetic account", "risk_tolerance": "Balanced"}, "")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": sym} for sym in watchlist],
                                        "target_allocation_stock": 0.6, "target_allocation_cash": 0.4}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": cash or {}, "holdings": list(holdings)}, "")
    return store


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr("openinvest.db.market_store.DB_PATH", str(tmp_path / "markets.db"))
    store = MarketStore()
    yield store
    store.conn.close()


@pytest.fixture
def rpc(monkeypatch):
    monkeypatch.setattr(tools.mcp.settings, "stateless_http", True)
    monkeypatch.setattr(tools.mcp.settings, "json_response", True)
    monkeypatch.setattr(tools.mcp.settings.transport_security, "enable_dns_rebinding_protection", False)
    monkeypatch.setattr(tools.mcp, "_session_manager", None)
    with TestClient(tools.mcp.streamable_http_app()) as client:
        def request(method, **params):
            response = client.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                                   "MCP-Protocol-Version": "2025-06-18"},
                                   json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert response.status_code == 200, response.text
            return response.json()["result"]
        yield request


def test_uninitialized_and_empty_ledger():
    assert tools.performance()["status"] == "needs_setup"
    assert tools.portfolio_brief()["status"] == "needs_setup"
    assert tools.correlate()["status"] == "needs_setup"
    assert tools.import_holdings(rows=[{"symbol": "AAA", "units": 1}])["status"] == "needs_setup"
    assert tools.delete_holding("AAA", confirm=False)["status"] == "needs_setup"

    _ledger()
    assert tools.performance()["reason"] == "no_ledger"
    brief = tools.portfolio_brief()
    assert brief["holdings"] == [] and brief["recent_decisions"] == []
    assert brief["allocation"]["status"] == "empty"
    corr = tools.correlate()
    assert corr["status"] == "insufficient_data" and corr["reason"] == "fewer_than_two_symbols"
    assert corr["correlation_matrix"] == {} and corr["high_correlation_pairs"] == []


def test_performance_reports_return_drawdown_benchmark_and_dates(market, monkeypatch, rpc):
    store = _ledger(_holding("AAA"))
    store.append_history({"ts_origin": "2026-01-05T10:00:00", "action": "buy", "symbol": "AAA",
                          "units": 10, "currency": "CNY", "price": 10, "funding_source": "external_funding"})
    market.save_generic_price("AAA", "2026-01-05", 10)
    first = tools.performance()
    assert first["status"] == "insufficient_history" and first["reason"] == "fewer_than_2_valuation_days"
    assert first["data_quality"]["days"] == 1 and first["as_of"] == "2026-01-05"

    for day, price in [("2026-01-06", 15), ("2026-01-07", 12)]:
        market.save_generic_price("AAA", day, price)
    market.save_generic_price("BENCH", "2026-01-05", 100)
    market.save_generic_price("BENCH", "2026-01-07", 110)
    monkeypatch.setattr(account_performance, "_benchmark_symbol", lambda: "BENCH")
    monkeypatch.setattr(account_performance, "get_history_data", lambda *_: pd.DataFrame())
    monkeypatch.setattr(account_performance, "_BENCH_REFRESHED", {})
    result = rpc("tools/call", name="performance", arguments={})["structuredContent"]
    assert result == account_performance.build_account_performance()
    assert result["status"] == "ok" and result["twr_all"] == pytest.approx(20)
    assert result["max_drawdown"]["pct"] == pytest.approx(-20)
    assert result["benchmark"]["return_same_window"] == pytest.approx(10)
    assert (result["since"], result["as_of"]) == ("2026-01-05", "2026-01-07")


def test_correlate_uses_pairwise_dates_and_keeps_pairs_when_history_is_missing(monkeypatch, rpc):
    _ledger(_holding("510300", kind="etf"), watchlist=("510300.SS", "BBB", "EMPTY", "THIN", "FLAT", "EARLY"))
    today = date.today()

    def frame(start, periods, scale=1.0, tz=None):
        dates = pd.date_range(start=today - timedelta(days=start), periods=periods, tz=tz)
        return pd.DataFrame({"Close": [100.0 + scale * (i + 3 * (i % 2)) for i in range(periods)]}, index=dates)

    first = frame(42, 40, tz="Asia/Shanghai")
    second = pd.DataFrame({"Close": first["Close"].iloc[5:].to_numpy() * 2},
                          index=first.index[5:].tz_localize(None).tz_localize("America/New_York"))
    history = {"510300.SS": first, "BBB": second, "EMPTY": pd.DataFrame(), "THIN": first.iloc[:12],
               "FLAT": frame(42, 40, scale=0), "EARLY": frame(85, 30)}
    monkeypatch.setattr("openinvest.db.market_store.CachedMarketPrices.get_history_df",
                        lambda self, sym, **kwargs: history[sym])

    result = rpc("tools/call", name="correlate", arguments={})["structuredContent"]
    assert result["status"] == "ok" and result["days"] == 90
    assert result["symbols"] == list(history)
    assert result["correlation_matrix"]["510300.SS"]["BBB"] == 1.0
    assert result["correlation_matrix"]["510300.SS"]["EMPTY"] is None
    assert result["per_symbol_days"]["510300.SS"] == 39
    assert result["pairwise_samples"]["510300.SS"]["BBB"] == 34
    assert result["high_correlation_pairs"] == [{"a": "510300.SS", "b": "BBB", "correlation": 1.0, "samples": 34}]
    assert result["skipped_symbols"] == {"EMPTY": "no_daily_prices", "THIN": "insufficient_returns",
                                         "FLAT": "constant_returns"}
    assert {"a": "510300.SS", "b": "EARLY", "samples": 0, "reason": "insufficient_overlap"} in result["skipped_pairs"]

    short = tools.correlate([" 510300 ", "early"], days=30)
    assert short["symbols"] == ["510300.SS", "EARLY"] and short["status"] == "insufficient_data"
    assert short["skipped_symbols"]["EARLY"] == "no_daily_prices_in_window"


@pytest.mark.parametrize("args", [{"days": 29}, {"days": 366}, {"days": True}, {"symbols": ["X"] * 31}])
def test_correlate_rpc_rejects_out_of_range_arguments(rpc, args):
    assert rpc("tools/call", name="correlate", arguments=args)["isError"]


def test_cli_correlate_retains_sector_and_macro_context(monkeypatch, capfd):
    from openinvest.skill_cmds.analysis_cmds import cmd_correlate

    dates = pd.date_range("2026-01-01", periods=25)
    frame = pd.DataFrame({"Close": [100 + day + day % 2 for day in range(len(dates))]}, index=dates)

    class Ticker:
        def __init__(self, symbol):
            self.info = {"sector": "Synthetic sector", "longName": symbol}

        def history(self, *, period):
            assert period == "3mo"
            return frame.copy()

    monkeypatch.setattr("yfinance.Ticker", Ticker)
    cmd_correlate(Namespace(symbols="AAA,BBB", period="3mo", with_llm=False))
    result = json.loads(capfd.readouterr().out)
    assert result["correlation_matrix"]["AAA"]["BBB"] == 1.0
    assert result["sector_industry"]["AAA"]["sector"] == "Synthetic sector"
    assert result["macro_correlation"]["AAA"] == {"vix": 1.0, "tnx": 1.0, "usdcny": 1.0}


def test_portfolio_brief_is_offline_and_uses_only_public_ledger_fields(market, monkeypatch, rpc):
    secret = "SYNTHETIC_PRIVATE_KEY"
    private_path = "/host/private/unit.service"
    store = _ledger(_holding("AAA", display_name=private_path + secret), cash={"CNY": 200},
                    watchlist=("AAA", "BBB"))
    today = date.today()
    last_session = pd.bdate_range(end=today - timedelta(days=1), periods=1)[0].date()
    market.save_generic_price("AAA", last_session.isoformat(), 20)
    for days, symbol, verdict in [(1, "AAA", "HOLD"), (3, "BBB", "TRIM")]:
        folder = store.root / ".committee" / (today - timedelta(days=days)).isoformat()
        folder.mkdir(parents=True)
        (folder / f"{symbol}.md").write_text(f"**Symbol**: {symbol}\n**Verdict**: {verdict} (confidence 0.7)\n"
                                             f"## CIO Memo\n{private_path} {secret}\n")
    dreams = store.root / ".dreams"
    dreams.mkdir()
    (dreams / "verdict_review.jsonl").write_text('{"source":"live","verdict":"HOLD"}\n')

    def forbidden(*args, **kwargs):
        pytest.fail("Brief triggered a host service probe or market request")

    monkeypatch.setattr("openinvest.scheduler.service_unit.unit_path", forbidden)
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", forbidden)
    result = rpc("tools/call", name="portfolio_brief", arguments={})["structuredContent"]
    assert result["holdings"] == [{"symbol": "AAA", "units": 10, "is_tracking_only": False}]
    assert result["watchlist"] == ["BBB"] and result["pending"] == {"news": 0, "committees": 0}
    assert result["allocation"]["cash"] == {"current_pct": 50.0, "target_pct": 40.0, "drift_pp": 10.0}
    assert result["allocation"]["invested"]["drift_pp"] == -10.0
    assert result["discipline"] == {"hold_rate": 1.0, "verdict_count": 1, "interventions": 0}
    assert [row["verdict"] for row in result["recent_decisions"]] == ["HOLD", "TRIM"]
    serialized = json.dumps(result)
    assert private_path not in serialized and secret not in serialized


def _storage_snapshot(root, *, sqlite_databases=()):
    shared_memory = {p.with_name(p.name + "-shm") for p in sqlite_databases}
    wal_files = {p.with_name(p.name + "-wal") for p in sqlite_databases}
    database_dirs = {p.parent for p in sqlite_databases}
    snapshot = {}
    for path in root.rglob("*"):
        stat = path.stat()
        if path in shared_memory or (path in wal_files and not stat.st_size):
            continue
        snapshot[path.relative_to(root)] = (
            None if path in database_dirs else stat.st_mtime_ns,
            sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
    return snapshot


def test_portfolio_brief_counts_news_committed_to_wal_without_warming_market_cache(tmp_path, monkeypatch, rpc):
    store = _ledger(_holding("AAA"))
    market_path = tmp_path / "market" / "market_data.db"
    monkeypatch.setattr("openinvest.db.market_store.DB_PATH", str(market_path))

    def forbidden(*args, **kwargs):
        pytest.fail("Portfolio brief tried to update the market cache")

    monkeypatch.setattr(MarketStore, "mark_fetched", forbidden)
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", forbidden)
    collection = RawCollection(store.data_root)
    with closing(collection.db):
        collection.register_input({"url": "https://example.invalid/new", "title": "Fresh pending news",
                                   "queued_at": datetime.now(timezone.utc).isoformat()})
        wal = collection.path.with_name(collection.path.name + "-wal")
        assert wal.stat().st_size > 0
        assert len(agent_queue.pending_news_items()) == 1
        before = collection.path.read_bytes(), wal.read_bytes()

        brief = rpc("tools/call", name="portfolio_brief", arguments={})["structuredContent"]

        assert brief["pending"]["news"] == 1
        assert not brief.get("pending_stale")
        assert (collection.path.read_bytes(), wal.read_bytes()) == before
        assert not market_path.parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX directory write permissions")
@pytest.mark.parametrize("active_wal", [False, True], ids=["closed", "active-wal"])
def test_portfolio_brief_reads_news_from_read_only_directory(tmp_path, monkeypatch, rpc, active_wal):
    store = _ledger()
    market_path = tmp_path / "market" / "market_data.db"
    monkeypatch.setattr("openinvest.db.market_store.DB_PATH", str(market_path))
    collection = RawCollection(tmp_path / "producer")
    source = store.data_root / "db" / collection.path.name
    source.parent.mkdir(exist_ok=True)
    with closing(collection.db):
        collection.register_input({"url": "https://example.invalid/unavailable", "title": "Pending news",
                                   "queued_at": datetime.now(timezone.utc).isoformat()})
        if active_wal:
            wal = collection.path.with_name(collection.path.name + "-wal")
            assert wal.stat().st_size > 0
            shutil.copyfile(collection.path, source)
            shutil.copyfile(wal, source.with_name(source.name + "-wal"))
    if not active_wal:
        shutil.copyfile(collection.path, source)
    source.parent.chmod(0o555)
    try:
        if os.access(source.parent, os.W_OK):
            pytest.skip("The test user can bypass directory permissions")
        before = _storage_snapshot(tmp_path)
        brief = rpc("tools/call", name="portfolio_brief", arguments={})["structuredContent"]
        assert brief.get("pending_stale", False) is active_wal
        assert brief["pending"] == {"news": None if active_wal else 1, "committees": 0}
        assert _storage_snapshot(tmp_path) == before
    finally:
        source.parent.chmod(0o755)


@pytest.mark.parametrize("cache_state", ["missing", "closed", "checkpointed"])
def test_analysis_tools_leave_ledger_and_sqlite_data_untouched(tmp_path, monkeypatch, rpc, cache_state):
    store = _ledger(_holding("AAA"), cash={"CNY": 200}, watchlist=("BBB",))
    price_path = tmp_path / "market" / "market_data.db"
    source_path = store.data_root / "db" / "source_snapshots.sqlite"
    monkeypatch.setattr("openinvest.db.market_store.DB_PATH", str(price_path))
    monkeypatch.setattr(account_performance, "_benchmark_symbol", lambda: "BENCH")

    def forbidden(*args, **kwargs):
        pytest.fail("Read-only analysis tried to fetch market data or score interventions")

    monkeypatch.setattr(account_performance, "get_history_data", forbidden)
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", forbidden)
    monkeypatch.setattr("openinvest.jobs.intervention_review.score", forbidden)
    dreams = store.root / ".dreams"
    dreams.mkdir()
    (dreams / "interventions.jsonl").write_text('{"asset":"AAA","date":"2026-01-05"}\n')

    sessions = pd.bdate_range(end=date.today() - timedelta(days=1), periods=26)
    first_day = sessions[0].date().isoformat()
    store.append_history({"ts_origin": f"{first_day}T10:00:00", "action": "buy", "symbol": "AAA",
                          "units": 10, "currency": "CNY", "price": 10, "funding_source": "external_funding"})

    with ExitStack() as connections:
        if cache_state != "missing":
            market = MarketStore()
            connections.enter_context(closing(market.conn))
            for i, stamp in enumerate(sessions):
                day = stamp.date().isoformat()
                value = 100 + i + i % 2
                for symbol, price in (("AAA", value), ("BBB", 2 * value), ("BENCH", value + 5)):
                    market.save_generic_price(symbol, day, price)
            market.mark_fetched("SENTINEL")
            source_path.parent.mkdir()
            news = connections.enter_context(closing(sqlite3.connect(source_path)))
            news.execute("PRAGMA journal_mode=WAL").fetchall()
            news.execute("CREATE TABLE raw_input_snapshots (id TEXT, url TEXT, status TEXT, payload TEXT)")
            entry = {"url": "https://example.invalid/brief", "title": "Synthetic pending news",
                     "queued_at": datetime.now(timezone.utc).isoformat(), "source_snapshot_id": "synthetic-news"}
            entry["content_sha256"] = agent_queue.news_content_hash(entry)
            news.execute("INSERT INTO raw_input_snapshots VALUES (?, ?, 'pending', ?)",
                         (entry["source_snapshot_id"], entry["url"], json.dumps(entry)))
            news.commit()
            if cache_state == "checkpointed":
                for db, path in ((market.conn, price_path), (news, source_path)):
                    assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
                    assert path.with_name(path.name + "-wal").stat().st_size == 0
            else:
                connections.close()

        # Allow SQLite coordination for these existing writable databases only.
        sqlite_databases = () if cache_state == "missing" else (price_path, source_path)
        before = _storage_snapshot(tmp_path, sqlite_databases=sqlite_databases)
        performance = rpc("tools/call", name="performance", arguments={})["structuredContent"]
        assert _storage_snapshot(tmp_path, sqlite_databases=sqlite_databases) == before
        correlation = rpc("tools/call", name="correlate", arguments={"symbols": ["AAA", "BBB", "NONE"]})["structuredContent"]
        assert _storage_snapshot(tmp_path, sqlite_databases=sqlite_databases) == before
        brief = rpc("tools/call", name="portfolio_brief", arguments={})["structuredContent"]
        assert _storage_snapshot(tmp_path, sqlite_databases=sqlite_databases) == before
        assert brief["discipline"]["interventions"] == 1
        assert brief["pending"]["news"] == (0 if cache_state == "missing" else 1)
        assert correlation["skipped_symbols"]["NONE"] == "no_daily_prices"
        if cache_state == "missing":
            assert not price_path.parent.exists()
            assert performance["status"] == "insufficient_history"
            assert correlation["status"] == "insufficient_data"
            assert brief["allocation"]["cost_fallback_count"] == 1
        else:
            assert performance["benchmark"]["symbol"] == "BENCH"
            assert correlation["correlation_matrix"]["AAA"]["BBB"] == 1.0
            assert brief["allocation"]["cost_fallback_count"] == 0


def test_cold_analysis_tools_do_not_create_a_data_directory(tmp_path):
    data_root = tmp_path / "unused-tenant"
    before = _storage_snapshot(tmp_path)
    env = {**os.environ, "INVEST_HOME": str(data_root), "PYTHONDONTWRITEBYTECODE": "1"}
    run = subprocess.run([sys.executable, "-c", """
from openinvest.connectors import mcp_server
from openinvest.utils import exchange_fee

assert mcp_server.performance()['status'] == 'needs_setup'
assert mcp_server.correlate()['status'] == 'needs_setup'
assert mcp_server.portfolio_brief()['status'] == 'needs_setup'
"""], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert _storage_snapshot(tmp_path) == before


def test_ledger_errors_preserve_sqlite_failure_without_exposing_path(monkeypatch, rpc):
    private_path = "/host/private/secret-ledger.db"
    failure = sqlite3.OperationalError(private_path)

    def broken(*args, **kwargs):
        raise failure

    monkeypatch.setattr(account_performance, "build_account_performance", broken)
    with pytest.raises(ToolError, match="database") as caught:
        tools.performance()
    assert caught.value.__cause__ is failure
    result = rpc("tools/call", name="performance", arguments={})
    assert result["isError"] and private_path not in json.dumps(result)


def test_delete_holding_previews_then_deletes_the_normalized_symbol_and_audits(rpc):
    store = _ledger(_holding("510300", kind="etf"), cash={"CNY": 120})
    before = store.path_of("portfolio").read_bytes()
    args = {"symbol": " 510300.ss ", "reason": "Broker statement recorded twice"}
    result = rpc("tools/call", name="delete_holding", arguments={**args, "confirm": False})["structuredContent"]
    assert result["status"] == "preview" and result["deletable"]
    assert result["holding"]["symbol"] == "510300" and result["holding"]["units"] == 10
    assert result["holding"]["cost_currency"] == "CNY"
    assert store.path_of("portfolio").read_bytes() == before and store.read_history() == []

    result = rpc("tools/call", name="delete_holding", arguments={**args, "confirm": True})["structuredContent"]
    assert result == {"status": "ok", "deleted": "510300"}
    pm = PortfolioManager()
    assert not pm.holdings and pm.cash == {"CNY": 120}
    [audit] = store.read_history()
    assert audit["symbol"] == "510300" and audit["action"] == "delete_holding"
    assert audit["reason"] == args["reason"] and audit["source"] == "mcp"
    assert tools.delete_holding("510300.SS", confirm=True)["reason"] == "holding_not_found"
    assert store.read_history() == [audit]


@pytest.mark.parametrize("failed_file", ["portfolio_history.jsonl", "portfolio.md"])
def test_delete_audit_and_portfolio_failures_allow_the_same_key_to_retry(rpc, monkeypatch, failed_file):
    store = _ledger(_holding("AAA"), cash={"CNY": 120})
    store.append_history({"action": "deposit", "symbol": "CNY", "units": 120})
    history_before = store.read_history()
    portfolio_before = store.path_of("portfolio").read_bytes()
    history_file = store.root / "portfolio_history.jsonl"
    history_bytes = history_file.read_bytes()
    original_write = memory_store._atomic_write_text

    def fail(path, *args, **kwargs):
        if path.name == failed_file:
            raise OSError("/private/test-ledger")
        return original_write(path, *args, **kwargs)

    arguments = {"symbol": "AAA", "confirm": True, "idempotency_key": "transaction-retry", "reason": "Duplicate row"}
    with monkeypatch.context() as rejected_write:
        rejected_write.setattr(memory_store, "_atomic_write_text", fail)
        failure = rpc("tools/call", name="delete_holding", arguments=arguments)
        assert failure["isError"] and "/private/test-ledger" not in json.dumps(failure)

    assert store.path_of("portfolio").read_bytes() == portfolio_before
    assert PortfolioManager().holdings.find("AAA") is not None
    assert store.read_history() == history_before
    if failed_file == "portfolio_history.jsonl":
        assert history_file.read_bytes() == history_bytes
    else:
        assert json.loads(history_file.read_bytes().splitlines()[-1])["action"] == "delete_holding_intent"

    assert rpc("tools/call", name="delete_holding", arguments=arguments)["structuredContent"]["status"] == "ok"
    assert not PortfolioManager().holdings and PortfolioManager().cash == {"CNY": 120}
    assert rpc("tools/call", name="delete_holding", arguments=arguments)["structuredContent"]["status"] == "duplicate"
    deposit, deletion = store.read_history()
    assert deposit == history_before[0]
    assert (deletion["action"], deletion["symbol"], deletion["reason"]) == ("delete_holding", "AAA", "Duplicate row")


def test_delete_requires_literal_confirmation_and_symbol(rpc):
    store = _ledger(_holding("AAA"))
    for invalid in ({"symbol": "AAA"}, {"confirm": True}, {"symbol": "AAA", "confirm": "true"}):
        assert rpc("tools/call", name="delete_holding", arguments=invalid)["isError"]
    assert tools.delete_holding(" ", confirm=True)["reason"] == "invalid_symbol"
    assert PortfolioManager().holdings.find("AAA") and not store.read_history()


def test_delete_refuses_an_ambiguous_alias_and_a_fund_with_pending_orders():
    _ledger(_holding("0700.HK"), _holding("00700.HK"), _holding("110020", kind="fund", units=0,
            extra={"pending_orders": [{"status": "placed", "amount": 100, "order_id": "P1"}]}))
    assert tools.delete_holding("000700.hk", confirm=True)["reason"] == "ambiguous_symbol"
    preview = tools.delete_holding("fund:110020", confirm=False)
    assert preview["status"] == "preview" and not preview["deletable"]
    assert preview["pending_fund_orders"] == 1
    assert tools.delete_holding("fund:110020", confirm=True)["reason"] == "pending_fund_orders"
    assert len(PortfolioManager().holdings) == 3


def test_import_previews_and_applies_new_holdings_without_overwriting(rpc):
    store = _ledger(_holding("510300", kind="etf"), _holding("110020", kind="fund"), cash={"CNY": 420})
    before = store.path_of("portfolio").read_bytes()
    rows = [{"symbol": "510300.ss", "units": 99}, {"symbol": "fund:110020", "units": 15},
            {"symbol": " aaa ", "units": 12, "avg_cost": 15, "kind": "stock"}, {"symbol": "AAA", "units": 99}]
    preview = rpc("tools/call", name="import_holdings", arguments={"rows": rows})["structuredContent"]
    assert preview["status"] == "preview" and preview["dry_run"] and not preview["committed"]
    assert preview["added_rows"] == [{"symbol": "AAA", "kind": "equity", "units": 12,
                                     "avg_cost": 15, "cost_currency": "CNY"}]
    assert preview["skipped_holdings"] == ["510300.SS", "FUND:110020", "AAA"]
    assert store.path_of("portfolio").read_bytes() == before and store.read_history() == []

    result = rpc("tools/call", name="import_holdings", arguments={"rows": rows, "dry_run": False})["structuredContent"]
    assert result["status"] == "ok" and result["committed"] and result["added_holdings"] == ["AAA"]
    pm = PortfolioManager()
    assert pm.cash == {"CNY": 420} and pm.holdings.find("510300")["units"] == 10
    assert pm.holdings.find("AAA")["units"] == 12
    assert tools.import_holdings(rows=rows, dry_run=False)["added_holdings"] == []
    assert store.read_history() == []


@pytest.mark.parametrize("input_rows", [
    {"rows": [{"symbol": "GOOD", "units": 0.125}, {"symbol": "BAD", "units": 0}]},
    {"csv_text": "symbol,units\nGOOD,0.125\nBAD,0.00\n"},
])
def test_import_zero_units_rejects_batch_and_allows_correction(input_rows):
    store = _ledger(cash={"CNY": 91})
    original = store.path_of("portfolio").read_bytes()
    for dry_run in (True, False):
        failed = tools.import_holdings(**input_rows, dry_run=dry_run, idempotency_key="qty-test")
        assert failed["status"] == "validation_failed" and not failed["committed"]
        assert failed["errors"][0]["row"] == 2 and failed["errors"][0]["field"] == "units"
        assert store.path_of("portfolio").read_bytes() == original
    ok = tools.import_holdings(rows=[{"symbol": "BAD", "units": 2}], dry_run=False, idempotency_key="qty-test")
    assert ok["committed"] and ok["added_holdings"] == ["BAD"]
    assert PortfolioManager().cash_amount("CNY") == 91


def test_import_reports_existing_zero_without_overwriting_or_consuming_key():
    store = _ledger(_holding("510300", kind="etf", units=0), cash={"CNY": 123})
    original = store.path_of("portfolio").read_bytes()
    for dry_run in (True, False):
        result = tools.import_holdings(rows=[{"symbol": "510300.SS", "units": 25}],
                                       dry_run=dry_run, idempotency_key="retry-after-conflict")
        assert result["status"] == "validation_failed" and not result["committed"]
        assert result["skipped_zero_units"] == ["510300.SS"]
        assert store.path_of("portfolio").read_bytes() == original
    assert store.read_history() == []


def test_import_preserves_watch_and_unsettled_fund_order(monkeypatch):
    from openinvest.utils import eastmoney_fund

    monkeypatch.setattr(eastmoney_fund, "fetch_fund_profile", lambda *a, **kw: {"基金类型": "混合型-偏股"})
    store = _ledger(_holding("AAA", units=0, is_tracking_only=True), cash={"CNY": 900})
    pm = PortfolioManager(store)
    pending = pm.place_fund_order("123456", 500, "CNY", order_ts="2026-01-05T10:00:00")
    assert pending["status"] == "ok" and pm.cash_amount("CNY") == 400
    raw, history = store.path_of("portfolio").read_bytes(), store.read_history()
    result = tools.import_holdings(rows=[{"symbol": "AAA", "units": 4},
                                         {"symbol": "FUND:123456", "units": 25}], dry_run=False)
    assert not result["committed"] and result["skipped_zero_units"] == ["AAA", "FUND:123456"]
    assert store.path_of("portfolio").read_bytes() == raw and store.read_history() == history


def test_import_literal_csv_reuses_kind_and_gold_booking():
    _ledger()
    text = '\ufeffSymbol,units,avg_cost,cost_currency,unit_label,display_name\r\ngc=f,2,900,cny,g,"Gold, retail"\r\n'
    assert tools.import_holdings(csv_text=text)["status"] == "preview"
    assert tools.import_holdings(csv_text=text, dry_run=False)["committed"]
    [holding] = list(PortfolioManager().holdings)
    assert holding["symbol"] == "GC=F" and holding["proxy_kind"] == "gold_cny_per_gram"
    assert holding["display_name"] == "Gold, retail" and holding["unit_label"] == "克"


def test_import_reports_validation_errors_without_committing_any_rows():
    store = _ledger()
    before = store.path_of("portfolio").read_bytes()
    rows = [{"symbol": "AAA", "units": 1}, {"symbol": "BBB", "units": -1}, {"symbol": "CCC", "units": "nan"},
            {"symbol": "DDD", "units": True}, {"symbol": "EEE", "units": 1, "path": "/private/file"},
            {"symbol": "GC=F", "units": 1, "cost_currency": "USD", "unit_label": "oz"},
            {"symbol": "/private/file", "units": 1}, {"symbol": "FUND:110020", "units": 1, "cost_currency": "AUD"}]
    result = tools.import_holdings(rows=rows, dry_run=False)
    assert result["status"] == "validation_failed" and not result["committed"]
    assert result["added_holdings"] == ["AAA"]
    assert {error["row"] for error in result["errors"]} == set(range(2, 9))
    assert {"row": 8, "field": "cost_currency", "code": "fund_requires_cny"} in result["errors"]
    assert "/private/file" not in json.dumps(result)
    assert store.path_of("portfolio").read_bytes() == before


@pytest.mark.parametrize(("args", "reason"), [
    ({}, "provide_rows_or_csv_text"),
    ({"rows": [], "csv_text": "symbol,units"}, "provide_rows_or_csv_text"),
    ({"rows": []}, "empty_import"),
    ({"csv_text": "symbol,units\n"}, "empty_import"),
    ({"csv_text": "units,path\n1,private"}, "invalid_csv_header"),
    ({"csv_text": 'symbol,units\n"AAA,1'}, "invalid_csv"),
    ({"rows": [{"symbol": "AAA", "units": 1}] * 501}, "too_many_rows"),
    ({"csv_text": "symbol,units\n" + "AAA,1\n" * 501}, "too_many_rows"),
    ({"rows": [{"symbol": "AAA", "units": 1, "display_name": "界" * 100_000}]}, "payload_too_large"),
    ({"csv_text": "symbol,units,display_name\nAAA,1," + "界" * 100_000}, "payload_too_large"),
])
def test_import_rejects_bad_or_oversized_payloads(args, reason):
    result = tools.import_holdings(**args, dry_run=False)
    assert result == {"status": "error", "reason": reason, "committed": False}


def test_import_rpc_rejects_file_arguments_and_requires_literal_false(tmp_path, rpc):
    store = _ledger()
    canary = tmp_path / "private.csv"
    canary.write_text("symbol,units\nPRIVATE,42\n")
    valid = {"rows": [{"symbol": "AAA", "units": 1}], "dry_run": False}
    for key in ("path", "file", "file_path", "url"):
        result = rpc("tools/call", name="import_holdings", arguments={**valid, key: str(canary)})
        assert result["isError"] and str(canary) not in json.dumps(result)
    malformed = rpc("tools/call", name="import_holdings", arguments={**valid, "dry_run": "false"})
    assert malformed["isError"]
    literal = rpc("tools/call", name="import_holdings", arguments={"csv_text": str(canary), "dry_run": False})
    assert literal["structuredContent"]["reason"] == "invalid_csv_header"
    schema = next(t["inputSchema"] for t in rpc("tools/list")["tools"] if t["name"] == "import_holdings")
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"rows", "csv_text", "dry_run", "idempotency_key"}
    assert not PortfolioManager().holdings and not store.read_history()


def test_two_imports_recheck_conflicts_in_the_locked_ledger():
    _ledger()
    with ThreadPoolExecutor(2) as pool:
        def commit(number):
            return tools.import_holdings(rows=[{"symbol": "AAA", "units": number},
                                               {"symbol": f"OTHER{number}", "units": number}], dry_run=False)
        first, second = pool.map(commit, [1, 2])
    assert sum("AAA" in result["added_holdings"] for result in (first, second)) == 1
    assert {h["symbol"] for h in PortfolioManager().holdings} == {"AAA", "OTHER1", "OTHER2"}


def test_keyed_write_retries_ignore_later_changes_to_the_same_holding():
    store = _ledger()
    rows = [{"symbol": "AAA", "units": 2}]
    assert not tools.import_holdings(rows=rows, idempotency_key="import-1")["committed"]
    assert tools.import_holdings(rows=rows, idempotency_key="import-1", dry_run=False)["committed"]

    assert tools.delete_holding("AAA", confirm=False, idempotency_key="delete-1")["status"] == "preview"
    assert tools.delete_holding("AAA", confirm=True, idempotency_key="delete-1")["status"] == "ok"
    assert tools.import_holdings(rows=rows, dry_run=False, idempotency_key="import-1")["status"] == "duplicate"
    assert not PortfolioManager().holdings

    tools.import_holdings(rows=rows, dry_run=False, idempotency_key="import-2")
    assert tools.delete_holding("AAA", confirm=True, idempotency_key="delete-1")["status"] == "duplicate"
    assert PortfolioManager().holdings.find("AAA")["units"] == 2
    assert [item["action"] for item in store.read_history()] == ["delete_holding"]



@pytest.mark.parametrize("value", ["0", None])
def test_import_reports_missing_or_text_zero_as_an_existing_zero(value):
    old = _holding("AAA", units=value)
    if value is None:
        old.pop("units")
    store = _ledger(old)
    original = store.path_of("portfolio").read_bytes()
    report = tools.import_holdings(rows=[{"symbol": "AAA", "units": 25}], dry_run=False, idempotency_key="K")
    assert report["committed"] is False and report["skipped_zero_units"] == ["AAA"]
    assert store.path_of("portfolio").read_bytes() == original
