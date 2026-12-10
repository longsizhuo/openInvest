"""多时间维度切片分析（calc 层，ADR-026）

从 utils/exchange_fee.py 拆出的纯计算核：所有函数吃传入的 DataFrame，零 fetch。
阶段最大回撤在各切片内计算。波动率与 calc/market_metrics 共用相邻收盘价收益口径。
"""
from __future__ import annotations

from typing import Optional
from decimal import Decimal

import numpy as np
import pandas as pd

from openinvest.calc.market_metrics import TRADING_DAYS_2Y


# N close-to-close changes span N+1 closing observations.
TIMEFRAME_SESSIONS = {"1-Week": 5, "1-Month": 21, "6-Months": 126, "1-Year": 252, "2-Years": TRADING_DAYS_2Y}


def timeframe_returns(close: pd.Series) -> pd.DataFrame:
    """Trailing simple returns on the analysis report's session horizons."""
    return pd.DataFrame({
        label: close.pct_change(periods=sessions, fill_method=None)
        for label, sessions in TIMEFRAME_SESSIONS.items()
    })


def display_market_price(value):
    """The exact source display, preserving a positive sub-tick price."""
    text=f'{value:.4f}'
    return format(Decimal(str(value)),'f') if value>0 and float(text)==0 else text


def _apply_cutoff(df: pd.DataFrame, as_of_date: Optional[str]) -> pd.DataFrame:
    """把 df 截到 cutoff 当日（含）。

    语义：T 日决策时**可以看 T 日的 close**（用户场景：晚间 cron 跑委员会 / 用户睡前
    查 verdict，市场已收盘）。所以保留 `index <= cutoff` 数据，去掉 cutoff 之后所有
    交易日（保证 LLM 看不到未来）。

    跟 backtest_committee.py:_patch_tools_to_date 原有的 `df.index < next_day`
    语义一致。
    """
    if as_of_date is None or df.empty:
        return df
    cutoff = pd.to_datetime(as_of_date)
    # df.index 可能是 tz-aware（yfinance 默认带时区），cutoff 是 naive → 对齐
    try:
        if df.index.tz is not None:
            cutoff = cutoff.tz_localize(df.index.tz)
    except (AttributeError, TypeError):
        pass
    return df[df.index <= cutoff]


# yfinance period 词表。d = 最近 N 根 bar（Yahoo 的 1d/5d 就是最近 N 个交易时段）；
# mo/y = 相对**最后一根 bar** 的日历回看，窗口 (last - offset, last]。
_PERIOD_BARS = {"1d": 1, "5d": 5}
_PERIOD_OFFSETS = {
    "1mo": pd.DateOffset(months=1),
    "3mo": pd.DateOffset(months=3),
    "6mo": pd.DateOffset(months=6),
    "1y": pd.DateOffset(years=1),
    "2y": pd.DateOffset(years=2),
    "5y": pd.DateOffset(years=5),
    "10y": pd.DateOffset(years=10),
}


def _apply_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    """按 yfinance period 截取窗口（先 _apply_cutoff 再调，回测=实盘同口径）。

    2026-10 根因修复：get_history_data 此前无视 period、一律返回 ~730 行（≈3 年），
    取 iloc[0] 的 "1mo MoM"（DXY/TIP/TNX/VIX）实为 ~3 年涨跌，方向可反。
    "max" = 全历史；未知 period 抛 ValueError（静默忽略正是本 bug 的来源）。
    """
    if period not in ("max", "ytd", *_PERIOD_BARS, *_PERIOD_OFFSETS):
        raise ValueError(f"unsupported period: {period!r}")
    if df.empty or period == "max":
        return df
    if period in _PERIOD_BARS:
        return df.tail(_PERIOD_BARS[period])
    last = df.index[-1]
    if period == "ytd":
        return df[df.index.year == last.year]
    return df[df.index > last - _PERIOD_OFFSETS[period]]


# ==========================================
# 数学工具
# ==========================================
def _calc_change(start: float, end: float) -> float:
    if start == 0: return 0.0
    return (end - start) / start


def _calc_max_drawdown(series: pd.Series) -> float:
    if series.empty: return 0.0
    roll_max = series.cummax()
    drawdown = (series - roll_max) / roll_max
    return drawdown.min()


def _calc_volatility(series: pd.Series) -> float:
    if len(series) < 2:
        return 0.0
    from openinvest.calc.market_metrics import _calc_volatility_annualized

    value = _calc_volatility_annualized(series)
    return float("nan") if value is None else value


def _analyze_slice(df_slice: pd.DataFrame, label: str, current_price: float) -> str:
    if df_slice.empty:
        return f"- **{label}**: No Data"
    start_price = df_slice['Close'].iloc[0]
    change = _calc_change(start_price, current_price)
    mdd = _calc_max_drawdown(df_slice['Close'])
    vol_str = ""
    if len(df_slice) > 20:
        vol = _calc_volatility(df_slice['Close'])
        vol_str = f", Vol: {vol:.2%}"
    return f"- **{label}**: Ret: {change:.2%}, MaxDD: {mdd:.2%}{vol_str}"


def analyze_multi_timeframe(hist: pd.DataFrame, title: str, *, include_source_timestamps: bool = True) -> str:
    """格式化层 — 数值计算交给 calc.market_metrics.compute_metrics（SSOT 唯一来源）。

    本函数只负责：拿 metrics dict + 切窗口算阶段收益 + 拼成给 LLM 看的字符串。
    任何 MA / RSI / 分位 / ATR 改动 → 改 calc/market_metrics.py，不要在这里加。
    """
    from openinvest.calc.market_metrics import compute_metrics

    if hist.empty:
        return f"数据缺失: {title}"

    observation = hist.attrs.get('source_observation') or {}
    if not include_source_timestamps:
        observation = {key: observation[key] for key in (
            'provider', 'attribution', 'fetch_status', 'price_basis', 'market_state', 'freshness', 'quote_fresh',
            'history_basis_qualified', 'history_basis',
        ) if key in observation}
    if observation.get('history_basis_qualified') is False:
        import json
        return (f"数据口径未核对: {title}; mixed/unverified price history; "
                "MA, RSI, ATR and historical returns are unavailable.\nSOURCE_OBSERVATION_JSON: "
                + json.dumps(observation, ensure_ascii=False, sort_keys=True, default=str))
    metrics = compute_metrics(hist)
    current_price = metrics["current_price"]
    if current_price is None:
        return f"数据缺失: {title}"

    ma_120 = metrics["ma120"]
    ma_250 = metrics["ma250"]
    rsi_14 = metrics["rsi14"]
    pos = metrics["price_quantile_2y"]
    rvol = metrics.get("rvol")

    rsi_str = f"{rsi_14:.2f}" if rsi_14 is not None else "N/A"
    # CONTAMINATION CHANNEL (ADR-022): 绝对价位/宏观点位逐字进 prompt → 记忆过历史的 LLM 可反推年代;归一化能压低但杀纪律规则(VIX>20=fear 吃绝对值),不可消除。
    report_lines = [
        f"--- {title} ANALYSIS ---",
        # RSI(14) 为 Wilder 平滑（与 TradingView/券商口径一致）
        f"Current Price: {display_market_price(current_price)} | RSI(14, Wilder): {rsi_str}",
    ]

    if pos is not None:
        # 真百分位排名：历史 X% 的交易日收盘价 ≤ 当前价（不是区间归一位置）
        sample_count = min(hist["Close"].count(), TRADING_DAYS_2Y)
        window = "2y" if sample_count == TRADING_DAYS_2Y else f"{sample_count} observed closes"
        report_lines.append(
            f"Price Percentile ({window}): {pos:.0%} (历史 {pos:.0%} 交易日收盘价 ≤ 当前价)"
        )
    if rvol is not None:
        # 相对成交量：> 1 放量，< 1 缩量（依赖 DB 补存 Volume）
        report_lines.append(f"RVOL(20): {rvol:.2f}x (当日量 / 前 20 日均量)")

    report_lines.append("**Timeframe Performance:**")
    for label, sessions in TIMEFRAME_SESSIONS.items():
        window = hist.tail(sessions + 1)
        close = window["Close"]
        valid = np.isfinite(close) & (close > 0)
        if len(window) < sessions + 1 or not valid.all():
            report_lines.append(f"- **{label}**: N/A ({int(valid.sum())}/{sessions + 1} valid closes)")
        else:
            report_lines.append(_analyze_slice(window, label, current_price))

    report_lines.append("**Key Levels:**")
    if ma_120 is not None:
        report_lines.append(f"- MA120 (Trend): {ma_120:.4f}")
    if ma_250 is not None:
        report_lines.append(f"- MA250 (Base): {ma_250:.4f}")
        if ma_250 != 0:
            bias = (current_price / ma_250 - 1)
            report_lines.append(f"- MA250 Deviation: {bias:.2%}")

    # Every entry uses this formatter. Relative observations must reach both
    # Direct and Coordinator, rather than making Risk infer a baseline from
    # the asset's absolute volatility or a distant maximum drawdown.
    import json
    from openinvest.calc.risk_context import comparative_risk_context
    if observation:
        safe = {key: observation[key] for key in ('provider','fetch_status','price_basis','received_at',
            'bar_asof','quote_asof','market_state','freshness','quote_fresh','history_basis_qualified','history_basis') if key in observation}
        report_lines.append('SOURCE_OBSERVATION_JSON: ' + json.dumps(safe, ensure_ascii=False, sort_keys=True, default=str))
    relative_risk = comparative_risk_context(hist)
    if not include_source_timestamps:
        relative_risk = {key:value for key,value in relative_risk.items() if key not in ('observation_bar','reference_last_bar')}
    report_lines.append("PRIOR_SESSION_RISK_REFERENCE_JSON: " + json.dumps(
        relative_risk, ensure_ascii=False, sort_keys=True, allow_nan=False))
    report_lines.append("Historical percentiles describe past observations, not forecast probabilities. "
                        "Normal asset volatility, a new risk change and unknown account loss tolerance are separate questions.")

    return "\n".join(report_lines)


__all__ = [
    "_apply_cutoff",
    "_apply_period",
    "_calc_change",
    "_calc_max_drawdown",
    "_calc_volatility",
    "_analyze_slice",
    "analyze_multi_timeframe",
]
