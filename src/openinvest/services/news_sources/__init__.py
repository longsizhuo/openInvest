"""services/news_sources —— 多源新闻抓取，事件层 fetch 阶段统一入口

五个独立源（任一失败不连坐）：
- ddgs_news.py     DuckDuckGo news（宽泛查询，覆盖 macro / sector）
- searxng_news.py  自托管 searxng 元搜索（聚合多引擎 news 类目，中文覆盖好、
                   无外部限流；SEARXNG_URL 未配置时静默关闭）
- rss_feed.py      Reuters / BBC / FT / 财新 等 RSS（高质量主流财经）
- yfinance_news.py yf.Search(sym).news（按 relatedTickers 关联 symbol）
- akshare_news.py  东财/新浪 7×24 中文快讯（watched 含 A 股时自动开）

统一返回 RawNewsItem dataclass，给 event_normalizer 进 LLM 归一化。
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import zip_longest
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

log = logging.getLogger(__name__)

# event_watch 写、job_watchdog 读的每源抓取健康（MemoryStore .state/ 文件名）
SOURCE_HEALTH_STATE = "news_source_health"


class SourceItems(list):
    """List-compatible adapter output that retains partial or complete failures."""
    def __init__(self,items=(),*,errors=()):
        super().__init__(items)
        self.errors=list(errors)


@dataclass
class RawNewsItem:
    """归一化后的原始新闻条目，给 event_normalizer 用"""
    src_name: str                  # 'ddgs' / 'rss:reuters' / 'yfinance:NDQ.AX'
    title: str
    url: str
    snippet: str
    text: str = ""                 # 抓到的正文（可空）
    published_at: Optional[str] = None  # ISO 8601
    fetched_at: str = ""
    raw_meta: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if not self.fetched_at:
            self.fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")


# 各适配器共用的小工具（原先 ddgs/searxng/rss 各复制一份，#236）
def _normalize_domain(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().replace("www.", "")
    except Exception:
        return ""


def _trim(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n].rstrip() + "..."


def _source_of(label: str) -> str:
    """健康口径的"源"：搜索类按引擎算（ddgs / searxng / yfinance / akshare）——单个
    query 或 symbol 抓 0 是内容问题（"NDQ.AX news" 本来就时有时无），整个引擎 0 才是
    源坏了；RSS 每个 feed 是独立端点，按 feed 算。"""
    return label if label.startswith("rss:") else label.split(":", 1)[0]


def fetch_all(
    *,
    queries: Optional[List[str]] = None,
    symbols: Optional[List[str]] = None,
    rss_feeds: Optional[List[Dict[str, str]]] = None,
    max_per_source: int = 20,
    cn_wire: bool = False,
    timeout_sec: float = 30.0,
    source_counts: Optional[Dict[str, int]] = None,
    source_errors: Optional[Dict[str, List[str]]] = None,
    capture: bool = False,
    data_root=None,
) -> List[RawNewsItem]:
    """并发拉所有源。任一源失败 log warning + 继续，不影响其他源。

    Args:
        queries:          给 ddgs_news 的关键词列表（如 ['Fed rate', 'NDQ.AX']）
        symbols:          给 yfinance_news 的 ticker 列表
        rss_feeds:        给 rss_feed 的 feed 列表 [{"name": "reuters", "url": "..."}]
        cn_wire:          拉中文快讯源（akshare 东财/新浪 7×24）——event_watch 在
                          watched 含 A 股 symbol 时自动开
        max_per_source:   每个源最多返回多少条
        timeout_sec:      整轮抓取的等待上限，不含本地来源凭据写入
        source_counts:    传入 dict 则填每源抓到的条数（失败/超时记 0），event_watch
                          拿去记单源健康，给 job_watchdog 判断流
    """
    from openinvest.services.news_sources.ddgs_news import fetch_ddgs_news
    from openinvest.services.news_sources.rss_feed import fetch_rss
    from openinvest.services.news_sources.yfinance_news import fetch_yfinance_news

    tasks: List[Dict[str, Any]] = []
    if queries:
        for q in queries:
            tasks.append({
                "fn": fetch_ddgs_news,
                "kwargs": {"query": q, "max_results": max_per_source},
                "label": f"ddgs:{q[:30]}",
            })
        # searxng 与 ddgs 吃同一组 queries；未配 SEARXNG_URL 时整体跳过
        from openinvest.services.news_sources.searxng_news import (
            fetch_searxng_news,
            searxng_base_url,
        )
        if searxng_base_url():
            for q in queries:
                tasks.append({
                    "fn": fetch_searxng_news,
                    "kwargs": {"query": q, "max_results": max_per_source},
                    "label": f"searxng:{q[:30]}",
                })
    if cn_wire:
        from openinvest.services.news_sources.akshare_news import fetch_cn_wire
        tasks.append({
            "fn": fetch_cn_wire,
            "kwargs": {"max_items": max_per_source},
            "label": "akshare:cn_wire",
        })
    if symbols:
        for sym in symbols:
            tasks.append({
                "fn": fetch_yfinance_news,
                "kwargs": {"symbol": sym, "max_items": max_per_source},
                "label": f"yfinance:{sym}",
            })
    if rss_feeds:
        for feed in rss_feeds:
            tasks.append({
                "fn": fetch_rss,
                "kwargs": {"name": feed["name"], "url": feed["url"],
                           "max_items": max_per_source},
                "label": f"rss:{feed['name']}",
            })

    if not tasks:
        return []
    counts = {} if source_counts is None else source_counts
    counts.update({_source_of(t["label"]): 0 for t in tasks})
    failures={} if source_errors is None else source_errors
    failures.update({_source_of(t["label"]):[] for t in tasks})

    all_items: List[RawNewsItem] = []
    # ponytail: 故意不用 `with ThreadPoolExecutor(...)` —— 它退出时 shutdown(wait=True)
    # 会 join 卡死的 worker，下面 as_completed 的 timeout 就白设了。2026-07-30 18:00
    # 事故：akshare cn_wire（无 timeout 可传）卡死 → fetch_all 永不返回 → event_watch
    # 这个实例永不结束 → APScheduler max_instances=1 把之后每次触发全 skip，
    # 新闻哨兵静默死了 21 天（只在日志里每 30 分钟 WARNING 一次，没人看）。
    # 代价：卡死那条线程泄漏（非 daemon，进程退出靠 systemd SIGKILL 收尾）。
    # 上限：真根治要给每个源塞可用的 timeout，akshare 不暴露 → 先按泄漏处理。
    # Interleave providers so a large search queue cannot occupy every worker
    # before the first wire, quote or RSS request has even started.
    by_provider = {}
    for task in tasks:
        by_provider.setdefault(task["label"].partition(":")[0], []).append(task)
    ordered = (task for group in zip_longest(*by_provider.values()) for task in group if task is not None)
    pool = ThreadPoolExecutor(max_workers=min(8, len(tasks)))
    ready = []
    try:
        futures = {pool.submit(task["fn"], **task["kwargs"]): task for task in ordered}
        try:
            ready.extend(as_completed(futures, timeout=timeout_sec))
        except FuturesTimeoutError:
            completed = set(ready)
            unfinished = [task["label"] for future, task in futures.items() if future not in completed]
            for label in unfinished:
                failures[_source_of(label)].append("TimeoutError")
            log.warning("[news_sources] fetch deadline %ss, unfinished=%s", timeout_sec, unfinished)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # Persistence is local work. A slow disk must never turn completed network
    # requests into timeouts, or be misreported as a provider outage.
    for future in ready:
        task = futures[future]
        label = task["label"]
        source = _source_of(label)
        error = future.exception()
        if isinstance(error, Exception):
            failures[source].append(type(error).__name__)
            log.warning("[news_sources] %s failed (%s)", source, type(error).__name__)
            continue
        items = future.result()
        failures[source].extend(str(code) for code in getattr(items, "errors", ()))
        if capture and items:
            from openinvest.services.source_reporting import capture_adapter_items
            items = capture_adapter_items(items, task["fn"], task["kwargs"], data_root=data_root)
        counts[source] += len(items)
        all_items.extend(items)
        log.info("[news_sources] %s → %s items", label, len(items))

    # A URL can carry a correction or a different retained excerpt. Keep those
    # inputs, and keep independent acquisition parents for permission checks.
    from openinvest.services.news_identity import content_id, item_text
    from openinvest.core.evidence_eligibility import source_artifact_ids
    seen_inputs = set()
    dedup: List[RawNewsItem] = []
    for it in all_items:
        meta = getattr(it,'raw_meta',{}) or {}
        key = (content_id(item_text(it)), str(it.published_at or ''),
               tuple(sorted(source_artifact_ids(meta))))
        if key in seen_inputs:
            continue
        seen_inputs.add(key)
        dedup.append(it)
    log.info(f"[news_sources] 总计 {len(all_items)} 条 → 去重后 {len(dedup)} 条")
    return dedup
