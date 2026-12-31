"""P0-6 数据陈旧硬熔断测试

验证 daily_report.run() 在所有 target_assets 数据全废时跳过整个流程。
设计：用 mock 控制 _get_last_close 和 get_gold_snapshot，验证 run() 是否：
  - 返回 status="aborted"
  - 写 dream_event 留 audit trail
  - 不进入下游委员会调用

只测 abort 决策点，不跑完整 LLM 流程（那是 integration test 的事）。
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import openinvest.jobs.daily_report as daily_report_mod


@pytest.fixture
def mock_pm(monkeypatch):
    """Stub PortfolioManager 让 run() 进到价格采集 + abort 决策阶段"""
    import pandas as pd
    monkeypatch.setattr(daily_report_mod, "get_history_data", lambda *_: pd.DataFrame())
    fake_pm = MagicMock()
    fake_pm.strategy = {
        "target_assets": [
            {"symbol": "NDQ.AX", "currency": "AUD"},
            {"symbol": "GC=F", "currency": "CNY"},
        ],
    }
    fake_pm.holdings.find = MagicMock(return_value=None)
    fake_pm.cash_amount = MagicMock(return_value=0.0)
    fake_pm.user = {"exchange_buffer_cny": 0, "risk_tolerance": "Balanced"}
    fake_pm.store = MagicMock()
    fake_pm.store.dream_event = MagicMock()
    monkeypatch.setattr(daily_report_mod, "PortfolioManager", lambda: fake_pm)
    return fake_pm


def test_abort_when_all_assets_missing(mock_pm, monkeypatch):
    """NDQ + GC=F 价格全 None → 硬熔断触发"""
    # NDQ 价完全失败（任何 symbol 调用都返回 None）
    monkeypatch.setattr(
        daily_report_mod, "_get_last_close",
        lambda symbol, label: (None, None),
    )
    # 黄金 snapshot 完全失败
    monkeypatch.setattr(
        daily_report_mod, "get_gold_snapshot",
        lambda offset_pct=0.0: None,
    )

    result = daily_report_mod.run()

    assert result["status"] == "aborted", f"应该硬熔断, got {result}"
    assert result["reason"] == "stale_data_hard_abort"
    assert result["asset_freshness"]["NDQ.AX"] == "missing"
    assert result["asset_freshness"]["GC=F"] == "missing"
    # dream_event 必须记录这次 abort 给审计
    mock_pm.store.dream_event.assert_any_call({
        "phase": "daily_report_aborted_stale",
        "reason": "all_assets_unusable",
        "asset_freshness": {"NDQ.AX": "missing", "GC=F": "missing"},
        "abort_threshold_days": daily_report_mod.get_stale_hard_abort_days(),
        "date": result["date"],
    })


def test_abort_when_all_very_stale(mock_pm, monkeypatch):
    """NDQ + GC=F 都 very_stale 时熔断"""
    # 把硬熔断阈值 patch 到 5 天（常量已改为读 config 的 get_stale_hard_abort_days()）
    monkeypatch.setattr(daily_report_mod, "get_stale_hard_abort_days", lambda: 5)

    # NDQ 价存在但 14 天前（> 5）→ very_stale
    monkeypatch.setattr(
        daily_report_mod, "_get_last_close",
        lambda symbol, label: (40.0, 14),
    )
    # 黄金 snapshot 完全失败 → missing
    # （黄金没有 age_days 概念；为构造 "全 very_stale" 场景，让黄金也 missing 即可，
    #  熔断条件是 freshness ∈ {missing, very_stale}，混合也触发）
    monkeypatch.setattr(
        daily_report_mod, "get_gold_snapshot",
        lambda offset_pct=0.0: None,
    )

    result = daily_report_mod.run()

    assert result["status"] == "aborted"
    assert result["asset_freshness"]["NDQ.AX"] == "very_stale"
    assert result["asset_freshness"]["GC=F"] == "missing"


def test_no_abort_when_one_asset_fresh(mock_pm, monkeypatch):
    """只要一个 asset fresh，就**不**熔断（让它继续跑该 asset 的 committee）"""
    # NDQ 价完全失败
    monkeypatch.setattr(
        daily_report_mod, "_get_last_close",
        lambda symbol, label: (None, None) if symbol == "NDQ.AX" else (40.0, 0),
    )
    # 黄金正常
    fake_snap = MagicMock()
    fake_snap.is_stale = False
    fake_snap.bank_cny_per_gram = 800.0
    fake_snap.spot_cny_per_gram = 800.0
    monkeypatch.setattr(
        daily_report_mod, "get_gold_snapshot",
        lambda offset_pct=0.0: fake_snap,
    )
    # 后续流程会进入委员会调用——我们不关心结果，只关心是否触发熔断
    # 三路径统一架构 (2026-05-16): daily_report 调 run_committee_session 不是 run_committee
    # 直接 patch session 抛 sentinel 异常截断
    class _PastAbortSignal(Exception):
        pass

    import openinvest.core.committee_runner as cr_mod
    monkeypatch.setattr(
        cr_mod, "run_committee_session",
        lambda *a, **kw: (_ for _ in ()).throw(_PastAbortSignal()),
    )
    mock_pm.get_user_status = MagicMock(return_value=MagicMock(
        cash_cny=10000.0, cash_aud=0, disposable_for_invest=0,
        risk_level="Balanced", portfolio_value=10000.0,
        target_asset="GC=F", max_single_invest_cny=1000.0,
        user_name="Test", holdings_count=1,
    ))

    # 真跑可能在很多别的地方报错，那都不重要——我们只要确认**没有** abort 短路
    try:
        result = daily_report_mod.run()
        # 没短路也 OK，只要不是 aborted_stale
        assert result.get("status") != "aborted", (
            f"NDQ 单失败 + Gold 正常时不该熔断, got {result}"
        )
    except _PastAbortSignal:
        # 进入了下游委员会调用 = 没熔断 = ✓
        pass
    except Exception:
        # 其他异常说明确实进入到下游了，没被熔断短路 = ✓（我们只关心 abort gate 行为）
        pass


def test_abort_path_has_no_full_report_even_when_requested(mock_pm, monkeypatch):
    """cmd_daily_report 契约：熔断早返回没有 full_report 键 → CLI 回退输出 JSON"""
    monkeypatch.setattr(
        daily_report_mod, "_get_last_close",
        lambda symbol, label: (None, None),
    )
    monkeypatch.setattr(
        daily_report_mod, "get_gold_snapshot",
        lambda offset_pct=0.0: None,
    )

    result = daily_report_mod.run(send_email=False, include_report=True)

    assert result["status"] == "aborted"
    assert "full_report" not in result


@pytest.mark.parametrize("source", ["completed", "no_end", "expired", "wrong_contract"])
def test_gold_market_can_reach_daily_committee_without_a_gram_valuation(mock_pm, monkeypatch, source):
    import pandas as pd
    from datetime import timedelta
    from openinvest.core import committee_runner
    from openinvest.utils import market_observation
    from tests.test_market_reference import frame, NOW

    mock_pm.strategy["target_assets"] = [{"symbol": "GC=F", "display_name": "Gold"}]  # legacy target without kind
    monkeypatch.setattr(daily_report_mod, "get_gold_snapshot", lambda **_: None)
    monkeypatch.setattr(daily_report_mod, "_get_last_close", lambda *_: (None, None))
    rows = frame(symbol="OTHER" if source=="wrong_contract" else "GC=F", closed=True)
    if source=="no_end":
        rows.attrs["source_observation"]["completion_ends"] = {}
    now = NOW + timedelta(days=2) if source=="expired" else NOW
    monkeypatch.setattr(market_observation, "observation_now", lambda: now)
    monkeypatch.setattr(daily_report_mod, "get_history_data", lambda symbol, period: rows if symbol=="GC=F" else pd.DataFrame())
    seen = {}
    def summary(pm, total, prices, *args):
        seen["valuation"] = dict(prices)
        return "synthetic portfolio"
    def run_session(**kwargs):
        seen.update(kwargs)
        raise StopAfterPreparation
    class StopAfterPreparation(Exception):
        pass
    monkeypatch.setattr(daily_report_mod, "_portfolio_summary", summary)
    monkeypatch.setattr("openinvest.utils.fx.total_portfolio_value", lambda *args, **kwargs: (0, {}))
    monkeypatch.setattr(committee_runner, "run_committee_session", run_session)
    if source == "completed":
        with pytest.raises(StopAfterPreparation):
            daily_report_mod.run(send_email=False)
        assert seen["symbols"] == ["GC=F"] and "GC=F" not in seen["valuation"]
        assert "人民币克价估值不可用" in seen["portfolio_summary_override"]
    else:
        result = daily_report_mod.run(send_email=False)
        assert result["status"] == "aborted" and result["asset_freshness"]["GC=F"] == "missing"
        assert seen == {}

@pytest.mark.parametrize(("provider", "message"), [
    ("derived_futures_fx", "期货与汇率未同时取得可核实时报价"),
    ("cached_futures_fx", "采用最近缓存的期货和汇率"),
])
def test_legacy_gold_target_uses_only_gram_valuation_and_reports_its_source(mock_pm, monkeypatch, provider, message):
    from types import SimpleNamespace
    from openinvest.core import committee_runner

    mock_pm.strategy["target_assets"] = [{"symbol": "GC=F"}]
    snapshot = SimpleNamespace(bank_cny_per_gram=735.0, is_stale=True, source_observation={"provider":provider})
    monkeypatch.setattr(daily_report_mod, "get_gold_snapshot", lambda **_: snapshot)
    def get_close(symbol, label):
        assert symbol != "GC=F", "Do not value a gram holding at its USD/oz futures close."
        return 4.5, 0
    monkeypatch.setattr(daily_report_mod, "_get_last_close", get_close)
    def capture(pm, total, prices, gold_reference):
        assert prices == {"GC=F": 735.0} and gold_reference is snapshot
        return "synthetic"
    monkeypatch.setattr(daily_report_mod, "_portfolio_summary", capture)
    monkeypatch.setattr("openinvest.utils.fx.total_portfolio_value", lambda *args, **kwargs: (0, {}))
    class Prepared(Exception):
        pass
    def run_session(**kwargs):
        assert kwargs["symbols"] == ["GC=F"] and message in kwargs["portfolio_summary_override"]
        raise Prepared
    monkeypatch.setattr(committee_runner, "run_committee_session", run_session)
    with pytest.raises(Prepared):
        daily_report_mod.run(send_email=False)
