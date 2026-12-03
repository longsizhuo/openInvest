from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from openinvest.calc.bank_entry_evidence import (
    format_bank_entry_evidence, format_current_bank_entry_evidence, historical_bank_entry_evidence,
)
from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold


def posting(day, bid, ask):
    return Posting("BOT-CNY-GOLD", "completed_after_hours", date(2026, 11, day), D(bid), D(ask))


def compare(origin, terminal, trades, fee=None, opening="100", tranche="20"):
    return compare_to_hold(origin, terminal, opening_quantity=D(opening), tranche_quantity=D(tranche),
                           trades=trades, terminal_fee_per_unit=fee)


def test_nov02_sell_then_repurchase_already_includes_both_posted_sides():
    # The actual Nov 2 18:29 Taipei posting. Later quotes and fees are hypothetical.
    def intraday(day, bid, ask):
        stamp = datetime(2026, 11, day, 10, 29, tzinfo=timezone.utc)
        return Posting("BOT-CNY-GOLD", "intraday_posting", stamp, D(bid), D(ask))

    sale = intraday(2, "826.65", "836.75")
    repurchase = intraday(3, "813.00", "823.65")
    terminal = intraday(4, "850", "862")
    result = compare(sale, terminal, (CashflowLeg("sell", sale, D(20), D(2)), CashflowLeg("buy", repurchase, D(20), D(4))))
    assert result.quoted_difference == 20 * (D("826.65") - D("823.65")) == 60
    assert result.net_difference == 54
    table = result.explanation()
    assert result.opening_quantity == result.remaining_quantity == 100
    assert [row["quote_side"] for row in table["legs"]] == ["bid", "ask"]
    assert sum(D(row["cash_after_known_fees"]) for row in table["legs"]) == D(table["net_difference"])
    assert table["origin_midpoint_notional"] == str(20 * sale.midpoint)
    assert result.origin_midpoint_pct == 100 * D(54) / (20 * sale.midpoint)
    assert table["terminal"] == terminal.at.isoformat()


def test_unknown_fee_keeps_quoted_and_partially_costed_difference_and_exact_zero_hold():
    sale = posting(2, "826.65", "836.75")
    reduced = compare(sale, sale, (CashflowLeg("sell", sale, D(20), D(2)),))
    assert reduced.quoted_difference == 0 and reduced.difference_after_known_fees == -2
    assert reduced.net_difference is None
    assert reduced.explanation()["net_difference"] is None
    held = compare(sale, sale, ())
    assert held.net_difference == 0 and held.remaining_quantity == 100


def test_partial_sale_has_only_reduced_exposure_and_avoided_terminal_fee():
    first = posting(2, 100, 101)
    terminal = posting(5, 115, 118)
    trimmed = compare(first, terminal, (CashflowLeg("sell", first, D(20), D(5)),), D(".50"))
    # 80 common grams cancel. Only the sold 20 forgo the terminal bid and its fee.
    assert trimmed.remaining_quantity == 80
    assert [(leg.role, leg.quantity) for leg in trimmed.legs] == [("sell", 20), ("foregone_terminal_bid", 20)]
    assert trimmed.net_difference == 20 * (100 - 115) - 5 + 10
    assert trimmed.origin_midpoint_pct == 100 * trimmed.net_difference / (20 * D("100.5"))
    assert compare(first, terminal, (CashflowLeg("sell", first, D(20), D(5)),), D(".50"), opening="1000").net_difference == -295


@pytest.mark.parametrize(("entry_ask", "terminal_bid", "added", "reduced"), [
    (100, 100, 0, 0),      # Flat price and zero spread.
    (104, 103, -20, -60),  # The terminal bid finishes inside the entry spread.
])
def test_equal_price_and_inside_spread_controls(entry_ask, terminal_bid, added, reduced):
    origin = posting(1, 150, 160)
    first, terminal = posting(2, 100, entry_ask), posting(6, terminal_bid, 110)
    add = compare(origin, terminal, (CashflowLeg("buy", first, D(20), D(0)),), D(0))
    trim = compare(origin, terminal, (CashflowLeg("sell", first, D(20), D(0)),), D(0))
    assert (add.net_difference, trim.net_difference) == (added, reduced)
    assert add.net_difference + trim.net_difference == -20 * (first.ask - first.bid)
    assert add.remaining_quantity == 120


def test_historical_brief_renders_signed_legs_from_the_same_structured_evidence():
    row = {"date": "2026-11-02", "bid": "828.70", "ask": "838.80"}
    evidence = historical_bank_entry_evidence([row], as_of="2026-11-03T10:00:00+08:00")
    comparison = evidence["same_posting_round_trip"]
    assert comparison["legs"][0]["quoted_cash"] == "828.70"
    assert comparison["legs"][1]["quoted_cash"] == "-838.80"
    assert comparison["quoted_difference"] == "-10.10" and comparison["net_difference"] is None
    line = next(line for line in format_bank_entry_evidence(evidence).splitlines() if "round trip of 1 g" in line)
    from openinvest.core.committee.scenarios import market_citation_catalog, validate_market_citations

    citations = [{"citation_id": "posted_sides", "source_id": "market", "source_quote": line}]
    sources = market_citation_catalog({"market_data": format_bank_entry_evidence(evidence)})
    assert validate_market_citations(citations, market_sources=sources)["errors"] == []
    for leg in comparison["legs"]:
        assert f"{leg['quote_side']} {leg['unit_price']}" in line
    assert f"{comparison['quoted_difference']} CNY" in line and "fees unknown" in line
    fee = historical_bank_entry_evidence([row], as_of="2026-11-03T10:00:00+08:00", fee_bps_per_side=1)
    assert D(fee["same_posting_round_trip"]["net_difference"]) == D("-10.10") - D("1667.50") / 10000


def test_require_identical_product_clock_order_and_valid_exposure():
    start, end = posting(1, 100, 105), posting(3, 104, 109)
    for invalid in [replace(end, product="GC=F"), replace(end, clock_basis="intraday"),
                    replace(end, at=datetime(2026, 11, 3, tzinfo=timezone.utc)), replace(end, at=start.at)]:
        with pytest.raises(ValueError):
            compare(start, invalid, ())
    with pytest.raises(ValueError, match="ordered times"):
        compare(start, end, (CashflowLeg("sell", posting(4, 102, 107), D(20), D(0)),))
    with pytest.raises(ValueError, match="remaining holding"):
        compare(start, end, (CashflowLeg("sell", start, D(20), D(0)),), opening="19")
    with pytest.raises(ValueError, match="nonnegative"):
        compare(start, end, (CashflowLeg("sell", start, D(20), D(-1)),))


def test_execution_and_common_endpoint_each_match_their_registered_clock():
    origin = posting(1, 100, 108)
    entry = replace(posting(2, 105, 109), clock_basis="intraday_successor")
    terminal = posting(6, 108, 113)
    trade = CashflowLeg("sell", entry, D(10), D(0))
    kwargs = dict(opening_quantity=D(50), tranche_quantity=D(10), trades=(trade,), terminal_fee_per_unit=D(0))
    with pytest.raises(ValueError, match="registered product or clock"):
        compare_to_hold(origin, terminal, **kwargs)
    with pytest.raises(ValueError, match="registered product or clock"):
        compare_to_hold(origin, terminal, **kwargs, entry_clock_basis="intraday_successor",
                        terminal_clock_basis="intraday_successor")
    result = compare_to_hold(origin, terminal, **kwargs, entry_clock_basis="intraday_successor",
                             terminal_clock_basis="completed_after_hours")
    assert result.net_difference == -30
    assert [leg["clock_basis"] for leg in result.explanation()["legs"]] == [
        "intraday_successor", "completed_after_hours"
    ]


def test_partial_sale_does_not_mix_realized_loss_and_subsequent_dip_of_remaining_units():
    # Same failure as the June 26 review, with synthetic holdings and prices.
    start, terminal = posting(1, 90, 91), posting(6, 80, 83)
    kwargs = dict(opening_quantity=D(10), tranche_quantity=D(4), trades=(CashflowLeg("sell", start, D(4), D(2)),))
    result = compare_to_hold(start, terminal, **kwargs, terminal_fee_per_unit=D(1), opening_book_cost_per_unit=D(100))
    table = result.explanation()
    assert table["reduced_quantity_at_terminal"] == "4" and table["remaining_quantity"] == "6"
    assert table["remaining_terminal_bid_value_before_fees"] == "480"
    assert result.net_terminal_proceeds == (4 * 90 - 2) + 6 * (80 - 1) == 832
    assert D(table["net_pnl_vs_opening_book_cost"]) == 832 - 10 * 100
    assert D(table["net_change_from_opening_bid_before_fees"]) == 832 - 10 * 90
    assert result.net_difference == 832 - 10 * (80 - 1)
    no_book = compare_to_hold(start, terminal, **kwargs, terminal_fee_per_unit=D(1))
    assert no_book.explanation()["net_pnl_vs_opening_book_cost"] is None
    assert no_book.net_difference == result.net_difference
    unknown_fee = compare_to_hold(start, terminal, **kwargs, terminal_fee_per_unit=None, opening_book_cost_per_unit=D(100))
    assert unknown_fee.explanation()["net_pnl_vs_opening_book_cost"] is None


def test_liquidation_has_known_book_pnl_even_when_hold_benchmark_charge_is_unknown():
    start, terminal = posting(1, 99, 100), posting(6, 80, 82)
    result = compare_to_hold(start, terminal, opening_quantity=D(2), tranche_quantity=D(2),
                             trades=(CashflowLeg("sell", start, D(2), D(1)),), terminal_fee_per_unit=None,
                             opening_book_cost_per_unit=D(100))
    assert result.net_difference is None
    assert D(result.explanation()["net_pnl_vs_opening_book_cost"]) == -3


def test_partial_repurchase_leaves_the_unsold_and_repurchased_units_exposed():
    sale, repurchase, terminal = posting(1, 100, 102), posting(3, 94, 96), posting(6, 110, 113)
    trades = (CashflowLeg("sell", sale, D(20), D(3)), CashflowLeg("buy", repurchase, D(8), D(2)))
    result = compare_to_hold(sale, terminal, opening_quantity=D(100), tranche_quantity=D(20),
                             trades=trades, terminal_fee_per_unit=D(".5"), opening_book_cost_per_unit=D(90))
    cash = 20 * 100 - 3 - 8 * 96 - 2
    remaining_bid_after_fee = 88 * D("109.5")
    table = result.explanation()
    assert result.remaining_quantity == 88 and table["reduced_quantity_at_terminal"] == "12"
    assert [leg.quantity for leg in result.legs] == [20, 8, 12]
    assert result.net_terminal_proceeds == cash + remaining_bid_after_fee
    assert result.net_difference == result.net_terminal_proceeds - 100 * D("109.5")
    assert D(table["net_pnl_vs_opening_book_cost"]) == result.net_terminal_proceeds - 100 * 90
    assert D(table["origin_midpoint_notional"]) == 20 * 101


def test_current_market_posting_accepts_an_aware_datetime():
    stamp = datetime(2026, 11, 2, 10, 29, tzinfo=timezone.utc)
    text = format_current_bank_entry_evidence({"bid": "826.65", "ask": "836.75", "observed_at": stamp})
    assert "Quoted difference -10.10 CNY" in text
