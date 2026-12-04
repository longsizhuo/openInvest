"""Causal close-to-position rules shared with the signal-eval experiments."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _hysteresis(enter: pd.Series, exit_: pd.Series, valid: pd.Series) -> pd.Series:
    changes = pd.Series(np.nan, index=valid.index)
    changes.loc[valid & exit_] = 0.0
    changes.loc[valid & enter] = 1.0
    return changes.ffill().fillna(0.0).where(valid)


def sig_trend(close: pd.Series, window: int, buf: float) -> pd.Series:
    """Long above the upper moving-average band, flat below the lower band."""
    ma = close.rolling(window).mean()
    return _hysteresis(close > ma * (1 + buf), close < ma * (1 - buf), np.isfinite(ma))


def sig_meanrev(close: pd.Series, window: int, z_enter: float) -> pd.Series:
    """Long after an oversold reading and flat after an overbought reading."""
    rolling = close.rolling(window)
    z = (close - rolling.mean()) / rolling.std(ddof=0)
    return _hysteresis(z < -z_enter, z > z_enter, np.isfinite(z))


def sig_voltarget(close: pd.Series, window: int, target_ann: float, *,
                  periods_per_year: float = 252) -> pd.Series:
    """Size to trailing volatility with a maximum exposure of one."""
    realized_vol = close.pct_change().rolling(window).std(ddof=0) * np.sqrt(periods_per_year)
    return (target_ann / realized_vol).clip(lower=0, upper=1).where(realized_vol > 1e-12)


def sig_breakout(close: pd.Series, window: int) -> pd.Series:
    """Long above the prior Donchian high and flat below the prior low."""
    rolling = close.rolling(window)
    high, low = rolling.max().shift(), rolling.min().shift()
    return _hysteresis(close > high, close < low, np.isfinite(high) & np.isfinite(low))
