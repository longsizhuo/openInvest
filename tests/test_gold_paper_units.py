"""Paper gold uses ounce exposure. Only real, user-reported fills belong to a ledger."""
import json

import pandas as pd
import pytest

from openinvest.core import paper_trade_simulator as paper


D1, D2 = "2026-11-10", "2026-11-11"


def test_paper_round_trip_and_legacy_transactions_keep_their_ounce_units(monkeypatch):
    monkeypatch.setattr(paper, "get_history_data", lambda *a, **kw: pd.DataFrame({"Close": [3110.35]}))
    monkeypatch.setattr(paper, "get_fx_rate", lambda a, b, **kw: 7.0 if a == "USD" else 1.0)
    sim = paper.PaperTradeSimulator(D1, initial_cash_cny=7000)
    bought = sim.execute_verdict(D1, "GC=F", {"verdict": "BUY", "alloc_cny": 7000})
    assert bought.units == pytest.approx(10 / 31.1035)
    assert bought.price == pytest.approx(700 * 31.1035)
    snapshot = json.loads(json.dumps(sim.serialize()))
    row = snapshot["transactions"][0]
    holding = snapshot["final_holdings"]["GC=F"]
    assert bought.paper_basis == row["paper_basis"] == holding["paper_basis"]
    assert row["paper_basis"]["quantity_unit"] == "troy_oz"
    assert row["paper_basis"]["price_unit"] == "CNY/troy_oz"
    assert holding["avg_cost"] == bought.price
    assert paper.Transaction(**row) == bought
    del row["paper_basis"]
    assert paper.Transaction(**row) == bought  # Old exports had only currency, price and units.
    sim.execute_verdict(D2, "GC=F", {"verdict": "SELL", "alloc_cny": -7000})
    assert sim.account.holdings == {}
    assert sim.account.cash["CNY"] == pytest.approx(6973.40)
    assert snapshot["gold_simulation_assumptions"]["sell_fee_fraction"] == 0.0038
    assert snapshot["gold_simulation_assumptions"]["bank_spread_modeled"] is False


@pytest.mark.parametrize(("price", "fx"), [(100.0, None), (float("nan"), 7.0), (100.0, 0.0)])
def test_missing_gold_leg_blocks_new_paper_valuation_and_fills(monkeypatch, price, fx):
    monkeypatch.setattr(paper, "get_history_data", lambda *a, **kw: pd.DataFrame({"Close": [price]}))
    monkeypatch.setattr(paper, "get_fx_rate", lambda a, b, **kw: fx if a == "USD" else 1.0)
    sim = paper.PaperTradeSimulator(D1, initial_cash_cny=0)
    # The old paper holding remains readable even when the new mark has no FX witness.
    sim.account.holdings["GC=F"] = {"units": 1.0, "avg_cost": 710.0, "ccy": "CNY"}
    assert sim.serialize()["final_holdings"]["GC=F"]["avg_cost"] == 710.0
    assert sim.execute_verdict(D2, "GC=F", {"verdict": "TRIM", "alloc_cny": -710}).action == "SKIP"
    with pytest.raises(ValueError, match="missing gold price or USD/CNY"):
        sim.mark_to_market(D2)
    assert sim.account.cash["CNY"] == 0
    assert sim.account.holdings["GC=F"]["units"] == 1


@pytest.mark.parametrize("missing_fx", [None, 0.0, float("nan")])
def test_foreign_allocation_without_valid_fx_does_not_fund_paper_buy(monkeypatch, missing_fx):
    monkeypatch.setattr(paper, "get_history_data", lambda *args, **kwargs: pd.DataFrame({"Close": [100.0]}))
    monkeypatch.setattr(paper, "get_fx_rate", lambda a, b, **kw: missing_fx if a == "AUD" else 1.0)
    sim = paper.PaperTradeSimulator(D1, initial_cash_cny=7000)
    tx = sim.execute_verdict(D2, "GC=F", {"verdict": "BUY", "alloc_cny": 200, "alloc_currency": "AUD"})
    assert tx.action == "SKIP"
    assert sim.account.cash["CNY"] == 7000
    assert not sim.account.holdings
