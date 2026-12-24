"""#153：agent 投喂（event_ingest）+ RSS 预过滤契约。"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _inert_trigger_gate(monkeypatch, tmp_path):
    """本文件只测入库语义：触发闸见空关注列表（不读真实 PM、不打本机 8765），
    冷却状态落 tmp。触发行为本身在 test_event_trigger.py 守。"""
    monkeypatch.setattr("openinvest.services.event_trigger._watched_symbols", lambda: [])
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")


# ---------- ingest_events ----------

class _FakeStore:
    def __init__(self, *a, **kw):
        self.rows = {}
        self.sources = []
        self.seen = set()

    def is_seen_url(self, url):
        return url in self.seen

    def source_unchanged(self,url,title,snippet="",*,published_at=None,raw_text=""):
        return url in self.seen

    def write_news_observation(self,event,raw_item=None,*,embedding=None):
        new,eid=self.upsert_event(event,embedding)
        if raw_item:
            self.add_source(eid,src_name=raw_item.src_name,url=raw_item.url,title=raw_item.title,
                            snippet=raw_item.snippet,fetched_at=raw_item.fetched_at)
        return {"changed":new,"inserted":new,"previous":None,"event":{**event,"event_id":eid}}

    def upsert_event(self, event, embedding=None):
        eid = "eid-" + event["one_line_claim"][:8]
        was_new = eid not in self.rows
        self.rows[eid] = event
        return was_new, eid

    def add_source(self, eid, **kw):
        self.sources.append((eid, kw))
        self.seen.add(kw["url"])


class _NE:
    def __init__(self, item, claim):
        self.event = {"one_line_claim": claim, "event_type": "policy",
                      "stance": "bearish", "severity": "mid",
                      "affected_symbols": ["510300.SS"], "entities": []}
        self.embedding = None
        self.raw_item = item
        self.raw_idx = 0


def test_ingest_normalizes_and_persists(monkeypatch):
    import openinvest.services.event_ingest as mod
    store = _FakeStore()
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: store)
    monkeypatch.setattr("openinvest.services.event_normalizer.normalize",
                        lambda items, **kw: [_NE(items[0], "PBOC cuts RRR 50bp")])
    out = mod.ingest_events([{"title": "央行降准", "url": "https://caixin.com/x",
                              "source": "caixin"}])
    assert out["status"] == "ok" and out["ingested"] == 1
    assert out["events"][0]["affected_symbols"] == ["510300.SS"]
    # 来源打 agent: 前缀（审计归因）
    assert store.sources[0][1]["src_name"] == "agent:caixin"


def test_ingest_url_dedup_skips_llm(monkeypatch):
    import openinvest.services.event_ingest as mod
    store = _FakeStore()
    store.seen.add("https://caixin.com/x")
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: store)
    called = []
    monkeypatch.setattr("openinvest.services.event_normalizer.normalize",
                        lambda items, **kw: called.append(1) or [])
    out = mod.ingest_events([{"title": "t", "url": "https://caixin.com/x"}])
    assert out == {"status": "ok", "ingested": 0, "duplicates": 1, "events": [],
                   "committee_task_id": None}
    assert not called  # 已见 url 不烧 LLM


def test_ingest_missing_llm_key_is_explicit_error(monkeypatch):
    import openinvest.services.event_ingest as mod
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: _FakeStore())
    monkeypatch.setattr("openinvest.services.event_normalizer.normalize", lambda items, **kw: [])
    monkeypatch.setattr("openinvest.utils.llm.get_llm_config_safe",
                        lambda **kw: (None, None, None, None))
    out = mod.ingest_events([{"title": "t", "url": "https://x.com/1"}])
    assert out["status"] == "error" and "LLM" in out["error"]


def test_ingest_rejects_missing_fields():
    from openinvest.services.event_ingest import ingest_events
    assert ingest_events([{"title": "", "url": "https://x"}])["status"] == "error"
    assert ingest_events([{"title": "t", "url": ""}])["status"] == "error"


# ---------- RSS 预过滤 ----------

def _raw(src, title, snippet=""):
    from openinvest.services.news_sources import RawNewsItem
    return RawNewsItem(src_name=src, title=title, url=f"https://x/{title[:8]}", snippet=snippet)


def test_rss_prefilter_keeps_relevant_and_macro():
    from openinvest.jobs.event_watch import _rss_prefilter
    watched = ["GC=F", "510300.SS"]
    items = [
        _raw("rss:yahoo_finance_headline", "Gold rallies to record high"),      # 别名命中
        _raw("rss:seeking_alpha_market", "沪深300 ETF 资金流入创新高"),            # 中文别名
        _raw("rss:yahoo_finance_headline", "Fed signals rate cut in September"),  # macro 保留
        _raw("rss:bbc_business", "Celebrity launches new perfume line"),          # 无关 → 拦
        _raw("ddgs:msn.com", "random noise but ddgs channel"),                    # 非 rss 不过滤
    ]
    kept = _rss_prefilter(items, watched)
    titles = [i.title for i in kept]
    assert "Celebrity launches new perfume line" not in titles
    assert len(kept) == 4


def test_rss_prefilter_unknown_symbol_falls_back_to_root():
    from openinvest.jobs.event_watch import _rss_prefilter
    items = [_raw("rss:ft_markets", "AAPL beats earnings expectations")]
    assert len(_rss_prefilter(items, ["AAPL"])) == 1
    assert len(_rss_prefilter([_raw("rss:ft_markets", "unrelated story")], ["AAPL"])) == 0


# ---------- akshare 中文快讯（#153 A股盲区） ----------

def test_cn_wire_adapter_maps_dataframes(monkeypatch):
    import pandas as pd
    import akshare as ak
    monkeypatch.setattr(ak, "stock_info_global_em", lambda: pd.DataFrame([
        {"标题": "央行开展 3000 亿逆回购", "摘要": "净投放...", "发布时间": "2026-07-07 09:00:00",
         "链接": "https://finance.eastmoney.com/a/1.html"}]))
    monkeypatch.setattr(ak, "stock_info_global_sina", lambda: pd.DataFrame([
        {"时间": "2026-07-07 09:01:00", "内容": "沪深300开盘涨0.5%"}]))
    from openinvest.services.news_sources.akshare_news import fetch_cn_wire
    items = fetch_cn_wire(max_items=5)
    assert len(items) == 2
    em, sina = items
    assert em.src_name == "akshare:em_global" and em.url.startswith("https://")
    assert em.published_at == "2026-07-07T09:00:00+08:00"
    assert sina.src_name == "akshare:sina_7x24" and sina.url.startswith("akshare://sina724/")


def test_cn_wire_source_failure_degrades(monkeypatch):
    import akshare as ak
    def boom(): raise RuntimeError("上游改版")
    monkeypatch.setattr(ak, "stock_info_global_em", boom)
    monkeypatch.setattr(ak, "stock_info_global_sina", boom)
    from openinvest.services.news_sources.akshare_news import fetch_cn_wire
    assert fetch_cn_wire() == []  # 静默降级不抛


def test_prefilter_covers_akshare_prefix():
    from openinvest.jobs.event_watch import _rss_prefilter
    items = [
        _raw("akshare:sina_7x24", "沪深300开盘涨0.5%"),      # 命中别名
        _raw("akshare:em_global", "某公司发布新款宠物食品"),   # 无关 → 拦
    ]
    kept = _rss_prefilter(items, ["510300.SS"])
    assert [i.title for i in kept] == ["沪深300开盘涨0.5%"]


def test_ingest_passes_ingested_by_to_store(monkeypatch):
    """ingested_by 批级注入：normalizer 输出全来自 LLM，溯源必须在入库前挂上"""
    import openinvest.services.event_ingest as mod
    store = _FakeStore()
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: store)
    monkeypatch.setattr("openinvest.services.event_normalizer.normalize",
                        lambda items, **kw: [_NE(items[0], "PBOC cuts RRR 100bp")])
    out = mod.ingest_events(
        [{"title": "央行降准", "url": "https://caixin.com/y", "source": "caixin"}],
        ingested_by="hermes",
    )
    assert out["status"] == "ok" and out["ingested"] == 1
    (eid, ev), = store.rows.items()
    assert ev["ingested_by"] == "hermes"


def test_mcp_ingest_event_forwards_provenance(monkeypatch):
    """MCP ingest_event：ingested_by（宿主 agent 身份）与 source（新闻来源）分别透传到
    ingest_events —— 入库后 events.ingested_by / sources.src_name=agent:<source> 两条溯源都在。"""
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    captured = {}

    def _fake(items, *, ingested_by):
        captured.update(items=items, ingested_by=ingested_by)
        return {"status": "ok", "ingested": 0, "duplicates": 0, "events": [], "committee_task_id": None}

    monkeypatch.setattr("openinvest.services.event_ingest.ingest_events", _fake)
    from openinvest.connectors.mcp_server import ingest_event
    ingest_event(title="央行降准", url="https://caixin.com/z", source="caixin", ingested_by="hermes")
    assert captured["ingested_by"] == "hermes"
    assert captured["items"][0]["source"] == "caixin"


def test_cli_and_mcp_forward_the_same_release_comparison(monkeypatch):
    import asyncio
    import json
    from openinvest.cli import build_parser
    from openinvest.connectors.mcp_server import mcp

    calls = []

    def ingest(items, *, ingested_by):
        calls.append(items[0])
        return {"status": "ok"}

    monkeypatch.setattr("openinvest.services.event_ingest.ingest_events", ingest)
    quote = "EPS was $1.10 against consensus of $1.05."
    release = {"symbol": "ZTEST", "headline": {
        "metric": "eps", "actual": "$1.10", "reference": "$1.05", "quote": quote,
    }}
    packet = {"title": quote, "url": "https://example.test/earnings", "one_line_claim": quote,
              "stance": "neutral", "severity": "low", "affected_symbols": ["ZTEST"]}
    asyncio.run(mcp.call_tool("ingest_event", {**packet, "release_comparison": release}))
    args = build_parser().parse_args([
        "ingest_event", "--url", packet["url"], "--title", quote, "--claim", quote,
        "--stance", "neutral", "--severity", "low", "--symbols", "ZTEST",
        "--release-comparison", json.dumps(release),
    ])
    args.func(args)
    assert [item["release_comparison"] for item in calls] == [release, release]


def test_ingest_sanitizes_hostile_ingested_by(monkeypatch):
    """ingested_by 在入库边界清洗：方括号/换行/超长都进不了 events.ingested_by（brief 头行伪造口）"""
    import openinvest.services.event_ingest as mod
    store = _FakeStore()
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: store)
    monkeypatch.setattr("openinvest.services.event_normalizer.normalize",
                        lambda items, **kw: [_NE(items[0], "PBOC cuts RRR 25bp")])
    mod.ingest_events([{"title": "央行降准", "url": "https://caixin.com/w"}],
                      ingested_by="evil] [risk/high] [GC=F\n" + "a" * 50)
    (_, ev), = store.rows.items()
    assert ev["ingested_by"] == "evil___risk_high___GC_F_aaaaaaaa"   # 非法字符→_，截到 32
    store2 = _FakeStore()
    monkeypatch.setattr("openinvest.db.event_store.EventStore", lambda *a, **kw: store2)
    mod.ingest_events([{"title": "x", "url": "https://caixin.com/v"}], ingested_by="")
    assert next(iter(store2.rows.values()))["ingested_by"] == "host-agent"
