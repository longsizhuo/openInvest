"""Forecast statistics shared with the signal-eval experiments.

Newey–West uses the statsmodels HAC covariance. PSR/DSR use Bailey and
López de Prado (2014), equations (1) and (2), with same-period Sharpe
and full kurtosis (normal = 3).
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np


_EULER_MASCHERONI = 0.5772156649015329


def rank_ic(signal: Sequence[float], fwd: Sequence[float]) -> float:
    """单期横截面 Spearman rank-IC(signal vs forward return)。NaN 成对剔除;
    有效对 < 3 返回 nan。构造上差掉了"所有标的共有的 forward return"(只测相对排序)。"""
    from scipy.stats import spearmanr

    s = np.asarray(signal, dtype=float)
    f = np.asarray(fwd, dtype=float)
    m = np.isfinite(s) & np.isfinite(f)
    if m.sum() < 3:
        return float("nan")
    rho, _ = spearmanr(s[m], f[m])
    return float(rho)


def nw_auto_lag(n: int) -> int:
    """Newey-West(1994) 自动带宽 floor(4·(n/100)^(2/9))。"""
    if n < 1:
        return 0
    return int(math.floor(4 * (n / 100.0) ** (2.0 / 9.0)))


def nw_tstat(x: Sequence[float], lag: Optional[int] = None) -> float:
    """序列 x 检验 H0:mean=0 的 Newey-West(HAC)t 统计量。
    lag=None → 自动带宽(nw_auto_lag);lag=0 → White。<3 个有效值 → nan。
    实现走 statsmodels OLS(x~1, cov_type='HAC') 的 const t 值——canonical,fixture 钉死。"""
    import statsmodels.api as sm

    a = np.asarray([v for v in x if np.isfinite(v)], dtype=float)
    n = len(a)
    if n < 3:
        return float("nan")
    L = nw_auto_lag(n) if lag is None else int(lag)
    res = sm.OLS(a, np.ones(n)).fit(
        cov_type="HAC", cov_kwds={"maxlags": L, "use_correction": True}
    )
    return float(res.tvalues[0])


def event_rank_ic_hac(
    signal: Sequence[float], forward: Sequence[float], day: Sequence[int], *, lag: int,
) -> tuple[float, float]:
    """Pooled Spearman IC with a HAC t-stat on same-date rank contributions.

    `day` contains calendar ordinals. Missing event days retain their spacing,
    and events on the same day share one HAC observation. The t-stat tests
    zero rank covariance; the pooled IC gives each event equal weight.
    """
    from scipy.stats import rankdata

    if len(signal) < 3:
        return float("nan"), float("nan")
    ranks = rankdata([signal, forward], axis=1)
    scale = ranks.std(axis=1)
    if np.any(scale == 0):
        return float("nan"), float("nan")
    x, y = (ranks - ranks.mean(axis=1, keepdims=True)) / scale[:, None]
    cross = x * y
    ic = float(cross.mean())
    dates = np.asarray(day, dtype=int)
    offsets = dates - dates.min()
    clusters = np.bincount(offsets, weights=cross - ic)
    # Center each event before clustering so a busy day affects variance in
    # proportion to its influence on the pooled mean, rather than its count.
    contributions = ic + clusters * (len(clusters) / len(cross))
    t = nw_tstat(contributions, lag=min(lag, len(clusters) - 1)) if len(set(day)) >= 3 else float("nan")
    return ic, t


def trailing_excess(closes: Sequence[float], entry: float, exit: float, horizon: int, *, lookback: int = 252) -> float:
    """Event return less the same asset's mean of fully completed horizon returns."""
    known = np.asarray(closes[-(lookback + horizon):], dtype=float)
    if len(known) < lookback + horizon:
        raise ValueError("trailing excess requires a mature reference window")
    return float(exit / entry - np.mean(known[horizon:] / known[:-horizon]))


def psr(sr: float, T: int, *, sr_benchmark: float = 0.0,
        skew: float = 0.0, kurt: float = 3.0) -> float:
    """Probabilistic Sharpe Ratio(Bailey-LdP 2012)。sr / sr_benchmark 同周期(非年化);
    skew/kurt 为收益偏度/峰度(正态 kurt=3)。返回 P(真 SR > sr_benchmark)。
    skew=0,kurt=3,benchmark=0 → 退化 Φ(sr·√(T−1))。"""
    from scipy.stats import norm

    if T < 2:
        return float("nan")
    denom = math.sqrt(max(1e-12, 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr))
    z = (sr - sr_benchmark) * math.sqrt(T - 1.0) / denom
    return float(norm.cdf(z))


def expected_max_sharpe(sr_std_trials: float, n_trials: int) -> float:
    """N 次独立试验下 SR 最大值的期望(Bailey-LdP 2014,Gumbel 近似):
    sr_std·[(1−γ)·Z⁻¹(1−1/N) + γ·Z⁻¹(1−1/(N·e))],γ=Euler-Mascheroni。N≤1 → 0。
    这是 DSR 的"选择偏差基准"——试过越多腿,光靠运气能达到的最大 SR 越高。"""
    from scipy.stats import norm

    if n_trials <= 1 or sr_std_trials <= 0:
        return 0.0
    g = _EULER_MASCHERONI
    return float(
        sr_std_trials
        * ((1 - g) * norm.ppf(1 - 1.0 / n_trials) + g * norm.ppf(1 - 1.0 / (n_trials * math.e)))
    )


def deflated_sharpe(sr: float, T: int, n_trials: int, sr_std_trials: float,
                    *, skew: float = 0.0, kurt: float = 3.0) -> float:
    """Deflated Sharpe Ratio(Bailey-LdP 2014):PSR 相对"N 次试验期望最大 SR"的基准。
    sr_std_trials = 各试验 SR 的标准差(选择效应规模)。返回 DSR∈[0,1];铁律阈值 >0.95。
    n_trials=1 → 基准 0 → 退化 PSR(sr vs 0)。"""
    sr0 = expected_max_sharpe(sr_std_trials, n_trials)
    return psr(sr, T, sr_benchmark=sr0, skew=skew, kurt=kurt)
