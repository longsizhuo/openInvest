"""Direct and Coordinator distinguish proxy valuation from executable gold quotes."""
from dataclasses import replace
from datetime import timedelta

import pandas as pd
import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.utils import gold_price, market_observation, quotes
from tests.test_committee_contract import _mock_for_symbol_path
from tests.test_market_reference import NOW, frame
from tests.test_prepare_committee import _mock_world


SYMBOL = "GC=F"
CHANNEL = "浙商积存金"


@pytest.fixture
def proxy_source(monkeypatch):
    store = MemoryStore()
    store.write("user", "user", {"risk_tolerance": "Balanced", "base_currency": "CNY", "updated": NOW.isoformat(),
        "future_cash_need": {"status": "explicitly_absent", "scope": "December 2026 withdrawals"}}, "Synthetic")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "display_name": "Synthetic gold"}]}, "Synthetic")
    store.write("portfolio", "portfolio", {
        "schema_version": 2,
        "updated": NOW.isoformat(),
        "cash": {"CNY": 10000.0},
        "ledger_domain": "client_reported",
        "holdings": [{
            "symbol": SYMBOL, "display_name": "Synthetic holding", "kind": "metal",
            "units": 20.0, "avg_cost": 700.0, "unit_label": "克", "cost_currency": "CNY",
            "proxy_kind": "gold_cny_per_gram", "yfinance_proxy": SYMBOL, "channel": CHANNEL,
        }],
    }, "Synthetic")
    pm = PortfolioManager(store)
    now = NOW
    monkeypatch.setattr(market_observation, "observation_now", lambda: now)
    monkeypatch.setattr(quotes, "observation_now", lambda: now)
    dated = (now - timedelta(seconds=1)).isoformat()
    snapshot = gold_price.GoldPriceSnapshot(
        gold_usd_per_oz=4000.0, usdcny_rate=710.0 * 31.1035 / 4000.0,
        spot_cny_per_gram=710.0, bank_cny_per_gram=725.0, offset_pct=15.0 / 710.0,
        gold_asof=dated, fx_asof=(now - timedelta(seconds=2)).isoformat(),
        source_observation={
            "fetch_status": "ok", "freshness": "fresh_reference", "quote_asof": dated,
            "quote_fresh": True, "legs": {"GC=F": {"currency": "USD"}, "USDCNY=X": {"currency": "CNY"}},
        },
    )
    monkeypatch.setattr(gold_price, "get_gold_snapshot", lambda **_: snapshot)
    monkeypatch.setattr(quotes, "get_gold_snapshot", lambda **_: snapshot)
    source = frame(price=4000.0)
    rows = pd.DataFrame({"Close": [3801.0 + index for index in range(200)]},
                        index=pd.date_range(end=pd.Timestamp(now.date()), periods=200))
    rows.attrs.update(source.attrs)
    return pm, rows, snapshot


def _assert_position_and_market(result, pricing):
    assert result["market_reference"]["status"] == "qualified"
    assert (result["market_reference"]["price"], result["market_reference"]["currency"],
            result["market_reference"]["unit"]) == (4000.0, "USD", "oz")
    position = result["position_facts"]
    assert position["future_cash_need"]["status"] == "explicitly_absent"
    assert position["loss_budget"]["status"] == position["valuation"]["status"] == "unknown"
    assert position["cash"]["CNY"]["status"] == "qualified"
    assert (position["quantity"]["value"], position["quantity"]["unit"]) == (20.0, "g")
    assert (position["cost"]["value"], position["cost"]["currency"], position["cost"]["unit"]) == (700.0, "CNY", "g")
    assert position["quote"]["price"] is None and position["quote"]["status"] == "unknown"
    assert "bank_entry_cost" not in position
    summary = result["portfolio_summary"]
    line = next(line for line in summary.splitlines() if CHANNEL in line)
    assert "20.0000 克" in line and "均价 700.00 CNY/克" in line
    assert "银行买卖报价及实际成交盈亏未知" in line
    assert not any(label in line for label in ("现价 ¥", "浮盈", "725.00", "4000.00", "-100.00%"))
    if pricing == "missing":
        assert "黄金估值参考暂不可用" in line and "710.00" not in line and "¥0.00" not in line
    else:
        assert "期货×汇率换算参考" in line and "¥710.00 CNY/g" in line
        assert "按参考价估算的盈亏 +1.43%" in line
        assert "GC=F " + (NOW - timedelta(seconds=1)).isoformat() in line
        assert "USD/CNY " + (NOW - timedelta(seconds=2)).isoformat() in line
        assert ("时效未核" in line) is (pricing == "stale")


@pytest.mark.parametrize("pricing", ["fresh_reference", "stale", "missing"])
def test_normal_entry_uses_reference_only_for_portfolio_valuation(monkeypatch, proxy_source, pricing):
    from openinvest.core.committee.debate import CommitteeReport
    from openinvest.core.runner import coordinator, session
    from openinvest.jobs import daily_report_builder
    from openinvest.utils import exchange_fee, fx

    _, rows, snapshot = proxy_source
    if pricing == "stale":
        snapshot = replace(snapshot, is_stale=True)
    elif pricing == "missing":
        snapshot = None
    real_summary = daily_report_builder.portfolio_summary_text
    real_value = fx.total_portfolio_value_cny
    _mock_world.__wrapped__(monkeypatch)
    captures = _mock_for_symbol_path(monkeypatch)
    monkeypatch.setattr(daily_report_builder, "portfolio_summary_text", real_summary)
    monkeypatch.setattr(fx, "total_portfolio_value_cny", real_value)
    # Restore the real ledger reader after the general prompt-capture fixtures.
    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", PortfolioManager)
    monkeypatch.setattr(session, "PortfolioManager", PortfolioManager)
    monkeypatch.setattr(gold_price, "get_gold_snapshot", lambda **_: snapshot)
    monkeypatch.setattr(exchange_fee, "get_history_data", lambda *_a, **_kw: rows)
    monkeypatch.setattr(session, "get_history_data", lambda *_a, **_kw: rows)
    monkeypatch.setattr(session, "record_intervention", lambda *_a, **_kw: None)
    monkeypatch.setenv("INVEST_EVENT_RAG_ENABLED", "false")
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    direct = session.run_committee_for_symbol(SYMBOL, max_debate_rounds=1, shared_macro_view="synthetic")
    assert "error" not in direct and len(captures) == 1
    _assert_position_and_market(captures[0], pricing)

    coord = coordinator.prepare_committee_brief(SYMBOL)
    _assert_position_and_market(coord, pricing)
    assert coord["position_facts"] == captures[0]["position_facts"]
    direct_brief = CommitteeReport(asset={"symbol": SYMBOL}, position_facts=captures[0]["position_facts"],
                                   market_reference=captures[0]["market_reference"]).to_cio_brief()
    for prompt in (direct_brief, coord["prompts"]["cio"]):
        assert coord["position_facts"]["future_cash_need"]["source_ref"] in prompt
        assert prompt.count("=== GOLD HOLDER SCENARIO UNITS ===") == 1
        assert 'currency="CNY" and unit="g"' in prompt
        assert "COMEX USD/oz levels are market evidence only" in prompt
        assert 'SCENARIO_ANALYSIS_JSON: []' in prompt
        assert "omitting a financial scenario does not require HOLD" in prompt
    assert "=== GOLD HOLDER SCENARIO UNITS ===" not in coord["prompts"]["risk_round1"]
    if snapshot is not None:
        assert "非银行牌价或成交报价" in coord["gold_snapshot"]



def test_offset_and_legacy_proxy_valuations_remain_estimates(proxy_source):
    from openinvest.utils.portfolio_summary import portfolio_summary_text

    pm, _, snapshot = proxy_source
    args = (pm, 24500.0, {SYMBOL: snapshot.bank_cny_per_gram})
    legacy = portfolio_summary_text(*args)
    assert "黄金估值参考（换算来源及时点未核） ¥725.00 CNY/g" in legacy
    dated = portfolio_summary_text(*args, gold_reference=snapshot, gold_reference_with_offset=True)
    assert "期货×汇率换算参考含配置点差估算" in dated and "¥725.00 CNY/g" in dated
    assert "银行买卖报价及实际成交盈亏未知" in dated


@pytest.mark.parametrize(("symbol", "quantity", "native_currency"), [
    ("GC=F", {"value": 20.0, "unit": "oz", "status": "qualified"}, "USD"),
    ("GC=F", {"value": 20.0, "unit": "g", "status": "unknown"}, "USD"),
    ("GC=F", {"value": 0.0, "unit": "g", "status": "qualified"}, "USD"),
    ("GC=F", {"value": 20.0, "unit": "g", "status": "qualified"}, "CNY"),
    ("BOT-CNY-GOLD", {"value": 20.0, "unit": "g", "status": "qualified"}, "USD"),
])
def test_holder_scenario_guidance_requires_qualified_gram_holding_and_futures_units(symbol, quantity, native_currency):
    from openinvest.core.committee.debate import CommitteeReport

    market = {"currency": native_currency, "unit": "oz", "status": "qualified",
              "scope": "market_snapshot_not_position_quote", "price_basis": "raw_close"}
    quantity = {**quantity, "source_ref": "synthetic:ledger:position:quantity"}
    brief = CommitteeReport(asset={"symbol": symbol}, position_facts={"symbol": symbol, "quantity": quantity},
                            market_reference=market).to_cio_brief()
    assert "=== GOLD HOLDER SCENARIO UNITS ===" not in brief


def test_position_scenario_units_and_empty_scenarios_preserve_existing_validation(proxy_source):
    from openinvest.core.committee.scenarios import apply_scenario_validation, validate_scenarios
    from openinvest.services.ledger_evidence import account_source_status
    from openinvest.services.position_facts import build_position_facts

    pm, rows, _ = proxy_source
    position = build_position_facts(SYMBOL, holding=pm.holdings.find(SYMBOL),
                                    ledger_evidence=account_source_status(pm), frame=rows, current_price=4000.0)
    scenario = {"scenario_id": "hypothetical_at_book_cost", "position_ref": position["position_ref"],
                "target_price": 700.0, "currency": "CNY", "unit": "g", "assumption": "no_trade",
                "reason": "Suppose this holding were marked at its recorded book cost for illustration."}
    known = validate_scenarios(position, [scenario])
    assert known["status"] == "evaluated"
    assert known["results"][0]["metrics"]["current_market_value"]["value"] is None
    assert known["results"][0]["execution_authorized"] is False
    wrong = validate_scenarios(position, [{**scenario, "target_price": 4000.0, "currency": "USD", "unit": "oz"}])
    assert wrong["status"] == "invalid"
    assert "scenario_unit_mismatch" in {error["code"] for error in wrong["errors"]}
    verdict = {"verdict": "TRIM", "decision_status": "READY", "alloc_cny": 0}
    empty = validate_scenarios(position, [])
    apply_scenario_validation(verdict, empty)
    assert empty["status"] == "not_requested"
    assert verdict["verdict"] == "TRIM" and verdict["decision_status"] == "READY" and verdict["alloc_cny"] == 0
