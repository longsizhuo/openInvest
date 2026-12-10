"""mstat — 评测统计层(M-stat,优化计划 v5 第一等公民)。

每个函数钉参考实现,对已知答案 fixture 单测(见 test_mstat.py)。闸子的可信度全吊在这层,
所以宁可慢、宁可对着 scipy/statsmodels 的 canonical 调用钉死,也不自己手搓出微妙错的统计。

计算核与签名研究包共用 openinvest.calc.signal_statistics。

参考:
- Spearman rank-IC:scipy.stats.spearmanr
- Newey-West HAC t:statsmodels OLS(cov_type='HAC');auto 带宽 = Newey-West(1994) floor(4·(n/100)^(2/9))
- PSR / Deflated Sharpe:Bailey & López de Prado, "The Deflated Sharpe Ratio"
  (JPM 2014;SSRN abstract_id=2460551),公式逐字抄自论文 PDF(本仓 fixture 已对论文式独立复算):
    · Eq(1) 期望最大 SR:E[max{SRₙ}] = E[{SRₙ}] + √V[{SRₙ}]·((1−γ)·Z⁻¹(1−1/N) + γ·Z⁻¹(1−1/(N·e)))
      γ≈0.5772(Euler-Mascheroni),Z=标准正态 CDF;DSR 用 E[{SRₙ}]=0 → SR₀ = √V·(…)。
    · Eq(2) DSR:Z[(SR−SR₀)·√(T−1) / √(1 − γ̂₃·SR + (γ̂₄−1)/4·SR²)]。
  ⚠ 约定(论文口径,踩错就静默错):① SR 与 T **同周期、非年化**(per-observation SR + 样本观测数 T);
  ② γ̂₄ 是**全峰度(正态=3)**,不是 excess kurtosis(差 3 = 经典 off-by 错);
  ③ SR₀ 依赖**所有试过的腿的 SR 的方差** V[{SRₙ}](= sr_std_trials²),不是只靠 N 计数——台账须存每条腿的 SR。
- Holm:step-down,等价 statsmodels.stats.multitest.multipletests('holm')
- 两样本桶差异:scipy.stats.mannwhitneyu(非参,稳健于非正态收益)

⚠ 多重比较族:Q1("所有试过的腿")与 Q2("3 资产 × 窗口 × regime 对")是两个独立族,各自 holm()。
"""
from __future__ import annotations

from typing import Any, Dict, Sequence

import numpy as np

from openinvest.calc.signal_statistics import (
    deflated_sharpe, expected_max_sharpe, nw_auto_lag, nw_tstat, psr, rank_ic,
)


def icir(ics: Sequence[float]) -> float:
    """IC 信息比率 = mean(IC)/std(IC)(跨期,ddof=1)。<2 个有效值或零方差 → nan。"""
    a = np.asarray([x for x in ics if np.isfinite(x)], dtype=float)
    if len(a) < 2:
        return float("nan")
    sd = a.std(ddof=1)
    if sd == 0:
        return float("nan")
    return float(a.mean() / sd)


def n_eff_breadth(weights: Sequence[float]) -> float:
    """有效宽度 N_eff = 1/Σwᵢ²(w 归一到和=1)。等权 N → N;集中 → <N。
    ⚠ 这是"参与度/breadth"口径,不是重叠窗口的有效独立样本数——后者 Q2 走
    regime_probability 的 effective_n(已有)。不要拿 raw N 套 √breadth,用本函数。"""
    w = np.asarray(weights, dtype=float)
    w = w[np.isfinite(w) & (w > 0)]
    if w.sum() <= 0:
        return 0.0
    w = w / w.sum()
    return float(1.0 / np.square(w).sum())


def holm(pvalues: Sequence[float]) -> list:
    """Holm-Bonferroni step-down 校正,返回 adjusted p(与输入同序)。
    对【一个比较族】调用;Q1 与 Q2 是不同族,各调各的。等价 statsmodels multipletests('holm')。"""
    p = np.asarray(pvalues, dtype=float)
    n = len(p)
    if n == 0:
        return []
    order = np.argsort(p, kind="stable")
    adj = np.empty(n, dtype=float)
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, (n - rank) * p[idx])
        adj[idx] = min(running, 1.0)
    return adj.tolist()


def two_sample_diff(a: Sequence[float], b: Sequence[float]) -> Dict[str, Any]:
    """两桶 forward return 差异检验(Mann-Whitney U,非参,双侧)。
    返回 {p, median_a, median_b, n_a, n_b, effect}(effect = 中位数差)。任一桶 <3 → p=nan。"""
    from scipy.stats import mannwhitneyu

    aa = np.asarray([x for x in a if np.isfinite(x)], dtype=float)
    bb = np.asarray([x for x in b if np.isfinite(x)], dtype=float)
    if len(aa) < 3 or len(bb) < 3:
        return {"p": float("nan"), "median_a": float("nan"), "median_b": float("nan"),
                "n_a": int(len(aa)), "n_b": int(len(bb)), "effect": float("nan")}
    _, p = mannwhitneyu(aa, bb, alternative="two-sided")
    return {"p": float(p), "median_a": float(np.median(aa)), "median_b": float(np.median(bb)),
            "n_a": int(len(aa)), "n_b": int(len(bb)), "effect": float(np.median(aa) - np.median(bb))}


__all__ = [
    "rank_ic", "icir", "nw_auto_lag", "nw_tstat", "n_eff_breadth",
    "psr", "expected_max_sharpe", "deflated_sharpe", "holm", "two_sample_diff",
]
