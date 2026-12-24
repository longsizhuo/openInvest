"""From an isolated ledger and synchronous market snapshot to estimated post-trade NAV risk."""
from __future__ import annotations

import json
import math
from datetime import date, timedelta

import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.services import portfolio_risk, rebalance_plan


def _ledger(tmp_path, cash, holdings, managed):
    store = MemoryStore(tmp_path / "memory")
    store.write("user", "user", {"display_name": "T", "risk_tolerance": "Balanced"}, "")
    store.write("strategy", "strategy", {
        "target_allocation_stock": 1, "target_allocation_cash": 0,
        "target_assets": [{"symbol": s} for s in managed],
    }, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": cash, "holdings": holdings}, "")
    return PortfolioManager(store)


def _holding(symbol, units, currency="CNY", kind="equity", **details):
    return {"symbol": symbol, "units": units, "cost_currency": currency, "kind": kind, **details}


def _market(monkeypatch, marks):
    """All assets share one return factor, making portfolio sigma hand-calculable."""
    def load(holdings, base, *, frequency):
        assert set(holdings) == marks.keys()
        assert base == "CNY"
        symbols = list(holdings)
        # Repeated symmetric returns, normalized to the exact annual sample volatility.
        scale = math.sqrt(19 / (20 * (252 if frequency == "daily" else 52)))
        step = timedelta(days=1 if frequency == "daily" else 7)
        dates = [(date(2026, 1, 2) + step * i).isoformat() + "T08:00:00+00:00" for i in range(21)]
        panel = {
            "assets": symbols, "intervals": list(zip(dates, dates[1:])),
            "returns": [[(-1)**i * marks[s][3] * scale for s in symbols] for i in range(20)],
        }
        return {
            "status": "ok", "panel": panel, "valuation_at": dates[-1],
            "valuation": {s: {"price": price, "currency": currency, "fx": rate}
                          for s, (price, currency, rate, _) in marks.items()},
            "snapshot": {"base_currency": base, "as_of": dates[-1],
                         "assets": {s: {"instrument_type": "EQUITY"} for s in symbols}},
            "coverage": {"frequency": frequency, "common_intervals": 20},
        }

    monkeypatch.setattr(portfolio_risk, "load_return_panel", load)


@pytest.mark.parametrize("mode", ["hybrid", "sell_to_rebalance"])
def test_target_and_attainable_risk_after_lots_fees_and_mode(tmp_path, monkeypatch, mode):
    symbol = "510300.SS"
    _market(monkeypatch, {symbol: (10.0, "CNY", 1.0, 0.20)})
    pm = _ledger(tmp_path, {"CNY": 3000}, [_holding(symbol, 900, kind="etf")], [symbol])
    result = rebalance_plan.build_rebalance_plan(mode, 0, pm=pm, target_vol=0.092, fee_bps=100)
    assert result["status"] == "ok"
    assert result["total_value"] == 12000
    risk = result["risk"]
    assert risk["current"]["volatility"] == pytest.approx(0.15)
    assert risk["theoretical"]["weights"][symbol] == pytest.approx(0.46)
    assert risk["theoretical"]["volatility"] == pytest.approx(0.092)
    row, = result["rows"]
    if mode == "hybrid":
        assert row["action"] == "NONE"
        assert result["totals"]["fees"] == 0
        assert risk["achievable"]["volatility"] == pytest.approx(0.15)
        assert risk["achievable"]["gap"] == pytest.approx(-0.058)
    else:
        # The target calls for 348 shares sold; 100-share lots allow only 300.
        assert (row["action"], row["units"], row["amount"]) == ("SELL", 300, 3000)
        assert result["totals"]["fees"] == 30
        assert result["totals"]["total_value_after"] == 11970
        assert result["totals"]["cash_after"] == 5970
        assert risk["achievable"]["weights"][symbol] == pytest.approx(6000 / 11970)
        assert risk["achievable"]["volatility"] == pytest.approx(0.20 * 6000 / 11970)
    assert pm.cash == {"CNY": 3000}
    assert pm.holdings[0]["units"] == 900


def test_foreign_security_proceeds_remain_exposed_to_settlement_currency(tmp_path, monkeypatch):
    _market(monkeypatch, {"ACME": (10.0, "USD", 5.0, 0.30), "CASH:USD": (1.0, "USD", 5.0, 0.10)})
    pm = _ledger(tmp_path, {"CNY": 1000}, [_holding("ACME", 20, "USD")], ["ACME"])
    result = rebalance_plan.build_rebalance_plan("sell_to_rebalance", 0, pm=pm, target_vol=0.075, fee_bps=100)
    assert result["status"] == "ok"
    row, = result["rows"]
    assert (row["action"], row["units"], row["amount"]) == ("SELL", 15, 750)
    assert row["amount_currency"] == row["fee_currency"] == "CNY" and row["currency"] == "USD"
    assert result["totals"]["cash_after_by_currency"] == {"CNY": 1000, "USD": 148.5}
    assert result["total_value"] == 2000
    assert result["totals"]["total_value_after"] == 1992.5
    current, actual = result["risk"]["current"], result["risk"]["achievable"]
    assert current["volatility"] == pytest.approx(0.15)
    assert actual["weights"] == pytest.approx({"ACME": 250 / 1992.5, "CASH:USD": 742.5 / 1992.5})
    assert actual["volatility"] == pytest.approx((0.30 * 250 + 0.10 * 742.5) / 1992.5)


def test_frozen_units_unmanaged_and_pending_stay_in_full_portfolio(tmp_path, monkeypatch):
    fund = "FUND:110020"
    _market(monkeypatch, {fund: (10.0, "CNY", 1.0, 0.1), "OTHER": (4.0, "CNY", 1.0, 0.1)})
    pending = {"pending_orders": [{"status": "placed", "currency": "CNY", "amount": 200}]}
    pm = _ledger(tmp_path, {"CNY": 400}, [
        _holding(fund, 100, kind="fund", frozen_units=20, extra=pending), _holding("OTHER", 100),
    ], [fund])
    result = rebalance_plan.build_rebalance_plan("sell_to_rebalance", 0, pm=pm, target_vol=0, fee_bps=0)
    assert result["status"] == "ok"
    row, = result["rows"]
    assert (row["symbol"], row["action"], row["units"]) == (fund, "SELL", 80)
    assert result["total_value"] == 2000
    assert result["totals"]["cash_after"] == 1200
    assert result["risk"]["current"]["volatility"] == pytest.approx(0.08)
    for scenario in ["theoretical", "achievable"]:
        assert result["risk"][scenario]["weights"] == pytest.approx({fund: 0.2, "OTHER": 0.2})
        assert result["risk"][scenario]["volatility"] == pytest.approx(0.04)


def test_coverage_failure_preserves_unmanaged_holding_and_withholds_risk(tmp_path, monkeypatch):
    def incomplete(holdings, base, *, frequency):
        assert set(holdings) == {"510300.SS", "SUSPENDED"}
        return {
            "status": "insufficient_coverage", "snapshot": {"base_currency": base},
            "coverage": {"assets": {"510300.SS": {"eligible_endpoints": 20},
                                    "SUSPENDED": {"eligible_endpoints": 0}}},
        }

    monkeypatch.setattr(portfolio_risk, "load_return_panel", incomplete)
    pm = _ledger(tmp_path, {}, [_holding("510300.SS", 100), _holding("SUSPENDED", 100)], ["510300.SS"])
    result = rebalance_plan.build_rebalance_plan("hybrid", 0, pm=pm, target_vol=0.10, fee_bps=0)
    assert result["status"] == "insufficient_coverage"
    assert result["coverage"]["assets"]["SUSPENDED"]["eligible_endpoints"] == 0
    assert "risk" not in result and "rows" not in result


def test_cli_and_mcp_expose_same_readonly_risk_preview(tmp_path, monkeypatch, capfd):
    from openinvest import cli
    from openinvest.connectors import mcp_server

    _market(monkeypatch, {"510300.SS": (10, "CNY", 1, 0.20)})
    pm = _ledger(tmp_path, {"CNY": 2000}, [_holding("510300.SS", 800)], ["510300.SS"])
    monkeypatch.setattr(rebalance_plan, "PortfolioManager", lambda: pm)
    args = cli.build_parser().parse_args([
        "rebalance_plan", "--target-vol", "0.1", "--fee-bps", "10", "--frequency", "weekly",
        "--shrinkage", "0.25", "--mode", "sell_to_rebalance", "--band-pct", "0",
    ])
    args.func(args)
    via_cli = json.loads(capfd.readouterr().out)
    via_mcp = mcp_server.rebalance_plan("sell_to_rebalance", 0, 0.1, 10, "weekly", 0.25)
    assert via_cli["risk"] == via_mcp["risk"]
    assert via_cli["risk"]["covariance"]["frequency"] == "weekly"
    assert via_cli["risk"]["covariance"]["shrinkage"] == 0.25
    assert via_cli["risk"]["achievable"]["volatility"] == pytest.approx(0.2 * 5000 / 9997)


def test_base_cash_cannot_fund_foreign_buy_without_an_fx_trade(tmp_path, monkeypatch):
    _market(monkeypatch, {"ACME": (10, "USD", 5, 0.30), "CASH:USD": (1, "USD", 5, 0.10)})
    pm = _ledger(tmp_path, {"CNY": 3000}, [_holding("ACME", 20, "USD")], ["ACME"])
    result = rebalance_plan.build_rebalance_plan("cash_only", 0, pm=pm, target_vol=0.15, fee_bps=10)
    assert result["status"] == "ok"
    assert result["risk"]["theoretical"]["weights"]["ACME"] == pytest.approx(0.25)
    row, = result["rows"]
    assert row["action"] == "NONE"
    assert result["risk"]["achievable"]["volatility"] == pytest.approx(0.075)
    assert result["totals"]["fees"] == 0


def test_native_cash_counts_toward_strategy_reserve(tmp_path, monkeypatch):
    _market(monkeypatch, {"ACME": (10, "USD", 5, 0.30), "CASH:USD": (1, "USD", 5, 0.10)})
    pm = _ledger(tmp_path, {}, [_holding("ACME", 100, "USD")], ["ACME"])
    pm.strategy.metadata.update(target_allocation_stock=0.7, target_allocation_cash=0.3)
    result = rebalance_plan.build_rebalance_plan("sell_to_rebalance", 0, pm=pm, target_vol=0.30, fee_bps=0)
    assert result["status"] == "ok"
    assert result["totals"]["cash_after_by_currency"]["USD"] == pytest.approx(300.)
    assert result["risk"]["achievable"]["weights"] == pytest.approx({"ACME": 0.7, "CASH:USD": 0.3})
    assert result["risk"]["achievable"]["volatility"] == pytest.approx(.24)


def test_existing_foreign_cash_can_fund_same_currency_buy(tmp_path, monkeypatch):
    _market(monkeypatch, {"ACME": (10, "USD", 5, 0.30), "CASH:USD": (1, "USD", 5, 0.10)})
    pm = _ledger(tmp_path, {"USD": 1000}, [_holding("ACME", 100, "USD")], ["ACME"])
    result = rebalance_plan.build_rebalance_plan("hybrid", 0, pm=pm, target_vol=.25, fee_bps=0)
    assert result["status"] == "ok"
    assert result["rows"][0]["units"] == 50 and result["rows"][0]["action"] == "BUY"
    assert result["risk"]["achievable"]["volatility"] == pytest.approx(.25)


def test_only_base_cash_has_zero_risk_and_no_direction_to_scale(tmp_path, monkeypatch):
    def unexpected_history(*args, **kwargs):
        pytest.fail("base cash requires no market history")

    monkeypatch.setattr(portfolio_risk, "load_return_panel", unexpected_history)
    pm = _ledger(tmp_path, {"CNY": 1000}, [], ["ACME"])
    result = rebalance_plan.build_rebalance_plan(pm=pm, target_vol=.10, fee_bps=10)
    assert result["status"] == "ok" and result["totals"]["n_trades"] == 0
    assert result["risk"]["achievable"]["volatility"] == 0
    assert result["risk"]["achievable"]["gap"] == .10
