"""Form 4 发现器。仅显式导入或采集时联网，查询只用本地申报和市值快照，不读持仓。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, NamedTuple
from zoneinfo import ZoneInfo

from lxml import etree

from openinvest.paths import INVEST_ROOT

SIGNAL = "form4_cluster"
EASTERN = ZoneInfo("America/New_York")
MAX_LINE = 2 * 1024 * 1024
# 授权书扫描图可能超过主文档大小。整份申报仍受 SEC 下载器的单文件上限约束。
MAX_SUBMISSION = 4 * 1024 * 1024


class FutureTradeDate(ValueError):
    """原始申报中包含晚于接收或公开日期的买入。"""

    def __init__(self, accepted: datetime | None, issuer: str):
        super().__init__("交易日期晚于申报日期")
        self.accepted = accepted
        self.issuer = issuer


class _Receipt(NamedTuple):
    """买入明细可以为空，已核对的申报仍须保留身份、时间依据和筛选结论。"""

    accession: str
    filing_day: str
    issuer: str
    visible_at: str
    basis: str
    accepted_at: str
    outcome: str

    def agrees_with(self, other: _Receipt) -> bool:
        # JSONL 没有 EDGAR 文件头。可缺少申报日和接收时间，不能覆盖或推翻已有证据。
        return (self.accession == other.accession and self.issuer == other.issuer
                and self.visible_at == other.visible_at and self.basis == other.basis
                and self.outcome == other.outcome
                and (not self.filing_day or not other.filing_day or self.filing_day == other.filing_day)
                and (not self.accepted_at or not other.accepted_at or self.accepted_at == other.accepted_at))


def _read_bounded(stream: BinaryIO, size: int) -> bytes:
    """分块读取至多 size 字节。调用方多取一字节判断超限，短读时仍须核对后续数据和 gzip 尾部。"""
    # 原件通常很小。直接按文件上限读取会让 gzip 在解压前就预分配数 MiB 缓冲区。
    data = BytesIO()
    while data.tell() < size:
        part = stream.read(min(64 * 1024, size - data.tell()))
        if not part:
            break
        data.write(part)
    return data.getvalue()


def _json_object(raw: str | bytes) -> dict:
    """保留键值对直到核对完字段名。重复的时间或金额不能静默采用末值。"""
    def unique(pairs: list[tuple[str, object]]) -> dict:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("同一 JSON 对象的字段名重复")
        return fields

    record = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(record, dict):
        raise ValueError("需要 JSON 对象")
    return record


def _instant(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))", value
    ):
        raise ValueError("时间必须是带时区的 ISO 时间戳")
    try:
        instant = datetime.fromisoformat(value).astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("时间戳超出有效范围") from exc
    if instant.year == 1:
        raise ValueError("无法计算美东日期窗口")
    return instant


class _PublicTime(NamedTuple):
    """可见时间与可选的接收声明。两者都按绝对时刻比较，接收时间不能代替首次公开时间。"""

    filed_at: datetime
    accepted_at: datetime | None = None

    @classmethod
    def read(cls, item: dict) -> _PublicTime:
        if not isinstance(item, dict):
            raise ValueError("公开时间记录无效")
        filed = _instant(item.get("filed_at"))
        if filed > datetime.now(UTC):
            raise ValueError("公开时刻不得晚于当前时间")
        accepted = _instant(item["accepted_at"]) if "accepted_at" in item else None
        if accepted is not None and accepted > filed:
            raise ValueError("公开时间早于接收时刻")
        return cls(filed, accepted)


def _declared_at(conn: sqlite3.Connection, accession: str) -> datetime | None:
    # 只有导入了外部接收声明的库才有此表。兼容没有该表的历史只读库。
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='form4_declared_times'").fetchone():
        return None
    row = conn.execute("SELECT accepted_at FROM form4_declared_times WHERE accession=?", (accession,)).fetchone()
    return _instant(row[0]) if row else None


def _check_acceptance(conn: sqlite3.Connection, key: str, header: str, declared: datetime | None) -> None:
    # 另存外部声明，不能把它写入原件回执。即使是排除记录或跨入口重放也必须一致。
    prior = _declared_at(conn, key)
    received = _instant(header) if header else None
    instants = {v for v in (prior, received, declared) if v is not None}
    if len(instants) > 1:
        raise ValueError(f"接收时刻与原件或已有声明冲突（{key}）")
    if declared is not None and received is None and prior is None:
        conn.execute("""CREATE TABLE IF NOT EXISTS form4_declared_times (
            accession TEXT PRIMARY KEY, accepted_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO form4_declared_times VALUES (?,?)", (key, declared.isoformat()))


def _cik(value: str) -> str:
    if not re.fullmatch(r"[0-9]{1,10}", value) or not int(value):
        raise ValueError("CIK 无效")
    return value.zfill(10)


def _positive(value: str) -> Decimal | None:
    # 限制位数后再做十进制运算。不把缺价格的转让或象征性零价格计入买入金额。
    # EDGAR 原文允许省略小数点前的零，例如 .4254。只补零，不截断小数。
    if value.startswith("."):
        value = "0" + value
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", value):
        return None
    number = Decimal(value)
    return number if number > 0 else None


def _trade_date(value: str) -> date:
    # XML 日期可附时区，但没有具体时刻。保留申报中的交易日，不转换到其他时区。
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))?", value
    )
    if not match:
        raise ValueError("交易日期格式无效")
    return date.fromisoformat(match[1])


def _security_title(tx: etree._Element) -> str:
    """仅接受唯一的纯文本名称和可选脚注引用，避免截断后把其他证券误认成普通股。"""
    labels = tx.findall("securityTitle")
    if len(labels) != 1 or (labels[0].text or "").strip():
        return ""
    values = labels[0].findall("value")
    if len(values) != 1 or len(values[0]):
        return ""
    for node in labels[0]:
        if (node.tail or "").strip():
            return ""
        if node.tag != "value" and (node.tag != "footnoteId" or len(node) or (node.text or "").strip()):
            return ""
    return (values[0].text or "").strip()


def _xml_child(parent: etree._Element, name: str) -> etree._Element | None:
    # 只在同一个父节点下检查单值字段。不同交易各有自己的日期、数量与价格。
    found = parent.findall(name)
    if len(found) > 1:
        raise ValueError(f"Form 4 XML 单值字段重复（{name}）")
    return found[0] if found else None


def _xml_text(parent: etree._Element, path: str) -> str:
    # 从外到内核对每层，避免重复的外层元素被第一个匹配值掩盖。
    for name in path.split("/"):
        child = _xml_child(parent, name)
        if child is None:
            return ""
        parent = child
    if not len(parent):
        return (parent.text or "").strip()
    if any(isinstance(child.tag, str) for child in parent):
        raise ValueError(f"Form 4 XML 单值字段包含其他元素（{path}）")
    # 注释和处理指令不属于字段内容，仍要保留其后的文字，避免读到被截断的数量或价格。
    return "".join(parent.itertext()).strip()


def _parse(record: dict, *, identity: tuple[str, str] | None = None,
           accepted: datetime | None = None, titles: list[str] | None = None) -> tuple[str, list[tuple]]:
    if not isinstance(record, dict):
        raise ValueError("每行须包含一份申报")
    accession = record.get("accession")
    if not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("申报编号无效")
    filed = _instant(record.get("filed_at"))
    if filed > datetime.now(UTC):
        raise ValueError("公开时刻不得晚于当前时间")
    xml = record.get("xml")
    if not isinstance(xml, str) or "<!DOCTYPE" in xml or "\x00" in xml:
        raise ValueError("仅接受不含 DTD 的 Form 4 XML")
    root = etree.fromstring(xml.encode("utf-8"), parser=etree.XMLParser(
        no_network=True, resolve_entities=False, load_dtd=False, encoding="utf-8",
    ))
    if root.tag != "ownershipDocument" or _xml_text(root, "documentType") != "4":
        raise ValueError("首版仅支持原始 Form 4，修订版需单独核对")
    # 多申报人可能共用一笔交易，不能把同一笔钱当成多位独立买家。
    owners = root.findall("reportingOwner")
    if not owners or len(root.findall("issuer")) != 1 or (identity is not None and len(owners) != 1):
        raise ValueError("SEC 文件头与 XML 的申报人数或发行人数不一致")
    issuer = _cik(_xml_text(root, "issuer/issuerCik"))
    if len(owners) != 1:
        return issuer, []
    owner = owners[0]
    buyer = _cik(_xml_text(owner, "reportingOwnerId/rptOwnerCik"))
    if identity is not None and identity != (issuer, buyer):
        raise ValueError("SEC 文件头与 XML 中的发行人或申报人不匹配")
    roles = {_xml_text(owner, "reportingOwnerRelationship/" + key).lower() for key in ("isDirector", "isOfficer")}
    if not roles.intersection({"1", "true"}):
        return issuer, []
    symbol = _xml_text(root, "issuer/issuerTradingSymbol").upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol) or symbol in {"N/A", "NONE"}:
        return issuer, []

    rows = []
    future = False
    last_trade = filed.astimezone(EASTERN).date()
    if accepted is not None:
        last_trade = min(last_trade, accepted.astimezone(EASTERN).date())
    table = _xml_child(root, "nonDerivativeTable")
    if table is None:
        return issuer, []
    for tx in table.findall("nonDerivativeTransaction"):
        # 只计表一的 P 类买入。和季度表一致，必须明确不涉及权益互换，缺失不能当作否。
        if (_xml_text(tx, "transactionCoding/transactionCode") != "P"
                or _xml_text(tx, "transactionAmounts/transactionAcquiredDisposedCode/value") != "A"
                or _xml_text(tx, "transactionCoding/equitySwapInvolved").lower() not in {"0", "false"}):
            continue
        price = _positive(_xml_text(tx, "transactionAmounts/transactionPricePerShare/value"))
        shares = _positive(_xml_text(tx, "transactionAmounts/transactionShares/value"))
        if price is None or shares is None:
            continue
        traded = _trade_date(_xml_text(tx, "transactionDate/value"))
        if traded > last_trade:
            # 继续核对剩余交易。若另有无法解析的日期，不得为损坏的文件写入排除回执。
            future = True
            continue
        rows.append((accession, len(rows), filed.isoformat(timespec="microseconds"),
                     traded.isoformat(), issuer, symbol, buyer, str(price * shares)))
        if titles is not None:
            # 名称只与真正写入的交易序号对齐。不要把卖出、行权或零价行的名称套到买入上。
            titles.append(_security_title(tx))
    if future:
        raise FutureTradeDate(accepted, issuer)
    return issuer, rows


def _database() -> Path:
    return INVEST_ROOT / "db" / "form4-radar.sqlite3"


def _primary_xml(body: str, declared: str) -> str:
    """只读唯一的 Form 4 主文档。授权书等附件不参与交易解析，不打开其中的链接。"""
    content = body.removesuffix("</SEC-DOCUMENT>").strip()
    parts = content.split("<DOCUMENT>")
    if parts[0] or declared != str(len(parts) - 1) or content.count("</DOCUMENT>") != len(parts) - 1:
        raise ValueError("申报文档数量或边界不匹配")
    primary = None
    for part in parts[1:]:
        metadata, mark, text = part.partition("<TEXT>")
        kinds = [line.strip()[6:].strip() for line in metadata.splitlines() if line.strip().startswith("<TYPE>")]
        if (not mark or len(kinds) != 1 or not text.strip().endswith("</DOCUMENT>")
                or text.count("</DOCUMENT>") != 1):
            raise ValueError("EDGAR 文档类型或边界异常")
        # 附件可带扩展名和短说明。部分授权书重复自身编号（EX-24.EX-24），不能因此放行其他未知类型。
        if kinds[0] == "GRAPHIC" or re.fullmatch(
            r"(?P<exhibit>EX-[0-9]+)(?:\.(?:[A-Za-z0-9]{1,12}|(?P=exhibit)))?(?:[ \t]+[^<>\r\n]{1,80})?", kinds[0],
        ):
            continue
        if kinds[0] != "4" or primary is not None:
            raise ValueError("只接受唯一的原始 Form 4 主文档")
        prefix, xml, suffix = text.partition("<XML>")
        value, close, tail = suffix.partition("</XML>")
        if (prefix.strip() or not xml or not close or "<XML>" in value
                or tail.split() != ["</TEXT>", "</DOCUMENT>"]):
            raise ValueError("EDGAR 主文档的 XML 边界异常")
        primary = value.strip()
    if not primary:
        raise ValueError("缺少原始 Form 4 主文档")
    return primary


def _submission_bytes(payload: bytes) -> bytes:
    """只消除 UTF-8 文件头和平台换行差异，保留附件、交易字段及其他空白。"""
    return payload.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")


def _original_sha256(payload: bytes) -> str:
    return hashlib.sha256(_submission_bytes(payload)).hexdigest()


def _edgar_record(payload: bytes, filed: datetime, expected: tuple[str, str] | None,
                  *, indexed: tuple[date, str, set[str]] | None = None, titles: list[str] | None = None,
                  allow_joint: bool = False):
    """接收时间只作下限。不能用提交、交易或签字时间推断文件何时公开。"""
    if len(payload) > MAX_SUBMISSION:
        raise ValueError("EDGAR 文件超过 4 MiB")
    # Keep non-UTF-8 bytes in ignored EDGAR header/exhibits reversible; validate primary XML strictly.
    text = _submission_bytes(payload).decode("utf-8", errors="surrogateescape").strip()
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
    if field(header, "CONFORMED SUBMISSION TYPE:") != "4":
        raise ValueError("不接受 Form 4 修订版")
    xml = _primary_xml(body, field(header, "PUBLIC DOCUMENT COUNT:"))
    xml = xml.encode("utf-8", errors="surrogateescape").decode("utf-8")
    if len(xml.encode("utf-8")) > MAX_LINE:
        raise ValueError("Form 4 主文档 XML 超过 2 MiB")

    identities = {}
    owners = []
    for part in re.split(r"(?m)(?=^(?:ISSUER|REPORTING-OWNER):[ 	]*$)", header):
        role = part.partition(":")[0]
        if role == "REPORTING-OWNER":
            owners.append(_cik(field(part, "CENTRAL INDEX KEY:")))
        elif role == "ISSUER":
            if role in identities:
                raise ValueError("暂不支持多个发行人")
            identities[role] = _cik(field(part, "CENTRAL INDEX KEY:"))
    if "ISSUER" not in identities or not owners or len(set(owners)) != len(owners):
        raise ValueError("缺少或重复 EDGAR 发行人或申报人标识")
    if len(owners) != 1 and not allow_joint:
        raise ValueError("暂不支持多个申报人")
    issuer = identities["ISSUER"]
    if expected and (_cik(expected[0]) != issuer or expected[1] != accession):
        raise ValueError("下载的申报与指定发行人或编号不符")

    stamp = field(header, "<ACCEPTANCE-DATETIME>")
    filing_day = field(header, "FILED AS OF DATE:")
    if not re.fullmatch(r"[0-9]{14}", stamp) or not re.fullmatch(r"[0-9]{8}", filing_day):
        raise ValueError("EDGAR 接收时间或申报日期格式无效")
    if indexed is not None:
        day, requested, ids = indexed
        # 日索引可能把同一份文件列在申报人和发行人两个 CIK 下。
        if (requested != accession or not ids or not ids.issubset({issuer, *owners})
                or (len(ids) > 1 and issuer not in ids)
                or day != date.fromisoformat(filing_day)):
            raise ValueError("日索引与申报文件的编号、主体或申报日不一致")
    accepted = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=EASTERN)
    if filed < accepted or filed.astimezone(EASTERN).date() < date.fromisoformat(filing_day):
        raise ValueError("公开时刻不得早于 SEC 接收时刻或申报日")
    record = {"accession": accession, "filed_at": filed.isoformat(), "xml": xml.strip(),
              "filing_day": date.fromisoformat(filing_day).isoformat()}
    try:
        if len(owners) > 1:
            # An incomplete daily index may omit an owner. Exclude only after header and primary XML match.
            if "<!DOCTYPE" in xml or "\x00" in xml:
                raise ValueError("仅接受不含 DTD 的 Form 4 XML")
            root = etree.fromstring(xml.encode("utf-8"), parser=etree.XMLParser(
                no_network=True, resolve_entities=False, load_dtd=False, encoding="utf-8",
            ))
            if (root.tag != "ownershipDocument" or _xml_text(root, "documentType") != "4"
                    or len(root.findall("issuer")) != 1 or _cik(_xml_text(root, "issuer/issuerCik")) != issuer):
                raise ValueError("EDGAR 联报发行人或表格类型不符")
            xml_owners = [_cik(_xml_text(owner, "reportingOwnerId/rptOwnerCik"))
                          for owner in root.findall("reportingOwner")]
            if len(xml_owners) != len(owners) or set(xml_owners) != set(owners):
                raise ValueError("EDGAR 联报申报人不符")
            record["joint_excluded"] = True
            rows = []
        else:
            _, rows = _parse(record, identity=(issuer, owners[0]), accepted=accepted, titles=titles)
    except etree.XMLSyntaxError as exc:
        raise ValueError("EDGAR 申报内的 XML 不完整") from exc
    return record, rows, accepted, issuer


def import_edgar_form4(filed_at: str | None, *, path: Path | None = None,
                       from_sec: tuple[str, str] | None = None) -> dict:
    """显式选择本地文件或指定编号，联网、解析与核对均在开启写事务之前完成。"""
    if not filed_at:
        raise ValueError("请通过 --filed-at 指定已核实的带时区公开时刻")
    filed = _instant(filed_at)
    if filed > datetime.now(UTC):
        raise ValueError("公开时刻不得晚于当前时间")
    if from_sec is not None and path is None:
        from openinvest.services.supply_chain_discovery import fetch_sec_submission
        payload = fetch_sec_submission(*from_sec, max_bytes=MAX_SUBMISSION)
    elif path is not None and from_sec is None:
        with path.open("rb") as stream:
            payload = _read_bounded(stream, MAX_SUBMISSION + 1)
    else:
        raise ValueError("需要且只能选择一个 EDGAR 输入源")
    record, rows, accepted, issuer = _edgar_record(payload, filed, from_sec)
    accession = record["accession"]
    receipt = _Receipt(accession, record["filing_day"], issuer, filed.isoformat(timespec="microseconds"),
                       "verified", accepted.astimezone(UTC).isoformat(), "eligible" if rows else "excluded")
    saved = _store([(receipt, rows)], originals={accession: _original_sha256(payload)})
    return {**saved, "accession": accession, "issuer_cik": issuer,
            "accepted_at": accepted.astimezone(UTC).isoformat(), "filed_at": filed.isoformat(),
            "source_url": f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/{accession}.txt"}


def _json_records(stream):
    for line_no, line in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), b""), 1):
        if len(line) > MAX_LINE:
            raise ValueError(f"第 {line_no} 行超过 2 MiB")
        try:
            record = _json_object(line)
            proof = _PublicTime.read(record)
            issuer, rows = _parse(record, accepted=proof.accepted_at)
            stamp = proof.filed_at.isoformat(timespec="microseconds")
        except (ValueError, TypeError, OverflowError, RecursionError, etree.XMLSyntaxError) as exc:
            raise ValueError(f"第 {line_no} 行的申报无效，请核对字段名是否重复以及编号、时间和 XML 是否有效") from exc
        yield _Receipt(record["accession"], "", issuer, stamp, "verified", "",
                       "eligible" if rows else "excluded"), rows, proof.accepted_at


def import_form4(path: Path) -> dict:
    """保留逐行导入 JSONL 的入口，大文件也只需一次读取一份申报。"""
    with path.open("rb") as stream:
        return _store(_json_records(stream))


# 原件的接收时刻在回执中。仅外部时间表或 JSONL 导入可另带一项接收声明。
_Import = tuple[_Receipt, list[tuple]] | tuple[_Receipt, list[tuple], datetime | None]


def _store(records: Iterable[_Import], *, originals: dict[str, str] | None = None) -> dict:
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
        conn.execute("""CREATE TABLE IF NOT EXISTS form4_scans (
            accession TEXT PRIMARY KEY, filing_day TEXT NOT NULL, issuer TEXT NOT NULL,
            visible_at TEXT NOT NULL, basis TEXT NOT NULL, accepted_at TEXT NOT NULL,
            outcome TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS form4_visibility ON form4_scans(basis, visible_at)")
        conn.execute("BEGIN IMMEDIATE")
        # 摘要与回执和买入明细同批提交。只认解压后的完整原件，不能用季度表或 JSONL 代填。
        if originals is not None:
            conn.execute("""CREATE TABLE IF NOT EXISTS form4_originals (
                accession TEXT PRIMARY KEY, sha256 TEXT NOT NULL CHECK(length(sha256)=64))""")
        for line_no, item in enumerate(records, 1):
            receipt, rows = item[:2]
            declared = item[2] if len(item) == 3 else None
            accession = receipt.accession
            existing = conn.execute("SELECT * FROM form4_scans WHERE accession=?", (accession,)).fetchone()
            stored = _Receipt(*existing) if existing else None
            if declared is not None or (stored and receipt.accepted_at):
                header = receipt.accepted_at or (stored.accepted_at if stored else "")
                _check_acceptance(conn, accession, header, declared)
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
                if stored is not None:
                    raise ValueError("已有回执未记录有效买入，不能用相同编号追加交易")
                conn.executemany("INSERT INTO discovery_candidates VALUES (?,?,?,?,?,?,?,?)", rows)
                inserted += 1
            # 同一批也可能先出现排除记录再出现买入。逐份写回执，任一冲突回滚整批。
            if stored is None:
                conn.execute("INSERT INTO form4_scans VALUES (?,?,?,?,?,?,?)", receipt)
            else:
                if not receipt.agrees_with(stored):
                    raise ValueError("历史回执和已有记录冲突，请在独立数据目录复核")
                # 同编号的原件可补齐 JSONL 或季度表没有的文件头。不得改变时间依据、买入结论或已有字段。
                header = (stored.filing_day or receipt.filing_day, stored.accepted_at or receipt.accepted_at)
                if header != (stored.filing_day, stored.accepted_at):
                    conn.execute("UPDATE form4_scans SET filing_day=?, accepted_at=? WHERE accession=?",
                                 (*header, accession))
            if originals is not None:
                digest = originals[accession]
                prior = conn.execute("SELECT sha256 FROM form4_originals WHERE accession=?", (accession,)).fetchone()
                if prior is None:
                    conn.execute("INSERT INTO form4_originals VALUES (?,?)", (accession, digest))
                elif prior[0] != digest:
                    raise ValueError(f"原件摘要与已有记录冲突（{accession}），已回滚")
    return {"status": "ok", "inserted_filings": inserted, "duplicate_filings": duplicate, "skipped_filings": skipped}


def _candidates(conn: sqlite3.Connection, end: datetime, window_days: int, min_score: int,
                *, include_observed: bool = True, include_indexed: bool = True,
                included_trades: set[tuple[str, int]] | None = None,
                suspend: Callable[[str, str, str, str, datetime], bool] | None = None) -> list[dict]:
    """实时查询和历史回放共用双日期窗口。修订对照仅在显式请求的回测中生效。"""
    day = end.astimezone(EASTERN).date()
    first = day - timedelta(days=window_days - 1)
    start = datetime.combine(first, datetime.min.time(), tzinfo=EASTERN).astimezone(UTC)
    bounds = (start.isoformat(timespec="microseconds"), end.astimezone(UTC).isoformat(timespec="microseconds"))
    scanned = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='form4_scans'").fetchone()
    join = "LEFT JOIN form4_scans s USING(accession)" if scanned else ""
    fields = "s.basis,s.visible_at,s.issuer,s.outcome" if scanned else "NULL,NULL,NULL,NULL"
    fields += ",s.filing_day" if scanned and suspend else ",''"
    groups = {}
    for accession, seq, issuer, symbol, buyer, amount, filed, basis, visible, receipt_issuer, outcome, filing_day in conn.execute(
        f"""SELECT d.accession,d.seq,d.issuer,d.symbol,d.buyer,d.amount,d.filed_at,{fields}
            FROM discovery_candidates d {join} WHERE d.filed_at BETWEEN ? AND ? AND d.traded BETWEEN ? AND ?
            ORDER BY d.filed_at, d.accession, d.seq""",
        (*bounds, first.isoformat(), day.isoformat()),
    ):
        # 回执丢失时无法分辨旧版手工导入和索引记录，不得将其自动升级为已核实的公开时间。
        if basis is not None and (basis not in {"verified", "observed", "indexed"} or visible != filed
                                  or receipt_issuer != issuer or outcome != "eligible"):
            raise ValueError("申报和可见时间回执不一致，请检查研究库")
        clock = basis or "unverified"
        if (clock in {"observed", "unverified"} and not include_observed) or (clock == "indexed" and not include_indexed):
            continue
        if suspend and suspend(accession, issuer, buyer, filing_day, end):
            continue
        if included_trades is not None and (accession, seq) not in included_trades:
            continue
        group = groups.setdefault(issuer, {"buyers": set(), "symbols": set(), "amount": Decimal(0), "evidence": {}})
        group["buyers"].add(buyer)
        group["amount"] += Decimal(amount)
        group["symbols"].add(symbol)
        group["evidence"][accession] = {
            {"observed": "observed_at", "indexed": "indexed_at", "unverified": "unverified_at"}.get(clock, "filed_at"): filed,
            "url": f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/{accession}-index.html",
        }
    candidates = []
    for issuer, group in groups.items():
        score = len(group["buyers"])
        if score >= min_score:
            # 改名、不同证券类别或申报笔误都可能使代码冲突。保留主体信号，不靠输入顺序猜证券。
            symbols = sorted(group["symbols"])
            candidates.append({
                "signal_type": SIGNAL, "issuer_cik": issuer, "symbol": symbols[0] if len(symbols) == 1 else None,
                **({"reported_symbols": symbols} if len(symbols) > 1 else {}),
                "score": score, "reported_value": str(group["amount"]),
                "evidence": list(group["evidence"].values()),
            })
    return sorted(candidates, key=lambda item: (-item["score"], item["issuer_cik"]))


def get_discovery_radar(signal_types: list[str] | None = None, min_score: int = 2, *,
                        as_of: str | None = None, window_days: int = 7,
                        min_cap_usd: int | None = None, max_cap_usd: int | None = None) -> dict:
    """仅回放本地申报。分数是去重后的高管及董事数，同一人的多次买入只计一票。"""
    if signal_types is not None and signal_types != [SIGNAL]:
        raise ValueError("当前仅支持 form4_cluster")
    if type(min_score) is not int or not 2 <= min_score <= 100:
        raise ValueError("min_score 需为 2 至 100 的整数")
    if type(window_days) is not int or not 1 <= window_days <= 90:
        raise ValueError("window_days 需为 1 至 90 的整数")
    end = _instant(as_of) if as_of is not None else datetime.now(UTC)
    result = {"status": "ok", "scope": "local_filings_only", "as_of": end.isoformat(),
              "window_days": window_days, "min_score": min_score, "score_unit": "distinct_buyers",
              "candidates": []}
    filtered = min_cap_usd is not None or max_cap_usd is not None
    if filtered:
        from openinvest.services.form4_market import cap_filter, screen
        result["market_cap_filter"] = cap_filter(min_cap_usd, max_cap_usd)
    db = _database()
    if not db.exists():
        return {**result, "status": "no_data"}
    # 披露时间精确到时区和秒。交易日已发生但文件尚未公开时，回放不可见。
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "discovery_candidates" not in tables:
            return {**result, "status": "no_data"}
        result["candidates"] = _candidates(conn, end, window_days, min_score)
    if filtered:
        result["candidates"] = screen(db, result["candidates"], end, result["market_cap_filter"])
    return result
