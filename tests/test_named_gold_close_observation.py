"""Verify source identity, both receipt clocks and raw price eligibility for named gold reviews."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from openinvest.core.committee.reasoning_quality import proposal_sources
from openinvest.core.evidence_eligibility import digest
from openinvest.core.runner import loaders
from openinvest.services import gold_named_review as named
from tests.test_gold_reference_opportunity import fx_market
from tests.test_price_sentinel import pipeline


CONTRACT = "GCZ26.CMX"
NEXT_CONTRACT = "GCG27.CMX"
END = datetime(2026, 11, 19, 4, 59, tzinfo=timezone.utc)
PRICE_REQUESTED = END + timedelta(seconds=30)
PRICE_RECEIVED = END + timedelta(minutes=1)
SCHEDULE_RECEIVED = END + timedelta(minutes=2)
CUTOFF = END + timedelta(minutes=3)


@pytest.fixture
def input_rows():
    return pd.DataFrame({"CloseRaw": [3741.90, 1.0], "Close": [4000.0, 1.0]},
        index=pd.DatetimeIndex(["2026-11-18 00:00", "2026-11-19 00:00"], tz="America/New_York"))


@pytest.fixture
def upstream():
    identity = {"symbol": CONTRACT, "currency": "USD", "instrumentType": "FUTURE",
                "exchangeTimezoneName": "America/New_York", "shortName": "Gold Dec 26"}
    meta = {**identity, "tradingPeriods": [
        [{"start": (END - timedelta(hours=23, minutes=59)).timestamp(), "end": END.timestamp()}],
        [{"start": (END + timedelta(minutes=1)).timestamp(),
          "end": (END + timedelta(days=1)).timestamp()}],
    ]}
    return identity, meta


def capture(input_rows, upstream, **kwargs):
    identity, periods = upstream
    def fetch(contract):
        assert contract == CONTRACT
        return (input_rows, identity, kwargs.get("price_requested", PRICE_REQUESTED),
                kwargs.get("price_received", PRICE_RECEIVED), periods,
                kwargs.get("periods_received", SCHEDULE_RECEIVED))
    return named.capture_named_gold_close(CONTRACT, fetch=fetch, now=kwargs.get("cutoff", CUTOFF))


def test_yahoo_named_raw_completed_close_can_be_revalidated_across_preparation(input_rows, upstream):
    result = capture(input_rows, upstream)
    assert result["symbol"] == CONTRACT and result["price"] == 3741.90
    assert result["observed_at"] == result["session_end"] == END.isoformat()
    assert result["received_at"] == PRICE_RECEIVED.isoformat()
    assert result["source"]["price_requested_at"] == PRICE_REQUESTED.isoformat()
    assert result["source"]["schedule_received_at"] == SCHEDULE_RECEIVED.isoformat()
    assert result["provider"] == "yfinance" and result["basis"] == "yahoo_named_raw_close"
    assert result["source_sha256"] == digest(result["source"])
    assert named.validate_named_gold_close(result, contract=CONTRACT, as_of=CUTOFF) == result
    assert named.validate_named_gold_close(result, contract=NEXT_CONTRACT, as_of=CUTOFF) is None
    facts = {"analysis_as_of": CUTOFF.isoformat(), "named_gold_close": result}
    assert proposal_sources(facts, {})["named_gold_close"]["value"] == result
    assert "Named COMEX gold futures GCZ26.CMX" in loaders.add_named_gold_close("", result)
    assert "does not give a CME settlement" in loaders.add_named_gold_close("", result)


@pytest.mark.parametrize(("item", "value"), [("symbol", "GC=F"), ("symbol", NEXT_CONTRACT),
                                          ("currency", "CNY"), ("instrumentType", "EQUITY"),
                                          ("exchangeTimezoneName", "UTC"), ("tradingPeriods", [])])
def test_wrong_named_source_and_unproven_end_are_rejected(input_rows, upstream, item, value):
    identity, periods = upstream
    assert capture(input_rows, (identity, {**periods, item: value})) is None


def test_no_price_lookahead_or_unobserved_raw_or_expired_window(input_rows, upstream):
    assert capture(input_rows, upstream, price_requested=END - timedelta(seconds=1)) is None
    assert capture(input_rows, upstream, price_received=END - timedelta(seconds=1)) is None
    assert capture(input_rows, upstream, cutoff=SCHEDULE_RECEIVED - timedelta(seconds=1)) is None
    assert capture(input_rows, upstream, cutoff=END + timedelta(days=1)) is None
    assert capture(input_rows.drop(columns="CloseRaw"), upstream) is None
    extra = input_rows.iloc[:1].set_axis(input_rows.index[:1] + pd.Timedelta(minutes=1))
    assert capture(pd.concat([input_rows.iloc[:1], extra, input_rows.iloc[1:]]), upstream) is None
    input_rows.loc[input_rows.index[0], "CloseRaw"] = float("nan")
    assert capture(input_rows, upstream) is None


def test_a_changed_source_or_changed_report_value_cannot_be_rebound(input_rows, upstream):
    result = capture(input_rows, upstream)
    assert named.validate_named_gold_close({**result, "price": 3800.0}, as_of=CUTOFF) is None
    changed = deepcopy(result)
    changed["source"]["raw_close"] = 3800.0
    assert named.validate_named_gold_close(changed, as_of=CUTOFF) is None
    changed["source_sha256"] = digest(changed["source"])
    assert named.validate_named_gold_close(changed, as_of=CUTOFF) is None
    facts = {"analysis_as_of": CUTOFF.isoformat(), "named_gold_close": changed}
    assert "named_gold_close" not in proposal_sources(facts, {})


def test_default_and_frozen_prepare_paths_cannot_read_real_yahoo(monkeypatch):
    def deny_fetch(*_args, **_kwargs):
        pytest.fail("default, malformed and frozen inputs must never fetch a live contract")
    monkeypatch.setattr(named, "_fetch_named_day", deny_fetch)
    monkeypatch.setenv("INVEST_TEST_ISOLATED", "1")
    assert named.capture_named_gold_close(CONTRACT) is None
    monkeypatch.delenv("INVEST_TEST_ISOLATED")
    assert named.capture_named_gold_close(CONTRACT, now=CUTOFF) is None
    assert named.capture_named_gold_close("GC=F") is None
    assert loaders.load_named_gold_close({"symbol": "GC=F"}, None) is None
    assert loaders.load_named_gold_close({"symbol": "GC=F", "gold_review_contract": CONTRACT}, None) is None


def test_explicit_named_contract_is_fetched_only_for_a_qualified_gram_holding(monkeypatch, input_rows, upstream):
    result = capture(input_rows, upstream)
    lookups = []
    def capture_once(contract):
        lookups.append(contract)
        return result
    monkeypatch.setattr(named, "capture_named_gold_close", capture_once)
    target = {"symbol": "GC=F", "gold_review_contract": CONTRACT}
    position = {"symbol": "GC=F", "quantity": {"status": "qualified", "unit": "g",
                "value": 100.0, "source_ref": "ledger:example"}}
    assert loaders.load_named_gold_close(target, position) == result
    assert loaders.load_named_gold_close(target, {**position, "quantity": {"status": "qualified", "unit": "oz"}}) is None
    assert loaders.load_named_gold_close({**target, "symbol": "GLD"}, position) is None
    assert lookups == [CONTRACT]


@pytest.mark.parametrize("configured", [False, True])
def test_both_prepare_paths_seal_only_configured_named_observations(
        fx_market, monkeypatch, input_rows, upstream, configured):
    from openinvest.core.decision_evidence import load_context
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.core.runner import coordinator, session
    from openinvest.services import review_plans
    from openinvest.utils import exchange_fee, gold_price
    from tests.test_committee_contract import _mock_for_symbol_path
    from tests.test_prepare_committee import _mock_world

    pipeline, frames = fx_market
    store = pipeline.store
    strategy = store.read("strategy")
    meta = dict(strategy.metadata)
    targets = [dict(target) for target in meta["target_assets"]]
    if configured:
        next(target for target in targets if target["symbol"] == "GC=F")["gold_review_contract"] = CONTRACT
    store.write("strategy", "Synthetic", {**meta, "target_assets": targets}, "")
    portfolio = PortfolioManager(store=store)

    _mock_world.__wrapped__(monkeypatch)
    captured = _mock_for_symbol_path(monkeypatch)
    calls = []
    passed_to_plan = []
    observed = capture(input_rows, upstream)

    def source(contract):
        calls.append(contract)
        return observed

    def observe(_store, _symbol, _frame, *, named_gold_close=None):
        passed_to_plan.append(named_gold_close)

    monkeypatch.setattr(named, "capture_named_gold_close", source)
    monkeypatch.setattr(review_plans, "observe_prepared_market", observe)
    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", lambda *args, **kwargs: portfolio)
    monkeypatch.setattr(session, "PortfolioManager", lambda: portfolio)
    monkeypatch.setattr(gold_price, "get_gold_snapshot", lambda **kwargs: None)
    monkeypatch.setattr(session, "get_history_data", lambda symbol, *args: frames[symbol])
    monkeypatch.setattr(exchange_fee, "get_history_data", lambda symbol, *args: frames[symbol])

    direct = session.run_committee_for_symbol("GC=F", max_debate_rounds=1, shared_macro_view="synthetic",
                                              event_brief="", portfolio_summary_override="synthetic")
    prepared = coordinator.prepare_committee_brief("GC=F")
    assert "context_id" in prepared and "input_health" in direct, (prepared, direct)
    assert calls == ([CONTRACT, CONTRACT] if configured else [])
    assert passed_to_plan == ([observed, observed] if configured else [None, None])

    ids = [direct["input_health"]["context_id"], prepared["context_id"]]
    for context_id in ids:
        inputs = load_context(store.root, context_id, "GC=F")["inputs"]
        assert ("named_gold_close" in inputs) == configured
        assert ("Yahoo raw daily close" in inputs["market_data"]) == configured
        if configured:
            assert inputs["named_gold_close"] == observed
    assert ("named_gold_close" in captured[0]) == configured
    assert (named.NAMED_GOLD_CLOSE_METRIC in prepared["prompts"]["cio"]) == configured

def test_operator_feed_error_does_not_hide_local_contract_or_file_failure(tmp_path, caplog):
    def disconnected(contract):
        raise ConnectionError("synthetic provider connection refused")

    assert named.capture_named_gold_close(CONTRACT, fetch=disconnected, now=CUTOFF) is None
    record = next(row for row in caplog.records if row.msg == "named_gold_close_unavailable")
    assert (record.contract, record.source_stage, record.fetch_status, record.error_type) == (
        CONTRACT, "price", "failed", "ConnectionError"
    )

    def missing_file(contract):
        return (tmp_path / "unpublished-fixture").read_bytes()

    with pytest.raises(FileNotFoundError):
        named.capture_named_gold_close(CONTRACT, fetch=missing_file, now=CUTOFF)
    with pytest.raises(ValueError, match="unpack"):
        named.capture_named_gold_close(CONTRACT, fetch=lambda _: (), now=CUTOFF)
