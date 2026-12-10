"""Completed closes and isolated cache projections through the ordinary account entry points."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os

import numpy as np
import pandas as pd
import pytest
from yfinance.exceptions import YFTickerMissingError

from openinvest.core import decision_evidence
from openinvest.services import chronos_cache, market_cache
from tests.integrity_helpers import bind_cached_transcript
from tests.test_committee_research_bundle import account
from tests.test_prepare_committee import _call_mcp, _mock_world
from tests.test_run_committee_cached import PERSIST_MD


def _bars(end="2026-12-07", periods=480):
    dates = pd.bdate_range(end=end, periods=periods, tz="America/New_York")
    price = 100 + np.arange(periods) * 0.1 + np.sin(np.arange(periods))
    return pd.DataFrame({"Close": price, "Adj Close": price}, index=dates)


@pytest.fixture
def daily_market(monkeypatch):
    now = [datetime(2026, 12, 7, 22, tzinfo=UTC)]
    tape = [_bars()]
    calls = []

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **options):
            assert options["interval"] == "1d" and options["keepna"] and not options["auto_adjust"]
            calls.append(self.symbol)
            if isinstance(tape[0], YFTickerMissingError):
                raise tape[0]
            return tape[0]

        @property
        def history_metadata(self):
            day = tape[0].index[-1]
            return {"symbol": self.symbol, "currency": "USD", "exchangeTimezoneName": "America/New_York",
                    "instrumentType": "EQUITY",
                    "currentTradingPeriod": {"regular": {
                        "start": (day + timedelta(hours=9, minutes=30)).to_pydatetime().timestamp(),
                        "end": (day + timedelta(hours=16)).to_pydatetime().timestamp(),
                    }}}

    monkeypatch.setattr("yfinance.Ticker", Ticker)
    monkeypatch.setattr(market_cache, "utc_now", lambda: now[0])
    monkeypatch.setattr(chronos_cache, "utc_now", lambda: now[0])
    return now, tape, calls


@pytest.fixture
def fake_model(monkeypatch):
    calls = []

    class Model:
        def chronos_quantiles_batch(self, inputs):
            calls.append(inputs)
            return [
                {horizon: {"p10": -.05, "p50": .01, "p90": .07, "p_below": .4,
                           "n": len(close), "session_step": {"5d": 3, "20d": 14, "60d": 42}[horizon]}
                 for horizon in horizons}
                for close, dates, horizons in inputs
            ]

    monkeypatch.setattr(chronos_cache, "_new_model", Model)
    return calls


def test_cache_shared_by_listing_closed_day_and_revision(monkeypatch, tmp_path, daily_market, fake_model):
    now, tape, fetches = daily_market
    warm = chronos_cache.warm_chronos_cache
    lookup = chronos_cache.lookup_chronos_risk
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path / "tenant-a")
    assert warm(["00005.hk"])["00005.hk"] == {"status": "warmed", "last_closed_bar_date": "2026-12-07"}
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path / "tenant-b")
    first = lookup("0005.HK")
    assert first.status == "hit" and fetches == ["0005.HK"] and len(fake_model) == 1
    risk = first.research_view("0005.HK")["descriptive_risk"]
    assert risk["generated_at_utc"] == now[0].isoformat() and len(risk["source_fingerprint"]) == 64
    assert risk["model_revision"] == chronos_cache.CHRONOS_REVISION
    assert set(risk["windows"]) == {"5d", "20d", "60d"}
    for window in risk["windows"].values():
        assert window["p10"] == -.05 and window["p90"] == .07
        assert window["oos_n"] > 0 and 0 <= window["coverage"] <= 1 and 0 <= window["brier"] <= 1
    assert warm(["0005.HK"])["0005.HK"]["status"] == "hit" and len(fake_model) == 1

    first_generated_at = now[0]
    now[0] += timedelta(hours=15)
    tape[0] = _bars("2026-12-08")
    tape[0].iloc[-1] = np.nan
    assert warm(["0005.HK"])["0005.HK"]["last_closed_bar_date"] == "2026-12-07"
    assert len(fake_model) == 1
    tape[0] = _bars("2026-12-08")
    now[0] += timedelta(hours=9)
    assert warm(["0005.HK"])["0005.HK"] == {"status": "warmed", "last_closed_bar_date": "2026-12-08"}
    assert lookup("0005.HK").record["descriptive_risk"]["source_fingerprint"] != risk["source_fingerprint"]
    assert lookup("0005.HK", as_of=first_generated_at).record == first.record
    monkeypatch.setattr(chronos_cache, "CHRONOS_REVISION", "other")
    assert lookup("0005.HK").status == "miss" and len(fake_model) == 2


@pytest.mark.parametrize("problem,reason", [
    ("empty", "no_daily_history"), ("missing_ticker", "no_daily_history"),
    ("new_listing", "insufficient_history"), ("bad_close", "invalid_bars"),
    ("duplicate_date", "invalid_bars"),
])
def test_unusable_daily_history_is_cached_for_24_hours(daily_market, fake_model, problem, reason):
    now, tape, fetches = daily_market
    if problem == "empty":
        tape[0] = pd.DataFrame()
    elif problem == "missing_ticker":
        tape[0] = YFTickerMissingError("COLD", "no price data")
    elif problem == "new_listing":
        tape[0] = _bars(periods=chronos_cache.TRAINING_LABELS - 1)
    elif problem == "bad_close":
        tape[0].iat[20, 1] = 0
    else:
        duplicate = tape[0].iloc[[0]].copy()
        duplicate.index += pd.Timedelta(hours=1)
        tape[0] = pd.concat([tape[0], duplicate])

    warm = chronos_cache.warm_chronos_cache
    assert warm(["COLD"])["COLD"] == {"status": "negative_cached", "reason": reason}
    now[0] += timedelta(hours=23, minutes=59)
    assert chronos_cache.lookup_chronos_risk("COLD").summary() == {"status": "negative_hit", "reason": reason}
    assert warm(["COLD"])["COLD"]["status"] == "negative_hit"
    assert fetches == ["COLD"] and fake_model == []
    now[0] += timedelta(minutes=1)
    tape[0] = _bars()
    assert warm(["COLD"])["COLD"]["status"] == "warmed"
    assert fetches == ["COLD", "COLD"]


def test_default_is_cache_only_and_concurrent_on_demand_fills_once(monkeypatch, daily_market, fake_model):
    _, _, fetches = daily_market

    def lookup(_=None):
        return chronos_cache.lookup_chronos_risk("AAA", allow_on_demand=True).status

    assert lookup() == "miss" and fetches == [] and fake_model == []
    monkeypatch.setenv("OPENINVEST_CHRONOS_ON_DEMAND", "1")
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(lookup, range(4))) == ["hit", "hit", "hit", "warmed"]
    assert fetches == ["AAA"] and len(fake_model) == 1


def test_negative_entry_suppresses_an_older_band(daily_market, fake_model):
    now, tape, fetches = daily_market
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "warmed"
    now[0] += timedelta(days=1)
    tape[0] = pd.DataFrame()
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "negative_cached"
    skipped = chronos_cache.lookup_chronos_risk("AAA")
    assert skipped.status == "negative_hit" and skipped.research_view("AAA") is None
    assert fetches == ["AAA", "AAA"] and len(fake_model) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_historical_lookup_keeps_negative_boundary_after_expiry_and_refill(daily_market, fake_model, legacy, monkeypatch):
    now, tape, _ = daily_market
    cache = market_cache.MarketCache()
    lookup = chronos_cache.lookup_chronos_risk
    warm = chronos_cache.warm_chronos_cache
    before = now[0]
    assert warm(["AAA"])["AAA"]["status"] == "warmed"
    original = lookup("AAA").record
    now[0] += timedelta(days=1)
    if legacy:
        # The previous release wrote a single TTL row per ticker.
        cache.put("chronos_bolt_missing", sha256(b"AAA").hexdigest(), {"reason": "no_daily_history"},
                  revision=chronos_cache.CHRONOS_REVISION, ttl=timedelta(days=1))
    else:
        tape[0] = pd.DataFrame()
        assert warm(["AAA"])["AAA"]["status"] == "negative_cached"
    blocked_at = now[0] + timedelta(hours=6)
    now[0] = blocked_at
    negative = {"status": "negative_hit", "reason": "no_daily_history"}
    assert lookup("AAA", as_of=blocked_at).summary() == negative

    now[0] += timedelta(days=1)
    expired_at = now[0]
    cache.put("equibles_prices", "XSHG:600519", {"fixture": "unrelated"}, ttl=timedelta(days=1))
    assert lookup("AAA", as_of=blocked_at).summary() == negative
    assert lookup("AAA", as_of=expired_at).summary() == {"status": "miss"}
    assert lookup("AAA").record is None

    # Even a revision of the same completed bar needs a new validated vintage.
    now[0] += timedelta(seconds=1)
    tape[0] = _bars()
    tape[0].iat[-1, 1] *= 1.01
    if legacy:
        monkeypatch.setenv("OPENINVEST_CHRONOS_ON_DEMAND", "1")
        result = lookup("AAA", allow_on_demand=True).summary()
    else:
        result = warm(["AAA"])["AAA"]
    assert result == {"status": "warmed", "last_closed_bar_date": "2026-12-07"}
    refreshed = lookup("AAA").record
    assert refreshed["descriptive_risk"]["source_fingerprint"] != original["descriptive_risk"]["source_fingerprint"]
    assert len(fake_model) == 2
    assert lookup("AAA", as_of=before).record == original
    assert lookup("AAA", as_of=blocked_at).summary() == negative
    assert lookup("AAA", as_of=expired_at).record is None

    now[0] += timedelta(days=1)
    tape[0] = _bars(periods=10)
    assert warm(["AAA"])["AAA"]["reason"] == "insufficient_history"
    assert lookup("AAA", as_of=blocked_at).summary() == negative


def test_cli_warms_public_symbols_and_skips_non_listings(daily_market, fake_model, capfd):
    from openinvest.cli import build_parser

    _, _, fetches = daily_market
    args = build_parser().parse_args(["research-cache", "warm", "--symbols", "AAA", "FUND:110020", "BBB"])
    args.func(args)
    out = json.loads(capfd.readouterr().out)["chronos_bolt"]
    assert out["AAA"]["status"] == out["BBB"]["status"] == "warmed"
    assert out["FUND:110020"] == {"status": "negative_cached", "reason": "no_daily_history"}
    assert fetches == ["AAA", "BBB"] and len(fake_model) == 2


def test_zero_argument_hooks_use_same_read_only_risk(account, daily_market, fake_model, monkeypatch):
    now, _, fetches = daily_market
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: now[0])
    monkeypatch.setattr("openinvest.core.runner.coordinator._safe_close_latest", lambda *_: 0)
    account.update_fields("portfolio", holdings=[
        {"symbol": "LOCAL:PRODUCT", "units": 1, "cost_currency": "USD", "kind": "equity", "unit_label": "share"},
    ])
    chronos_cache.warm_chronos_cache(["AAA", "LOCAL:PRODUCT"])
    prepared = _call_mcp("prepare_committee", {"symbol": "AAA"})
    assert not prepared.isError
    brief = json.loads(prepared.content[0].text)
    assert brief["descriptive_risk_status"]["status"] == "hit"
    view = brief["research_view"]
    assert view["trade_authorized"] is False and view["parameters"] == {} and view["bundle_ref"] is None
    assert "CHRONOS-BOLT DESCRIPTIVE RISK" in brief["prompts"]["cio"]
    assert "QUALIFIED PUBLIC RESEARCH PARAMETERS" not in brief["prompts"]["cio"]
    ctx = decision_evidence.load_context(account.root, brief["context_id"], "AAA", expected_research_bundle_ref=None)
    assert ctx["inputs"]["research_view"] == view

    # Saving a decision with this frozen view cannot create an action-plan bundle binding.
    bind_cached_transcript(account.root, "AAA", PERSIST_MD.replace("AAPL", "AAA"), research_view=view)
    out = _call_mcp("user_action_plan", {})
    assert not out.isError
    plan = json.loads(out.content[0].text)
    assert plan["status"] == "blocked" and plan["rows"] == []
    assert decision_evidence.latest_plan_research_ref(account.root, "AAA") is None
    risk = plan["descriptive_risk"]["AAA"]
    assert risk["trade_authorized"] is False and risk["parameters"] == {}
    assert risk["source_fingerprint"] == view["descriptive_risk"]["source_fingerprint"]
    assert "-5.00% 至 +7.00%" in risk["windows"]["5d"]["summary"]
    assert plan["descriptive_risk_status"]["BBB"] == {"status": "miss"}
    assert plan["descriptive_risk_status"]["LOCAL:PRODUCT"] == {"status": "negative_hit", "reason": "no_daily_history"}
    assert fetches == ["AAA"]


def test_explicit_bundle_never_falls_back_to_shared_cache(account, daily_market, fake_model, research_publication):
    chronos_cache.warm_chronos_cache(["AAA"])
    ref = research_publication(account.data_root)
    result = _call_mcp("prepare_committee", {"symbol": "AAA", "research_bundle_ref": ref})
    assert not result.isError
    brief = json.loads(result.content[0].text)
    assert brief["research_view"]["bundle_ref"] == ref
    assert brief["research_view"]["parameters"]["target_weight"]["value"] == 0.6
    assert "descriptive_risk" not in brief["research_view"] and "descriptive_risk_status" not in brief
    result = _call_mcp("user_action_plan", {"research_bundle_ref": ref})
    assert not result.isError
    plan = json.loads(result.content[0].text)
    assert "descriptive_risk" not in plan and "descriptive_risk_status" not in plan


def test_prepare_still_returns_a_brief_for_a_negative_cache_hit(account, daily_market, fake_model, monkeypatch):
    symbol = "COLD.AX"
    account.update_fields("strategy", target_assets=[{"symbol": symbol}])
    daily_market[1][0] = pd.DataFrame()
    chronos_cache.warm_chronos_cache([symbol])
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", lambda *a, **k: pd.DataFrame())
    result = _call_mcp("prepare_committee", {"symbol": symbol})
    assert not result.isError
    brief = json.loads(result.content[0].text)
    assert brief["context_id"] and brief["research_view"] is None
    assert brief["descriptive_risk_status"] == {"status": "negative_hit", "reason": "no_daily_history"}
    assert fake_model == [] and daily_market[2] == [symbol]


def test_action_plan_on_demand_fills_at_most_one_listing(account, daily_market, fake_model, monkeypatch):
    monkeypatch.setenv("OPENINVEST_CHRONOS_ON_DEMAND", "1")
    result = _call_mcp("user_action_plan", {})
    assert not result.isError
    plan = json.loads(result.content[0].text)
    assert plan["descriptive_risk_status"]["AAA"]["status"] == "warmed"
    assert plan["descriptive_risk_status"]["BBB"]["status"] == "miss"
    assert daily_market[2] == ["AAA"] and len(fake_model) == 1


@pytest.mark.skipif(os.getenv("OPENINVEST_TEST_CHRONOS") != "1", reason="requires the pinned model cached locally")
@pytest.mark.parametrize("periods", [chronos_cache.TRAINING_LABELS, 480])
def test_real_chronos_cpu_warms_completed_bars(daily_market, periods):
    _, tape, _ = daily_market
    tape[0] = _bars(periods=periods)
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "warmed"
    risk = chronos_cache.lookup_chronos_risk("AAA").record["descriptive_risk"]
    assert set(risk["windows"]) == set(chronos_cache.HORIZONS)
    for window in risk["windows"].values():
        assert window["p10"] < window["p90"]
        if periods == chronos_cache.TRAINING_LABELS:
            assert window["oos_n"] == 0 and window["coverage"] is None and window["brier"] is None
        else:
            assert window["oos_n"] > 0 and 0 <= window["coverage"] <= 1 and 0 <= window["brier"] <= 1
