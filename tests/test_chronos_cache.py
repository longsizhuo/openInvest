"""Completed closes and isolated cache projections through the ordinary account entry points."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
import json
import os
import sqlite3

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
        def __init__(self, selected, *, device=None):
            assert selected == ("chronos_bolt",)

        def chronos_quantiles_batch(self, inputs):
            calls.append(inputs)
            return [
                {horizon: {"p10": -.05, "p50": .01, "p90": .07, "p_below": .4,
                           "n": len(close), "session_step": {"5d": 3, "20d": 14, "60d": 42}[horizon]}
                 for horizon in horizons}
                for close, dates, horizons in inputs
            ]

    monkeypatch.setattr("openinvest.services.research_price_models.PriceModels", Model)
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


@pytest.mark.parametrize("symbol,volume,count", [("GC=F", 0, 24), ("510300.SS", np.nan, 2), ("2800.HK", None, 2)])
def test_warm_ignores_completed_holiday_placeholders(daily_market, fake_model, symbol, volume, count):
    _, tape, _ = daily_market
    price = tape[0]["Close"]
    frame = tape[0].assign(Open=price, High=price + 1, Low=price - 1)
    absent = frame.index[20:20 + count - 1].append(frame.index[-1:])
    frame.loc[absent] = np.nan
    if volume is not None:
        frame["Volume"] = 100.0
        frame.loc[absent, "Volume"] = volume
        frame.loc[frame.index[10], "Volume"] = 0.0
    tape[0] = frame

    last_bar = frame.index[-2].date().isoformat()
    assert chronos_cache.warm_chronos_cache([symbol])[symbol] == {"status": "warmed", "last_closed_bar_date": last_bar}
    inferred_close = fake_model[0][0][0]
    assert len(inferred_close) == len(frame) - count
    assert inferred_close.index[-1].date().isoformat() == last_bar
    assert chronos_cache.lookup_chronos_risk(symbol).status == "hit"


@pytest.mark.parametrize("missing_columns,expected_status", [
    (["Close", "Adj Close"], "warmed"),
    (["Close"], "negative_cached"),
    (["Adj Close"], "negative_cached"),
])
def test_warm_checks_missing_closes_in_latest_session(daily_market, fake_model, missing_columns, expected_status):
    _, tape, _ = daily_market
    price = tape[0]["Close"]
    frame = tape[0].assign(Open=price, High=price + 1, Low=price - 1, Volume=100)
    frame.loc[frame.index[-1], missing_columns] = np.nan
    tape[0] = frame

    symbol = "0700.HK"
    result = chronos_cache.warm_chronos_cache([symbol])[symbol]
    if expected_status == "warmed":
        assert result == {"status": "warmed", "last_closed_bar_date": frame.index[-2].date().isoformat()}
        assert len(fake_model[0][0][0]) == len(frame) - 1
    else:
        assert result == {"status": "negative_cached", "reason": "invalid_bars"}
        assert fake_model == []


def test_warm_rejects_invalid_close_in_latest_session(daily_market, fake_model):
    _, tape, _ = daily_market
    price = tape[0]["Close"]
    frame = tape[0].assign(Open=price, High=price + 1, Low=price - 1, Volume=100)
    frame.loc[frame.index[-1], ["Close", "Adj Close"]] = (-1.0, np.nan)
    tape[0] = frame

    symbol = "0700.HK"
    assert chronos_cache.warm_chronos_cache([symbol])[symbol] == {"status": "negative_cached", "reason": "invalid_bars"}
    with pytest.raises(chronos_cache._UnusableHistory, match="^invalid_bars$"):
        chronos_cache._daily_closes(symbol)
    assert fake_model == []


def test_warm_counts_latest_holiday_placeholder_toward_quota(daily_market, fake_model):
    _, tape, _ = daily_market
    frame = _bars(periods=481)
    price = frame["Close"]
    frame = frame.assign(Open=price, High=price + 1, Low=price - 1)
    absent = frame.index[20:44].append(frame.index[-1:])
    frame.loc[absent] = np.nan
    frame["Volume"] = 100
    frame.loc[absent, "Volume"] = 0
    tape[0] = frame

    symbol = "GC=F"
    assert chronos_cache.warm_chronos_cache([symbol])[symbol] == {"status": "negative_cached", "reason": "invalid_bars"}
    assert fake_model == []


def test_warm_rejects_unsettled_close_before_the_latest_session(daily_market, fake_model):
    _, tape, _ = daily_market
    price = tape[0]["Close"]
    frame = tape[0].assign(Open=price, High=price + 1, Low=price - 1, Volume=100)
    frame.loc[frame.index[-2:], "Close"] = np.nan
    tape[0] = frame

    symbol = "510300.SS"
    assert chronos_cache.warm_chronos_cache([symbol])[symbol] == {"status": "negative_cached", "reason": "invalid_bars"}
    assert fake_model == []


@pytest.mark.parametrize("count,columns,price,volume", [
    (25, ["Open", "Close", "Adj Close"], np.nan, 0),
    (1, ["Open", "Close", "Adj Close"], np.nan, 1),
    (1, ["Close"], np.nan, 0),
    (1, ["Close"], 0.0, 0),
    (1, ["Close"], -1.0, 0),
    (1, ["Close"], np.inf, 0),
    (1, ["Close"], -np.inf, 0),
])
def test_warm_still_rejects_corrupt_completed_prices(daily_market, fake_model, count, columns, price, volume):
    _, tape, _ = daily_market
    frame = tape[0].assign(Open=tape[0]["Close"], Volume=100)
    frame.loc[frame.index[:count], columns] = price
    frame.loc[frame.index[:count], "Volume"] = volume
    tape[0] = frame
    assert chronos_cache.warm_chronos_cache(["GC=F"])["GC=F"] == {"status": "negative_cached", "reason": "invalid_bars"}
    assert fake_model == []


def test_core_warm_preset_has_fifty_unique_listings():
    symbols = chronos_cache.CORE_WARM_SYMBOLS
    assert isinstance(symbols, tuple) and len(symbols) == len(set(symbols)) == 50
    assert all(chronos_cache._LISTING.fullmatch(symbol) and chronos_cache._cache_symbol(symbol, None) == symbol
               for symbol in symbols)
    assert {"BRK-B", "SPY", "GC=F", "2800.HK", "510300.SS", "NDQ.AX"} <= set(symbols)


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


def _read_rows(directory, manifest):
    return [json.loads(line) for line in (directory / manifest["jsonl_file"]).read_bytes().splitlines()]


def _write_rows(directory, manifest, rows):
    body = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
    (directory / manifest["jsonl_file"]).write_bytes(body)
    (directory / "manifest.json").write_text(
        json.dumps({**manifest, "jsonl_sha256": sha256(body).hexdigest()}), newline="\n",
    )


@pytest.fixture
def cache_export(tmp_path, daily_market, fake_model):
    assert all(row["status"] == "warmed" for row in chronos_cache.warm_chronos_cache(["AAA", "BBB", "0005.HK"]).values())
    directory = tmp_path / "export"
    return directory, chronos_cache.export_chronos_cache(directory)


def test_export_selects_current_revision_latest_visible_band(tmp_path, daily_market, fake_model):
    now, tape, _ = daily_market
    warm = chronos_cache.warm_chronos_cache
    cache = market_cache.MarketCache()
    revision = chronos_cache.CHRONOS_REVISION
    warm(["AAA", "0005.HK", "WITHDRAWN"])
    old = chronos_cache.lookup_chronos_risk("AAA").record
    scope = f"2026-12-07/{now[0].isoformat()}"
    cache.put("chronos_bolt", "EXPIRED", old, scope=scope, revision=revision, ttl=timedelta(hours=1))
    cache.put("chronos_bolt", "FUTURE", old, scope=scope, revision=revision, at=now[0] + timedelta(days=3))
    cache.put("chronos_bolt", "OTHER", old, scope=scope, revision="old-revision")
    cache.put("equibles_prices", "AAA", {"fixture": "other source"}, revision=revision)
    now[0] += timedelta(days=1)
    tape[0] = pd.DataFrame()
    assert warm(["WITHDRAWN"])["WITHDRAWN"]["status"] == "negative_cached"
    now[0] += timedelta(days=1)
    tape[0] = _bars("2026-12-09")
    assert warm(["AAA"])["AAA"]["status"] == "warmed"
    current = chronos_cache.lookup_chronos_risk("AAA").record

    directory = tmp_path / "all"
    manifest = chronos_cache.export_chronos_cache(directory)
    assert manifest == json.loads((directory / "manifest.json").read_text())
    assert manifest["generated_at_utc"] == now[0].isoformat()
    assert manifest["symbols"] == ["0005.HK", "AAA"] and manifest["row_count"] == 2
    assert manifest["model_repo"] == chronos_cache.CHRONOS_REPO and manifest["model_revision"] == revision
    body = (directory / manifest["jsonl_file"]).read_bytes()
    digest = sha256(body).hexdigest()
    assert manifest["jsonl_sha256"] == digest
    assert manifest["jsonl_file"] == f"chronos_bolt_cache.{digest[:16]}.jsonl"
    assert _read_rows(directory, manifest)[1] == {
        "source": "chronos_bolt", "subject": "AAA", "revision": revision,
        "scope": f"2026-12-09/{now[0].isoformat(timespec='microseconds')}",
        "stored_at": now[0].timestamp(), "expires_at": None, "value": current,
    }
    assert current != old
    selected = chronos_cache.export_chronos_cache(tmp_path / "selected", symbols=[" 00005.hk ", "missing"])
    assert selected["symbols"] == ["0005.HK"]


def test_failed_manifest_replace_preserves_previous_export(cache_export, monkeypatch, tmp_path):
    directory, manifest = cache_export
    manifest_path = directory / "manifest.json"
    jsonl_path = directory / manifest["jsonl_file"]
    original_manifest = manifest_path.read_bytes()
    original_jsonl = jsonl_path.read_bytes()
    original_rows = _read_rows(directory, manifest)
    replace = chronos_cache.replace

    def fail_manifest_replace(src, dst):
        if dst == manifest_path:
            pending = json.loads(src.read_bytes())
            assert pending["symbols"] == ["AAA"]
            body = (directory / pending["jsonl_file"]).read_bytes()
            assert sha256(body).hexdigest() == pending["jsonl_sha256"]
            raise OSError("fixture manifest replace failure")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(chronos_cache, "replace", fail_manifest_replace)
        with pytest.raises(OSError, match="fixture manifest replace failure"):
            chronos_cache.export_chronos_cache(directory, symbols=["AAA"])

    assert manifest_path.read_bytes() == original_manifest
    assert jsonl_path.read_bytes() == original_jsonl
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    result = chronos_cache.merge_chronos_cache(directory)
    assert result["merged"] == manifest["row_count"]
    assert result["symbols"] == manifest["symbols"]
    for row in original_rows:
        assert chronos_cache.lookup_chronos_risk(row["subject"]).record == row["value"]


def test_successful_reexport_cleans_up_unused_snapshot_files(cache_export):
    directory, previous = cache_export
    legacy = directory / "chronos_bolt_cache.jsonl"
    legacy.write_bytes(b"legacy")
    subdirectory = directory / "chronos_bolt_cache.directory.jsonl"
    subdirectory.mkdir()
    other = directory / "chronos_bolt_cache_other.jsonl"
    other.write_bytes(b"unrelated")

    manifest = chronos_cache.export_chronos_cache(directory, symbols=["AAA"])

    assert manifest["jsonl_file"] != previous["jsonl_file"]
    assert (directory / manifest["jsonl_file"]).is_file()
    assert not (directory / previous["jsonl_file"]).exists()
    assert not legacy.exists()
    assert subdirectory.is_dir()
    assert other.read_bytes() == b"unrelated"


@pytest.mark.parametrize("operation", ["iterdir", "lstat", "unlink"])
def test_export_propagates_snapshot_cleanup_permission_error(cache_export, monkeypatch, operation):
    directory, previous = cache_export
    old_jsonl = directory / previous["jsonl_file"]
    failing_path = directory if operation == "iterdir" else old_jsonl
    original = getattr(Path, operation)

    def deny_cleanup(path, *args, **kwargs):
        if path == failing_path:
            raise PermissionError("fixture old snapshot cleanup denied")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as cleanup:
        cleanup.setattr(Path, operation, deny_cleanup)
        with pytest.raises(PermissionError, match="fixture old snapshot cleanup denied"):
            chronos_cache.export_chronos_cache(directory, symbols=["AAA"])

    published = json.loads((directory / "manifest.json").read_bytes())
    assert published["symbols"] == ["AAA"]
    assert (directory / published["jsonl_file"]).is_file()
    assert old_jsonl.is_file()


def test_merge_rereads_manifest_when_reexport_removes_the_old_jsonl(cache_export, monkeypatch, tmp_path):
    directory, previous = cache_export
    manifest_path = directory / "manifest.json"
    old_jsonl = directory / previous["jsonl_file"]
    source = market_cache.MarketCache().path.parent
    read_bytes = Path.read_bytes
    file_lock = chronos_cache._file_lock
    reads = []
    replacement = None

    def deny_input_lock(_path):
        raise PermissionError("fixture merge input is read-only")

    def reexport_before_open(path):
        nonlocal replacement
        if path.parent == directory:
            reads.append(path)
        if path == old_jsonl:
            with monkeypatch.context() as writer:
                writer.setenv("OPENINVEST_SHARED_CACHE_DIR", str(source))
                writer.setattr(chronos_cache, "_file_lock", file_lock)
                replacement = chronos_cache.export_chronos_cache(directory, symbols=["AAA"])
            assert not old_jsonl.exists()
        return read_bytes(path)

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    monkeypatch.setattr(chronos_cache, "_file_lock", deny_input_lock)
    monkeypatch.setattr(Path, "read_bytes", reexport_before_open)
    result = chronos_cache.merge_chronos_cache(directory)

    assert replacement is not None
    assert reads == [manifest_path, old_jsonl, manifest_path, directory / replacement["jsonl_file"]]
    assert result == {"merged": 1, "skipped_stale": 0, "skipped_invalidated": 0, "total_rows": 1, "symbols": ["AAA"]}
    [row] = _read_rows(directory, replacement)
    assert chronos_cache.lookup_chronos_risk("AAA").record == row["value"]


def test_merge_reports_missing_jsonl_when_manifest_is_unchanged(cache_export, monkeypatch, tmp_path):
    directory, manifest = cache_export
    old_jsonl = directory / manifest["jsonl_file"]
    old_jsonl.unlink()
    read_export_file = chronos_cache._read_export_file
    reads = []

    def track_read(path):
        reads.append(path)
        return read_export_file(path)

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    monkeypatch.setattr(chronos_cache, "_read_export_file", track_read)
    with pytest.raises(ValueError, match="missing Chronos cache file") as error:
        chronos_cache.merge_chronos_cache(directory)

    assert str(error.value) == f"missing Chronos cache file: {old_jsonl.name}"
    assert reads == [directory / "manifest.json", old_jsonl, directory / "manifest.json"]
    assert not market_cache.MarketCache().path.exists()


def test_lookup_export_and_merge_prefer_the_latest_bar_over_a_later_backfill(
    tmp_path, daily_market, fake_model, monkeypatch,
):
    now, tape, _ = daily_market
    warm = chronos_cache.warm_chronos_cache
    lookup = chronos_cache.lookup_chronos_risk
    now[0] = datetime(2026, 12, 10, 22, tzinfo=UTC)
    tape[0] = _bars("2026-12-10")
    assert warm(["AAA"])["AAA"] == {"status": "warmed", "last_closed_bar_date": "2026-12-10"}
    latest = lookup("AAA")

    now[0] += timedelta(days=1)
    tape[0] = _bars("2026-12-09")
    assert warm(["AAA"])["AAA"] == {"status": "warmed", "last_closed_bar_date": "2026-12-09"}
    backfill_scope = f"2026-12-09/{now[0].isoformat(timespec='microseconds')}"
    backfill = market_cache.MarketCache().get(
        "chronos_bolt", "AAA", scope=backfill_scope, revision=chronos_cache.CHRONOS_REVISION,
    )
    assert backfill["descriptive_risk"]["last_closed_bar_date"] == "2026-12-09"
    assert lookup("AAA") == latest

    directory = tmp_path / "export"
    manifest = chronos_cache.export_chronos_cache(directory)
    [row] = _read_rows(directory, manifest)
    assert row["value"] == latest.record and row["stored_at"] < now[0].timestamp()

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 1
    assert lookup("AAA") == latest

    backfill_directory = tmp_path / "backfill-export"
    backfill_directory.mkdir()
    _write_rows(backfill_directory, manifest, [
        {**row, "scope": backfill_scope, "stored_at": now[0].timestamp(), "value": backfill},
    ])
    assert chronos_cache.merge_chronos_cache(backfill_directory)["skipped_stale"] == 1
    assert lookup("AAA") == latest

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "backfilled-target"))
    assert chronos_cache.merge_chronos_cache(backfill_directory)["merged"] == 1
    assert lookup("AAA").record == backfill
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 1
    assert lookup("AAA") == latest


def test_export_and_merge_apply_the_latest_invalidation_before_ranking_bars(tmp_path, daily_market, fake_model):
    now, tape, _ = daily_market
    warm = chronos_cache.warm_chronos_cache
    now[0] = datetime(2026, 12, 10, 22, tzinfo=UTC)
    tape[0] = _bars("2026-12-10")
    assert warm(["AAA"])["AAA"]["status"] == "warmed"

    now[0] += timedelta(days=1)
    tape[0] = pd.DataFrame()
    assert warm(["AAA"])["AAA"]["status"] == "negative_cached"

    now[0] += timedelta(days=1)
    tape[0] = _bars("2026-12-09")
    assert warm(["AAA"])["AAA"]["status"] == "warmed"
    # A legacy empty scope has lower priority even when written later.
    market_cache.MarketCache().put(
        "chronos_bolt_missing", sha256(b"AAA").hexdigest(), {"reason": "invalid_bars"},
        revision=chronos_cache.CHRONOS_REVISION, ttl=timedelta(days=1),
    )
    lookup = chronos_cache.lookup_chronos_risk("AAA")
    assert lookup.summary() == {"status": "hit", "last_closed_bar_date": "2026-12-09"}
    directory = tmp_path / "export"
    manifest = chronos_cache.export_chronos_cache(directory)
    assert [row["value"] for row in _read_rows(directory, manifest)] == [lookup.record]
    assert chronos_cache.merge_chronos_cache(directory)["skipped_stale"] == 1


def test_merge_keeps_newer_vintages_expired_invalidations_and_other_sources(cache_export, daily_market, monkeypatch, tmp_path):
    directory, manifest = cache_export
    rows = {row["subject"]: row for row in _read_rows(directory, manifest)}
    now, _, _ = daily_market
    revision = chronos_cache.CHRONOS_REVISION
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    cache = market_cache.MarketCache()
    unrelated = {"fixture": "other source"}
    cache.put("equibles_prices", "AAA", unrelated)
    digest = sha256(b"BBB").hexdigest()
    cache.put("chronos_bolt_missing", digest, {"reason": "invalid_bars"}, revision=revision, ttl=timedelta(days=1))
    newer = deepcopy(rows["AAA"]["value"])
    newer["descriptive_risk"]["windows"]["5d"]["p90"] = 0.12
    new_scope = f"2026-12-07/{(now[0] + timedelta(hours=1)).isoformat()}"
    cache.put("chronos_bolt", "AAA", newer, scope=new_scope, revision=revision, at=now[0] + timedelta(hours=1))
    now[0] += timedelta(days=2)

    allowed = [" 00005.hk ", "aaa", "BBB"]
    merged = chronos_cache.merge_chronos_cache(directory, allowed_symbols=allowed)
    assert merged == {"merged": 1, "skipped_stale": 1, "skipped_invalidated": 1, "total_rows": 3,
                      "symbols": ["0005.HK", "AAA", "BBB"]}
    assert chronos_cache.lookup_chronos_risk("0005.HK").record == rows["0005.HK"]["value"]
    assert chronos_cache.lookup_chronos_risk("AAA").record == newer
    assert cache.get("chronos_bolt", "BBB", scope=rows["BBB"]["scope"], revision=revision) is None
    marker = cache.latest("chronos_bolt_missing", digest, revision, at=now[0], include_expired=True)
    assert marker.value == {"reason": "invalid_bars"} and marker.stored_at == rows["BBB"]["stored_at"]
    assert cache.get("equibles_prices", "AAA") == unrelated
    assert chronos_cache.merge_chronos_cache(directory, allowed_symbols=allowed) == {
        **merged, "merged": 0, "skipped_stale": 2,
    }


def test_merge_ignores_other_revision_invalidation(cache_export, monkeypatch, tmp_path):
    directory, manifest = cache_export
    row = next(row for row in _read_rows(directory, manifest) if row["subject"] == "AAA")
    observed = datetime.fromtimestamp(row["stored_at"], UTC)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    market_cache.MarketCache().put(
        market_cache.CHRONOS_MISSING_SOURCE, sha256(b"AAA").hexdigest(), {"reason": "invalid_bars"},
        scope=observed.isoformat(timespec="microseconds"), revision="other-revision", ttl=timedelta(days=1),
        at=observed,
    )

    merged = chronos_cache.merge_chronos_cache(directory)
    assert merged["merged"] == 3 and merged["skipped_invalidated"] == 0
    assert chronos_cache.lookup_chronos_risk("AAA").record == row["value"]


def test_merge_accepts_lower_scope_after_invalidation(tmp_path, daily_market, fake_model, monkeypatch):
    now, tape, _ = daily_market
    warm = chronos_cache.warm_chronos_cache
    lookup = chronos_cache.lookup_chronos_risk
    now[0] = datetime(2026, 12, 10, 22, tzinfo=UTC)
    tape[0] = _bars("2026-12-10")
    assert warm(["AAA"])["AAA"] == {"status": "warmed", "last_closed_bar_date": "2026-12-10"}
    old_at = now[0]
    old = lookup("AAA")

    now[0] += timedelta(days=1)
    tape[0] = pd.DataFrame()
    assert warm(["AAA"])["AAA"]["status"] == "negative_cached"
    invalidated_at = now[0]

    now[0] += timedelta(days=1)
    assert lookup("AAA").status == "miss"
    directory = tmp_path / "backfill"
    with monkeypatch.context() as source:
        source.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "source"))
        tape[0] = _bars("2026-12-09")
        assert warm(["AAA"])["AAA"] == {"status": "warmed", "last_closed_bar_date": "2026-12-09"}
        manifest = chronos_cache.export_chronos_cache(directory)
    [row] = _read_rows(directory, manifest)
    assert row["scope"] < f"2026-12-10/{old_at.isoformat(timespec='microseconds')}"
    assert row["stored_at"] > invalidated_at.timestamp()

    assert chronos_cache.merge_chronos_cache(directory) == {
        "merged": 1, "skipped_stale": 0, "skipped_invalidated": 0, "total_rows": 1, "symbols": ["AAA"],
    }
    restored = lookup("AAA")
    assert restored.status == "hit" and restored.record == row["value"]
    assert lookup("AAA", as_of=old_at) == old
    assert chronos_cache.merge_chronos_cache(directory)["skipped_stale"] == 1


def test_merge_refill_is_visible_during_negative_retry_window(tmp_path, daily_market, fake_model, monkeypatch):
    now, tape, _ = daily_market
    warm = chronos_cache.warm_chronos_cache
    lookup = chronos_cache.lookup_chronos_risk
    symbol = "GC=F"
    original_at = now[0]
    assert warm([symbol])[symbol]["status"] == "warmed"
    original = lookup(symbol)
    assert original.status == "hit"

    invalidated_at = original_at + timedelta(hours=1)
    now[0] = invalidated_at
    tape[0] = pd.DataFrame()
    assert warm([symbol])[symbol] == {"status": "negative_cached", "reason": "no_daily_history"}

    now[0] = invalidated_at + timedelta(hours=1)
    directory = tmp_path / "refill"
    with monkeypatch.context() as source:
        source.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "source"))
        tape[0] = _bars("2026-12-04")
        assert warm([symbol])[symbol] == {"status": "warmed", "last_closed_bar_date": "2026-12-04"}
        manifest = chronos_cache.export_chronos_cache(directory)
    [row] = _read_rows(directory, manifest)
    assert row["stored_at"] == now[0].timestamp()
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 1

    now[0] = invalidated_at + timedelta(hours=2)
    marker = market_cache.MarketCache().latest(
        "chronos_bolt_missing", sha256(symbol.encode()).hexdigest(), chronos_cache.CHRONOS_REVISION,
        at=now[0], include_expired=True,
    )
    assert marker.stored_at == invalidated_at.timestamp()
    assert marker.value["retry_at"] == (invalidated_at + timedelta(hours=24)).timestamp()
    blocked = lookup(symbol, as_of=invalidated_at + timedelta(minutes=30))
    assert blocked.summary() == {"status": "negative_hit", "reason": "no_daily_history"}
    assert lookup(symbol, as_of=original_at) == original
    restored = lookup(symbol, as_of=now[0])
    assert restored.status == "hit" and restored.record == row["value"]
    reexport_dir = tmp_path / "reexported-refill"
    reexported = chronos_cache.export_chronos_cache(reexport_dir)
    assert reexported["symbols"] == [symbol] and reexported["row_count"] == 1
    assert _read_rows(reexport_dir, reexported) == [row]


def test_merge_refill_keeps_the_pre_invalidation_hit(tmp_path, daily_market, fake_model, monkeypatch):
    now, _, _ = daily_market
    lookup = chronos_cache.lookup_chronos_risk
    warm = chronos_cache.warm_chronos_cache
    original_at = now[0]
    original_dir = tmp_path / "original"
    assert warm(["AAA"])["AAA"]["status"] == "warmed"
    [original] = _read_rows(original_dir, chronos_cache.export_chronos_cache(original_dir))

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(original_dir)["merged"] == 1
    before = lookup("AAA", as_of=original_at)
    assert before.status == "hit" and before.record == original["value"]

    now[0] = invalidated_at = original_at + timedelta(seconds=1)
    market_cache.MarketCache().put(
        market_cache.CHRONOS_MISSING_SOURCE, sha256(b"AAA").hexdigest(),
        {"reason": "invalid_bars", "retry_at": (invalidated_at + timedelta(seconds=1)).timestamp()},
        scope=invalidated_at.isoformat(timespec="microseconds"), revision=original["revision"], at=invalidated_at,
    )
    assert lookup("AAA").status == "negative_hit"

    now[0] = original_at + timedelta(seconds=3)
    assert lookup("AAA").status == "miss"
    refill_dir = tmp_path / "refill"
    with monkeypatch.context() as source:
        source.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "refill-source"))
        assert warm(["AAA"])["AAA"]["status"] == "warmed"
        [refill] = _read_rows(refill_dir, chronos_cache.export_chronos_cache(refill_dir))
    assert refill["scope"] == f"2026-12-07/{now[0].isoformat(timespec='microseconds')}"
    assert refill["scope"] != original["scope"]
    assert chronos_cache.merge_chronos_cache(refill_dir)["merged"] == 1
    latest = lookup("AAA")
    assert latest.status == "hit" and latest.record == refill["value"]
    assert lookup("AAA", as_of=original_at) == before


@pytest.mark.parametrize("canonical_marker_offset", [
    pytest.param(timedelta(seconds=-1), id="existing-vintage-visible"),
    pytest.param(timedelta(microseconds=100), id="existing-vintage-invalidated"),
])
def test_merge_same_key_cannot_cross_an_invalidation(
    cache_export, daily_market, monkeypatch, tmp_path, canonical_marker_offset,
):
    directory, manifest = cache_export
    now, _, _ = daily_market
    original_at = now[0]
    rows = _read_rows(directory, manifest)
    row = next(row for row in rows if row["subject"] == "AAA")
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 3

    cache = market_cache.MarketCache()
    canonical_at = original_at + canonical_marker_offset
    boundary_at = original_at + timedelta(microseconds=250)
    for at, scope in ((canonical_at, canonical_at.isoformat(timespec="microseconds")), (boundary_at, "")):
        cache.put(market_cache.CHRONOS_MISSING_SOURCE, sha256(b"AAA").hexdigest(),
                  {"reason": "invalid_bars", "retry_at": at.timestamp()}, scope=scope, revision=row["revision"], at=at)

    now[0] = original_at + timedelta(microseconds=500)
    row["stored_at"] = now[0].timestamp()
    _write_rows(directory, manifest, rows)
    stats = chronos_cache.merge_chronos_cache(directory)
    assert stats["merged"] == 0 and stats["skipped_invalidated"] == 0
    assert stats["skipped_stale"] == len(rows)
    historical = chronos_cache.lookup_chronos_risk("AAA", as_of=original_at)
    assert historical.status == "hit" and historical.record == row["value"]


@pytest.mark.parametrize("delay_microseconds", [0, 500])
def test_merge_preserves_a_visible_same_key_vintage(
    cache_export, daily_market, monkeypatch, tmp_path, delay_microseconds,
):
    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    row = next(row for row in rows if row["subject"] == "AAA")
    now, _, _ = daily_market
    original_at = now[0]
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 3
    original = chronos_cache.lookup_chronos_risk("AAA", as_of=original_at)
    assert original.status == "hit" and original.record == row["value"]

    now[0] = original_at + timedelta(microseconds=delay_microseconds)
    row["stored_at"] = now[0].timestamp()
    row["value"]["descriptive_risk"]["windows"]["5d"]["p90"] = 0.12
    _write_rows(directory, manifest, rows)

    stats = chronos_cache.merge_chronos_cache(directory)
    assert stats["merged"] == 0 and stats["skipped_stale"] == 3 and stats["skipped_invalidated"] == 0
    assert chronos_cache.lookup_chronos_risk("AAA", as_of=original_at) == original
    entry = market_cache.MarketCache().latest(row["source"], row["subject"], row["revision"], at=now[0])
    assert entry.stored_at == original_at.timestamp()


def test_merge_preserves_a_future_same_key_vintage(tmp_path, daily_market, fake_model, monkeypatch):
    now, _, _ = daily_market
    original_at = now[0]
    directory = tmp_path / "export"
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "warmed"
    [row] = _read_rows(directory, chronos_cache.export_chronos_cache(directory))

    local_at = original_at + timedelta(microseconds=500)
    local_value = deepcopy(row["value"])
    local_value["descriptive_risk"]["windows"]["5d"]["p90"] = 0.12
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    cache = market_cache.MarketCache()
    cache.put(row["source"], row["subject"], local_value, scope=row["scope"], revision=row["revision"], at=local_at)

    assert chronos_cache.merge_chronos_cache(directory) == {
        "merged": 0, "skipped_stale": 1, "skipped_invalidated": 0, "total_rows": 1, "symbols": ["AAA"],
    }
    assert chronos_cache.lookup_chronos_risk("AAA", as_of=original_at).status == "miss"
    now[0] = original_at + timedelta(milliseconds=1)
    visible = chronos_cache.lookup_chronos_risk("AAA", as_of=now[0])
    assert visible.status == "hit" and visible.record == local_value
    entry = cache.latest(row["source"], row["subject"], row["revision"], at=now[0])
    assert entry.stored_at == local_at.timestamp()


def test_merge_counts_an_invalidated_import_as_stale_when_same_key_is_visible(
    tmp_path, daily_market, fake_model, monkeypatch,
):
    now, _, _ = daily_market
    original_at = now[0]
    directory = tmp_path / "export"
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "warmed"
    [row] = _read_rows(directory, chronos_cache.export_chronos_cache(directory))

    local_at = original_at + timedelta(microseconds=500)
    local_value = deepcopy(row["value"])
    local_value["descriptive_risk"]["windows"]["5d"]["p90"] = 0.12
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    cache = market_cache.MarketCache()
    cache.put(row["source"], row["subject"], local_value, scope=row["scope"], revision=row["revision"], at=local_at)
    invalidated_at = original_at + timedelta(microseconds=250)
    cache.put(
        market_cache.CHRONOS_MISSING_SOURCE, sha256(b"AAA").hexdigest(),
        {"reason": "invalid_bars", "retry_at": invalidated_at.timestamp()},
        scope=invalidated_at.isoformat(timespec="microseconds"), revision=row["revision"], at=invalidated_at,
    )

    now[0] = original_at + timedelta(seconds=1)
    assert chronos_cache.merge_chronos_cache(directory) == {
        "merged": 0, "skipped_stale": 1, "skipped_invalidated": 0, "total_rows": 1, "symbols": ["AAA"],
    }
    visible = chronos_cache.lookup_chronos_risk("AAA", as_of=now[0])
    assert visible.status == "hit" and visible.record == local_value


def test_merge_ignores_future_cache_rows_and_rejects_a_future_export(tmp_path, daily_market, fake_model, monkeypatch):
    now, _, _ = daily_market
    present = now[0]
    present_dir = tmp_path / "present"
    assert chronos_cache.warm_chronos_cache(["AAA"])["AAA"]["status"] == "warmed"
    [present_row] = _read_rows(present_dir, chronos_cache.export_chronos_cache(present_dir))

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    cache = market_cache.MarketCache()
    now[0] = future_at = present + timedelta(seconds=60)
    future_value = deepcopy(present_row["value"])
    future_value["descriptive_risk"]["generated_at_utc"] = future_at.isoformat()
    future_scope = f"2026-12-07/{future_at.isoformat(timespec='microseconds')}"
    cache.put(market_cache.CHRONOS_SOURCE, "AAA", future_value, scope=future_scope,
              revision=present_row["revision"], at=future_at)
    future_dir = tmp_path / "future"
    [future_row] = _read_rows(future_dir, chronos_cache.export_chronos_cache(future_dir))
    assert future_row["stored_at"] == future_at.timestamp()
    cache.put(market_cache.CHRONOS_MISSING_SOURCE, sha256(b"AAA").hexdigest(),
              {"reason": "invalid_bars", "retry_at": (future_at + timedelta(days=1)).timestamp()},
              scope=future_at.isoformat(timespec="microseconds"), revision=present_row["revision"], at=future_at)

    now[0] = present
    assert chronos_cache.merge_chronos_cache(present_dir)["merged"] == 1
    visible = chronos_cache.lookup_chronos_risk("AAA", as_of=present)
    assert visible.status == "hit" and visible.record == present_row["value"]
    with pytest.raises(ValueError, match="line 1: invalid Chronos cache stored_at"):
        chronos_cache.merge_chronos_cache(future_dir)


@pytest.mark.parametrize("stored_delay_us, generated_delay_us, error", [
    pytest.param(500, 0, "invalid Chronos cache stored_at", id="future-stored-at"),
    pytest.param(500, 500, "invalid Chronos cache stored_at", id="both-future"),
    pytest.param(0, 500, "generated_at_utc must be no later than now", id="future-generated-at"),
])
def test_merge_rejects_submillisecond_future_timestamps(
    cache_export, daily_market, stored_delay_us, generated_delay_us, error,
):
    directory, manifest = cache_export
    now, _, _ = daily_market
    present = now[0]
    rows = _read_rows(directory, manifest)
    row = rows[-1]
    subject = row["subject"]
    original = chronos_cache.lookup_chronos_risk(subject, as_of=present)
    assert original.status == "hit" and original.record == row["value"]

    stored_at = present + timedelta(microseconds=stored_delay_us)
    generated_at = present + timedelta(microseconds=generated_delay_us)
    row["stored_at"] = stored_at.timestamp()
    risk = row["value"]["descriptive_risk"]
    risk["generated_at_utc"] = generated_at.isoformat(timespec="microseconds")
    risk["windows"]["5d"]["p90"] = 0.12
    row["scope"] = f"{risk['last_closed_bar_date']}/{risk['generated_at_utc']}"
    _write_rows(directory, manifest, rows)

    with pytest.raises(ValueError, match=f"line 3: {error}"):
        chronos_cache.merge_chronos_cache(directory)
    assert chronos_cache.lookup_chronos_risk(subject, as_of=present) == original
    entry = market_cache.MarketCache().latest(row["source"], subject, row["revision"], at=max(stored_at, generated_at))
    assert entry.stored_at == present.timestamp() and entry.value == original.record


@pytest.mark.parametrize("window_metadata", [
    pytest.param({}, id="omitted"),
    pytest.param(dict.fromkeys(("coverage", "brier", "oos_n", "session_step", "context_n", "p50")), id="null"),
])
def test_merged_bands_without_optional_window_metadata_still_render(
    account, cache_export, monkeypatch, tmp_path, window_metadata,
):
    from openinvest.services.action_plan import build_action_plan

    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    value = next(row["value"] for row in rows if row["subject"] == "AAA")
    risk = value["descriptive_risk"]
    value["descriptive_risk"] = {
        "last_closed_bar_date": risk["last_closed_bar_date"], "model_revision": risk["model_revision"],
        "generated_at_utc": risk["generated_at_utc"],
        "windows": {horizon: {"p10": -.05, "p90": .07, **window_metadata} for horizon in chronos_cache.HORIZONS},
    }
    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 3
    view = chronos_cache.lookup_chronos_risk("AAA").research_view("AAA")
    assert view["as_of"] == risk["generated_at_utc"]
    summary = build_action_plan()["descriptive_risk"]["AAA"]["windows"]["5d"]["summary"]
    assert "-5.00% 至 +7.00%" in summary


def test_research_view_and_merge_require_generated_at_utc(cache_export, monkeypatch, tmp_path):
    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    row = rows[-1]
    del row["value"]["descriptive_risk"]["generated_at_utc"]
    lookup = chronos_cache.ChronosLookup("hit", record=row["value"])
    with pytest.raises(KeyError, match="generated_at_utc"):
        lookup.research_view(row["subject"])

    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match="line 3: .*generated_at_utc"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


def test_merge_rejects_a_tampered_jsonl(cache_export, monkeypatch, tmp_path):
    directory, manifest = cache_export
    jsonl = directory / manifest["jsonl_file"]
    jsonl.write_bytes(jsonl.read_bytes().replace(b'"AAA"', b'"ABC"'))
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match="SHA-256"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("field,value,reason", [
    ("schema_version", True, "manifest schema"), ("source", "equibles_prices", "source"),
    ("model_revision", "old-revision", "model"), ("model_repo", "other/model", "model"),
    ("jsonl_file", "../other.jsonl", "safe file name"), ("jsonl_file", "..\\other.jsonl", "safe file name"),
    ("row_count", 2, "row_count"),
])
def test_merge_rejects_invalid_manifest(cache_export, monkeypatch, tmp_path, field, value, reason):
    directory, manifest = cache_export
    (directory / "manifest.json").write_text(json.dumps({**manifest, field: value}), newline="\n")
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match=reason):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("path,bad,reason", [
    (("source",), "equibles_prices", "source or revision"),
    (("subject",), "NOT/A/LISTING", "listing"),
    (("stored_at",), True, "stored_at"),
    pytest.param(("stored_at",), datetime(2026, 12, 7, 22, 0, 2, tzinfo=UTC).timestamp(),
                 "invalid Chronos cache stored_at", id="future-stored-at"),
    pytest.param(("stored_at",), datetime(2026, 12, 1, tzinfo=UTC).timestamp(),
                 "stored_at must be at or after generated_at_utc", id="backdated-stored-at"),
    pytest.param(("stored_at",), datetime(2026, 12, 7, 22, 0, 0, 2000, tzinfo=UTC).timestamp(),
                 "stored_at must be at or after generated_at_utc", id="stored-at-2ms-late"),
    pytest.param(("stored_at",), datetime(2026, 12, 7, 22, 0, 1, tzinfo=UTC).timestamp(),
                 "stored_at must be at or after generated_at_utc", id="stored-at-1s-late"),
    (("expires_at",), 1.0, "expires_at"),
    (("scope",), "2026-12-08/bad", "scope"),
    pytest.param(("scope",), "2026-12-07/", "scope must match", id="empty-scope-timestamp"),
    pytest.param(("scope",), "2026-12-07/bad", "scope must match", id="invalid-scope-timestamp"),
    pytest.param(("scope",), "2026-12-07/2026-12-07T22:00:00.000000", "scope must match",
                 id="scope-timestamp-without-timezone"),
    pytest.param(("scope",), "2026-12-07/2026-12-08T00:00:00.000000+02:00", "scope must match",
                 id="scope-with-non-utc-offset"),
    pytest.param(("scope",), "2026-12-07/2026-12-07T22:00:00.000000Z", "scope must match",
                 id="scope-with-z-suffix"),
    pytest.param(("scope",), "2026-12-07/2026-12-07T22:00:00+00:00", "scope must match",
                 id="scope-without-microseconds"),
    pytest.param(("scope",), "2026-12-07/2026-12-07T22:00:00.001000+00:00", "scope must match",
                 id="scope-generation-mismatch"),
    (("value", "input_as_of"), None, "input_as_of"),
    pytest.param(("value", "input_as_of"), "2026-12-07T22:00:00", "input_as_of.*timezone",
                 id="input-without-timezone"),
    pytest.param(("value", "input_as_of"), "2026-12-07T22:00:01+00:00",
                 "generated_at_utc must be at or after input_as_of", id="generation-before-input"),
    pytest.param(("value", "descriptive_risk", "generated_at_utc"), "2026-12-07T22:00:00",
                 "generated_at_utc.*timezone", id="generation-without-timezone"),
    (("value", "descriptive_risk", "last_closed_bar_date"), "2026-02-30", "last_closed_bar_date"),
    (("value", "descriptive_risk", "model_revision"), "other", "model_revision"),
    (("value", "descriptive_risk", "windows"), {}, "every horizon"),
    (("value", "descriptive_risk", "windows", "60d", "p90"), float("inf"), "invalid JSON number"),
    (("value", "descriptive_risk", "windows", "60d", "p90"), -.05, "p10–p90"),
])
def test_merge_validates_all_rows_before_writing(cache_export, daily_market, monkeypatch, tmp_path, path, bad, reason):
    directory, manifest = cache_export
    now, _, _ = daily_market
    now[0] += timedelta(seconds=1)
    rows = _read_rows(directory, manifest)
    target = rows[-1]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad
    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match=f"line 3: .*{reason}"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("field,bad", [
    pytest.param("coverage", 10**400, id="coverage-overflow"),
    pytest.param("coverage", 1.5, id="coverage-above-one"),
    pytest.param("coverage", -0.1, id="coverage-below-zero"),
    pytest.param("brier", 1.2, id="brier-above-one"),
    pytest.param("oos_n", True, id="oos-n-bool"),
    pytest.param("oos_n", -1, id="oos-n-negative"),
    pytest.param("session_step", 0, id="session-step-zero"),
    pytest.param("session_step", False, id="session-step-bool"),
    pytest.param("context_n", 0, id="context-n-zero"),
    pytest.param("context_n", True, id="context-n-bool"),
    pytest.param("p50", 10**400, id="p50-overflow"),
])
def test_merge_rejects_invalid_window_metadata(cache_export, monkeypatch, tmp_path, field, bad):
    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    rows[-1]["value"]["descriptive_risk"]["windows"]["60d"][field] = bad
    _write_rows(directory, manifest, rows)

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match=f"line 3: invalid {field} for 60d"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("seconds_early", [1, 2, 3, 4])
def test_merge_rejects_stored_at_before_generation(cache_export, monkeypatch, tmp_path, seconds_early):
    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    row = rows[-1]
    generated = "2026-12-07T20:00:04Z"
    row["value"]["input_as_of"] = generated
    row["value"]["descriptive_risk"]["generated_at_utc"] = generated
    row["scope"] = "2026-12-07/2026-12-07T20:00:04.000000+00:00"
    row["stored_at"] = datetime.fromisoformat(generated).timestamp() - seconds_early
    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match="line 3: .*stored_at must be at or after generated_at_utc"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("bar_date", ["2026-12-08", chronos_cache.CHRONOS_CUTOFF_BOUND[:10]],
                         ids=["future-daily-bar", "cutoff-daily-bar"])
def test_merge_rejects_bar_dates_outside_the_allowed_range(cache_export, monkeypatch, tmp_path, bar_date):
    directory, manifest = cache_export
    rows = _read_rows(directory, manifest)
    row = rows[-1]
    row["value"]["input_as_of"] = "2026-12-08T07:00:00+09:00"  # December 7 in UTC.
    risk = row["value"]["descriptive_risk"]
    risk["last_closed_bar_date"] = bar_date
    row["scope"] = f"{bar_date}/{risk['generated_at_utc']}"
    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match="line 3: .*last_closed_bar_date"):
        chronos_cache.merge_chronos_cache(directory)
    assert not market_cache.MarketCache().path.exists()


@pytest.mark.parametrize("delay_milliseconds", [0, 1])
def test_merge_accepts_timestamp_offsets_with_canonical_scope(
    cache_export, daily_market, monkeypatch, tmp_path, delay_milliseconds,
):
    directory, manifest = cache_export
    now, _, _ = daily_market
    rows = _read_rows(directory, manifest)
    row = rows[-1]
    row["value"]["input_as_of"] = "2026-12-08T07:00:00+09:00"
    generated = "2026-12-07T22:00:00.000002Z"
    row["value"]["descriptive_risk"]["generated_at_utc"] = generated
    row["scope"] = "2026-12-07/2026-12-07T22:00:00.000002+00:00"
    row["stored_at"] = datetime.fromisoformat(generated).timestamp() + delay_milliseconds / 1000
    now[0] = datetime.fromtimestamp(row["stored_at"], UTC)
    _write_rows(directory, manifest, rows)
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    assert chronos_cache.merge_chronos_cache(directory)["merged"] == 3
    assert chronos_cache.lookup_chronos_risk(row["subject"], as_of=now[0] - timedelta(microseconds=1)).status == "miss"
    assert chronos_cache.lookup_chronos_risk(row["subject"]).record == row["value"]


def test_merge_rejects_rows_outside_normalized_allowlist(cache_export, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    with pytest.raises(ValueError, match="BBB is outside the allowed symbols"):
        chronos_cache.merge_chronos_cache(cache_export[0], allowed_symbols=["00005.hk", "aaa"])
    assert not market_cache.MarketCache().path.exists()


def test_merge_rolls_back_the_batch_and_raises_if_sqlite_fails(cache_export, daily_market, monkeypatch, tmp_path):
    directory, manifest = cache_export
    now, _, _ = daily_market
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    cache = market_cache.MarketCache()
    cache.put("equibles_prices", "AAA", {"fixture": True})
    with closing(sqlite3.connect(cache.path)) as db:
        db.execute("""CREATE TRIGGER reject_bbb BEFORE INSERT ON market_cache
            WHEN NEW.source = 'chronos_bolt' AND NEW.subject = 'BBB'
            BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture write failure"):
        chronos_cache.merge_chronos_cache(directory)
    for symbol in manifest["symbols"]:
        assert cache.latest("chronos_bolt", symbol, chronos_cache.CHRONOS_REVISION, at=now[0]) is None
    assert cache.get("equibles_prices", "AAA") == {"fixture": True}


def test_cli_warms_public_symbols_and_skips_non_listings(daily_market, fake_model, capfd, tmp_path):
    from openinvest.cli import build_parser

    _, _, fetches = daily_market
    directory = tmp_path / "export"
    args = build_parser().parse_args([
        "research-cache", "warm", "--symbols", "AAA", "FUND:110020", "BBB",
        "--export-dir", str(directory),
    ])
    args.func(args)
    result = json.loads(capfd.readouterr().out)
    out = result["chronos_bolt"]
    assert out["AAA"]["status"] == out["BBB"]["status"] == "warmed"
    assert out["FUND:110020"] == {"status": "negative_cached", "reason": "no_daily_history"}
    assert result["export"]["row_count"] == 2 and result["export"]["symbols"] == ["AAA", "BBB"]
    assert (directory / "manifest.json").is_file()
    assert fetches == ["AAA", "BBB"] and len(fake_model) == 2


def test_cli_core50_warms_with_one_model_and_supports_export_and_merge(daily_market, fake_model, capfd, monkeypatch, tmp_path):
    from openinvest.cli import build_parser
    from openinvest.services import research_price_models

    loads = []
    model, daily_closes = research_price_models.PriceModels, chronos_cache._daily_closes

    def load_model(selected, *, device):
        loads.append(device)
        return model(selected, device=device)

    def load_daily(symbol):
        if symbol == "NVDA":
            raise ValueError("fixture history source failure")
        return daily_closes(symbol)

    monkeypatch.setattr(research_price_models, "PriceModels", load_model)
    monkeypatch.setattr(chronos_cache, "_daily_closes", load_daily)
    parser = build_parser()
    batch_dir, single_dir = tmp_path / "batch", tmp_path / "single"
    args = parser.parse_args(["research-cache", "warm", "--preset", "core50", "--device", "auto",
                              "--symbols", "nvda", "brk.b", "AAA", "--allow-partial", "--export-dir", str(batch_dir)])
    args.func(args)
    result = json.loads(capfd.readouterr().out)
    assert loads == ["auto"] and len(fake_model) == 50
    assert set(result["chronos_bolt"]) == {*chronos_cache.CORE_WARM_SYMBOLS, "AAA"}
    assert result["chronos_bolt"]["NVDA"] == {"status": "unavailable", "reason": "history_source_error"}
    assert result["export"]["row_count"] == 50 and "NVDA" not in result["export"]["symbols"]
    assert (batch_dir / "manifest.json").is_file()

    args = parser.parse_args(["research-cache", "export", "--out-dir", str(single_dir), "--symbols", "brk.b"])
    args.func(args)
    assert json.loads(capfd.readouterr().out)["symbols"] == ["BRK-B"]

    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "target"))
    args = parser.parse_args(["research-cache", "merge", str(single_dir), "--allowed-symbols", "brk.b"])
    args.func(args)
    assert json.loads(capfd.readouterr().out) == {
        "merged": 1, "skipped_stale": 0, "skipped_invalidated": 0, "total_rows": 1, "symbols": ["BRK-B"],
    }
    assert chronos_cache.lookup_chronos_risk("BRK.B").status == "hit"


@pytest.mark.parametrize(
    ("partial", "first_status", "second_status"),
    [
        (False, "unavailable", "warmed"),
        (True, "unavailable", "unavailable"),
        (False, "negative_cached", "negative_cached"),
        (True, "negative_cached", "negative_cached"),
        (True, "unavailable", "negative_cached"),
    ],
)
def test_cli_warm_fails_and_skips_export_when_partial_policy_disallows_it(
    monkeypatch, tmp_path, capfd, partial, first_status, second_status,
):
    from openinvest.cli import build_parser

    results = {"AAA": {"status": first_status}, "BBB": {"status": second_status}}

    def warm(symbols, *, device):
        assert symbols == ["AAA", "BBB"] and device == "cpu"
        return results

    monkeypatch.setattr(chronos_cache, "warm_chronos_cache", warm)
    directory = tmp_path / "export"
    argv = ["research-cache", "warm", "--symbols", "AAA", "BBB", "--export-dir", str(directory)]
    if partial:
        argv.append("--allow-partial")
    args = build_parser().parse_args(argv)
    with pytest.raises(SystemExit) as error:
        args.func(args)
    assert error.value.code == 1
    assert not directory.exists()
    assert json.loads(capfd.readouterr().out) == {"chronos_bolt": results}


def test_cli_warm_requires_symbols_or_preset(capfd):
    from openinvest.cli import build_parser

    args = build_parser().parse_args(["research-cache", "warm"])
    with pytest.raises(SystemExit) as error:
        args.func(args)
    assert error.value.code == 2
    message = capfd.readouterr().err
    assert "--symbols" in message and "--preset" in message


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
