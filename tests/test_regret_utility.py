from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, Inexact, Rounded, ROUND_DOWN, localcontext

import pytest

from openinvest.calc.cashflow import Posting
from openinvest.calc.regret_utility import RegretScore, score_regret


ZERO = D(0)
START = date(2026, 1, 1)


def quote(day, bid, ask=None, clock="close"):
    return Posting("TEST", clock, START + timedelta(days=day), D(bid), D(ask if ask is not None else bid))


def score(short_bids, long_bid, **kwargs):
    terms = dict(opening_quantity=D(1), tranche_quantity=D(1), buy_fee_per_unit=ZERO,
                 sell_fee_per_unit=ZERO, short_exit_fees=[ZERO] * len(short_bids), terminal_fee_per_unit=ZERO)
    marks = [quote(i, bid) for i, bid in enumerate(short_bids, 1)]
    return score_regret(quote(0, 100), marks, quote(20, long_bid), **(terms | kwargs))


def test_rally_penalizes_hold_and_rewards_only_net_add_excess():
    result = score([101, 102, 103, 104, 105], 112)
    assert result == {
        "ADD": RegretScore(0, 0, 0, 12, 5, 12, 12),
        "HOLD": RegretScore(0, 12, 0, 0, 0, 0, -12),
        "TRIM": RegretScore(0, 24, 0, 0, -5, -12, -24),
    }


def test_falling_market_rewards_the_tranche_sold_and_charges_hold_for_exposure():
    result = score([99, 98, 94, 95, 90], 80)
    assert result["TRIM"] == RegretScore(0, 0, 10, 0, 10, 20, 10)
    assert result["HOLD"] == RegretScore(10, 20, 0, 0, 0, 0, -30)
    assert result["ADD"] == RegretScore(20, 40, 0, 0, -10, -20, -60)


def test_short_path_length_controls_drawdown_and_avoidance_but_not_long_opportunity():
    one = score([110], 112)
    extended = score([110, 110, 110, 110, 110, 80, 95, 97], 112)
    assert one["HOLD"].loss_short == 0 and extended["HOLD"].loss_short == 30
    assert one["TRIM"].avoided_short == 0 and extended["TRIM"].avoided_short == 3
    assert one["ADD"].opportunity_long == extended["ADD"].opportunity_long == 12


def test_peak_to_trough_includes_recovered_midweek_crash_and_separate_weighting():
    result = score([105, 103, 90, 95, 101], 110, lambda_loss=D(2), lambda_miss=D("0.5"))
    assert result["HOLD"].loss_short == 15 and result["HOLD"].utility == -35
    assert result["ADD"].loss_short == 30 and result["ADD"].utility == -50
    assert result["TRIM"].utility == -10
    unpenalized = score([105, 103, 90, 95, 101], 110, lambda_loss=ZERO, lambda_miss=ZERO)
    assert unpenalized["HOLD"].loss_short == 15 and unpenalized["HOLD"].utility == 0
    assert unpenalized["ADD"].opportunity_long == unpenalized["ADD"].utility == 10


def test_distinct_execution_and_mark_clocks_with_side_specific_fees():
    # 2 existing units, +/- 1. At D5 the residual position is worth 94.5 per
    # unit after exit charges. At D20 it is worth 104. D0 net bid was 98.2.
    kwargs = dict(opening_quantity=D(2), tranche_quantity=D(1), buy_fee_per_unit=D("1.2"),
                  sell_fee_per_unit=D("0.8"), short_exit_fees=[D("0.5")] * 5, terminal_fee_per_unit=D("0.5"))
    origin = quote(0, 99, 101, clock="intraday fill")
    short = [quote(i, 95, 99) for i in range(1, 6)]
    result = score_regret(origin, short, quote(20, "104.5", 106), **kwargs)
    assert result["ADD"] == RegretScore(D("15.1"), 0, 0, D("1.8"), D("-7.7"), D("1.8"), D("-13.3"))
    assert result["HOLD"] == RegretScore(D("7.4"), D("1.8"), 0, 0, 0, 0, D("-9.2"))
    assert result["TRIM"] == RegretScore(D("3.7"), D("7.6"), D("3.7"), 0, D("3.7"), D("-5.8"), D("-7.6"))
    later = score_regret(origin, short, quote(60, 90, 92), **kwargs)
    assert later["HOLD"].loss_short == result["HOLD"].loss_short
    assert later["HOLD"].miss_long == D("8.7") and later["ADD"].opportunity_long == 0


def test_fees_can_consume_a_positive_move_and_are_charged_at_the_instant_of_execution():
    result = score([110] * 5, 101, buy_fee_per_unit=D(2), sell_fee_per_unit=D(1),
                   short_exit_fees=[D(1)] * 5, terminal_fee_per_unit=D(1))
    assert result["ADD"].opportunity_long == 0 and result["ADD"].excess_long == -2
    assert result["ADD"].loss_short == 3  # Even though every later short-window mark rose
    assert result["HOLD"].miss_long == 0 and result["ADD"].miss_long == 2


def test_regret_only_compares_feasible_actions_including_ties():
    flat = score([100] * 5, 100)
    assert list(flat.values()) == [RegretScore(0, 0, 0, 0, 0, 0, 0)] * 3
    no_trim = score([90] * 5, 80, opening_quantity=ZERO, feasible_actions=("HOLD", "ADD"))
    assert no_trim["HOLD"] == RegretScore(0, 0, 0, 0, 0, 0, 0)
    assert no_trim["ADD"] == RegretScore(10, 20, 0, 0, -10, -20, -30)
    with pytest.raises(ValueError, match="remaining holding"):
        score([100] * 5, 100, opening_quantity=ZERO)


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"lambda_loss": D("-0.1")}, "risk weights"),
    ({"lambda_miss": D("NaN")}, "risk weights"),
    ({"buy_fee_per_unit": None}, "fees must be known"),
    ({"sell_fee_per_unit": D(-1)}, "fees must be known"),
    ({"short_exit_fees": [ZERO] * 4}, "one exit fee per session"),
    ({"short_exit_fees": [ZERO] * 4 + [None]}, "fees must be known"),
    ({"terminal_fee_per_unit": D("Infinity")}, "fees must be known"),
    ({"feasible_actions": ("ADD", "TRIM")}, "including HOLD"),
    ({"feasible_actions": ("HOLD", "SHORT")}, "including HOLD"),
    ({"feasible_actions": ("HOLD", "HOLD")}, "including HOLD"),
])
def test_invalid_or_missing_economics_fail_loudly(kwargs, message):
    with pytest.raises(ValueError, match=message):
        score([100] * 5, 105, **kwargs)


@pytest.mark.parametrize(("short", "terminal", "message"), [
    ([], quote(20, 100), "nonempty short path"),
    ([quote(i, 100) for i in [1, 2, 2, 4, 5]], quote(20, 100), "chronological order"),
    ([quote(i, 100) for i in range(1, 6)], quote(5, 100), "chronological order"),
    ([quote(i, 100) for i in range(1, 6)], quote(20, 100, clock="intraday"), "registered product or clock"),
    ([quote(i, 100) for i in range(1, 6)], replace(quote(20, 100), product="OTHER"), "registered product or clock"),
    ([quote(i, 100) for i in range(1, 6)],
     replace(quote(20, 100), at=datetime(2026, 2, 1, tzinfo=timezone.utc)), "chronological order"),
])
def test_invalid_window_rejected(short, terminal, message):
    with pytest.raises(ValueError, match=message):
        score_regret(quote(0, 100), short, terminal, opening_quantity=D(1), tranche_quantity=D(1),
                     buy_fee_per_unit=ZERO, sell_fee_per_unit=ZERO, short_exit_fees=[ZERO] * 5,
                     terminal_fee_per_unit=ZERO)


def test_caller_precision_traps_and_flags_do_not_affect_or_leak_from_scores():
    # Division by a non-power-of-ten notional necessarily rounds the percentages.
    origin = quote(0, 3)
    future = [quote(i, 4) for i in range(1, 6)]
    terminal = quote(20, 5)
    fees = dict(opening_quantity=D(1), tranche_quantity=D(1), buy_fee_per_unit=ZERO,
                sell_fee_per_unit=ZERO, short_exit_fees=[ZERO] * 5, terminal_fee_per_unit=ZERO)
    expected = score_regret(origin, future, terminal, **fees)
    assert expected["HOLD"].utility == D("-66.66666666666666666666666667")

    with localcontext(prec=3, rounding=ROUND_DOWN) as caller:
        caller.traps[Inexact] = True
        caller.clear_flags()
        caller.flags[Rounded] = True
        original_traps, original_flags = caller.traps.copy(), caller.flags.copy()
        assert score_regret(origin, future, terminal, **fees) == expected
        assert caller.prec == 3 and caller.rounding == ROUND_DOWN
        assert caller.traps == original_traps and caller.flags == original_flags
