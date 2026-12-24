"""Synthetic, no-plan discovery of the confirmed CNY/g gold exposure."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import MagicMock

import pandas as pd
import pytest

from openinvest.core.config import set_config_override
from openinvest.jobs import price_sentinel
from tests.test_price_sentinel import pipeline


GOLD, FX = "GC=F", "USDCNY=X"
NOW = datetime(2026, 11, 30, 22, 5, tzinfo=timezone.utc)


@pytest.fixture
def fx_market(pipeline, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return pipeline.now

    pipeline.now = NOW
    monkeypatch.setattr(price_sentinel, "datetime", Clock)
    set_config_override({"event": {"risk_alerts_enabled": True}})
    pipeline.store.write("user", "user", {}, "Synthetic owner")
    pipeline.store.write("strategy", "strategy", {"target_assets": [{"symbol": GOLD}]}, "Synthetic")
    pipeline.store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 5000},
        "holdings": [{"symbol": GOLD, "yfinance_proxy": GOLD, "proxy_kind": "gold_cny_per_gram",
                      "units": 20, "avg_cost": 32, "kind": "metal", "cost_currency": "CNY", "unit_label": "克"}]}, "")
    index = pd.bdate_range(end=NOW.date().isoformat(), periods=101)
    base = [100.0 if i % 6 < 3 else 100.35 for i in range(94)] + [100.0] * 6
    frames = {GOLD: pd.DataFrame({"Close": [*base, 99.80]}, index=index),
              FX: pd.DataFrame({"Close": [7.10] * 100 + [7.19]}, index=index)}
    day = NOW.date().isoformat()
    for symbol, frame in frames.items():
        frame.attrs["source_observation"] = {
            "contract": "openinvest.market_observation.v1", "interval": "1d", "provider": "yfinance",
            "symbol": symbol, "provider_symbol": symbol, "currency": "USD" if symbol == GOLD else "CNY",
            "instrument_type": "FUTURE" if symbol == GOLD else "CURRENCY", "price_basis": "adjusted_close",
            "fetch_status": "ok", "received_at": NOW.isoformat(), "session_date": day, "bar_asof": str(frame.index[-1]),
            "completed_session_dates": [value.date().isoformat() for value in index],
            "completion_ends": {day: (NOW-timedelta(minutes=5)).isoformat()}, "history_basis_qualified": True,
            "daily_alert_eligible": True, "latest_bar_completed": True, "latest_price_observed": True,
            "exchange_timezone": "UTC", "quote_fresh": False,
        }
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", lambda symbol, period: frames[symbol])
    monkeypatch.setattr("openinvest.utils.quotes.get_gold_snapshot", MagicMock(return_value=None))
    monkeypatch.setattr(price_sentinel, "_fetch_frames", lambda symbol: {
        "intraday": {"status": "unavailable", "last_bar_utc": None}, "daily_frame": frames[symbol],
    })
    pipeline.store.state_set("price_sentinel_daily_baseline", {f"{GOLD}:futures_fx_reference": {
        "initialized_at": (NOW - timedelta(days=1)).isoformat(), "last_completed_session": None}})
    return pipeline, frames


def test_rmb_opportunity_reaches_analysis_without_a_user_or_generated_line(fx_market):
    from openinvest.services.analysis_targets import qualified_holdings
    from openinvest.services.gold_reference_returns import reference_holding

    pipeline, _ = fx_market
    assert reference_holding(pipeline.store), qualified_holdings(pipeline.store)
    result = price_sentinel.run(dry_run=False)
    assert result["notifications_queued"] == 1, json.dumps(result, default=str)
    with pipeline.box().connection() as db:
        row, = db.execute("SELECT payload FROM notifications").fetchall()
        event, = json.loads(row["payload"])["events"]
    assert event["stance"] == "opportunity" and "CNY/g" in event["one_line_claim"]
    pipeline.deliver()
    assert [kind for kind, _ in pipeline.calls] == ["analysis"]
    assert pipeline.trigger.call_args.kwargs["symbols"] == [GOLD]


@pytest.mark.parametrize("defect", ["wrong_fx_currency", "wrong_instrument", "incomplete", "different_close_date", "missing_session", "missing_both", "uncertified_close"])
def test_unpaired_data_does_not_create_a_reference_opportunity(fx_market, defect):
    pipeline, frames = fx_market
    metadata = frames[FX].attrs["source_observation"]
    if defect == "wrong_fx_currency":
        metadata["currency"] = "USD"
    elif defect == "wrong_instrument":
        metadata["instrument_type"] = "EQUITY"
    elif defect == "incomplete":
        metadata["latest_bar_completed"] = False
    elif defect == "different_close_date":
        metadata["session_date"] = frames[FX].index[-2].date().isoformat()
    elif defect == "missing_session":
        frames[FX].drop(frames[FX].index[-2], inplace=True)
    elif defect == "missing_both":
        for frame in frames.values():
            frame.drop(frame.index[-2], inplace=True)
    else:
        metadata["completion_ends"] = {}
    result = price_sentinel.run(dry_run=False)
    assert result["notifications_queued"] == 0 and result["detected"] == 0
    assert result["coverage"][GOLD]["futures_fx_reference"]["intraday_10_minute"] == "unknown"
    pipeline.deliver()
    pipeline.trigger.assert_not_called()


def test_prior_qualified_segments_support_only_the_current_contiguous_horizon(fx_market):
    pipeline, frames = fx_market
    # The three most recent paired closes are enough for today's one-session
    # comparison. Five sessions would cross the missing FX observation.
    frames[FX].drop(frames[FX].index[-5], inplace=True)
    result = price_sentinel.run(dry_run=False)
    assert result["notifications_queued"] == 1, json.dumps(result, default=str)
    with pipeline.box().connection() as db:
        event, = json.loads(db.execute("SELECT payload FROM notifications").fetchone()["payload"])["events"]
    assert "1交易日累计" in event["one_line_claim"] and "5交易日累计" not in event["one_line_claim"]
    pipeline.deliver()
    assert pipeline.trigger.call_count == 1


def test_dry_run_can_report_the_opportunity_without_queueing(fx_market):
    pipeline, _ = fx_market
    result = price_sentinel.run(dry_run=True)
    assert result["detected"] == 1 and result["notifications_queued"] == 0
    with pipeline.box().connection() as db:
        assert db.execute("SELECT COUNT(*) FROM followups").fetchone()[0] == 0


def test_reference_lower_tail_respects_the_existing_budget(fx_market):
    pipeline, frames = fx_market
    frames[FX].iloc[-1, frames[FX].columns.get_loc("Close")] = 7.01
    set_config_override({"event": {"committee_daily_cap": 0}})
    assert price_sentinel.run(dry_run=False)["notifications_queued"] == 1
    pipeline.deliver()
    pipeline.trigger.assert_not_called()
    assert pipeline.calls == []
    with pipeline.box().connection() as db:
        followup = db.execute("SELECT status,defer_reason FROM followups").fetchone()
        assert followup["status"] == "pending" and followup["defer_reason"] == "cost_budget_disabled"
        event, = json.loads(db.execute("SELECT payload FROM notifications").fetchone()["payload"])["events"]
    assert event["stance"] == "risk" and "CNY/g" in event["one_line_claim"]


@pytest.mark.parametrize("change", ["leg_revoked", "expired", "holding_removed", "sentinel_disabled"])
def test_pending_reference_signal_rechecks_legs_time_and_holding(fx_market, change):
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.services.gold_reference_returns import source_ids

    pipeline, _ = fx_market
    assert price_sentinel.run(dry_run=False)["notifications_queued"] == 1
    if change == "leg_revoked":
        with pipeline.box().connection() as db:
            event = json.loads(db.execute("SELECT payload FROM notifications").fetchone()["payload"])["events"][0]
        leg = sorted(source_ids(event["_market_witness"]))[0]
        Eligibility(pipeline.store.data_root).revoke(leg, "Synthetic source withdrawal")
    elif change == "expired":
        pipeline.now += timedelta(days=1)
    elif change == "holding_removed":
        pipeline.store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 5000}, "holdings": []}, "")
    else:
        set_config_override({"event": {"sentinel_enabled": False}})
    pipeline.deliver()
    pipeline.trigger.assert_not_called()
    assert pipeline.calls == []


@pytest.mark.parametrize("skew_minutes", [0, 4, 8])
def test_only_time_aligned_live_reference_can_use_the_completed_baseline(fx_market, monkeypatch, skew_minutes):
    from openinvest.calc.gold import GOLD_OZ_PER_GRAM
    from openinvest.utils.quotes import QuoteSnapshot

    pipeline, frames = fx_market
    day = NOW.date().isoformat()
    frames[GOLD].attrs["source_observation"]["exchange_timezone"] = "America/Chicago"
    for frame in frames.values():
        source = frame.attrs["source_observation"]
        source["completed_session_dates"].remove(day)
        source["daily_alert_eligible"] = False
    clocks = {GOLD: NOW - timedelta(minutes=2), FX: NOW - timedelta(minutes=2 + skew_minutes)}
    prices = {GOLD: 99.80, FX: 7.19}
    legs = {symbol: {"contract": "openinvest.market_observation.v1", "provider": "yfinance", "fetch_status": "ok",
                    "symbol": symbol, "provider_symbol": symbol, "currency": currency, "quote_unit": unit,
                    "price_basis": basis, "market_state": "open", "latest_price_observed": True, "quote_fresh": True,
                    "session_date": day, "received_at": NOW.isoformat(), "quote_asof": clocks[symbol].isoformat(),
                    "price": prices[symbol], "provider_quote_price": prices[symbol]}
            for symbol, currency, unit, basis in ((GOLD, "USD", "USD/oz", "adjusted_close"), (FX, "CNY", "CNY/USD", "fx_rate"))}
    snap = QuoteSnapshot(symbol=GOLD, price=prices[GOLD] * prices[FX] / GOLD_OZ_PER_GRAM, currency="CNY", unit="克",
                         last_updated=day, is_stale=False, is_reference=True, price_basis="futures_fx_reference",
                         observed_at=min(clocks.values()).isoformat(), source_observation={"provider": "derived_futures_fx",
                             "fetch_status": "ok", "freshness": "fresh_reference", "bank_quote_observed": False,
                             "received_at": NOW.isoformat(), "legs": legs})
    monkeypatch.setattr("openinvest.utils.quotes.get_quote", lambda holding: snap)
    result = price_sentinel.run(dry_run=False)
    assert result["notifications_queued"] == (0 if skew_minutes > 5 else 1)
    assert result["coverage"][GOLD]["futures_fx_reference"]["intraday_10_minute"] == "unknown"
    pipeline.deliver()
    assert pipeline.trigger.call_count == (0 if skew_minutes > 5 else 1)


def test_baseline_never_bridge_large_movement_between_prior_segments():
    from openinvest.calc.risk_observations import return_risk_observations

    earlier = [[10] * 40, [100] * 30]
    tail = [200] * 6
    result = return_risk_observations(tail, 202, prior_segments=earlier)
    one, five = result["observations"]
    assert one["sample_count"] == (40 - 1) + (30 - 1) + (6 - 1)
    assert five["sample_count"] == (40 - 5) + (30 - 5) + (6 - 5)
    assert one["upside"]["threshold_pct"] == five["upside"]["threshold_pct"] == 0
    assert one["return_pct"] == pytest.approx(1.0) and five["return_pct"] == pytest.approx(1.0)


def test_same_session_usd_upper_tail_does_not_duplicate_reference_dispatch(fx_market, monkeypatch):
    from openinvest.calc.risk_observations import return_risk_observations

    pipeline, frames = fx_market
    frame = frames[GOLD]
    frame.iloc[-1, frame.columns.get_loc("Close")] = 101.20
    source = frame.attrs["source_observation"]
    stamp = source["completion_ends"][source["session_date"]]
    daily = {"status": "observed", "session_date": source["session_date"], "completed_at": stamp, "source_observation": source,
             "price": 101.20, "risk_observations": return_risk_observations(frame["Close"].iloc[:-1], 101.20)}
    monkeypatch.setattr(price_sentinel, "_fetch_frames", lambda symbol: {"daily": daily, "daily_frame": frame,
                          "intraday": {"status": "unavailable", "last_bar_utc": None}})
    prior = pipeline.store.state_get("price_sentinel_daily_baseline")
    pipeline.store.state_set("price_sentinel_daily_baseline", {**prior, GOLD: prior[f"{GOLD}:futures_fx_reference"]})
    result = price_sentinel.run(dry_run=False)
    assert result["detected"] == 2 and result["notifications_queued"] == 1
    with pipeline.box().connection() as db:
        event, = json.loads(db.execute("SELECT payload FROM notifications").fetchone()["payload"])["events"]
    assert "USD/oz" in event["one_line_claim"]
    pipeline.deliver()
    assert pipeline.trigger.call_count == 1

def test_committee_compares_the_two_legs_and_cny_return_on_the_same_dates(fx_market, monkeypatch):
    from openinvest.core.runner.loaders import add_gold_reference_history

    pipeline, frames = fx_market
    monkeypatch.setattr("openinvest.utils.market_observation.observation_now", lambda: NOW)
    fetch = MagicMock(return_value=frames[FX])
    report = add_gold_reference_history("USD history", GOLD, frames[GOLD], pipeline.store, fetch=fetch)
    fetch.assert_called_once_with(FX, "1mo")
    assert "1-session" in report and "5-session" in report
    assert "GC=F -0.2000%" in report and "USDCNY=X +1.2676%" in report and "CNY/g +1.0651%" in report
    assert "2026-11-30" in report and "CNY/USD" in report
    frames[FX].drop(frames[FX].index[-4], inplace=True)
    broken = add_gold_reference_history("USD history", GOLD, frames[GOLD], pipeline.store, fetch=fetch)
    assert "1-session" in broken and "5-session: unknown" in broken

    frames[FX].attrs["source_observation"]["completion_ends"] = {}
    unverified = add_gold_reference_history("USD history", GOLD, frames[GOLD], pipeline.store, fetch=fetch)
    assert "unknown" in unverified and "1.0651%" not in unverified
    fetch.reset_mock()
    assert add_gold_reference_history("equity", "AAPL", frames[GOLD], pipeline.store, fetch=fetch) == "equity"
    fetch.assert_not_called()


@pytest.mark.parametrize("defect", ["wrong_instrument", "wrong_currency", "future_receipt", "duplicate", "wrong_session", "wrong_index_end"])
def test_committee_does_not_report_incompatible_fx_paths(fx_market, monkeypatch, defect):
    from openinvest.core.runner.loaders import add_gold_reference_history

    pipeline, frames = fx_market
    monkeypatch.setattr("openinvest.utils.market_observation.observation_now", lambda: NOW)
    frame = frames[FX]
    meta = frame.attrs["source_observation"]
    if defect == "wrong_instrument":
        meta["instrument_type"] = "EQUITY"
    elif defect == "wrong_currency":
        meta["currency"] = "JPY"
    elif defect == "future_receipt":
        meta["received_at"] = (NOW + timedelta(minutes=1)).isoformat()
    elif defect == "duplicate":
        frame = pd.concat([frame.iloc[:1], frame])
    elif defect == "wrong_session":
        meta["session_date"] = "2026-11-29"
    else:
        meta["bar_asof"] = "2026-11-29"
    report = add_gold_reference_history("USD history", GOLD, frames[GOLD], pipeline.store, fetch=lambda *_: frame)
    assert "unknown" in report and "CNY/g +" not in report

def test_paired_history_reaches_both_committee_inputs_and_the_sealed_evidence(fx_market, monkeypatch):
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.core.runner import coordinator, session
    from openinvest.utils import exchange_fee, gold_price
    from tests.test_committee_contract import _mock_for_symbol_path
    from tests.test_prepare_committee import _mock_world

    pipeline, frames = fx_market
    portfolio = PortfolioManager(store=pipeline.store)
    _mock_world.__wrapped__(monkeypatch)
    captures = _mock_for_symbol_path(monkeypatch)
    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", lambda *args, **kwargs: portfolio)
    monkeypatch.setattr(session, "PortfolioManager", lambda: portfolio)
    monkeypatch.setattr("openinvest.utils.market_observation.observation_now", lambda: NOW)
    monkeypatch.setattr(gold_price, "get_gold_snapshot", lambda **kwargs: None)
    monkeypatch.setattr(session, "get_history_data", lambda symbol, *args: frames[symbol])
    monkeypatch.setattr(exchange_fee, "get_history_data", lambda symbol, *args: frames[symbol])
    session.run_committee_for_symbol(GOLD, max_debate_rounds=1, shared_macro_view="synthetic", event_brief="",
                                    portfolio_summary_override="synthetic")
    prepared = coordinator.prepare_committee_brief(GOLD)
    sealed = json.loads((pipeline.store.root / ".evidence/contexts" / (prepared["context_id"] + ".json")).read_text())
    for text in (captures[0]["market_data"], prepared["prompts"]["cio"], sealed["payload"]["inputs"]["market_data"]):
        assert "CNY/g +1.0651%" in text
    assert captures[0]["position_facts"]["quote"]["price"] is None
