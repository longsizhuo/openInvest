"""get_history_data 首次回填深度：新 symbol 必须拉 2y（修 5d 数据深度 bug）

bug：新加 target_asset 时取价/指标只触发 5d 增量刷新 → DB 仅 5 天数据 →
RSI/MA120/MA250/regime 全 N/A、REGIME=unknown（510500.SS / SPY 复现）。
修法：DB 无该 symbol 历史时首次全量回填 2y，已有历史才走 5d 增量。
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

import openinvest.utils.exchange_fee as ef


class _RecordingTicker:
    """记录 .history(period=...) 收到的 period，返回空 df（不写库）"""
    last_period = None

    def __init__(self, symbol):
        self.symbol = symbol

    def history(self, period=None, **kwargs):
        _RecordingTicker.last_period = period
        return pd.DataFrame()


@pytest.fixture
def recording_yf(monkeypatch):
    _RecordingTicker.last_period = None
    monkeypatch.setattr(ef.yf, "Ticker", _RecordingTicker)
    return _RecordingTicker


def test_fresh_symbol_backfills_2y(recording_yf, monkeypatch):
    """DB 无该 symbol 历史（empty）→ 首次拉 2y 全量回填"""
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: pd.DataFrame())
    ef.get_history_data("FRESH.SS")
    assert recording_yf.last_period == "2y"


def test_shallow_db_backfills_2y(recording_yf, monkeypatch):
    """DB 非空但仅几天（浅）→ 也触发 2y 回填自愈（510500/SPY 复现场景）"""
    # 用明确过去的日期，保证 needs_update 永远为真（不依赖机器"今天"）
    df = pd.DataFrame({"Close": [1.0] * 5},
                      index=pd.to_datetime(["2020-01-01", "2020-01-02",
                                            "2020-01-03", "2020-01-06", "2020-01-07"]))
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: df)
    ef.get_history_data("SHALLOW.SS")
    assert recording_yf.last_period == "2y"


def test_deep_symbol_incremental_5d(recording_yf, monkeypatch):
    """DB 已有足够历史（≥250 根）但今天没更新 → 5d 增量刷新即可（不浪费全量拉取）"""
    idx = pd.date_range("2024-01-01", periods=300, freq="D")
    df = pd.DataFrame({"Close": list(range(1, 301))}, index=idx)
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: df)
    ef.get_history_data("OLD.SS")
    assert recording_yf.last_period == "5d"


def test_mid_depth_still_backfills_2y(recording_yf, monkeypatch):
    """60~249 根（够 RSI 不够 MA250）→ 仍触发 2y，避免 MA250/regime 残缺"""
    idx = pd.date_range("2025-01-01", periods=100, freq="D")
    df = pd.DataFrame({"Close": list(range(1, 101))}, index=idx)
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: df)
    ef.get_history_data("MID.SS")
    assert recording_yf.last_period == "2y"


def test_fetch_failure_flagged_in_attrs(recording_yf, monkeypatch):
    """该刷新时 yfinance 返回空 → 返回库里旧数据并标 attrs["yf_fetch_failed"]=True
    （dca_daily 据此区分「行情源挂了」与「休市」）；库已是今天 → 不拉取、不标。"""
    old = pd.DataFrame({"Close": [1.0] * 300},
                       index=pd.date_range("2020-01-01", periods=300, freq="D"))
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: old.copy())
    assert ef.get_history_data("STALE.SS").attrs["yf_fetch_failed"] is True

    recording_yf.last_period = None
    today = pd.DataFrame({"Close": [1.0] * 300},
                         index=pd.date_range(end=pd.Timestamp.now().normalize(), periods=300, freq="D"))
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: today.copy())
    monkeypatch.setattr(ef._STORE, "seconds_since_fetch", lambda s: 0.0)
    assert ef.get_history_data("FRESH2.SS").attrs["yf_fetch_failed"] is False
    assert recording_yf.last_period is None  # 库已是今天且刚刷过，没拉取

    # 今天这根超过 TTL 没刷 → 再刷 5d；失败不能将缓存盘中bar冒充新鲜行情。
    monkeypatch.setattr(ef._STORE, "seconds_since_fetch", lambda s: float("inf"))
    assert ef.get_history_data("FRESH3.SS").attrs["yf_fetch_failed"] is True
    assert recording_yf.last_period == "5d"


def test_half_formed_nan_bar_is_not_stored(monkeypatch):
    """yfinance 末根 Close=NaN（收盘前半成型 bar）不落库 → 经 get_history_data 读价的
    路径（loaders / quotes / fx）取 iloc[-1] 拿到的是上一根有效收盘，不是 NaN。
    直读 yfinance 的 gold_price / price_sentinel 不经过这道闸，各自 dropna。"""
    idx = pd.to_datetime(["2020-01-02", "2020-01-03"])
    monkeypatch.setattr(ef.yf, "Ticker", lambda s: type("T", (), {
        "history": lambda self, period=None, **kw: pd.DataFrame({"Close": [4.389, float("nan")]}, index=idx)})())
    monkeypatch.setattr(ef._STORE, "get_history_df", lambda s, days=730: pd.DataFrame())
    saved = []
    monkeypatch.setattr(ef._STORE, "save_generic_price", lambda sym, d, close, **kw: saved.append((d, close)))
    ef.get_history_data("NANBAR.SS")
    assert saved == [("2020-01-02", 4.389)]


@pytest.fixture
def legacy_class_share(tmp_path, monkeypatch):
    from openinvest.db import market_store

    monkeypatch.setattr(market_store, "DB_PATH", str(tmp_path / "market.db"))
    store = market_store.MarketStore()
    monkeypatch.setattr(ef, "_STORE", store)
    index = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=1)
    prices = {"BRK-B": 500.0, "AUDCNY=X": 4.7}
    requested = []

    def ticker(symbol):
        requested.append(symbol)
        price = prices.get(symbol)
        frame = pd.DataFrame({"Close": [price]}, index=index) if price is not None else pd.DataFrame()
        return SimpleNamespace(history=lambda **kw: frame)

    monkeypatch.setattr(ef.yf, "Ticker", ticker)
    monkeypatch.setattr("openinvest.utils.fx.get_fx_rate", lambda q, b="CNY", **kw: 1.0 if q == b else 7.0)
    pm = SimpleNamespace(
        cash={"CNY": 1000.0},
        holdings=[{"symbol": "BRK.B", "units": 2.0, "avg_cost": 300.0, "cost_currency": "USD"}],
    )
    yield pm, requested
    store.conn.close()


def test_committee_values_legacy_class_share(legacy_class_share, monkeypatch):
    from openinvest.core.runner.loaders import _build_default_portfolio_summary

    pm, requested = legacy_class_share
    summary = Mock(return_value="summary")
    monkeypatch.setattr("openinvest.utils.portfolio_summary.portfolio_summary_text", summary)

    assert _build_default_portfolio_summary(pm) == "summary"
    assert requested == ["BRK-B"]
    summary.assert_called_once_with(pm, 8000.0, {"BRK.B": 500.0}, excluded=[])


@pytest.mark.parametrize("target", ["BRK.B", "BRK-B"])
def test_daily_report_values_legacy_class_share(legacy_class_share, monkeypatch, target):
    from openinvest.core import committee_runner
    from openinvest.jobs import daily_report

    pm, requested = legacy_class_share
    pm.strategy = {"target_assets": [{"symbol": target, "kind": "equity", "currency": "USD"}]}
    pm.store = Mock()
    pm.get_user_status = Mock(return_value=SimpleNamespace(cash_cny=1000.0, max_single_invest_cny=0.0))
    monkeypatch.setattr(daily_report, "PortfolioManager", lambda: pm)
    monkeypatch.setattr(daily_report, "_MARKET_STORE", ef._STORE)
    summary = Mock(return_value="summary")
    monkeypatch.setattr(daily_report, "_portfolio_summary", summary)

    class ReachedCommittee(Exception):
        pass

    session = Mock(side_effect=ReachedCommittee)
    monkeypatch.setattr(committee_runner, "run_committee_session", session)
    with pytest.raises(ReachedCommittee):
        daily_report.run(send_email=False, optional_model_reviews=False)

    assert requested == ["BRK-B", "AUDCNY=X"]
    assert session.call_args.kwargs["symbols"] == [target]
    _, total, current_prices = summary.call_args.args
    assert total == 8000.0
    assert current_prices["BRK.B"] == 500.0
