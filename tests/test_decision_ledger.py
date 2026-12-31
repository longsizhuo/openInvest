"""decision_ledger 契约测试 —— parse / 幂等 / 成交匹配（issue #133 Decision 9）。"""
from __future__ import annotations

import json
import pytest
from datetime import datetime, timedelta

from openinvest.core.decision_ledger import (
    decision_trade_evidence,
    list_decisions,
    parse_committee_file,
    record_execution,
)

MD = """# Committee: 伦敦金

**Date**: 2026-07-03
**Symbol**: GC=F
**Verdict**: HOLD (confidence 0.65)
**Suggested allocation CNY**: -5,000

## Macro Context Snapshot (for post-hoc attribution)

```json
{"vix": 15.81}
```
"""


def test_parse_committee_file(tmp_path):
    p = tmp_path / "GC_F.md"
    p.write_text(MD, encoding="utf-8")
    got = parse_committee_file(p)
    assert got == {
        "verdict": "HOLD",
        "confidence": 0.65,
        "macro_at_decision": {"vix": 15.81},
        "symbol": "GC=F",
        "alloc_cny": -5000.0,
        "alloc_currency": "CNY",
        "input_health": {},   # 老存档无 Input Health 块 → {}（不猜）
        "provider": None,     # 只有 Coordinator 落盘的 "**Provider**: X (skill mode)" 行才有（复盘认老 Coordinator 存档用）
        "run_at": None,
        "cio_memo": None,     # MD 样本无 CIO Memo 节
    }
    assert parse_committee_file(tmp_path / "missing.md") is None


def _legacy(monkeypatch, root, day="2026-07-01"):
    import openinvest.core.memory_store as ms

    monkeypatch.setattr(ms, "MEMORY_ROOT", root)
    folder = root / ".committee" / day
    folder.mkdir(parents=True)
    (folder / "GC_F.md").write_text(MD.replace("2026-07-03", day))


def test_record_execution_idempotent(monkeypatch, tmp_path):
    _legacy(monkeypatch, tmp_path)
    p = tmp_path / "executions.jsonl"
    r1 = record_execution("2026-07-01/GC=F", False, reason="太贵", path=p)
    r2 = record_execution("2026-07-01/GC=F", False, reason="太贵", path=p)  # 重放
    assert r1 == r2
    assert len(p.read_text().splitlines()) == 1
    # 改口 → 新行 append，读方取最后一条
    record_execution("2026-07-01/GC=F", True, reason="想通了", path=p)
    lines = [json.loads(x) for x in p.read_text().splitlines()]
    assert len(lines) == 2 and lines[-1]["executed"] is True


def test_record_execution_rejects_bad_id(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        record_execution("no-slash", True, path=tmp_path / "e.jsonl")


def test_match_trades_requires_explicit_compatible_link():
    day, symbol = "2026-07-03", "GC=F"
    did = f"{day}/{symbol}"
    trade = {"ts": day, "symbol": symbol, "direction": "SELL", "status": "executed"}
    trades = [
        {**trade, "id": 1},
        {**trade, "id": 2, "verdict_id": did, "direction": "BUY"},
        {**trade, "id": 3, "verdict_id": did, "ts": "2026-08-01"},
        {**trade, "id": 4, "verdict_id": did, "symbol": "AAPL"},
        {**trade, "id": 5, "verdict_id": "2026-07-02/GC=F"},
    ]
    matched = decision_trade_evidence(trades, did, day, symbol, "TRIM")["matched_trades"]
    assert [t["id"] for t in matched] == [3]
    assert decision_trade_evidence(trades[:1], did, day, symbol, "TRIM")["matched_trades"] == []
    assert decision_trade_evidence(trades, did, day, symbol, "HOLD")["matched_trades"] == []


def test_vid_matches_legacy_transcript_path():
    """旧文档口径（transcript 路径）也要能显式关联（review finding #5）。"""
    from openinvest.core.decision_ledger import _vid_matches
    assert _vid_matches("memory/.committee/2026-07-03/GC_F.md",
                        "2026-07-03/GC=F", "2026-07-03", "GC=F")
    assert _vid_matches("2026-07-03/GC=F", "2026-07-03/GC=F", "2026-07-03", "GC=F")
    assert not _vid_matches("memory/.committee/2026-07-02/GC_F.md",
                            "2026-07-03/GC=F", "2026-07-03", "GC=F")


def test_record_execution_concurrent_no_double_append(monkeypatch, tmp_path):
    """并发相同重放只落一行（ADR-016 原子幂等闸，review finding #9）。"""
    from concurrent.futures import ThreadPoolExecutor
    _legacy(monkeypatch, tmp_path)
    p = tmp_path / "e.jsonl"

    def w(_):
        # 每次调用独立 open → 独立 open-file-description → flock 真实互斥
        record_execution("2026-07-01/GC=F", False, reason="x", path=p)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(w, range(16)))
    assert len(p.read_text().splitlines()) == 1


# ---------- list_decisions() 端到端（回归：本体之前零覆盖，只测过 parse/match/record 三个子函数）----------

class _FakeTradesDB:
    """免碰真实 db/trades.db —— list_decisions() 内部 `TradesDB()` 局部 import，
    patch 源模块属性即可让每次调用都拿到这个假类。trades 内容由测试用例注入。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def list_trades(self, limit=10000):
        return list(self._TRADES)

    def get_trade(self, ref):
        return next((t for t in self._TRADES if t["id"] == ref), None)


def test_list_decisions_end_to_end_seeded_ledger(monkeypatch, tmp_path):
    """种委员会 md + interventions + verdict_review + executions + 假 trades，
    验证 list_decisions() 真的把四份账本 join 成一条完整记录，而不是静默退化成
    空列表——list_decisions() 之前没有任何测试直接调用过它本体（同 #197 那类风险：
    上游任一环节（MemoryStore 路径解析 / 目录遍历 / join 条件）写错都不会被现有
    测试发现，因为大家只测了 parse_committee_file / _match_trades / record_execution
    这几个子函数）。
    """
    import openinvest.core.memory_store as ms
    import openinvest.db.trades_db as trades_db_mod

    monkeypatch.setattr(ms, "MEMORY_ROOT", tmp_path)
    monkeypatch.setattr(trades_db_mod, "TradesDB", _FakeTradesDB)

    date = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    sym = "GC=F"
    decision_id = f"{date}/{sym}"
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [
        {"id": 1, "verdict_id": decision_id, "symbol": sym, "direction": "SELL",
         "units": 2, "ts": "2026-01-01T00:00:00", "status": "executed", "price": 500.0}
    ], raising=False)

    committee_dir = tmp_path / ".committee" / date
    committee_dir.mkdir(parents=True)
    (committee_dir / "GC_F.md").write_text(
        f"# Committee: 伦敦金\n\n"
        f"**Date**: {date}\n"
        f"**Symbol**: {sym}\n"
        f"**Verdict**: TRIM (confidence 0.72)\n"
        f"**Suggested allocation CNY**: -8,000\n\n"
        f"## Macro Context Snapshot (for post-hoc attribution)\n\n"
        f'```json\n{{"vix": 15.81}}\n```\n',
        encoding="utf-8",
    )

    dreams = tmp_path / ".dreams"
    dreams.mkdir(parents=True)
    (dreams / "interventions.jsonl").write_text(
        json.dumps({"date": date, "asset": sym, "rule": "sanity4_concentration",
                    "rule_family": "concentration", "original_verdict": "TRIM",
                    "original_alloc": -8000}) + "\n",
        encoding="utf-8",
    )
    (dreams / "verdict_review.jsonl").write_text(
        json.dumps({"date": date, "asset": sym, "source": "live",
                    "actual_returns": {"30d": 1.2}, "hits": {"30d": True},
                    "macro_shock": {"detected": False}}) + "\n",
        encoding="utf-8",
    )

    record_execution(decision_id, True, reason="想通了", trade_ids=[1])

    decisions = list_decisions(days=90)

    assert decisions != [], "list_decisions() 不应静默退化成空列表"
    got = next((d for d in decisions if d["decision_id"] == decision_id), None)
    assert got is not None, f"{decision_id} 未出现在 list_decisions() 结果里"
    assert got["symbol"] == sym
    assert got["verdict"] == "TRIM"
    assert got["confidence"] == 0.72
    assert got["alloc_cny"] == -8000.0
    assert got["intervention"] is not None
    assert got["intervention"]["rule"] == "sanity4_concentration"
    assert got["executed"] is True
    assert got["execution"]["reason"] == "想通了"
    assert [t["id"] for t in got["matched_trades"]] == [1]
    assert got["outcome"] is not None
    assert got["outcome"]["actual_returns"] == {"30d": 1.2}


def test_explain_decision(monkeypatch, tmp_path):
    """explain_decision 单条回放：正常路径 + 路径逃逸/缺失的错误契约。
    MCP / CLI 共用本体（同 record_execution 模式），测本体即测两端。"""
    import openinvest.core.memory_store as ms
    from openinvest.core.decision_ledger import explain_decision

    monkeypatch.setattr(ms, "MEMORY_ROOT", tmp_path)
    committee_dir = tmp_path / ".committee" / "2026-07-03"
    committee_dir.mkdir(parents=True)
    (committee_dir / "GC_F.md").write_text(MD, encoding="utf-8")
    (committee_dir / "GC_F_path.json").write_text('{"p_up": 0.4}', encoding="utf-8")

    got = explain_decision("2026-07-03/GC=F")
    assert got["verdict"] == "HOLD"
    assert got["confidence"] == 0.65
    assert got["alloc_cny"] == -5000.0
    assert got["path_snapshot"] == {"p_up": 0.4}
    assert isinstance(got["confidence_lookup"], str) and got["confidence_lookup"]
    assert "伦敦金" in got["transcript_markdown"]

    assert "error" in explain_decision("no-slash")
    assert "error" in explain_decision("../../etc/GC=F")      # date 段防逃逸
    assert "error" in explain_decision("2026-07-03\n/GC=F")  # fullmatch，不吃尾随换行
    assert "error" in explain_decision("2026-07-03/UNKNOWN")


def test_history_as_trades_shapes_and_filters():
    """portfolio_history.jsonl → trades.db 同形 dict：buy/bought→BUY、sell/sold→SELL；
    deposit/withdraw 不是成交；补录已有持仓（':existing_position'）不是执行决议。"""
    from openinvest.core.decision_calc import history_as_trades

    got = history_as_trades([
        {"ts": "2026-07-03T09:00:00+08:00", "action": "buy", "symbol": "GC=F",
         "units": 2, "price": 500.0, "source": "mcp"},
        {"ts": "2026-07-03T10:00:00+08:00", "ts_origin": "2026-07-03T10:00:01+08:00",
         "action": "sold", "symbol": "BHP.AX", "units": 10, "source": "commsec_email"},
        {"ts": "2026-07-03T11:00:00+08:00", "action": "deposit", "symbol": "CNY", "units": 100},
        {"ts": "2026-07-03T12:00:00+08:00", "action": "buy", "symbol": "AAPL", "units": 1,
         "source": "mcp:existing_position", "funding_source": "external_funding"},
        {"ts": "2026-07-03T13:00:00+08:00", "action": "buy", "symbol": "NDQ.AX", "units": 1,
         "source": "dca_daily", "funding_source": "external_funding"},
        {"ts": "2026-07-03T14:00:00+08:00", "action": "bought", "symbol": "NDQ.AX", "units": 3},
    ])
    # dca_daily 自动定投被滤掉；CommSec 回灌（无 source）是真券商成交，保留
    assert [(t["symbol"], t["direction"], t["status"]) for t in got] == [
        ("GC=F", "BUY", "executed"), ("BHP.AX", "SELL", "executed"), ("NDQ.AX", "BUY", "executed")]
    assert got[2]["id"] == "history:5"
    assert got[0]["id"] == "history:0" and got[0]["verdict_id"] is None
    assert got[1]["ts"] == "2026-07-03T10:00:01+08:00"  # ts_origin（本地时区）优先


def test_list_decisions_does_not_infer_feedback_or_execution_from_portfolio_history(monkeypatch, tmp_path):
    """A same-day agent purchase carries no decision link."""
    import openinvest.core.memory_store as ms
    import openinvest.db.trades_db as trades_db_mod
    from openinvest.core.portfolio_manager import PortfolioManager

    monkeypatch.setattr(ms, "MEMORY_ROOT", tmp_path)
    monkeypatch.setattr(trades_db_mod, "TradesDB", _FakeTradesDB)
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [], raising=False)  # trades.db 空：只有 history

    date = datetime.now().strftime("%Y-%m-%d")
    sym = "GC=F"
    committee_dir = tmp_path / ".committee" / date
    committee_dir.mkdir(parents=True)
    (committee_dir / "GC_F.md").write_text(
        f"# Committee: 伦敦金\n\n**Date**: {date}\n**Symbol**: {sym}\n"
        f"**Verdict**: ACCUMULATE (confidence 0.70)\n**Suggested allocation CNY**: 1,000\n",
        encoding="utf-8",
    )

    store = ms.MemoryStore()  # root = tmp_path（上面已 patch）
    store.write("user", "user", {"display_name": "t"}, "# user")
    store.write("strategy", "strategy", {"target_assets": []}, "# strategy")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 10000.0}, "holdings": []},
                "# portfolio")
    PortfolioManager(store).buy(sym, 2, 500.0, currency="CNY", kind="metal", unit_label="克", source="mcp")

    got = next(d for d in list_decisions(days=30) if d["decision_id"] == f"{date}/{sym}")
    assert got["executed"] is None
    assert got["execution_evidence"] == "unknown"
    assert got["feedback_status"] == "no_response"
    assert got["matched_trades"] == []

    # 反向：补录已有持仓不算执行——同一天另一个 ACCUMULATE 标的只有 existing_position 记录 → 不匹配
    (committee_dir / "AAPL.md").write_text(
        f"# Committee: AAPL\n\n**Date**: {date}\n**Symbol**: AAPL\n"
        f"**Verdict**: ACCUMULATE (confidence 0.70)\n**Suggested allocation CNY**: 1,000\n",
        encoding="utf-8",
    )
    PortfolioManager(store).buy("AAPL", 1, 150.0, currency="USD", source="mcp:existing_position",
                                source_type="external_funding")
    aapl = next(d for d in list_decisions(days=30) if d["decision_id"] == f"{date}/AAPL")
    assert aapl["executed"] is None and aapl["matched_trades"] == []

    # 反向 2：自动定投（jobs/dca_daily.py 写 source="dca_daily"）不算执行决议——生产 90 天 66 笔
    # 买入 64 笔是它，算进去采纳率直接虚高
    (committee_dir / "NDQ_AX.md").write_text(
        f"# Committee: NDQ\n\n**Date**: {date}\n**Symbol**: NDQ.AX\n"
        f"**Verdict**: ACCUMULATE (confidence 0.70)\n**Suggested allocation CNY**: 1,000\n",
        encoding="utf-8",
    )
    PortfolioManager(store).buy("NDQ.AX", 1, 60.0, currency="AUD", kind="etf", source="dca_daily",
                                source_type="external_funding")
    ndq = next(d for d in list_decisions(days=30) if d["decision_id"] == f"{date}/NDQ.AX")
    assert ndq["executed"] is None and ndq["matched_trades"] == []


def _seal(root, day, stamp):
    from uuid import uuid4
    from openinvest.core.decision_evidence import _write_once, record_decision

    context = uuid4().hex
    raw = {"cio_memo": stamp}
    final = {"verdict": "BUY", "confidence": 0.65}
    ref = record_decision(root, "GC=F", raw, final, {}, context_id=context)
    text = (MD.replace("2026-07-03", day).replace("HOLD", "BUY")
            + f"\n**Run at**: {day}T{stamp}\n\n## Input Health\n\n```json\n"
            + json.dumps(ref) + "\n```\n")
    path = root / ".evidence/transcripts" / f"{ref['decision_id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _write_once(path.with_suffix(".json"), {"text": text})
    return ref, text


def test_same_day_seals_keep_feedback_outcomes_and_execution_on_the_right_run(monkeypatch, tmp_path):
    from openinvest.core import memory_store as ms
    from openinvest.core.decision_ledger import decisions_view, explain_decision, record_feedback
    from openinvest.db import trades_db

    monkeypatch.setattr(ms, "MEMORY_ROOT", tmp_path)
    monkeypatch.setattr(trades_db, "TradesDB", _FakeTradesDB)
    day = (datetime.now() - timedelta(days=14)).date().isoformat()
    first, text1 = _seal(tmp_path, day, "10:00:00")
    first_id = first["decision_id"]
    legacy = f"{day}/GC=F"
    # Before a second run the old key resolves to the immutable ID, which survives a rerun.
    feedback = record_feedback(legacy, "accepted", context_id=first["context_id"], display_confirmed=True)
    assert feedback["decision_id"] == first_id

    second, text2 = _seal(tmp_path, day, "14:00:00")
    second_id = second["decision_id"]
    # Only the latest mutable transcript survives; both sealed versions still count.
    folder = tmp_path / ".committee" / day
    folder.mkdir(parents=True)
    (folder / "GC_F.md").write_text(text2)
    (folder / "GC_F_path.json").write_text('{"p_up": 0.4}')
    trade = {"ts": day, "direction": "BUY", "symbol": "GC=F", "status": "executed", "units": 1}
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [
        {**trade, "id": 11, "verdict_id": legacy},
        {**trade, "id": 12, "verdict_id": second_id},
        {**trade, "id": 13},
    ], raising=False)

    record_feedback(first_id, "partially_accepted", reason="cost")
    with pytest.raises(ValueError, match="ambiguous"):
        record_execution(legacy, True)
    with pytest.raises(ValueError, match="context_id"):
        record_feedback(second_id, "declined", context_id=first["context_id"])
    journal = tmp_path / ".dreams" / "executions.jsonl"
    with journal.open("a") as stream:
        stream.write(json.dumps({"decision_id": legacy, "executed": False}) + "\n")
    reviews = [{"date": day, "asset": "GC=F", "source": "live", "actual_returns": {"30d": n},
                "input_health": r} for r, n in [(first, 2.4), (second, 1.1), ({}, 999)]]
    (journal.parent / "verdict_review.jsonl").write_text("".join(json.dumps(r) + "\n" for r in reviews))

    later, earlier = list_decisions()
    assert earlier["decision_id"] == first_id and earlier["context_id"] == first["context_id"]
    assert earlier["executed"] is None and earlier["matched_trades"] == []
    assert earlier["execution_evidence"] == "unknown" and earlier["display_confirmed"] is True
    assert earlier["feedback_status"] == "partially_accepted" and earlier["feedback"]["reason"] == "cost"
    assert earlier["outcome"]["actual_returns"] == {"30d": 2.4}
    assert later["decision_id"] == second_id and later["context_id"] == second["context_id"]
    assert later["feedback_status"] == "no_response" and later["display_confirmed"] is None
    assert later["executed"] is True and later["execution_evidence"] == "self_reported"
    assert [t["id"] for t in later["matched_trades"]] == [12]
    assert later["outcome"]["actual_returns"] == {"30d": 1.1}
    assert "ambiguous" in explain_decision(legacy)["error"]
    replay = explain_decision(first_id)
    assert replay["transcript_markdown"] == text1 and replay["path_snapshot"] is None
    assert replay["raw_proposal"] == {"cio_memo": "10:00:00"}
    assert replay["validated_proposal"]["verdict"] == "BUY"
    assert decisions_view()["summary"]["adoption_denominator"] == 1


def test_absent_execution_stays_unknown_after_expiry_and_read_errors_propagate(monkeypatch, tmp_path):
    from openinvest.db import trades_db

    day = (datetime.now() - timedelta(days=20)).date().isoformat()
    _legacy(monkeypatch, tmp_path, day)
    path = tmp_path / ".committee" / day / "GC_F.md"
    path.write_text(path.read_text().replace("HOLD", "TRIM"))
    monkeypatch.setattr(trades_db, "TradesDB", _FakeTradesDB)
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [], raising=False)
    decision, = list_decisions()
    assert decision["executed"] is None and decision["execution_evidence"] == "unknown"
    assert decision["feedback_status"] == "no_response"
    record_execution(decision["decision_id"], False)
    decision, = list_decisions()
    assert decision["executed"] is False and decision["execution_evidence"] == "self_reported"
    assert decision["feedback_status"] == "no_response"

    def broken_read(self, limit):
        raise OSError("trades unavailable")

    monkeypatch.setattr(_FakeTradesDB, "list_trades", broken_read)
    with pytest.raises(OSError, match="trades unavailable"):
        list_decisions()


def test_mismatched_seal_fails_loudly(monkeypatch, tmp_path):
    from openinvest.core.decision_ledger import resolve_decision

    day = datetime.now().date().isoformat()
    ref, _ = _seal(tmp_path, day, "10:00:00")
    path = tmp_path / ".evidence/decisions" / f"{ref['decision_id']}.json"
    record = json.loads(path.read_text())
    record["payload"]["context_id"] = "0" * 32
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="integrity"):
        resolve_decision(tmp_path, ref["decision_id"])


def test_legacy_symbol_without_header_resolves_consistently_and_rejects_stem_collisions(monkeypatch, tmp_path):
    from openinvest.core.decision_ledger import record_feedback
    from openinvest.db import trades_db

    day = datetime.now().date().isoformat()
    _legacy(monkeypatch, tmp_path, day)
    md = tmp_path / ".committee" / day / "GC_F.md"
    md.write_text(md.read_text().replace("**Symbol**: GC=F\n", ""))
    monkeypatch.setattr(trades_db, "TradesDB", _FakeTradesDB)
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [{"id": 1, "symbol": "GC=F"}], raising=False)
    decision, = list_decisions()
    assert decision["decision_id"] == f"{day}/GC=F"
    record_feedback(decision["decision_id"], "deferred")
    assert list_decisions()[0]["feedback_status"] == "deferred"

    _FakeTradesDB._TRADES.append({"id": 2, "symbol": "GC.F"})
    decision, = list_decisions()
    assert decision["decision_id"] is None and decision["feedback_status"] == "no_response"
    with pytest.raises(ValueError):
        record_feedback(f"{day}/GC_F", "accepted")


def test_shared_old_trade_id_cannot_evidence_two_decisions(monkeypatch, tmp_path):
    from openinvest.db import trades_db

    days = [(datetime.now() - timedelta(days=n)).date().isoformat() for n in (1, 2)]
    for day in days:
        _legacy(monkeypatch, tmp_path, day)
        md = tmp_path / ".committee" / day / "GC_F.md"
        md.write_text(md.read_text().replace("HOLD", "BUY"))
    journal = tmp_path / ".dreams/executions.jsonl"
    journal.parent.mkdir()
    journal.write_text("".join(json.dumps({"decision_id": f"{d}/GC=F",
                                           "executed": True, "trade_ids": [42]}) + "\n" for d in days))
    monkeypatch.setattr(trades_db, "TradesDB", _FakeTradesDB)
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [{"id": 42, "symbol": "GC=F", "direction": "BUY",
                                                    "status": "executed"}], raising=False)
    for row in list_decisions():
        assert row["execution_evidence"] == "ambiguous" and row["executed"] is None
        assert row["matched_trades"] == [] and row["feedback_status"] == "no_response"


def test_current_copy_wins_when_run_timestamps_tie(monkeypatch, tmp_path):
    from openinvest.core.decision_ledger import decision_transcripts

    day = datetime.now().date().isoformat()
    first, text = _seal(tmp_path, day, "10:00:00")
    _seal(tmp_path, day, "10:00:00")
    folder = tmp_path / ".committee" / day
    folder.mkdir(parents=True)
    (folder / "GC_F.md").write_text(text)
    assert decision_transcripts(tmp_path)[0]["decision_id"] == first["decision_id"]


def test_report_on_legacy_transcript_survives_archiving_without_following_replacement(monkeypatch, tmp_path):
    from openinvest.core.decision_ledger import record_feedback
    from openinvest.db import trades_db

    day = datetime.now().date().isoformat()
    _legacy(monkeypatch, tmp_path, day)
    monkeypatch.setattr(trades_db, "TradesDB", _FakeTradesDB)
    monkeypatch.setattr(_FakeTradesDB, "_TRADES", [], raising=False)
    did = f"{day}/GC=F"
    receipt = record_feedback(did, "declined", reason="cost")
    original = tmp_path / ".committee" / day / "GC_F.md"
    old = original.read_text()
    ref, new = _seal(tmp_path, day, "10:00:00")
    original.write_text(new)
    current, = list_decisions()
    assert current["decision_id"] == ref["decision_id"] and current["feedback_status"] == "no_response"
    archived = original.parent / "runs/GC_F_090000.md"
    archived.parent.mkdir()
    archived.write_text(old)
    current, prior = list_decisions()
    assert current["decision_id"] == ref["decision_id"] and current["feedback_status"] == "no_response"
    assert prior["feedback_status"] == "declined" and prior["feedback"] == receipt


def test_explanation_binds_retired_plan_and_recorded_quality_to_exact_archived_run(tmp_path, monkeypatch):
    from openinvest.core import memory_store
    from openinvest.core.decision_ledger import explain_decision
    from openinvest.core.evidence_eligibility import digest

    ident = "b" * 32
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", tmp_path)
    parent = {"decision_id": ident, "symbol": "GC=F", "context_id": "c" * 32,
              "recorded_at": "2026-07-03T09:00:00+00:00", "origin": "prospective",
              "validated_proposal": {"verdict": "HOLD", "decision_status": "REVIEW_REQUIRED"}}
    health = {"decision_id": ident, "target_symbol": "GC=F", "context_id": parent["context_id"],
              "evidence_sha256": digest(parent)}
    run = MD + '\n## Input Health\n```json\n' + json.dumps(health) + '\n```\n'
    md = tmp_path / ".committee/2026-07-03/GC_F.md"
    md.parent.mkdir(parents=True)
    def seal(folder, payload):
        path = tmp_path / ".evidence" / folder / f"{ident}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": 1, "sha256": digest(payload), "payload": payload}))

    def save_text(text):
        md.write_text(text)
        seal("transcripts", {"text": text})
        (tmp_path / ".evidence/transcripts" / f"{ident}.md").write_text(text)

    save_text(run)
    seal("decisions", parent)
    state = tmp_path / ".state/review_plan_risk_GC_F.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"symbol": "GC=F", "purpose": "risk", "evidence_id": ident,
                                 "state": "retired_audit_only"}))
    value = explain_decision("2026-07-03/GC=F")
    assert value["scope"] == "historical_replay" and value["current_advice_evaluated"] is False
    assert value["live_monitoring_checked"] is False
    evidence = value["historical_evidence"]
    assert evidence["recorded_status"] == "REVIEW_REQUIRED"
    assert evidence["review_plans"] == {"review": "no_matching_record", "risk": "recorded_retired_audit_only"}
    state_text = state.read_text()
    state.write_text(state_text.replace("retired_audit_only", "triggered"))
    assert explain_decision("2026-07-03/GC=F")["historical_evidence"]["review_plans"]["risk"] == "recorded_triggered"
    state.write_text(state_text)
    state.write_text(state.read_text().replace("retired_audit_only", "active"))
    assert explain_decision("2026-07-03/GC=F")["historical_evidence"]["review_plans"]["risk"] == "unverified"
    state.write_text(state.read_text().replace(ident, "a" * 32))
    assert explain_decision("2026-07-03/GC=F")["historical_evidence"]["review_plans"]["risk"] == "no_matching_record"
    md.write_text(run + "\nEdited or mismatched transcript.")
    replay = explain_decision(ident)
    assert replay["transcript_markdown"] == run
    assert replay["historical_evidence"]["binding"] == "sealed_historical_record"

    # Self-consistent replacement of the decision file is not the decision sealed by this transcript.
    save_text(run)
    seal("decisions", {**parent, "validated_proposal": {"verdict": "HOLD", "decision_status": "READY"}})
    assert explain_decision(ident)["status"] == "error"
    seal("decisions", parent)
    for text in (run.replace("evidence_sha256", "legacy_without_anchor"),
                 run.replace("2026-07-03", "2026-07-04"), run.replace("**Symbol**: GC=F", "**Symbol**: XYZ"),
                 run.replace(parent["context_id"], "d" * 32)):
        save_text(text)
        assert explain_decision("2026-07-03/GC=F")["status"] == "error"
