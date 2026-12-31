"""Form 4 离线发现器。仅使用已公开的文件，不读持仓，也不改变投委会决策。"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from openinvest.paths import INVEST_ROOT

SIGNAL = "form4_cluster"
EASTERN = ZoneInfo("America/New_York")
MAX_LINE = 2 * 1024 * 1024


def _instant(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise ValueError("时间必须是带时区的 ISO 时间戳")
    try:
        instant = datetime.fromisoformat(value).astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("时间戳超出有效范围") from exc
    if instant.year == 1:
        raise ValueError("无法计算美东日期窗口")
    return instant


def _cik(value: str) -> str:
    if not re.fullmatch(r"[0-9]{1,10}", value) or not int(value):
        raise ValueError("CIK 无效")
    return value.zfill(10)


def _positive(value: str) -> Decimal | None:
    # 限制位数后再做十进制运算。不把缺价格的转让或象征性零价格计入买入金额。
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", value):
        return None
    number = Decimal(value)
    return number if number > 0 else None


def _parse(record: dict) -> list[tuple]:
    if not isinstance(record, dict):
        raise ValueError("每行须包含一份申报")
    accession = record.get("accession")
    if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("申报编号无效")
    filed = _instant(record.get("filed_at"))
    xml = record.get("xml")
    if not isinstance(xml, str) or "<!DOCTYPE" in xml or "\x00" in xml:
        raise ValueError("仅接受不含 DTD 的 Form 4 XML")
    root = etree.fromstring(xml.encode("utf-8"), parser=etree.XMLParser(
        no_network=True, resolve_entities=False, load_dtd=False, encoding="utf-8",
    ))
    if root.tag != "ownershipDocument" or root.findtext("documentType", "").strip() != "4":
        raise ValueError("首版仅支持原始 Form 4，修订版需单独核对")
    # 多申报人可能共用一笔交易，不能把同一笔钱当成多位独立买家。
    owners = root.findall("reportingOwner")
    if len(owners) != 1:
        return []
    owner = owners[0]
    if not any(owner.findtext("reportingOwnerRelationship/" + key, "").strip().lower() in {"1", "true"}
               for key in ("isDirector", "isOfficer")):
        return []
    buyer = _cik(owner.findtext("reportingOwnerId/rptOwnerCik", "").strip())
    issuer = _cik(root.findtext("issuer/issuerCik", "").strip())
    symbol = root.findtext("issuer/issuerTradingSymbol", "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol) or symbol in {"N/A", "NONE"}:
        return []

    rows = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        # 仅表一的 P 类买入。排除行权、赠与、衍生品、互换以及卖出。
        if (tx.findtext("transactionCoding/transactionCode", "").strip() != "P"
                or tx.findtext("transactionAmounts/transactionAcquiredDisposedCode/value", "").strip() != "A"
                or tx.findtext("transactionCoding/equitySwapInvolved", "0").strip().lower() not in {"0", "false"}):
            continue
        price = _positive(tx.findtext("transactionAmounts/transactionPricePerShare/value", "").strip())
        shares = _positive(tx.findtext("transactionAmounts/transactionShares/value", "").strip())
        if price is None or shares is None:
            continue
        traded = date.fromisoformat(tx.findtext("transactionDate/value", "").strip())
        if traded > filed.astimezone(EASTERN).date():
            raise ValueError("交易日期晚于申报日期")
        rows.append((accession, len(rows), filed.isoformat(timespec="microseconds"),
                     traded.isoformat(), issuer, symbol, buyer, str(price * shares)))
    return rows


def _database() -> Path:
    return INVEST_ROOT / "db" / "form4-radar.sqlite3"


def import_form4(path: Path) -> dict:
    """整批事务导入。重放同一申报不累加；同编号内容冲突时回滚并报告行号。"""
    db = _database()
    with path.open("rb") as stream:
        db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db.touch(mode=0o600, exist_ok=True)
        inserted = skipped = duplicate = 0
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS discovery_candidates (
                accession TEXT NOT NULL, seq INTEGER NOT NULL, filed_at TEXT NOT NULL,
                traded TEXT NOT NULL, issuer TEXT NOT NULL, symbol TEXT NOT NULL,
                buyer TEXT NOT NULL, amount TEXT NOT NULL, PRIMARY KEY(accession, seq))""")
            conn.execute("CREATE INDEX IF NOT EXISTS filing_time ON discovery_candidates(filed_at)")
            conn.execute("BEGIN IMMEDIATE")
            for line_no, line in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), b""), 1):
                if len(line) > MAX_LINE:
                    raise ValueError(f"第 {line_no} 行超过 2 MiB")
                try:
                    record = json.loads(line)
                    rows = _parse(record)
                except (ValueError, TypeError, OverflowError, RecursionError, etree.XMLSyntaxError) as exc:
                    raise ValueError(f"第 {line_no} 行的申报无效，请核对编号、时间和 XML") from exc
                previous = conn.execute(
                    "SELECT * FROM discovery_candidates WHERE accession=? ORDER BY seq",
                    (record["accession"],),
                ).fetchall()
                if previous:
                    if previous != rows:
                        raise ValueError(f"第 {line_no} 行与已有申报冲突，已回滚")
                    duplicate += 1
                elif not rows:
                    skipped += 1
                else:
                    conn.executemany("INSERT INTO discovery_candidates VALUES (?,?,?,?,?,?,?,?)", rows)
                    inserted += 1
    return {"status": "ok", "inserted_filings": inserted, "duplicate_filings": duplicate, "skipped_filings": skipped}


def get_discovery_radar(signal_types: list[str] | None = None, min_score: int = 2, *,
                        as_of: str | None = None, window_days: int = 7) -> dict:
    """仅回放本地申报。分数是去重后的高管及董事数，同一人的多次买入只计一票。"""
    if signal_types is not None and signal_types != [SIGNAL]:
        raise ValueError("当前仅支持 form4_cluster")
    if type(min_score) is not int or not 2 <= min_score <= 100:
        raise ValueError("min_score 需为 2 至 100 的整数")
    if type(window_days) is not int or not 1 <= window_days <= 90:
        raise ValueError("window_days 需为 1 至 90 的整数")
    end = _instant(as_of) if as_of is not None else datetime.now(UTC)
    day = end.astimezone(EASTERN).date()
    first = day - timedelta(days=window_days - 1)
    start = datetime.combine(first, datetime.min.time(), tzinfo=EASTERN).astimezone(UTC)
    result = {"status": "ok", "scope": "local_filings_only", "as_of": end.isoformat(),
              "window_days": window_days, "min_score": min_score, "score_unit": "distinct_buyers",
              "candidates": []}
    db = _database()
    if not db.exists():
        return {**result, "status": "no_data"}
    groups = {}
    # 披露时间精确到时区和秒。交易日已发生但文件尚未公开时，回放不可见。
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        for accession, issuer, symbol, buyer, amount, filed in conn.execute(
            """SELECT accession, issuer, symbol, buyer, amount, filed_at FROM discovery_candidates
               WHERE filed_at BETWEEN ? AND ? AND traded BETWEEN ? AND ? ORDER BY filed_at, accession, seq""",
            (start.isoformat(timespec="microseconds"), end.isoformat(timespec="microseconds"),
             first.isoformat(), day.isoformat()),
        ):
            group = groups.setdefault(issuer, {"buyers": set(), "amount": Decimal(0), "evidence": {}})
            group["buyers"].add(buyer)
            group["amount"] += Decimal(amount)
            group["symbol"] = symbol
            group["evidence"][accession] = {
                "filed_at": filed,
                "url": f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/{accession}-index.html",
            }
    for issuer, group in groups.items():
        score = len(group["buyers"])
        if score >= min_score:
            result["candidates"].append({
                "signal_type": SIGNAL, "issuer_cik": issuer, "symbol": group["symbol"],
                "score": score, "reported_value": str(group["amount"]),
                "evidence": list(group["evidence"].values()),
            })
    result["candidates"].sort(key=lambda item: (-item["score"], item["issuer_cik"]))
    return result
