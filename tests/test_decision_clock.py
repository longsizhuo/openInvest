from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from openinvest.calc.bank_entry_evidence import format_bank_posting_clock, format_current_bank_entry_evidence
from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold
from openinvest.calc.decision_clock import (
    CloseReceipt, DecisionClock, PriceObservation, QuoteBasis, is_review_successor, settle_posting_window,
)


def at(value):
    return datetime.fromisoformat(value)


PRODUCT = "BOT-CNY-GOLD"
INTRADAY = QuoteBasis(PRODUCT, "bid", "intraday_posting")
CLOSE = QuoteBasis(PRODUCT, "bid", "completed_after_hours", completed_session=True)
GRAMS = Decimal("20")


def test_aug26_quote_valid_with_1319_seconds_left_across_time_zones():
    # Archived 16:57 posting, 16:58 receipt and exclusive 09:22 UTC deadline.
    clock = DecisionClock(
        at("2026-08-26T16:57+08:00"), at("2026-08-26T16:58+08:00"),
        at("2026-08-26T17:03:21.040847+08:00"), at("2026-08-26T09:22Z"), None, None,
    )
    posting = {"observed_at": clock.source_published_at, "received_at": clock.system_visible_at}
    rendered = format_bank_posting_clock(posting, as_of=at("2026-08-26T17:00:01+08:00"),
                                         valid_until=clock.quote_expires_at)
    assert "1319 seconds remain" in rendered and "17:22:00+08:00 (exclusive)" in rendered
    assert clock.as_dict() == {
        "source_published_at": "2026-08-26T08:57:00+00:00",
        "system_visible_at": "2026-08-26T08:58:00+00:00",
        "decision_completed_at": "2026-08-26T09:03:21.040847+00:00",
        "quote_expires_at": "2026-08-26T09:22:00+00:00",
        "review_expires_at": None, "forecast_endpoint": None,
    }
    observed = at("2026-08-26T17:08+08:00")
    candidate = PriceObservation(Posting(PRODUCT, INTRADAY.clock_basis, observed,
                                         Decimal("993.05"), Decimal("1004.65")),
                                 "bid", observed + timedelta(minutes=1))
    assert clock.first_entry(INTRADAY, [candidate], as_of=observed) == ("awaiting_price", None)
    assert clock.first_entry(INTRADAY, [candidate], as_of=candidate.system_visible_at) == ("eligible_price", candidate)
    with pytest.raises(ValueError, match="unregistered"):
        clock.terminal_price(CLOSE, None, as_of=clock.decision_completed_at)


@pytest.fixture
def june8():
    origin = Posting(PRODUCT, INTRADAY.clock_basis, at("2026-06-08T18:25+08:00"),
                     Decimal("930.70"), Decimal("941.80"))
    # 20:00 is the published completed-session bound in the archived daily series.
    terminal = Posting(PRODUCT, CLOSE.clock_basis, at("2026-06-15T20:00+08:00"),
                       Decimal("936.05"), Decimal("947.15"))
    clock = DecisionClock(origin.at, origin.at + timedelta(minutes=1), at("2026-06-08T18:33:38.893+08:00"),
                          at("2026-06-08T18:50+08:00"), None, terminal.at)
    first = Posting(PRODUCT, INTRADAY.clock_basis, at("2026-06-08T18:37+08:00"),
                    Decimal("933.10"), Decimal("944.20"))
    return clock, origin, PriceObservation(first, "bid", first.at + timedelta(minutes=1)), terminal


def test_jun8_first_intraday_successor_reverses_completed_session_trim_result(june8):
    clock, origin, entry, terminal = june8
    # November archive capture, with no historical minute-of-publication claim.
    archive_as_of = at("2026-11-30T12:56:58Z")
    daily = CloseReceipt("bot-cny-official-afterhours.csv#2026-06-15", terminal, None)
    marked = PriceObservation(terminal, "bid", archive_as_of, daily)
    priced = settle_posting_window(clock, origin, INTRADAY, CLOSE, [entry], marked,
                                   as_of=archive_as_of, opening_quantity=GRAMS, tranche_quantity=GRAMS,
                                   entry_extra_fee=None, terminal_fee_per_unit=None)
    assert priced["status"] == "priced"
    assert Decimal(priced["cashflow"]["quoted_difference"]) == -59
    assert priced["cashflow"]["net_difference"] is None
    assert priced["terminal_observation"]["source_published_at"] is None
    assert priced["terminal_observation"]["close_source_ref"] == daily.source_ref

    # Different clock, same 20 g and same D5. The June 9 final posting is
    # descriptive background and cannot qualify for the June 8 entry lease.
    next_close = Posting(PRODUCT, CLOSE.clock_basis, at("2026-06-09T20:00+08:00"),
                         Decimal("939.35"), Decimal("950.50"))
    completed = compare_to_hold(next_close, terminal, opening_quantity=GRAMS, tranche_quantity=GRAMS,
                                trades=(CashflowLeg("sell", next_close, GRAMS, None),), terminal_fee_per_unit=None)
    assert completed.quoted_difference == 66
    with pytest.raises(ValueError, match="sampling clock"):
        clock.first_entry(INTRADAY, [PriceObservation(next_close, "bid", next_close.at)], as_of=terminal.at)


def test_registered_window_preserves_unfilled_and_unpriced_cases(june8):
    clock, origin, first, terminal = june8
    terms = dict(opening_quantity=GRAMS, tranche_quantity=GRAMS, entry_extra_fee=Decimal(0),
                 terminal_fee_per_unit=Decimal(0))
    for candidates, as_of, expected in (
        ([], clock.quote_expires_at, "expired_unfilled"),
        ([first], first.system_visible_at, "awaiting_endpoint"),
        ([first], terminal.at, "missing_endpoint"),
    ):
        row = settle_posting_window(clock, origin, INTRADAY, CLOSE, candidates, None, as_of=as_of, **terms)
        assert row["clock"] == clock.as_dict() and row["status"] == expected
        assert row["cashflow"] is None


@pytest.mark.parametrize("wrong", [
    QuoteBasis("GC=F", "bid", INTRADAY.clock_basis),
    QuoteBasis(PRODUCT, "ask", INTRADAY.clock_basis),
    CLOSE,
])
def test_same_basis_required_before_comparing_prices(june8, wrong):
    clock, _, entry, _ = june8
    with pytest.raises(ValueError, match="mismatch"):
        clock.first_entry(wrong, [entry], as_of=clock.decision_completed_at)


def test_lease_and_plan_expiry_are_exclusive_and_preserve_unfilled_registration(june8):
    clock, _, entry, terminal = june8
    with pytest.raises(ValueError, match="precedes decision"):
        clock.first_entry(INTRADAY, [], as_of=clock.system_visible_at)
    late = replace(entry, system_visible_at=clock.quote_expires_at)
    assert clock.first_entry(INTRADAY, [late], as_of=terminal.at) == ("expired_unfilled", None)
    assert clock.first_entry(INTRADAY, [], as_of=clock.quote_expires_at) == ("expired_unfilled", None)
    early_plan = replace(clock, review_expires_at=entry.system_visible_at)
    assert early_plan.first_entry(INTRADAY, [entry], as_of=clock.quote_expires_at) == ("expired_unfilled", None)
    at_ready = replace(entry, posting=replace(entry.posting, at=clock.decision_completed_at))
    assert clock.first_entry(INTRADAY, [at_ready], as_of=terminal.at) == ("expired_unfilled", None)


def test_first_entry_uses_actual_visibility_and_rejects_duplicate_publications(june8):
    clock, _, entry, terminal = june8
    delayed = replace(entry, system_visible_at=entry.system_visible_at + timedelta(minutes=6))
    next_posting = replace(entry.posting, at=entry.posting.at + timedelta(minutes=3))
    earlier_receipt = replace(entry, posting=next_posting, system_visible_at=next_posting.at)
    assert clock.first_entry(INTRADAY, [delayed, earlier_receipt], as_of=terminal.at) == (
        "eligible_price", earlier_receipt)
    with pytest.raises(ValueError, match="ordered"):
        clock.first_entry(INTRADAY, [entry, entry], as_of=terminal.at)


def test_missing_or_late_d5_never_substitutes_a_different_mark(june8):
    clock, _, _, terminal = june8
    receipt = terminal.at + timedelta(minutes=2)
    final_at = terminal.at - timedelta(minutes=2)
    proof = CloseReceipt("qualified-tape:fixture", terminal, final_at)
    marked = PriceObservation(terminal, "bid", receipt, proof)
    assert clock.terminal_price(CLOSE, None, as_of=receipt) is None
    assert clock.terminal_price(CLOSE, marked, as_of=terminal.at) is None
    assert clock.terminal_price(CLOSE, marked, as_of=receipt) == Decimal("936.05")
    assert marked.source_published_at == final_at
    earlier_session = replace(terminal, at=terminal.at - timedelta(days=1))
    older = PriceObservation(earlier_session, "bid", receipt, CloseReceipt("older-session:fixture", earlier_session, None))
    with pytest.raises(ValueError, match="registered endpoint"):
        clock.terminal_price(CLOSE, older, as_of=receipt)
    with pytest.raises(ValueError, match="mismatch"):
        clock.terminal_price(CLOSE, PriceObservation(terminal, "bid", receipt), as_of=receipt)
    for changed in (replace(terminal, bid=terminal.bid - 1), replace(terminal, product="GC=F"), earlier_session):
        with pytest.raises(ValueError, match="close receipt"):
            replace(marked, posting=changed)
    with pytest.raises(ValueError, match="before its sample was complete"):
        replace(marked, system_visible_at=final_at)
    with pytest.raises(ValueError, match="published after"):
        replace(proof, final_posting_published_at=receipt)
    delayed_decision = replace(clock, decision_completed_at=terminal.at)
    assert delayed_decision.as_dict()["decision_completed_at"] == delayed_decision.as_dict()["forecast_endpoint"]
    with pytest.raises(ValueError, match="precede"):
        delayed_decision.terminal_price(CLOSE, marked, as_of=receipt)


def test_completed_session_entry_waits_for_verified_close_to_become_visible(june8):
    clock, _, _, close = june8
    before_close = close.at - timedelta(minutes=30)
    window = DecisionClock(before_close, before_close, before_close + timedelta(minutes=2),
                           close.at + timedelta(minutes=10), None, None)
    visible = close.at + timedelta(minutes=2)
    marked = PriceObservation(close, "bid", visible,
                              CloseReceipt("verified-close:fixture", close, close.at - timedelta(minutes=5)))
    assert window.first_entry(CLOSE, [marked], as_of=close.at) == ("awaiting_price", None)
    assert window.first_entry(CLOSE, [marked], as_of=visible) == ("eligible_price", marked)
    assert clock.first_entry(CLOSE, [marked], as_of=visible) == ("expired_unfilled", None)


def test_six_stage_validation_and_causal_order(june8):
    clock, _, _, _ = june8
    for name in clock.as_dict():
        with pytest.raises(ValueError, match="timezone"):
            replace(clock, **{name: datetime(2026, 6, 8, 18, 31)})
    with pytest.raises(ValueError, match="visibility"):
        replace(clock, system_visible_at=clock.decision_completed_at + timedelta(seconds=1))
    with pytest.raises(ValueError, match="expiry"):
        replace(clock, quote_expires_at=clock.source_published_at)
    with pytest.raises(ValueError, match="endpoint"):
        replace(clock, forecast_endpoint=clock.source_published_at)


def test_fresh_quote_can_trigger_review_after_original_lease_but_cannot_fill_it(june8):
    clock, _, entry, _ = june8
    new_at = clock.quote_expires_at + timedelta(minutes=1)
    new = replace(entry, posting=replace(entry.posting, at=new_at), system_visible_at=new_at + timedelta(minutes=1))
    plan_end = new_at + timedelta(minutes=5)
    clock = replace(clock, review_expires_at=plan_end)
    assert clock.first_entry(INTRADAY, [new], as_of=new.system_visible_at) == ("expired_unfilled", None)
    params = dict(plan_created_at=clock.decision_completed_at + timedelta(seconds=1), source_published_at=new_at,
                  system_visible_at=new.system_visible_at, quote_expires_at=new_at + timedelta(minutes=25),
                  review_expires_at=plan_end)
    assert is_review_successor(**params, processed_at=new.system_visible_at)
    assert not is_review_successor(**params, processed_at=plan_end)
    assert not is_review_successor(**params, processed_at=new_at)


def test_extremes_bind_each_side_to_its_own_seen_posting():
    prior = [{"date": "2026-10-30", "bid": "842.95", "ask": "853.15"}]
    prefix = [
        {"observed_at": "2026-11-02T16:05+08:00", "bid": "828.20", "ask": "838.30"},
        {"observed_at": "2026-11-02T16:21+08:00", "bid": "826.10", "ask": "836.15"},
        {"observed_at": "2026-11-02T18:29+08:00", "bid": "826.65", "ask": "836.75"},
    ]
    market = format_current_bank_entry_evidence(prefix[-1], prior_completed=prior, intraday_postings=prefix)
    assert "bank bid -14.75000; bank ask -14.85000; midpoint -14.80000" in market
    assert "bank bid -1.55000; bank ask -1.55000; midpoint -1.55000" in market
    assert "bank bid +0.55000 vs 826.10000 at 2026-11-02T16:21" in market
    assert "bank ask -1.55000 vs 838.30000 at 2026-11-02T16:05" in market
    # Higher ask and lower bid on different observations must keep separate timestamps.
    prefix.insert(2, {"observed_at": "2026-11-02T17:30+08:00", "bid": "826.35", "ask": "839.30"})
    market = format_current_bank_entry_evidence(prefix[-1], prior_completed=prior, intraday_postings=prefix)
    assert "bank bid -1.55000 vs 828.20000 at 2026-11-02T16:05" in market
    assert "bank ask -2.55000 vs 839.30000 at 2026-11-02T17:30" in market
