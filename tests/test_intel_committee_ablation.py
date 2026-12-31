"""Integration tests for IntelConfig, 4-mode ablation in session/coordinator, and backtest cutoff patches."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from openinvest.core.config import IntelConfig, load_config, reset_config
from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.services.kb_export import ingest_note


def _seed_committee_memory(mem: Path) -> None:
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
    (mem / "strategy.md").write_text(
        """---
name: strategy
type: strategy
schema_version: 1
target_assets:
  - symbol: TEST.AX
    display_name: Test Asset
    channel: direct
    max_single_invest_cny: 10000
updated: '2024-05-15T00:00:00+00:00'
---
Test strategy with TEST.AX focus.
""",
        encoding="utf-8",
    )
    (mem / "portfolio.md").write_text(
        """---
schema_version: 2
cash:
  CNY: 100000.0
holdings:
  - symbol: TEST.AX
    units: 10
    cost_basis: 95.0
    weight_pct: 20.0
name: portfolio
type: state
updated: '2024-05-15T00:00:00+00:00'
---
""",
        encoding="utf-8",
    )
    (mem / "MEMORY.md").write_text("# Test\n", encoding="utf-8")
    (mem / "portfolio_history.jsonl").write_text("", encoding="utf-8")
    (mem / "insights").mkdir(exist_ok=True)
    (mem / "insights" / "test_ax_legacy.md").write_text(
        "---\nname: test_ax_legacy\ntype: insight\n---\nLEGACY_INSIGHT_SENTINEL\n",
        encoding="utf-8",
    )
    state = mem / ".state"
    state.mkdir(exist_ok=True)
    (state / "processed_emails.json").write_text("[]", encoding="utf-8")


def _seed_intel_sources(mem: Path, tr_db: Path) -> None:
    store = MemoryStore(root=mem)
    now = datetime(2024, 6, 15, 12, 0, tzinfo=timezone.utc)
    ingest_note(
        "Global Liquidity Regime",
        "KB_MACRO_SENTINEL liquidity easing cycle.",
        doc_type="kb-theme",
        visibility="public_macro",
        published_at="2024-06-14T00:00:00+00:00",
        store=store,
        now=now,
    )
    ingest_note(
        "TEST.AX Valuation Note",
        "KB_QUANT_SENTINEL technical support zone.",
        doc_type="kb-report",
        symbols=["TEST.AX"],
        visibility="public_asset",
        published_at="2024-06-14T00:00:00+00:00",
        store=store,
        now=now,
    )
    ingest_note(
        "TEST.AX Drawdown Lesson",
        "KB_RISK_LESSON_SENTINEL avoid chasing spikes.",
        doc_type="kb-lesson",
        symbols=["TEST.AX"],
        visibility="private_portfolio",
        published_at="2024-06-14T00:00:00+00:00",
        store=store,
        now=now,
    )
    ingest_note(
        "TEST.AX Future September Note",
        "FUTURE_LEAK_SENTINEL post cutoff.",
        doc_type="kb-report",
        symbols=["TEST.AX"],
        visibility="public_asset",
        published_at="2024-09-10T00:00:00+00:00",
        store=store,
        now=datetime(2024, 9, 10, 0, 0, tzinfo=timezone.utc),
    )

    tr_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(tr_db)
    conn.executescript(
        """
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
    conn.execute("INSERT INTO rss_feeds VALUES ('reuters', 'Reuters')")
    conn.execute(
        "INSERT INTO rss_items (title, feed_id, url, published_at, summary, first_crawl_time, last_crawl_time) "
        "VALUES ('RADAR_RISK_SENTINEL TEST.AX crash warning', 'reuters', 'https://ex.com/r1', "
        "'2024-06-15T08:00:00+00:00', 'Fed hike shock', '2024-06-15T09:00:00+00:00', '2024-06-15T10:00:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_intel_config_defaults_and_validation():
    cfg = load_config()
    assert cfg.intel.mode == "kb_and_radar"
    assert cfg.intel.backtest_max_cutoff == "2024-06-30"

    with pytest.raises(ValueError, match="intel.mode"):
        IntelConfig(mode="invalid_mode")
    with pytest.raises(ValueError, match="isoformat"):
        IntelConfig(backtest_max_cutoff="not-a-date")


def test_ablation_modes_in_session_and_coordinator(tmp_path: Path, monkeypatch):
    mem = tmp_path / "memory"
    _seed_committee_memory(mem)
    tr_db = tmp_path / "trendradar.db"
    _seed_intel_sources(mem, tr_db)

    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", mem)
    monkeypatch.setenv("INVEST_INTEL_TRENDRADAR_PATH", str(tr_db))
    monkeypatch.setenv("INVEST_INTEL_RADAR_WINDOW_HOURS", "240")
    reset_config()

    from openinvest.core.runner.loaders import load_intel_bundle
    from openinvest.core.runner import coordinator as coord_mod, session as session_mod

    as_of = datetime(2024, 6, 16, 0, 0, tzinfo=timezone.utc)
    pm = PortfolioManager(store=MemoryStore(root=mem))

    b_leg = load_intel_bundle("TEST.AX", mode="legacy", as_of=as_of, pm=pm)
    assert all(not v for v in b_leg["roles"].values())

    b_none = load_intel_bundle("TEST.AX", mode="none", as_of=as_of, pm=pm)
    assert all(not v for v in b_none["roles"].values())

    b_radar = load_intel_bundle("TEST.AX", mode="radar_only", as_of=as_of, pm=pm)
    assert "RADAR_RISK_SENTINEL" in b_radar["roles"]["risk"]
    assert "RADAR_RISK_SENTINEL" not in b_radar["roles"]["quant"]
    assert "KB_MACRO_SENTINEL" not in b_radar["roles"]["macro"]

    b_both = load_intel_bundle("TEST.AX", mode="kb_and_radar", as_of=as_of, pm=pm)
    assert "KB_MACRO_SENTINEL" in b_both["roles"]["macro"]
    assert "KB_RISK_LESSON_SENTINEL" not in b_both["roles"]["macro"]
    assert "KB_QUANT_SENTINEL" in b_both["roles"]["quant"]
    assert "KB_RISK_LESSON_SENTINEL" not in b_both["roles"]["quant"]
    assert "KB_RISK_LESSON_SENTINEL" in b_both["roles"]["risk"]
    assert "KB_QUANT_SENTINEL" in b_both["roles"]["cio"]
    assert "RADAR_RISK_SENTINEL" in b_both["roles"]["cio"]
    assert "FUTURE_LEAK_SENTINEL" not in b_both["roles"]["cio"]

    # Fake market & model stubs for session & coordinator
    dates = pd.date_range("2024-01-01", "2024-06-15", freq="D")
    fake_df = pd.DataFrame(
        {"Open": 100.0, "High": 102.0, "Low": 98.0, "Close": 100.0, "Volume": 1000},
        index=dates,
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: fake_df.copy())
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda *a, **kw: {"vix": 15.0})
    monkeypatch.setattr("openinvest.core.runner.session.build_probability_table_from_ohlc", lambda *a, **kw: {})
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **kw: "VIX=15")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **kw: "PE=20")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights", lambda *a, **kw: "LEGACY_INSIGHT_SENTINEL")
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda *a, **kw: "LEGACY_EVENT_SENTINEL")
    monkeypatch.setattr("openinvest.core.runner.session.record_intervention", lambda *a, **kw: None)

    captured_macro_calls = []
    captured_committee_calls = []

    def fake_macro_view(macro_data_brief: str, *, event_brief: str = "", analysis_as_of=None, intel_brief: str = ""):
        captured_macro_calls.append({"event_brief": event_brief, "intel_brief": intel_brief})
        return "MACRO_VIEW_OK"

    def fake_run_committee(asset, **kwargs):
        captured_committee_calls.append(kwargs)
        return {
            "asset": asset["symbol"],
            "verdict": {"verdict": "HOLD", "confidence": 0.6, "alloc_cny": 0},
            "report": {"ok": True},
            "debate": {"final_round": 1, "converged": True},
            "input_health": kwargs.get("input_health", {}),
        }

    monkeypatch.setattr(session_mod, "run_macro_view", fake_macro_view)
    monkeypatch.setattr(session_mod, "run_committee", fake_run_committee)

    res_both = session_mod.run_committee_session(
        ["TEST.AX"],
        event_as_of=as_of,
        intel_mode_override="kb_and_radar",
    )
    assert res_both["audit"]["intel_mode"] == "kb_and_radar"
    assert res_both["event_brief"] == ""  # suppressed in non-legacy
    assert res_both["audit"]["kb_doc_ids"]
    assert res_both["audit"]["radar_topic_ids"]
    assert "KB_MACRO_SENTINEL" in captured_macro_calls[-1]["intel_brief"]
    assert captured_committee_calls[-1]["prior_insights"] == ""
    assert "KB_RISK_LESSON_SENTINEL" in captured_committee_calls[-1]["intel_context"]["risk"]

    res_leg = session_mod.run_committee_session(["TEST.AX"], intel_mode_override="legacy")
    assert res_leg["audit"]["intel_mode"] == "legacy"
    assert res_leg["event_brief"] == "LEGACY_EVENT_SENTINEL"
    assert "LEGACY_INSIGHT_SENTINEL" in captured_committee_calls[-1]["prior_insights"]
    assert "intel_context" not in captured_committee_calls[-1]

    # Coordinator path checks
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", lambda *a, **kw: fake_df.copy())
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_macro_data", lambda *a, **kw: {"vix": 15.0})
    monkeypatch.setattr(coord_mod, "resolve_event_brief_multi", lambda *a, **kw: "LEGACY_EVENT_SENTINEL")
    monkeypatch.setattr(coord_mod, "load_sentiment_brief", lambda *a, **kw: "VIX=15")
    monkeypatch.setattr(coord_mod, "load_valuation_brief", lambda *a, **kw: "PE=20")

    brief_kb = coord_mod.prepare_committee_brief("TEST.AX", intel_mode_override="kb_only")
    assert brief_kb["intel_mode"] == "kb_only"
    assert brief_kb["event_brief"] == ""
    assert brief_kb["prior_insights"] == ""
    assert "KB_MACRO_SENTINEL" in brief_kb["prompts"]["macro_strategist"]
    assert "KB_RISK_LESSON_SENTINEL" in brief_kb["prompts"]["risk_round1"]
    assert "KB_RISK_LESSON_SENTINEL" not in brief_kb["prompts"]["quant_round1"]


def test_backtest_patch_enforces_intel_lookahead_cutoff(tmp_path: Path, monkeypatch):
    import hashlib
    import json
    from tests.backtest_workspace import bind_workspace
    from scripts.backtest_market import DailyTape
    bind_workspace(monkeypatch, tmp_path)
    mem = tmp_path / "memory"
    _seed_committee_memory(mem)
    tr_db = tmp_path / "trendradar.db"
    _seed_intel_sources(mem, tr_db)
    reset_config()

    from scripts.backtest_committee import _patch_tools_to_date
    from openinvest.services import kb_export

    db = tmp_path / "db"
    (db / "replay.jsonl").write_text("")
    kb = mem / "kb"
    records = [{"path": str(p.relative_to(kb)), "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "visible_at": "2024-06-15T12:00:00Z", "source": "test:archive"}
               for p in kb.rglob("*.md") if "KB_QUANT_SENTINEL" in p.read_text() or "FUTURE_LEAK" in p.read_text()]
    assert len(records) == 2
    with _patch_tools_to_date("2024-06-20"):
        assert not kb_export.search_kb("TEST.AX", symbols=["TEST.AX"])
    (db / "kb_versions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    tape = DailyTape.from_workspace()
    with _patch_tools_to_date("2024-06-20", tape=tape):
        hits = kb_export.search_kb("TEST.AX", symbols=["TEST.AX"], use_qmd=True)
        assert any("TEST.AX Valuation Note" == h["title"] for h in hits)
        assert not any("Future September" in h["title"] for h in hits)
        assert not kb_export.search_kb("TEST.AX", as_of=datetime(2024,6,14,tzinfo=timezone.utc))
        note = kb / next(h["path"] for h in hits if h["title"] == "TEST.AX Valuation Note")
        note.write_text(note.read_text() + "\nLATER REVISION")
        assert not kb_export.search_kb("TEST.AX", symbols=["TEST.AX"])
