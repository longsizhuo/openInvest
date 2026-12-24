from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, Inexact, localcontext
from math import sqrt

import pytest

from openinvest.calc.cashflow import Posting
from openinvest.calc.regret_utility import (
    HorizonPair, HorizonSession, HorizonUnavailable, derive_friction_horizon, derive_strategic_horizon,
)
from openinvest.calc.user_alpha import HorizonInputs, score_trajectory


START = date(2026, 1, 1)
ZERO = D(0)


def sessions(states):
    return [HorizonSession(START + timedelta(days=i), D("100.4") if i % 2 else D(100), state)
            for i, state in enumerate(states)]


def posting(at, bid=100, ask=100):
    return Posting("test", "close", at, D(bid), D(ask))


def friction(history, quote, cost_buy=ZERO, cost_sell=ZERO, **kwargs):
    return derive_friction_horizon(history, as_of=quote.at, quote=quote,
                                   buy_fee_rate=cost_buy, sell_fee_rate=cost_sell, **kwargs)


def test_short_is_first_crossing_and_includes_bid_ask_and_both_fee_legs():
    past = sessions(["uptrend"] * 23)
    day = past[-1].available_at
    etf = friction(past, posting(day), D(".001"), D(".001"))
    bank = friction(past, posting(day, "99.4", "100.6"))
    both = friction(past, posting(day, "99.4", "100.6"), D(".001"), D(".002"))

    assert etf.h_short == 1 and etf.round_trip_friction_rate == D(".002")
    assert bank.h_short == 9 and bank.spread_rate == D(".012")
    assert bank.session_volatility == etf.session_volatility and bank.volatility_samples == 22
    assert both.h_short > bank.h_short
    assert both.round_trip_friction_rate == (D("100.6") * D("1.001") - D("99.4") * D(".998")) / 100
    assert both.break_even_return == both.round_trip_friction_rate * 100 / (D("99.4") * D(".998"))
    assert float(bank.session_volatility) * sqrt(bank.h_short - 1) < float(bank.break_even_return)
    assert float(bank.session_volatility) * sqrt(bank.h_short) >= float(bank.break_even_return)


def test_volatility_samples_are_adjacent_completed_sessions_and_bounds_fail_loudly():
    past = sessions(["uptrend"] * 23)
    day = past[-1].available_at
    quote = posting(day, "99.4", "100.6")
    clipped = past[:10] + [replace(past[10], midpoint=None)] + past[11:]
    with pytest.raises(HorizonUnavailable, match="requires 21 adjacent returns.*got 20"):
        friction(clipped, quote)
    with pytest.raises(HorizonUnavailable, match="maximum is 8"):
        friction(past, quote, max_sessions=8)
    with pytest.raises(ValueError, match="fee rates"):
        friction(past, quote, None)
    flat = [replace(s, midpoint=D(100)) for s in past]
    with pytest.raises(HorizonUnavailable, match="zero historical volatility"):
        friction(flat, quote)
    assert friction(flat, posting(day)).h_short == 1
    with pytest.raises(ValueError, match="strictly ordered"):
        friction([*past, past[-1]], quote)


def test_run_median_uses_only_fully_observed_runs_and_rounds_up():
    past = sessions(
        ["up"] * 12 + ["down"] + ["up"] * 2 + ["down"] + ["up"] * 5 + ["down"]
        + ["up"] * 6 + ["down"] + ["up"] * 9 + ["down"]
        + [None] + ["up"] * 20 + ["down"] + ["up"] * 40
    )
    cutoff = past[-1].available_at
    result = derive_strategic_horizon(past, as_of=cutoff, h_short=1)
    assert (result.h_long, result.regime, result.completed_regime_runs) == (6, "up", 4)
    assert result.median_regime_sessions == D("5.5") and result.regime_at == cutoff
    assert derive_strategic_horizon(past, as_of=cutoff, h_short=9).h_long == 10
    with pytest.raises(HorizonUnavailable, match="requires 5 completed runs.*got 4"):
        derive_strategic_horizon(past, as_of=cutoff, h_short=1, min_runs=5)
    with pytest.raises(HorizonUnavailable, match="current regime unavailable"):
        derive_strategic_horizon([replace(past[0], regime="unknown")], as_of=cutoff, h_short=1)


def test_cutoff_excludes_delayed_prices_and_future_run_transitions():
    past = sessions(["down", *(["up", "up", "down"] * 10), "up"])
    past = [replace(row, available_at=datetime.combine(row.available_at, datetime.min.time(), timezone.utc))
            for row in past]
    cutoff = past[-1].available_at + timedelta(hours=2)
    quote = posting(cutoff, "99.4", "100.6")
    future = HorizonSession(cutoff + timedelta(hours=1), D(-99), "down")
    assert friction(past + [future], quote) == friction(past, quote)
    assert derive_strategic_horizon(past + [future], as_of=cutoff, h_short=1) == (
        derive_strategic_horizon(past, as_of=cutoff, h_short=1)
    )
    with pytest.raises(ValueError, match="quote was unavailable"):
        derive_friction_horizon(past, as_of=cutoff, quote=posting(future.available_at),
                               buy_fee_rate=ZERO, sell_fee_rate=ZERO)
    expected = friction(past, quote)
    with localcontext(prec=2) as caller:
        caller.clear_flags()
        caller.traps[Inexact] = True
        assert friction(past, quote) == expected and not caller.flags[Inexact]


def test_user_alpha_trajectory_freezes_horizons_before_entry_and_requires_exact_marks():
    history = sessions(["down"] + (["up"] * 7 + ["down"]) * 3 + ["up"])
    day = history[-1].available_at
    inputs = HorizonInputs(day, posting(day), history)
    origin = posting(day + timedelta(days=1))
    future = tuple(posting(origin.at + timedelta(days=i), 100 + i, 100 + i) for i in range(1, 9))
    amounts = dict(opening_quantity=D(1), tranche_quantity=D(1), buy_fee_rate=D(".001"), sell_fee_rate=D(".001"))
    selected = score_trajectory(origin, future, horizon_inputs=inputs, **amounts)
    explicit = score_trajectory(origin, future, horizons=HorizonPair(1, 7), **amounts)
    assert selected.horizons == explicit.horizons == HorizonPair(1, 7)
    assert selected.friction.h_short == 1 and selected.strategic.completed_regime_runs == 3
    assert explicit.friction is explicit.strategic is None
    assert selected.scores == explicit.scores
    missing = score_trajectory(origin, future[:6] + (None,) + future[7:], horizon_inputs=inputs, **amounts)
    assert missing.horizons == selected.horizons and missing.friction == selected.friction
    assert missing.missing == "missing_D7" and not missing.scores
    assert score_trajectory(origin, future[:1] + (None,) + future[2:], horizon_inputs=inputs, **amounts) == selected
    with pytest.raises(HorizonUnavailable, match="decision cutoff quote"):
        score_trajectory(origin, future, **amounts)


@pytest.mark.parametrize(("short", "long"), [(0, 2), (5, 5), (6, 5), (True, 5), (1, 5.5)])
def test_explicit_pair_requires_proper_session_offsets(short, long):
    with pytest.raises(ValueError, match="horizons"):
        HorizonPair(short, long)
