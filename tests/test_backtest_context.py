"""Process-wide history bindings must not overlap and every exit must unwind."""

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from openinvest.db.market_store import CachedMarketPrices, MarketStore
from openinvest.utils import exchange_fee, fx
from scripts import backtest_committee as committee
from scripts.backtest_market import DailyBar, DailyTape, DataUnavailable, cutoff
from tests.backtest_workspace import bind_workspace


FIRST = "2026-01-05"
NEXT = "2026-01-06"


@pytest.fixture
def tape(tmp_path, monkeypatch):
    bind_workspace(monkeypatch, tmp_path)
    return DailyTape(
        [
            DailyBar("AAPL", FIRST, 100, cutoff(FIRST), "fixture", cutoff(FIRST)),
            DailyBar("AAPL", FIRST, 105, cutoff(NEXT), "amendment", cutoff(FIRST)),
            DailyBar("AAPL", NEXT, 180, cutoff(NEXT), "fixture", cutoff(NEXT)),
            DailyBar("USDCNY=X", FIRST, 7, cutoff(FIRST), "fixture", cutoff(FIRST)),
            DailyBar("USDCNY=X", NEXT, 8, cutoff(NEXT), "fixture", cutoff(NEXT)),
        ]
    )


def bindings():
    return (
        MarketStore.get_history_df,
        MarketStore.get_history_as_available,
        CachedMarketPrices.get_history_df,
        MarketStore.get_latest_price,
        MarketStore.get_latest_date,
        MarketStore.get_raw_close_on,
        exchange_fee.get_history_data,
        exchange_fee.analyze_multi_timeframe,
        fx.get_history_data,
        fx._cache_get,
        fx._cache_set,
        committee._ACTIVE_TAPE.get(),
    )


def read():
    store = MarketStore(lazy=True)
    rows = store.get_history_as_available("AAPL", cutoff(NEXT))
    return (
        exchange_fee.get_history_data("AAPL")["Close"].tolist(),
        store.get_latest_price("AAPL"),
        store.get_latest_date("AAPL"),
        [r["close"] for r in rows],
        fx.get_fx_rate("USD", "CNY"),
    )


OLD = ([100], 100, FIRST, [100], 7)
NEW = ([105, 180], 180, NEXT, [105, 180], 8)


def test_nesting_cannot_widen_or_swap_dates_and_inner_failure_restores_outer(tape):
    clean = bindings()
    with committee._patch_tools_to_date(NEXT, tape=tape):
        assert read() == NEW
        parent = bindings()
        with pytest.raises(LookupError, match="nested"):
            with committee._patch_tools_to_date(FIRST):
                assert read() == OLD
                with pytest.raises(ValueError, match="advance"):
                    with committee._patch_tools_to_date(NEXT):
                        pytest.fail("future date acquired")
                with pytest.raises(ValueError, match="change"):
                    with committee._patch_tools_to_date(FIRST, tape=DailyTape([])):
                        pytest.fail("other tape acquired")
                raise LookupError("nested")
        assert bindings() == parent
        assert read() == NEW
        assert exchange_fee.get_history_data("AAPL", as_of_date=FIRST)["Close"].tolist() == [100]
    assert bindings() == clean


def test_concurrent_different_days_serialize_including_exception(tape):
    clean = bindings()
    entered = threading.Event()
    contender = threading.Event()
    released = threading.Event()

    def first():
        with pytest.raises(RuntimeError, match="intentional"):
            with committee._patch_tools_to_date(FIRST, tape=tape):
                entered.set()
                assert contender.wait(5)
                assert read() == OLD
                assert not released.is_set()
                raise RuntimeError("intentional")

    def later():
        assert entered.wait(5)
        contender.set()
        with committee._patch_tools_to_date(NEXT, tape=tape):
            released.set()
            return read()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(first), pool.submit(later)
        a.result(timeout=15)
        assert b.result(timeout=15) == NEW
    assert bindings() == clean


def test_partial_patch_installation_unwinds_cache_classes_and_tool_map(monkeypatch, tape):
    import openinvest.core.config as config
    from openinvest.capabilities import tools

    saved = bindings()
    before = dict(tools.TOOL_IMPL)

    def fail_config():
        assert MarketStore.get_history_df is not saved[0]
        raise RuntimeError("injected setup failure")

    with monkeypatch.context() as patch:
        patch.setattr(config, "load_config", fail_config)
        with pytest.raises(RuntimeError, match="injected setup failure"):
            with committee._patch_tools_to_date(FIRST, tape=tape):
                pytest.fail("entered a partially bound context")
    assert bindings() == saved
    assert tools.TOOL_IMPL == before
    with committee._patch_tools_to_date(FIRST, tape=tape):
        assert read() == OLD
    assert bindings() == saved


def test_bound_tape_from_another_workspace_is_refused(tmp_path, tape):
    clean = bindings()
    other = DailyTape([], workspace=tmp_path.parent / "unrelated")
    with pytest.raises(DataUnavailable, match="different workspace"):
        with committee._patch_tools_to_date(FIRST, tape=other):
            pytest.fail("wrong root")
    assert bindings() == clean


def test_unqualified_raw_and_undated_fx_cache_never_override_cutoff(tape, monkeypatch):
    monkeypatch.setitem(fx._RATE_CACHE, ("USD", "CNY"), (900, float("inf")))
    with committee._patch_tools_to_date(FIRST, tape=tape):
        assert read() == OLD
        with pytest.raises(ValueError, match="unversioned"):
            MarketStore(lazy=True).get_raw_close_on("AAPL", NEXT)
    assert fx.get_fx_rate("USD", "CNY") == 900


def test_trial_override_exception_restores_previous_configuration_and_environment(tape, monkeypatch):
    import os
    from scripts.rl_train import trial_parameters
    from openinvest.core.config import load_config

    monkeypatch.setenv("INVEST_MAX_DEBATE_ROUNDS", "3")
    monkeypatch.delenv("INVEST_ALLOC_AGGRESSIVENESS", raising=False)
    baseline = load_config()
    params = dict(
        max_rounds=1, cio_confidence_cap=0.75, alloc_aggressiveness=1.0, regime_uptrend=3.0, regime_atr=1.8
    )
    with pytest.raises(RuntimeError, match="intentional"):
        with trial_parameters(params):
            assert os.environ["INVEST_MAX_DEBATE_ROUNDS"] == "1"
            assert load_config().regime.trend_spread_atr_ratio == 3
            with committee._patch_tools_to_date(FIRST, tape=tape):
                assert read() == OLD
            with trial_parameters(dict(params, max_rounds=2, regime_uptrend=4.0)):
                assert os.environ["INVEST_MAX_DEBATE_ROUNDS"] == "2"
                assert load_config().regime.trend_spread_atr_ratio == 4
            assert load_config().regime.trend_spread_atr_ratio == 3
            raise RuntimeError("intentional")
    assert load_config() == baseline
    assert os.environ["INVEST_MAX_DEBATE_ROUNDS"] == "3"
    assert "INVEST_ALLOC_AGGRESSIVENESS" not in os.environ
