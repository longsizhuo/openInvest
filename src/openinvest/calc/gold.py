"""黄金克价换算纯核（calc 层，ADR-026）

从 utils/gold_price.py 拆出的纯部分：快照数据类 + 常量 + 报告文本。
报价读取、DB 兜底及渠道偏移反推留在 utils/gold_price.py。

公式：
    spot_cny_per_gram = (gold_usd_per_oz / 31.1035) * usdcny_rate
    bank_price = spot_cny_per_gram * (1 + offset_pct)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import math

GOLD_OZ_PER_GRAM = 31.1035


def _consecutive(previous, current):
    day = date.fromisoformat(previous) + timedelta(days=1)
    end = date.fromisoformat(current)
    while day < end:
        if day.weekday() < 5:
            return False
        day += timedelta(days=1)
    return day == end


def paired_history_segments(gold_rows, fx_rows, session):
    """Separate completed observations without bridging an unknown session."""
    segments, tail = [], []
    previous = None
    for day in sorted(gold_rows.keys() | fx_rows.keys()):
        if day >= session:
            break
        if tail and not _consecutive(previous, day):
            segments.append(tail)
            tail = []
        gold, fx = gold_rows.get(day), fx_rows.get(day)
        if not all(type(value) in (int, float) and math.isfinite(value) and value > 0 for value in (gold, fx)):
            if tail:
                segments.append(tail)
                tail = []
            continue
        tail.append(gold * fx / GOLD_OZ_PER_GRAM)
        previous = day
    if tail and not _consecutive(previous, session):
        segments.append(tail)
        tail = []
    return segments, tail


def format_paired_close_returns(gold_prices, fx_prices, session, *, gold_name="GC=F", fx_name="USDCNY=X"):
    """Render identified public series; the caller qualifies their sources and common close date."""
    if not all(type(price) in (int, float) and math.isfinite(price) and price > 0
               for price in (gold_prices.get(session), fx_prices.get(session))):
        return ""
    _, tail = paired_history_segments(gold_prices, fx_prices, session)
    joint_dates = sorted(d for d in gold_prices.keys() & fx_prices.keys() if d < session)
    reference = gold_prices[session] * fx_prices[session] / GOLD_OZ_PER_GRAM
    if not math.isfinite(reference) or reference <= 0:
        return ""
    lines = [f"Completed public reference for {session}: {gold_name} {gold_prices[session]:.5f} USD/troy oz, "
             f"{fx_name} {fx_prices[session]:.5f} CNY/USD, converted {reference:.5f} CNY/g. "
             "Same-date closes can have different cutoff times. This is not a bank quote."]
    for horizon in (1, 5):
        if len(tail) < horizon:
            lines.append(f"{horizon}-session: unknown (no consecutive paired closes).")
            continue
        start = joint_dates[-horizon]
        gold_ratio = gold_prices[session] / gold_prices[start]
        fx_ratio = fx_prices[session] / fx_prices[start]
        changes = [(ratio - 1) * 100 for ratio in (gold_ratio, fx_ratio, gold_ratio * fx_ratio)]
        if not all(math.isfinite(change) for change in changes):
            lines.append(f"{horizon}-session: unknown (invalid return).")
            continue
        lines.append(f"{horizon}-session {start} to {session}: {gold_name} {changes[0]:+.4f}%, "
                     f"{fx_name} {changes[1]:+.4f}%, CNY/g {changes[2]:+.4f}%.")
    return "\n".join(lines)


@dataclass
class GoldPriceSnapshot:
    gold_usd_per_oz: float
    usdcny_rate: float
    spot_cny_per_gram: float
    bank_cny_per_gram: float        # 渠道估值 = 期货汇率换算参考 × (1 + offset)
    offset_pct: float               # 配置的渠道估值偏移
    is_stale: bool = False          # 来源陈旧或时点未核验，包括 DB 缓存兜底


def format_gold_report(snap: GoldPriceSnapshot) -> str:
    """Render the futures/FX reference and the configured channel estimate."""
    gold_at = getattr(snap, "gold_asof", None) or "unknown"
    fx_at = getattr(snap, "fx_asof", None) or "unknown"
    lines = [
        "--- GOLD PRICE REFERENCE ---",
        f"COMEX 黄金期货参考 (GC=F): {snap.gold_usd_per_oz:.2f} USD/oz",
        f"USD/CNY 参考: {snap.usdcny_rate:.4f}",
        f"期货×汇率换算参考: ¥{snap.spot_cny_per_gram:.2f}/g",
        f"渠道估值（换算参考 × (1 + 配置偏移)，偏移 {snap.offset_pct:.2%}）: ¥{snap.bank_cny_per_gram:.2f}/g",
        f"期货asof: {gold_at}; 汇率asof: {fx_at}",
    ]
    if getattr(snap, "is_stale", False):
        lines.append("时效：来源陈旧或报价时点未核验。")
    lines.append("非银行牌价或成交报价。银行双边挂牌和账户实际成交价未知，换月、渠道实际点差及两腿不同步的影响未独立核验。")
    return "\n".join(lines)


__all__ = [
    "GOLD_OZ_PER_GRAM",
    "GoldPriceSnapshot",
    "format_gold_report",
    "format_paired_close_returns",
    "paired_history_segments",
]
