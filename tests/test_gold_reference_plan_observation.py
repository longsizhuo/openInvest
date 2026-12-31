"""Public two-leg gold references can be recalculated without a bank or ledger."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from struct import pack, unpack
from types import SimpleNamespace

import pandas as pd
import pytest

from openinvest.utils import gold_price, quotes


NOW = datetime(2026, 11, 9, 15, 5, tzinfo=timezone.utc)
GOLD, FX = "GC=F", "USDCNY=X"
PRICES = {GOLD: 3379.12, FX: 7.1382}


def _observed_quote(monkeypatch, *, change_fx=None, single_precision_fx=False):
    clocks = {GOLD: NOW - timedelta(minutes=3), FX: NOW - timedelta(minutes=2)}
    receipts = {GOLD: NOW - timedelta(minutes=1), FX: NOW}
    frames = {
        sym: pd.DataFrame({"Close": [value - 0.01, value]}, index=pd.date_range("2026-11-08", periods=2))
        for sym, value in PRICES.items()
    }
    if single_precision_fx:
        fx, = unpack("f", pack("f", PRICES[FX]))
        frames[FX].loc[frames[FX].index[-1], "Close"] = fx
    metadata = {
        sym: {
            "symbol": sym, "currency": currency, "instrumentType": kind,
            "exchangeTimezoneName": "UTC", "marketState": "REGULAR",
            "regularMarketTime": clocks[sym].timestamp(), "regularMarketPrice": PRICES[sym],
            "currentTradingPeriod": {"regular": {"start": NOW.replace(hour=9).timestamp(),
                                                 "end": NOW.replace(hour=18).timestamp()}},
        }
        for sym, currency, kind in ((GOLD, "USD", "FUTURE"), (FX, "CNY", "CURRENCY"))
    }
    metadata[FX].update(change_fx or {})
    monkeypatch.setattr(gold_price.yf, "Ticker", lambda sym: SimpleNamespace(
        history=lambda **kwargs: frames[sym], history_metadata=metadata[sym]))
    read_clock = iter([receipts[GOLD], receipts[FX], NOW])
    monkeypatch.setattr(gold_price, "observation_now", lambda: next(read_clock))
    monkeypatch.setattr(quotes, "observation_now", lambda: NOW)
    monkeypatch.setattr("openinvest.db.market_store.MarketStore", lambda: object())
    monkeypatch.setattr(gold_price, "_cache_bars", lambda *args: None)
    quote = quotes.get_quote({"symbol": GOLD, "proxy_kind": "gold_cny_per_gram", "price_offset_pct": 0.05})
    return quote, clocks, receipts


def test_real_snapshot_path_binds_both_public_quote_values_and_their_original_clocks(monkeypatch):
    snapshot, clocks, receipts = _observed_quote(monkeypatch)
    assert not snapshot.is_stale and snapshot.is_reference
    assert snapshot.extra["bank_cny_per_gram"] > snapshot.price
    observed = quotes.gold_reference_plan_observation(snapshot, NOW)
    spot = (PRICES[GOLD] / gold_price.GOLD_OZ_PER_GRAM) * PRICES[FX]
    assert observed == {
        "instrument": GOLD, "price": spot, "currency": "CNY", "unit": "g",
        "legs": {
            sym: {"symbol": sym, "price": PRICES[sym], "currency": currency, "unit": unit,
                  "observed_at": clocks[sym].isoformat(), "received_at": receipts[sym].isoformat()}
            for sym, currency, unit in ((GOLD, "USD", "oz"), (FX, "CNY", "USD"))
        },
    }
    assert quotes.validate_gold_reference_plan_observation(deepcopy(observed), NOW) == observed


def test_provider_bar_and_meta_can_differ_by_representation_rounding(monkeypatch):
    quote, _, _ = _observed_quote(monkeypatch, single_precision_fx=True)
    observation = quotes.gold_reference_plan_observation(quote, NOW)
    assert observation["legs"][FX]["price"] != PRICES[FX]
    assert observation["price"] == quote.price


@pytest.mark.parametrize("metadata", [
    {"regularMarketPrice": None}, {"regularMarketPrice": 7.1300}, {"regularMarketPrice": float("nan")},
    {"symbol": "CNYUSD=X"}, {"symbol": None}, {"currency": "USD"},
    {"regularMarketTime": (NOW + timedelta(seconds=1)).timestamp()},
])
def test_unbound_or_non_native_source_cannot_be_used_for_a_plan(monkeypatch, metadata):
    quote, _, _ = _observed_quote(monkeypatch, change_fx=metadata)
    assert quotes.gold_reference_plan_observation(quote, NOW) is None


@pytest.mark.parametrize("defect", ["missing_leg", "wrong_units", "wrong_value", "modified_reference",
                                   "future_receipt", "future_composite", "wrong_snapshot_symbol", "stale"])
def test_quote_qualification_requires_aligned_sources_values_and_cutoff(monkeypatch, defect):
    quote, _, _ = _observed_quote(monkeypatch)
    source = quote.source_observation
    cutoff = NOW
    if defect == "missing_leg":
        del source["legs"][FX]
    elif defect == "wrong_units":
        source["legs"][FX]["quote_unit"] = "USD/CNY"
    elif defect == "wrong_value":
        source["legs"][FX]["price"] = 7.2
    elif defect == "modified_reference":
        quote.price += 0.01
    elif defect == "future_receipt":
        source["legs"][FX]["received_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif defect == "future_composite":
        source["received_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif defect == "wrong_snapshot_symbol":
        quote.symbol = "OTHER"
    else:
        cutoff += timedelta(minutes=24)
    assert quotes.gold_reference_plan_observation(quote, cutoff) is None


@pytest.mark.parametrize("defect", ["private_field", "wrong_unit", "wrong_value", "negative_price",
                                   "future_time", "old_time", "inverted_clocks"])
def test_persisted_observation_is_independently_revalidated(monkeypatch, defect):
    quote, _, _ = _observed_quote(monkeypatch)
    observed = quotes.gold_reference_plan_observation(quote, NOW)
    assert observed is not None
    leg = observed["legs"][FX]
    if defect == "private_field":
        observed["account"] = {}
    elif defect == "wrong_unit":
        leg["unit"] = "CNY"
    elif defect == "wrong_value":
        observed["price"] -= 0.01
    elif defect == "negative_price":
        leg["price"] = -7.0
    elif defect == "future_time":
        leg["received_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif defect == "old_time":
        leg["observed_at"] = (NOW - timedelta(minutes=26)).isoformat()
    else:
        leg["received_at"] = (NOW - timedelta(minutes=4)).isoformat()
    assert quotes.validate_gold_reference_plan_observation(observed, NOW) is None
