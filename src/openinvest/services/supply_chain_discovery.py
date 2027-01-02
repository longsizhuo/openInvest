"""Find US issuers with SEC filing evidence for a supply-chain theme."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from concurrent.futures import Future, wait
from contextvars import copy_context
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, sleep
from typing import Any, NamedTuple
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests

from openinvest.core.portfolio_manager import MemoryNotInitialized, PortfolioManager
from openinvest.paths import INVEST_ROOT
from openinvest.services.market_cache import MarketCache, utc_now
from openinvest.services.symbol_map import listing_aliases, normalize_symbol
from openinvest.utils.read_only import ReadOnlyWalUnavailable, read_only_storage, sqlite_snapshot

DEFAULT_MAX_CANDIDATES = 10
MAX_CANDIDATES = 25
MAX_THEME_LENGTH = 200
_EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_ARCHIVE = "https://www.sec.gov/Archives/edgar/data"
_SEC_AGENT_HINT = ("Set OPENINVEST_SEC_USER_AGENT='AppName/1.0 contact@yourdomain.com' "
                   "per SEC EDGAR Fair Access policy.")
_EMAIL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_CONTACT_EMAIL = re.compile(
    rf"{_EMAIL_ATOM}(?:\.{_EMAIL_ATOM})*@(?:{_DOMAIN_LABEL}\.)+"
    r"(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{0,58}[A-Za-z0-9])", re.IGNORECASE | re.ASCII,
)
_NO_REPLY = re.compile(r"(?<![A-Za-z0-9])(?:no|do[._-]?not)[._-]?reply", re.IGNORECASE | re.ASCII)
_EXAMPLE_DOMAINS = ("example.com", "example.net", "example.org", "yourdomain.com")
_PLACEHOLDER_TLDS = {"example", "invalid", "local", "localhost", "test", "tld"}
_FORMS = ("10-K", "10-Q", "8-K")
_EDGAR_START = date(2001, 1, 1)
_LOOKBACK = timedelta(days=5 * 365 + 2)
_SEC_BUDGET = 17.0
_WALL_BUDGET = 24.0
_CONTEXT_BUDGET = 6.0
_MAX_PAGES = 3
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_MARKET_LOOKUPS = 8
_MIN_DOLLAR_VOLUME = 1_000_000
_DIRECTORY_SOURCE = "sec_company_tickers"
_DIRECTORY_FRESHNESS = timedelta(days=1)
_QUOTE_SOURCE = "supply_chain_us_quote"
_QUOTE_FRESHNESS = timedelta(hours=24)
_AUDIT_SOURCE = "supply_chain_discovery"
_CACHE_ERRORS = (OSError, sqlite3.Error, ValueError)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")
_TICKER = re.compile(r"[A-Z]{1,6}(?:[.-][A-Z0-9]{1,2})?")
_DISPLAY_CIK = re.compile(r"\s*\(CIK ([0-9]{1,10})\)\s*$", re.I)
_DISPLAY_TICKERS = re.compile(r"\s+\([A-Za-z0-9., -]+\)$")
_WORKERS = BoundedSemaphore(12)
_DIRECTORY_LOCK = Lock()


def _error(source: str, code: str, **details: Any) -> dict[str, Any]:
    return {"source": source, "code": code, **details}


class _SourceFailure(Exception):
    def __init__(self, source: str, code: str, **details: Any):
        super().__init__(code)
        self.error = _error(source, code, **details)


def _valid_sec_contact(value: str) -> bool:
    address = value.lower().removeprefix("mailto:")
    if not _CONTACT_EMAIL.fullmatch(address) or _NO_REPLY.search(address):
        return False
    local, domain = address.rsplit("@", 1)
    return (
        len(local) <= 64 and len(address) <= 254
        and domain.rsplit(".", 1)[-1] not in _PLACEHOLDER_TLDS
        and not any(domain == reserved or domain.endswith(f".{reserved}") for reserved in _EXAMPLE_DOMAINS)
    )


def _sec_user_agent() -> str:
    agent = os.getenv("OPENINVEST_SEC_USER_AGENT", "")
    if not agent.strip(" "):
        raise _SourceFailure("sec", "missing_sec_user_agent", hint=_SEC_AGENT_HINT)
    if not all(" " <= char <= "~" for char in agent):
        raise _SourceFailure("sec", "invalid_user_agent", hint=_SEC_AGENT_HINT)
    tokens = re.findall(r"[^ ()<>\[\],;]+", agent)
    contacts = [token for token in tokens if "@" in token]
    has_app = any(re.search(r"[A-Za-z0-9]", token) for token in tokens if "@" not in token)
    if not has_app or not contacts or not all(_valid_sec_contact(token) for token in contacts):
        raise _SourceFailure("sec", "invalid_user_agent", hint=_SEC_AGENT_HINT)
    return agent.strip()


def _submit(fn, *args) -> Future | None:
    # Socket timeouts measure inactivity, and DNS/local file locks can block
    # independently. Bound the caller even in those cases, including CLI exit.
    if not _WORKERS.acquire(blocking=False):
        return None
    future: Future = Future()
    context = copy_context()

    def run():
        try:
            future.set_result(context.run(fn, *args))
        except BaseException as exc:
            future.set_exception(exc)  # Re-raise in the caller's Future.result().
        finally:
            _WORKERS.release()

    try:
        Thread(target=run, name="openinvest-discovery", daemon=True).start()
    except RuntimeError:
        _WORKERS.release()
        return None
    return future


def _result(future: Future | None, deadline: float, source: str):
    if future is None:
        raise _SourceFailure(source, "worker_capacity")
    # A TimeoutError raised by the operation itself should keep its own cause.
    if future not in wait((future,), timeout=max(0.0, deadline - monotonic())).done:
        raise _SourceFailure(source, "deadline_exceeded")
    return future.result()


class _SecPacer:
    """Share a four-request-per-second limit across both SEC hosts in this process."""

    def __init__(self):
        self._lock = Lock()
        self._next = 0.0

    def wait(self, deadline: float, cancelled: Event | None = None) -> bool:
        while True:
            with self._lock:
                if cancelled is not None and cancelled.is_set():
                    return False
                now = monotonic()
                if max(now, self._next) >= deadline:
                    return False
                delay = self._next - now
                if delay <= 0:
                    self._next = now + 0.25
                    return True
            if cancelled is None:
                sleep(delay)
            elif cancelled.wait(delay):
                return False

    def defer(self, delay: float) -> None:
        with self._lock:
            self._next = max(self._next, monotonic() + delay)


_SEC_PACER = _SecPacer()


def _retry_after(value: str) -> float:
    if value.isdecimal() and len(value) <= 10:
        return float(value)
    if value:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return max(0.0, (parsed - utc_now()).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return 0.0


def _sec_request(session: requests.Session, url: str, source: str, deadline: float, *,
                 params=None, raw_limit: int | None = None, cancelled: Event | None = None):
    """检索和原始申报共用进程限速、重试与超时。只在指定上限时返回原始字节。"""
    limit = _MAX_RESPONSE_BYTES if raw_limit is None else min(raw_limit, 16 * 1024 * 1024)
    failure = _SourceFailure(source, "deadline_exceeded")
    for attempt in (1, 2):
        allowed = _SEC_PACER.wait(deadline, cancelled)
        if cancelled is not None and cancelled.is_set():
            raise _SourceFailure(source, "batch_cancelled")
        if not allowed:
            raise failure
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise failure
        try:
            with session.get(url, params=params, allow_redirects=False, stream=True,
                             timeout=(min(2.5, remaining), min(4.0, remaining))) as response:
                status = response.status_code
                if status == 200:
                    body = bytearray()
                    for chunk in response.iter_content(64 * 1024):
                        if monotonic() >= deadline:
                            raise _SourceFailure(source, "deadline_exceeded", attempts=attempt)
                        body.extend(chunk)
                        if len(body) > limit:
                            raise _SourceFailure(source, "response_too_large", attempts=attempt)
                    if raw_limit is not None:
                        return bytes(body)
                    try:
                        return json.loads(body)
                    except (ValueError, RecursionError) as exc:
                        raise _SourceFailure(source, "invalid_json", attempts=attempt) from exc
                failure = _SourceFailure(source, "rate_limited" if status == 429 else "http_error",
                                         http_status=status, attempts=attempt)
                if raw_limit is not None and status in (403, 429):
                    # 原件和主索引遇限流即停。先唤醒仍在排队的同批预取，保留整个进程的退避时间。
                    if cancelled is not None:
                        cancelled.set()
                    _SEC_PACER.defer(max(1.0, _retry_after(response.headers.get("Retry-After", ""))))
                    raise failure
                if status != 429 and not 500 <= status < 600:
                    raise failure
                backoff = max(float(attempt), _retry_after(response.headers.get("Retry-After", "")))
        except requests.RequestException as exc:
            # A second attempt is reserved for explicit 429/5xx responses.
            raise _SourceFailure(source, "transport_error", attempts=attempt) from exc
        _SEC_PACER.defer(backoff)
    raise failure


def fetch_sec_submission(issuer: str, accession: str, *, max_bytes: int, cancelled: Event | None = None) -> bytes:
    """只获取指定发行人的单份 SEC 申报。下载线程只返回字节，超时后不会写入数据库。"""
    if not re.fullmatch(r"[0-9]{1,10}", issuer) or not int(issuer) or not _ACCESSION.fullmatch(accession):
        raise ValueError("需要发行人 CIK 和带连字符的 SEC 申报编号")
    url = f"{_ARCHIVE}/{int(issuer)}/{accession.replace('-', '')}/{accession}.txt"
    return _fetch_archive(url, min(max_bytes, _MAX_RESPONSE_BYTES), cancelled)


class SecArchiveError(ValueError):
    """单份申报不可用时可继续，限流、认证或全局服务异常应停止本轮。"""

    def __init__(self, code: str | int, message: str):
        self.code = code
        super().__init__(message)


def fetch_sec_master(day: date) -> bytes:
    """每日总索引采用固定路径，不跟随重定向或接受用户指定的主机。"""
    quarter = (day.month - 1) // 3 + 1
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{quarter}/master.{day:%Y%m%d}.idx"
    return _fetch_archive(url, 16 * 1024 * 1024)


def _fetch_archive(url: str, max_bytes: int, cancelled: Event | None = None) -> bytes:
    deadline = monotonic() + _SEC_BUDGET

    def download(agent: str) -> bytes:
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update({"Accept": "text/plain", "User-Agent": agent})
            return _sec_request(session, url, "sec_filing", deadline, raw_limit=max_bytes, cancelled=cancelled)

    try:
        return _result(_submit(download, _sec_user_agent()), deadline, "sec_filing")
    except _SourceFailure as exc:
        if "hint" in exc.error:
            raise SecArchiveError(exc.error["code"], "请先配置 OPENINVEST_SEC_USER_AGENT，包含应用名称及有效联系邮箱") from exc
        code = exc.error.get("http_status", exc.error["code"])
        raise SecArchiveError(code, f"SEC 申报下载失败（{code}）") from exc


class _Cutoff(NamedTuple):
    as_of: str
    instant: datetime
    filing_day: date


def _cutoff(as_of: str | None, now: datetime) -> _Cutoff:
    eastern = ZoneInfo("America/New_York")
    today = now.astimezone(eastern).date()
    if as_of is None:
        # A live search can use today's already-indexed filings. The observation
        # instant is recorded after the request and market lookups finish.
        return _Cutoff(now.isoformat(), now, today)
    try:
        if not isinstance(as_of, str):
            raise ValueError
        value = as_of.strip()
        if _DATE.fullmatch(value):
            day = date.fromisoformat(value)
            end = now if day >= today else datetime.combine(day, time.max, eastern).astimezone(UTC)
            return _Cutoff(day.isoformat(), min(now, end), min(day, today))
        anchor = datetime.fromisoformat(value)
        if anchor.tzinfo is None:
            raise ValueError
        anchor = anchor.astimezone(UTC)
        # EFTS supplies a filing date. An instant can only admit completed Eastern filing days.
        instant = min(anchor, now)
        if instant.date() < _EDGAR_START:
            return _Cutoff(anchor.isoformat(), instant, instant.date())
        return _Cutoff(anchor.isoformat(), instant, instant.astimezone(eastern).date() - timedelta(days=1))
    except (ValueError, OverflowError) as exc:
        raise ValueError("as_of must be an ISO date (Eastern filing day) or an ISO timestamp with a time zone") from exc


def _watchlist(exclude: bool, *, live: bool) -> tuple[set[str], str, dict | None]:
    if not exclude:
        return set(), "disabled", None
    if not live:
        # A later holding can otherwise erase a candidate from a historical search.
        # No versioned holdings + strategy snapshot is available to this tool yet.
        return set(), "unavailable_as_of", _error("watchlist", "watchlist_unavailable_as_of")
    try:
        with read_only_storage():
            pm = PortfolioManager()
            targets = pm.strategy.get("target_assets") or []
            symbols = {alias for row in [*pm.holdings, *targets]
                       for alias in listing_aliases(row.get("symbol"))}
    except MemoryNotInitialized:
        return set(), "uninitialized", _error("watchlist", "ledger_not_initialized")
    except (PermissionError, ReadOnlyWalUnavailable):
        return set(), "unavailable", _error("watchlist", "read_only_unavailable")
    except sqlite3.OperationalError as exc:
        if ((getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF) != sqlite3.SQLITE_READONLY:
            raise
        return set(), "unavailable", _error("watchlist", "read_only_unavailable")
    return symbols, "applied", None


def _cik(value: Any) -> int | None:
    text = str(value)
    if re.fullmatch(r"[0-9]{1,10}", text):
        return int(text) or None
    return None


def _name_key(value: str) -> str:
    return " ".join(value.casefold().split())


class _Issuer(NamedTuple):
    name: str
    symbols: list[str]


def _ticker_index(payload) -> tuple[dict[int, _Issuer], dict[str, set[int]]]:
    issuers: dict[int, _Issuer] = {}
    names: dict[str, set[int]] = {}
    if isinstance(payload, dict):
        for row in payload.values():
            if not isinstance(row, dict):
                continue
            cik = _cik(row.get("cik_str"))
            ticker = normalize_symbol(row.get("ticker"))
            name = row.get("title")
            if cik and _TICKER.fullmatch(ticker) and isinstance(name, str) and name.strip():
                issuer = issuers.setdefault(cik, _Issuer(name.strip(), []))
                if ticker not in issuer.symbols:
                    issuer.symbols.append(ticker)
                names.setdefault(_name_key(name), set()).add(cik)
    if not issuers:
        raise ValueError("SEC ticker directory contains no valid issuer records")
    return issuers, names


def _directory(session, deadline: float, errors: list[dict]):
    remaining = deadline - monotonic()
    if remaining <= 0 or not _DIRECTORY_LOCK.acquire(timeout=remaining):
        raise _SourceFailure("sec_tickers", "deadline_exceeded")
    try:
        return _load_directory(session, MarketCache(), deadline, errors)
    finally:
        _DIRECTORY_LOCK.release()


def _cached_directory(cache: MarketCache, at: datetime, errors: list[dict]):
    try:
        entry = cache.latest(_DIRECTORY_SOURCE, "us", "", at=at, include_expired=True)
        if entry:
            return _ticker_index(entry.value), datetime.fromtimestamp(entry.stored_at, UTC)
    except _CACHE_ERRORS:
        errors.append(_error("sec_tickers_cache", "read_failed"))
    return None


def _create_local_db_dir(cache: MarketCache) -> None:
    if cache.path.parent == INVEST_ROOT / "db":
        cache.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)


def _load_directory(session, cache: MarketCache, deadline: float, errors: list[dict]):
    """Refresh the live directory while retaining earlier observations for as_of."""
    stamp = utc_now()
    cached = _cached_directory(cache, stamp, errors)
    if cached is not None and stamp - cached[1] < _DIRECTORY_FRESHNESS:
        return *cached, "cached"
    try:
        payload = _sec_request(session, _TICKERS_URL, "sec_tickers", deadline)
        try:
            index = _ticker_index(payload)
        except ValueError as exc:
            raise _SourceFailure("sec_tickers", "invalid_response") from exc
    except _SourceFailure as exc:
        if cached is None:
            raise
        errors.append(exc.error)
        return *cached, "stale"
    observed = utc_now()
    try:
        if monotonic() < deadline:
            _create_local_db_dir(cache)
            cache.put(_DIRECTORY_SOURCE, "us", payload, scope=observed.isoformat(timespec="microseconds"),
                      at=observed)
    except _CACHE_ERRORS:
        errors.append(_error("sec_tickers_cache", "write_failed"))
    return index, observed, "live"


def _page(payload) -> tuple[list, int, bool]:
    if not isinstance(payload, dict) or not isinstance(payload.get("hits"), dict):
        raise _SourceFailure("sec_efts", "invalid_response")
    envelope = payload["hits"]
    hits = envelope.get("hits")
    if not isinstance(hits, list):
        raise _SourceFailure("sec_efts", "invalid_response")
    total = envelope.get("total")
    total = total.get("value") if isinstance(total, dict) else total
    if type(total) is not int or total < 0:
        raise _SourceFailure("sec_efts", "invalid_response")
    shards = payload.get("_shards")
    incomplete = bool(payload.get("timed_out") or (isinstance(shards, dict) and shards.get("failed")))
    return hits, total, incomplete


class _MalformedHit(ValueError):
    """An EFTS hit lacks fields needed to interpret it safely."""


class _Filing(NamedTuple):
    form: str
    filed: str
    accession: str
    document: str
    cik: int | None
    label: str


def _parse_filing(hit: Any, cutoff: date) -> _Filing | None:
    src = hit.get("_source") if isinstance(hit, dict) else None
    if not isinstance(src, dict):
        raise _MalformedHit
    form = src.get("form")
    filed = src.get("file_date")
    if not isinstance(form, str) or not form.strip() or not isinstance(filed, str) or not _DATE.fullmatch(filed):
        raise _MalformedHit
    try:
        filing_day = date.fromisoformat(filed)
    except ValueError as exc:
        raise _MalformedHit from exc
    if form not in _FORMS:
        return None

    hit_id = hit.get("_id")
    prefix, _, document = hit_id.partition(":") if isinstance(hit_id, str) else ("", "", "")
    accession = src.get("adsh") or prefix
    if not isinstance(accession, str) or not _ACCESSION.fullmatch(accession):
        raise _MalformedHit
    if filing_day > cutoff:
        return None
    if prefix != accession or not _FILENAME.fullmatch(document):
        document = f"{accession}-index.htm"

    ciks, display = src.get("ciks"), src.get("display_names")
    cik = _cik(ciks[0]) if isinstance(ciks, list) and ciks else None
    label = display[0] if isinstance(display, list) and display and isinstance(display[0], str) else ""
    display_cik = _DISPLAY_CIK.search(label)
    if cik is None and display_cik:
        cik = _cik(display_cik[1])
    if cik is None and not label.strip():
        raise _MalformedHit
    return _Filing(form, filed, accession, document, cik, label)


def _evidence(hit: dict, filing: _Filing, theme: str, issuers, names, excluded: set[str]) -> dict | None:
    form, filed, accession, document, cik, label = filing
    if cik is None:
        matches = names.get(_name_key(label)) or names.get(_name_key(_DISPLAY_TICKERS.sub("", label)), set())
        if len(matches) == 1:
            cik = next(iter(matches))
    issuer = issuers.get(cik)
    if issuer is None or excluded.intersection(issuer.symbols):
        return None

    filing_url = f"{_ARCHIVE}/{cik}/{accession.replace('-', '')}/{document}"
    highlight = hit.get("highlight")
    fragments = highlight.get("doc_text", []) if isinstance(highlight, dict) else []
    snippet = next((cleaned for text in fragments if isinstance(text, str)
                    and (cleaned := " ".join(unescape(re.sub(r"<[^>]*>", "", text)).split()))),
                   "") if isinstance(fragments, list) else ""
    return {
        "symbol": issuer.symbols[0], "company_name": issuer.name, "cik": f"{cik:010d}",
        "filing_date": filed, "form": form, "filing_url": filing_url,
        "evidence_kind": "sec_highlight" if snippet else "sec_full_text_match",
        "evidence_snippet": (snippet or f'SEC full-text match for "{theme}" in this {form} filing.')[:400],
        "relevance_score": _positive(hit.get("_score")),
    }


def _filing_rank(candidate: dict) -> tuple:
    return candidate["relevance_score"] or 0.0, candidate["filing_date"], candidate["evidence_kind"] == "sec_highlight"


def _search(theme: str, cutoff: _Cutoff, exclude: bool, maximum: int, deadline: float, agent: str,
            live: bool) -> dict:
    errors = []
    result = {"watchlist_status": "not_checked", "watchlist_excluded": False,
              "ticker_directory": None, "pages_searched": 0, "errors": errors, "candidates": []}
    directory = None
    if not live:
        cached = _cached_directory(MarketCache(), cutoff.instant, errors)
        if cached is None:
            errors.append(_error("sec_tickers", "directory_unavailable_as_of"))
            return {**result, "search_failed": True}
        directory = (*cached, "cached")
    excluded, watchlist_status, watchlist_error = _watchlist(exclude, live=live)
    result.update(watchlist_status=watchlist_status, watchlist_excluded=watchlist_status == "applied")
    if watchlist_error:
        errors.append(watchlist_error)
    if cutoff.filing_day < _EDGAR_START:
        return result

    params = {
        "q": theme, "forms": ",".join(_FORMS), "dateRange": "custom",
        "startdt": max(_EDGAR_START, cutoff.filing_day - _LOOKBACK).isoformat(),
        "enddt": cutoff.filing_day.isoformat(),
    }
    candidates: dict[str, dict] = {}
    offset = 0
    malformed_count = 0
    try:
        with requests.Session() as session:
            session.headers.update({"Accept": "application/json", "User-Agent": agent})
            for _ in range(_MAX_PAGES):
                payload = _sec_request(session, _EFTS_URL, "sec_efts", deadline, params={**params, "from": offset})
                hits, total, incomplete = _page(payload)
                result["pages_searched"] += 1
                if incomplete:
                    errors.append(_error("sec_efts", "partial_response"))
                if not hits:
                    if total > offset:
                        errors.append(_error("sec_efts", "empty_hits_page", total=total, offset=offset))
                        result["search_failed"] = not candidates
                    break
                offset += len(hits)
                filings = []
                for hit in hits:
                    try:
                        filing = _parse_filing(hit, cutoff.filing_day)
                    except _MalformedHit:
                        malformed_count += 1
                        continue
                    if filing is not None:
                        filings.append((hit, filing))
                if filings:
                    if directory is None:
                        directory = _directory(session, deadline, errors)
                    (issuers, names), _, _ = directory
                    for hit, filing in filings:
                        candidate = _evidence(hit, filing, theme, issuers, names, excluded)
                        if candidate is None:
                            continue
                        prior = candidates.get(candidate["symbol"])
                        if prior is None or _filing_rank(candidate) > _filing_rank(prior):
                            candidates[candidate["symbol"]] = candidate
                if len(candidates) >= maximum or offset >= total:
                    break
            else:
                errors.append(_error("sec_efts", "page_limit_reached"))
    except _SourceFailure as exc:
        errors.append(exc.error)
        result["search_failed"] = not candidates
    if malformed_count:
        errors.append(_error("sec_efts", "malformed_hits", count=malformed_count))
        if malformed_count == offset:
            result["search_failed"] = True
    if directory is not None:
        _, observed, source = directory
        result["ticker_directory"] = {
            "status": source, "observed_at": observed.isoformat(), "basis": "sec_company_tickers",
        }
    result["candidates"] = sorted(candidates.values(), key=_filing_rank, reverse=True)
    return result


def _positive(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _quote_values(info: dict, symbol: str) -> dict:
    if (info.get("currency") != "USD" or info.get("quoteType") not in (None, "EQUITY")
            or normalize_symbol(info.get("symbol") or symbol) != symbol):
        return {}
    price = _positive(info.get("regularMarketPrice"))
    volume = _positive(info.get("averageDailyVolume3Month")) or _positive(info.get("averageVolume"))
    return {"price": price, "market_cap": _positive(info.get("marketCap")),
            "avg_dollar_volume": _positive(price * volume) if price is not None and volume is not None else None}


def _market_quote(symbol: str, anchor: datetime, live: bool, deadline: float,
                  issuer_cik: str | None = None) -> tuple[dict, list[dict]]:
    cache = MarketCache()
    issues: list[dict] = []
    lookup_at = utc_now() if live else anchor
    # Form 4 的调用方已按 SEC 目录核对主体。以 CIK 隔离复用代码及来源不明的旧快照。
    revision = f"cik:{issuer_cik}" if issuer_cik is not None else ""
    try:
        row = cache.latest(_QUOTE_SOURCE, symbol, revision, at=lookup_at, include_expired=True)
        if (row is not None and isinstance(row.value, dict)
                and (not live or lookup_at - datetime.fromtimestamp(row.stored_at, UTC) <= _QUOTE_FRESHNESS)):
            return row.value, issues
    except _CACHE_ERRORS:
        issues.append(_error("market_cache", "read_failed", symbol=symbol))
    if not live:
        return {}, issues

    import yfinance as yf
    from yfinance.exceptions import YFException, YFRateLimitError
    from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS

    if monotonic() >= deadline:
        issues.append(_error("market", "deadline_exceeded", symbol=symbol))
        return {}, issues
    try:
        info = yf.Ticker(symbol).get_info()
    except (*MARKET_TRANSPORT_ERRORS, YFException, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        # 数据源限制与单只股票缺价要分开。只传递结构化原因，不暴露原始请求或响应。
        status = getattr(getattr(exc, "response", None), "status_code", None)
        code = "quote_unavailable"
        if isinstance(exc, YFRateLimitError) or status == 429:
            code = "rate_limited"
        elif status == 403:
            code = "access_denied"
        issues.append(_error("market", code, symbol=symbol))
        return {}, issues
    if issuer_cik is not None:
        returned = info.get("symbol") if isinstance(info, dict) else None
        if not isinstance(returned, str) or normalize_symbol(returned) != symbol:
            return {}, issues
    quote = _quote_values(info, symbol) if isinstance(info, dict) else {}
    if not any(quote.values()):
        return {}, issues
    received = utc_now()
    quote["market_observed_at"] = received.isoformat()
    try:
        if monotonic() < deadline:
            _create_local_db_dir(cache)
            cache.put(_QUOTE_SOURCE, symbol, quote, scope=received.isoformat(timespec="microseconds"),
                      revision=revision, ttl=None, at=received)
    except _CACHE_ERRORS:
        issues.append(_error("market_cache", "write_failed", symbol=symbol))
    return quote, issues


def market_cap_band(cap: int | float | None) -> str:
    """美元总市值，分段采用左闭右开区间，供应链和 Form 4 使用同一口径。"""
    return ("unknown" if cap is None else "micro" if cap < 300_000_000
            else "small" if cap < 2_000_000_000 else "mid" if cap < 10_000_000_000 else "large")


def _screen(quote: dict) -> dict:
    cap = _positive(quote.get("market_cap"))
    volume = _positive(quote.get("avg_dollar_volume"))
    return {
        "price": _positive(quote.get("price")), "market_cap": cap, "avg_dollar_volume": volume,
        "market_currency": "USD" if quote else None, "market_observed_at": quote.get("market_observed_at"),
        "liquidity_basis": "quote_price_times_average_share_volume" if volume is not None else None,
        "market_cap_band": market_cap_band(cap),
        "liquidity_screen": ("unknown" if volume is None else "liquid" if volume >= _MIN_DOLLAR_VOLUME
                             else "thin"),
    }


def _screen_rank(candidate: dict) -> tuple:
    liquidity = {"liquid": 2, "unknown": 1, "thin": 0}
    return (liquidity[candidate["liquidity_screen"]], candidate["market_cap_band"] in ("small", "mid"),
            *_filing_rank(candidate))


def _headlines(theme: str, anchor: datetime) -> dict:
    from openinvest.core.config import load_config
    from openinvest.services.radar_adapter import _discover_db_files, load_trendradar_items

    words = set(re.findall(r"\w+", theme.casefold()))
    items = []
    with read_only_storage():
        path = load_config().intel.trendradar_path
        if not path:
            return {"status": "not_configured", "items": []}
        db_files = [db_file for db_file in _discover_db_files(path) if db_file.is_file()]
        if not db_files:
            raise _SourceFailure("news", "database_unavailable")
        hits = load_trendradar_items(path, window_hours=168, as_of=anchor, strict_snapshot=True)
        if not hits:
            # An empty result still requires a table with readable headlines.
            for db_file in db_files:
                with sqlite_snapshot(db_file, timeout=5.0) as db:
                    if db is not None and db.execute(
                        "SELECT 1 FROM sqlite_schema AS tbl JOIN pragma_table_xinfo(tbl.name) AS col"
                        " WHERE tbl.type = 'table' AND tbl.name IN ('news_items', 'rss_items')"
                        " AND col.name = 'title' COLLATE NOCASE LIMIT 1"
                    ).fetchone():
                        break
            else:
                raise _SourceFailure("news", "invalid_data")
    for hit in hits:
        text = f'{hit["title"]} {hit["snippet"]}'.casefold()
        if words and words.issubset(re.findall(r"\w+", text)) and hit["url"].startswith(("https://", "http://")):
            items.append({**{key: hit[key] for key in ("title", "url", "source")},
                          "visible_at": max(hit["visible_at"], hit["last_seen_at"])})
    unique = {}
    for item in sorted(items, key=lambda item: item["visible_at"], reverse=True):
        unique.setdefault(item["url"], item)
    return {"status": "ok", "items": list(unique.values())[:3]}


def _attach_context(result: dict, cutoff: _Cutoff, as_of: str | None, deadline: float) -> None:
    errors = result["errors"]
    news = _submit(_headlines, result["theme"], cutoff.instant)
    quotes = {candidate["symbol"]: _submit(_market_quote, candidate["symbol"], cutoff.instant, as_of is None,
                                           deadline)
              for candidate in result["candidates"][:_MAX_MARKET_LOOKUPS]}
    for candidate in result["candidates"]:
        symbol = candidate["symbol"]
        quote = {}
        if symbol in quotes:
            try:
                quote, issues = _result(quotes[symbol], deadline, "market")
                errors.extend(issues)
            except _SourceFailure as exc:
                errors.append({**exc.error, "symbol": symbol})
        candidate.update(_screen(quote))
    try:
        result["news_context"] = _result(news, deadline, "news")
        return
    except _SourceFailure as exc:
        errors.append(exc.error)
    except (sqlite3.Error, OSError):
        errors.append(_error("news", "read_failed"))
    except (ValueError, IndexError, KeyError, TypeError):
        errors.append(_error("news", "invalid_data"))
    result["news_context"] = {"status": "unavailable", "items": []}


def _secure_audit_files(path: Path) -> None:
    os.chmod(path, 0o600)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.chmod(path.with_name(path.name + suffix), 0o600)
        except FileNotFoundError:
            pass  # SQLite can remove sidecars when its last connection closes.


def _save_snapshot(snapshot_id: str, snapshot: dict, discovered: datetime, deadline: float) -> None:
    # Account-specific selection and search themes stay out of any shared market cache.
    if monotonic() >= deadline:
        raise _SourceFailure("audit_snapshot", "deadline_exceeded")
    path = INVEST_ROOT / "db" / "supply-chain-discovery.sqlite3"
    cache = MarketCache(path=path)
    if os.name == "posix":
        _create_local_db_dir(cache)
        # SQLite uses the database mode for new sidecars.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        _secure_audit_files(path)
    try:
        cache.put(_AUDIT_SOURCE, snapshot_id, snapshot, at=discovered)
    finally:
        if os.name == "posix":
            _secure_audit_files(path)


def discover_supply_chain(
    theme: str, exclude_watchlist: bool = True, max_candidates: int = DEFAULT_MAX_CANDIDATES,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Return evidence-backed candidates and a handoff to the four-role committee."""
    started = monotonic()
    deadline = started + _WALL_BUDGET
    now = utc_now()
    result: dict[str, Any] = {
        "theme": theme, "as_of": as_of, "candidates": [], "count": 0, "pages_searched": 0, "errors": [],
        "watchlist_excluded": False, "watchlist_status": "not_checked", "ticker_directory": None,
        "news_context": {"status": "unavailable", "items": []}, "audit_snapshot_id": None,
        "audit_snapshot_status": "empty",
        "committee_handoff": {
            "tools": ["prepare_committee", "run_committee"],
            "instructions": "For a selected symbol, add it with track_asset if it is outside strategy.target_assets. "
                            "Then call prepare_committee(symbol=...) or run_committee for fundamental and risk review.",
        },
    }
    core_failed = False
    try:
        theme = " ".join(theme.split()) if isinstance(theme, str) else ""
        if not 1 <= len(theme) <= MAX_THEME_LENGTH:
            raise ValueError(f"theme must contain 1 to {MAX_THEME_LENGTH} characters")
        if type(max_candidates) is not int or not 1 <= max_candidates <= MAX_CANDIDATES:
            raise ValueError(f"max_candidates must be an integer between 1 and {MAX_CANDIDATES}")
        if not isinstance(exclude_watchlist, bool):
            raise ValueError("exclude_watchlist must be a boolean")
        cutoff = _cutoff(as_of, now)
    except ValueError as exc:
        result["errors"].append(_error("input", "invalid_argument", message=str(exc)))
        return {**result, "status": "error", "degraded": True, "discovered_at": now.isoformat()}

    result.update(theme=theme, as_of=cutoff.as_of, filing_cutoff_date=cutoff.filing_day.isoformat())
    try:
        agent = _sec_user_agent()
        sec_deadline = min(deadline, started + _SEC_BUDGET)
        search = _submit(_search, theme, cutoff, exclude_watchlist, max_candidates, sec_deadline, agent,
                         as_of is None)
        result.update(_result(search, sec_deadline, "sec"))
        core_failed = result.pop("search_failed", False)
    except _SourceFailure as exc:
        result["errors"].append(exc.error)
        core_failed = True
    screen_defaults = _screen({})
    for candidate in result["candidates"]:
        candidate.update(screen_defaults)
    if not core_failed:
        context_started = monotonic()
        context_deadline = deadline - 1.0
        if context_started < context_deadline:
            _attach_context(result, cutoff, as_of, min(context_deadline, context_started + _CONTEXT_BUDGET))
        else:
            result["errors"].extend([
                _error("market", "deadline_exceeded"),
                _error("news", "deadline_exceeded"),
            ])
    result["candidates"] = sorted(result["candidates"], key=_screen_rank, reverse=True)[:max_candidates]

    discovered = utc_now()
    result["discovered_at"] = discovered.isoformat()
    if as_of is None:
        result["as_of"] = result["discovered_at"]
    if result["ticker_directory"]:
        result["ticker_directory"]["observed_after_as_of"] = (
            datetime.fromisoformat(result["ticker_directory"]["observed_at"]) > (
                discovered if as_of is None else cutoff.instant
            )
        )
        if result["ticker_directory"]["observed_after_as_of"]:
            result["errors"].append(_error("sec_tickers", "directory_observed_after_as_of"))
    for candidate in result["candidates"]:
        candidate["discovered_at"] = result["discovered_at"]
    result["count"] = len(result["candidates"])
    if any(c["liquidity_screen"] == "unknown" or c["market_cap_band"] == "unknown" for c in result["candidates"]):
        result["errors"].append(_error("market", "screen_incomplete"))
    if result["candidates"]:
        snapshot_id = uuid4().hex
        snapshot = {key: result[key] for key in ("theme", "as_of", "filing_cutoff_date", "discovered_at",
                                                "ticker_directory", "watchlist_status", "watchlist_excluded",
                                                "candidates", "news_context")}
        saved = _submit(_save_snapshot, snapshot_id, snapshot, discovered, deadline)
        try:
            _result(saved, deadline, "audit_snapshot")
            result.update(audit_snapshot_id=snapshot_id, audit_snapshot_status="stored")
        except _SourceFailure as exc:
            result["errors"].append(exc.error)
            if saved is not None and exc.error["code"] == "deadline_exceeded":
                result.update(audit_snapshot_id=snapshot_id, audit_snapshot_status="unconfirmed")
            else:
                result["audit_snapshot_status"] = "unavailable"
        except _CACHE_ERRORS:
            result["errors"].append(_error("audit_snapshot", "write_failed"))
            result["audit_snapshot_status"] = "unavailable"
    degraded = bool(result["errors"])
    return {**result, "status": "error" if core_failed else "degraded" if degraded else "ok", "degraded": degraded}
