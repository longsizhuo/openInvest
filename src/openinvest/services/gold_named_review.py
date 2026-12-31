"""Named COMEX gold provider closes for review-only conditions."""

from datetime import timedelta
from math import isfinite
from numbers import Real
import logging
import os
import re
from zoneinfo import ZoneInfo

from openinvest.core.evidence_eligibility import digest
from openinvest.utils.market_observation import _periods, observation_now, utc_time
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS
from yfinance.exceptions import YFTickerMissingError


log = logging.getLogger(__name__)


NAMED_GOLD_CLOSE_METRIC = "named_gold_close_usd_per_oz"
BASIS = "yahoo_named_raw_close"
_MAX_COMPLETED_AGE = timedelta(days=1)
_CONTRACT = re.compile(r"GC[FGHJKMNQUVXZ][0-9]{2}\.CMX")
_SOURCE_FIELDS = ("symbol", "currency", "instrument_type", "exchange_timezone")
CIO_INSTRUCTIONS = (
    "仅在已提供具名合约收盘数据时，才可用 named_gold_close_usd_per_oz（USD/oz）登记机会或风险复核。"
    "条件阈值须依据该具名合约的同口径日线。连续合约 GC=F、盘中价及人民币换算不能代替。"
    "该条件只启动内部复核，不能作为交易所结算价、银行客户价或执行指令。"
    "Use named_gold_close_usd_per_oz (USD/oz) only when the supplied named-contract close supports the condition. "
    "This is an internal review of that exact contract's Yahoo daily close, with no execution authority."
)


def is_named_gold_contract(symbol):
    return isinstance(symbol, str) and _CONTRACT.fullmatch(symbol) is not None


def _identity(metadata):
    if not isinstance(metadata, dict):
        return {}
    return dict(zip(_SOURCE_FIELDS, (metadata.get("symbol"), metadata.get("currency"),
        metadata.get("instrumentType") or metadata.get("quoteType"), metadata.get("exchangeTimezoneName"))))


def _valid_identity(identity, contract):
    return (identity.get("symbol") == contract and identity.get("currency") == "USD"
            and identity.get("instrument_type") == "FUTURE"
            and identity.get("exchange_timezone") in {"America/New_York", "America/Chicago"})


def _windows(metadata, zone):
    intervals = {}
    for item in _periods(metadata):
        if not isinstance(item, dict):
            continue
        start, end = utc_time(item.get("start")), utc_time(item.get("end"))
        if start is None or end is None or not timedelta(0) < end - start <= timedelta(days=1):
            continue
        label = end.astimezone(zone).date()
        intervals.setdefault(label, set()).add((start, end))
    return intervals


def _positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def _read_source(source, contract, now):
    """Derive the canonical observation from the bound upstream row and day windows."""
    if set(source) != {"daily_identity", "schedule_identity", "bar_asof", "price_requested_at",
                       "price_received_at", "schedule_received_at", "raw_close", "windows"}:
        return None
    daily, calendar = source["daily_identity"], source["schedule_identity"]
    if set(daily) != set(_SOURCE_FIELDS) or not _valid_identity(daily, contract) or calendar != daily:
        return None
    zone = ZoneInfo(daily["exchange_timezone"])
    row_time = utc_time(source["bar_asof"])
    requested, received, calendar_received = (utc_time(source[key]) for key in
        ("price_requested_at", "price_received_at", "schedule_received_at"))
    price = source["raw_close"]
    if (row_time is None or requested is None or received is None or calendar_received is None
            or not row_time <= requested <= received <= calendar_received <= now or not _positive(price)):
        return None
    day = row_time.astimezone(zone).date()
    if day.weekday() >= 5 or not isinstance(source["windows"], list) or not source["windows"]:
        return None
    ends = []
    for interval in source["windows"]:
        if not isinstance(interval, list) or len(interval) != 2:
            return None
        start, end = map(utc_time, interval)
        if (start is None or end is None or not timedelta(0) < end - start <= timedelta(days=1)
                or end.astimezone(zone).date() != day):
            return None
        ends.append(end)
    end = max(ends)
    if not row_time <= end <= requested or now - end >= _MAX_COMPLETED_AGE:
        return None
    return {"symbol": contract, "provider": "yfinance", "basis": BASIS,
            "session_date": day.isoformat(), "session_end": end.isoformat(), "observed_at": end.isoformat(),
            "received_at": received.isoformat(), "price": price, "currency": "USD", "unit": "oz",
            "source": source, "source_sha256": digest(source)}


def validate_named_gold_close(observation, *, contract=None, as_of=None):
    """Recheck identity, value, provider day and both clocks from the sealed input."""
    if not isinstance(observation, dict):
        return None
    now = utc_time(observation_now() if as_of is None else as_of)
    symbol = observation.get("symbol")
    if now is None or not is_named_gold_contract(symbol) or (contract is not None and symbol != contract):
        return None
    try:
        checked = _read_source(observation["source"], symbol, now)
        return checked if checked == observation else None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def _from_history(contract, frame, daily_meta, requested, received, period_meta, period_received, now):
    if (frame is None or frame.empty or "CloseRaw" not in frame
            or not frame.index.is_unique or not frame.index.is_monotonic_increasing):
        return None
    daily, calendar = _identity(daily_meta), _identity(period_meta)
    if not _valid_identity(daily, contract) or calendar != daily:
        return None
    zone = ZoneInfo(daily["exchange_timezone"])
    windows = _windows(period_meta, zone)
    if not windows:
        return None
    bars = [(utc_time(stamp), price) for stamp, price in frame["CloseRaw"].items()]
    if any(stamp is None for stamp, _ in bars):
        return None
    dates = [stamp.astimezone(zone).date() for stamp, _ in bars]
    if len(dates) != len(set(dates)):
        return None
    for day, (stamp, raw_price) in reversed(list(zip(dates, bars, strict=True))):
        intervals = windows.get(day)
        if not intervals or max(end for _, end in intervals) > requested:
            continue
        if isinstance(raw_price, bool) or not isinstance(raw_price, Real):
            return None
        # A known-complete latest eligible vendor row cannot silently fall
        # back to an earlier price if this row is invalid or ambiguous.
        source = {"daily_identity": daily, "schedule_identity": calendar,
                  "bar_asof": stamp.isoformat(), "price_requested_at": requested.isoformat(),
                  "price_received_at": received.isoformat(),
                  "schedule_received_at": period_received.isoformat(),
                  "raw_close": float(raw_price), "windows": [[s.isoformat(), e.isoformat()] for s, e in sorted(intervals)]}
        return _read_source(source, contract, now)
    return None


def _fetch_named_day(contract):
    import yfinance as yf
    from openinvest.utils.exchange_fee import history_with_raw
    from openinvest.utils.market_observation import provider_metadata

    ticker = yf.Ticker(contract)
    requested = observation_now()
    frame = history_with_raw(ticker, period="5d", interval="1d", raise_errors=True)
    received = observation_now()
    meta = provider_metadata(ticker)
    return frame, meta, requested, received, observation_now(), ticker


def _fetch_named_windows(ticker):
    from openinvest.utils.market_observation import provider_metadata

    ticker.history(period="5d", interval="1h", auto_adjust=False, raise_errors=True)
    return provider_metadata(ticker), observation_now()


def capture_named_gold_close(contract, *, fetch=None, now=None):
    """Capture a disjoint provider close; frozen callers may only inject data."""
    if not is_named_gold_contract(contract):
        return None
    if fetch is None and (now is not None or os.getenv("INVEST_TEST_ISOLATED") == "1"):
        return None
    try:
        day = fetch(contract) if fetch is not None else _fetch_named_day(contract)
    except (YFTickerMissingError, *MARKET_TRANSPORT_ERRORS) as exc:
        log.warning("named_gold_close_unavailable", extra={
            "contract": contract, "source_stage": "price", "fetch_status": "failed", "error_type": type(exc).__name__,
        })
        return None

    if fetch is not None:
        frame, daily_meta, requested, received, period_meta, period_received = day
        requested, received, period_received = map(utc_time, (requested, received, period_received))
        cutoff = utc_time(observation_now() if now is None else now)
        if requested is None or received is None or period_received is None or cutoff is None:
            return None
        return _from_history(contract, frame, daily_meta, requested, received, period_meta, period_received, cutoff)

    frame, daily_meta, requested, received, meta_received, ticker = day
    if not _valid_identity(_identity(daily_meta), contract) or frame is None or frame.empty:
        return None
    observation = _from_history(contract, frame, daily_meta, requested, received, daily_meta, meta_received, observation_now())
    if observation is not None:
        return observation
    try:
        period_meta, period_received = _fetch_named_windows(ticker)
    except (YFTickerMissingError, *MARKET_TRANSPORT_ERRORS) as exc:
        log.warning("named_gold_close_unavailable", extra={
            "contract": contract, "source_stage": "schedule", "fetch_status": "failed", "error_type": type(exc).__name__,
        })
        return None
    return _from_history(contract, frame, daily_meta, requested, received, period_meta, period_received, observation_now())


def named_gold_close_brief(observation):
    return (
        f"Named COMEX gold futures {observation['symbol']} | Yahoo raw daily close "
        f"{observation['price']:.5f} USD/oz | provider session {observation['session_date']}.\n"
        f"Provider day ended by {observation['session_end']}; price received {observation['received_at']}. "
        "Same-contract market reference only; this does not give a CME settlement or a client bank quote."
    )
