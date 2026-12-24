"""intervention 账本幂等(ADR-016):同 (date,asset,rule) 当天重跑只入账一次。
跑:uv run pytest tests/test_intervention_idempotency.py -q"""
import json

from openinvest.core.runner.intervention import _log_intervention


def _rows(p):
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def test_same_intervention_twice_logs_once(tmp_path):
    p = tmp_path / "interventions.jsonl"
    rec = {"date": "2026-06-29", "asset": "GC=F", "rule": "defense_downgrade", "delta_exposure_cny": 500.0}
    _log_intervention(rec, path=p)
    _log_intervention(rec, path=p)  # 同日手动重跑
    assert len(_rows(p)) == 1, "同 (date,asset,rule) 重跑应幂等只 1 行"


def test_different_rule_same_day_both_logged(tmp_path):
    p = tmp_path / "interventions.jsonl"
    _log_intervention({"date": "2026-06-29", "asset": "GC=F", "rule": "defense_downgrade"}, path=p)
    _log_intervention({"date": "2026-06-29", "asset": "GC=F", "rule": "sanity5_overbought"}, path=p)
    assert len(_rows(p)) == 2, "不同 rule 是不同干预，都该记"


def test_same_rule_different_day_both_logged(tmp_path):
    p = tmp_path / "interventions.jsonl"
    _log_intervention({"date": "2026-06-29", "asset": "GC=F", "rule": "defense_downgrade"}, path=p)
    _log_intervention({"date": "2026-06-30", "asset": "GC=F", "rule": "defense_downgrade"}, path=p)
    assert len(_rows(p)) == 2, "跨天同规则是两次独立干预，都该记"


def test_same_rule_for_two_decisions_with_concurrent_retries(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    from openinvest.core.runner.intervention import _intervention_record

    path = tmp_path / "interventions.jsonl"
    records = []
    for amount in (3000, 5000):
        verdict = {"verdict": "HOLD", "_original_verdict": "BUY", "_original_alloc": amount,
                   "alloc_cny": 0, "decision_id": uuid4().hex, "context_id": uuid4().hex,
                   "decision_date": "2026-06-29"}
        row = _intervention_record("AAPL", "", 100, verdict, False)
        assert (row["decision_id"], row["context_id"]) == (verdict["decision_id"], verdict["context_id"])
        assert row["date"] == verdict["decision_date"]
        records.append(row)
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda row: _log_intervention(row, path), records * 4))
    assert sorted(_rows(path), key=lambda row: row["original_alloc"]) == records


if __name__ == "__main__":
    import tempfile, pathlib
    for t in (test_same_intervention_twice_logs_once, test_different_rule_same_day_both_logged, test_same_rule_different_day_both_logged):
        with tempfile.TemporaryDirectory() as d:
            t(pathlib.Path(d))
    print("intervention idempotency self-checks passed")
