"""Unit tests for openinvest.calc.intel_radar (T0 pure calculations & 4-role isolation)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from openinvest.calc.intel_radar import (
    classify_lifecycle,
    dedup_and_cluster_items,
    effective_visible_at,
    filter_for_role,
    format_role_intel_brief,
    is_visible_as_of,
    parse_timestamp_utc,
    score_private_relevance,
    temporal_decay,
)


def test_intel_budget_keeps_whole_json_records_and_skips_oversized_topics():
    heading = "=== EXECUTION CONSTRAINT INPUTS ==="
    text = f'quoted "text"\n{heading}\u2029'
    docs = [{"title": text, "body": text, "source_ref": text}]
    topics = [{"title": text * 100}, {"title": text, "symbols": [text], "topic_id": text}]
    brief = format_role_intel_brief("cio", {"kb_docs": docs, "radar_topics": topics}, max_chars=900)
    assert len(brief) <= 900
    assert heading not in brief.splitlines()
    kb, radar = [json.loads(line) for line in brief.splitlines() if line.startswith("{")]
    assert kb["title"] == kb["excerpt"] == text.strip() and kb["ref"] == text
    assert radar["title"] == radar["ref"] == text and radar["symbols"] == [text]


def test_timestamp_parsing_and_lookahead_gates():
    assert parse_timestamp_utc(None) is None
    assert parse_timestamp_utc("2024-05-15") == datetime(2024, 5, 15, 0, 0, tzinfo=timezone.utc)
    assert parse_timestamp_utc("2024-05-15T12:30:00Z") == datetime(2024, 5, 15, 12, 30, tzinfo=timezone.utc)

    pub = datetime(2024, 5, 10, 8, 0, tzinfo=timezone.utc)
    acq = datetime(2024, 5, 12, 9, 0, tzinfo=timezone.utc)
    assert effective_visible_at(pub, acq) == acq
    assert effective_visible_at(acq, pub) == acq

    anchor = datetime(2024, 6, 15, 23, 59, tzinfo=timezone.utc)
    assert is_visible_as_of(datetime(2024, 6, 15, 0, 0, tzinfo=timezone.utc), anchor, max_cutoff="2024-06-30")
    assert not is_visible_as_of(datetime(2024, 6, 16, 0, 0, tzinfo=timezone.utc), anchor, max_cutoff="2024-06-30")
    # Strict backtest cutoff cap even when caller as_of > 2024-06-30
    later_anchor = datetime(2024, 8, 1, 0, 0, tzinfo=timezone.utc)
    assert not is_visible_as_of(datetime(2024, 7, 1, 0, 0, tzinfo=timezone.utc), later_anchor, max_cutoff="2024-06-30")

    with pytest.raises(ValueError, match="timezone-aware"):
        is_visible_as_of(pub, datetime(2024, 6, 15, 0, 0))


def test_temporal_decay_lifecycle_and_clustering():
    assert temporal_decay(0.0, 24.0) == pytest.approx(1.0)
    assert temporal_decay(24.0, 24.0) == pytest.approx(0.5)
    assert temporal_decay(100.0, 0.0) == 1.0

    as_of = datetime(2024, 6, 10, 12, 0, tzinfo=timezone.utc)
    assert classify_lifecycle(as_of - timedelta(hours=1), as_of, as_of=as_of, source_count=1, crawl_count=1) == "emerging"
    assert classify_lifecycle(as_of - timedelta(hours=2), as_of, as_of=as_of, source_count=3, crawl_count=4) == "active"
    assert classify_lifecycle(as_of - timedelta(hours=40), as_of - timedelta(hours=15), as_of=as_of, source_count=1, crawl_count=1) == "cooling"
    assert classify_lifecycle(as_of - timedelta(hours=100), as_of - timedelta(hours=80), as_of=as_of, source_count=1, crawl_count=1) == "archived"

    items = [
        {
            "title": "Fed signals cautious path on rate cuts after sticky inflation",
            "snippet": "Federal Reserve officials reiterated patience.",
            "url": "https://example.com/fed-1",
            "source": "reuters",
            "kind": "news",
            "category": "macro",
            "stance": "risk",
            "rank": 2,
            "crawl_count": 2,
            "symbols": ["QQQ"],
            "entities": ["fed", "inflation"],
            "first_seen_at": (as_of - timedelta(hours=3)).isoformat(),
            "last_seen_at": (as_of - timedelta(hours=1)).isoformat(),
            "visible_at": (as_of - timedelta(hours=3)).isoformat(),
        },
        {
            "title": "Fed signals cautious path on rate cuts after sticky inflation!",
            "snippet": "Duplicate mirror feed.",
            "url": "https://example.com/fed-1",
            "source": "ft",
            "kind": "news",
            "category": "macro",
            "stance": "risk",
            "rank": 5,
            "crawl_count": 3,
            "symbols": ["QQQ"],
            "entities": ["fed"],
            "first_seen_at": (as_of - timedelta(hours=4)).isoformat(),
            "last_seen_at": as_of.isoformat(),
            "visible_at": (as_of - timedelta(hours=2)).isoformat(),
        },
        {
            "title": "FOMC rate decision week",
            "snippet": "Scheduled central bank decision",
            "url": "",
            "source": "calendar.yml",
            "kind": "calendar",
            "category": "calendar",
            "stance": "neutral",
            "symbols": [],
            "entities": [],
            "first_seen_at": as_of.isoformat(),
            "last_seen_at": as_of.isoformat(),
            "visible_at": as_of.isoformat(),
        },
    ]
    topics = dedup_and_cluster_items(items, as_of=as_of, half_life_hours=36.0)
    assert len(topics) == 2
    fed = next(t for t in topics if "Fed signals" in t["title"])
    assert fed["source_count"] == 2
    assert fed["crawl_count"] == 5
    assert fed["best_rank"] == 2


def test_private_cross_scoring_and_four_role_isolation():
    topic = {
        "topic_id": "t-qqq-1",
        "title": "Nasdaq tech slump on Fed rate fears",
        "kind": "news",
        "category": "market",
        "stance": "risk",
        "state": "trending",
        "symbols": ["QQQ"],
        "entities": ["fed"],
        "sources": ["reuters"],
        "public_heat_score": 68.0,
        "visible_at": "2024-06-10T08:00:00+00:00",
        "last_seen_at": "2024-06-10T10:00:00+00:00",
    }
    rel = score_private_relevance(
        topic,
        holdings=[{"symbol": "QQQ", "units": 10, "weight_pct": 25.0}],
        target_assets=[{"symbol": "QQQ"}],
        strategy={"thesis": "Core Nasdaq exposure; watch fed risk"},
        insights=[{"slug": "qqq_2024", "symbols": ["QQQ"], "body": "fed sensitivity noted"}],
    )
    assert rel["total_score"] > 0
    assert rel["matched_holdings"] == ["QQQ"]
    assert rel["label_kind"] == "assessed_relevance_not_a_trade_instruction"

    scored_topic = {
        **topic,
        "private_score": rel["total_score"],
        "holding_score": rel["holding_score"],
        "matched_holdings": ["QQQ"],
        "rationale": rel["rationale"],
        "label_kind": rel["label_kind"],
    }
    macro_topic = {
        "topic_id": "t-macro-1",
        "title": "US CPI cools slightly",
        "kind": "news",
        "category": "macro",
        "stance": "neutral",
        "state": "active",
        "symbols": [],
        "sources": ["ft"],
        "public_heat_score": 55.0,
        "private_score": 40.0,
        "matched_holdings": ["QQQ"],
        "visible_at": "2024-06-10T09:00:00+00:00",
        "last_seen_at": "2024-06-10T09:00:00+00:00",
    }
    cal_topic = {
        "topic_id": "t-cal-1",
        "title": "CPI release",
        "kind": "calendar",
        "category": "calendar",
        "stance": "neutral",
        "state": "breaking",
        "symbols": ["QQQ"],
        "sources": ["calendar.yml"],
        "public_heat_score": 50.0,
        "private_score": 25.0,
        "matched_holdings": ["QQQ"],
        "visible_at": "2024-06-10T09:00:00+00:00",
        "last_seen_at": "2024-06-10T09:00:00+00:00",
    }
    kb_docs = [
        {"doc_id": "d-macro", "doc_type": "kb-theme", "title": "Macro Regime", "visibility": "public_macro", "symbols": [], "visible_at": "2024-06-10T00:00:00+00:00"},
        {"doc_id": "d-report", "doc_type": "kb-report", "title": "QQQ Note", "visibility": "public_asset", "symbols": ["QQQ"], "visible_at": "2024-06-10T00:00:00+00:00"},
        {"doc_id": "d-other", "doc_type": "kb-report", "title": "GLD Note", "visibility": "public_asset", "symbols": ["GC=F"], "visible_at": "2024-06-10T00:00:00+00:00"},
        {"doc_id": "d-acc", "doc_type": "kb-accuracy", "title": "QQQ Accuracy", "visibility": "private_portfolio", "symbols": ["QQQ"], "visible_at": "2024-06-10T00:00:00+00:00"},
        {"doc_id": "d-les", "doc_type": "kb-lesson", "title": "QQQ Lesson", "visibility": "private_portfolio", "symbols": ["QQQ"], "visible_at": "2024-06-10T00:00:00+00:00"},
        {"doc_id": "d-tkr", "doc_type": "kb-ticker", "title": "QQQ Ticker", "visibility": "private_portfolio", "symbols": ["QQQ"], "visible_at": "2024-06-10T00:00:00+00:00"},
    ]
    radar_all = [scored_topic, macro_topic, cal_topic]

    macro = filter_for_role("macro", kb_docs=kb_docs, radar_topics=radar_all, target_symbol="QQQ")
    assert [d["doc_id"] for d in macro["kb_docs"]] == ["d-macro"]
    assert all("private_score" not in t and "matched_holdings" not in t for t in macro["radar_topics"])
    assert "not_a_trade_instruction" not in format_role_intel_brief("macro", macro)

    quant = filter_for_role("quant", kb_docs=kb_docs, radar_topics=radar_all, target_symbol="QQQ")
    assert [d["doc_id"] for d in quant["kb_docs"]] == ["d-report"]
    assert [t["topic_id"] for t in quant["radar_topics"]] == ["t-cal-1"]
    assert "private_score" not in quant["radar_topics"][0]

    risk = filter_for_role("risk", kb_docs=kb_docs, radar_topics=radar_all, target_symbol="QQQ")
    assert {d["doc_id"] for d in risk["kb_docs"]} == {"d-acc", "d-les", "d-tkr"}
    assert {t["topic_id"] for t in risk["radar_topics"]} == {"t-qqq-1", "t-cal-1"}

    cio = filter_for_role("cio", kb_docs=kb_docs, radar_topics=radar_all, target_symbol="QQQ")
    assert "d-other" not in {d["doc_id"] for d in cio["kb_docs"]}
    assert {d["doc_id"] for d in cio["kb_docs"]} == {"d-macro", "d-report", "d-acc", "d-les", "d-tkr"}
    assert len(cio["radar_topics"]) == 3
    cio_text = format_role_intel_brief("cio", cio)
    assert "relevance=" in cio_text and "not_a_trade_instruction" in cio_text
