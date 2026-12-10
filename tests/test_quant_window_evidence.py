"""Regression checks for the actual multi-timeframe brief given to Quant."""
import pandas as pd
import pytest

from openinvest.calc.market_metrics import _calc_rsi, compute_metrics
from openinvest.calc.risk_observations import return_risk_observations
from openinvest.calc.timeframe_analysis import _apply_cutoff, _calc_volatility, analyze_multi_timeframe


def history(prices):
    return pd.DataFrame({"Close": prices}, index=pd.bdate_range("2020-01-01", periods=len(prices)))


@pytest.mark.parametrize(("prices", "expected"), [
    ([100.0] * 252, None), (list(range(1, 253)), 100.0), (list(range(253, 1, -1)), 0.0),
])
def test_flat_rsi_is_undefined_while_one_sided_moves_keep_their_bounds(prices, expected):
    assert _calc_rsi(pd.Series(prices, dtype=float)) == expected
    if expected is None:
        assert "RSI(14, Wilder): N/A" in analyze_multi_timeframe(history(prices), "synthetic")


@pytest.mark.parametrize(("tail", "expected"), [
    ([100, 110, 109, 108, 107, 106], 6.0),  # short pullback within a five-session gain
    ([100, 90, 91, 92, 93, 94], -6.0),      # rebound still below the five-session reference
])
def test_weekly_direction_agrees_with_sentinel_at_the_same_observation(tail, expected):
    prices = [100] * 280 + tail
    df = history(prices + [9000])
    asof = df.index[-2].date().isoformat()
    brief = analyze_multi_timeframe(_apply_cutoff(df, asof), "synthetic")
    assert brief == analyze_multi_timeframe(df.iloc[:-1], "synthetic")
    assert f"**1-Week**: Ret: {expected:.2f}%" in brief
    obs = return_risk_observations(prices[:-1], prices[-1], horizons=(5,))["observations"][0]
    assert obs["return_pct"] == pytest.approx(expected)


@pytest.mark.parametrize(("label", "sessions"), [
    ("1-Week", 5), ("1-Month", 21), ("6-Months", 126), ("1-Year", 252), ("2-Years", 504),
])
def test_complete_horizon_uses_its_initial_close_and_short_history_is_reported(label, sessions):
    df = history([100.0] + [120.0] * sessions)
    assert f"**{label}**: Ret: 20.00%" in analyze_multi_timeframe(df, "synthetic")
    short = analyze_multi_timeframe(df.iloc[1:], "synthetic")
    assert f"**{label}**: N/A ({sessions}/{sessions+1} valid closes)" in short


def test_three_quotes_do_not_become_two_years_of_performance():
    brief = analyze_multi_timeframe(history([100, 101, 102]), "synthetic")
    assert "Price Percentile (3 observed closes)" in brief
    assert "**2-Years**: N/A (3/505 valid closes)" in brief
    assert "MaxDD:" not in brief


def test_wilder_rsi_exact_seed_and_next_observation():
    # Seven gains followed by seven losses => seed averages 1/2 and 1/2.
    balanced = list(range(100, 108)) + list(range(106, 99, -1))
    assert len(balanced) == 15
    assert _calc_rsi(pd.Series(balanced)) == 50
    # One more +2: updated average gain/loss = 8.5/14 and 6.5/14.
    assert _calc_rsi(pd.Series(balanced + [102])) == pytest.approx(100 * 8.5 / 15)


@pytest.mark.parametrize("gap", [float("nan"), float("inf")])
def test_rsi_restarts_warmup_after_missing_or_nonfinite_close(gap):
    prefix = list(range(70, 110)) + [gap]
    fresh = list(range(100, 108)) + list(range(106, 99, -1))
    assert _calc_rsi(pd.Series(prefix)) is None
    assert _calc_rsi(pd.Series(prefix + fresh[:-1])) is None
    assert _calc_rsi(pd.Series(prefix + fresh)) == 50
    assert "RSI(14, Wilder): N/A" in analyze_multi_timeframe(history(prefix + fresh[:-1]), "synthetic")


@pytest.mark.parametrize("gap", [float("nan"), float("inf"), 0.0])
def test_volatility_uses_observed_adjacent_returns_without_fill_or_bridging(gap):
    from math import sqrt

    df = history([100.0, 110.0, gap, 130.0, 156.0])
    # Only the +10% and +20% returns are observed on adjacent sessions.
    expected = (0.20 - 0.10) / sqrt(2) * sqrt(252)
    assert compute_metrics(df)["volatility_annualized"] == pytest.approx(expected)
    assert _calc_volatility(df["Close"]) == pytest.approx(expected)
    assert compute_metrics(df.iloc[:-1])["volatility_annualized"] is None


def test_wilder_rsi_long_history_compared_with_closed_form_rma():
    from math import cos
    closes = [100 + 2 * cos(i / 9) + i / 100 for i in range(320)]
    deltas = [r - l for l, r in zip(closes, closes[1:])]
    decay = 13 / 14

    def average(samples):
        seed = sum(samples[:14]) / 14
        tail = samples[14:]
        return decay**len(tail) * seed + sum(s * decay**age / 14 for age, s in enumerate(reversed(tail)))

    gain = average([max(delta, 0) for delta in deltas])
    loss = average([max(-delta, 0) for delta in deltas])
    assert _calc_rsi(pd.Series(closes)) == pytest.approx(100 * gain / (gain + loss), abs=1e-10)
