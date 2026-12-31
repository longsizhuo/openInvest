"""按 SEC 日主索引采集整个市场的原始 Form 4，不根据自选股或持仓预筛。"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path

from openinvest.services import discovery_radar as radar
from openinvest.services import form4_market as market
from openinvest.services import supply_chain_discovery as sec

_INDEX_LIMIT = 16 * 1024 * 1024
_FILE = re.compile(r"edgar/data/([0-9]{1,10})/([0-9]{10}-[0-9]{2}-[0-9]{6})\.txt")
_HEADER = "cik|companyname|formtype|datefiled|filename"


@dataclass
class Filing:
    filed: date
    ids: set[str] = field(default_factory=set)


def _read(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("文件超出大小限制")
    return content


def parse_master(payload: bytes, day: date) -> tuple[dict[str, Filing], dict]:
    """以申报编号去重。保留发行人与申报人的索引 CIK，用于核对正文。"""
    if len(payload) > _INDEX_LIMIT or b"\x00" in payload:
        raise ValueError("日索引过大或格式无效")
    entries = {}
    amendments = set()
    found = False
    dated_header = False
    rows = originals = 0
    # 公司名称可能使用不同编码。识别键和路径均为 ASCII，不用名称合并发行人。
    for line_no, line in enumerate(payload.removeprefix(b"\xef\xbb\xbf").decode("latin-1").split("\n"), 1):
        line = line.strip()
        if not found:
            if line.startswith("Last Data Received:"):
                raw = " ".join(line.partition(":")[2].split())
                month = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[day.month - 1]
                if raw not in {f"{month} {day.day}, {day.year}", f"{month} {day.day:02d}, {day.year}"}:
                    raise ValueError("日索引头部日期与请求不符")
                dated_header = True
            found = line.replace(" ", "").lower() == _HEADER
            continue
        if not line or not line.strip("-"):
            continue
        cols = [s.strip() for s in line.rsplit("|", 3)]
        if len(cols) != 4 or "|" not in cols[0]:
            raise ValueError(f"日索引第 {line_no} 行字段不完整")
        identity, form, filed_day, path = cols
        rows += 1
        if form not in {"4", "4/A"}:
            continue
        # SEC 的日索引按发布日划分，会包含补发的早期文件，正文与该行自己的申报日核对。
        filed = date.fromisoformat(filed_day)
        if filed > day or (not dated_header and filed != day):
            raise ValueError(f"日索引第 {line_no} 行申报日与请求不符")
        match = _FILE.fullmatch(path)
        if not match:
            raise ValueError(f"日索引第 {line_no} 行 Form 4 归档路径无效")
        cik, accession = match.groups()
        if form == "4/A":
            amendments.add(accession)
            continue
        originals += 1
        item = entries.setdefault(accession, Filing(filed))
        if item.filed != filed or radar._cik(identity.split("|", 1)[0].strip()) != radar._cik(cik):
            raise ValueError("日索引同一编号日期冲突或主体与归档路径不符")
        item.ids.add(radar._cik(cik))
    if not found or not rows or amendments.intersection(entries):
        raise ValueError("需要有效且非空的 EDGAR 每日 master 索引")
    return entries, {"index_rows": rows, "original_filings": len(entries),
                     "duplicate_rows": originals - len(entries), "amendments_excluded": len(amendments),
                     "earlier_filing_dates": sum(item.filed < day for item in entries.values())}


def _verified_times(path: Path | None, entries: dict) -> dict[str, datetime]:
    """允许部分编号有可信公开时刻。其余文件仅从实际观测时刻生效。"""
    if path is None:
        return {}
    result = {}
    try:
        for line in _read(path, _INDEX_LIMIT).splitlines():
            row = json.loads(line)
            accession = row["accession"]
            stamp = radar._instant(row["filed_at"])
            if accession not in entries or accession in result or stamp > datetime.now(UTC):
                raise ValueError("编号或时刻无效")
            result[accession] = stamp
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("公开时间表必须逐行提供当日原始申报的唯一编号及带时区的公开时刻") from exc
    return result


def _processed(entries: dict[str, Filing], times: dict) -> set[str]:
    db = radar._database()
    if not db.exists():
        return set()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # 按本轮编号查已有记录，不在每次日采集时把历年申报全部读入内存。
        known = {}
        keys = list(entries)
        for offset in range(0, len(keys), 500):
            batch = keys[offset:offset + 500]
            clause = ",".join("?" for _ in batch)
            receipts = {}
            if "form4_scans" in tables:
                for row in conn.execute(f"SELECT * FROM form4_scans WHERE accession IN ({clause})", batch):
                    receipt = radar._Receipt(*row)
                    key = receipt.accession
                    item = entries[key]
                    # 补发索引可以只列申报人。若列出双方，则必须包含已核实的发行人。
                    if ((receipt.filing_day and receipt.filing_day != item.filed.isoformat())
                            or item.filed > radar._instant(receipt.visible_at).astimezone(radar.EASTERN).date()
                            or (len(item.ids) > 1 and receipt.issuer not in item.ids)
                            or receipt.basis not in {"verified", "indexed", "observed"}
                            or receipt.outcome not in {"eligible", "excluded"}):
                        raise ValueError(f"日索引与已有回执冲突（{key}）")
                    receipts[key] = receipt
                    known[key] = receipt.visible_at
            # 单独导入的旧数据可能没有回执。只核对已有证据，不能将旧的本地时间升级为已核实时间。
            purchases = set()
            if "discovery_candidates" in tables:
                for key, stamp, issuer, buyer in conn.execute(
                    f"SELECT DISTINCT accession,filed_at,issuer,buyer FROM discovery_candidates "
                    f"WHERE accession IN ({clause})", batch,
                ):
                    if (not entries[key].ids.issubset({issuer, buyer})
                            or known.get(key, stamp) != stamp
                            or (key in receipts and receipts[key].issuer != issuer)
                            or entries[key].filed > radar._instant(stamp).astimezone(radar.EASTERN).date()):
                        raise ValueError(f"日索引或回执与已有买入冲突（{key}）")
                    known[key] = stamp
                    purchases.add(key)
            if any((r.outcome == "eligible") != (k in purchases) for k, r in receipts.items()):
                raise ValueError("日采集回执与已有买入结论冲突，请检查研究库")
    if any(key in known and radar._instant(known[key]) != stamp for key, stamp in times.items()):
        raise ValueError("提供的时间与已有可见时刻冲突，请单独核实，未覆盖历史数据")
    return set(known)


def _download(accession: str, ids: set[str]) -> bytes:
    paths = sorted(ids)
    for cik in paths:
        try:
            return sec.fetch_sec_submission(cik, accession, max_bytes=radar.MAX_SUBMISSION)
        except sec.SecArchiveError as exc:
            # 只有 404 可以尝试索引中同一编号的另一路径，拒绝访问和限流均不得换路径重试。
            if exc.code != 404 or cik == paths[-1]:
                raise
    raise ValueError("缺少索引路径")


def _prefetch(entries: dict, pending: list[str], directory: Path | None):
    """在线最多预取四份，仍共用 SEC 进程级限速器。数据库仅由主线程写入。"""
    if directory is not None:
        for key in pending:
            yield key, None
        return
    source = iter(pending)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = deque((key, pool.submit(_download, key, entries[key].ids)) for key in islice(source, 4))
        while jobs:
            yield jobs.popleft()
            key = next(source, None)
            if key is not None:
                jobs.append((key, pool.submit(_download, key, entries[key].ids)))


def _collect(entries: dict, directory: Path | None, times: dict, limit: int | None, done: set[str]) -> dict:
    # 一份申报出现两个以上不同 CIK 时，不属于单一发行人和单一申报人的筛选范围。
    joint = {key for key, entry in entries.items() if len(entry.ids) > 2}
    pending = sorted(set(entries) - done - joint)
    report = {"already_processed": len(entries) - len(pending) - len(joint), "joint_excluded": len(joint),
              "inserted": 0, "no_purchase": 0,
              "observed_only": 0, "verified": 0, "failed": 0, "remaining": len(pending),
              "failure_examples": [], "excluded_future": 0, "excluded_future_examples": []}
    transport_failures = 0
    for accession, task in _prefetch(entries, pending[:limit], directory):
        item = entries[accession]
        ids = item.ids
        stop = False
        try:
            if directory is None:
                payload = task.result()
            else:
                payload = _read(directory / (accession + ".txt"), radar.MAX_SUBMISSION)
            transport_failures = 0
            # 未核实的快照仅从下载完成后可见。绝不把日期零点、接收时间当成披露时刻。
            visible = times.get(accession) or datetime.now(UTC)
            basis = "verified" if accession in times else "observed"
            future = False
            try:
                _, rows, accepted, issuer = radar._edgar_record(
                    payload, visible, None, indexed=(item.filed, accession, ids),
                )
            except radar.FutureTradeDate as exc:
                # 仅核过身份和原件时间的异常交易日可与历史回填一样整份排除，不反复下载。
                if exc.accepted is None:
                    raise
                future = True
                rows, accepted, issuer = [], exc.accepted, exc.issuer
            # 补发索引日期可能更晚，回执必须保留文件头里核对过的原始申报日。
            receipt = radar._Receipt(accession, item.filed.isoformat(), issuer, visible.isoformat(timespec="microseconds"),
                                     basis, accepted.astimezone(UTC).isoformat(), "eligible" if rows else "excluded")
            saved = radar._store([(receipt, rows)])
        except sec.SecArchiveError as exc:
            reason = str(exc.code)
            # 单个连接中断留待断点续跑。连续三次网络失败停止本轮，拒绝访问或限流则立即停止。
            if exc.code == "transport_error":
                transport_failures += 1
                stop = transport_failures >= 3
            else:
                transport_failures = 0
                stop = exc.code not in (404, "response_too_large")
        except FileNotFoundError:
            reason = "file_missing"
        except (ValueError, OverflowError):
            reason = "invalid_or_unsupported"
        else:
            report["inserted"] += saved["inserted_filings"]
            report["already_processed"] += saved["duplicate_filings"]
            report["no_purchase"] += saved["skipped_filings"]
            if future:
                report["excluded_future"] += 1
                if len(report["excluded_future_examples"]) < 10:
                    report["excluded_future_examples"].append(accession)
            report["verified" if basis == "verified" else "observed_only"] += 1
            report["remaining"] -= 1
            continue
        report["failed"] += 1
        if len(report["failure_examples"]) < 10:
            report["failure_examples"].append({"accession": accession, "reason": reason})
        if stop:
            report["stopped_on"] = reason
            break
    return report


def scan_form4(day: str, *, index: Path | None = None, filings_dir: Path | None = None,
               filed_times: Path | None = None, limit: int | None = None, caps: Path | None = None,
               refresh_caps: bool = False, as_of: str | None = None,
               min_cap_usd: int = market.MIN_CAP, max_cap_usd: int = market.MAX_CAP) -> dict:
    """一轮只处理一个完整申报日。支持断点重跑，索引覆盖和滚动窗口的筛选分开报告。"""
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError("请指定 YYYY-MM-DD 格式的美东申报日")
    session_day = date.fromisoformat(day)
    today = datetime.now(radar.EASTERN).date()
    if not date(2003, 7, 1) <= session_day < today:
        raise ValueError("仅采集已结束的美东申报日")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("每轮上限须为正整数")
    if (index is None) != (filings_dir is None):
        raise ValueError("离线采集必须同时指定 --index 和 --filings-dir")
    if filings_dir is not None and not filings_dir.is_dir():
        raise ValueError("申报目录不存在")
    if refresh_caps and (caps is not None or as_of is not None):
        raise ValueError("回放或使用本地市值时不能同时刷新实时行情")
    if as_of is not None:
        radar._instant(as_of)
    market.cap_filter(min_cap_usd, max_cap_usd)
    data = _read(index, _INDEX_LIMIT) if index is not None else sec.fetch_sec_master(session_day)
    entries, stats = parse_master(data, session_day)
    times = _verified_times(filed_times, entries)
    # 先复核旧编号，避免续采冲突时已经导入本次配套的市值。
    done = _processed(entries, times)
    cap_report = {"inserted": market.import_caps(caps)} if caps is not None else {}
    stats.update(_collect(entries, filings_dir, times, limit, done))
    if refresh_caps and "stopped_on" not in stats:
        cap_report = market.refresh_caps(radar.get_discovery_radar()["candidates"])
    filtered = radar.get_discovery_radar(as_of=as_of, min_cap_usd=min_cap_usd, max_cap_usd=max_cap_usd)
    counts = filtered["market_cap_filter"]
    incomplete = (stats["remaining"] or counts["missing"] or counts["stale"] or counts["ambiguous_symbol"]
                  or cap_report.get("unavailable") or cap_report.get("unverified"))
    return {"status": "partial" if incomplete else "ok", "filing_day": day,
            "index_source": "local" if index is not None else "sec_daily_master",
            "collection": stats, "cap_import": cap_report, "radar": filtered}
