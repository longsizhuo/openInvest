"""Tests for openinvest.services.radar_adapter (TrendRadar read-only SQLite + calendar + cross-scoring)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from openinvest.core.memory_store import MemoryStore
from openinvest.services.radar_adapter import build_radar_brief, load_trendradar_items


def _create_trendradar_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE platforms (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE news_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            platform_id TEXT,
            rank INTEGER,
            url TEXT,
            first_crawl_time TEXT,
            last_crawl_time TEXT,
            crawl_count INTEGER
        );
        CREATE TABLE rss_feeds (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE rss_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            feed_id TEXT,
            url TEXT,
            published_at TEXT,
            summary TEXT,
            first_crawl_time TEXT,
            last_crawl_time TEXT
        );
        """
    )
    conn.execute("INSERT INTO platforms VALUES ('wallstreetcn', 'WallstreetCN')")
    conn.execute("INSERT INTO rss_feeds VALUES ('reuters', 'Reuters Markets')")
    # Historical item (pre-cutoff)
    conn.execute(
        "INSERT INTO news_items (title, platform_id, rank, url, first_crawl_time, last_crawl_time, crawl_count) "
        "VALUES (?, 'wallstreetcn', 1, 'https://example.com/qqq-1', '10:00', '11:30', 3)",
        ("纳斯达克 QQQ 半导体财报超预期引发关注",),
    )
    conn.execute(
        "INSERT INTO rss_items (title, feed_id, url, published_at, summary, first_crawl_time, last_crawl_time) "
        "VALUES (?, 'reuters', 'https://example.com/fed-1', '2024-06-10T08:00:00+00:00', 'Fed inflation stance cautious', '2024-06-10T09:00:00+00:00', '2024-06-10T10:00:00+00:00')",
        ("Fed flags sticky inflation risk ahead of rate decision",),
    )
    # Post-cutoff item in same DB (must be filtered by backtest_cutoff <= 2024-06-30)
    conn.execute(
        "INSERT INTO rss_items (title, feed_id, url, published_at, summary, first_crawl_time, last_crawl_time) "
        "VALUES (?, 'reuters', 'https://example.com/future', '2024-07-15T08:00:00+00:00', 'Future July event', '2024-07-15T09:00:00+00:00', '2024-07-15T09:00:00+00:00')",
        ("QQQ July 2024 future earnings surprise",),
    )
    conn.commit()
    conn.close()


def _seed_private_memory(tmp_path: Path) -> MemoryStore:
    mem = tmp_path / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "user.md").write_text(
        """---
name: user
type: profile
schema_version: 1
display_name: Test
risk_tolerance: Balanced
---
""",
        encoding="utf-8",
    )
    (mem / "portfolio.md").write_text(
        """---
schema_version: 2
name: portfolio
type: state
cash:
  CNY: 50000
holdings:
  - symbol: QQQ
    units: 20
    cost_basis: 420
    weight_pct: 30
---
""",
        encoding="utf-8",
    )
    (mem / "strategy.md").write_text(
        """---
name: strategy
type: strategy
schema_version: 1
target_assets:
  - symbol: QQQ
    display_name: Nasdaq 100
---
Focus on QQQ semiconductor cycle and inflation risk.
""",
        encoding="utf-8",
    )
    kb_dir = mem / "kb"
    kb_dir.mkdir()
    (kb_dir / "calendar.yml").write_text(
        """events:
  - scheduled_at: "2024-06-12T18:00:00+00:00"
    acquired_at: "2024-06-01T00:00:00+00:00"
    title: "FOMC Rate Decision"
    symbol: "QQQ"
    importance: 3
    kind: "macro"
""",
        encoding="utf-8",
    )
    return MemoryStore(root=mem)


def test_trendradar_readonly_and_lookahead_guard(tmp_path: Path):
    db_file = tmp_path / "trendradar" / "output" / "news" / "2024-06-10.db"
    _create_trendradar_db(db_file)

    as_of = datetime(2024, 6, 11, 12, 0, tzinfo=timezone.utc)
    items = load_trendradar_items(
        db_file.parent.parent.parent,
        window_hours=72,
        as_of=as_of,
        backtest_cutoff="2024-06-30",
        known_symbols=["QQQ"],
    )
    titles = [it["title"] for it in items]
    assert len(items) == 2
    assert any("QQQ" in t for t in titles)
    assert not any("July 2024 future" in t for t in titles)

    # Verify backtest_cutoff <= 2024-06-30 stops July item even if as_of is August 2024
    later_as_of = datetime(2024, 8, 1, 0, 0, tzinfo=timezone.utc)
    capped = load_trendradar_items(
        db_file,
        window_hours=24 * 60,
        as_of=later_as_of,
        backtest_cutoff="2024-06-30",
        known_symbols=["QQQ"],
    )
    assert not any("July 2024 future" in it["title"] for it in capped)


def test_build_radar_brief_cross_scoring_roles_and_advisory(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "trendradar" / "output" / "news" / "2024-06-10.db"
    _create_trendradar_db(db_file)
    store = _seed_private_memory(tmp_path)
    as_of = datetime(2024, 6, 11, 12, 0, tzinfo=timezone.utc)

    cio_brief = build_radar_brief(
        symbols=["QQQ"],
        role="cio",
        as_of=as_of,
        backtest_cutoff="2024-06-30",
        store=store,
        trendradar_path=db_file,
        window_hours=72,
    )
    assert cio_brief["status"] == "ok"
    assert cio_brief["count"] >= 2
    qqq_topic = next(t for t in cio_brief["topics"] if "QQQ" in t["symbols"])
    assert qqq_topic["private_score"] > 0
    assert qqq_topic["matched_holdings"] == ["QQQ"]
    assert qqq_topic["label_kind"] == "assessed_relevance_not_a_trade_instruction"
    assert any(t["kind"] == "calendar" and "FOMC" in t["title"] for t in cio_brief["topics"])

    # Macro & Quant never receive private fields; Quant only sees calendar
    macro_brief = build_radar_brief(
        symbols=["QQQ"],
        role="macro",
        as_of=as_of,
        backtest_cutoff="2024-06-30",
        store=store,
        trendradar_path=db_file,
        window_hours=72,
    )
    assert all("private_score" not in t and "matched_holdings" not in t for t in macro_brief["topics"])

    quant_brief = build_radar_brief(
        symbols=["QQQ"],
        role="quant",
        as_of=as_of,
        backtest_cutoff="2024-06-30",
        store=store,
        trendradar_path=db_file,
        window_hours=72,
    )
    assert quant_brief["topics"]
    assert all(t["kind"] == "calendar" and "private_score" not in t for t in quant_brief["topics"])

    # Advisory mode strips private scoring
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    adv_brief = build_radar_brief(
        symbols=["QQQ"],
        role="cio",
        as_of=as_of,
        backtest_cutoff="2024-06-30",
        store=store,
        trendradar_path=db_file,
        window_hours=72,
    )
    assert all("private_score" not in t for t in adv_brief["topics"])
