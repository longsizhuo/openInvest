"""发现雷达的美元市值快照。联网更新是显式操作，历史查询不触发补价。"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

import requests

from openinvest.services import discovery_radar as radar
from openinvest.services import supply_chain_discovery as sec
from openinvest.services.symbol_map import normalize_symbol

MIN_CAP = 300_000_000
MAX_CAP = 10_000_000_000
MAX_INTEGER = 2**53 - 1
MAX_AGE = timedelta(hours=24)


def cap_filter(lower: int | None, upper: int | None) -> dict:
    for amount in (lower, upper):
        if amount is not None and (type(amount) is not int or not 0 < amount <= MAX_INTEGER):
            raise ValueError("市值边界须为正整数美元")
    if lower is not None and upper is not None and lower >= upper:
        raise ValueError("市值下限须小于上限")
    return {"min_usd_inclusive": lower, "max_usd_exclusive": upper,
            "max_age_hours": int(MAX_AGE.total_seconds() // 3600),
            "matched": 0, "missing": 0, "stale": 0, "ambiguous_symbol": 0,
            "out_of_range": 0, "below_min": 0, "at_or_above_max": 0}


def _snapshot(item: dict) -> tuple:
    if not isinstance(item, dict) or item.get("currency") != "USD":
        raise ValueError("仅接受 USD 市值快照")
    issuer = item.get("issuer_cik")
    symbol = item.get("symbol")
    amount = item.get("market_cap_usd")
    source = item.get("source")
    if not isinstance(issuer, str) or not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol):
        raise ValueError("发行人 CIK 或股票代码无效")
    if type(amount) is not int or not 0 < amount <= MAX_INTEGER:
        raise ValueError("市值须为正整数美元")
    if not isinstance(source, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", source):
        raise ValueError("请提供不含凭证的简短来源标识")
    observed = radar._instant(item.get("observed_at"))
    return radar._cik(issuer), symbol, observed.isoformat(timespec="microseconds"), amount, source


def _save(snapshots) -> int:
    db = radar._database()
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS form4_caps (
            issuer TEXT NOT NULL, symbol TEXT NOT NULL, observed_at TEXT NOT NULL,
            amount INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(issuer, symbol, observed_at))""")
        conn.execute("BEGIN IMMEDIATE")
        for row in snapshots:
            old = conn.execute("SELECT amount,source FROM form4_caps WHERE issuer=? AND symbol=? AND observed_at=?",
                               row[:3]).fetchone()
            if old is None:
                conn.execute("INSERT INTO form4_caps VALUES (?,?,?,?,?)", row)
            elif old != row[3:]:
                raise ValueError("同一主体同时刻市值或来源冲突，本批快照已回滚")
        return conn.total_changes


def read_caps(path: Path):
    """来源文件中的时间必须是首次获知该值的时间，不能用交易日零点代替。"""
    with path.open("rb") as stream:
        for n, line in enumerate(iter(lambda: stream.readline(4097), b""), 1):
            try:
                if len(line) > 4096:
                    raise ValueError("行过长")
                yield _snapshot(radar._json_object(line))
            except (ValueError, TypeError, OverflowError, RecursionError) as exc:
                raise ValueError(f"第 {n} 行市值快照无效，请核对字段名是否重复以及币种、来源、时点和金额是否有效") from exc


def import_caps(path: Path) -> int:
    return _save(read_caps(path))


def cap_status(amount: int, at: str, cutoff: datetime, counts: dict) -> str:
    """实时查询和历史回放共用市值区间和有效期规则。"""
    age = cutoff - radar._instant(at)
    if age < timedelta(0):
        raise ValueError("市值快照晚于信号时间")
    if age > MAX_AGE:
        return "stale"
    if counts["min_usd_inclusive"] is not None and amount < counts["min_usd_inclusive"]:
        return "below_min"
    if counts["max_usd_exclusive"] is not None and amount >= counts["max_usd_exclusive"]:
        return "at_or_above_max"
    return "matched"


def screen(db: Path, candidates: list[dict], end: datetime, counts: dict) -> list[dict]:
    """同一个 CIK 和代码下，只使用截止时刻之前最近的快照。缺失、失效和越界分别计数。"""
    matches = []
    counts["ambiguous_symbol"] = sum(c["symbol"] is None for c in candidates)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='form4_caps'").fetchone():
            counts["missing"] = len(candidates) - counts["ambiguous_symbol"]
            return []
        for candidate in candidates:
            if candidate["symbol"] is None:
                continue
            row = conn.execute(
                """SELECT amount,observed_at,source FROM form4_caps WHERE issuer=? AND symbol=?
                   AND observed_at<=? ORDER BY observed_at DESC LIMIT 1""",
                (candidate["issuer_cik"], candidate["symbol"], end.isoformat(timespec="microseconds")),
            ).fetchone()
            if not row:
                counts["missing"] += 1
                continue
            cap, at, source = row
            status = cap_status(cap, at, end, counts)
            counts[status] += 1
            if status in {"below_min", "at_or_above_max"}:
                counts["out_of_range"] += 1
            if status == "matched":
                matches.append({**candidate, "market_cap_usd": cap, "market_observed_at": at,
                                "market_cap_source": source, "market_cap_band": sec.market_cap_band(cap)})
    return matches


def _live_directory():
    deadline = monotonic() + sec._SEC_BUDGET
    agent = sec._sec_user_agent()

    def load():
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update({"Accept": "application/json", "User-Agent": agent})
            return sec._directory(session, deadline, [])

    (issuers, _), _, origin = sec._result(sec._submit(load), deadline, "sec_tickers")
    return {} if origin == "stale" else issuers


def refresh_caps(candidates: list[dict]) -> dict:
    """只为当前窗口中已达人数门槛的发行人采集市值，核对代码归属后才查价。"""
    report = {"requested": len(candidates), "received": 0, "inserted": 0, "unverified": 0, "unavailable": 0}
    candidates = [entry for entry in candidates if entry["symbol"] is not None]
    report["unverified"] = report["requested"] - len(candidates)
    if not candidates:
        return report
    try:
        directory = _live_directory()
    except sec._SourceFailure:
        return {**report, "unverified": report["requested"]}
    # 先核对完整目录。即使另一家发行人不在候选名单，也不能把同一代码的报价归给两家。
    owners = Counter(code for listing in directory.values() for code in set(listing.symbols))
    snapshots = []
    for entry in candidates:
        issuer, symbol = radar._cik(entry["issuer_cik"]), entry["symbol"]
        listing = directory.get(int(issuer))
        ticker = normalize_symbol(symbol)
        if not listing or ticker not in listing.symbols or owners[ticker] != 1:
            report["unverified"] += 1
            continue
        # 本轮遇到行情限流或拒绝后不再发起报价。保留之前的快照，继续核对其他代码的归属。
        if "stopped_on" in report:
            report["unavailable"] += 1
            report["skipped_after_stop"] += 1
            continue
        deadline = monotonic() + 12.0
        now = datetime.now(UTC)
        try:
            task = sec._submit(sec._market_quote, ticker, now, True, deadline, issuer)
            quote, issues = sec._result(task, deadline, "market")
            reason = next((e["code"] for e in issues if e["source"] == "market"
                           and e["code"] in {"rate_limited", "access_denied"}), None)
            if reason:
                report.update(stopped_on=reason, skipped_after_stop=0)
                report["unavailable"] += 1
                continue
            cap = sec._positive(quote.get("market_cap"))
            observed = radar._instant(quote.get("market_observed_at"))
            if cap is None or not cap.is_integer() or not timedelta(0) <= datetime.now(UTC) - observed <= MAX_AGE:
                raise ValueError("市值无效或已过期")
            snapshots.append(_snapshot({"issuer_cik": issuer, "symbol": symbol, "observed_at": observed.isoformat(),
                                        "market_cap_usd": int(cap), "currency": "USD", "source": "yfinance"}))
        except (sec._SourceFailure, ValueError, OSError, sqlite3.Error):
            report["unavailable"] += 1
    report["received"] = len(snapshots)
    report["inserted"] = _save(snapshots) if snapshots else 0
    return report
