"""事件 brief 格式化纯核（域绑定纯模块，ADR-026）

从 core/runner/event_brief.py 拆出：events 列表 → brief 文本（纯拼接）。
头行格式契约与 calc/sentiment._EVENT_HEADER_RE 互解析（改一边必须同步另一边
+ tests/test_event_rag_resolve.py 回归）。EventStore/RAG 召回留在 event_brief.py。
"""
from __future__ import annotations

import re
import json
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

# 宿主 agent 自报的身份只允许这几类字符（ingest 边界已按同款清洗；这里是二道防线）：
# 带 "] [risk/high] [GC=F" 或换行的身份串会伪造头行，污染 calc/sentiment 的互解析
_AGENT_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe_agent_id(who: Any) -> str:
    return _AGENT_ID_SAFE_RE.sub("_", str(who))[:32]


# 同论点归并（B6 后半）：同一条新闻被多家转载 = 同一个论点，不该被当成多条独立证据。
# event_store 的 event_id 是整句 claim 的 sha256，措辞差一个词就是新 id，挡不住转载 → 这里再聚一次。
#
# 归并条件（全部满足才算同论点）：
#   1. 桶相同：影响标的集合、stance、severity、来源身份（ingested_by；爬虫 = 空）都一样。
#      - stance/severity 不同永不合并：立场相反的两条哪怕措辞几乎一样，也是两条证据（防证据压制）。
#      - agent 投喂的事件只和同一个 agent 自己的合并，永不与爬虫事件合并 → 爬虫的 N 不含 agent，
#        agent 事件也吸收不了爬虫事件（防来源洗白）。保留行沿用 [agent:<who>] 标签。
#   2. 归一化后的**完整 claim** 相似度 ≥ _THESIS_SIM_MIN（difflib.SequenceMatcher，对比簇里第一条），
#      且两句里出现的数字**按出现顺序**完全一致、小数不拆（"加息 25bp" 与 "加息 50bp" 只差一个数字；
#      "CPI 2.5% vs 预期 2.6%" 与 "CPI 2.6% vs 预期 2.5%" 数字相同顺序相反，一个低于预期一个高于预期——都是两个事实，不是转载）。
#      旧版只比前 60 字，开头相同、结尾不同的两句（"……加息 25bp，市场预期再加一次" vs "……加息 25bp，但暗示暂停"）会被误并。
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NON_WORD_RE = re.compile(r"[\W_]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_THESIS_SIM_MIN = 0.85


def _norm_claim(claim: Any) -> str:
    return _NON_WORD_RE.sub(" ", _ISO_DATE_RE.sub("", str(claim or "").lower())).strip()


def _numbers(claim: Any) -> Tuple[str, ...]:
    """claim 里的数字，按出现顺序、小数不拆、先剥 ISO 日期。"""
    return tuple(_NUMBER_RE.findall(_ISO_DATE_RE.sub("", str(claim or "").lower())))


def _ts_rank(e: Dict[str, Any], i: int) -> Tuple[int, float, int]:
    """排序键：ts 越新越靠前；解析不了的排最后，同级按输入顺序。naive ts 当 UTC。"""
    try:
        t = datetime.fromisoformat(str(e.get("ts") or "").strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return 0, -t.timestamp(), i
    except ValueError:
        return 1, 0.0, i


def _bucket(e: Dict[str, Any]) -> Tuple[frozenset, Any, Any, str]:
    syms = frozenset(str(x).upper() for x in (e.get("affected_symbols") or []))
    who = _safe_agent_id(e["ingested_by"]) if e.get("ingested_by") else ""
    return syms, e.get("stance"), e.get("severity"), who


def collapse_corroboration(
    events: List[Dict[str, Any]], cap: int,
) -> List[Tuple[Dict[str, Any], int]]:
    """同论点（见上方归并条件）最多保留 cap 条，留 ts 最新的（跨 symbol 合并后输入未必是最新在前）。

    返回 [(event, n)]，保持输入顺序：n>0 表示该论点共 n 条报道、有被折叠的，标在该簇最新的保留条上
    （渲染成 "(×n 来源)"）；n=0 不加标。cap<=0 = 不归并（旧行为）。claim 归一后为空 → 不参与归并。
    """
    if cap <= 0:
        return [(e, 0) for e in events]
    clusters: List[Tuple[Tuple, str, List[int]]] = []   # (桶 + 数字, 代表 claim, 成员下标)
    cluster_of: List[Optional[int]] = [None] * len(events)
    for i, e in enumerate(events):
        claim = _norm_claim(e.get("one_line_claim"))
        if not claim:
            continue
        bucket = (_bucket(e), _numbers(e.get("one_line_claim")), json.dumps(e.get("release_comparison"), sort_keys=True))
        for ci, (b, rep, members) in enumerate(clusters):
            # ponytail: 只和簇首比（不传递链式合并）；事件数 <= 几十条，O(n²) 无所谓
            if b == bucket and (claim == rep or SequenceMatcher(None, claim, rep, autojunk=False).ratio() >= _THESIS_SIM_MIN):
                members.append(i)
                cluster_of[i] = ci
                break
        else:
            clusters.append((bucket, claim, [i]))
            cluster_of[i] = len(clusters) - 1
    kept: Dict[int, int] = {}   # 下标 → n（只有簇内最新的保留条可能 >0）
    for _, _, members in clusters:
        ranked = sorted(members, key=lambda i: _ts_rank(events[i], i))
        for r, i in enumerate(ranked[:cap]):
            kept[i] = len(members) if r == 0 and len(members) > cap else 0
    return [(e, kept.get(i, 0)) for i, e in enumerate(events) if cluster_of[i] is None or i in kept]


class EventBrief(str):
    """Text plus server-produced revision identities; never inferred from news prose."""
    def __new__(cls, text, event_versions=None,source_quality=None, release_reports=(), finbert_reports=()):
        value = str.__new__(cls,text)
        value.event_versions = dict(event_versions or {})
        value.source_quality=dict(source_quality or {})
        value.release_reports = tuple(release_reports)
        value.finbert_reports = tuple(finbert_reports)
        return value


FINBERT_REPORT_PREFIX = "金融新闻文本情绪（FinBERT，面向报道对象）: "


def _source_clock(raw):
    """Render the archived timestamp only when its time zone is known."""
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    return "unknown"


def _release_reports(event):
    """Bind extracted amounts (or an unquantified material risk) to eligible source reports."""
    from openinvest.calc.news_reaction import ReleaseComparison

    fields = event.get("release_comparison")
    if not fields and (event.get("stance") != "risk" or event.get("severity") not in ("mid", "high")
                       or event.get("event_type") in ("price_action", "price_alert")):
        return []
    comparison = ReleaseComparison.model_validate(fields) if fields else None
    symbols = event.get("affected_symbols") or []
    if comparison:
        symbols = [comparison.symbol] if comparison.symbol in symbols else []
    observed = _source_clock(event.get("revision_observed_at"))
    if (not event.get("event_id") or type(event.get("_version_id")) is not int or event["_version_id"] <= 0
            or not symbols or observed == "unknown"):
        return []
    sources = []
    for source in event.get("sources", ()):
        evidence = source.get("reporting_evidence") or {}
        published = _source_clock(source.get("published_at"))
        acquired = _source_clock(evidence.get("acquired_at") or source.get("fetched_at"))
        if (evidence.get("allowed") is True and evidence.get("source_id")
                and source["src_name"].split(":")[0] not in ("ddgs", "searxng")
                and "unknown" not in (published, acquired)
                and (not comparison or comparison.quotes_in(source.get("title") or "", source.get("snippet") or ""))):
            sources.append((published, acquired, evidence["source_id"]))
    if not sources:
        return []
    published, acquired, source_id = min(sources)
    return [{"symbol": symbol, "event_id": event["event_id"], "event_type": event.get("event_type"),
             "event_version": event["_version_id"], "version_observed_at": observed, "published_at": published, "acquired_at": acquired,
             "source_id": source_id, "comparison": fields} for symbol in symbols]


def format_event_brief(
    events: List[Dict[str, Any]], *, max_corroboration: Optional[int] = None,
    finbert_by_event: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """事件列表 → Macro prompt 注入用的结构化文本（人类可读 + 时效冲突显式）

    格式（最新在前；ts 为 DB 原样 ISO 8601，可能含 Z/+00:00 或为空）：
        [2026-05-13T14:32:00+00:00] [risk/high] [NDQ.AX, NVDA] (sources: reuters, bloomberg)
        Nvidia Q1 guidance miss, futures -3% AH.

        [2026-05-12T08:00:00Z] [opportunity/mid] [GC=F] (sources: ft)
        Powell signals dovish pivot; gold up 1.2%.
         ↳ supersedes 2026-05-10 hawkish-fed event

        [2026-05-12T07:00:00Z] [risk/mid] [510300.SS] [agent:hermes] (sources: agent)
        PBOC ...   ← agent 投喂（events.ingested_by）打 [agent:<who>] 标签

    **头行格式是与 utils/sentiment._parse_event_brief_entries 的互解析契约**
    （EVENT_STANCE 聚合行靠它解析 stance/severity/syms/ts）——改头行结构必须
    同步解析正则 + tests/test_event_rag_resolve.py 的互解析回归测试。

    **同论点归并**（event.max_corroboration，默认 1）：同一论点被多家转载时只出 1 条，
    claim 行末标 "(×N 来源)"；stance/severity 不同、或来源身份不同（agent vs 爬虫）永不合并。EVENT_STANCE 是从这份 brief 的头行解析计数的，所以归并在
    这里做一次，Macro 看到的条数和 stance 计数同步按"不同论点"算。
    max_corroboration 显式传入优先，None 读 config；0 = 不归并。
    """
    if not events:
        return ""
    if max_corroboration is None:
        from openinvest.core.config import load_config
        max_corroboration = load_config().event.max_corroboration
    lines: List[str] = []
    versions = {}
    release_reports = []
    finbert_reports = []
    required=[e for e in events if e.get("_trigger_required")]
    required_ids={e["event_id"] for e in required}
    rendered=[(e,0) for e in required]+collapse_corroboration([e for e in events if e.get("event_id") not in required_ids],int(max_corroboration))
    for e, n_reports in rendered:
        if e.get("event_id") and isinstance(e.get("_version_id"),int):
            versions[e["event_id"]] = e["_version_id"]
        ts = e.get("ts", "")
        stance = e.get("stance", "neutral")
        if stance == 'opportunity' and e.get('event_type') == 'price_action' and 'bank_pullback_recovery' in (e.get('entities') or []):
            stance = 'neutral'  # This observation repeats the same native market price evidence.
        severity = e.get("severity", "low")
        affected = ", ".join(e.get("affected_symbols") or [])
        # PR #5 Copilot CR: set comprehension 的迭代顺序非确定 → LLM 看到的
        # source 顺序每次跑都不同，影响 token-level cache / replay 稳定性。
        # 改用 dict.fromkeys 保留首次出现顺序 + sorted 兜底，全确定。
        _source_names = [(s.get("src_name") or "").split(":")[0] for s in (e.get("sources") or [])]
        sources = ", ".join(sorted(dict.fromkeys(_source_names)))
        src_part = f" (sources: {sources})" if sources else ""
        # agent 投喂的事件（MCP/CLI ingest_event → events.ingested_by 非空）打来源标签，
        # 让 Macro 知道这条不是爬虫抓的。放在 [syms] 之后：头行正则只锚前三个方括号，不破契约。
        agent_part = f" [agent:{_safe_agent_id(e['ingested_by'])}]" if e.get("ingested_by") else ""
        corroboration = f" (×{n_reports} 相似转述，不代表独立来源)" if n_reports else ""
        lines.append(
            f"[{ts}] [{stance}/{severity}] [{affected}]{agent_part}{src_part}\n"
            f"[归一化摘要与分析标签，不等于原文或交易指令] {e.get('one_line_claim', '')}{corroboration}"
        )
        if any(name in ('ddgs','searxng') for name in _source_names):
            lines.append('时间限定：检索服务报告的日期未经发布者核实，不能视为精确发生/发布时间；抓取时间也不是事件发生时间。')
        for source in (e.get("sources") or [])[:4]:
            original=source.get("raw_text") or source.get("snippet") or source.get("title") or ""
            if original:
                evidence=source.get("reporting_evidence") or {}
                kind=evidence.get("kind","acquisition_unverified")
                label=("采集器输出摘录，非已核验发布者文章全文" if kind=="controlled_adapter_report" else
                       "已采集来源报道摘录，内容真伪未核验" if evidence.get("allowed") else "待核验输入摘录，不是已核验来源")
                clocks = (f"published_as_reported={_source_clock(source.get('published_at'))}, "
                          f"acquired_at={_source_clock(source.get('fetched_at'))}")
                lines.append(f"{label}（{kind}，{source.get('url','')}；{clocks}；截取前500字符）: "+json.dumps(original[:500],ensure_ascii=False))
        reports = _release_reports(e)
        release_reports.extend(reports)
        for report in reports:
            if report["comparison"] is not None:
                lines.append("来源报道的实际值与预期对照（归一化提取）: " + json.dumps(report, ensure_ascii=False))
        sentiment = finbert_by_event.get(e.get("event_id")) if finbert_by_event else None
        if sentiment:
            finbert_reports.append(sentiment)
            lines.append(FINBERT_REPORT_PREFIX + json.dumps(sentiment, ensure_ascii=False, allow_nan=False))
        if e.get("supersedes"):
            lines.append(f" ↳ supersedes event {e['supersedes']}")
        if e.get("revision_observed_at"):
            lines.append(f"观察/修订获取时间: {e['revision_observed_at']}；上方为来源报告时间，实际发生时点需另行核对")
        lines.append("")
    return EventBrief("\n".join(lines).strip(), versions, release_reports=release_reports, finbert_reports=finbert_reports)



__all__ = [
    "_safe_agent_id",
    "collapse_corroboration",
    "format_event_brief",
]
