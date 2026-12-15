"""Offline acceptance for the expanded multi-market price benchmark."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import os
import sqlite3

import numpy as np
import pandas as pd
import pytest

from openinvest.calc.research_distribution import TRAINING_LABELS
from openinvest.calc.research_evaluation import HORIZONS, PRICE_MODELS, PRICE_OOS_START, SIGNAL_FAMILIES
from openinvest.calc.symbols import is_market_listing
from scripts.colab import dispatch
from scripts.research import oss_price_benchmark_expanded as benchmark


FULL_WINDOW = "2025H2–2026"
MODEL_NAMES = ("unconditional", *PRICE_MODELS)
STEPS = {"5d": 4, "20d": 14, "60d": 43}
PROBABILITIES = {
    "AAPL": (0.125, 0.125, 0.25, 0.375, 0.5),
    "SPY": (0.5, 0.125, 0.25, 0.5, 0.625),
    "GC=F": (0.5, 0.375, 0.25, 0.125, 0.5),
    "0700.HK": (0.5, 0.0, 0.25, 0.375, np.float32(np.nan)),
    "510300.SS": (0.5, 0.375, 0.125, 0.25, 0.5),
    "NDQ.AX": (0.5, 0.375, 0.5, 0.25, 0.125),
}
CREATE_PRICES = """CREATE TABLE daily_prices (
    symbol TEXT, date TEXT, close REAL, source TEXT, high REAL, low REAL, volume REAL, close_raw REAL,
    PRIMARY KEY (symbol, date)
)"""
INSERT_PRICE = "INSERT INTO daily_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
CREATE_VERSIONS = """CREATE TABLE daily_price_versions (
    id INTEGER PRIMARY KEY, symbol TEXT, date TEXT, observed_at TEXT NOT NULL,
    close REAL, source TEXT, high REAL, low REAL, volume REAL, close_raw REAL
)"""
INVALID_SYMBOL_MESSAGE = "Invalid market symbol format detected in benchmark database or arguments."


def _prices(symbol, days):
    sources = ("yfinance", "yfinance_backfill", "yfinance_max")
    for i, day in enumerate(days):
        close = 100 + i
        low, high, raw = close - 4, close + 4, close * 2
        if symbol == "0700.HK" or (symbol == "AAPL" and i in (0, 180)):
            raw = None
        if symbol == "AAPL" and i == 2:
            high = close - 1
        if symbol == "AAPL" and i == 3:
            low = high = close
        yield symbol, day.date().isoformat(), close, sources[i % len(sources)], high, low, 1000 + i, raw


@pytest.fixture
def price_db(tmp_path):
    db = tmp_path / "price #%.sqlite"
    days = pd.bdate_range("2024-01-02", "2026-03-13")
    oos_start = pd.Timestamp(PRICE_OOS_START).tz_localize(None)
    before = days[days < oos_start]
    after = days[days >= oos_start]
    dates_by_symbol = dict.fromkeys(PROBABILITIES, days)
    dates_by_symbol.update({
        "NDQ.AX": days[days <= "2025-10-31"],
        "MSFT": before[:12],
        "LATE.HK": before[-(TRAINING_LABELS - 1):].append(after),
        "THIN.SZ": before.append(pd.to_datetime(["2025-07-01", "2025-07-07", "2025-07-08"])),
        "STALE": before,
        "NOFIT.SZ": days[days <= "2025-10-31"],
    })
    excluded = [
        ("2016-12-30", 50, "yfinance", 100),
        ("2023-12-18", 50, "yfinance", 0),
        ("2023-12-19", 50, "yfinance", -100),
        ("2023-12-20", 50, "yfinance", float("inf")),
        ("2023-12-21", 50, "other_feed", 100),
        ("2023-12-22", float("inf"), "yfinance", 100),
        ("2023-12-26", 0, "yfinance", 100),
        ("2023-12-30", 50, "yfinance", 100),
        ("2099-01-01", 50, "yfinance", 100),
    ]
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(CREATE_PRICES)
        for symbol, calendar in dates_by_symbol.items():
            connection.executemany(INSERT_PRICE, _prices(symbol, calendar))
        connection.executemany(INSERT_PRICE, [
            ("AAPL", day, close, source, 55, 45, volume, 100) for day, close, source, volume in excluded
        ])
    return db, dates_by_symbol


@pytest.fixture
def model_loads(monkeypatch):
    models = []

    class StubPriceModels:
        def __init__(self, selected, *, device):
            self.selected = tuple(selected)
            self.device = device
            self.histories = {}
            self.provenance = {"chronos_bolt": {"device": device, "fixture": (
                float("nan"), {"bounds": [float("inf"), np.float32(-np.inf), np.float32(0.5)]},
            )}}
            models.append(self)

        def forecast(self, symbol, visible, horizons, *, thresholds, periods_per_year):
            assert len(visible) >= TRAINING_LABELS
            assert periods_per_year == 252 and "trend_spread_atr_ratio" in thresholds
            assert visible["available_at"].iat[-1] == visible.index[-1] + timedelta(minutes=1)
            self.histories[symbol] = visible
            probabilities = PROBABILITIES.get(symbol, (0.5,) * len(MODEL_NAMES))
            predictions = {h: {
                name: {"n": len(visible), "effective_n": 30, "p10": -0.5, "p50": 0.0, "p90": 0.5,
                       "p_below": probability, "rank_score": 0.5, "session_step": STEPS[h]}
                for name, probability in zip(MODEL_NAMES, probabilities, strict=True)
            } for h in horizons}
            if symbol == "NOFIT.SZ":
                for forecast in predictions.values():
                    forecast["alpha158_lgbm"] = None
            return "neutral", predictions, pd.Series(dict.fromkeys(SIGNAL_FAMILIES, 0.5))

    monkeypatch.setattr(benchmark, "PriceModels", StubPriceModels)
    return models


def test_benchmark_expanded_walks_markets_and_skips_unusable_histories(price_db, model_loads, capsys):
    db, dates_by_symbol = price_db
    result = benchmark.run_benchmark(db, device="cuda", min_bars=200, fee_rate=0.001)

    model, = model_loads
    assert (model.selected, model.device) == (PRICE_MODELS, "cuda")
    provenance = result["provenance"]
    assert provenance["device_requested"] == "cuda" and provenance["fee_rate"] == 0.001
    assert provenance["vintage_source"] == "daily_prices_snapshot_only"
    assert provenance["oos_start"] == provenance["windows"][FULL_WINDOW] == PRICE_OOS_START
    assert provenance["windows"]["2026"] == "2026-01-01T00:00:00+00:00"
    assert pd.Timestamp(provenance["generated_at_utc"]).utcoffset() == timedelta(0)
    assert provenance["model_provenance"]["chronos_bolt"]["fixture"] == [None, {"bounds": [None, None, 0.5]}]

    assets = result["assets"]
    assert list(assets) == sorted(PROBABILITIES)
    expected = {
        "AAPL": ("US_EQUITY", "mixed", "21:00:00"),
        "SPY": ("ETF", "close_raw", "21:00:00"),
        "GC=F": ("METALS_COMMODITIES", "adjusted_close", "22:00:00"),
        "0700.HK": ("HK", "adjusted_close", "08:00:00"),
        "510300.SS": ("A_SHARE", "close_raw", "07:00:00"),
        "NDQ.AX": ("AU", "close_raw", "05:15:00"),
    }
    for symbol, asset in assets.items():
        group, basis, first_clock = expected[symbol]
        assert (asset["market_group"], asset["price_basis"]) == (group, basis)
        assert asset["first_close"] == f"2024-01-02T{first_clock}+00:00"
        assert asset["bars_n"] == len(dates_by_symbol[symbol])
        assert 75 < asset["observed_factor_columns"] < 158
        assert asset["elapsed_s"] >= 0
        assert asset["chronos_steps"] == STEPS
        audit = asset["windows"][FULL_WINDOW]
        assert audit["execution"]["basis"] == "close_fee_schedule"
        assert audit["execution"]["buy_fee_rate"] == audit["execution"]["sell_fee_rate"] == 0.001
        sample = audit["windows"]["5d"]["sample"]
        assert sample["n"] == sample["eligible_n"] > 0
        assert pd.Timestamp(sample["first_origin"]) >= pd.Timestamp(PRICE_OOS_START)
    assert assets["AAPL"]["last_close"] == "2026-03-13T20:00:00+00:00"
    aapl = model.histories["AAPL"]
    assert aapl.iloc[0][["close", "low", "high"]].tolist() == [100, 96, 104]
    assert aapl.iloc[1][["close", "low", "high"]].tolist() == [202, 194, 210]
    assert aapl.iloc[2][["low", "high"]].isna().all()
    assert aapl.iloc[3][["close", "low", "high"]].tolist() == [206, 206, 206]
    assert model.histories["GC=F"]["close"].iat[0] == 100

    skipped = result["skipped"]
    assert set(skipped) == {"MSFT", "LATE.HK", "THIN.SZ", "STALE", "NOFIT.SZ"}
    assert (skipped["MSFT"]["reason"], skipped["MSFT"]["bars_n"]) == ("insufficient_bars", 12)
    assert skipped["LATE.HK"]["reason"] == "insufficient_pre_oos_bars"
    assert skipped["LATE.HK"]["pre_oos_bars_n"] == TRAINING_LABELS - 1
    assert skipped["THIN.SZ"]["reason"] == skipped["STALE"]["reason"] == "no_eligible_oos_samples"
    assert skipped["THIN.SZ"]["market_group"] == "A_SHARE" and skipped["THIN.SZ"]["oos_bars_n"] == 3
    assert skipped["STALE"]["oos_bars_n"] == 0
    assert skipped["NOFIT.SZ"]["reason"] == "no_scored_oos_samples" and skipped["NOFIT.SZ"]["eligible_n"]["5d"] > 0
    assert set(model.histories) == {*assets, "NOFIT.SZ"}
    progress = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in progress] == sorted(dates_by_symbol)
    assert all(" bars" in line and line.endswith("s)") for line in progress)

    summaries = result["summaries"]
    assert list(summaries) == ["overall", "US_EQUITY", "ETF", "METALS_COMMODITIES", "HK", "A_SHARE", "AU"]
    for group in summaries.values():
        assert list(group) == [FULL_WINDOW, "2026"]
        assert list(group[FULL_WINDOW]) == list(HORIZONS)
    overall = summaries["overall"][FULL_WINDOW]["5d"]
    assert (overall["asset_count"], overall["paired_brier_n"]) == (6, 5)
    assert [overall["models"][name]["lowest_brier_wins"] for name in MODEL_NAMES] == [1, 2, 1, 1, 1]
    baseline = overall["models"]["unconditional"]
    assert baseline["n_valid"] == 6
    assert baseline["mean_brier"] == pytest.approx((0.125**2 + 5 * 0.5**2) / 6)
    assert baseline["mean_coverage"] == 1.0 and baseline["mean_dsr"] is None
    pinballs = [asset["windows"][FULL_WINDOW]["windows"]["5d"]["models"]["unconditional"]["calibration"]["pinball_loss"]
                for asset in assets.values()]
    assert baseline["mean_pinball"] == pytest.approx(sum(pinballs) / 6)
    assert overall["models"]["alpha158_lgbm"]["n_valid"] == 5
    assert overall["models"]["alpha158_lgbm"]["mean_coverage"] == 1.0
    for group, name in (("US_EQUITY", "unconditional"), ("ETF", "internal_calibrated_regime"),
                        ("METALS_COMMODITIES", "chronos_bolt"), ("A_SHARE", "sklearn_quantile"), ("AU", "alpha158_lgbm")):
        summary = summaries[group][FULL_WINDOW]["5d"]
        assert summary["asset_count"] == summary["paired_brier_n"] == 1
        assert summary["models"][name]["lowest_brier_wins"] == 1
    hk = summaries["HK"][FULL_WINDOW]["5d"]
    assert (hk["asset_count"], hk["paired_brier_n"]) == (1, 0)
    assert hk["models"]["internal_calibrated_regime"]["mean_brier"] == 0.0
    assert hk["models"]["internal_calibrated_regime"]["lowest_brier_wins"] == 0
    assert hk["models"]["alpha158_lgbm"]["mean_brier"] is None
    assert summaries["overall"]["2026"]["5d"]["asset_count"] == 5
    empty = summaries["overall"]["2026"]["60d"]
    assert empty["asset_count"] == empty["paired_brier_n"] == 0
    assert empty["models"]["unconditional"]["mean_brier"] is None


@pytest.mark.parametrize(("version_symbol", "competing_observed_at", "first_price"), [
    ("AAPL", "2025-07-01T19:58:00+00:00", 100),
    ("aapl", "2025-07-01T19:59:00+00:00", 80),
], ids=["newer-observation-with-lower-id", "same-observation-with-higher-id"])
def test_benchmark_exposes_price_revisions_only_after_they_are_observed(
    tmp_path, model_loads, monkeypatch, version_symbol, competing_observed_at, first_price,
):
    db = tmp_path / "vintages.sqlite"
    days = pd.bdate_range("2024-12-02", "2026-05-15")
    july_close = pd.Timestamp("2025-07-01T20:00:00Z")
    first_available = july_close + timedelta(minutes=1)
    revised_at = pd.Timestamp("2026-04-01T00:00:00Z")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(CREATE_PRICES)
        connection.execute(CREATE_VERSIONS)
        connection.executemany(INSERT_PRICE, _prices("AAPL", days))
        connection.execute(
            "UPDATE daily_prices SET close=90, close_raw=NULL WHERE symbol='AAPL' AND date='2025-07-01'"
        )
        connection.executemany(
            """INSERT INTO daily_price_versions (symbol, date, observed_at, close, source, high, low, volume)
               VALUES (?, '2025-07-01', ?, ?, 'yfinance', ?, ?, 1000)""",
            [
                (version_symbol, "2025-07-01T15:59:00-04:00", 100, 104, 96),
                (version_symbol, competing_observed_at, 80, 84, 76),
                (version_symbol, "2026-04-01T09:00:00+09:00", 90, 94, 86),
            ],
        )

    forecast = benchmark.PriceModels.forecast
    seen = []

    def record_forecast(self, symbol, visible, horizons, **options):
        origin = visible["available_at"].iat[-1]
        vintage = visible.loc[july_close]
        seen.append((origin, vintage["close"], vintage["available_at"]))
        return forecast(self, symbol, visible, horizons, **options)

    monkeypatch.setattr(benchmark.PriceModels, "forecast", record_forecast)
    result = benchmark.run_benchmark(db, min_bars=len(days))

    assert {(price, available) for origin, price, available in seen if origin < revised_at} == {
        (first_price, first_available),
    }
    assert {(price, available) for origin, price, available in seen if origin >= revised_at} == {(90, revised_at)}
    assert result["provenance"]["vintage_source"] == "daily_price_versions+daily_prices"
    asset = result["assets"]["AAPL"]
    assert asset["bars_n"] == len(days)
    sample = asset["windows"][FULL_WINDOW]["windows"]["5d"]["sample"]
    assert pd.Timestamp(sample["first_origin"]) == first_available
    legacy_close = pd.Timestamp("2025-06-30T20:00:00Z")
    assert model_loads[0].histories["AAPL"].at[legacy_close, "available_at"] == legacy_close + timedelta(minutes=1)


@pytest.mark.parametrize("requested", [[], ["--symbols", "AAPL"]], ids=["all-symbols", "selected-symbols"])
def test_cli_rejects_invalid_database_symbol_without_emitting_it(tmp_path, capsys, requested):
    db = tmp_path / "invalid-symbol.sqlite"
    out = tmp_path / "benchmark.json"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(CREATE_PRICES)
        connection.executemany(INSERT_PRICE, [
            (symbol, "2024-01-02", 100, "yfinance", 104, 96, 1000, None)
            for symbol in ("AAPL", "leak@example.com")
        ])

    with pytest.raises(ValueError) as error:
        benchmark.main(["--db", str(db), "--out", str(out), *requested])

    assert str(error.value) == INVALID_SYMBOL_MESSAGE
    assert capsys.readouterr() == ("", "")
    assert not out.exists()


@pytest.mark.parametrize(
    "symbol_args", [
        ["--symbols", "leak@example.com"],
        ["--symbols", "data/AAPL"],
        ["--symbols", "BRK B"],
        ["--symbols", " AAPL"],
        ["--symbols", "ſPY"],
        ["--symbols", "-leak@example.com"],
        ["--symbols", "--d=leak@example.com"],
        ["--symbols", "leak@example.com", "--symbols", "AAPL"],
        ["--symbols", "GC==F"],
    ],
    ids=["email", "path", "internal-space", "leading-space", "non-ascii", "option-shaped",
         "option-prefix", "repeated-option", "multiple-equals"],
)
def test_cli_rejects_invalid_requested_symbol_without_emitting_it(tmp_path, capsys, symbol_args):
    db = tmp_path / "unused.sqlite"
    out = tmp_path / "benchmark.json"

    with pytest.raises(ValueError) as error:
        benchmark.main(["--db", str(db), "--out", str(out), *symbol_args])

    assert str(error.value) == INVALID_SYMBOL_MESSAGE
    assert capsys.readouterr() == ("", "")
    assert not out.exists()


def test_overlong_listing_is_rejected_without_echo(tmp_path, capsys):
    symbol = "A" * 54
    assert is_market_listing(symbol[:32])
    assert not is_market_listing(symbol[:33])
    assert not is_market_listing(symbol)

    with pytest.raises(ValueError) as error:
        benchmark.run_benchmark(tmp_path / "unused.sqlite", [symbol])
    assert str(error.value) == INVALID_SYMBOL_MESSAGE
    assert capsys.readouterr() == ("", "")

    assert dispatch.main([
        "run", "oss-price-benchmark-expanded", "--dry-run", "--sha", "main",
        "--ledger-path", str(tmp_path / "ledger.json"), "--", "--symbols", symbol,
    ]) == 1
    assert capsys.readouterr() == ("", "Colab dispatch failed: Invalid market symbol format in benchmark arguments.\n")


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"], ids=["db", "wal", "shm", "journal"])
def test_cli_rejects_output_over_database_or_sidecar(tmp_path, capsys, suffix):
    db = tmp_path / "prices.sqlite"
    wal = db.with_name(db.name + "-wal")
    shm = db.with_name(db.name + "-shm")
    journal = db.with_name(db.name + "-journal")
    out = db.with_name(db.name + suffix)
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute(CREATE_PRICES)
        writer.execute(INSERT_PRICE, ("GLD", "2024-01-02", 100, "yfinance", 104, 96, 1000, None))
        writer.commit()
        journal.write_bytes(b"rollback journal fixture")
        before = {path: path.read_bytes() for path in (db, wal, shm, journal)}
        assert before[wal]

        with pytest.raises(SystemExit) as error:
            benchmark.main(["--db", str(db), "--out", str(out)])

        assert error.value.code == 2
        assert "--out must not overwrite the database or its sidecar files" in capsys.readouterr().err
        assert {path: path.read_bytes() for path in before} == before


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks may require administrator rights.")
@pytest.mark.parametrize("sidecar_location", ["canonical", "alias"])
def test_cli_rejects_output_matching_a_resolved_sidecar(tmp_path, capsys, sidecar_location):
    db = tmp_path / "prices.sqlite"
    db.write_bytes(b"database fixture")
    db_alias = tmp_path / "alias.sqlite"
    db_alias.symlink_to(db)
    sidecar_db = db if sidecar_location == "canonical" else db_alias
    wal = sidecar_db.with_name(sidecar_db.name + "-wal")
    wal_bytes = b"WAL fixture"
    out = tmp_path / "wal-target"
    out.write_bytes(wal_bytes)
    wal.symlink_to(out)

    with pytest.raises(SystemExit) as error:
        benchmark.main(["--db", str(db_alias), "--out", str(out)])

    assert error.value.code == 2
    assert "--out must not overwrite the database or its sidecar files" in capsys.readouterr().err
    assert out.read_bytes() == wal_bytes
    assert wal.is_symlink()


def test_cli_writes_lf_and_strict_json_atomically(price_db, model_loads, tmp_path):
    db, _ = price_db
    original = db.read_bytes()
    out = tmp_path / "nested" / "benchmark.json"
    benchmark.main(["--db", str(db), "--out", str(out), "--symbols", "AAPL", "aapl", "missing", "MISSING"])

    raw = out.read_bytes()
    assert raw.endswith(b"\n") and b"\r" not in raw and FULL_WINDOW.encode("utf-8") in raw

    def reject_constant(token):
        pytest.fail(f"Non-JSON number emitted: {token}")

    report = json.loads(raw, parse_constant=reject_constant)
    assert list(report["assets"]) == ["AAPL"]
    assert list(report["skipped"]) == ["MISSING"]
    assert report["skipped"]["MISSING"]["bars_n"] == 0
    assert report["provenance"]["model_provenance"]["chronos_bolt"]["fixture"] == [None, {"bounds": [None, None, 0.5]}]
    assert model_loads[0].device == report["provenance"]["device_requested"] == "auto"
    assert report["provenance"]["fee_rate"] == 0.0005
    assert db.read_bytes() == original

    with pytest.raises(ValueError, match="Out of range float"):
        benchmark._write_result(out, {"bad": float("nan")})
    assert out.read_bytes() == raw
    assert list(out.parent.iterdir()) == [out]


def test_cli_lowercase_symbol_matches_uppercase_report(price_db, model_loads, monkeypatch, tmp_path):
    db, _ = price_db

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 1, tzinfo=tz)

    monkeypatch.setattr(benchmark, "datetime", FixedDatetime)
    monkeypatch.setattr(benchmark, "perf_counter", lambda: 0.0)
    lowercase = tmp_path / "lowercase.json"
    uppercase = tmp_path / "uppercase.json"
    benchmark.main(["--db", str(db), "--out", str(lowercase), "--symbols", "aapl"])
    benchmark.main(["--db", str(db), "--out", str(uppercase), "--symbols", "AAPL"])

    report = lowercase.read_bytes()
    assert list(json.loads(report)["assets"]) == ["AAPL"]
    assert report == uppercase.read_bytes()


@pytest.mark.parametrize(("journal_mode", "suffix"), [("delete", "-journal"), ("wal", "-wal")])
def test_read_only_reader_sees_only_committed_prices(tmp_path, model_loads, monkeypatch, journal_mode, suffix):
    db = tmp_path / "prices.sqlite"
    sidecar = db.with_name(db.name + suffix)
    price_rows = benchmark._price_rows
    seen_closes = []

    def record_prices(reader, symbols, has_versions):
        assert reader.in_transaction
        rows = price_rows(reader, symbols, has_versions)
        seen_closes.extend(row["close"] for row in rows)
        return rows

    monkeypatch.setattr(benchmark, "_price_rows", record_prices)
    with closing(sqlite3.connect(db)) as setup:
        assert setup.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode
        setup.execute(CREATE_PRICES)
        setup.execute(INSERT_PRICE, ("GLD", "2024-01-02", 10, "yfinance", None, None, 1000, None))
        setup.commit()
        if journal_mode == "wal":
            assert sidecar.stat().st_size > 0
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                writer.execute("UPDATE daily_prices SET close = 20")
                assert writer.execute("SELECT close FROM daily_prices").fetchone() == (20,)
                assert sidecar.stat().st_size > 0
                result = benchmark.run_benchmark(db)
            finally:
                writer.rollback()
            assert writer.execute("SELECT close FROM daily_prices").fetchone() == (10,)

    assert seen_closes == [10]
    assert result["skipped"]["GLD"]["bars_n"] == 1
    assert result["skipped"]["GLD"]["market_group"] == "METALS_COMMODITIES"
    assert not model_loads


def test_reader_propagates_open_failure(tmp_path, monkeypatch):
    db = tmp_path / "prices.sqlite"
    opened = []
    failure = sqlite3.OperationalError("reader open failed")

    def fail_connect(database, *, uri):
        opened.append((database, uri))
        raise failure

    monkeypatch.setattr(benchmark.sqlite3, "connect", fail_connect)
    with pytest.raises(sqlite3.OperationalError) as error, benchmark._open_prices(db):
        pytest.fail("Reader opened after SQLite reported a failure")

    assert error.value is failure
    assert opened == [(db.resolve().as_uri() + "?mode=ro", True)]
