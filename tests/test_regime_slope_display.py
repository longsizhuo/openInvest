import pandas as pd
import pytest

from openinvest.calc.market_metrics import compute_metrics

from openinvest.calc.regime import format_regime_brief


@pytest.mark.parametrize("delta", [0.0, 0.0001, -0.0001])
def test_display_neutral_when_rounded_change_is_zero(delta):
    brief = format_regime_brief({"trend_spread_norm_delta_20d": delta})
    assert "+0.00 ATR（持平）" in brief
    assert brief.splitlines()[:-1] == format_regime_brief({}).splitlines()


@pytest.mark.parametrize("delta", [None, True, float("nan"), float("inf")])
def test_no_slope_line_for_invalid_values(delta):
    assert "TREND_SLOPE" not in format_regime_brief({"trend_spread_norm_delta_20d": delta})


@pytest.mark.parametrize("step", [0, 6, -6])
def test_signed_gap_change_and_minimum_history(step):
    # The prior window is flat. Only the latest twenty closes change.
    close = pd.Series([100.0] * 120 + [100.0 + step] * 20)
    df = pd.DataFrame({"Close": close, "High": close + 5, "Low": close - 5})
    assert compute_metrics(df.iloc[:-1])["trend_spread_norm_delta_20d"] is None
    metrics = compute_metrics(df)
    atr = metrics["atr_pct"] * close.iloc[-1] / 100
    assert metrics["trend_spread_norm_delta_20d"] == pytest.approx(step * (1 - 20 / 120) / atr, rel=0.001)
    label = {0: "持平", 6: "增加", -6: "减少"}[step]
    assert f"ATR（{label}）" in format_regime_brief(metrics)
