"""从 SEC 的季度原表回填历史买入。日索引时间和已核实的公开时间分别标记。"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import re
import zipfile
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import TextIOWrapper
from pathlib import Path

from openinvest.services import discovery_radar as radar
from openinvest.services.form4_scan import parse_master

_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")


@dataclass
class _Purchase:
    filed: date
    issuer: str
    symbol: str
    buyer: str
    trades: list[tuple[date, str]] = field(default_factory=list)


def _day(value: str) -> date:
    # 季表日期形如 31-DEC-2025，不能依赖主机当前语言。
    day, month, year = value.upper().split("-")
    return date(int(year), _MONTHS.index(month) + 1, int(day))


def _table(archive: zipfile.ZipFile, name: str, *fields: str):
    # 只流式读取三个固定表，不解压到用户选择的目录。
    member = name + ".tsv"
    if archive.namelist().count(member) != 1 or archive.getinfo(member).file_size > 256 * 1024**2:
        raise ValueError(f"季度文件缺表、重名或超限（{name}）")
    with archive.open(member, mode="r") as raw, TextIOWrapper(raw, encoding="utf-8-sig", newline="") as lines:
        rows = csv.reader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(rows, [])
        columns = ("ACCESSION_NUMBER", *fields)
        if any(header.count(col) != 1 for col in columns):
            raise ValueError(f"季度表头不完整（{name}）")
        indices = [header.index(k) for k in columns]
        for n, row in enumerate(rows, 2):
            if len(row) != len(header) or not _ACCESSION.fullmatch(row[indices[0]]):
                raise ValueError(f"季度表 {name} 第 {n} 行不完整")
            yield tuple(row[i].strip() for i in indices)


def _quarter(archive: zipfile.ZipFile, start: date, end: date, stats: Counter, *,
             with_originals: bool = False) -> dict[str, _Purchase]:
    forms = {}
    for key, kind, stamp, issuer, ticker in _table(
        archive, "SUBMISSION", "DOCUMENT_TYPE", "FILING_DATE", "ISSUERCIK", "ISSUERTRADINGSYMBOL",
    ):
        if kind not in {"4", "4/A"} or not start <= (filed := _day(stamp)) <= end:
            continue
        if kind == "4/A":
            stats["amendments_excluded"] += 1
            continue
        if key in forms:
            raise ValueError("季度表中存在重复申报编号")
        forms[key] = filed, radar._cik(issuer), ticker.upper()
    stats["original_filings"] += len(forms)
    owners = defaultdict(list)
    for key, buyer, roles in _table(archive, "REPORTINGOWNER", "RPTOWNERCIK", "RPTOWNER_RELATIONSHIP"):
        if key in forms:
            owners[key].append((buyer, {part.strip() for part in roles.split(",")}))
    eligible = {}
    for key, (filed, issuer, symbol) in forms.items():
        if len(owners[key]) != 1:
            stats["not_single_owner"] += 1
            continue
        buyer, roles = owners[key][0]
        if not (roles & {"Director", "Officer"}):
            stats["not_director_or_officer"] += 1
            continue
        if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol) or symbol in {"NONE", "N/A"}:
            stats["invalid_symbol"] += 1
            continue
        eligible[key] = _Purchase(filed, issuer, symbol, radar._cik(buyer))
    nominated = set()
    for key, code, direction, swap, stamp, price, quantity in _table(
        archive, "NONDERIV_TRANS", "TRANS_CODE", "TRANS_ACQUIRED_DISP_CD", "EQUITY_SWAP_INVOLVED",
        "TRANS_DATE", "TRANS_PRICEPERSHARE", "TRANS_SHARES",
    ):
        if key not in eligible or (code, direction) != ("P", "A") or swap.lower() not in {"0", "false"}:
            continue
        # 季度表可能把小额单价舍入为零。核对原件时不能据此提前淘汰整份申报。
        if with_originals:
            nominated.add(key)
        cost, size = radar._positive(price), radar._positive(quantity)
        if not cost or not size:
            stats["invalid_amount_rows"] += 1
            continue
        try:
            traded = _day(stamp)
        except ValueError:
            stats["invalid_trade_date_rows"] += 1
            continue
        if traded > eligible[key].filed:
            stats["invalid_trade_date_rows"] += 1
            continue
        eligible[key].trades.append((traded, str(cost * size)))
    return {k: row for k, row in eligible.items() if row.trades or k in nominated}


def read_index(path: Path) -> tuple[date, datetime, bytes]:
    """核对日索引的原始字节、日期和来源。修改时间仅用于保守的日频回放。"""
    day = date.fromisoformat(path.name.removesuffix(".idx.gz"))
    info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    stamp = radar._instant(info["last_modified"])
    if "listing_time" in info or "listing_timezone" in info:
        listing = info.get("listing_time")
        zone = info.get("listing_timezone", "UTC")
        if not isinstance(listing, str) or zone not in ("UTC", "America/New_York"):
            raise ValueError("需要 SEC 目录时间及时区 UTC 或 America/New_York")
        # 目录只用于核对。由 HTTP 时刻换算美东夏令时或冬令时，不从无时区的目录值倒推时间。
        listed = datetime.strptime(listing, "%m/%d/%Y %I:%M:%S %p")
        expected = stamp.astimezone(UTC if zone == "UTC" else radar.EASTERN)
        if listed != expected.replace(tzinfo=None):
            raise ValueError("SEC 目录记录的索引时间与文件修改时间不一致")
    url = (f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/"
           f"QTR{(day.month - 1) // 3 + 1}/master.{day:%Y%m%d}.idx")
    with gzip.open(path) as raw:
        data = raw.read(16 * 1024**2 + 1)
    if (len(data) > 16 * 1024**2 or info["date"] != day.isoformat() or info["url"] != url
            or stamp.astimezone(radar.EASTERN).date() < day
            or stamp > datetime.now(UTC) or info["sha256"] != hashlib.sha256(data).hexdigest()
            or b"Daily Index of EDGAR Dissemination Feed" not in data[:256]):
        raise ValueError("日索引的日期、原文摘要或来源无效")
    return day, stamp, data


def _clocks(records: dict, start: date, index_dir: Path | None, filed_times: Path | None, stats: Counter) -> dict:
    clocks = {}
    if index_dir is not None:
        for path in sorted(index_dir.glob("*.idx.gz")):
            if path.name[:10] < start.isoformat():
                continue
            day, stamp, payload = read_index(path)
            entries, _ = parse_master(payload, day)
            stats["index_days"] += 1
            for key in entries.keys() & records.keys():
                entry, item = entries[key], records[key]
                if entry.filed != item.filed or entry.ids != {item.issuer, item.buyer}:
                    stats["index_mismatch"] += 1
                    continue
                if key not in clocks or stamp < clocks[key][0]:
                    clocks[key] = stamp, "indexed"
        if not stats["index_days"]:
            raise ValueError("没有找到对应的日索引")
    if filed_times is not None:
        seen = set()
        with filed_times.open("rb") as stream:
            for line in iter(lambda: stream.readline(4097), b""):
                if len(line) > 4096:
                    raise ValueError("单行公开时间记录过长")
                row = json.loads(line)
                key, stamp = row["accession"], radar._instant(row["filed_at"])
                if not _ACCESSION.fullmatch(key) or key in seen or stamp > datetime.now(UTC):
                    raise ValueError("公开时间或申报编号无效、重复")
                seen.add(key)
                if key not in records:
                    continue
                if stamp.astimezone(radar.EASTERN).date() < records[key].filed:
                    raise ValueError("公开时间早于申报日")
                if "accepted_at" in row and stamp < radar._instant(row["accepted_at"]):
                    raise ValueError("公开时间早于接收时刻")
                if key in clocks and stamp > clocks[key][0]:
                    raise ValueError("提供的首次公开时间晚于已知日索引时间")
                clocks[key] = stamp, "verified"
    return clocks


def _read_original(folder: Path, key: str, item: _Purchase, stamp: datetime):
    """完整原件只用申报编号定位。对照头部和 XML 后以原件的买入明细为准。"""
    plain = folder / (key + ".txt")
    zipped = folder / (key + ".txt.gz")
    if plain.is_file() and zipped.is_file():
        raise ValueError(f"同一编号存在两份原件（{key}）")
    if plain.is_file():
        stream = plain.open("rb")
    elif zipped.is_file():
        stream = gzip.open(zipped, "rb")
    else:
        return None
    with stream:
        payload = stream.read(radar.MAX_SUBMISSION + 1)
    _, rows, accepted, issuer = radar._edgar_record(
        payload, stamp, (item.issuer, key), indexed=(item.filed, key, {item.issuer, item.buyer}),
    )
    if issuer != item.issuer or any(row[5:7] != (item.symbol, item.buyer) for row in rows):
        raise ValueError(f"原件与季度表的股票代码或交易主体不一致（{key}）")
    return rows, accepted.astimezone(UTC).isoformat()


def _original_plan(records: dict[str, _Purchase], folder: Path | None) -> dict:
    """列出需核实的原件。仅按文件名判断是否已下载，导入时仍须逐份验证。"""
    filings = []
    for key, data in sorted(records.items()):
        if folder is not None and any((folder / (key + ext)).is_file() for ext in (".txt", ".txt.gz")):
            continue
        target = f"{int(data.issuer)}/{key.replace('-', '')}/{key}.txt"
        filings.append({"accession": key, "issuer_cik": data.issuer, "filing_day": data.filed.isoformat(),
                        "url": "https://www.sec.gov/Archives/edgar/data/" + target})
    return {"status": "ok", "mode": "plan_originals", "purchase_candidates": len(records),
            "present": len(records) - len(filings), "needed": len(filings), "filings": filings}


def backfill_form4(quarters: list[Path], start: date, end: date, *, index_dir: Path | None = None,
                   filed_times: Path | None = None, filings_dir: Path | None = None,
                   plan_originals: bool = False) -> dict:
    """仅从本地文件回填。缺少时间依据的编号不入库，重复运行不会累加。"""
    if not quarters or start > end or (not plan_originals and index_dir is None and filed_times is None):
        raise ValueError("需要季度压缩包、有效申报日范围及公开时间表或日索引目录")
    if plan_originals and (filed_times is not None or index_dir is not None):
        raise ValueError("清单模式不核对时间，回填时再传入时间表或日索引目录")
    if filings_dir is not None and not filings_dir.is_dir():
        raise ValueError("申报原件目录不存在")
    stats = Counter()
    records = {}
    try:
        for path in quarters:
            with zipfile.ZipFile(path) as archive:
                portion = _quarter(archive, start, end, stats, with_originals=plan_originals or filings_dir is not None)
            if portion.keys() & records.keys():
                raise ValueError("季度包之间的买入申报重复，请检查输入范围")
            records.update(portion)
        if plan_originals:
            return _original_plan(records, filings_dir)
        clocks = _clocks(records, start, index_dir, filed_times, stats)
    except (KeyError, TypeError, AttributeError, csv.Error, zipfile.BadZipFile, EOFError,
            OverflowError, zlib.error, RecursionError) as exc:
        raise ValueError("季度文件、日索引或时间表损坏") from exc
    items = []
    missing_files, excluded_dates = [], []
    for key in sorted(clocks):
        stamp, basis = clocks[key]
        data = records[key]
        visible = stamp.isoformat(timespec="microseconds")
        accepted = ""
        if filings_dir is None:
            trades = [(key, i, visible, day.isoformat(), data.issuer, data.symbol, data.buyer, amount)
                      for i, (day, amount) in enumerate(data.trades)]
        else:
            try:
                source = _read_original(filings_dir, key, data, stamp)
            except radar.FutureTradeDate as exc:
                # 原文含未来交易日，整份剔除并列明编号。其余原件损坏或身份冲突仍终止整批。
                excluded_dates.append(key)
                if exc.accepted is None:
                    raise
                trades, accepted = [], exc.accepted.astimezone(UTC).isoformat()
            except (ValueError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
                raise ValueError(f"原件校验失败（{key}）{exc}") from exc
            else:
                if source is None:
                    missing_files.append(key)
                    continue
                trades, accepted = source
                stats["checked_originals"] += 1
                if trades and not data.trades:
                    stats["recovered_from_originals"] += 1
                if not trades:
                    stats["no_original_purchase"] += 1
        # 未提供原文时，接收时间保留空值，不能以日索引时间代填。
        receipt = radar._Receipt(key, data.filed.isoformat(), data.issuer, visible, basis, accepted,
                                 "eligible" if trades else "excluded")
        items.append((receipt, trades))
        if trades:
            stats[basis] += 1
    saved = radar._store(items)
    missing = sorted(records.keys() - clocks.keys())
    return {**saved, "status": "partial" if missing or missing_files else "ok",
            "start": start.isoformat(), "end": end.isoformat(), "quarters": len(quarters), "counts": dict(stats),
            "transaction_source": "original" if filings_dir else "quarter",
            "purchase_candidates": len(records),
            "eligible_filings": saved["inserted_filings"] + saved["duplicate_filings"],
            "missing_time": len(missing), "missing_examples": missing[:10],
            "missing_originals": len(missing_files), "missing_original_examples": missing_files[:10],
            "excluded_future_filings": len(excluded_dates), "excluded_future_examples": excluded_dates[:10]}
