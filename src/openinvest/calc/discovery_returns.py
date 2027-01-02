"""事件研究纯计算。日历独立于个股报价，所有比较使用同一对交易日。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, timedelta
from math import isfinite
from statistics import fmean

from openinvest.calc.regime_probability import forward_return

HORIZONS = (30, 90)


def _on_or_after(sessions: list[date], target: date, as_of: date) -> date | None:
    i = bisect_left(sessions, target)
    return sessions[i] if i < len(sessions) and sessions[i] <= as_of else None


def event_returns(day: date, sessions: list[date], as_of: date, asset, benchmark) -> dict:
    """信号日之后首个交易日收盘入场。停牌、缺价和未到期均不得填零或顺延个股。"""
    import pandas as pd

    i = bisect_right(sessions, day)
    entry = sessions[i] if i < len(sessions) and sessions[i] <= as_of else None
    results = {"entry_day": entry.isoformat() if entry else None}
    for days in HORIZONS:
        key = f"{days}d"
        end = _on_or_after(sessions, entry + timedelta(days=days), as_of) if entry else None
        if entry is None or end is None:
            results[key] = {"status": "not_mature"}
            continue
        result = {"exit_day": end.isoformat()}
        first, last = pd.Timestamp(entry), pd.Timestamp(end)
        for name, series in (("benchmark", benchmark), ("asset", asset)):
            if series is None or first not in series.index:
                result["status"] = f"missing_{name}_entry"
                break
            if last not in series.index:
                result["status"] = f"missing_{name}_exit"
                break
        else:
            # 两个端点均已按统一交易日历校验，复用仓库的日历天收益定义。
            r = forward_return("", entry.isoformat(), days, closes=asset)
            b = forward_return("", entry.isoformat(), days, closes=benchmark)
            if r is None or b is None or not all(isfinite(x * 100) for x in (r, b, r - b)):
                raise ValueError("端点校验与收益计算不一致")
            result.update(status="ok", asset_pct=r * 100, benchmark_pct=b * 100, excess_pp=(r - b) * 100)
        results[key] = result
    return results


def _quantile(values: list[float], q: float) -> float:
    index = q * (len(values) - 1)
    i = int(index)
    return values[i] + (index - i) * (values[min(i + 1, len(values) - 1)] - values[i])


def distribution(events: list[dict], days: int) -> dict:
    """每个事件权重相同。样本少于 30 时不展示胜率，样本量与缺失原因始终保留。"""
    key = f"{days}d"
    counts = Counter(row[key]["status"] for row in events)
    valid = [row for row in events if row[key]["status"] == "ok"]
    n = len(valid)
    matured = len(events) - counts["not_mature"]
    result = {"events": len(events), "n": n, "issuers": len({row["issuer_cik"] for row in valid}),
              "status_counts": dict(sorted(counts.items())), "small_sample": n < 30,
              "matured_events": matured, "missing_price_events": matured - n,
              "matured_price_coverage_pct": 100 * n / matured if matured else None,
              "estimate_scope": "event_weighted_complete_cases",
              "independence_assumed": False}
    if not valid:
        return result
    values = sorted(row[key]["excess_pp"] for row in valid)
    result.update(
        asset_mean_pct=fmean(row[key]["asset_pct"] for row in valid),
        benchmark_mean_pct=fmean(row[key]["benchmark_pct"] for row in valid),
        mean_excess_pp=fmean(values),
        quantiles_pp={f"p{p}": _quantile(values, p / 100) for p in (10, 25, 50, 75, 90)},
        positive_excess_pct=100 * sum(v > 0 for v in values) / n if n >= 30 else None,
    )
    return result
