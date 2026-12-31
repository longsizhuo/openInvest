"""Read-only Chronos-Bolt intervals from validated completed daily closes."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from functools import cache as memoize
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import NamedTuple

import numpy as np
import pandas as pd
from yfinance.exceptions import YFException, YFTickerMissingError

from openinvest.calc.research_distribution import TRAINING_BARS, TRAINING_LABELS
from openinvest.calc.research_evaluation import (
    CHRONOS_CUTOFF_BOUND, CHRONOS_REPO, CHRONOS_REVISION, HORIZONS, MIN_OOS, PRICE_OOS_START,
    forecast_calibration,
)
from openinvest.core.memory_store import _file_lock
from openinvest.services.market_cache import CHRONOS_MISSING_SOURCE as _MISSING
from openinvest.services.market_cache import CHRONOS_SOURCE as _SOURCE
from openinvest.services.market_cache import MarketCache, utc_now
from openinvest.services.symbol_map import normalize_symbol
from openinvest.utils.market_observation import history_observation, provider_metadata, utc_time
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS
from openinvest.utils.oslock import replace

log = logging.getLogger(__name__)
CHRONOS_CACHE_SOURCE = "chronos_cache"
CORE_WARM_SYMBOLS: tuple[str, ...] = (
    "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "AMD", "JPM",
    "BRK-B", "V", "XOM", "WMT", "COST", "LLY", "UNH", "NFLX",
    "SPY", "QQQ", "IWM", "DIA", "VTI", "SCHD", "VEA", "VWO", "TLT", "IEF", "HYG", "SMH",
    "GC=F", "GLD", "SI=F", "SLV", "CL=F", "USO",
    "0700.HK", "9988.HK", "3690.HK", "1810.HK", "2800.HK", "3033.HK",
    "510300.SS", "510500.SS", "159915.SZ", "518880.SS", "600519.SS", "300750.SZ", "601318.SS",
    "NDQ.AX",
)
_JSONL_STEM = "chronos_bolt_cache"
_MANIFEST_FILE = "manifest.json"
_MANIFEST_READ_RETRIES = 3
_SAFE_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_NEGATIVE_TTL = timedelta(days=1)
_TIMESTAMP_TOLERANCE_SECONDS = 1e-3
_CACHE_ERRORS = (sqlite3.Error, OSError, json.JSONDecodeError)
_HISTORY_ERRORS = (*MARKET_TRANSPORT_ERRORS, YFException, ValueError, TypeError, KeyError, AttributeError)
_LISTING = re.compile(r"\^?[A-Z0-9][A-Z0-9._=+-]*", re.ASCII)
_CURRENCY = re.compile(r"[A-Za-z]{3}")


class _UnusableHistory(ValueError):
    """Daily input could not qualify for inference."""


class _MissingExportFile(ValueError):
    """A file from a Chronos export is missing."""


class ChronosLookup(NamedTuple):
    status: str
    reason: str | None = None
    record: dict | None = None

    def summary(self) -> dict:
        info = {"status": self.status}
        if self.reason:
            info["reason"] = self.reason
        if self.record:
            info["last_closed_bar_date"] = self.record["descriptive_risk"]["last_closed_bar_date"]
        return info

    def research_view(self, symbol: str) -> dict | None:
        if self.record is None:
            return None
        risk = self.record["descriptive_risk"]
        return {
            "source": CHRONOS_CACHE_SOURCE, "bundle_ref": None, "symbol": symbol, "status": "available",
            "use": "advice", "as_of": risk["generated_at_utc"],
            "currency": self.record["currency"], "price_basis": self.record["price_basis"],
            "input_as_of": self.record["input_as_of"], "descriptive_risk": risk,
            "trade_authorized": False, "parameters": {},
        }


def _cache_symbol(symbol: str, kind: str | None) -> str:
    symbol = normalize_symbol(symbol)
    # A legacy six-digit off-exchange fund is a NAV series, not an exchange listing.
    if str(kind).lower() == "fund" and len(symbol) == 6 and symbol.isdecimal():
        return f"FUND:{symbol}"
    return symbol


def _cached(cache: MarketCache, symbol: str, at: datetime, *, bar_date: str | None = None) -> ChronosLookup:
    # Keep invalidations visible beyond their retry windows so older bands cannot resurface.
    missing = cache.latest(_MISSING, sha256(symbol.encode()).hexdigest(), CHRONOS_REVISION,
                           at=at, include_expired=True)
    record = cache.latest(_SOURCE, symbol, CHRONOS_REVISION, at=at, scope_prefix=bar_date,
                          after=missing.stored_at if missing else None)
    if record is not None:
        return ChronosLookup("hit", record=record.value)
    if missing is not None:
        retry_at = missing.value.get("retry_at", missing.expires_at)
        if at.timestamp() < retry_at:
            return ChronosLookup("negative_hit", missing.value["reason"])
    return ChronosLookup("miss")


def lookup_chronos_risk(symbol: str, *, kind: str | None = None, as_of: datetime | None = None,
                        allow_on_demand: bool = False) -> ChronosLookup:
    """Use cache only unless the caller and operator both allow a single-symbol fill."""
    cache = MarketCache()
    key = _cache_symbol(symbol, kind)
    now = utc_now()
    if as_of is not None and (as_of.utcoffset() is None or as_of > now):
        raise ValueError("Chronos cache lookup requires a timezone-aware as_of no later than now")
    fill_enabled = as_of is None and allow_on_demand and os.getenv("OPENINVEST_CHRONOS_ON_DEMAND") == "1"
    try:
        result = _cached(cache, key, as_of or now)
        if result.status == "miss" and fill_enabled:
            return _fill(cache, key, _new_model, refresh=False)
        return result
    except _CACHE_ERRORS as exc:
        log.warning("Chronos cache lookup/fill failed (%s): %s", type(exc).__name__, exc)
        return ChronosLookup("unavailable", "cache_error")


def warm_chronos_cache(symbols, *, device: str | None = None) -> dict:
    """Check the latest completed session per symbol and reuse the model within the batch."""
    cache = MarketCache()
    model = memoize(lambda: _new_model(device=device))
    results = {}
    for symbol in dict.fromkeys(symbols):
        try:
            results[symbol] = _fill(cache, _cache_symbol(symbol, None), model, refresh=True).summary()
        except _CACHE_ERRORS as exc:
            log.warning("Chronos cache fill failed (%s): %s", type(exc).__name__, exc)
            results[symbol] = ChronosLookup("unavailable", "cache_error").summary()
    return results


def _new_model(*, device: str | None = None):
    from openinvest.services.research_price_models import PriceModels

    return PriceModels((_SOURCE,), device=device)


def export_chronos_cache(out_dir: Path, *, symbols=None) -> dict:
    """Export the latest visible records and return their integrity manifest."""
    selected = {_cache_symbol(symbol, None) for symbol in symbols} if symbols is not None else None
    generated = utc_now()
    rows = MarketCache().export_chronos_rows(CHRONOS_REVISION, at=generated, symbols=selected)
    jsonl = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows).encode("utf-8")
    digest = sha256(jsonl).hexdigest()
    jsonl_name = f"{_JSONL_STEM}.{digest[:16]}.jsonl"
    manifest = {
        "schema_version": 1, "source": _SOURCE, "model_repo": CHRONOS_REPO, "model_revision": CHRONOS_REVISION,
        "generated_at_utc": generated.isoformat(), "row_count": len(rows), "symbols": [row["subject"] for row in rows],
        "jsonl_file": jsonl_name, "jsonl_sha256": digest,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    with _file_lock(out_dir / _MANIFEST_FILE), TemporaryDirectory(dir=out_dir) as directory:
        staged = Path(directory)
        (staged / jsonl_name).write_bytes(jsonl)
        (staged / _MANIFEST_FILE).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
        # Publish the data first so the manifest always points to a complete snapshot.
        current_jsonl = out_dir / jsonl_name
        replace(staged / jsonl_name, current_jsonl)
        replace(staged / _MANIFEST_FILE, out_dir / _MANIFEST_FILE)
        # Directory scan errors need to propagate during cleanup.
        for old_file in out_dir.iterdir():
            if old_file == current_jsonl or not (
                old_file.match(f"{_JSONL_STEM}.*.jsonl") or old_file.match(f"{_JSONL_STEM}.jsonl")
            ):
                continue
            try:
                if S_ISREG(old_file.lstat().st_mode):
                    old_file.unlink()
            except FileNotFoundError:
                continue
    return manifest


def merge_chronos_cache(input_dir: Path, *, allowed_symbols=None) -> dict:
    """Verify the complete export before opening the cache for writes."""
    manifest_path = input_dir / _MANIFEST_FILE
    manifest_bytes = _read_export_file(manifest_path)
    for attempt in range(_MANIFEST_READ_RETRIES + 1):
        manifest = json.loads(manifest_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
        if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != 1 or manifest.get("source") != _SOURCE
                or manifest.get("model_repo") != CHRONOS_REPO or manifest.get("model_revision") != CHRONOS_REVISION):
            raise ValueError("invalid Chronos cache manifest schema, source, or model")
        filename = manifest.get("jsonl_file")
        if not isinstance(filename, str) or not _SAFE_FILENAME.fullmatch(filename):
            raise ValueError("manifest jsonl_file must be a safe file name")
        try:
            jsonl = _read_export_file(input_dir / filename)
        except (_MissingExportFile, FileNotFoundError):
            # A concurrent export can retire the JSONL after its manifest was read.
            if attempt == _MANIFEST_READ_RETRIES:
                raise
            replacement = _read_export_file(manifest_path)
            if replacement == manifest_bytes:
                raise
            manifest_bytes = replacement
        else:
            break
    if sha256(jsonl).hexdigest() != manifest.get("jsonl_sha256"):
        raise ValueError("Chronos cache JSONL SHA-256 does not match the manifest")
    lines = jsonl.splitlines()
    if type(manifest.get("row_count")) is not int or manifest["row_count"] != len(lines):
        raise ValueError("Chronos cache row_count does not match the manifest")

    allowed = {_cache_symbol(symbol, None) for symbol in allowed_symbols} if allowed_symbols is not None else None
    now = utc_now()
    latest_stamp = now.timestamp()
    rows = []
    for number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line.decode("utf-8"), parse_constant=_reject_json_constant)
            _validate_chronos_row(row, allowed, latest_stamp)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{filename} line {number}: {exc}") from exc
        rows.append(row)
    return MarketCache().merge_chronos_rows(rows, revision=CHRONOS_REVISION, at=now)


def _read_export_file(path: Path) -> bytes:
    try:
        if not S_ISREG(path.lstat().st_mode):
            raise ValueError(f"{path.name} must be a regular file")
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _MissingExportFile(f"missing Chronos cache file: {path.name}") from exc


def _reject_json_constant(constant: str):
    raise ValueError(f"invalid JSON number {constant}")


def _finite_number(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _parse_utc_datetime(value, field: str) -> datetime:
    error = f"{field} must be a timezone-aware ISO 8601 datetime"
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error) from exc
    raise ValueError(error)


def _validate_chronos_row(row, allowed: set[str] | None, latest_stamp: float) -> None:
    if not isinstance(row, dict) or row.get("source") != _SOURCE or row.get("revision") != CHRONOS_REVISION:
        raise ValueError("invalid Chronos cache source or revision")
    subject = row.get("subject")
    if not isinstance(subject, str) or not _LISTING.fullmatch(subject):
        raise ValueError("invalid Chronos cache listing")
    if allowed is not None and subject not in allowed:
        raise ValueError(f"listing {subject} is outside the allowed symbols")
    stamp = row.get("stored_at")
    if not _finite_number(stamp) or stamp > latest_stamp:
        raise ValueError("invalid Chronos cache stored_at")
    if "expires_at" not in row or row["expires_at"] is not None:
        raise ValueError("Chronos cache expires_at must be null")
    value = row.get("value")
    if not isinstance(value, dict) or any(not isinstance(value.get(key), str) or not value[key].strip()
                                          for key in ("currency", "price_basis")):
        raise ValueError("invalid Chronos cache currency or price_basis")
    input_dt = _parse_utc_datetime(value.get("input_as_of"), "input_as_of")
    risk = value.get("descriptive_risk")
    if not isinstance(risk, dict) or risk.get("model_revision") != CHRONOS_REVISION:
        raise ValueError("invalid descriptive_risk model_revision")
    bar_date = risk.get("last_closed_bar_date")
    try:
        canonical_date = date.fromisoformat(bar_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid last_closed_bar_date") from exc
    if canonical_date.isoformat() != bar_date:
        raise ValueError("last_closed_bar_date must use YYYY-MM-DD")
    if not date.fromisoformat(CHRONOS_CUTOFF_BOUND[:10]) < canonical_date <= input_dt.date():
        raise ValueError("last_closed_bar_date must be after the Chronos cutoff and no later than the UTC input date")
    generated_dt = _parse_utc_datetime(risk.get("generated_at_utc"), "generated_at_utc")
    if generated_dt < input_dt:
        raise ValueError("generated_at_utc must be at or after input_as_of")
    generated_stamp = generated_dt.timestamp()
    if generated_stamp > latest_stamp:
        raise ValueError("generated_at_utc must be no later than now")
    canonical_scope = f"{bar_date}/{generated_dt.isoformat(timespec='microseconds')}"
    if row.get("scope") != canonical_scope:
        raise ValueError("Chronos cache scope must match last_closed_bar_date and generated_at_utc in UTC +00:00 with microseconds")
    if not 0 <= float(stamp) - generated_stamp <= _TIMESTAMP_TOLERANCE_SECONDS:
        raise ValueError("Chronos cache stored_at must be at or after generated_at_utc and within 1 millisecond")
    windows = risk.get("windows")
    if not isinstance(windows, dict) or not set(HORIZONS) <= windows.keys():
        raise ValueError("Chronos cache windows must cover every horizon")
    for horizon, window in windows.items():
        if (not isinstance(window, dict) or not _finite_number(window.get("p10"))
                or not _finite_number(window.get("p90")) or window["p10"] >= window["p90"]):
            raise ValueError(f"invalid p10–p90 interval for {horizon}")
        for field in ("coverage", "brier"):
            rate = window.get(field)
            if rate is not None and (not _finite_number(rate) or not 0.0 <= float(rate) <= 1.0):
                raise ValueError(f"invalid {field} for {horizon}")
        for field, minimum in (("oos_n", 0), ("session_step", 1), ("context_n", 1)):
            count = window.get(field)
            if count is not None and (type(count) is not int or count < minimum):
                raise ValueError(f"invalid {field} for {horizon}")
        p50 = window.get("p50")
        if p50 is not None and not _finite_number(p50):
            raise ValueError(f"invalid p50 for {horizon}")


def _fill(cache, symbol, model, *, refresh):
    key = sha256(symbol.encode()).hexdigest()
    with cache.fill_lock(_SOURCE, key, CHRONOS_REVISION):
        cached = _cached(cache, symbol, utc_now())
        if cached.status == "negative_hit" or (cached.status == "hit" and not refresh):
            return cached
        try:
            close, input_as_of, currency, basis = _daily_closes(symbol)
        except _UnusableHistory as exc:
            reason = str(exc)
            observed = utc_now()
            marker = {"reason": reason, "retry_at": (observed + _NEGATIVE_TTL).timestamp()}
            # Unsupported private labels are represented only by their digest.
            cache.put(_MISSING, key, marker, scope=observed.isoformat(timespec="microseconds"),
                      revision=CHRONOS_REVISION, at=observed)
            return ChronosLookup("negative_cached", reason)
        except _HISTORY_ERRORS as exc:
            log.warning("Chronos daily history unavailable (%s)", type(exc).__name__)
            return ChronosLookup("unavailable", "history_source_error")

        bar_date = close.index[-1].date().isoformat()
        matching = _cached(cache, symbol, utc_now(), bar_date=bar_date)
        if matching.status != "miss":
            return matching
        try:
            windows = _risk_windows(model(), close, input_as_of)
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            log.warning("Chronos-Bolt inference unavailable (%s): %s", type(exc).__name__, exc)
            return ChronosLookup("unavailable", "model_error")
        source = {"provider": "yfinance", "symbol": symbol, "currency": currency, "price_basis": basis}
        source_bytes = json.dumps({
            **source, "bars": [(day.date().isoformat(), value) for day, value in close.items()],
        }, sort_keys=True, allow_nan=False).encode()
        generated = utc_now()
        record = {
            "currency": currency, "price_basis": basis, "input_as_of": input_as_of,
            "descriptive_risk": {
                "kind": "descriptive_risk", "model": "Chronos-Bolt", "unit": "simple_return_fraction",
                "nominal_coverage": 0.8, "windows": windows, "last_closed_bar_date": bar_date,
                "generated_at_utc": generated.isoformat(), "source": source,
                "source_fingerprint": sha256(source_bytes).hexdigest(),
                "model_repo": CHRONOS_REPO, "model_revision": CHRONOS_REVISION,
                "calibration_method": "nonoverlapping_rolling_origins_on_retrieved_daily_vintage",
            },
        }
        # Keep the previous vintage queryable when the same bar is revalidated after an invalidation.
        scope = f"{bar_date}/{generated.isoformat(timespec='microseconds')}"
        cache.put(_SOURCE, symbol, record, scope=scope, revision=CHRONOS_REVISION, at=generated)
        return ChronosLookup("warmed", record=record)


def _daily_closes(symbol):
    import yfinance as yf

    if not _LISTING.fullmatch(symbol):
        raise _UnusableHistory("no_daily_history")
    ticker = yf.Ticker(symbol)
    try:
        frame = ticker.history(period="5y", interval="1d", auto_adjust=False, keepna=True, raise_errors=True, timeout=10)
    except YFTickerMissingError as exc:
        raise _UnusableHistory("no_daily_history") from exc
    if frame is None or len(frame.index) == 0:
        raise _UnusableHistory("no_daily_history")
    if (not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans
            or not frame.columns.is_unique or "Close" not in frame):
        raise _UnusableHistory("invalid_bars")
    frame = frame.sort_index()
    metadata = provider_metadata(ticker)
    received = utc_now()
    currency = metadata.get("currency")
    if (normalize_symbol(metadata.get("symbol")) != symbol
            or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)):
        raise _UnusableHistory("no_daily_history")
    # Only use provider completion evidence. Prices in current, unfinished bars
    # are excluded before checking the series, even if the provider sends NaNs.
    observation = history_observation(frame.rename(columns={"Close": "raw_close"}), metadata=metadata, now=received)
    zone = observation["exchange_timezone"]
    dates = frame.index if frame.index.tz is None or zone is None else frame.index.tz_convert(zone).tz_localize(None)
    dates = dates.normalize()
    if not dates.is_unique:
        raise _UnusableHistory("invalid_bars")
    completed = pd.to_datetime(observation["completed_session_dates"])
    if completed.empty and zone and observation["instrument_type"] in ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY"):
        # The publisher may already report the next regular session before it
        # starts. Earlier exchange dates of these daily bars have fully elapsed.
        period = (metadata.get("currentTradingPeriod") or {}).get("regular") or {}
        opens, closes = utc_time(period.get("start")), utc_time(period.get("end"))
        if opens is not None and closes is not None and received < opens < closes:
            exchange_today = pd.Timestamp(received).tz_convert(zone).tz_localize(None).normalize()
            completed = dates[dates < exchange_today]
    frame = frame.set_axis(dates).loc[dates.isin(completed)]
    cutoff = pd.Timestamp(CHRONOS_CUTOFF_BOUND).tz_localize(None)
    if frame.empty or frame.index[-1] <= cutoff:
        raise _UnusableHistory("no_daily_history")
    columns = frame.columns.intersection(("Open", "High", "Low", "Close", "Adj Close"))
    for col in columns:
        dtype = frame[col].dtype
        if not pd.api.types.is_float_dtype(dtype) and not pd.api.types.is_integer_dtype(dtype):
            raise _UnusableHistory("invalid_bars")
    prices = frame[columns].to_numpy(dtype=float, na_value=np.nan)
    fp32 = np.finfo(np.float32)
    missing_prices = np.isnan(prices)
    present_prices = prices[~missing_prices]
    if (not np.isfinite(present_prices).all()
            or (present_prices < fp32.tiny).any() or (present_prices > fp32.max).any()):
        raise _UnusableHistory("invalid_bars")

    placeholders = missing_prices.all(axis=1)
    if "Volume" in frame:
        volume = frame["Volume"]
        placeholders &= (volume.isna() | volume.eq(0)).to_numpy(dtype=bool, na_value=False)
    if placeholders.sum() > max(5, int(len(frame) * 0.05)):
        raise _UnusableHistory("invalid_bars")

    # Yahoo can report a completed session before publishing its closing prices.
    if (not frame.empty and not placeholders[-1] and not missing_prices[-1].all()
            and pd.isna(frame["Close"].iat[-1])
            and ("Adj Close" not in frame or pd.isna(frame["Adj Close"].iat[-1]))):
        frame = frame.iloc[:-1]
        prices = prices[:-1]
        placeholders = placeholders[:-1]

    keep = ~placeholders
    frame = frame.loc[keep]
    prices = prices[keep]
    if not np.isfinite(prices).all():
        raise _UnusableHistory("invalid_bars")
    if frame.empty or frame.index[-1] <= cutoff:
        raise _UnusableHistory("no_daily_history")
    if len(frame) < TRAINING_LABELS:
        raise _UnusableHistory("insufficient_history")
    adjusted = "Adj Close" in frame
    close = frame["Adj Close" if adjusted else "Close"].astype(float)
    return close, received.isoformat(), currency, "adjusted_close" if adjusted else "raw_close"


def _risk_windows(model, close, received):
    dates = close.index
    latest = len(dates) - 1
    horizons_at = {latest: list(HORIZONS)}
    samples = {horizon: [] for horizon in HORIZONS}
    start = pd.Timestamp(PRICE_OOS_START).tz_localize(None)
    for horizon, pairs in samples.items():
        span = pd.Timedelta(horizon)
        endpoint = latest
        for _ in range(MIN_OOS):
            origin = dates.searchsorted(dates[endpoint] - span, side="right") - 1
            if origin < TRAINING_LABELS - 1 or dates[origin] < start:
                break
            outcome = dates.searchsorted(dates[origin] + span)
            pairs.append((origin, outcome))
            horizons_at.setdefault(origin, []).append(horizon)
            endpoint = origin

    inputs = [(close.iloc[:i + 1], dates[max(0, i + 1 - TRAINING_BARS):i + 1], horizons)
              for i, horizons in horizons_at.items()]
    forecasts = dict(zip(horizons_at, model.chronos_quantiles_batch(inputs), strict=True))
    windows = {}
    for horizon, pairs in samples.items():
        forecast = forecasts[latest][horizon]
        if forecast is None or forecast["p10"] >= forecast["p90"]:
            raise ValueError(f"no non-degenerate Chronos-Bolt band for {horizon}")
        scored = [(origin, end, forecasts[origin][horizon]) for origin, end in pairs
                  if forecasts[origin][horizon] is not None]
        realized = np.array([close.iat[end] / close.iat[origin] - 1 for origin, end, _ in scored])
        calibration = forecast_calibration(realized, (item[2] for item in scored)) if scored else {}
        windows[horizon] = {
            **{key: forecast[key] for key in ("p10", "p90", "session_step")}, "context_n": forecast["n"],
            "oos_n": len(scored), "coverage": calibration.get("coverage"), "brier": calibration.get("brier"),
            "last_outcome_available_at": received if scored else None,
            "last_outcome_bar_date": dates[scored[0][1]].date().isoformat() if scored else None,
        }
    return windows
