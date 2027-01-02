"""Equibles evidence scoped to a single request.

The gateway calls two read-only tools with the requesting user's own bearer
token. Only typed, dated facts cross the worker boundary. This path has no
disk cache, shared credentials, or access to account data.
"""
from __future__ import annotations

import json
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta
from time import monotonic
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from requests import HTTPError

from openinvest.services.market_cache import utc_now
from openinvest.utils import equibles
from openinvest.utils.live_sources import is_replay

_USAGE = (
    "Research only. Cite Equibles with the figures. Filed dates are not publication timestamps. "
    "Daily closes are delayed provider Close values, never executable quotes or backtest inputs."
)


class _Data(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class Income(_Data):
    period_start: date
    period_end: date
    filed_date: date
    basis: Literal["Reported", "Derived quarter"]
    currency: Literal["CNY", "HKD", "USD"]
    revenue: float | None = None
    operating_income: float | None = None
    net_income: float | None = None


class DailyClose(_Data):
    session_date: date
    currency: Literal["CNY", "HKD"]
    close: float = Field(gt=0)


class Summary(_Data):
    ticker: str = Field(pattern=r"^(?:XHKG:[0-9]{5}|(?:XSHG|XSHE):[0-9]{6})$")
    retrieved_at_utc: AwareDatetime
    income: Income | None = None
    daily_close: DailyClose | None = None
    attribution: str = equibles.ATTRIBUTION
    usage: str = _USAGE

    @model_validator(mode="after")
    def check(self):
        if self.attribution != equibles.ATTRIBUTION or self.usage != _USAGE:
            raise ValueError("Invalid provenance")
        if self.retrieved_at_utc.utcoffset() != timedelta(0):
            raise ValueError("UTC required")
        day = self.retrieved_at_utc.date()
        if not self.income and not self.daily_close:
            raise ValueError("Empty summary")
        if inc := self.income:
            if (not inc.period_start <= inc.period_end <= inc.filed_date <= day or
                    all(v is None for v in (inc.revenue, inc.operating_income, inc.net_income))):
                raise ValueError("Invalid income statement")
        if item := self.daily_close:
            if not day - timedelta(days=14) <= item.session_date < day:
                raise ValueError("Only prior sessions may be published")
            if item.currency != ("HKD" if self.ticker.startswith("XHKG:") else "CNY"):
                raise ValueError("Unexpected quote currency")
        return self


def listing(symbol: str) -> str | None:
    if not isinstance(symbol, str) or not re.fullmatch(
        r"(?:[0-9]{1,5}\.HK|[0-9]{6}\.(?:SS|SZ))", symbol, re.I | re.ASCII
    ):
        return None
    return equibles.to_mic(symbol)


def _number(cell: str) -> float:
    if not re.fullmatch(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", cell):
        raise ValueError("Unrecognized number")
    n = float(cell.replace(",", ""))
    if not math.isfinite(n):
        raise ValueError("Non-finite number")
    return n


def _table(text: str) -> list[dict[str, str]]:
    rows = [[s.strip() for s in line.strip().strip("|").split("|")]
            for line in text.splitlines() if line.lstrip().startswith("|")]
    if (len(rows) < 3 or len(set(rows[0])) != len(rows[0]) or len(rows[1]) != len(rows[0])
            or any(not re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
        raise ValueError("Missing or ambiguous table")
    return [dict(zip(rows[0], row, strict=True)) for row in rows[2:]]


def _income(mic: str, text: str) -> Income:
    if not text.startswith(f"Income Statement for {mic} "):
        raise ValueError("Unverified statement")
    names = {"Revenue": "revenue", "Operating Income": "operating_income", "Net Income": "net_income"}
    amounts = {}
    period = None
    for row in _table(text):
        name = names.get(row["Line Item"])
        if not name or row["Value"] in {"—", ""}:
            continue
        identity = (row["Period Start"], row["Period End"], row["Filed"], row["Unit"], row["Basis"])
        if name in amounts or period and period != identity:
            raise ValueError("Mixed periods, units or duplicate rows")
        period = identity
        amounts[name] = _number(row["Value"])
    if not period:
        raise ValueError("No usable statement data")
    start, end, filed, currency, basis = period
    return Income(period_start=date.fromisoformat(start), period_end=date.fromisoformat(end),
                  filed_date=date.fromisoformat(filed), currency=currency, basis=basis, **amounts)


def _close(mic: str, text: str, today: date) -> DailyClose:
    first = text.partition("\n")[0]
    if not first.startswith(f"Daily prices for {mic} ") or not (m := re.search(r"quoted in (HKD|CNY):$", first)):
        raise ValueError("Unverified quote")
    quotes = {}
    seen = set()
    for row in _table(text):
        day = date.fromisoformat(row["Date"])
        if day > today or day in seen:
            raise ValueError("Future or duplicate session")
        seen.add(day)
        if day < today:
            quotes[day] = _number(row["Close"])
    day = max(quotes)
    return DailyClose(session_date=day, currency=m[1], close=quotes[day])


@dataclass
class _Scope:
    # A copied context (e.g. an asyncio task) must expire when the request ends.
    item: Summary | None


_scope: ContextVar[_Scope | None] = ContextVar("equibles_request", default=None)


def is_worker_request() -> bool:
    """An explicitly empty binding must also suppress local API-key fallbacks."""
    return os.getenv("INVEST_HOSTED_WORKER") == "1" or _scope.get() is not None


@contextmanager
def use_summary(payload: dict | None):
    """Validate the gateway projection and hide any outer request, even on failure."""
    scope = _Scope(None)
    if isinstance(payload, dict) and not is_replay():
        try:
            # Strict JSON validation allows ISO dates without coercing strings to numbers.
            raw = json.dumps(payload, allow_nan=False)
            if len(raw) <= 4096 and isinstance(payload.get("retrieved_at_utc"), str):
                scope.item = Summary.model_validate_json(raw)
        except (ValueError, TypeError, OverflowError, RecursionError):
            pass
    previous = _scope.set(scope)
    try:
        yield
    finally:
        scope.item = None
        _scope.reset(previous)


def snapshot_for(symbol: str) -> dict | None:
    """Only the current request's fresh observation for the exact listing."""
    scope = _scope.get()
    item = scope.item if scope else None
    if is_replay() or item is None or item.ticker != listing(symbol):
        return None
    if not timedelta(0) <= utc_now() - item.retrieved_at_utc < timedelta(minutes=5):
        return None
    return item.model_dump(mode="json", exclude_none=True)


def fetch_summary(symbol: str, token: str, *, usage: dict) -> dict | None:
    """Make at most two uncached reads. Keep the latest quota in the caller only."""
    usage.clear()
    mic = listing(symbol)
    if (not mic or is_replay() or is_worker_request() or not isinstance(token, str)
            or not re.fullmatch(r"[!-~]{1,8192}", token)):
        return None
    started = monotonic()
    today = utc_now().date()
    calls = (
        ("GetFinancialStatement", {"statement": "income"}),
        ("GetStockPrices", {"startDate": (today - timedelta(days=14)).isoformat(), "maxResults": 15}),
    )
    result = None
    fields = {}
    for method, arguments in calls:
        if usage.get("remaining") == 0 or monotonic() - started >= 5:
            break
        usage.clear()
        try:
            text = equibles.call_tool(method, {"ticker": mic, **arguments}, token,
                                      usage=usage, timeout=(2, 2))
            if method == "GetFinancialStatement":
                part = {"income": _income(mic, text)}
            else:
                part = {"daily_close": _close(mic, text, today)}
            # Reject invalid fields independently, preserving a valid first result.
            result = Summary(ticker=mic, retrieved_at_utc=utc_now(), **fields, **part)
            fields.update(part)
        except HTTPError as exc:
            if exc.response is not None and exc.response.status_code in {401, 403, 429}:
                usage["http_status"] = exc.response.status_code
                break
        except equibles._PROVIDER_ERRORS:
            # Provider errors can contain the Authorization header or raw response.
            continue
    return result.model_dump(mode="json", exclude_none=True) if result else None


def live_summary(symbol: str) -> dict | None:
    """Explicit one-symbol lookup from the CLI, local MCP or a bound worker."""
    if is_worker_request() or is_replay():
        return snapshot_for(symbol)
    return fetch_summary(symbol, os.getenv("EQUIBLES_API_KEY", "").strip(), usage={})
