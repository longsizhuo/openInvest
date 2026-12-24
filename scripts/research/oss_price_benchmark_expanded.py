"""Walk forward across markets using a read-only daily-price snapshot."""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
import json
from math import isfinite
from pathlib import Path
import sqlite3
from statistics import mean, median
from tempfile import TemporaryDirectory
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from openinvest.calc.alpha158 import alpha158
from openinvest.calc.research_distribution import TRAINING_BARS, TRAINING_LABELS
from openinvest.calc.research_evaluation import HORIZONS, PRICE_MODELS, PRICE_OOS_START, bars_as_of
from openinvest.calc.symbols import is_market_listing
from openinvest.core.config import load_config
from openinvest.services.research_price_models import PriceModels, compare_price_models
from openinvest.utils.oslock import replace


ETF_SYMBOLS = {"SPY", "QQQ", "IWM", "DIA", "VTI", "SCHD", "VEA", "VWO", "TLT", "IEF", "HYG", "SMH"}
COMMODITY_SYMBOLS = {"GC=F", "GLD", "SI=F", "SLV", "CL=F", "USO"}
MARKET_GROUPS = ("overall", "US_EQUITY", "ETF", "METALS_COMMODITIES", "HK", "A_SHARE", "AU")
EXCHANGE_CLOSES = {
    "HK": ("Asia/Hong_Kong", time(16)),
    "A_SHARE": ("Asia/Shanghai", time(15)),
    "AU": ("Australia/Sydney", time(16, 15)),
}
US_CLOSE = ("America/New_York", time(16))
FUTURES_CLOSE = ("America/New_York", time(17))
WINDOWS = {"2025H2–2026": PRICE_OOS_START, "2026": "2026-01-01T00:00:00+00:00"}
SUMMARY_MODELS = ("unconditional", *PRICE_MODELS)
SUMMARY_METRICS = ("brier", "coverage", "pinball", "dsr")
_INVALID_SYMBOL_MESSAGE = "Invalid market symbol format detected in benchmark database or arguments."


def _validated_ticker(symbol: str) -> str:
    if is_market_listing(symbol):
        return symbol.upper()
    raise ValueError(_INVALID_SYMBOL_MESSAGE)


def _market_group(symbol: str) -> str:
    if symbol in COMMODITY_SYMBOLS or symbol.endswith("=F"):
        return "METALS_COMMODITIES"
    if symbol in ETF_SYMBOLS:
        return "ETF"
    if symbol.endswith(".HK"):
        return "HK"
    if symbol.endswith((".SS", ".SZ")):
        return "A_SHARE"
    if symbol.endswith(".AX"):
        return "AU"
    return "US_EQUITY"


@contextmanager
def _open_prices(path: Path) -> Iterator[sqlite3.Connection]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        yield db


def _price_rows(connection: sqlite3.Connection, symbols: Sequence[str], has_versions: bool) -> list[sqlite3.Row]:
    if not symbols:
        return []
    params = {f"symbol_{index}": symbol for index, symbol in enumerate(symbols)}
    placeholders = ", ".join(f":{name}" for name in params)
    query = f"""SELECT date, close, close_raw, high, low, volume, NULL AS observed_at, NULL AS id
                FROM daily_prices AS p WHERE symbol IN ({placeholders}) AND date >= '2017-01-01'
                  AND source IN ('yfinance', 'yfinance_backfill', 'yfinance_max')"""
    if has_versions:
        # A version under any stored spelling supersedes the snapshot for that date.
        query += f"""
                  AND NOT EXISTS (
                      SELECT 1 FROM daily_price_versions AS v
                      WHERE v.symbol IN ({placeholders}) AND v.date = p.date
                  )
                UNION ALL
                SELECT date, close, close_raw, high, low, volume, observed_at, id
                FROM daily_price_versions WHERE symbol IN ({placeholders}) AND date >= '2017-01-01'"""
    return connection.execute(query + " ORDER BY date, id", params).fetchall()


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and isfinite(value) and value > 0


def _bar_frame(rows: Iterable[sqlite3.Row], market_group: str, futures: bool, as_of: datetime) -> pd.DataFrame:
    zone_name, close_time = FUTURES_CLOSE if futures else EXCHANGE_CLOSES.get(market_group, US_CLOSE)
    zone = ZoneInfo(zone_name)
    bars = []
    for row in rows:
        close, volume = row["close"], row["volume"]
        if not _positive(close) or not _positive(volume):
            continue
        try:
            day = date.fromisoformat(row["date"])
        except (TypeError, ValueError):
            continue
        if day.weekday() >= 5 or day.isoformat() != row["date"]:
            continue
        closed = datetime.combine(day, close_time, zone).astimezone(UTC)
        available = closed + timedelta(minutes=1)
        observed, row_id = available, row["id"]
        if row_id is not None:
            try:
                observed = datetime.fromisoformat(row["observed_at"])
                observed = observed.astimezone(UTC) if observed.tzinfo else observed.replace(tzinfo=UTC)
            except (TypeError, ValueError, OverflowError):
                # A version needs a known observation time to enter the tape.
                continue
            available = max(available, observed)
        if available > as_of:
            continue

        raw = row["close_raw"]
        use_raw = not futures and _positive(raw)
        price = raw if use_raw else close
        bar = {"closed_at": closed, "available_at": available, "close": price,
               "volume": volume, "uses_close_raw": use_raw,
               "observed": observed, "row_id": -1 if row_id is None else row_id}
        low, high = row["low"], row["high"]
        if _positive(low) and _positive(high) and low <= close <= high:
            scaled_low, scaled_high = price * (low / close), price * (high / close)
            if _positive(scaled_low) and _positive(scaled_high):
                bar.update(low=scaled_low, high=scaled_high)
        bars.append(bar)

    columns = ("closed_at", "available_at", "close", "high", "low", "volume", "uses_close_raw")
    # Pre-availability revisions may share a cutoff even when their observation times differ.
    return (
        pd.DataFrame(bars, columns=(*columns, "observed", "row_id"))
        .sort_values(["closed_at", "available_at", "observed", "row_id"], kind="mergesort")
        .drop_duplicates(["closed_at", "available_at"], keep="last")
        .drop(columns=["observed", "row_id"])
    )


def _has_oos_sample(closes: pd.Series) -> bool:
    if len(closes) < 3:
        return False
    days = pd.DatetimeIndex(closes).normalize()
    entry_gap = days[1:-1] - days[:-2]
    remaining = days[-1] - days[:-2]
    # At least one next-session entry must precede a mature horizon endpoint.
    for horizon in HORIZONS:
        span = pd.Timedelta(horizon)
        if ((entry_gap < span) & (span <= remaining)).any():
            return True
    return False


def _summarize_horizon(audits: Iterable[dict]) -> dict:
    """Count scored assets, average finite asset metrics, and credit tied paired wins."""
    values = {name: {metric: [] for metric in SUMMARY_METRICS} for name in SUMMARY_MODELS}
    wins = dict.fromkeys(SUMMARY_MODELS, 0)
    asset_count = paired_brier_n = 0
    for audit in audits:
        if not audit["sample"]["n"]:
            continue
        asset_count += 1
        paired = {}
        for name in SUMMARY_MODELS:
            calibration = audit["models"].get(name, {}).get("calibration") or {}
            trial = audit["statistics"]["trials"].get(name, {})
            metrics = {"brier": calibration.get("brier"), "coverage": calibration.get("coverage"),
                       "pinball": calibration.get("pinball_loss"), "dsr": trial.get("dsr")}
            for metric, value in metrics.items():
                if value is not None and isfinite(value):
                    values[name][metric].append(float(value))
                    if metric == "brier":
                        paired[name] = value
        if len(paired) == len(SUMMARY_MODELS):
            paired_brier_n += 1
            lowest = min(paired.values())
            for name, brier in paired.items():
                wins[name] += brier == lowest

    return {
        "asset_count": asset_count, "paired_brier_n": paired_brier_n,
        "models": {name: {
            "n_valid": len(metrics["brier"]),
            **{f"mean_{metric}": mean(samples) if samples else None for metric, samples in metrics.items()},
            "lowest_brier_wins": wins[name],
        } for name, metrics in values.items()},
    }


def _summaries(assets: dict) -> dict:
    summaries = {}
    for group in MARKET_GROUPS:
        members = [asset for asset in assets.values() if group == "overall" or asset["market_group"] == group]
        summaries[group] = {label: {
            horizon: _summarize_horizon(asset["windows"][label]["windows"][horizon] for asset in members)
            for horizon in HORIZONS
        } for label in WINDOWS}
    return summaries


def _json_safe(value):
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (float, np.floating)):
        return float(value) if isfinite(value) else None
    if isinstance(value, np.generic):
        return value.item()
    return value


def run_benchmark(
    db: Path, symbols: Sequence[str] | None = None, *,
    device: str = "auto", min_bars: int = 500, fee_rate: float = 0.0005,
) -> dict:
    """Evaluate daily bars using observation vintages when the database has them."""
    if min_bars < 0:
        raise ValueError("min_bars must be non-negative")
    if not 0 <= fee_rate < 1:
        raise ValueError("fee_rate must be finite and in [0, 1)")
    requested_tickers = None if symbols is None else dict.fromkeys(_validated_ticker(symbol) for symbol in symbols)
    generated_at = datetime.now(UTC)
    with _open_prices(Path(db)) as connection:
        connection.row_factory = sqlite3.Row
        has_versions = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'daily_price_versions'"
        ).fetchone() is not None
        symbol_query = "SELECT DISTINCT symbol FROM daily_prices"
        if has_versions:
            symbol_query += " UNION SELECT symbol FROM daily_price_versions"
        stored_symbols: dict[str, list[str]] = {}
        for (symbol,) in connection.execute(symbol_query + " ORDER BY symbol"):
            stored_symbols.setdefault(_validated_ticker(symbol), []).append(symbol)
        tickers = sorted(stored_symbols) if requested_tickers is None else requested_tickers
        rows_by_symbol = {
            ticker: _price_rows(connection, stored_symbols.get(ticker, ()), has_versions)
            for ticker in tickers
        }

    regime = load_config().regime
    thresholds = asdict(regime)
    execution = {"basis": "close_fee_schedule", "buy_fee_rate": fee_rate, "sell_fee_rate": fee_rate,
                 "source": "benchmark fee rate"}
    start = pd.Timestamp(PRICE_OOS_START)
    assets, skipped, models = {}, {}, None
    for symbol, rows in rows_by_symbol.items():
        started = perf_counter()
        group = _market_group(symbol)
        tape = _bar_frame(rows, group, symbol.endswith("=F"), generated_at)
        first = tape.drop_duplicates("closed_at", keep="first")
        bars_n = len(first)
        pre_oos = first["available_at"] < start
        pre_oos_n = int(pre_oos.sum())
        counts = {"market_group": group, "bars_n": bars_n,
                  "pre_oos_bars_n": pre_oos_n, "oos_bars_n": bars_n - pre_oos_n}
        if bars_n < min_bars:
            reason = {"reason": "insufficient_bars", "min_bars": min_bars}
        elif pre_oos_n < TRAINING_LABELS:
            reason = {"reason": "insufficient_pre_oos_bars", "min_pre_oos_bars": TRAINING_LABELS}
        elif not _has_oos_sample(first.loc[~pre_oos, "closed_at"]):
            reason = {"reason": "no_eligible_oos_samples"}
        else:
            if models is None:
                models = PriceModels(PRICE_MODELS, device=device)
            as_of = tape["available_at"].max()
            comparison = compare_price_models(
                models, symbol, tape, as_of=as_of,
                start_at=start, thresholds=thresholds, periods_per_year=252, execution=execution,
            )
            if any(comparison.scored.values()):
                bars = bars_as_of(tape.set_index("closed_at"), as_of)
                raw_n = bars["uses_close_raw"].sum()
                # adjusted_close denotes use of the database's close column, including futures.
                price_basis = "adjusted_close"
                if raw_n:
                    price_basis = "close_raw" if raw_n == bars_n else "mixed"
                steps = {h: [row.forecasts["chronos_bolt"]["session_step"] for row in comparison.scored[h]]
                         for h in HORIZONS}
                assets[symbol] = {
                    "market_group": group, "price_basis": price_basis, "bars_n": bars_n,
                    "first_close": bars.index[0].isoformat(),
                    "last_close": bars.index[-1].isoformat(),
                    "observed_factor_columns": int(alpha158(bars.tail(TRAINING_BARS)).notna().any().sum()),
                    "windows": {label: comparison.audit(since=since) for label, since in WINDOWS.items()},
                    "chronos_steps": {h: median(sample) if sample else None for h, sample in steps.items()},
                    "elapsed_s": perf_counter() - started,
                }
                scores = ", ".join(f"{h} {len(comparison.scored[h])}" for h in HORIZONS)
                print(f"{symbol} {bars_n} bars, scored {scores} ({assets[symbol]['elapsed_s']:.2f}s)", flush=True)
                continue
            reason = {"reason": "no_scored_oos_samples",
                      "eligible_n": {h: len(comparison.eligible[h]) for h in HORIZONS}}
        skipped[symbol] = {**counts, **reason}
        print(f"{symbol} skipped ({reason['reason']}), {bars_n} bars ({perf_counter() - started:.2f}s)", flush=True)

    return _json_safe({
        "provenance": {
            "vintage_source": "daily_price_versions+daily_prices" if has_versions else "daily_prices_snapshot_only",
            "model_provenance": models.provenance if models is not None else {},
            "regime_thresholds": thresholds, "generated_at_utc": generated_at.isoformat(),
            "device_requested": device, "fee_rate": fee_rate, "oos_start": PRICE_OOS_START, "windows": WINDOWS,
        },
        "assets": assets, "skipped": skipped, "summaries": _summaries(assets),
    })


def _write_result(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / "benchmark.json"
        temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                             encoding="utf-8", newline="\n")
        replace(temporary, path)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True, help="read-only SQLite daily-price database")
    parser.add_argument("--symbols", nargs="*", action="extend",
                        help="symbols to benchmark (default: all database symbols)")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    parser.add_argument("--min-bars", type=int, default=500, help="minimum cleaned daily bars (default: 500)")
    parser.add_argument("--fee-rate", type=float, default=0.0005, help="fee per side (default: 0.0005)")
    parser.add_argument("--out", type=Path, required=True, help="output JSON path")
    args, extra = parser.parse_known_args(argv)
    if extra:
        # argparse treats option-shaped symbol values as extra arguments.
        if args.symbols is not None:
            raise ValueError(_INVALID_SYMBOL_MESSAGE)
        parser.error("unrecognized arguments")
    db_path = args.db.resolve()
    out_path = args.out.resolve()
    sidecars = [Path(f"{path}{suffix}") for path in (db_path, args.db) for suffix in ("-wal", "-shm", "-journal")]
    if out_path == db_path or any(out_path in (sidecar, sidecar.resolve()) for sidecar in sidecars):
        parser.error("--out must not overwrite the database or its sidecar files")
    result = run_benchmark(db_path, args.symbols, device=args.device, min_bars=args.min_bars, fee_rate=args.fee_rate)
    _write_result(args.out, result)


if __name__ == "__main__":
    main()
