"""Form 4 发现器。仅显式按编号导入时联网，查询只用本地申报，不读持仓。"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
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


def _parse(record: dict, *, identity: tuple[str, str] | None = None,
           accepted: datetime | None = None) -> list[tuple]:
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
    if identity is not None and (len(owners) != 1 or len(root.findall("issuer")) != 1):
        raise ValueError("SEC 文件头与 XML 的申报人数或发行人数不一致")
    if len(owners) != 1:
        return []
    owner = owners[0]
    buyer = _cik(owner.findtext("reportingOwnerId/rptOwnerCik", "").strip())
    issuer = _cik(root.findtext("issuer/issuerCik", "").strip())
    if identity is not None and identity != (issuer, buyer):
        raise ValueError("SEC 文件头与 XML 中的发行人或申报人不匹配")
    if not any(owner.findtext("reportingOwnerRelationship/" + key, "").strip().lower() in {"1", "true"}
               for key in ("isDirector", "isOfficer")):
        return []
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
        if traded > filed.astimezone(EASTERN).date() or (accepted and traded > accepted.date()):
            raise ValueError("交易日期晚于申报日期")
        rows.append((accession, len(rows), filed.isoformat(timespec="microseconds"),
                     traded.isoformat(), issuer, symbol, buyer, str(price * shares)))
    return rows


def _database() -> Path:
    return INVEST_ROOT / "db" / "form4-radar.sqlite3"


def _edgar_record(payload: bytes, filed: datetime, expected: tuple[str, str] | None):
    """接收时间只作下限。不能用提交、交易或签字时间推断文件何时公开。"""
    if len(payload) > MAX_LINE:
        raise ValueError("EDGAR 文件超过 2 MiB")
    text = payload.decode("utf-8-sig").replace("\r\n", "\n").strip()
    header, separator, body = text.partition("</SEC-HEADER>")
    if not separator or not header.startswith("<SEC-DOCUMENT>") or not body.endswith("</SEC-DOCUMENT>"):
        raise ValueError("需要完整的 EDGAR 申报 .txt 文件")

    def field(section: str, label: str) -> str:
        values = [line.strip()[len(label):].strip() for line in section.splitlines()
                  if line.strip().startswith(label)]
        if len(values) != 1 or not values[0]:
            raise ValueError(f"EDGAR 字段缺失或重复（{label}）")
        return values[0]

    accession = field(header, "ACCESSION NUMBER:")
    if (not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
            or field(header, "<SEC-DOCUMENT>").split()[0] != accession + ".txt"
            or field(header, "<SEC-HEADER>").split()[0] != accession + ".hdr.sgml"):
        raise ValueError("EDGAR 申报编号不一致")
    if (field(header, "CONFORMED SUBMISSION TYPE:") != "4" or field(header, "PUBLIC DOCUMENT COUNT:") != "1"
            or body.count("<DOCUMENT>") != 1 or body.count("</DOCUMENT>") != 1
            or body.count("<XML>") != 1 or body.count("</XML>") != 1):
        raise ValueError("只接受单份原始 Form 4，不接受修订版或多文档申报")
    prefix, xml_body = body.split("<XML>")
    xml, suffix = xml_body.split("</XML>")
    if (not prefix.strip().startswith("<DOCUMENT>") or field(prefix, "<TYPE>") != "4"
            or not prefix.strip().endswith("<TEXT>")
            or suffix.split() != ["</TEXT>", "</DOCUMENT>", "</SEC-DOCUMENT>"]):
        raise ValueError("EDGAR 申报的文档类型或结构异常")

    identities = {}
    for part in re.split(r"(?m)(?=^(?:ISSUER|REPORTING-OWNER):[ \t]*$)", header):
        role = part.partition(":")[0]
        if role in {"ISSUER", "REPORTING-OWNER"}:
            if role in identities:
                raise ValueError("暂不支持多个发行人或申报人")
            identities[role] = _cik(field(part, "CENTRAL INDEX KEY:"))
    if set(identities) != {"ISSUER", "REPORTING-OWNER"}:
        raise ValueError("缺少 EDGAR 发行人或申报人标识")
    issuer = identities["ISSUER"]
    if expected and (_cik(expected[0]) != issuer or expected[1] != accession):
        raise ValueError("下载的申报与指定发行人或编号不符")

    stamp = field(header, "<ACCEPTANCE-DATETIME>")
    filing_day = field(header, "FILED AS OF DATE:")
    if not re.fullmatch(r"[0-9]{14}", stamp) or not re.fullmatch(r"[0-9]{8}", filing_day):
        raise ValueError("EDGAR 接收时间或申报日期格式无效")
    accepted = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=EASTERN)
    if filed < accepted or filed.astimezone(EASTERN).date() < date.fromisoformat(filing_day):
        raise ValueError("公开时刻不得早于 SEC 接收时刻或申报日")
    record = {"accession": accession, "filed_at": filed.isoformat(), "xml": xml.strip()}
    try:
        rows = _parse(record, identity=(issuer, identities["REPORTING-OWNER"]), accepted=accepted)
    except etree.XMLSyntaxError as exc:
        raise ValueError("EDGAR 申报内的 XML 不完整") from exc
    return record, rows, accepted, issuer


def import_edgar_form4(filed_at: str | None, *, path: Path | None = None,
                       from_sec: tuple[str, str] | None = None) -> dict:
    """显式选择本地文件或指定编号，联网、解析与核对均在开启写事务之前完成。"""
    if not filed_at:
        raise ValueError("请通过 --filed-at 指定已核实的带时区公开时刻")
    filed = _instant(filed_at)
    if from_sec is not None and path is None:
        from openinvest.services.supply_chain_discovery import fetch_sec_submission
        payload = fetch_sec_submission(*from_sec, max_bytes=MAX_LINE)
    elif path is not None and from_sec is None:
        with path.open("rb") as stream:
            payload = stream.read(MAX_LINE + 1)
    else:
        raise ValueError("需要且只能选择一个 EDGAR 输入源")
    record, rows, accepted, issuer = _edgar_record(payload, filed, from_sec)
    accession = record["accession"]
    return {**_store([(accession, rows)]), "accession": accession, "issuer_cik": issuer,
            "accepted_at": accepted.astimezone(UTC).isoformat(), "filed_at": filed.isoformat(),
            "source_url": f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/{accession}.txt"}


def _json_records(stream):
    for line_no, line in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), b""), 1):
        if len(line) > MAX_LINE:
            raise ValueError(f"第 {line_no} 行超过 2 MiB")
        try:
            record = json.loads(line)
            rows = _parse(record)
        except (ValueError, TypeError, OverflowError, RecursionError, etree.XMLSyntaxError) as exc:
            raise ValueError(f"第 {line_no} 行的申报无效，请核对编号、时间和 XML") from exc
        yield record["accession"], rows


def import_form4(path: Path) -> dict:
    """保留逐行导入 JSONL 的入口，大文件也只需一次读取一份申报。"""
    with path.open("rb") as stream:
        return _store(_json_records(stream))


def _store(records: Iterable[tuple[str, list[tuple]]]) -> dict:
    """整批事务导入。重放同一申报不累加，同编号内容冲突时回滚并报告行号。"""
    db = _database()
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
        for line_no, (accession, rows) in enumerate(records, 1):
            previous = conn.execute(
                "SELECT * FROM discovery_candidates WHERE accession=? ORDER BY seq", (accession,),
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
