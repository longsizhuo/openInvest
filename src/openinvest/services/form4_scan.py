"""按 SEC 日主索引采集整个市场的原始 Form 4，不根据自选股或持仓预筛。"""
from __future__ import annotations

import gzip
import hashlib
import re
import sqlite3
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path
from threading import Event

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
        content = radar._read_bounded(stream, limit + 1)
    if len(content) > limit:
        raise ValueError("文件超出大小限制")
    return content


def read_submission(folder: Path, accession: str) -> bytes | None:
    """日采集和季度回填都只接受一份原件。解压后同样受完整申报大小上限约束。"""
    plain = folder / (accession + ".txt")
    zipped = folder / (accession + ".txt.gz")
    if plain.is_file():
        if zipped.is_file():
            raise ValueError(f"同一编号存在两份原件（{accession}）")
        return _read(plain, radar.MAX_SUBMISSION)
    if not zipped.is_file():
        return None
    try:
        with gzip.open(zipped, "rb") as raw:
            payload = radar._read_bounded(raw, radar.MAX_SUBMISSION + 1)
    except (gzip.BadGzipFile, zlib.error, EOFError) as exc:
        raise ValueError("申报原件 gzip 归档损坏") from exc
    if len(payload) > radar.MAX_SUBMISSION:
        raise ValueError("EDGAR 文件超过 4 MiB")
    return payload


def read_index(path: Path) -> tuple[date, datetime, bytes]:
    """核对日索引的原始字节、日期和来源。修改时间仅用于保守的日频回放。"""
    day = date.fromisoformat(path.name.removesuffix(".idx.gz"))
    if path.name != f"{day}.idx.gz":
        raise ValueError("请使用 YYYY-MM-DD.idx.gz 日索引归档")
    try:
        info = radar._json_object(_read(path.with_suffix(".json"), 64 * 1024).decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("日索引元数据嵌套过深") from exc
    if not {"date", "url", "sha256", "last_modified"} <= info.keys():
        raise ValueError("日索引元数据缺少日期、来源、摘要或修改时间")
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
    try:
        with gzip.open(path) as raw:
            data = radar._read_bounded(raw, _INDEX_LIMIT + 1)
    except (gzip.BadGzipFile, zlib.error, EOFError) as exc:
        raise ValueError("日索引 gzip 归档损坏") from exc
    if (len(data) > _INDEX_LIMIT or info["date"] != day.isoformat() or info["url"] != url
            or stamp.astimezone(radar.EASTERN).date() < day
            or stamp > datetime.now(UTC) or info["sha256"] != hashlib.sha256(data).hexdigest()
            or b"Daily Index of EDGAR Dissemination Feed" not in data[:256]):
        raise ValueError("日索引的日期、原文摘要或来源无效")
    return day, stamp, data


def parse_master(payload: bytes, day: date) -> tuple[dict[str, Filing], dict]:
    """以申报编号去重。保留发行人与申报人的索引 CIK，用于核对正文。"""
    entries, _, stats = _master(payload, day, check_amendments=False)
    return entries, stats


def parse_amendments(payload: bytes, day: date) -> dict[str, Filing]:
    """单独核对 4/A 的日期和主体，保持日采集只返回原始申报。"""
    return _master(payload, day, check_amendments=True)[1]


def _master(payload: bytes, day: date, *, check_amendments: bool):
    if len(payload) > _INDEX_LIMIT or b"\x00" in payload:
        raise ValueError("日索引过大或格式无效")
    entries = {}
    amendments = {}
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
            item = amendments.setdefault(accession, Filing(filed))
            if not check_amendments:
                continue
        else:
            originals += 1
            item = entries.setdefault(accession, Filing(filed))
        if item.filed != filed or radar._cik(identity.split("|", 1)[0].strip()) != radar._cik(cik):
            raise ValueError("日索引同一编号日期冲突或主体与归档路径不符")
        item.ids.add(radar._cik(cik))
    if not found or not rows or amendments.keys() & entries.keys():
        raise ValueError("需要有效且非空的 EDGAR 每日 master 索引")
    return entries, amendments, {
        "index_rows": rows, "original_filings": len(entries), "duplicate_rows": originals - len(entries),
        "amendments_excluded": len(amendments), "earlier_filing_dates": sum(item.filed < day for item in entries.values()),
    }


def _verified_times(path: Path | None, entries: dict) -> dict[str, radar._PublicTime]:
    """允许部分编号有可信公开时刻。其余文件仅从实际观测时刻生效。"""
    if path is None:
        return {}
    result = {}
    try:
        for line in _read(path, _INDEX_LIMIT).splitlines():
            row = radar._json_object(line)
            accession = row["accession"]
            proof = radar._PublicTime.read(row)
            if accession not in entries or accession in result:
                raise ValueError("编号无效或重复")
            if proof.filed_at.astimezone(radar.EASTERN).date() < entries[accession].filed:
                raise ValueError("公开时间早于申报日")
            result[accession] = proof
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("请核对公开时间表的字段名和申报编号是否唯一，以及时区、申报日和接收时刻是否有效") from exc
    return result


def _processed(entries: dict[str, Filing], times: dict[str, radar._PublicTime],
               indexed_at: datetime | None = None) -> set[str]:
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
            if indexed_at is not None:
                # 已核实的原件优先。补发可沿用更早的索引回执，不能将本地观测、季表或旧记录当作已核过的原件。
                for key in purchases | receipts.keys():
                    prior = receipts.get(key)
                    if (not prior or not prior.accepted_at or not prior.filing_day or prior.basis == "observed"
                            or radar._instant(prior.visible_at) > indexed_at
                            or (prior.basis == "indexed" and key in times)):
                        raise ValueError(f"原件或时间依据与历史回放不兼容（{key}），请使用独立研究目录")
            for key in set(batch) & times.keys() & known.keys():
                received = times[key].accepted_at
                if received is None:
                    continue
                stored = receipts.get(key)
                actual = (radar._instant(stored.accepted_at) if stored and stored.accepted_at
                          else radar._declared_at(conn, key))
                if actual != received:
                    raise ValueError(f"提供的接收时刻与已有证据不符或缺少原件（{key}）")
    if any(key in known and radar._instant(known[key]) != proof.filed_at for key, proof in times.items()):
        raise ValueError("提供的时间与已有可见时刻冲突，请单独核实，未覆盖历史数据")
    return set(known)


def _download(accession: str, ids: set[str], *, cancelled: Event | None = None) -> bytes:
    paths = sorted(ids)
    for cik in paths:
        if cancelled is not None and cancelled.is_set():
            raise sec.SecArchiveError("batch_cancelled", "本批已停止，保留编号待续采")
        try:
            return sec.fetch_sec_submission(cik, accession, max_bytes=radar.MAX_SUBMISSION, cancelled=cancelled)
        except sec.SecArchiveError as exc:
            # 只有 404 可以尝试索引中同一编号的另一路径，拒绝访问和限流均不得换路径重试。
            if exc.code != 404 or cik == paths[-1]:
                raise
    raise ValueError("缺少索引路径")


def _prefetch(entries: dict, pending: list[str], directory: Path | None, cancelled: Event):
    """在线最多预取四份，仍共用 SEC 进程级限速器。数据库仅由主线程写入。"""
    if directory is not None:
        for key in pending:
            yield key, None
        return
    source = iter(pending)
    with ThreadPoolExecutor(max_workers=4) as pool:
        def schedule(key):
            return key, pool.submit(_download, key, entries[key].ids, cancelled=cancelled)

        try:
            jobs = deque(schedule(key) for key in islice(source, 4))
            while jobs:
                yield jobs.popleft()
                if not cancelled.is_set() and (key := next(source, None)) is not None:
                    jobs.append(schedule(key))
        finally:
            cancelled.set()


def _collect(entries: dict, directory: Path | None, times: dict[str, radar._PublicTime], limit: int | None,
             done: set[str], indexed_at: datetime | None = None) -> dict:
    # 一份申报出现两个以上不同 CIK 时，不属于单一发行人和单一申报人的筛选范围。
    joint = {key for key, entry in entries.items() if len(entry.ids) > 2}
    pending = sorted(set(entries) - done - joint)
    report = {"already_processed": len(entries) - len(pending) - len(joint), "joint_excluded": len(joint),
              "inserted": 0, "no_purchase": 0,
              "observed_only": 0, "verified": 0, "indexed": 0, "failed": 0, "remaining": len(pending),
              "failure_examples": [], "excluded_future": 0, "excluded_future_examples": []}
    transport_failures = 0
    cancelled = Event()
    for accession, task in _prefetch(entries, pending[:limit], directory, cancelled):
        item = entries[accession]
        ids = item.ids
        stop = False
        try:
            if directory is None:
                payload = task.result()
            else:
                payload = read_submission(directory, accession)
                if payload is None:
                    raise FileNotFoundError
            transport_failures = 0
            # 只有显式归档模式可以用已校验的日索引时刻。它始终和逐份核实的公开时刻分开。
            if accession in times:
                visible, basis = times[accession].filed_at, "verified"
            elif indexed_at is not None:
                visible, basis = indexed_at, "indexed"
            else:
                visible, basis = datetime.now(UTC), "observed"
            future = False
            joint_verified = False
            try:
                record, rows, accepted, issuer = radar._edgar_record(
                    payload, visible, None, indexed=(item.filed, accession, ids), allow_joint=True,
                )
                joint_verified = record.get("joint_excluded", False)
            except radar.FutureTradeDate as exc:
                # 仅核过身份和原件时间的异常交易日可与历史回填一样整份排除，不反复下载。
                if exc.accepted is None:
                    raise
                future = True
                rows, accepted, issuer = [], exc.accepted, exc.issuer
            if accession in times and times[accession].accepted_at not in (None, accepted.astimezone(UTC)):
                raise ValueError("接收时刻与原件不符")
            # 补发索引日期可能更晚，回执必须保留文件头里核对过的原始申报日。
            receipt = radar._Receipt(accession, item.filed.isoformat(), issuer, visible.isoformat(timespec="microseconds"),
                                     basis, accepted.astimezone(UTC).isoformat(), "eligible" if rows else "excluded")
            saved = radar._store([(receipt, rows)], originals={accession: radar._original_sha256(payload)})
        except sec.SecArchiveError as exc:
            # 按编号读取结果，实际拒绝可能来自排在后面的请求。未发出的编号留待续采，不计入失败数。
            if exc.code == "batch_cancelled":
                continue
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
            if joint_verified:
                report["joint_excluded"] += saved["skipped_filings"]
            else:
                report["no_purchase"] += saved["skipped_filings"]
            if future:
                report["excluded_future"] += 1
                if len(report["excluded_future_examples"]) < 10:
                    report["excluded_future_examples"].append(accession)
            report["observed_only" if basis == "observed" else basis] += 1
            report["remaining"] -= 1
            continue
        report["failed"] += 1
        if len(report["failure_examples"]) < 10:
            report["failure_examples"].append({"accession": accession, "reason": reason})
        if stop:
            cancelled.set()
            report.setdefault("stopped_on", reason)
            # 拒绝响应已经阻止新的预取。只收完同时在途的结果，避免丢失已成功下载的原件。
            if reason not in {"403", "429"}:
                break
    return report


def scan_form4(day: str, *, index: Path | None = None, filings_dir: Path | None = None,
               index_archive: Path | None = None,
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
    if index_archive is not None and (index is not None or refresh_caps):
        raise ValueError("日索引归档不能与普通索引或实时补价同时使用")
    if (index is None and index_archive is None) != (filings_dir is None):
        raise ValueError("离线采集需要 --index 或 --index-archive，并指定 --filings-dir")
    if filings_dir is not None and not filings_dir.is_dir():
        raise ValueError("申报目录不存在")
    if refresh_caps and (caps is not None or as_of is not None):
        raise ValueError("回放或使用本地市值时不能同时刷新实时行情")
    if as_of is not None:
        radar._instant(as_of)
    market.cap_filter(min_cap_usd, max_cap_usd)
    indexed_at = None
    if index_archive is not None:
        archive_day, indexed_at, data = read_index(index_archive)
        if archive_day != session_day:
            raise ValueError("归档日期与指定的日索引日期不一致")
        source = "local_archive"
    elif index is not None:
        data, source = _read(index, _INDEX_LIMIT), "local"
    else:
        data, source = sec.fetch_sec_master(session_day), "sec_daily_master"
    entries, stats = parse_master(data, session_day)
    times = _verified_times(filed_times, entries)
    if indexed_at is not None and any(proof.filed_at > indexed_at for proof in times.values()):
        raise ValueError("公开时间不得早于申报日或晚于已知日索引时间")
    # 先复核旧编号，避免续采冲突时已经导入本次配套的市值。
    done = _processed(entries, times, indexed_at)
    cap_report = {"inserted": market.import_caps(caps)} if caps is not None else {}
    stats.update(_collect(entries, filings_dir, times, limit, done, indexed_at))
    if refresh_caps and "stopped_on" not in stats:
        cap_report = market.refresh_caps(radar.get_discovery_radar()["candidates"])
    filtered = radar.get_discovery_radar(as_of=as_of, min_cap_usd=min_cap_usd, max_cap_usd=max_cap_usd)
    counts = filtered["market_cap_filter"]
    incomplete = (stats["remaining"] or counts["missing"] or counts["stale"] or counts["ambiguous_symbol"]
                  or cap_report.get("unavailable") or cap_report.get("unverified"))
    return {"status": "partial" if incomplete else "ok", "filing_day": day,
            "index_source": source,
            "collection": stats, "cap_import": cap_report, "radar": filtered}
