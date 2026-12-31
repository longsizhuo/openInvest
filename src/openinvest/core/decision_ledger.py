"""Join local committee decisions, user feedback, execution evidence and market outcomes."""
from __future__ import annotations

# 聚合纯核已迁 decision_calc（ADR-026）——导回保持历史导出面
from openinvest.core.decision_calc import (  # noqa: F401
    FeedbackReason, FeedbackStatus, FillStatus,
    _VERDICT_DIRECTION,
    _REAL_EXECUTION_DOMAINS,
    decision_trade_evidence,
    _vid_matches,
    execution_evidence, trade_identity,
    history_as_trades,
    execution_domain as _execution_domain,
    summarize_decisions,
)
from openinvest.core.evidence_eligibility import EvidenceIntegrityError, read_sealed_record as _sealed_record
from openinvest.calc.ledger_replay import execution_basis, unobserved_execution

import hashlib
import json
from collections import Counter, defaultdict
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, get_args
from openinvest.utils.symbols import safe_symbol


_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_committee_file(path: Path) -> Optional[Dict[str, Any]]:
    """从 committee md 抽 verdict + macro snapshot（单一可信源，原 jobs/verdict_review 私有）。"""
    if not path.exists():
        return None
    return parse_committee_text(path.read_text(encoding="utf-8"))


def llm_failure_reason(parsed: Optional[Dict[str, Any]]) -> Optional[str]:
    """这份委员会记录是不是"LLM 没跑成"的产物；是 → 人话原因，否则 None。

    UNCLEAR（CIO 没出裁决）与"有角色没产出、被强制 HOLD"都算：这类记录不能当结果、
    不能当当日缓存（2026-10-18 起失败要响亮——此前 402 被当成功缓存一整天）。
    老存档没有 Input Health 块时只能看 verdict。
    """
    if not parsed:
        return None
    h = parsed.get("input_health") or {}
    if h.get("decision_status") == "DATA_UNTRUSTED":
        return "DATA_UNTRUSTED：输入或规则版本未通过核验，当前没有可执行建议；这不是市场 HOLD 判断"
    bad = h.get("worker_unavailable") or []
    if parsed.get("verdict") == "UNCLEAR" or h.get("cio_unclear"):
        return f"CIO 没给出裁决（UNCLEAR）；没产出的角色：{', '.join(bad) or '无'}"
    if bad:
        verdict_note = "裁决被强制 HOLD" if h.get("forced_hold") else "裁决可信度存疑"
        return f"这些角色没产出：{', '.join(bad)}（{verdict_note}）"
    return None


def is_unclear(parsed: Optional[Dict[str, Any]]) -> bool:
    """CIO 没给出裁决——只有这种记录不当缓存；部分角色失败的仍命中缓存但带 degraded。"""
    return bool(parsed) and (parsed.get("verdict") == "UNCLEAR"
                             or bool((parsed.get("input_health") or {}).get("cio_unclear")))


def parse_input_health(text: str) -> dict:
    """Read the deterministic metadata section, including transcripts without a verdict."""
    match = re.search(r"## Input Health.*?```json\n(.*?)\n```", text, re.DOTALL)
    if not match:
        return {}
    try:
        health = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return health if isinstance(health, dict) else {}


def research_receipt(health: dict) -> dict:
    """The single-asset view displayed in the decision and its bound context."""
    if health.get("research_view") is None:
        return {}
    return {"context_id": health["context_id"], "research_view": health["research_view"]}


def parse_committee_text(text: str) -> Optional[Dict[str, Any]]:
    """parse_committee_file 的文本版——远端模式拿到的是 hub 回传的 md 正文。"""
    verdict_m = re.search(r"\*\*Verdict\*\*:\s*(\w+)\s*\(confidence\s+([\d.]+)\)", text)
    if not verdict_m:
        return None
    macro_m = re.search(r"## Macro Context Snapshot.*?```json\n(.*?)\n```", text, re.DOTALL)
    macro = {}
    if macro_m:
        macro = json.loads(macro_m.group(1))
    # Input Health 块（2026-10 计分板诚实化）：哪些输入为空 / 行情最后一根 / 规则改写 / 强制 HOLD。
    # 老存档没有这块 → {}（读方按"未知"处理，不猜）。
    health: Dict[str, Any] = {}
    health_m = re.search(r"## Input Health.*?```json\n(.*?)\n```", text, re.DOTALL)
    if health_m:
        health = json.loads(health_m.group(1))
        if not isinstance(health, dict):
            raise ValueError("committee input_health must be an object")
    run_m = re.search(r"\*\*Run at\*\*:\s*(\S+)", text)
    # Coordinator 落盘的 Provider 行形如 "**Provider**: claude (skill mode)"（Direct 路径没有这行）。
    # 老存档没有 Input Health 块时，复盘靠它认出"Claude/Hermes 扮演角色"的 Coordinator 行，别按日期算成 DeepSeek。
    prov_m = re.search(r"\*\*Provider\*\*:\s*(\S+)\s*\(skill mode\)", text)
    # CIO memo 正文：_persist 版 "## CIO Memo (Round 3)" 到下一个 "---\n\n## " 分节；
    # Coordinator 版 "### CIO" 到下一个 "### ROLE" 小节（任意全大写角色名，不写死——
    # 以后 CIO 后面加别的小节也不会被吞进 memo）。取不到 → None（缓存命中时让 agent 不必再 explain_decision）。
    # 版式由 tests/test_run_committee_cached.py 的落盘回读测试守——改了分节标题那里会红。
    memo_m = (re.search(r"## CIO Memo[^\n]*\n(.*?)(?=\n---\s*\n\s*## |\Z)", text, re.DOTALL)
              or re.search(r"\n### CIO\n(.*?)(?=\n### [A-Z][A-Z0-9_]*\n|\Z)", text, re.DOTALL))
    sym_m = re.search(r"\*\*Symbol\*\*:\s*(\S+)", text)
    # 标签带基准币种（"Suggested allocation CNY" / "… AUD"），老存档都是 CNY
    alloc_m = re.search(r"\*\*Suggested allocation ([A-Z]{3})\*\*:\s*(-?[\d,.]+)", text)
    alloc = None
    if alloc_m:
        alloc = float(alloc_m.group(2).replace(",", ""))
    return {
        "verdict": verdict_m.group(1).upper(),
        "confidence": float(verdict_m.group(2)),
        "macro_at_decision": macro,
        "symbol": sym_m.group(1) if sym_m else None,
        "alloc_cny": alloc,
        "alloc_currency": alloc_m.group(1) if alloc_m else None,
        "input_health": parse_input_health(text),
        "provider": prov_m.group(1).lower() if prov_m else None,
        "run_at": run_m.group(1) if run_m else None,
        "cio_memo": memo_m.group(1).strip() if memo_m else None,
    }


_UUID = re.compile(r"[a-f0-9]{32}")


def parse_decision_id(decision_id: str) -> tuple[str, str]:
    """Parse a legacy day/symbol reference used by older clients."""
    date, sep, symbol = decision_id.partition("/")
    if not sep or not _DATE_DIR.fullmatch(date) or not symbol or symbol != symbol.strip():
        raise ValueError(f"invalid decision_id: {decision_id!r}")
    datetime.fromisoformat(date)
    return date, symbol


def _transcript_day(path: Path) -> str:
    """Read just the date header so day-specific lookups do not deserialize the archive."""
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("**Date**:"):
                day = line.removeprefix("**Date**:").strip()
                if _DATE_DIR.fullmatch(day):
                    return day
                break
    raise ValueError(f"missing date in sealed transcript: {path.name}")


def _all_trades(root: Path) -> list[dict]:
    from openinvest.db.trades_db import TradesDB

    with TradesDB() as db:
        trades = db.list_trades(limit=-1)
    return trades + history_as_trades(_load_jsonl(root / "portfolio_history.jsonl"))


def _legacy_symbols(root: Path) -> set:
    refs = _load_jsonl(root / ".dreams/interventions.jsonl")
    refs.extend(r for r in _load_jsonl(root / ".dreams/verdict_review.jsonl") if r.get("source") == "live")
    trades = _all_trades(root)
    return {ref.get("asset") for ref in refs} | {t.get("symbol") for t in trades}


def _sealed_row(evidence: Path, path: Path, md: Path, date: str) -> dict | None:
    ident = path.stem
    if not _UUID.fullmatch(ident):
        raise ValueError(f"invalid sealed decision UUID: {ident}")
    decision = _sealed_record(evidence / "decisions" / path.name, id_field="decision_id")
    payload = decision["payload"]
    if payload["origin"] == "retrospective" or payload.get("historical"):
        return None
    sealed_transcript = _sealed_record(path)
    text = sealed_transcript["payload"]["text"]
    parsed = parse_committee_text(text)
    health = parsed["input_health"] if parsed else {}
    if (payload["decision_id"] != ident or health.get("decision_id") != ident
            or health.get("context_id") != payload["context_id"]
            or health.get("evidence_sha256") != decision["sha256"]
            or parsed["symbol"] != payload["symbol"]):
        raise ValueError(f"decision/transcript identity mismatch: {ident}")
    if md.read_text(encoding="utf-8") != text:
        raise ValueError(f"decision transcript integrity check failed: {ident}")
    return {"date": date, "symbol": payload["symbol"], "decision_id": ident,
            "context_id": payload["context_id"], "recorded_at": payload["recorded_at"], "parsed": parsed, "md": md,
            "historical_schema_verified": decision.get("schema") == sealed_transcript.get("schema") == 1}


def decision_transcripts(root: Path, *, cutoff: str = "", day: str | None = None,
                         known_symbols=None) -> list[dict]:
    """Each finalized live recommendation, including earlier runs on the same day."""
    rows = []
    sealed = {}
    current = set()
    ambiguous_stems = set()
    evidence = root / ".evidence"
    for path in (evidence / "transcripts").glob("*.json"):
        md = path.with_suffix(".md")
        date = _transcript_day(md)
        if date < cutoff or day is not None and date != day:
            continue
        row = _sealed_row(evidence, path, md, date)
        if row is not None:
            sealed[row["decision_id"]] = row
            rows.append(row)

    symbols_by_stem = defaultdict(set)
    sealed_symbols = defaultdict(set)
    for row in rows:
        sealed_symbols[row["date"], safe_symbol(row["symbol"])].add(row["symbol"])
    for sym in known_symbols or ():
        if sym:
            symbols_by_stem[safe_symbol(sym)].add(sym)
    committee = root / ".committee"
    for folder in (committee.glob(day) if day else committee.glob("*")):
        if not _DATE_DIR.fullmatch(folder.name) or folder.name < cutoff or not folder.is_dir():
            continue
        for md in (*folder.glob("*.md"), *(folder / "runs").glob("*.md")):
            text = md.read_text(encoding="utf-8")
            parsed = parse_committee_text(text)
            if not parsed:
                continue
            ident = parsed["input_health"].get("decision_id")
            if ident:
                if ident not in sealed:
                    # A concurrent publisher can finish a seal after the directory scan.
                    if not _UUID.fullmatch(ident):
                        raise ValueError(f"invalid committee decision UUID: {ident}")
                    record = evidence / "transcripts" / f"{ident}.json"
                    row = _sealed_row(evidence, record, record.with_suffix(".md"),
                                      _transcript_day(record.with_suffix(".md")))
                    if row is None:
                        raise ValueError(f"live committee references historical decision: {ident}")
                    sealed[ident] = row
                    sealed_symbols[row["date"], safe_symbol(row["symbol"])].add(row["symbol"])
                    rows.append(row)
                if (sealed[ident]["date"], sealed[ident]["symbol"]) != (folder.name, parsed["symbol"]):
                    raise ValueError(f"committee transcript references a mismatched decision: {ident}")
                if md.parent == folder and sealed[ident]["md"].read_text(encoding="utf-8") == text:
                    current.add(sealed[ident]["md"])
                continue
            stem = md.stem
            if md.parent.name == "runs":
                stem = re.sub(r"_\d{6}(?:_\d+)?$", "", stem)
            symbol = parsed["symbol"]
            if not symbol:
                if known_symbols is None:
                    known_symbols = _legacy_symbols(root)
                    for sym in known_symbols:
                        if sym:
                            symbols_by_stem[safe_symbol(sym)].add(sym)
                candidates = symbols_by_stem[stem] | sealed_symbols[folder.name, stem]
                if len(candidates) > 1:
                    ambiguous_stems.add((folder.name, stem))
                symbol = next(iter(candidates)) if len(candidates) == 1 else stem
            if md.parent == folder:
                current.add(md)
            rows.append({"date": folder.name, "symbol": symbol, "decision_id": None,
                         "context_id": None, "legacy_transcript_sha256": hashlib.sha256(text.encode()).hexdigest(),
                         "parsed": parsed, "md": md})

    counts = Counter((row["date"], row["symbol"]) for row in rows)
    for row in rows:
        row["allow_legacy"] = (counts[row["date"], row["symbol"]] == 1
                               and (row["date"], safe_symbol(row["symbol"])) not in ambiguous_stems)
        if row["allow_legacy"] and row["decision_id"] is None:
            row["decision_id"] = f"{row['date']}/{row['symbol']}"
        row["is_current_for_day"] = row["md"] in current and row["decision_id"] is not None
    return sorted(rows, key=lambda row: (row["date"], row["parsed"].get("run_at") or "",
                                          row["is_current_for_day"], row["md"].parent.name != "runs",
                                          row.get("recorded_at", ""), row["md"].name), reverse=True)


def resolve_decision(memory_root: Path, decision_id: str) -> dict:
    """Resolve a UUID or an unambiguous legacy alias to one recorded recommendation."""
    if _UUID.fullmatch(decision_id):
        transcript = memory_root / ".evidence/transcripts" / f"{decision_id}.md"
        if not transcript.exists():
            raise ValueError(f"decision not found: {decision_id}")
        day = _transcript_day(transcript)
        matches = [r for r in decision_transcripts(memory_root, day=day) if r["decision_id"] == decision_id]
    else:
        day, symbol = parse_decision_id(decision_id)
        matches = [r for r in decision_transcripts(memory_root, day=day) if r["symbol"] == symbol]
    if not matches:
        raise ValueError(f"decision not found: {decision_id}")
    if len(matches) > 1 or ("/" in decision_id and not matches[0]["allow_legacy"]):
        raise ValueError(f"ambiguous decision_id {decision_id}: supply the decision UUID")
    row = matches[0]
    return {**row, "verdict": row["parsed"]["verdict"]}


def _archived_evidence(store, row, proposal, transcript):
    """Expose observed plan states only for the immutable run resolved by the ledger."""
    from openinvest.services.review_plans import archived_decision_plan_state, plan_purposes

    symbol = row["symbol"]
    purposes = plan_purposes(symbol)
    result = {
        "binding": "unverified",
        "recorded_status": None,
        "review_plans": {purpose: "unverified" for purpose in purposes},
    }
    ident = row["decision_id"]
    health = row["parsed"]["input_health"]
    headers = transcript.split("\n## ", 1)[0]
    dates = re.findall(r"^\*\*Date\*\*:\s*(\d{4}-\d{2}-\d{2})[ \t]*$", headers, re.MULTILINE)
    symbols = re.findall(r"^\*\*Symbol\*\*:[ \t]*(\S+)[ \t]*$", headers, re.MULTILINE)
    if (not _UUID.fullmatch(ident) or not row.get("historical_schema_verified") or health.get("target_symbol") != symbol
            or not _UUID.fullmatch(row["context_id"] or "") or dates != [row["date"]] or symbols != [symbol]
            or proposal.get("verdict") != row["parsed"]["verdict"]):
        return result
    return {
        "binding": "sealed_historical_record", "recorded_status": proposal.get("decision_status"),
        "review_plans": {purpose: archived_decision_plan_state(store, symbol, ident, purpose)
                         for purpose in purposes},
    }


def explain_decision(decision_id: str) -> Dict[str, Any]:
    """Replay the exact transcript and sealed pre/post-rule proposals for this decision."""
    from openinvest.core.memory_store import MemoryStore
    from openinvest.jobs.review_calc import confidence_display
    from openinvest.jobs.verdict_review import load_confidence_lookup

    store = MemoryStore()
    root = store.root
    try:
        row = resolve_decision(root, decision_id)
    except EvidenceIntegrityError:
        raise
    except ValueError as e:
        return {"status": "error", "error": str(e)}
    parsed = row["parsed"]
    ident = row["decision_id"]
    evidence = (_sealed_record(root / ".evidence/decisions" / f"{ident}.json", id_field="decision_id")["payload"]
                if _UUID.fullmatch(ident) else {})
    path_json = root / ".committee" / row["date"] / f"{safe_symbol(row['symbol'])}_path.json"
    snapshot = None
    if row["allow_legacy"] and path_json.exists():
        snapshot = json.loads(path_json.read_text(encoding="utf-8"))
    transcript = row["md"].read_text(encoding="utf-8")
    return {
        "decision_id": ident, "context_id": row["context_id"],
        "scope": "historical_replay", "recorded_at": row.get("recorded_at") or parsed.get("run_at"),
        "current_advice_evaluated": False, "live_monitoring_checked": False,
        "historical_evidence": _archived_evidence(store, row, evidence.get("validated_proposal") or {}, transcript),
        **{k: parsed[k] for k in ("verdict", "confidence", "alloc_cny", "alloc_currency")},
        "raw_proposal": evidence.get("raw_proposal"),
        "validated_proposal": evidence.get("validated_proposal"),
        "confidence_lookup": confidence_display(parsed, load_confidence_lookup(), with_raw=False),
        "transcript_markdown": transcript, "path_snapshot": snapshot,
    }


def _executions_path() -> Path:
    from openinvest.core.memory_store import MemoryStore
    return MemoryStore().root / ".dreams" / "executions.jsonl"


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _append_revision(path, decision, event, context_id, idempotency_key, plan_ref):
    """Serialize revision numbers, trade ownership and retry receipts in one journal."""
    from openinvest.core.memory_store import _file_lock
    from openinvest.utils import oslock

    if context_id is not None and context_id != decision["context_id"]:
        raise ValueError("context_id does not belong to this decision")
    if idempotency_key is not None and not idempotency_key.strip():
        raise ValueError("idempotency_key must not be blank")
    record = {"schema": 3, "decision_id": decision["decision_id"],
              "context_id": decision["context_id"], "idempotency_key": idempotency_key, **event}
    if plan_ref is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", plan_ref):
            raise ValueError("invalid plan_ref")
        record["plan_ref"] = plan_ref
    if "/" in decision["decision_id"]:
        record["legacy_transcript_sha256"] = decision["legacy_transcript_sha256"]
    aliases = {decision["decision_id"]}
    if decision["allow_legacy"]:
        aliases.add(f"{decision['date']}/{decision['symbol']}")
    trade_ids = set(event.get("trade_ids") or [])
    identities = set(event.get("trade_identities", {}).values())
    with _file_lock(path), path.open("a+", encoding="utf-8", newline="\n") as stream:
        # Existing processes may still lock the data file directly.
        oslock.flock(stream, oslock.LOCK_EX)
        stream.seek(0)
        latest = None
        bound = None
        bound_at = None
        revision = 0
        line = ""
        for line in stream:
            if not line.strip():
                continue
            previous = json.loads(line)
            old_transcript = previous.get("legacy_transcript_sha256")
            if (previous["decision_id"] not in aliases
                    or old_transcript is not None and old_transcript != record.get("legacy_transcript_sha256")):
                if (trade_ids.intersection(previous.get("trade_ids") or [])
                        or identities.intersection(previous.get("trade_identities", {}).values())):
                    raise ValueError("trade is already linked to another decision")
                continue
            if previous.get("plan_receipt"):
                bound = previous["plan_receipt"]
                bound_at = datetime.fromisoformat(previous["recorded_at"])
                if plan_ref is not None and bound["plan_ref"] != plan_ref:
                    raise ValueError("another plan is already registered for this decision")
            if previous.get("kind", "execution") != event["kind"]:
                continue
            if idempotency_key is not None and previous.get("idempotency_key") == idempotency_key:
                if previous.get("plan_ref") != plan_ref or any(previous.get(k) != v for k, v in record.items()):
                    raise ValueError("idempotency_key already used for a different report")
                return previous
            if event["kind"] == "execution" and _execution_domain(previous) != event["execution_domain"]:
                continue
            latest = previous
            revision += 1
        if latest is not None and all(latest.get(k) == v for k, v in record.items()):
            return latest
        now = datetime.now().astimezone()
        for fill in event.get("reported_fills", ()):
            at = datetime.fromisoformat(fill["executed_at"])
            if at > now:
                raise ValueError("reported fill time is in the future")
            if (bound_at is not None and at <= bound_at) or (plan_ref is not None and bound_at is None):
                raise ValueError("record feedback with the plan_ref before execution to bind fills to this plan")
        if plan_ref is not None and bound is None:
            from openinvest.services.action_plan import resolve_plan_receipt

            receipt = resolve_plan_receipt(decision["decision_id"], plan_ref)
            if ((receipt["decision_id"], receipt["context_id"], receipt["symbol"], receipt["plan_ref"])
                    != (decision["decision_id"], decision["context_id"], decision["symbol"], plan_ref)):
                raise ValueError("plan receipt does not belong to this decision")
            record["plan_receipt"] = receipt
        record.update(revision=revision + 1, recorded_at=datetime.now().astimezone().isoformat())
        if line and not line.endswith("\n"):
            stream.write("\n")
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def record_feedback(
    decision_id: str, feedback_status: FeedbackStatus, *, reason: FeedbackReason | None = None,
    context_id: str | None = None, display_confirmed: bool | None = None,
    idempotency_key: str | None = None, path: Path | None = None, plan_ref: str | None = None,
) -> Dict[str, Any]:
    """Append an explicit feedback revision, independently of execution."""
    from openinvest.core.memory_store import MemoryStore

    if feedback_status not in get_args(FeedbackStatus):
        raise ValueError(f"invalid feedback_status: {feedback_status!r}")
    if reason is not None and reason not in get_args(FeedbackReason):
        raise ValueError(f"invalid feedback reason: {reason!r}")
    if display_confirmed is not None and type(display_confirmed) is not bool:
        raise ValueError("display_confirmed must be a boolean")
    decision = resolve_decision(MemoryStore().root, decision_id)
    return _append_revision(path or _executions_path(), decision, {
        "kind": "feedback", "feedback_status": feedback_status, "reason": reason,
        "display_confirmed": display_confirmed,
    }, context_id, idempotency_key, plan_ref)


def _linked_fill_evidence(memory_root, decision, trade_ids, evidence_basis, *, allow_divergence=False):
    """Validate cited SQLite IDs / portfolio history rows against the exact decision."""
    from openinvest.db.trades_db import TradesDB

    if len(set(trade_ids)) != len(trade_ids):
        raise ValueError("duplicate trade_ids")
    trades = {}
    sqlite_ids = [ref for ref in trade_ids if type(ref) is int and ref > 0]
    history_ids = [ref for ref in trade_ids if isinstance(ref, str)
                   and re.fullmatch(r"history:(?:0|[1-9][0-9]*)", ref)]
    if len(sqlite_ids) + len(history_ids) != len(trade_ids):
        raise ValueError("invalid trade_id: expected a positive integer or history:<index>")
    if sqlite_ids:
        with TradesDB() as db:
            trades.update((ref, db.get_trade(ref)) for ref in sqlite_ids)
    if history_ids:
        trades.update((t["id"], t) for t in history_as_trades(_load_jsonl(memory_root / "portfolio_history.jsonl")))
    grades = set()
    identities = {}
    for ref in trade_ids:
        trade = trades.get(ref)
        if trade is None:
            raise ValueError(f"trade_id {ref!r} not found")
        if (trade["symbol"] != decision["symbol"]
                or trade["direction"] not in ("BUY", "SELL")
                or not allow_divergence and trade["direction"] != _VERDICT_DIRECTION.get(decision["verdict"])):
            raise ValueError(f"trade_id {ref!r} does not match the recommendation")
        bound = trade.get("verdict_id")
        if bound and not _vid_matches(bound, decision["decision_id"], decision["date"], decision["symbol"],
                                      allow_legacy=decision["allow_legacy"]):
            raise ValueError(f"trade_id {ref!r} already belongs to another decision")
        grade = execution_evidence(trade)
        if grade == "unknown":
            raise ValueError(f"trade_id {ref!r} has no observed execution")
        if evidence_basis is not None and evidence_basis != execution_basis(trade):
            raise ValueError(f"evidence_basis conflicts with trade_id {ref!r}")
        identities[str(ref)] = trade_identity(trade)
        grades.add((grade, _execution_domain(trade)))
    if len(set(identities.values())) != len(identities):
        raise ValueError("trade_ids refer to a duplicate fill")
    if grades == {("broker_confirmed", "broker_live"), ("self_reported", "client_reported")}:
        return "broker_confirmed", "broker_live", identities
    if len(grades) != 1:
        raise ValueError("trade_ids refer to incompatible execution domains")
    grade, domain = grades.pop()
    return grade, domain, identities


def record_execution(
    decision_id: str, executed: bool, reason: Optional[str] = None,
    trade_ids: Optional[List[int | str]] = None, path: Optional[Path] = None, *,
    execution_domain: str = "client_reported", evidence_basis: Optional[str] = None,
    source_reference: Optional[str] = None, context_id: str | None = None,
    fill_status: FillStatus | None = None, idempotency_key: str | None = None, plan_ref: str | None = None,
    reported_fills: list | None = None,
) -> Dict[str, Any]:
    """Record a report of execution. Only an explicitly linked live broker fill verifies it."""
    from openinvest.core.ledger_provenance import DOMAINS
    from openinvest.core.schemas import ReportedFill
    from openinvest.core.memory_store import MemoryStore

    if type(executed) is not bool:
        raise ValueError("executed must be a boolean")
    if execution_domain not in DOMAINS:
        raise ValueError(f"invalid execution_domain: {execution_domain!r}")
    if fill_status is not None and (not executed or fill_status not in get_args(FillStatus)):
        raise ValueError("fill_status requires a positive execution report and a valid fill status")
    if trade_ids and not executed:
        raise ValueError("trade_ids require a positive execution report")
    if reported_fills is not None:
        if not isinstance(reported_fills, list) or not reported_fills:
            raise ValueError("reported_fills must be a nonempty list")
        if not executed or execution_domain != "client_reported" or trade_ids is not None:
            raise ValueError("reported_fills requires a positive client_reported execution without trade_ids")
        reported_fills = [ReportedFill.model_validate(fill).model_dump(mode="json") for fill in reported_fills]
    root = MemoryStore().root
    decision = resolve_decision(root, decision_id)
    domain = execution_domain
    identities = {}
    if trade_ids:
        grade, linked_domain, identities = _linked_fill_evidence(root, decision, trade_ids, evidence_basis,
                                                                  allow_divergence=plan_ref is not None)
        if domain not in {"client_reported", linked_domain}:
            raise ValueError("execution_domain conflicts with linked fills")
        domain = linked_domain
    elif domain == "broker_live" or evidence_basis == "broker_observed_fill":
        raise ValueError("broker confirmation requires a linked broker fill")
    elif domain in {"paper_simulation", "broker_paper"}:
        grade = "paper"
    elif domain == "projection":
        grade = "unknown"
    elif domain in {"broker_unknown", "unknown"}:
        grade = "ambiguous"
    else:
        grade = "self_reported"
    if not trade_ids and evidence_basis is not None and (
        evidence_basis == "paper_simulated_fill" and grade != "paper"
        or grade == "self_reported" and evidence_basis != "client_reported_not_independently_verified"
    ):
        raise ValueError("evidence_basis conflicts with execution evidence")
    record = {
        "kind": "execution", "execution_domain": domain, "execution_evidence": grade,
        "executed": executed if grade in {"self_reported", "broker_confirmed"} else None,
        "domain_execution_state": "executed" if executed else "not_executed",
        "fill_status": fill_status, "evidence_basis": evidence_basis, "source_reference": source_reference,
        "reason": reason, "trade_ids": trade_ids,
    }
    if reported_fills is not None:
        record["reported_fills"] = reported_fills
    if identities:
        record["trade_identities"] = identities
    if grade == "paper":
        record["simulated_execution"] = executed
    return _append_revision(path or _executions_path(), decision, record, context_id, idempotency_key, plan_ref)


def _related(rows: list[dict], decisions: dict) -> dict:
    """Group journal or review rows by a proven UUID or unique legacy alias."""
    grouped = defaultdict(list)
    for row in rows:
        health = row.get("input_health") or {}
        key = row.get("decision_id") or health.get("decision_id") or f"{row.get('date')}/{row.get('asset')}"
        fingerprint = row.get("legacy_transcript_sha256")
        decision = decisions.get((key, fingerprint) if fingerprint else key)
        if decision is None:
            continue
        if (any(context is not None and context != decision["context_id"]
                for context in (row.get("context_id"), health.get("context_id")))
                or health.get("decision_id") not in (None, decision["decision_id"])
                or row.get("asset", decision["symbol"]) != decision["symbol"]
                or row.get("date", decision["date"]) != decision["date"]):
            raise ValueError(f"decision reference conflicts with journal metadata: {key}")
        grouped[decision["md"]].append(row)
    return grouped


def _execution_view(row: dict, records: list[dict], trades: list[dict], disputed: set) -> dict:
    declarations = {}
    feedback = display = claim = simulation = None
    plan = None
    for rec in records:
        if "plan_receipt" in rec:
            from openinvest.calc.user_alpha import make_plan_receipt

            receipt = rec["plan_receipt"]
            ref = receipt["plan_ref"]
            if (plan or ref != rec["plan_ref"]
                    or (receipt["decision_id"], receipt["context_id"], receipt["symbol"])
                    != (row["decision_id"], row["context_id"], row["symbol"])
                    or make_plan_receipt(**{k: v for k, v in receipt.items() if k != "plan_ref"}) != receipt):
                raise ValueError("registered plan receipt integrity failure")
            plan = {"bound_at": rec["recorded_at"], "receipt": receipt}
        if rec.get("kind") == "feedback":
            feedback = rec
            if rec.get("display_confirmed") is not None:
                display = rec["display_confirmed"]
            continue
        if rec.get("kind", "execution") != "execution":
            raise ValueError(f"unknown decision journal event: {rec['kind']}")
        domain = rec.get("execution_domain") or _execution_domain(rec)
        declaration = {**rec, "execution_domain": domain}
        if domain in {"paper_simulation", "broker_paper"}:
            declaration["simulated_execution"] = rec.get("simulated_execution", rec.get("executed"))
            declaration["executed"] = None
            simulation = declaration
        elif domain in _REAL_EXECUTION_DOMAINS and (
            rec.get("execution_evidence") in {"self_reported", "broker_confirmed"}
            or not unobserved_execution(rec)
        ):
            claim = declaration
        declarations[domain] = declaration

    citations = {ref: r.get("trade_identities", {}).get(str(ref))
                 for r in declarations.values() for ref in r.get("trade_ids") or ()}
    fills = decision_trade_evidence(trades, row["decision_id"], row["date"], row["symbol"],
                                   row["parsed"]["verdict"], allow_legacy=row["allow_legacy"],
                                   citations=citations, disputed=disputed, allow_divergence=plan is not None)
    level = fills["execution_evidence"]
    executed = claim["executed"] if claim is not None else None
    simulated = simulation["simulated_execution"] if simulation is not None else None
    if fills["simulated_matched_trades"]:
        simulated = True
    if (executed is False and fills["matched_trades"]
            or claim and claim.get("execution_evidence") == "broker_confirmed" and level != "broker_confirmed"):
        level = "ambiguous"
    if level == "ambiguous":
        executed = None
    elif fills["matched_trades"]:
        executed = True
    elif type(executed) is bool:
        level = "self_reported"
    elif any(d in {"unknown", "broker_unknown"} for d in declarations):
        level = "ambiguous"
    elif simulation is not None:
        level = "paper"
    return {
        **fills, "feedback": feedback, "registered_plan": plan,
        "feedback_status": feedback["feedback_status"] if feedback else "no_response",
        "display_confirmed": display, "execution_evidence": level, "executed": executed,
        "execution": claim, "simulated_execution": simulation, "simulated_executed": simulated,
        "domain_executions": declarations,
    }


def list_decisions(days: int = 90, *, root: Path | None = None, trades: list[dict] | None = None,
                   as_of: datetime | None = None) -> List[Dict[str, Any]]:
    """Join explicit recommendation links, independent feedback and market outcomes."""
    from openinvest.core.memory_store import MemoryStore

    root = root if root is not None else MemoryStore().root
    dreams = root / ".dreams"
    interventions = _load_jsonl(dreams / "interventions.jsonl")
    reviews = [r for r in _load_jsonl(dreams / "verdict_review.jsonl") if r.get("source") == "live"]
    trades = _all_trades(root) if trades is None else trades
    trades = [{**t, "execution_domain": _execution_domain(t), "evidence_basis": execution_basis(t)}
              for t in trades]
    cutoff = ((as_of or datetime.now()) - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = decision_transcripts(root, cutoff=cutoff, known_symbols=(
        {r.get("asset") for r in interventions + reviews} | {t.get("symbol") for t in trades}))

    aliases = {r["decision_id"]: r for r in rows if r["decision_id"]}
    aliases.update({f"{r['date']}/{r['symbol']}": r for r in rows if r["allow_legacy"]})
    # Older transcripts have no sealed UUID. A report written while the old day
    # key was unique remains attributable to the exact version after a rerun.
    versions = defaultdict(list)
    for row in rows:
        if "legacy_transcript_sha256" in row:
            versions[(f"{row['date']}/{row['symbol']}", row["legacy_transcript_sha256"])].append(row)
    aliases.update({key: matches[0] for key, matches in versions.items() if len(matches) == 1})
    journal = _load_jsonl(dreams / "executions.jsonl")
    records = _related(journal, aliases)
    owners = defaultdict(set)
    for event in journal:
        key = event["decision_id"]
        if event.get("legacy_transcript_sha256"):
            key = (key, event["legacy_transcript_sha256"])
        owner = aliases[key]["md"] if key in aliases else key
        for ref in event.get("trade_ids") or ():
            owners[ref].add(owner)
    disputed = {ref for ref, claimants in owners.items() if len(claimants) > 1}
    trades = [t for t in trades if t.get("verdict_id") or t["id"] in owners]
    ivs = _related(interventions, aliases)
    outcomes = _related(reviews, aliases)
    decisions = []
    for row in rows:
        md = row["md"]
        parsed = row["parsed"]
        iv = next(iter(ivs[md]), None)
        rv = next(iter(outcomes[md]), None)
        decisions.append({
            **{k: row[k] for k in ("decision_id", "context_id", "date", "symbol", "is_current_for_day")},
            **{k: parsed[k] for k in ("verdict", "confidence", "alloc_cny", "alloc_currency")},
            **_execution_view(row, records[md], trades, disputed),
            "intervention": None if iv is None else {
                k: iv.get(k) for k in ("rule", "rule_family", "original_verdict", "original_alloc")
            },
            "outcome": None if rv is None else {
                "actual_returns": rv.get("actual_returns"), "hits": rv.get("hits"),
                "macro_shock": (rv.get("macro_shock") or {}).get("detected"),
            },
        })
    return decisions


def decisions_view(days: int = 90, symbol: Optional[str] = None,
                   verdict: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
    """MCP / CLI 共用的 decisions 输出：过滤后的 summary + 最近 limit 条（limit<=0 = 全部）。

    issue #133 差距 #3：全量 join 结果直接灌进 agent context，积累一年会撑爆。
    count / summary 按过滤后的全集算，只有 decisions 列表被截断。
    symbol 不分大小写（LLM 吐的 ticker 大小写会漂，同 #232-4）。
    """
    ds = list_decisions(days=days)
    if symbol:
        ds = [d for d in ds if str(d["symbol"]).upper() == symbol.strip().upper()]
    if verdict:
        ds = [d for d in ds if str(d["verdict"]).upper() == verdict.strip().upper()]
    shown = ds if limit <= 0 else ds[:limit]
    return {"scope": "historical_records", "current_advice_evaluated": False,
            "count": len(ds), "returned": len(shown),
            "summary": summarize_decisions(ds), "decisions": shown}


__all__ = [
    "parse_committee_file",
    "record_execution",
    "list_decisions",
    "decisions_view",
    "summarize_decisions",
    "record_feedback",
    "resolve_decision",
]
