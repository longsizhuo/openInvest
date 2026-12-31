"""services/news_sources 单测 —— mock 三个源的底层调用，验证统一入口 + 去重"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from openinvest.services.news_sources import RawNewsItem, fetch_all


def _stub_items(prefix: str, n: int):
    return [
        RawNewsItem(
            src_name=f"stub:{prefix}", title=f"{prefix} t{i}",
            url=f"https://{prefix}.example/{i}", snippet="x",
        )
        for i in range(n)
    ]


def test_fetch_all_runs_each_source_and_keeps_different_observed_text_at_one_url(monkeypatch):
    # 测试隔离：本机 .env 可能配了 SEARXNG_URL（load_dotenv 会带进进程），
    # 不清掉会注册 searxng 任务真发 HTTP，条数断言全崩
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    with patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news") as m_ddgs, \
         patch("openinvest.services.news_sources.yfinance_news.fetch_yfinance_news") as m_yf, \
         patch("openinvest.services.news_sources.rss_feed.fetch_rss") as m_rss:
        m_ddgs.return_value = _stub_items("ddgs", 3)
        m_yf.return_value = _stub_items("yf", 2)
        m_rss.return_value = [
            RawNewsItem(src_name="rss:r", title="t", url="https://ddgs.example/0", snippet="dup"),
            RawNewsItem(src_name="rss:r", title="t", url="https://rss.example/0", snippet="x"),
        ]
        out = fetch_all(
            queries=["foo"],
            symbols=["NDQ.AX"],
            rss_feeds=[{"name": "r", "url": "https://feed"}],
        )
    # The repeated URL has a different retained title/body; it is not a duplicate input.
    assert len(out) == 7
    assert m_ddgs.called and m_yf.called and m_rss.called


def test_fetch_all_continues_on_per_source_failure(monkeypatch):
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    with patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news",
               side_effect=RuntimeError("boom")), \
         patch("openinvest.services.news_sources.yfinance_news.fetch_yfinance_news") as m_yf, \
         patch("openinvest.services.news_sources.rss_feed.fetch_rss") as m_rss:
        m_yf.return_value = _stub_items("yf", 2)
        m_rss.return_value = _stub_items("rss", 1)
        counts = {}
        out = fetch_all(
            queries=["x"], symbols=["A"],
            rss_feeds=[{"name": "r", "url": "https://feed"}],
            source_counts=counts,
        )
    # ddgs 挂了不影响其他
    assert len(out) == 3
    # 每源条数按 task label 记，挂掉的源记 0（job_watchdog 判单源断流的依据）
    assert counts == {"ddgs": 0, "yfinance": 2, "rss:r": 1}


def test_fetch_all_empty_inputs():
    assert fetch_all() == []


def test_fetch_all_registers_searxng_when_configured(monkeypatch):
    """配了 SEARXNG_URL 时，queries 会同时喂给 ddgs 和 searxng 两个源。"""
    monkeypatch.setenv("SEARXNG_URL", "http://127.0.0.1:8890")
    with patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news") as m_ddgs, \
         patch(
             "openinvest.services.news_sources.searxng_news.fetch_searxng_news"
         ) as m_sx:
        m_ddgs.return_value = _stub_items("ddgs", 1)
        m_sx.return_value = _stub_items("searxng", 2)
        out = fetch_all(queries=["gold"])
    assert m_sx.called
    assert len(out) == 3


def test_rss_feed_parses_minimal_feed():
    """单测 rss_feed.fetch_rss 自身 —— mock 抓取+解析（_fetch_feed）"""
    from openinvest.services.news_sources.rss_feed import fetch_rss
    fake = MagicMock()
    fake.entries = [
        {"link": "https://r.com/a", "title": "<b>A</b>",
         "summary": "<p>hello world</p>", "published_parsed": (2026, 5, 13, 10, 0, 0, 0, 0, 0)},
        {"link": "", "title": "skip me"},  # 无 link 跳过
    ]
    with patch("openinvest.services.news_sources.rss_feed._fetch_feed", return_value=fake):
        out = fetch_rss("test", "https://feed", max_items=10)
    assert len(out) == 1
    assert out[0].title == "<b>A</b>"  # title 不剥 HTML（让 LLM 看到原貌）
    assert "<p>" not in out[0].snippet   # snippet 剥了
    assert out[0].published_at and out[0].published_at.startswith("2026-05-13")


def test_fetch_all_returns_when_a_source_hangs(monkeypatch):
    """卡死的源不能拖住 fetch_all（2026-07-30 事故回归）。

    旧实现用 `with ThreadPoolExecutor(...)`，退出时 shutdown(wait=True) 会 join
    卡死的 worker —— as_completed 的 timeout 形同虚设，event_watch 那个实例永不
    结束，APScheduler max_instances=1 于是把之后每一次触发都 skip 掉。
    """
    import threading
    import time

    monkeypatch.delenv("SEARXNG_URL", raising=False)
    release = threading.Event()

    def _hang(*_a, **_kw):
        release.wait(60)  # 测试结束前一直卡着
        return []

    try:
        with patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news") as m_ddgs, \
             patch("openinvest.services.news_sources.yfinance_news.fetch_yfinance_news") as m_yf, \
             patch("openinvest.services.news_sources.rss_feed.fetch_rss", _hang):
            m_ddgs.return_value = _stub_items("ddgs", 2)
            m_yf.return_value = []
            t0 = time.monotonic()
            out = fetch_all(
                queries=["foo"],
                symbols=["NDQ.AX"],
                rss_feeds=[{"name": "r", "url": "https://feed"}],
                timeout_sec=1.0,
            )
            elapsed = time.monotonic() - t0
        assert elapsed < 10, f"fetch_all 被卡死的源拖了 {elapsed:.1f}s"
        assert len(out) == 2, "已经到手的源结果应照常返回"
    finally:
        release.set()


def test_yfinance_news_uses_search_and_keeps_only_related():
    from openinvest.services.news_sources.yfinance_news import fetch_yfinance_news

    def _n(title, related):
        return {"title": title, "link": f"https://y.example/{title}", "publisher": "P",
                "providerPublishTime": 1760000000, "relatedTickers": related}

    search = MagicMock()
    search.return_value.news = [_n("hit", ["SKP.V", "gc=f"]), _n("noise", ["LVS"]), _n("bare", [])]
    with patch("yfinance.Search", search):
        items = fetch_yfinance_news("GC=F", max_items=5)

    search.assert_called_once_with("GC=F", news_count=5)
    assert [i.title for i in items] == ["hit"]
    assert items[0].src_name == "yfinance:P"
    assert items[0].published_at.startswith("2025-10-09")


def test_slow_search_queue_cannot_starve_the_wire_quotes_or_feeds(monkeypatch):
    from threading import Event

    monkeypatch.delenv("SEARXNG_URL", raising=False)
    release = Event()

    def slow(**kwargs):
        release.wait(30)
        return []

    errors = {}
    try:
        with (
            patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news", slow),
            patch("openinvest.services.news_sources.akshare_news.fetch_cn_wire", return_value=_stub_items("wire", 1)),
            patch("openinvest.services.news_sources.yfinance_news.fetch_yfinance_news", return_value=_stub_items("yf", 1)),
            patch("openinvest.services.news_sources.rss_feed.fetch_rss", return_value=_stub_items("rss", 1)),
        ):
            items = fetch_all(
                queries=[f"slow-{i}" for i in range(12)], symbols=["TEST"], cn_wire=True,
                rss_feeds=[{"name": "fixture", "url": "https://test.invalid/feed"}],
                timeout_sec=1, source_errors=errors,
            )
    finally:
        release.set()
    assert {it.src_name for it in items} == {"stub:wire", "stub:yf", "stub:rss"}
    assert errors == {"ddgs": ["TimeoutError"] * 12, "yfinance": [], "akshare": [], "rss:fixture": []}


def test_local_capture_failures_are_not_reported_as_network_timeouts(monkeypatch):
    import sqlite3
    import pytest

    monkeypatch.delenv("SEARXNG_URL", raising=False)
    errors = {}
    with (
        patch("openinvest.services.news_sources.ddgs_news.fetch_ddgs_news", return_value=_stub_items("ddgs", 1)),
        patch("openinvest.services.source_reporting.capture_adapter_items", side_effect=sqlite3.OperationalError("disk full")),
        pytest.raises(sqlite3.OperationalError, match="disk full"),
    ):
        fetch_all(queries=["test"], capture=True, source_errors=errors)
    assert errors == {"ddgs": []}
