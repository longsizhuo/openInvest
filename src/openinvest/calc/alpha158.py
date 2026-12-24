"""Qlib v0.9.7 Alpha158DL defaults, evaluated on one point-in-time bar series."""
from __future__ import annotations

import numpy as np
import pandas as pd


WINDOWS = (5, 10, 20, 30, 60)
BAR_FIELDS = ("open", "high", "low", "vwap", "volume")
EPS = 1e-12
CONSTANT_ATOL = 2e-5  # Qlib's RSQR and CORR/CORD constant-series mask


def alpha158(bars: pd.DataFrame) -> pd.DataFrame:
    """Return all 158 named factors. Unobserved bar fields propagate as missing.

    Prices must share the same adjustment basis. Qlib uses sample standard
    deviation, average rank for ties and one-based extrema indices from the
    start of the rolling window, with the first occurrence winning ties.
    """
    columns = bars.reindex(columns=("close", *BAR_FIELDS)).astype(float)
    close, open_, high, low, vwap, volume = (columns[name] for name in columns)
    body, width = close - open_, high - low
    upper = high - np.maximum(open_, close)
    lower = np.minimum(open_, close) - low
    shift = 2 * close - high - low
    factors = {
        "KMID": body / open_, "KLEN": width / open_, "KMID2": body / (width + EPS),
        "KUP": upper / open_, "KUP2": upper / (width + EPS),
        "KLOW": lower / open_, "KLOW2": lower / (width + EPS),
        "KSFT": shift / open_, "KSFT2": shift / (width + EPS),
        "OPEN0": open_ / close, "HIGH0": high / close, "LOW0": low / close, "VWAP0": vwap / close,
    }

    time = pd.Series(np.arange(len(close), dtype=float), index=close.index)
    change, volume_change = close.diff(), volume.diff()
    ratio = close / close.shift()
    log_volume = np.log1p(volume)
    log_volume_ratio = np.log1p(volume / volume.shift())
    weighted_move = (ratio - 1).abs() * volume
    groups = {}
    for window in WINDOWS:
        c, t = close.rolling(window, min_periods=1), time.rolling(window, min_periods=1)
        hi, lo = high.rolling(window, min_periods=1), low.rolling(window, min_periods=1)
        vol = volume.rolling(window, min_periods=1)
        cov, time_var = c.cov(time), t.var()
        mean, std = c.mean(), c.std()
        slope = cov / time_var
        imax = hi.apply(lambda x: x.argmax() + 1, raw=True)
        imin = lo.apply(lambda x: x.argmin() + 1, raw=True)
        c_up = change.clip(lower=0).rolling(window, min_periods=1).sum()
        c_down = (-change).clip(lower=0).rolling(window, min_periods=1).sum()
        c_diff = change.abs().rolling(window, min_periods=1).sum() + EPS
        v_up = volume_change.clip(lower=0).rolling(window, min_periods=1).sum()
        v_down = (-volume_change).clip(lower=0).rolling(window, min_periods=1).sum()
        v_diff = volume_change.abs().rolling(window, min_periods=1).sum() + EPS
        cntp = (change > 0).rolling(window, min_periods=1).mean()
        cntn = (change < 0).rolling(window, min_periods=1).mean()
        wv = weighted_move.rolling(window, min_periods=1)
        rolling = {
            "ROC": close.shift(window) / close, "MA": mean / close, "STD": std / close,
            "BETA": slope / close,
            "RSQR": (cov**2 / (time_var * std**2)).where(std > CONSTANT_ATOL).clip(0, 1),
            "RESI": (close - mean - slope * (time - t.mean())) / close,
            "MAX": hi.max() / close, "MIN": lo.min() / close,
            "QTLU": c.quantile(0.8) / close, "QTLD": c.quantile(0.2) / close, "RANK": c.rank(pct=True),
            "RSV": (close - lo.min()) / (hi.max() - lo.min() + EPS),
            "IMAX": imax / window, "IMIN": imin / window, "IMXD": (imax - imin) / window,
            "CORR": _corr(close, log_volume, window), "CORD": _corr(ratio, log_volume_ratio, window),
            "CNTP": cntp, "CNTN": cntn, "CNTD": cntp - cntn,
            "SUMP": c_up / c_diff, "SUMN": c_down / c_diff, "SUMD": (c_up - c_down) / c_diff,
            "VMA": vol.mean() / (volume + EPS), "VSTD": vol.std() / (volume + EPS),
            "WVMA": wv.std() / (wv.mean() + EPS),
            "VSUMP": v_up / v_diff, "VSUMN": v_down / v_diff, "VSUMD": (v_up - v_down) / v_diff,
        }
        for name, values in rolling.items():
            groups.setdefault(name, {})[f"{name}{window}"] = values
    for group in groups.values():
        factors.update(group)
    return pd.DataFrame(factors).replace([np.inf, -np.inf], np.nan)


def _corr(left, right, window):
    roll = left.rolling(window, min_periods=1)
    right_std = right.rolling(window, min_periods=1).std()
    return roll.corr(right).mask((roll.std() <= CONSTANT_ATOL) | (right_std <= CONSTANT_ATOL)).clip(-1, 1)
