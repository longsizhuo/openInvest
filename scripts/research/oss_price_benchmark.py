"""Replay the price model comparison on the sealed exchange and Taiwan Bank archives."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from contextlib import closing
import csv
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
from statistics import mean, median
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from openinvest.calc.alpha158 import alpha158
from openinvest.calc.cashflow import Posting
from openinvest.calc.regret_utility import HorizonUnavailable
from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.research_distribution import TRAINING_BARS
from openinvest.calc.research_evaluation import (
    HORIZONS, PRICE_MODELS, PRICE_OOS_START, forecast_calibration, price_window_audit,
)
from openinvest.calc.user_alpha import HorizonInputs, score_trajectory
from openinvest.services.research_price_models import PriceModels, compare_price_models, fit_lightgbm
from scripts.research.regret_bank import BANK, BASELINE, COVERAGE_SEAL, DENOMINATOR, OFFICIAL, _official_close
from scripts.research.regret_chronology import SNAPSHOT, SNAPSHOT_HASH
from scripts.research.regret_paired import INTRADAY_CAPTURE, PRICE_SOURCES, _verified, sealed_rates, sealed_thresholds
from scripts.research.regret_window import session_history


EXCHANGES = {"GC=F": ("America/New_York", time(17)), "510300.SS": ("Asia/Shanghai", time(15)),
             "NDQ.AX": ("Australia/Sydney", time(16, 15))}
EXCHANGE_START = "2017-01-01"
BANK_FIRST_PARTY_START = "2025-11-24T00:00:00+00:00"
WINDOWS = {"2025H2–2026": PRICE_OOS_START, "2026": "2026-01-01T00:00:00+00:00"}
FEE_SOURCE = Path("experiments/signal-eval/out/signals_per_asset.json")
GC_FEE_PER_OUNCE = (0.85 + 1.65 + 0.01) / 100  # IBKR fixed, non-member COMEX, 1 GC contract
PUBLISHED_RATES = {"510300.SS": 0.0005 + 0.00004, "NDQ.AX": 0.0012}  # IBKR Northbound ≥CNH30k, CommSec >AUD25k


def _exchange(db, symbol):
    zone, closing_time = EXCHANGES[symbol]
    rows = db.execute("""SELECT date, close, close_raw, high, low, volume, source FROM daily_prices
                         WHERE symbol=? AND date>=? AND date<? ORDER BY date""",
                      (symbol, EXCHANGE_START, INTRADAY_CAPTURE.isoformat()))
    prices, calendar = [], []
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day.weekday() >= 5:
            continue
        stamp = pd.Timestamp(datetime.combine(day, closing_time, ZoneInfo(zone))).tz_convert("UTC")
        calendar.append(stamp)
        # The futures series is already unadjusted. Use the raw ETF closes and
        # undo the archive's same-row adjustment on recorded high/low only.
        price = row["close"] if symbol == "GC=F" else row["close_raw"]
        if row["source"] not in PRICE_SOURCES or not row["volume"] or price is None:
            continue
        bar = {"closed_at": stamp, "available_at": stamp + pd.Timedelta(minutes=1),
               "close": price, "volume": row["volume"]}
        if (row["high"] is not None and row["low"] is not None
                and 0 < row["low"] <= row["close"] <= row["high"] and row["low"] < row["high"]):
            scale = price / row["close"]
            bar.update(high=row["high"] * scale, low=row["low"] * scale)
        prices.append(bar)
    return pd.DataFrame(prices), calendar


def _bank(root):
    baseline_file = "data/bot-cny-afterhours-archived.csv"
    baseline = json.loads((root / BASELINE / "audit.json").read_bytes())
    provenance = json.loads((root / OFFICIAL / "provenance.json").read_bytes())
    inputs = {
        BASELINE / baseline_file: baseline["archived_input_files_sha256"][baseline_file],
        OFFICIAL / "bot-cny-secondary-gap.csv": provenance["secondary_gap"]["sha256"],
        OFFICIAL / "bot-cny-official-afterhours.csv": provenance["official"]["sha256"],
    }
    prices = {}
    for path, checksum in inputs.items():
        for row in csv.DictReader(_verified(root / path, checksum).decode().splitlines()):
            if (row["market"], row["currency"], row["unit"]) != ("BOT_CNY_GOLD_PASSBOOK_AFTER", "CNY", "g"):
                raise ValueError(f"wrong bank product in {path}")
            closed = pd.Timestamp(_official_close(row["date"])).tz_convert("UTC")
            bid, ask = float(row["bid"]), float(row["ask"])
            prices[closed] = {"closed_at": closed, "available_at": closed, "close": (bid + ask) / 2,
                              "bid": bid, "ask": ask}
    coverage_path = DENOMINATOR / "availability-manifest.json"
    checksum = json.loads((root / COVERAGE_SEAL).read_bytes())["source_coverage"]["sha256"]
    coverage = json.loads(_verified(root / coverage_path, checksum))["days"]
    calendar = set(prices)
    calendar.update(pd.Timestamp(_official_close(row["date"])).tz_convert("UTC") for row in coverage)
    return pd.DataFrame(prices.values()).sort_values("closed_at"), sorted(calendar), {**inputs, coverage_path: checksum}


def _regret(symbol, bars, calendar, comparison, thresholds):
    execution = comparison.execution
    buy_rate, sell_rate = (Decimal(str(execution[f"{side}_fee_rate"])) for side in ("buy", "sell"))
    quoted = execution["basis"] == "quoted_spread_only"
    marks_by_stamp = {
        row.closed_at: Posting(symbol, "archived_completed_session", row.closed_at.to_pydatetime(),
                               Decimal(str(row.bid if quoted else row.close)), Decimal(str(row.ask if quoted else row.close)))
        for row in bars.itertuples(index=False)
    }
    marks = [marks_by_stamp.get(stamp) for stamp in calendar]
    history = session_history(symbol, [stamp.to_pydatetime() for stamp in calendar], marks, thresholds)
    scored, missing = [], []
    for row in comparison.scored["5d"]:
        q = bisect_right(calendar, row.origin) - 1
        entry = bisect_right(calendar, row.origin)
        quote = marks[q]
        try:
            audit = score_trajectory(
                marks[entry], marks[entry + 1:], opening_quantity=Decimal(1), tranche_quantity=Decimal("0.2"),
                buy_fee_rate=buy_rate, sell_fee_rate=sell_rate,
                horizon_inputs=HorizonInputs(row.origin.to_pydatetime(), quote, history),
            )
        except HorizonUnavailable as exc:
            missing.append((row.origin, str(exc)))
            continue
        if audit.missing:
            missing.append((row.origin, audit.missing))
            continue
        hurdle = float(audit.friction.break_even_return)
        actions = {name: "ADD" if forecast["p50"] > hurdle else "TRIM" if forecast["p50"] < -hurdle else "HOLD"
                   for name, forecast in row.forecasts.items() if name in PRICE_MODELS}
        scored.append((row.origin, audit, actions))
    return scored, missing


def _regret_summary(scored, missing, start):
    rows = [(result, actions) for origin, result, actions in scored if origin >= start]
    return {
        "n": len(rows), "missing": dict(Counter(reason for origin, reason in missing if origin >= start)),
        "h_short": dict(sorted(Counter(result.horizons.h_short for result, _ in rows).items())),
        "h_long": dict(sorted(Counter(result.horizons.h_long for result, _ in rows).items())),
        "models": {name: {
            "actions": dict(Counter(actions[name] for _, actions in rows)),
            **{field: float(mean(getattr(result.scores[actions[name]], field) for result, actions in rows))
               for field in ("loss_short", "miss_long", "utility")},
            "utility_minus_hold": float(mean(result.scores[actions[name]].utility - result.scores["HOLD"].utility
                                             for result, actions in rows)),
        } for name in PRICE_MODELS} if rows else {},
    }


def _published_fee_dsr(symbol, bars, comparison):
    if symbol == BANK:
        return {}
    close = bars.set_index("closed_at")["close"]

    def cash_return(row):
        if symbol == "GC=F":
            enter = close.at[row.entry]
            return (enter * (1 + row.executed_return) - GC_FEE_PER_OUNCE) / (enter + GC_FEE_PER_OUNCE) - 1
        rate = PUBLISHED_RATES[symbol]
        return (1 + row.executed_return) * (1 - rate) / (1 + rate) - 1

    results = {}
    for label, start in WINDOWS.items():
        cutoff = pd.Timestamp(start)
        results[label] = {}
        for h in HORIZONS:
            rows = [row._replace(net_return=cash_return(row)) for row in comparison.scored[h] if row.origin >= cutoff]
            audit = price_window_audit(rows, comparison.latest[h], sum(t >= cutoff for t in comparison.eligible[h]),
                                       costs_known=True)
            results[label][h] = {name: audit["statistics"]["trials"][name]["dsr"] for name in PRICE_MODELS}
    return results


def _alpha_training_diagnostic(symbol, bars, comparison, thresholds):
    # The fit and its 5d labels end before the shared holdout. Resubstitution
    # measures fit capacity only. The matched OOS metrics use terminal labels too.
    tape = bars.loc[bars["available_at"] < pd.Timestamp(PRICE_OOS_START)].tail(TRAINING_BARS).set_index("closed_at")
    frame = compute_regime_return_frame(tape[["close"]].rename(columns={"close": "Close"}), symbol,
                                        windows=("5d",), regime_thresholds=thresholds)
    y = frame["fwd_5d"].iloc[60:].dropna()
    x = alpha158(tape).loc[y.index].dropna(axis=1, how="all")
    quantiles, direction, ranker = fit_lightgbm(x, y)
    predictions = np.maximum(np.sort([model.predict(x) for model in quantiles], axis=0), -1)
    calibration = forecast_calibration(y.to_numpy(), (dict(zip(("p10", "p50", "p90", "p_below"), row)) for row in
                                                       np.vstack((predictions, direction.predict_proba(x)[:, 1])).T))
    in_sample = {**calibration, "n": len(y), "terminal_rank_ic": float(spearmanr(ranker.predict(x), y).statistic)}
    results = {}
    for label, start in WINDOWS.items():
        rows = [row for row in comparison.scored["5d"] if row.origin >= pd.Timestamp(start)]
        results[label] = float(spearmanr([row.forecasts["alpha158_lgbm"]["rank_score"] for row in rows],
                                        [row.terminal_return for row in rows]).statistic)
    return {"training": in_sample, "oos_terminal_rank_ic": results}


def run(root, symbols):
    path = (root / SNAPSHOT).resolve()
    with path.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != SNAPSHOT_HASH:
            raise ValueError(f"archive checksum mismatch: {path}")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        assets = {symbol: _exchange(db, symbol) for symbol in symbols if symbol in EXCHANGES}
    bank_hashes = {}
    if BANK in symbols:
        bank, calendar, bank_hashes = _bank(root)
        assets[BANK] = bank, calendar
    rates = sealed_rates(root, FEE_SOURCE)
    thresholds = sealed_thresholds(root)
    models = PriceModels(PRICE_MODELS)
    data = {"model_provenance": models.provenance, "regime_thresholds": thresholds,
            "data_sha256": {str(SNAPSHOT): SNAPSHOT_HASH, **{str(path): checksum for path, checksum in bank_hashes.items()}},
            "assets": {}}
    for symbol, (bars, calendar) in assets.items():
        print(f"{symbol}: {len(bars)} archived observations", flush=True)
        bank = symbol == BANK
        execution = {"buy_fee_rate": float(0 if bank else rates[symbol]),
                     "sell_fee_rate": float(0 if bank else rates[symbol]),
                     "basis": "quoted_spread_only" if bank else "close_fee_schedule",
                     "source": "Bank of Taiwan native archived bid/ask" if bank else str(FEE_SOURCE)}
        comparison = compare_price_models(
            models, symbol, bars, as_of=bars["available_at"].max(),
            start_at=pd.Timestamp(BANK_FIRST_PARTY_START if bank else PRICE_OOS_START), thresholds=thresholds,
            periods_per_year=252, execution=execution,
        )
        regret, missing = _regret(symbol, bars, calendar, comparison, thresholds)
        data["assets"][symbol] = {
            "bars_n": len(bars), "first_close": bars["closed_at"].min().isoformat(),
            "last_close": bars["closed_at"].max().isoformat(),
            "observed_factor_columns": int(alpha158(bars.tail(TRAINING_BARS)).notna().any().sum()),
            "windows": {label: comparison.audit(since=start) for label, start in WINDOWS.items()},
            "regret": {label: _regret_summary(regret, missing, pd.Timestamp(start)) for label, start in WINDOWS.items()},
            "published_fee_dsr": _published_fee_dsr(symbol, bars, comparison),
            "alpha158_fit_diagnostic": _alpha_training_diagnostic(symbol, bars, comparison, thresholds),
            "mean_net_passive_return": {
                label: {h: mean(r.net_return for r in comparison.scored[h] if r.origin >= pd.Timestamp(start))
                        for h in HORIZONS}
                for label, start in WINDOWS.items()
            },
            "chronos_steps": {h: median(row.forecasts["chronos_bolt"]["session_step"] for row in comparison.scored[h])
                              for h in HORIZONS},
        }
        print(f"{symbol}: " + ", ".join(f"{h} {len(rows)}" for h, rows in comparison.scored.items()), flush=True)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="sealed research-runs directory")
    parser.add_argument("--out", required=True, type=Path, help="output JSON with aggregate metrics")
    parser.add_argument("--symbol", action="append", choices=[*EXCHANGES, BANK], help="limit replay to this asset")
    args = parser.parse_args()
    result = run(args.root, args.symbol or [*EXCHANGES, BANK])
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
