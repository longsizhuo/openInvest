"""回放本地 Form 4 多人买入。行情、市值和日历由用户显式提供，读取过程不联网。"""
from __future__ import annotations

import csv
import math
import re
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby
from pathlib import Path

from openinvest.calc.discovery_returns import HORIZONS, distribution, event_returns
from openinvest.services import discovery_radar as radar
from openinvest.services import form4_history as history
from openinvest.services import form4_market as market
from openinvest.services.symbol_map import normalize_symbol

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}")

# 仅接收整段名称和常见面值后缀。证券名称包含普通股字样，并不代表买入了普通股。
_CLASS = r"class [a-z0-9]{1,6}(?:[-.][0-9]{1,2})?"
_NAME = r"(?:(?:non[ -]?)?voting )?(?:common(?: stock| shares?)?|ordinary shares?)"
_USD = r"(?:us)?\$(?:[0-9]*\.)?[0-9]+"
_COMMON = re.compile(
    rf"(?:{_CLASS} {_NAME}|{_NAME}(?:,? (?:{_CLASS}|\({_CLASS}\)))?)"
    rf"(?:,? (?:no par value|par value {_USD}|{_USD} par value)(?: per share)?)?",
    re.IGNORECASE | re.ASCII,
)


@dataclass
class _CommonStock:
    directory: Path
    filings: int = 0
    transactions: int = 0
    included: int = 0
    missing_title: int = 0
    sha256_matched: int = 0

    def summary(self) -> dict:
        return {"filings": self.filings, "transactions": self.transactions, "included": self.included,
                "not_matched": self.transactions - self.included - self.missing_title, "missing_title": self.missing_title}

    def read(self, conn: sqlite3.Connection, interval: list[str], indexed: bool) -> set[tuple[str, int]]:
        """只核对本次回测可用的回执。预热期也要逐笔过滤，才能还原首次达标日。"""
        from openinvest.services.form4_scan import read_submission

        chosen = set()
        # 兼容只读旧库，缺摘要的记录只能核对字段，不能用本次文件补写原始证据。
        stored = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='form4_originals'").fetchone()
        join = "LEFT JOIN form4_originals o USING(accession)" if stored else ""
        digest = "o.sha256" if stored else "NULL"
        records = conn.execute(
            f"""SELECT d.accession,d.seq,d.filed_at,d.traded,d.issuer,d.symbol,d.buyer,d.amount,
                      s.filing_day,s.accepted_at,{digest}
               FROM discovery_candidates d JOIN form4_scans s USING(accession) {join}
               WHERE d.filed_at BETWEEN ? AND ? AND (s.basis='verified' OR (? AND s.basis='indexed'))
               ORDER BY d.accession,d.seq""", (*interval, indexed),
        )
        for key, batch in groupby(records, lambda r: r[0]):
            if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", key):
                raise ValueError("研究库中的申报编号无效")
            reference = list(batch)
            _, _, stamp, _, issuer, _, _, _, day, accepted, expected = reference[0]
            raw = read_submission(self.directory, key)
            if raw is None:
                raise ValueError(f"缺少核对证券名称的原件（{key}）")
            if expected is not None:
                if radar._original_sha256(raw) != expected:
                    raise ValueError(f"原件摘要与研究库不符（{key}）")
                self.sha256_matched += 1
            titles: list[str] = []
            item, rows, received, _ = radar._edgar_record(raw, radar._instant(stamp), (issuer, key), titles=titles)
            if not accepted and radar._declared_at(conn, key) not in (None, received.astimezone(UTC)):
                raise ValueError(f"接收时刻与原件不符（{key}）")
            # 不能仅靠编号拼接。即使同一申报人有多笔交易，也要核对每一行和文件头。
            if (rows != [r[:8] for r in reference] or len(titles) != len(rows)
                    or (day and day != item["filing_day"]) or (accepted and radar._instant(accepted) != received)):
                raise ValueError(f"原件的申报信息或买入明细与研究库不符（{key}）")
            self.filings += 1
            self.transactions += len(rows)
            for seq, title in enumerate(titles):
                # 兼容面值或股类前的逗号两侧多余空格，保留标点以免拼接不同证券。
                if not title:
                    self.missing_title += 1
                elif len(title) <= 256 and _COMMON.fullmatch(" ".join(title.split()).replace(" ,", ",")):
                    chosen.add((key, seq))
        self.included = len(chosen)
        return chosen


def _calendar(path: Path, start: date, as_of: date) -> list[date]:
    sessions = [date.fromisoformat(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line]
    if (not sessions or any(d.weekday() >= 5 for d in sessions)
            or any(not 1 <= (b - a).days <= 7 for a, b in zip(sessions, sessions[1:]))
            or sessions[0] > start + timedelta(days=6) or sessions[-1] < as_of - timedelta(days=6)):
        raise ValueError("请提供完整、有序、无重复的美股交易日历")
    return sessions


def _prices(path: Path, sessions: list[date], as_of: date, benchmark: str) -> dict:
    import pandas as pd

    dates = set(sessions)
    values = defaultdict(dict)
    owners: dict[tuple[date, str], str] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        if next(reader, None) != ["date", "issuer_cik", "symbol", "adj_close_usd"]:
            raise ValueError("复权收盘价表头有误")
        for n, row in enumerate(reader, 2):
            try:
                day, issuer, symbol, amount = row
                d = date.fromisoformat(day)
                if d > as_of:
                    continue
                value = float(amount)
                if d not in dates or not _SYMBOL.fullmatch(symbol) or not (math.isfinite(value) and 0 < value <= 1e12):
                    raise ValueError
                key = (radar._cik(issuer) if issuer else "", symbol)
                if d in values[key]:
                    raise ValueError
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"第 {n} 行复权价无效、重复或不在交易日历中") from exc
            # 基准行无发行人。个股按交易日核对归属，允许同一代码跨日更换主体。
            if issuer and owners.setdefault((d, normalize_symbol(symbol)), key[0]) != key[0]:
                raise ValueError(f"第 {n} 行复权价与同日记录冲突，同一股票代码对应多个发行人")
            values[key][d] = value
    if ("", benchmark) not in values:
        raise ValueError("行情中缺少指定基准")
    return {k: pd.Series(list(v.values()), index=pd.to_datetime(list(v))).sort_index() for k, v in values.items()}


def _caps(path: Path) -> dict:
    histories = defaultdict(dict)
    for issuer, symbol, at, value, source in market.read_caps(path):
        quotes = histories[issuer, symbol]
        if at in quotes and quotes[at] != (value, source):
            raise ValueError("同一主体同时刻存在冲突的市值快照")
        quotes[at] = value, source
    return {key: sorted(values.items()) for key, values in histories.items()}


def _match(event: dict, history: list, bounds: dict) -> str:
    cutoff = radar._instant(event["signal_at"])
    pos = bisect_right(history, cutoff.isoformat(timespec="microseconds"), key=lambda row: row[0])
    if not pos:
        return "missing"
    observed, (value, source) = history[pos - 1]
    event.update(market_cap_usd=value, market_observed_at=observed, market_cap_source=source)
    return market.cap_status(value, observed, cutoff, bounds)


def _validate_window(start: date, end: date, min_score: int, window_days: int) -> None:
    if (start > end or start < date(1994, 1, 1) or (end - start).days > 366 * 35
            or type(min_score) is not int or not 2 <= min_score <= 100
            or type(window_days) is not int or not 1 <= window_days <= 90):
        raise ValueError("日期范围、人数或窗口无效")


def signals(start: date, end: date, *, allow_index_times: bool = False, min_score: int = 2,
            window_days: int = 7, review: history.AmendmentReview | None = None,
            common: _CommonStock | None = None) -> tuple[list[dict], dict]:
    """美东日末首次达标才计一次。先回放前一日，避免把跨区间的持续信号重复当作新事件。"""
    _validate_window(start, end, min_score, window_days)
    if review is not None and not allow_index_times:
        raise ValueError("修订对照需要显式允许日索引时间")
    db = radar._database()
    if not db.exists():
        return [], {}
    events = []
    previous = set()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "discovery_candidates" not in tables:
            return [], {}
        first = datetime.combine(start - timedelta(days=window_days), time.min, radar.EASTERN)
        last = datetime.combine(end, time.max, radar.EASTERN)
        interval = [d.astimezone(UTC).isoformat(timespec="microseconds") for d in (first, last)]
        join = "LEFT JOIN form4_scans s USING(accession)" if "form4_scans" in tables else ""
        clock = "COALESCE(s.basis,'unverified')" if join else "'unverified'"
        coverage = dict(conn.execute(
            f"""SELECT {clock}, COUNT(DISTINCT accession) FROM discovery_candidates {join}
                WHERE filed_at BETWEEN ? AND ? GROUP BY 1""", interval,
        ))
        included = common.read(conn, interval, allow_index_times) if common is not None and join else None
        for offset in range(-1, (end - start).days + 1):
            day = start + timedelta(days=offset)
            cutoff = datetime.combine(day, time.max, radar.EASTERN).astimezone(UTC)
            candidates = radar._candidates(conn, cutoff, window_days, min_score, include_observed=False,
                                           include_indexed=allow_index_times, included_trades=included,
                                           suspend=review.suspend if review else None)
            for row in candidates:
                if offset >= 0 and row["issuer_cik"] not in previous:
                    events.append({**row, "signal_day": day.isoformat(), "signal_at": cutoff.isoformat()})
            previous = {row["issuer_cik"] for row in candidates}
    return events, coverage


def backtest_form4(start: date, end: date, as_of: date, *, sessions: Path, prices: Path, benchmark: str = "IWM",
                   caps: Path | None = None, all_caps: bool = False, min_cap_usd: int = market.MIN_CAP,
                   max_cap_usd: int = market.MAX_CAP, allow_index_times: bool = False, details: bool = False,
                   min_score: int = 2, window_days: int = 7,
                   amendment_quarters: list[Path] | None = None, index_dir: Path | None = None,
                   common_stock_originals: Path | None = None) -> dict:
    """按事件归因。默认仅纳入已核实公开时刻，只有显式选择才允许日索引时间。"""
    if end > as_of or as_of >= datetime.now(radar.EASTERN).date() or not _SYMBOL.fullmatch(benchmark):
        raise ValueError("请使用已结束的美东日期，信号区间不可超过结算日，基准代码须有效")
    if all_caps != (caps is None):
        raise ValueError("请选择历史市值文件或显式指定不筛选市值")
    if all_caps and (min_cap_usd != market.MIN_CAP or max_cap_usd != market.MAX_CAP):
        raise ValueError("不筛选市值时不能指定区间")
    bounds = market.cap_filter(min_cap_usd, max_cap_usd)
    common = None
    if common_stock_originals is not None:
        if not common_stock_originals.is_dir():
            raise ValueError("核对普通股名称需要完整申报原件目录")
        common = _CommonStock(common_stock_originals)
    review = None
    if amendment_quarters is not None or index_dir is not None:
        if not (amendment_quarters and index_dir and allow_index_times):
            raise ValueError("修订对照需同时提供 --amendment-quarters、--index-dir 和 --allow-index-times")
        _validate_window(start, end, min_score, window_days)
        review = history.indexed_amendments(amendment_quarters, index_dir, start - timedelta(days=window_days), end)
    events, clocks = signals(start, end, allow_index_times=allow_index_times,
                             min_score=min_score, window_days=window_days, review=review, common=common)
    calendar = _calendar(sessions, start, as_of)
    quotes = _prices(prices, calendar, as_of, benchmark)
    histories = _caps(caps) if caps is not None else {}
    selected = []
    for event in events:
        if event["symbol"] is None:
            # 即便不筛市值也必须先确认同一证券，不能拼接不同股票的入场和退出价。
            event["cap_status"] = "ambiguous_symbol"
            continue
        key = (event["issuer_cik"], event["symbol"])
        status = "unfiltered" if all_caps else _match(event, histories.get(key, []), bounds)
        event["cap_status"] = status
        if status not in {"matched", "unfiltered"}:
            continue
        event.update(event_returns(date.fromisoformat(event["signal_day"]), calendar, as_of,
                                   quotes.get(key), quotes["", benchmark]))
        selected.append(event)
    coverage = Counter(row["cap_status"] for row in events)
    usable = clocks.get("verified", 0) + (clocks.get("indexed", 0) if allow_index_times else 0)
    report = {
        "signal_type": radar.SIGNAL, "status": "ok" if usable else "no_eligible_timestamps",
        "start": start.isoformat(), "end": end.isoformat(), "as_of": as_of.isoformat(),
        "benchmark": benchmark, "entry": "next_session_close", "exit": "first_session_on_or_after_calendar_target",
        "return_basis": "adjusted_close_usd_gross", "window_days": window_days, "min_score": min_score,
        "calendar_validation": "supplied_sessions_structural_only",
        "return_coverage_note": "Complete priced events only; missing exits may bias results; overlapping events are not independent.",
        "filing_clocks_including_warmup": clocks, "allow_index_times": allow_index_times,
        "signals": len(events), "selected": len(selected), "cap_status_counts": dict(sorted(coverage.items())),
        "cap_bounds": None if all_caps else {"min_inclusive": min_cap_usd, "max_exclusive": max_cap_usd,
                                             "max_age_hours": bounds["max_age_hours"]},
        "horizons": {f"{days}d": distribution(selected, days) for days in HORIZONS},
    }
    if common is not None:
        report["common_stock_filter"] = common.summary()
        report["original_checks"] = {"sha256_matched": common.sha256_matched,
                                     "fields_only": common.filings - common.sha256_matched}
    if review is not None:
        report["amendment_review"] = review.summary(details)
        if usable and review.incomplete:
            report["status"] = "partial"
    if details:
        report["events"] = events
    return report
