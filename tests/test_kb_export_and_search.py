"""Tests for openinvest.services.kb_export (OKF compilation, Eligibility, lookahead & qmd fallback)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.memory_store import MemoryStore
from openinvest.services.kb_export import (
    export_kb,
    ingest_note,
    kb_root,
    lint_kb,
    search_kb,
    sync_qmd_index,
)


def _seed_store(tmp_path: Path) -> MemoryStore:
    mem = tmp_path / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "strategy.md").write_text(
        """---
name: strategy
type: strategy
schema_version: 1
target_assets:
  - symbol: QQQ
    display_name: Nasdaq 100
    channel: us_etf
    tracks: [NDX]
---
Core strategy document.
""",
        encoding="utf-8",
    )
    ins_dir = mem / "insights"
    ins_dir.mkdir()
    (ins_dir / "qqq_pattern.md").write_text(
        """---
name: qqq_pattern
type: insight
---
QQQ mean reversion often stalls above 20d stretch.
""",
        encoding="utf-8",
    )

    dreams = mem / ".dreams"
    dreams.mkdir()
    r_ok = {"date": "2024-05-01", "asset": "QQQ", "verdict": "BUY", "hits": {"30d": True}}
    r_excl = {"date": "2024-05-02", "asset": "GLD", "verdict": "BUY", "hits": {"30d": False}}
    (dreams / "verdict_review.jsonl").write_text(
        json.dumps(r_ok) + "\n" + json.dumps(r_excl) + "\n",
        encoding="utf-8",
    )
    store = MemoryStore(root=mem)
    policy = Eligibility(store.data_root)
    policy.directory.mkdir(parents=True, exist_ok=True)
    ok_id = f"review:{digest(r_ok)}"
    excl_id = f"review:{digest(r_excl)}"
    (policy.directory / "eligibility.json").write_text(
        json.dumps({
            "schema": 1,
            "artifacts": {
                ok_id: {
                    "sha256": digest(r_ok),
                    "source_validity": "valid",
                    "origin": "prospective",
                    "allowed_uses": ["publish", "advice", "audit"],
                    "parents": [],
                    "review_id": "test-review-1",
                    "reviewed_at": "2024-05-01T00:00:00+00:00",
                },
                excl_id: {
                    "sha256": digest(r_excl),
                    "source_validity": "valid",
                    "origin": "prospective",
                    "allowed_uses": ["publish", "advice", "audit"],
                    "parents": [],
                    "review_id": "test-review-2",
                    "reviewed_at": "2024-05-02T00:00:00+00:00",
                },
            },
        }),
        encoding="utf-8",
    )
    (policy.directory / "exclusions.jsonl").write_text("", encoding="utf-8")
    policy.revoke(excl_id, reason="synthetic excluded sample")
    (dreams / "interventions.jsonl").write_text(
        json.dumps({"date": "2024-05-10", "asset": "QQQ", "rule": "atr_defense", "summary": "Blocked FOMO buy on spike"}) + "\n",
        encoding="utf-8",
    )
    return store


def test_export_lint_eligibility_and_lookahead(tmp_path: Path):
    store = _seed_store(tmp_path)
    as_of = datetime(2024, 5, 20, 12, 0, tzinfo=timezone.utc)
    res = export_kb(store=store, as_of=as_of)
    assert res["status"] == "ok"
    assert res["pages_written"] >= 3

    root = kb_root(store)
    assert (root / "INDEX.md").exists()
    assert (root / "LOG.md").exists()
    assert (root / "tickers" / "QQQ.md").exists()
    assert (root / "accuracy" / "QQQ.md").exists()
    # Excluded review must not produce an accuracy page
    assert not (root / "accuracy" / "GLD.md").exists()

    lint_ok = lint_kb(store=store)
    assert lint_ok["errors"] == []

    # Future or post-cutoff notes must never leak
    ingest_note(
        "QQQ 2024 H1 Outlook",
        "Semiconductor capex remains resilient for QQQ constituents.",
        doc_type="kb-report",
        symbols=["QQQ"],
        visibility="public_asset",
        published_at="2024-05-15T00:00:00+00:00",
        store=store,
        now=as_of,
    )
    ingest_note(
        "QQQ 2024 H2 Post-Cutoff Leakage",
        "Future September 2024 earnings outcome.",
        doc_type="kb-report",
        symbols=["QQQ"],
        visibility="public_asset",
        published_at="2024-09-01T00:00:00+00:00",
        store=store,
        now=datetime(2024, 9, 1, 0, 0, tzinfo=timezone.utc),
    )

    hits_capped = search_kb(
        "QQQ capex outcome",
        symbols=["QQQ"],
        as_of=datetime(2024, 10, 1, 0, 0, tzinfo=timezone.utc),
        backtest_cutoff="2024-06-30",
        store=store,
        use_qmd=False,
    )
    titles = [h["title"] for h in hits_capped]
    assert "QQQ 2024 H1 Outlook" in titles
    assert "QQQ 2024 H2 Post-Cutoff Leakage" not in titles


def test_advisory_blocks_private_kb_and_lint_catches_invalid(tmp_path: Path, monkeypatch):
    store = _seed_store(tmp_path)
    as_of = datetime(2024, 5, 20, 12, 0, tzinfo=timezone.utc)
    export_kb(store=store, as_of=as_of)
    ingest_note(
        "Macro Inflation Regime",
        "US Treasury yields and CPI trends shape liquidity.",
        doc_type="kb-theme",
        visibility="public_macro",
        published_at="2024-05-10T00:00:00+00:00",
        store=store,
        now=as_of,
    )

    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    adv_hits = search_kb(
        "QQQ Macro",
        store=store,
        as_of=datetime(2024, 6, 1, 0, 0, tzinfo=timezone.utc),
        use_qmd=False,
    )
    assert adv_hits
    assert all(h["visibility"] != "private_portfolio" for h in adv_hits)

    # Broken frontmatter detected by lint_kb
    broken_path = kb_root(store) / "reports" / "broken.md"
    broken_path.parent.mkdir(parents=True, exist_ok=True)
    broken_path.write_text("# Missing frontmatter", encoding="utf-8")
    lint_bad = lint_kb(store=store)
    assert any("broken.md" in err for err in lint_bad["errors"])


def test_sync_qmd_graceful_when_missing(tmp_path: Path, monkeypatch):
    store = _seed_store(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    res = sync_qmd_index(store=store)
    assert res["status"] == "unavailable"
    assert res["reason"] == "qmd_not_installed"


def test_export_merges_underscore_committee_files_into_canonical_symbol(tmp_path: Path):
    mem = tmp_path / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "strategy.md").write_text(
        """---
name: strategy
type: strategy
schema_version: 1
target_assets:
  - symbol: GC=F
    display_name: Gold Futures
    channel: gold
---
""",
        encoding="utf-8",
    )
    c_dir = mem / ".committee" / "2024-05-10"
    c_dir.mkdir(parents=True)
    (c_dir / "GC_F.md").write_text(
        """---
verdict: HOLD
confidence: 0.6
---
VERDICT: HOLD
Historical gold hold memo.
""",
        encoding="utf-8",
    )
    store = MemoryStore(root=mem)
    res = export_kb(store=store, as_of=datetime(2024, 5, 11, 0, 0, tzinfo=timezone.utc))
    assert res["paths"].count("tickers/GC_F.md") == 1

    hits = search_kb(
        "GC=F",
        symbols=["GC=F"],
        store=store,
        as_of=datetime(2024, 5, 12, 0, 0, tzinfo=timezone.utc),
        use_qmd=False,
    )
    assert any(h["path"] == "tickers/GC_F.md" and h["symbols"] == ["GC=F"] for h in hits)
