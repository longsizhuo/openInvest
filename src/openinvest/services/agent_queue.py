"""Agent 待办队列 —— 后端不调模型时，需要推理的活排队交给宿主 Agent（2026-10-18 插件不持 key，P2）。

两条队列，append-only jsonl（memory/.agent_queue/），只追加不改写：
- **news**：event_watch 抓到、还没归一化的新闻。Agent 用 `pending_news` 取，结构化后经
  `ingest_event` 交回（url 入库即出队）；与持仓无关的用 dismiss 掉；48h 没处理自动过期。
- **committees**：事件 / 价格触发的委员会重跑请求。Agent 用 `pending_committees` 取，
  prepare_committee → submit_committee 交卷后（当天记录的 Run at 晚于请求时间）即出队；24h 过期。

Agent 每次来取都会记 last_drain；看门狗据此判断"有待办但没人来取"（见 job_watchdog）。
"""
from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from openinvest.core.memory_store import MemoryStore, _file_lock, append_jsonl
from openinvest.utils.read_only import sqlite_reader
from openinvest.utils.symbols import safe_symbol

NEWS_TTL = timedelta(hours=48)
COMPACT_ABOVE = 5000   # 行数超过它就在入队时压掉过期行
COMMITTEE_TTL = timedelta(hours=24)
LAST_DRAIN_STATE = "agent_queue_last_drain"


def _dir(memory_root=None) -> Path:
    d = (Path(memory_root) if memory_root is not None else MemoryStore().root) / ".agent_queue"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name: str, memory_root=None) -> List[Dict[str, Any]]:
    root=Path(memory_root) if memory_root is not None else MemoryStore().root
    path = root / ".agent_queue" / name
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _now() -> datetime:
    return datetime.now().astimezone()


def _age(rec: Dict[str, Any], now: datetime) -> timedelta:
    return now - datetime.fromisoformat(rec["queued_at"])


def mark_drained() -> None:
    MemoryStore().state_set(LAST_DRAIN_STATE, _now().isoformat(timespec="seconds"))


def last_drained() -> Optional[datetime]:
    raw = MemoryStore().state_get(LAST_DRAIN_STATE)
    return datetime.fromisoformat(raw) if raw else None


# ---------- news ----------

def enqueue_news(items: Iterable[Any], *, memory_root=None) -> int:
    """event_watch 用：RawNewsItem 列表入队。已在队里（含已 dismiss）的 url 跳过——没入库的 url
    每轮都会被 event_watch 当成 unseen 再交一遍，不跳过的话队列文件每 30 分钟整批重复增长。"""
    from openinvest.services.news_collection import RawCollection

    items = list(items)
    if not items:
        return 0
    _compact_news(memory_root=memory_root)
    now = _now().isoformat(timespec="microseconds")
    owner = MemoryStore(Path(memory_root)) if memory_root is not None else MemoryStore()
    database = RawCollection(owner.data_root)
    try:
        records = database.register_inputs(
            {"url": item.url, "title": item.title, "snippet": item.snippet, "text": getattr(item, "text", ""),
             "source": item.src_name, "published_at": item.published_at, "fetched_at": item.fetched_at,
             "raw_meta": getattr(item, "raw_meta", {}), "queued_at": now}
            for item in items
        )
    finally:
        database.db.close()

    path = _dir(memory_root) / "news.jsonl"
    with _file_lock(path):
        known = {news_snapshot_id(r) for r in _read("news.jsonl", memory_root)}
        additions = []
        for item, row in zip(items, records, strict=True):
            snapshot = row["source_snapshot_id"]
            item.raw_meta = {**row.get("raw_meta", {}), "source_snapshot_id": snapshot}
            item.fetched_at = row["fetched_at"]
            item.url = row["url"]
            if snapshot not in known:
                known.add(snapshot)
                additions.append(json.dumps(row, ensure_ascii=False) + "\n")
        if additions:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.writelines(additions)
    return len(additions)


def news_content_hash(record):
    from openinvest.core.evidence_eligibility import digest
    return digest({key:record.get(key) or "" for key in ("url","title","snippet","text","published_at")})


def news_snapshot_id(record):
    return record.get("source_snapshot_id") or news_content_hash(record)


def canonical_news_inputs(*, url=None, snapshot_id=None, processing_status=None, include_excluded=False, memory_root=None):
    return list(_iter_news_inputs(
        url=url, snapshot_id=snapshot_id, processing_status=processing_status,
        include_excluded=include_excluded, memory_root=memory_root,
    ))


def _iter_news_inputs(*, url=None, snapshot_id=None, processing_status=None, include_excluded=False, memory_root=None):
    owner=MemoryStore(Path(memory_root)) if memory_root is not None else MemoryStore()
    path=owner.data_root/"db/source_snapshots.sqlite"
    if not path.exists():return
    from openinvest.core.evidence_eligibility import EvidenceIntegrityError, source_artifact_ids
    from openinvest.services.source_reporting import reporting_exclusions
    denied = reporting_exclusions(owner.data_root)
    with sqlite_reader(path) as connection:
        if connection is None or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='raw_input_snapshots'"
        ).fetchone():
            return
        clauses, values = [], []
        for column,value in (("url",url),("id",snapshot_id),("status",processing_status)):
            if value is not None:clauses.append(column+"=?");values.append(value)
        sql="SELECT payload,status FROM raw_input_snapshots"+(" WHERE "+" AND ".join(clauses) if clauses else "")+" ORDER BY rowid"
        for payload,status in connection.execute(sql,values):
            try:
                record = json.loads(payload)
                expected = record["content_sha256"]
                actual = news_content_hash(record)
            except (AttributeError, KeyError, ValueError, TypeError) as error:
                raise EvidenceIntegrityError("invalid_immutable_source_snapshot") from error
            if actual != expected:
                raise EvidenceIntegrityError("immutable_source_snapshot_digest_mismatch")
            excluded=bool(source_artifact_ids({**record.get("raw_meta",{}),"source_snapshot_id":record["source_snapshot_id"]}) & denied)
            if excluded and not include_excluded:
                if snapshot_id is not None:raise ValueError("source_snapshot_revoked")
                continue
            if snapshot_id is not None or url is not None:
                from openinvest.services.news_collection import validate_input_snapshot
                validate_input_snapshot(connection,record)
            yield {**record, "processing_status": status, "source_excluded": excluded}


def completed_news_statuses(snapshot_ids, *, memory_root):
    """Read the disposition of the sentinel's bounded batch, including withdrawn inputs."""
    import sqlite3
    from contextlib import closing
    path = MemoryStore(Path(memory_root)).data_root / 'db/source_snapshots.sqlite'
    if not snapshot_ids or not path.exists():
        return {}
    placeholders = ','.join('?' for _ in snapshot_ids)
    sql = f"SELECT id, status FROM raw_input_snapshots WHERE id IN ({placeholders}) AND status IN ('stored_or_duplicate', 'audit_only')"
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        return dict(connection.execute(sql, tuple(snapshot_ids)))


def _set_news_statuses(statuses, *, memory_root=None):
    import sqlite3
    from contextlib import closing

    owner = MemoryStore(Path(memory_root)) if memory_root is not None else MemoryStore()
    path = owner.data_root / "db/source_snapshots.sqlite"
    if not statuses or not path.exists():
        return
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "UPDATE raw_input_snapshots SET status=? WHERE id=? AND status='pending'", statuses,
        )


def set_news_status(snapshot_id, status, *, memory_root=None):
    _set_news_statuses([(status, snapshot_id)], memory_root=memory_root)


def bind_news_source(item,*,memory_root=None):
    """An agent may interpret a fetched item, but cannot edit its source text."""
    item={**item,"url":str(item.get("url") or "").strip()}
    if not item.get("url"):return None
    requested=item.get("source_snapshot_id")
    candidates=canonical_news_inputs(url=item["url"],snapshot_id=requested,memory_root=memory_root)
    if requested:
        row=next((r for r in candidates if news_snapshot_id(r)==requested),None)
        if row is None:raise ValueError("unknown source_snapshot_id")
        return row
    if candidates:
        match=next((r for r in reversed(candidates) if all((r.get(k) or "")== (item.get(k) or "") for k in ("title","snippet","published_at"))),None)
        if match is None:raise ValueError("fetched_source_content_mismatch; reuse pending_news source_snapshot_id")
        return match
    return None


def _compact_news(*,memory_root=None) -> None:
    """news.jsonl 超过 COMPACT_ABOVE 行时，锁内重写只留未过期的行。"""
    path = _dir(memory_root) / "news.jsonl"
    if not path.exists():
        return
    with _file_lock(path):
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) <= COMPACT_ABOVE:
            return
        now = _now()
        keep = [];removed=[]
        for line in lines:
            try:
                if _age(json.loads(line), now) <= NEWS_TTL:
                    keep.append(line)
                else:removed.append(line)
            except (ValueError, KeyError):
                removed.append(line)
        if not removed:
            return
        from openinvest.core.evidence_eligibility import digest
        archive = path.parent / "news_archive.jsonl"
        with _file_lock(archive), archive.open("a", encoding="utf-8", newline="\n") as output:
            for line in removed:
                row = {"raw_line": line, "sha256": digest(line), "use": "audit_only"}
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            os.fsync(output.fileno())
        from openinvest.core.memory_store import _atomic_write_text
        _atomic_write_text(path,"".join(f"{line}\n" for line in keep))


def iter_pending_news(now=None, *, include_expired=False, memory_root=None):
    """Read verified versions in queue order without retaining every article body."""
    now = now or _now()
    seen = set()
    for rec in _iter_news_inputs(processing_status="pending", memory_root=memory_root):
        snapshot = news_snapshot_id(rec)
        if not rec.get("url") or snapshot in seen:
            continue
        seen.add(snapshot)
        expired = _age(rec, now) > NEWS_TTL
        if expired and not include_expired:
            continue
        yield {**rec, "source_snapshot_id": snapshot, "status": "expired_unprocessed" if expired else "pending"}


def pending_news_items(now: Optional[datetime] = None, *, include_expired=False, memory_root=None) -> List[Dict[str, Any]]:
    return list(iter_pending_news(now, include_expired=include_expired, memory_root=memory_root))


def legacy_news_items():
    return [{**{key:value for key,value in row.items() if key!="source_snapshot_id"},
             "status":"legacy_verification_required","allowed_use":"audit_only",
             "recovery":"Reacquire the exact source through collection; old queue text is not a new verified capture."}
            for row in _read("news.jsonl") if not row.get("content_sha256")]


def pending_news(limit: int = 30, dismiss_urls: Iterable[str] = (),dismiss_source_ids: Iterable[str] = (),include_expired=False) -> Dict[str, Any]:
    """Agent 取活：先记下要 dismiss 的 url，再返回待处理新闻。"""
    now = _now()
    records=canonical_news_inputs(processing_status="pending")
    by_url={url:{news_snapshot_id(row) for row in records if row.get("url")==url} for url in set(dismiss_urls or ())}
    ambiguous=[url for url,versions in by_url.items() if len(versions)>1]
    dismiss_updates = []
    dismiss_ids_set = set(dismiss_source_ids or ())
    for record in records:
        sid = news_snapshot_id(record)
        if sid in dismiss_ids_set or (record.get("url") in by_url and record["url"] not in ambiguous):
            append_jsonl(_dir() / "news_dismissed.jsonl",
                         {"url": record["url"], "source_snapshot_id": sid, "at": now.isoformat(timespec="seconds")})
            dismiss_updates.append(("dismissed", sid))
    if dismiss_updates:
        _set_news_statuses(dismiss_updates)
    mark_drained()
    all_items=pending_news_items(now,include_expired=True)
    items=all_items if include_expired else [row for row in all_items if row["status"]!="expired_unprocessed"]
    result={"pending":len(items),"items":items[:max(1,int(limit))],"dismissal_review_required_urls":ambiguous,
            "expired_unprocessed":sum(row["status"]=="expired_unprocessed" for row in all_items),
            "recovery":"include_expired=true exposes preserved versions for current source verification; ingestion never grants learning eligibility"}
    legacy=legacy_news_items()
    result.update(legacy_verification_required=len(legacy),legacy_items=legacy[:max(1,int(limit))])
    result["revoked_source_inputs"]=sum(row["source_excluded"] for row in canonical_news_inputs(processing_status="pending",include_excluded=True))
    return result


def dispose_expired_news(
    *,
    older_than_hours: float = 48.0,
    operator: str = "operator",
    reason: str = "expired_backlog_cleanup",
    dry_run: bool = False,
    memory_root=None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Auditable bulk disposition of expired unprocessed news snapshots.

    Only closes snapshots strictly older than ``max(NEWS_TTL, older_than_hours)``.
    Active (non-expired) pending items are never touched; snapshots remain in
    ``source_snapshots.sqlite`` with ``status='dismissed'`` and a signed batch
    receipt in ``news_expired_dispositions.jsonl`` (never treated as ingestion).
    """
    from openinvest.core.evidence_eligibility import digest

    min_hours = NEWS_TTL.total_seconds() / 3600.0
    if isinstance(older_than_hours, bool) or not isinstance(older_than_hours, (int, float)) or older_than_hours < min_hours:
        raise ValueError(f"older_than_hours must be >= {min_hours:g}")
    if not isinstance(operator, str) or not operator.strip():
        raise ValueError("explicit_operator_required")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("explicit_reason_required")

    now = now or _now()
    cutoff_age = timedelta(hours=float(older_than_hours))
    expired_ids: List[str] = []
    oldest_disposed: Optional[datetime] = None
    newest_disposed: Optional[datetime] = None
    remaining_active = 0
    remaining_expired = 0

    for item in iter_pending_news(now, include_expired=True, memory_root=memory_root):
        queued = datetime.fromisoformat(item["queued_at"])
        age = now - queued
        if age > cutoff_age:
            expired_ids.append(item["source_snapshot_id"])
            oldest_disposed = min(oldest_disposed, queued) if oldest_disposed else queued
            newest_disposed = max(newest_disposed, queued) if newest_disposed else queued
        elif item["status"] == "expired_unprocessed":
            remaining_expired += 1
        else:
            remaining_active += 1

    summary: Dict[str, Any] = {
        "status": "ok",
        "dry_run": bool(dry_run),
        "older_than_hours": float(older_than_hours),
        "disposed": len(expired_ids),
        "remaining_active": remaining_active,
        "remaining_expired": remaining_expired,
        "oldest_disposed_at": oldest_disposed.isoformat() if oldest_disposed else None,
        "newest_disposed_at": newest_disposed.isoformat() if newest_disposed else None,
    }
    if dry_run or not expired_ids:
        return summary

    audit_path = _dir(memory_root) / "news_expired_dispositions.jsonl"
    payload = {
        "kind": "expired_news_batch_disposition",
        "schema_version": 1,
        "operator": operator.strip(),
        "reason": reason.strip(),
        "older_than_hours": float(older_than_hours),
        "disposed_count": len(expired_ids),
        "oldest_queued_at": summary["oldest_disposed_at"],
        "newest_queued_at": summary["newest_disposed_at"],
        "sample_ids": expired_ids[:10],
        "completed": False,
        "qualification_granted": False,
        "recorded_at": now.isoformat(),
    }
    envelope = {"payload": payload, "sha256": digest(payload)}
    with _file_lock(audit_path):
        with audit_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(envelope, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    _set_news_statuses([("dismissed", sid) for sid in expired_ids], memory_root=memory_root)
    summary["audit_sha256"] = envelope["sha256"]
    return summary


@contextmanager
def news_receipts():
    """Flush completed observations even if a later item in the batch fails."""
    completions = []

    def record(item, observation):
        snapshot = (getattr(item, "raw_meta", None) or {}).get("source_snapshot_id")
        event_id = (observation.get("event") or {}).get("event_id") or observation.get("blocked_event_id")
        status = "audit_only" if observation.get("audit_only") else "stored_or_duplicate"
        completions.append((snapshot, event_id, status))

    try:
        yield record
    finally:
        acknowledge_news_sources(completions)


def acknowledge_news_sources(completions):
    """Append durable receipts once per batch, then advance only pending snapshots."""
    statuses = {}
    for snapshot_id, event_id, status in completions:
        if snapshot_id:
            if status not in ("audit_only", "stored_or_duplicate"):
                raise ValueError("invalid_news_completion_status")
            if snapshot_id not in statuses or status == "audit_only":
                statuses[snapshot_id] = (event_id, status)
    if not statuses:
        return
    path = _dir() / "news_completions.jsonl"
    with _file_lock(path):
        recorded = {}
        if path.exists():
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    record = json.loads(line)
                    snapshot = record["source_snapshot_id"]
                    if snapshot in statuses:
                        # A replay may further restrict, but never promote, a past audit receipt.
                        status = record["status"]
                        if status not in ("audit_only", "stored_or_duplicate"):
                            raise ValueError("invalid_news_completion_status")
                        if statuses[snapshot][1] == "audit_only":
                            status = "audit_only"
                        recorded.setdefault(snapshot, status)
        additions = []
        for snapshot, (event_id, status) in statuses.items():
            if snapshot not in recorded:
                additions.append(json.dumps({
                    "source_snapshot_id": snapshot, "event_id": event_id, "status": status,
                    "recorded_at": _now().isoformat(), "qualification_granted": False,
                }) + "\n")
                recorded[snapshot] = status
        if additions:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.writelines(additions)
                stream.flush()
                os.fsync(stream.fileno())
        _set_news_statuses([(status, snapshot) for snapshot, status in recorded.items()])


def acknowledge_news_source(snapshot_id, event_id, status):
    acknowledge_news_sources([(snapshot_id, event_id, status)])


# ---------- committees ----------

def committee_dispositions(*, memory_root=None) -> List[Dict[str, Any]]:
    """Verified historical dispositions, separate from analysis completions."""
    from openinvest.core.evidence_eligibility import digest
    root = Path(memory_root) if memory_root is not None else MemoryStore().root
    path = root / '.agent_queue/committee_dispositions.jsonl'
    if not path.exists():
        return []
    requests = _read('committees.jsonl', root)
    result, previous, known = [], None, set()
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            envelope = json.loads(line)
            value = envelope['payload']
            key = (value['request_id'], value['symbol'])
            original = value['request']
            matching = [row for row in requests if row.get('id') == value['request_id']]
            valid = (envelope['sha256'] == digest(value)
                     and value['previous_sha256'] == previous and key not in known
                     and value['kind'] == 'legacy_committee_disposition' and type(value['schema_version']) is int and value['schema_version'] == 1
                     and value['disposition'] == 'historical_missed' and value['completed'] is False
                     and value['request_sha256'] == digest(original)
                     and original.get('id') == value['request_id'] and value['symbol'] in original.get('symbols', [])
                     and 'event_versions' not in original
                     and matching and all(digest(row) == value['request_sha256'] for row in matching)
                     and isinstance(value['operator'], str) and bool(value['operator'].strip())
                     and isinstance(value['reason'], str) and bool(value['reason'].strip())
                     and datetime.fromisoformat(value['recorded_at']) - datetime.fromisoformat(original['queued_at']) > COMMITTEE_TTL)
            if not valid:
                raise ValueError('invalid disposition')
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('committee_disposition_integrity_failure') from exc
        result.append(envelope)
        known.add(key)
        previous = envelope['sha256']
    return result


def record_legacy_committee_disposition(request_id, symbol, *, operator, reason, request_sha256,
                                        disposition='historical_missed', followup_reference=None,
                                        memory_root=None, now=None):
    """Explicit operator closure of a missed legacy request; never completion.

    A hash from a reviewed original request is required. Modern version-bound
    requests and requests still inside their TTL cannot use this operation.
    """
    from openinvest.core.evidence_eligibility import digest
    if (disposition != 'historical_missed' or not isinstance(operator, str) or not operator.strip()
            or not isinstance(reason, str) or not reason.strip()):
        raise ValueError('explicit_operator_disposition_required')
    root = Path(memory_root) if memory_root is not None else MemoryStore().root
    path = _dir(root) / 'committee_dispositions.jsonl'
    now = now or _now()
    if now.tzinfo is None:
        raise ValueError('disposition_timestamp_requires_timezone')
    with _file_lock(path):
        originals = [row for row in _read('committees.jsonl', root) if row.get('id') == request_id]
        if not originals or any(digest(row) != request_sha256 for row in originals):
            raise ValueError('legacy_request_hash_mismatch')
        record = originals[0]
        if ('event_versions' in record or symbol not in record.get('symbols', [])
                or datetime.fromisoformat(record['queued_at']).tzinfo is None
                or _age(record, now) <= COMMITTEE_TTL):
            raise ValueError('only_expired_legacy_requests_can_be_disposed')
        if any(row.get('request_id') == request_id and row.get('symbol') == symbol
               for row in _read('committee_completions.jsonl', root)):
            raise ValueError('completed_request_cannot_be_relabelled_missed')
        existing = committee_dispositions(memory_root=root)
        fields = {'request_id': request_id, 'symbol': symbol, 'operator': operator,
                  'reason': reason, 'request_sha256': request_sha256, 'disposition': disposition,
                  'followup_reference': followup_reference}
        for envelope in existing:
            value = envelope['payload']
            if (value['request_id'], value['symbol']) == (request_id, symbol):
                if all(value.get(key) == value2 for key, value2 in fields.items()):
                    return envelope
                raise ValueError('committee_disposition_already_recorded')
        payload = {**fields, 'kind': 'legacy_committee_disposition', 'schema_version': 1,
                   'request': record, 'completed': False, 'recorded_at': now.isoformat(),
                   'previous_sha256': existing[-1]['sha256'] if existing else None}
        envelope = {'payload': payload, 'sha256': digest(payload)}
        import os
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'a', encoding='utf-8', newline='\n') as file:
            path.chmod(0o600)
            file.write(json.dumps(envelope, ensure_ascii=False) + '\n')
            file.flush()
            os.fsync(file.fileno())
        return envelope


def enqueue_committee(symbols: List[str], event_ids: List[str], reason: str = "", *, request_key: str | None = None,
                      plan_source=None, valid_until=None, memory_root=None, event_versions=None,
                      source_notification_id=None, bank_cost_review=False, market_signal_review=False) -> str:
    """event_trigger 在 agent 模式下用它代替 POST /api/committee/run。返回 "queued:<id>"。"""
    import hashlib
    qid = hashlib.sha256(request_key.encode()).hexdigest()[:24] if request_key else uuid.uuid4().hex[:12]
    root=Path(memory_root) if memory_root is not None else MemoryStore().root
    from openinvest.db.event_store import EventStore
    db_path=(root.parent if root.name=="memory" else root)/"db/events.db"
    versions={}
    if event_versions is not None:
        if (not isinstance(event_versions, dict) or set(event_versions) != set(event_ids)
                or any(type(version) is not int or version <= 0 for version in event_versions.values())):
            raise ValueError('invalid_committee_event_version_binding')
        versions = dict(event_versions)
    elif db_path.exists() and event_ids:
        events=EventStore(str(db_path))
        try:
            versions={eid:(events.get_event(eid) or {}).get("_version_id") for eid in event_ids}
        finally:events.conn.close()
    row = {
        "event_versions":versions, "id": qid, "symbols": list(symbols), "event_ids": list(dict.fromkeys(event_ids)),
        "reason": reason, "queued_at": _now().isoformat(timespec="microseconds"),
    }
    if plan_source is not None:
        row["plan_source"] = plan_source
    if valid_until is not None:
        row["valid_until"] = valid_until
    if source_notification_id is not None:
        row['source_notification_id'] = source_notification_id
    if market_signal_review:
        if (market_signal_review is not True or not source_notification_id or not event_ids or not event_versions
                or bank_cost_review or plan_source or type(valid_until) not in (int, float)):
            raise ValueError("invalid bound market review")
        row["market_signal_review"] = True
    if bank_cost_review:
        from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
        if (bank_cost_review is not True or list(symbols) != [_BANK_GOLD_SYMBOL] or event_ids
                or not isinstance(source_notification_id, str) or len(source_notification_id) != 64
                or any(char not in "0123456789abcdef" for char in source_notification_id)
                or plan_source is not None or type(valid_until) not in (int, float)):
            raise ValueError("invalid bound native bank cost review")
        row["bank_cost_review"] = True
    path = _dir(root) / "committees.jsonl"
    with _file_lock(path):
        if request_key and any(r.get("id") == qid for r in _read("committees.jsonl",root)):
            return f"queued:{qid}"
        with path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(row, ensure_ascii=False)+"\n")
    return f"queued:{qid}"


def pending_committee_items(now: Optional[datetime] = None, *, include_expired=False, memory_root=None) -> List[Dict[str, Any]]:
    """Every unacknowledged cause survives; polling or a later report is not completion."""
    now=now or _now()
    from openinvest.core.evidence_eligibility import Eligibility
    root=Path(memory_root) if memory_root is not None else MemoryStore().root
    owner=root.parent if root.name=="memory" else root
    denied=Eligibility(owner).excluded_ids()
    completed={(r.get("request_id"),r.get("symbol")) for r in _read("committee_completions.jsonl",memory_root)}
    disposed={(row['payload']['request_id'], row['payload']['symbol'])
              for row in committee_dispositions(memory_root=root)}
    waiting={(r.get("request_id"),r.get("symbol")):r for r in _read("committee_reviews_pending.jsonl",memory_root)}
    grouped={}
    for record in _read("committees.jsonl",memory_root):
        original_ids=record.get("event_ids",[])
        live_ids=[eid for eid in original_ids if "event:"+eid not in denied]
        if original_ids and not live_ids:
            continue  # A revoked source is not a new financial analysis completion.
        if "plan_source" in record:
            from openinvest.services.review_plans import plan_notice_current
            if not record["plan_source"].get("plan_causes") or not plan_notice_current(MemoryStore(root), record["plan_source"]):
                continue
        if record.get("bank_cost_review"):
            from openinvest.services.bank_cost_opportunity import request_current
            if not request_current(MemoryStore(root), record.get("source_notification_id"), now=now):
                continue
        record={**record,"event_ids":live_ids}
        expired=(_age(record,now)>COMMITTEE_TTL or
                 (record.get("valid_until") is not None and now.timestamp() >= record["valid_until"]))
        if expired and not include_expired:continue
        for symbol in record.get("symbols") or []:
            if (record.get("id"),symbol) in completed or (record.get("id"),symbol) in disposed:continue
            group=grouped.setdefault(symbol,{"symbol":symbol,"reason":"","event_ids":[],"request_ids":[],
                                             "queued_at":record["queued_at"],"requests":[],"status":"expired" if expired else "pending"})
            group["requests"].append(record);group["request_ids"].append(record["id"])
            group["queued_at"]=min(group["queued_at"],record["queued_at"])
            group["reason"]="; ".join(filter(None,[group["reason"],record.get("reason","")]))
            group["event_ids"]=list(dict.fromkeys(group["event_ids"]+record.get("event_ids",[])))
            if not expired:group["status"]="pending"
    for group in grouped.values():
        reviews=[waiting.get((request["id"],group["symbol"])) for request in group["requests"]]
        if reviews and all(reviews):
            group["expired"] = group["status"] == "expired"
            if not group["expired"]:
                group["status"]="reasoning_rejected" if all(r.get('review_status')=='failed' for r in reviews) else "awaiting_reasoning_review"
            group["review_requests"]=list({row["request_sha256"]:row for row in reviews}.values())
            group["next_step"]=("原提案已经核验并否决，不再对定稿失败草稿重复核验；新合格输入到达后准备覆盖原因的新上下文，原失败继续保留。"
                if group['status']=='reasoning_rejected' else "核验已有草稿；不要为了通过而重复生成同一套委员会。若输入变化，请准备覆盖全部原因的新上下文。")
    return sorted(grouped.values(),key=lambda r:r["queued_at"])


def mark_requests_waiting_review(memory_root,bindings,context_id,request_sha256,status):
    for binding in bindings:
        append_jsonl(_dir(memory_root)/"committee_reviews_pending.jsonl",{
            "request_id":binding["request_id"],"symbol":binding["symbol"],"context_id":context_id,
            "request_sha256":request_sha256,"review_status":status,"recorded_at":_now().isoformat(),
            "completion_granted":False})


def _covers_plan_source(source, symbol, source_plan_bindings):
    """Match the exact plan state and trigger that were shown in the prompt."""
    if (not isinstance(source, dict) or not source.get("plan_scope")
            or source.get("plan_symbol") != symbol or not isinstance(source_plan_bindings, (list, tuple))):
        return False
    required = source.get("plan_bindings")
    if not isinstance(required, list) or not required:
        return False
    if not all(isinstance(plan, dict) and isinstance(plan.get("plan_id"), str)
               and plan.get("state") in ("triggered", "expired") and plan in source_plan_bindings for plan in required):
        return False
    return source.get("plan_causes") == sorted([plan["plan_id"], plan["state"]] for plan in required)


def bind_context_requests(memory_root,symbol,event_brief,prepared_at,*,source_plan_bindings=()):
    from math import isfinite
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    versions=getattr(event_brief,"event_versions",{})
    prepared=datetime.fromisoformat(prepared_at)
    bindings=[]
    for group in pending_committee_items(now=prepared,memory_root=memory_root):
        if group["symbol"]!=symbol:continue
        for request in group["requests"]:
            queued=datetime.fromisoformat(request["queued_at"])
            if queued.tzinfo is None or queued>prepared:continue
            required=request.get("event_versions",{})
            if not all(eid in versions and versions[eid]>=(required.get(eid) or 0) for eid in request.get("event_ids",[])):
                continue
            binding = {"request_id":request["id"],"symbol":symbol,"queued_at":request["queued_at"],
                       "event_versions":{eid:versions[eid] for eid in request.get("event_ids",[])}}
            if "source_notification_id" in request:
                source_id = request["source_notification_id"]
                if (not isinstance(source_id, str) or len(source_id) != 64
                        or any(ch not in "0123456789abcdef" for ch in source_id)):
                    continue
                binding["source_notification_id"] = source_id
                if request.get("market_signal_review") is True:
                    if required != binding["event_versions"]:
                        continue
                    binding["market_signal_review"] = True
                if request.get("bank_cost_review") is True:
                    binding["bank_cost_review"] = True
            if "plan_source" in request:
                source = request["plan_source"]
                if not _covers_plan_source(source, symbol, source_plan_bindings):
                    continue
                binding["plan_source"] = source
            if ((symbol == _BANK_GOLD_SYMBOL or binding.get("market_signal_review")) and "valid_until" in request
                    and ("source_notification_id" in binding or "plan_source" in binding)):
                deadline = request["valid_until"]
                if type(deadline) not in (int, float) or not isfinite(deadline) or deadline <= prepared.timestamp():
                    continue
                binding["valid_until"] = deadline
            bindings.append(binding)
    return bindings


def acknowledge_context_decision(memory_root,context_id,decision_id):
    import re
    from math import isfinite
    if not isinstance(context_id,str) or not re.fullmatch(r"[a-f0-9]{32}",context_id):raise ValueError("invalid_context_id")
    from openinvest.core.decision_evidence import current_decision
    from openinvest.core.evidence_eligibility import digest
    root=Path(memory_root)
    filename=f"{int(context_id,16):032x}.json"
    context=json.loads((root/".evidence/contexts"/filename).read_text())
    if context.get("sha256")!=digest(context["payload"]):return 0
    payload=context["payload"]
    if not current_decision(
        root,
        {"decision_id": decision_id},
        payload["symbol"],
        allow_pending_requests=True,
        purpose="completion",
        expected_context=context_id,
    ):
        return 0
    inputs = payload["inputs"]
    bindings = inputs.get("trigger_requests", [])
    originals = {request.get("id"): request for request in _read("committees.jsonl", root) if isinstance(request, dict)}
    plan_states = payload.get("source_plan_states", {})
    path=_dir(root)/"committee_completions.jsonl"
    count=0
    with _file_lock(path):
        known={(r.get("request_id"),r.get("symbol")) for r in _read("committee_completions.jsonl",root)}
        with path.open("a",encoding="utf-8",newline="\n") as file:
            for item in bindings:
                key=(item["request_id"],item["symbol"])
                if key in known:continue
                original = originals.get(item["request_id"])
                if (original is None or item["symbol"] != payload["symbol"]
                        or item["symbol"] not in original.get("symbols", []) or item["queued_at"] != original.get("queued_at")):
                    continue
                if ("source_notification_id" in item
                        and item["source_notification_id"] != original.get("source_notification_id")):
                    continue
                if item.get("market_signal_review") != original.get("market_signal_review"):
                    continue
                if "plan_source" in original or "plan_source" in item:
                    source = original.get("plan_source")
                    if (source != item.get("plan_source") or not _covers_plan_source(
                            source, item["symbol"], inputs.get("source_plan_bindings", ()))
                            or not all(plan["plan_id"] in plan_states for plan in source["plan_bindings"])):
                        continue
                completed_at = _now()
                if "valid_until" in item:
                    deadline = item["valid_until"]
                    if (deadline != original.get("valid_until") or type(deadline) not in (int, float)
                            or not isfinite(deadline) or completed_at.timestamp() >= deadline):
                        continue
                file.write(json.dumps({**item,"context_id":context_id,"decision_id":decision_id,"completed_at":completed_at.isoformat()})+"\n")
                known.add(key);count+=1
    return count


def pending_committees() -> Dict[str, Any]:
    mark_drained()
    items = pending_committee_items()
    expired=[r for r in pending_committee_items(include_expired=True) if r["status"]=="expired"]
    historical=committee_dispositions()
    return {"pending": len(items), "items": items, "expired":len(expired), "expired_items":expired[:20],
            "historical_missed":len(historical), "historical_dispositions":historical[:20]}
