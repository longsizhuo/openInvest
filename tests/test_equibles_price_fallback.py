"""Equibles 价格兜底：yfinance 被限流/抓空时 A 股 / 港股个股走 Equibles 日线。

接线点：exchange_fee.get_history_data 的 yfinance 失败/返回空分支
→ _equibles_fallback → equibles.fetch_daily_prices → save_generic_price(source="equibles")。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

import openinvest.utils.equibles as eq
import openinvest.utils.exchange_fee as ef
from openinvest.services.market_cache import MarketCache

_TABLE = """Daily prices for XSHG:600519 (Kweichow Moutai Co.,Ltd.), quoted in CNY:

| Date | Open | High | Low | Close | Adj Close | Volume |
|------|------|------|-----|-------|-----------|--------|
| 2026-06-25 | 1207.00 | 1227.00 | 1200.00 | 1212.10 | 1184.08 | 4,844,649 |
| 2026-06-26 | 1199.00 | 1199.00 | 1168.10 | 1168.63 | 1168.63 | 5,006,647 |

_Adj Close is the provider-adjusted close._

Data: Equibles - https://equibles.com/stocks/xshg/600519/summary"""


class _EmptyTicker:
    """yfinance 返回空 df（被墙/被限流的典型表现）"""

    def __init__(self, symbol):
        pass

    def history(self, period=None, **kwargs):
        return pd.DataFrame()


@pytest.fixture
def yf_down(monkeypatch):
    monkeypatch.setattr(ef.yf, "Ticker", _EmptyTicker)


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("EQUIBLES_API_KEY", "eq_test")


def _fake_store(monkeypatch, saved, preset=None):
    """_STORE 双向 mock：save_generic_price 记录写入（同日覆盖），get_history_df 回读。"""
    rows = dict(preset or {})  # date -> close

    def fake_save(symbol, date_str, close, source="yfinance", **kwargs):
        saved.append({"symbol": symbol, "date": date_str, "close": close, "source": source, **kwargs})
        rows[date_str] = close

    def fake_get(symbol, days=730):
        if not rows:
            return pd.DataFrame()
        ds = sorted(rows)
        return pd.DataFrame({"Close": [rows[d] for d in ds]}, index=pd.to_datetime(ds))

    monkeypatch.setattr(ef._STORE, "save_generic_price", fake_save)
    monkeypatch.setattr(ef._STORE, "get_history_df", fake_get)


def _fake_tool(monkeypatch, calls, text=_TABLE):
    def fake_call(name, args, api_key):
        calls.append((name, args))
        return text
    monkeypatch.setattr(eq, "call_tool", fake_call)


def test_fetch_daily_prices_parses_table(key, monkeypatch):
    calls = []
    _fake_tool(monkeypatch, calls)
    df = eq.fetch_daily_prices("600519.SS", "2026-06-01")

    assert calls == [("GetStockPrices", {"ticker": "XSHG:600519", "startDate": "2026-06-01", "maxResults": 500})]
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Adj Close", "Volume"]
    assert [d.strftime("%Y-%m-%d") for d in df.index] == ["2026-06-25", "2026-06-26"]
    assert df["Close"].iloc[0] == 1212.10 and df["Adj Close"].iloc[0] == 1184.08
    assert df["Volume"].iloc[0] == 4844649


def test_fetch_daily_prices_not_covered_returns_none(key, monkeypatch):
    _fake_tool(monkeypatch, [], text="Listing 'XSHG:510300' not found. Use a bare ticker ...")
    assert eq.fetch_daily_prices("510300.SS", "2026-06-01") is None


def test_yfinance_down_a_share_falls_back_to_equibles(yf_down, key, monkeypatch):
    saved, calls = [], []
    _fake_store(monkeypatch, saved)
    _fake_tool(monkeypatch, calls)

    df = ef.get_history_data("600519.SS")

    assert len(calls) == 1 and calls[0][1]["ticker"] == "XSHG:600519"
    first = saved[0]
    # 与 yfinance 路径同口径：Close=含分红复权（Adj Close），close_raw=只按拆股复权（Close）
    assert first["source"] == "equibles" and first["date"] == "2026-06-25"
    assert first["close"] == pytest.approx(1184.08) and first["close_raw"] == pytest.approx(1212.10)
    assert first["high"] == pytest.approx(1227.00 * 1184.08 / 1212.10)
    assert first["volume"] == 4844649
    assert not df.empty and df.attrs["yf_fetch_failed"] is False  # The selected alternative succeeded.
    source = df.attrs['source_observation']
    assert source['provider'] == 'equibles' and source['fetch_status'] == 'ok'
    assert source['quote_fresh'] is False  # Date-only historical prices remain references.
    assert source['attribution'] == eq.ATTRIBUTION
    assert eq.ATTRIBUTION in ef.analyze_multi_timeframe(df, "Moutai", include_source_timestamps=False)


def test_fallback_throttled_across_calls(yf_down, key, monkeypatch):
    saved, calls = [], []
    _fake_store(monkeypatch, saved)
    _fake_tool(monkeypatch, calls, text="Listing not found")   # 没覆盖也要节流，不能每次烧额度

    ef.get_history_data("600519.SS")
    ef.get_history_data("600519.SS")
    assert len(calls) == 1


def test_no_key_or_unmapped_symbol_never_calls(yf_down, monkeypatch):
    monkeypatch.delenv("EQUIBLES_API_KEY", raising=False)
    saved = []
    _fake_store(monkeypatch, saved)
    monkeypatch.setattr(eq, "call_tool", lambda *a, **k: pytest.fail("不该调 Equibles"))

    assert ef.get_history_data("600519.SS").empty
    monkeypatch.setenv("EQUIBLES_API_KEY", "eq_test")
    assert ef.get_history_data("AAPL").empty and saved == []


@pytest.mark.parametrize(("today", "full_start"), [
    ("2026-06-27", "2024-06-27"),
    ("2027-01-01", "2025-01-01"),
    ("2028-02-29", "2026-03-01"),
    # 两个普通日期分别覆盖跨过闰日和回溯起点恰好落在闰日的情况。
    ("2028-03-01", "2026-03-02"),
    ("2030-02-28", "2028-02-29"),
])
def test_deep_history_increments_and_refetches_on_basis_shift(yf_down, key, monkeypatch, today, full_start):
    """库里够深 → 只拉最后一根往前 7 天；重叠日整体偏移 >1%（分红后全历史重算）→ 改拉 2 年重写。"""
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = cls.fromisoformat(today + "T12:00:00+00:00")
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(ef, "datetime", FixedDatetime)
    preset = {d.strftime("%Y-%m-%d"): 1300.0 for d in pd.bdate_range(end="2026-06-26", periods=300)}
    saved, calls = [], []
    _fake_store(monkeypatch, saved, preset)
    _fake_tool(monkeypatch, calls)   # 重叠日 06-25 1184.08 vs 库里 1300；06-26 1168.63 vs 1300

    ef.get_history_data("600519.SS")

    assert [args["startDate"] for _, args in calls] == ["2026-06-19", full_start]


def test_prices_cache_by_start_and_utc_day_keeps_source_metadata(key, monkeypatch):
    now = [datetime(2026, 6, 27, tzinfo=UTC)]
    monkeypatch.setattr(eq, "utc_now", lambda: now[0])
    calls = []
    _fake_tool(monkeypatch, calls)
    first = eq.fetch_daily_prices("600519.SS", "2026-06-01")
    now[0] += timedelta(hours=23, minutes=59)
    monkeypatch.setenv("EQUIBLES_API_KEY", "another-tenant")
    second = eq.fetch_daily_prices("600519.SS", "2026-06-01")
    pd.testing.assert_frame_equal(first, second)
    assert len(calls) == 1
    assert first.attrs == second.attrs == {
        "attribution": eq.ATTRIBUTION, "retrieved_at_utc": "2026-06-27T00:00:00+00:00",
    }
    eq.fetch_daily_prices("600519.SS", "2026-06-23")
    assert len(calls) == 2
    now[0] += timedelta(minutes=1)
    assert eq.fetch_daily_prices("600519.SS", "2026-06-01").attrs["retrieved_at_utc"].startswith("2026-06-28")
    assert len(calls) == 3


def test_prices_ttl_can_expire_before_utc_day_rollover(key, monkeypatch):
    now = [datetime(2026, 6, 27, 10, tzinfo=UTC)]
    monkeypatch.setattr(eq, "utc_now", lambda: now[0])
    monkeypatch.setenv("OPENINVEST_EQUIBLES_PRICES_TTL_SECONDS", "60")
    calls = []
    _fake_tool(monkeypatch, calls)
    eq.fetch_daily_prices("600519.SS", "2026-06-01")
    now[0] += timedelta(seconds=59)
    eq.fetch_daily_prices("600519.SS", "2026-06-01")
    assert len(calls) == 1
    now[0] += timedelta(seconds=1)
    eq.fetch_daily_prices("600519.SS", "2026-06-01")
    assert len(calls) == 2


@pytest.mark.parametrize("closes", [("NaN", "N/A"), ("0", "-1"), ("inf", "-inf")])
def test_invalid_closes_never_fill_positive_price_cache(key, monkeypatch, closes):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(eq, "utc_now", lambda: now)
    text = _TABLE.replace("| 1212.10 |", f"| {closes[0]} |").replace("| 1168.63 |", f"| {closes[1]} |")
    calls = []
    _fake_tool(monkeypatch, calls, text)

    assert eq.fetch_daily_prices("600519.SS", "2026-06-01") is None
    assert MarketCache().get("equibles_prices", "XSHG:600519", scope="2026-06-01", revision="2026-06-27", at=now) is None
    _fake_tool(monkeypatch, calls, _TABLE.replace("| 1168.63 |", "| NaN |", 1))
    assert eq.fetch_daily_prices("600519.SS", "2026-06-01")["Close"].iloc[0] == pytest.approx(1212.10)
    assert eq.fetch_daily_prices("600519.SS", "2026-06-01") is not None
    assert len(calls) == 2


def test_daily_prices_refresh_an_invalid_preexisting_cache_entry(key, monkeypatch):
    now = datetime(2026, 6, 27, tzinfo=UTC)
    monkeypatch.setattr(eq, "utc_now", lambda: now)
    old_text = _TABLE.replace("| 1212.10 |", "| NaN |").replace("| 1168.63 |", "| NaN |")
    MarketCache().put("equibles_prices", "XSHG:600519", {"text": old_text, "retrieved_at_utc": now.isoformat()},
                      scope="2026-06-01", revision="2026-06-27", at=now, ttl=timedelta(days=1))
    calls = []
    _fake_tool(monkeypatch, calls)
    result = eq.fetch_daily_prices("600519.SS", "2026-06-01")
    assert result["Close"].iloc[0] == pytest.approx(1212.10)
    assert len(calls) == 1


@pytest.mark.parametrize("tool_error", [False, True])
def test_not_found_cache_lasts_24_hours_across_dates_and_start_ranges(key, monkeypatch, tool_error):
    now = [datetime(2026, 6, 27, 23, 30, tzinfo=UTC)]
    monkeypatch.setattr(eq, "utc_now", lambda: now[0])
    calls = []

    def fetch(_, args, api_key):
        calls.append(args["ticker"])
        text = "Listing 'XSHG:510300' not found. Use a bare ticker ..."
        if tool_error:
            raise eq.EquiblesToolError(text)
        return text

    monkeypatch.setattr(eq, "call_tool", fetch)
    assert eq.fetch_daily_prices("510300.SS", "2026-06-01") is None
    now[0] += timedelta(hours=23, minutes=59)
    assert eq.fetch_daily_prices("510300.SS", "2026-06-25") is None
    assert calls == ["XSHG:510300"]
    now[0] += timedelta(minutes=1)
    assert eq.fetch_daily_prices("510300.SS", "2026-06-25") is None
    assert calls == ["XSHG:510300"] * 2


def test_transient_errors_are_never_cached_as_missing(key, monkeypatch):
    calls = []

    def fetch(*args):
        calls.append(args)
        if len(calls) == 1:
            raise eq.EquiblesToolError("API key not found")
        return _TABLE

    monkeypatch.setattr(eq, "call_tool", fetch)
    assert eq.fetch_daily_prices("600519.SS", "2026-06-01") is None
    assert eq.fetch_daily_prices("600519.SS", "2026-06-01") is not None
    assert len(calls) == 2
