"""单测：宏观入口保留 DXY 与 TIP ETF 的原始观测类型。

黄金/商品类资产的"基本面"=货币因素，由 Macro 看，不新增角色。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


_NY = ZoneInfo("America/New_York")
_MONDAY = datetime(2026, 11, 9, 19, tzinfo=timezone.utc)


def _df(values):
    return pd.DataFrame(
        {"Close": values}, index=pd.date_range(end=pd.Timestamp.now().normalize(), periods=len(values)),
    )


def _fake_get_history(monkeypatch, mapping):
    import openinvest.utils.exchange_fee as ef

    def fake(symbol, period="1mo", as_of_date=None):
        return mapping.get(symbol, pd.DataFrame())
    monkeypatch.setattr(ef, "get_history_data", fake)


def _dated_daily(symbol, values, *, now=None, days_ago=1, completed=True, latest_schedule=False):
    from openinvest.utils.market_observation import history_observation

    now = now or datetime.now(timezone.utc)
    day = now.astimezone(_NY).date() - timedelta(days=days_ago)
    schedule_day = now.astimezone(_NY).date() if latest_schedule else day
    received = now if latest_schedule else datetime.combine(day, time(18 if completed else 13), _NY).astimezone(timezone.utc)
    start = datetime.combine(schedule_day, time(9, 30), _NY).timestamp()
    end = datetime.combine(schedule_day, time(16), _NY).timestamp()
    frame = pd.DataFrame({"Close": values}, index=pd.date_range(end=day, periods=len(values)))
    source = history_observation(frame, now=now, received_at=received,
        metadata={"symbol": symbol, "currency": "USD", "exchangeTimezoneName": _NY.key,
                  "currentTradingPeriod": {"regular": {"start": start, "end": end}}})
    frame.attrs["source_observation"] = {**source, "symbol": symbol, "latest_price_observed": True,
                                         "history_basis_qualified": True}
    return frame


def _fixed_macro_clock(monkeypatch):
    from openinvest.utils import market_observation

    monkeypatch.setattr(market_observation, "observation_now", lambda: _MONDAY)


def test_macro_uses_qualified_last_close_and_distinguishes_unfinished_daily_bar(monkeypatch):
    from openinvest.capabilities.tools import _impl_get_macro_snapshot
    from openinvest.utils.exchange_fee import get_macro_data, macro_input_health

    _fixed_macro_clock(monkeypatch)
    friday = _dated_daily("DX-Y.NYB", [99.0, 100.0], now=_MONDAY, days_ago=3)
    friday.attrs["source_observation"]["fetch_status"] = "cached"
    monday = _dated_daily("TIP", [100.0, 101.0], now=_MONDAY, days_ago=0, completed=False)
    assert friday.attrs["source_observation"]["quote_fresh"] is False
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.25]),
        "^VIX": _df([15.0, 18.0]),
        "DX-Y.NYB": friday, "TIP": monday,
    })
    out = get_macro_data()
    assert macro_input_health(out)["valid"] is True
    assert "completed session 2026-11-06 (America/New_York)" in out
    assert "daily observation 2026-11-09 (America/New_York); close unconfirmed" in out
    assert "2026-11-09T18:00:00+00:00" in out
    snapshot = _impl_get_macro_snapshot()
    assert snapshot["dxy"] == 100.0 and snapshot["tip_1mo_pct"] == 1.0


@pytest.mark.parametrize("defect", ["wrong_symbol", "wrong_provider_symbol", "stale", "failed", "status_failed",
    "wrong_basis", "not_observed", "no_witness", "future_bar", "future_time_same_day", "future_receipt",
    "wrong_bar", "wrong_session", "missing_end", "other_session_end", "invalid_end", "end_after_receipt",
    "nonpositive", "nonfinite"])
@pytest.mark.parametrize("symbol,snapshot_key,line", [
    ("DX-Y.NYB", "dxy", "US Dollar Index"), ("TIP", "tip_1mo_pct", "TIPS bond ETF price"),
])
def test_unqualified_optional_daily_factor_does_not_spoil_core_report(monkeypatch, defect, symbol, snapshot_key, line):
    from openinvest.capabilities.tools import _impl_get_macro_snapshot
    from openinvest.utils.exchange_fee import get_macro_data, macro_input_health

    _fixed_macro_clock(monkeypatch)
    age = {"stale": 7, "future_bar": -1, "future_time_same_day": 0}.get(defect, 3)
    daily = _dated_daily(symbol, [99.0, 100.0], now=_MONDAY, days_ago=age, completed=age != 0,
                         latest_schedule=defect == "missing_end")
    source = daily.attrs["source_observation"]
    source_changes = {
        "wrong_symbol": {"symbol": "OTHER"}, "wrong_provider_symbol": {"provider_symbol": "OTHER"},
        "status_failed": {"fetch_status": "failed"}, "wrong_basis": {"price_basis": "unverified"},
        "not_observed": {"latest_price_observed": False},
        "future_receipt": {"received_at": (_MONDAY + timedelta(minutes=1)).isoformat()},
        "wrong_bar": {"bar_asof": "2026-11-05"}, "wrong_session": {"session_date": "2026-11-05"},
    }
    source.update(source_changes.get(defect, {}))
    label = source["session_date"]
    if defect == "missing_end":
        # The provider has Monday's session schedule, but the last daily price is Friday's.
        assert source["latest_bar_completed"] is True and source["completion_ends"] == {}
    elif defect == "other_session_end":
        source["completion_ends"] = {"2026-11-05": source["completion_ends"][label]}
    elif defect == "invalid_end":
        source["completion_ends"][label] = "unknown"
    elif defect == "end_after_receipt":
        source["completion_ends"][label] = (datetime.fromisoformat(source["received_at"]) + timedelta(seconds=1)).isoformat()
    if defect == "future_time_same_day":
        daily.index += pd.Timedelta(hours=15)
        source["bar_asof"] = str(daily.index[-1])
    if defect == "failed":
        daily.attrs["yf_fetch_failed"] = True
    if defect == "no_witness":
        del daily.attrs["source_observation"]
    if defect == "nonpositive":
        daily.iloc[-1, 0] = 0.0
    if defect == "nonfinite":
        daily.iloc[-1, 0] = float("inf")
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.25]),
        "^VIX": _df([15.0, 18.0]),
        symbol: daily,
    })
    out = get_macro_data()
    assert macro_input_health(out)["valid"] is True
    assert "US 10Y Treasury Yield" in out and "CBOE Volatility Index" in out
    assert line not in out
    snapshot = _impl_get_macro_snapshot()
    assert snapshot[snapshot_key] is None and not snapshot["observations"][snapshot_key]["available"]


def test_completed_macro_session_can_end_at_original_receipt(monkeypatch):
    from openinvest.utils.exchange_fee import macro_daily_source

    _fixed_macro_clock(monkeypatch)
    frame = _dated_daily("DX-Y.NYB", [99.0, 100.0], now=_MONDAY, days_ago=3)
    source = frame.attrs["source_observation"]
    source["received_at"] = source["completion_ends"][source["session_date"]]
    assert macro_daily_source(frame, "DX-Y.NYB", max_age=3)[1] == 100.0


@pytest.mark.parametrize("defect", ["single", "mixed", "unverified", "invalid_older"])
def test_macro_preserves_an_observed_dxy_level_when_daily_return_unverified(monkeypatch, defect):
    from openinvest.capabilities.tools import _impl_get_macro_snapshot
    from openinvest.utils.exchange_fee import get_macro_data

    _fixed_macro_clock(monkeypatch)
    def frame(symbol):
        prices = {"single": [100.0], "invalid_older": [0.0, 100.0]}.get(defect, [99.0, 100.0])
        df = _dated_daily(symbol, prices, now=_MONDAY, days_ago=3)
        if defect == "mixed":
            df.attrs["source_observation"]["history_basis_qualified"] = False
        if defect == "unverified":
            df.attrs["source_observation"].pop("history_basis_qualified")
        return df
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.25]), "^VIX": _df([15.0, 18.0]),
        "DX-Y.NYB": frame("DX-Y.NYB"), "TIP": frame("TIP"),
    })
    out = get_macro_data()
    assert "DX-Y.NYB): 100.00 (MoM: unknown" in out
    assert "TIPS bond ETF price (TIP, MoM): unknown" in out
    snapshot = _impl_get_macro_snapshot()
    assert snapshot["dxy"] == 100.0 and snapshot["observations"]["dxy"]["available"]
    assert snapshot["tip_1mo_pct"] is None and not snapshot["observations"]["tip_1mo_pct"]["available"]


def test_macro_data_includes_dxy_and_raw_tip_etf_change(monkeypatch):
    """DXY + TIP 行出现在 macro reference 文本里"""
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.5]),
        "^VIX": _df([15.0, 18.0]),
        "DX-Y.NYB": _dated_daily("DX-Y.NYB", [99.0, 100.0]),
        "TIP": _dated_daily("TIP", [110.0, 108.9]),
    })
    from openinvest.utils.exchange_fee import get_macro_data

    out = get_macro_data()
    assert "US Dollar Index (DXY" in out
    assert "100.00" in out
    assert "TIPS bond ETF price (TIP" in out
    assert "does not establish" in out and "rising (gold headwind)" not in out


def test_macro_data_tip_up_does_not_assert_a_real_yield_or_gold_direction(monkeypatch):
    """ETF price returns cannot establish a real-yield or gold direction."""
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.5]),
        "^VIX": _df([15.0, 18.0]),
        "DX-Y.NYB": _dated_daily("DX-Y.NYB", [100.0, 99.0]),
        "TIP": _dated_daily("TIP", [108.0, 110.0]),
    })
    from openinvest.utils.exchange_fee import get_macro_data

    out = get_macro_data()
    assert "TIPS bond ETF price (TIP" in out and "+1.85%" in out
    assert "falling (gold tailwind)" not in out


def test_macro_data_graceful_when_dxy_missing(monkeypatch):
    """DXY/TIP 拉不到（空 df）→ 不出对应行，但 VIX/TNX 仍正常（不抛）"""
    _fake_get_history(monkeypatch, {
        "^TNX": _df([4.0, 4.5]),
        "^VIX": _df([15.0, 18.0]),
        # DX-Y.NYB / TIP 缺失 → 返回空 df
    })
    from openinvest.utils.exchange_fee import get_macro_data

    out = get_macro_data()
    assert "10Y Treasury Yield" in out      # 核心仍在
    assert "US Dollar Index" not in out     # 缺数据时不硬凑
    assert "Real-rate proxy" not in out
    assert "Error fetching" not in out      # 不能抛/降级成 error


def test_macro_tool_keeps_etf_measurement_and_original_time(monkeypatch):
    _fake_get_history(monkeypatch, {"^VIX": _df([15, 18]), "TIP": _dated_daily("TIP", [100, 102])})
    from openinvest.capabilities.tools import TOOL_DEFINITIONS, _impl_get_macro_snapshot
    snapshot = _impl_get_macro_snapshot()
    assert snapshot['vix'] == 18 and snapshot['tip_1mo_pct'] == 2
    assert snapshot['real_yield_level'] is None and snapshot['real_yield_direction'] is None
    assert snapshot['as_of_kind'] == 'snapshot_collected_at_not_market_observation'
    source = snapshot['observations']['vix']
    assert source['last_bar'] and source['source_observation']['quote_asof'] is None
    assert source['source_observation']['quote_fresh'] is False
    description = next(x['function']['description'] for x in TOOL_DEFINITIONS
                       if x['function']['name'] == 'get_macro_snapshot')
    assert 'TIP 涨=' not in description and '不能确定' in description


def test_macro_tool_does_not_freshen_stale_failed_or_mixed_data(monkeypatch):
    stale = _df([10, 20]); stale.index = stale.index - pd.Timedelta(days=30)
    failed = _df([4, 5]); failed.attrs['yf_fetch_failed'] = True
    mixed = _df([100, 200]); mixed.attrs['source_observation'] = {'history_basis_qualified': False}
    _fake_get_history(monkeypatch, {'^VIX': stale, '^TNX': failed, 'TIP': mixed})
    from openinvest.capabilities.tools import _impl_get_macro_snapshot
    snapshot = _impl_get_macro_snapshot()
    assert snapshot['vix'] is None and snapshot['tnx'] is None and snapshot['tip_1mo_pct'] is None
    assert not snapshot['observations']['vix']['available']
    assert not snapshot['observations']['tnx']['available']
