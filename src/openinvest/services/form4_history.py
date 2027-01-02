"""从 SEC 的季度原表回填历史买入。日索引时间和已核实的公开时间分别标记。"""
from __future__ import annotations

import csv
import re
import zipfile
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import TextIOWrapper
from pathlib import Path

from openinvest.services import discovery_radar as radar
from openinvest.services.form4_scan import parse_amendments, parse_master, read_index, read_submission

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
    future_filings = set()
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
            future_filings.add(key)
            continue
        eligible[key].trades.append((traded, str(cost * size)))
    # Quarter-only data cannot rehabilitate the valid half of a filing containing a future purchase.
    # When originals are requested, retain the nomination and let the original decide.
    if not with_originals:
        stats["future_trade_filings_excluded"] += len(future_filings)
        for key in future_filings:
            eligible.pop(key, None)
    return {k: row for k, row in eligible.items() if row.trades or k in nominated}


def _clocks(records: dict, start: date, index_dir: Path | None, filed_times: Path | None,
            stats: Counter) -> dict[str, tuple[radar._PublicTime, str]]:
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
                if key not in clocks or stamp < clocks[key][0].filed_at:
                    clocks[key] = radar._PublicTime(stamp), "indexed"
        if not stats["index_days"]:
            raise ValueError("没有找到对应的日索引")
    if filed_times is not None:
        seen = set()
        with filed_times.open("rb") as stream:
            for line in iter(lambda: stream.readline(4097), b""):
                if len(line) > 4096:
                    raise ValueError("单行公开时间记录过长")
                row = radar._json_object(line)
                key, proof = row["accession"], radar._PublicTime.read(row)
                stamp = proof.filed_at
                if not _ACCESSION.fullmatch(key) or key in seen:
                    raise ValueError("公开时间或申报编号无效、重复")
                seen.add(key)
                if key not in records:
                    continue
                if stamp.astimezone(radar.EASTERN).date() < records[key].filed:
                    raise ValueError("公开时间早于申报日")
                if key in clocks and stamp > clocks[key][0].filed_at:
                    raise ValueError("提供的首次公开时间晚于已知日索引时间")
                clocks[key] = proof, "verified"
    return clocks


def _check_original(payload: bytes, key: str, item: _Purchase, stamp: datetime):
    """对照头部和 XML 后以原件的买入明细为准。"""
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
    originals: dict[str, str] = {}
    missing_files, excluded_dates = [], []
    for key in sorted(clocks):
        proof, basis = clocks[key]
        stamp = proof.filed_at
        data = records[key]
        visible = stamp.isoformat(timespec="microseconds")
        accepted = ""
        if filings_dir is None:
            if proof.accepted_at is not None:
                received_day = proof.accepted_at.astimezone(radar.EASTERN).date()
                if any(day > received_day for day, _ in data.trades):
                    raise ValueError(f"季度买入日期晚于所提供的接收日期（{key}）")
            trades = [(key, i, visible, day.isoformat(), data.issuer, data.symbol, data.buyer, amount)
                      for i, (day, amount) in enumerate(data.trades)]
        else:
            try:
                payload = read_submission(filings_dir, key)
                if payload is None:
                    missing_files.append(key)
                    continue
                # 摘要取自实际解析的字节，包含因未来交易日而排除的原件。
                originals[key] = radar._original_sha256(payload)
                trades, accepted = _check_original(payload, key, data, stamp)
            except radar.FutureTradeDate as exc:
                # 原文含未来交易日，整份剔除并列明编号。其余原件损坏或身份冲突仍终止整批。
                excluded_dates.append(key)
                if exc.accepted is None:
                    raise
                trades, accepted = [], exc.accepted.astimezone(UTC).isoformat()
            except ValueError as exc:
                raise ValueError(f"原件校验失败（{key}）{exc}") from exc
            else:
                stats["checked_originals"] += 1
                if trades and not data.trades:
                    stats["recovered_from_originals"] += 1
                if not trades:
                    stats["no_original_purchase"] += 1
            if proof.accepted_at is not None and proof.accepted_at != radar._instant(accepted):
                raise ValueError(f"接收时刻与原件不符（{key}）")
        # 未提供原文时，原件回执的接收时间保留空值，不能以日索引或外部声明代填。
        receipt = radar._Receipt(key, data.filed.isoformat(), data.issuer, visible, basis, accepted,
                                 "eligible" if trades else "excluded")
        items.append((receipt, trades, proof.accepted_at))
        if trades:
            stats[basis] += 1
    saved = radar._store(items, originals=originals if filings_dir is not None else None)
    missing = sorted(records.keys() - clocks.keys())
    return {**saved, "status": "partial" if missing or missing_files else "ok",
            "start": start.isoformat(), "end": end.isoformat(), "quarters": len(quarters), "counts": dict(stats),
            "transaction_source": "original" if filings_dir else "quarter",
            "purchase_candidates": len(records),
            "eligible_filings": saved["inserted_filings"] + saved["duplicate_filings"],
            "missing_time": len(missing), "missing_examples": missing[:10],
            "missing_originals": len(missing_files), "missing_original_examples": missing_files[:10],
            "excluded_future_filings": len(excluded_dates), "excluded_future_examples": excluded_dates[:10]}


@dataclass
class AmendmentReview:
    """只记录本次回放的假设。修订可能只增加一行，不应据此覆盖原始申报。"""

    notices: dict[tuple[str, str, str], tuple[datetime, str]]
    days: int
    indexed: int
    gaps: dict[str, set[str]]
    undated: set[str] = field(default_factory=set)
    suspended: dict[str, dict] = field(default_factory=dict)

    def suspend(self, accession: str, issuer: str, buyer: str, filing_day: str, cutoff: datetime) -> bool:
        if not filing_day:
            self.undated.add(accession)
            return False
        notice = self.notices.get((issuer, buyer, filing_day))
        if not notice or notice[0] > cutoff:
            return False
        stamp, key = notice
        self.suspended[accession] = {"accession": accession, "amendment": key, "indexed_at": stamp.isoformat()}
        return True

    @property
    def incomplete(self) -> bool:
        return bool(self.undated) or any(self.gaps.values())

    def summary(self, details: bool) -> dict:
        gaps = {**self.gaps, "undated_originals": self.undated}
        report = {"mode": "suspend_from_index", "index_days": self.days, "indexed_amendments": self.indexed,
                  "suspended_filings": len(self.suspended), **{k: len(v) for k, v in gaps.items()}}
        if details:
            report["suspensions"] = [self.suspended[k] for k in sorted(self.suspended)]
            report["gap_examples"] = {k: sorted(v)[:10] for k, v in gaps.items() if v}
        return report


def _revision_rows(quarters: list[Path], start: date, end: date) -> dict:
    forms = {}
    for path in quarters:
        with zipfile.ZipFile(path) as archive:
            batch = {}
            for key, kind, ts, issuer, original in _table(
                archive, "SUBMISSION", "DOCUMENT_TYPE", "FILING_DATE", "ISSUERCIK", "DATE_OF_ORIG_SUB",
            ):
                if kind != "4/A" or not start <= (filed := _day(ts)) <= end:
                    continue
                if key in forms or key in batch:
                    raise ValueError("季度包中存在重复的 4/A 编号")
                batch[key] = (filed, radar._cik(issuer), original)
            owners = defaultdict(set)
            for key, owner in _table(archive, "REPORTINGOWNER", "RPTOWNERCIK"):
                if key in batch:
                    owners[key].add(radar._cik(owner))
            for key, (filed, issuer, original) in batch.items():
                if not owners[key]:
                    raise ValueError(f"4/A 缺少申报人（{key}）")
                forms[key] = filed, issuer, original, owners[key]
    return forms


def indexed_amendments(quarters: list[Path], index_dir: Path, start: date, end: date) -> AmendmentReview:
    """以发行人、申报人、原申报日关联。仅用日索引中可验证的修订，保留资料缺口。"""
    try:
        forms = _revision_rows(quarters, start, end)
        indexes = {}
        days = 0
        for path in sorted(index_dir.glob("*.idx.gz")):
            if not start.isoformat() <= path.name[:10] <= end.isoformat():
                continue
            day, stamp, payload = read_index(path)
            days += 1
            for key, row in parse_amendments(payload, day).items():
                if row.filed < start:
                    continue
                if key in indexes and row != indexes[key][1]:
                    raise ValueError(f"跨日日索引的修订信息冲突（{key}）")
                if key not in indexes or stamp < indexes[key][0]:
                    indexes[key] = stamp, row
    except (csv.Error, zipfile.BadZipFile, EOFError, OverflowError, zlib.error, RecursionError) as exc:
        raise ValueError("修订季度包或日索引损坏") from exc
    if not days:
        raise ValueError("未找到修订对照所需的日索引")
    notices = {}
    gaps = {"missing_index": forms.keys() - indexes.keys(), "missing_quarter": indexes.keys() - forms.keys(),
            "missing_original_date": set(), "invalid_original_date": set()}
    common = forms.keys() & indexes.keys()
    for key in sorted(common):
        filed, issuer, raw_day, owners = forms[key]
        stamp, item = indexes[key]
        if filed != item.filed or item.ids != owners | {issuer}:
            raise ValueError(f"修订季度表与日索引的主体或申报日不同（{key}）")
        # 原申报日期偶有晚于修订日期的真实记录。单列缺口，不能误删后来同一人提交的买入。
        if not raw_day:
            gaps["missing_original_date"].add(key)
            continue
        try:
            original = _day(raw_day)
        except (ValueError, OverflowError):
            gaps["invalid_original_date"].add(key)
            continue
        if original > filed:
            gaps["invalid_original_date"].add(key)
            continue
        for buyer in owners:
            match = issuer, buyer, original.isoformat()
            # 同一原申报日可能有多份修订。每份疑似原件只从最早一次已知修订起暂停。
            if match not in notices or (stamp, key) < notices[match]:
                notices[match] = stamp, key
    return AmendmentReview(notices, days, len(common), gaps)
