from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

import pytest

from scripts.research.regret_paired import AUDIT, RUNS, paired_windows


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, ensure_ascii=False).encode()
    path.write_bytes(data)
    return sha256(data).hexdigest()


@pytest.fixture
def archive(tmp_path):
    root = tmp_path / "research"
    cid, symbol = "GC_F_2026-11-02", "GC=F"
    study = root / RUNS["before"]
    days = [(2, 100, 10), (3, 101, 10), (4, 102, 0), (5, 105, 10), (6, 106, 10)]
    prices = {symbol: [dict(date=f"2026-11-{day:02}", close=close, volume=volume, source="yfinance")
                       for day, close, volume in days], "NDQ.AX": []}
    cases = [{"id": cid, "symbol": symbol, "session_date": "2026-11-02"}]
    seal = {name: save(study / name, data) for name, data in [
        ("cases.json", cases), ("frozen-price-history-full.json", prices),
        ("frozen-config.json", {"tunable": {"regime": {}}}),
    ]}
    save(study / "study-seal.json", {"files": seal})
    costs = tmp_path / "costs.json"
    cost_hash = save(costs, {"results": [{"asset": symbol, "cost_per_side": 0.0038}]})
    save(root / "cross-asset-baseline-dec02/baseline_provenance.json",
         {"source_hashes": {"/old/experiments/signal-eval/out/signals_per_asset.json": cost_hash}})
    pair = dict(case_id=cid, symbol=symbol, date="2026-11-02", cohort="archived", same_bundle_bytes=True)
    rows = []
    for arm, folder in RUNS.items():
        attempt = Path(folder, "runs", cid, "attempt-original")
        recorded = Path("/original/archive/root") / attempt
        bundle = save(root / folder / "input-bundles" / f"{cid}.json", {
            "case": cases[0] | {"information_cutoff": "2026-11-03T00:00:00+00:00"},
        })
        action = "HOLD" if arm == "before" else "TRIM"
        alternatives = {"BUY": {"support": "rally"}} if arm == "before" else [{"kind": "ADD", "support": "rally"}]
        if arm == "before":
            text = f"VERDICT: {action}\nHOLD_REASON: wait_for_edge\nALTERNATIVES_JSON: {json.dumps(alternatives)}"
            report = {"cio_memo": text}
        else:
            text = json.dumps({"verdict": action, "alternatives": alternatives, "memo": "trim profit"})
            report = {"cio_memo": "trim profit", "cio_raw_response": text}
        response = {"actual_model_call": True, "text": text}
        receipt = attempt / "calls/original/response.json"
        lineage = {"path": str(recorded / "calls/original/response.json"),
                   "sha256": save(root / receipt, response), "text_sha256": sha256(text.encode()).hexdigest()}
        verdict = {"decision_status": "REVIEW_REQUIRED", "_raw_proposal": {"verdict": action, "alternatives": alternatives}}
        result = dict(case_id=cid, model_output_valid=True, result=dict(verdict=verdict, report=report))
        rows.append(dict(case_id=cid, arm=arm, terminal="complete", attempt=str(recorded), input_sha256=bundle,
                         result_sha256=save(root / attempt / "result.json", result), matches={"cio": True},
                         responses=[lineage]))
        pair["input_sha256"] = bundle
        pair[arm] = dict(attempt=str(recorded), raw_direction=action, decision_status="REVIEW_REQUIRED",
                         reasoning_status="failed", final_direction="HOLD")
    manifest = {name: save(root / AUDIT / name, data) for name, data in [
        ("case-comparison.json", [pair]), ("response-lineage.json", rows)
    ]}
    save(root / AUDIT / "artifact-manifest.json", manifest)
    return root, costs


def test_original_arms_share_clock_cost_and_missing_calendar_positions(archive):
    root, costs = archive
    (before, window), (after, second) = paired_windows(root, costs)
    assert window == second and window.origin.at == date(2026, 11, 3)
    assert window.horizon_inputs.as_of == date(2026, 11, 2)
    assert window.horizon_inputs.quote.at == window.horizon_inputs.as_of
    assert window.future[0] is None and window.future[1].at == date(2026, 11, 5)
    assert len(window.future) == 2  # Nov 6 was captured before the session close.
    assert window.modeled_side_rate == Decimal("0.0038")
    assert window.cost_basis == "modeled_cost" and window.opening_quantity == window.tranche_quantity == 1
    assert before["action"] == "HOLD" and before["proposal"]["alternatives"] == {"BUY": {"support": "rally"}}
    assert after["action"] == "TRIM" and after["proposal"]["memo"] == "trim profit"
    assert after["final_direction"] == "HOLD" and after["review_status"] == "failed"
    assert after["source"].endswith("calls/original/response.json")
    assert Path(root, before["source"]).is_file()


@pytest.mark.parametrize("file", [
    f"{AUDIT}/case-comparison.json", f"{AUDIT}/response-lineage.json",
    f"{RUNS['before']}/frozen-price-history-full.json",
    f"{RUNS['before']}/frozen-config.json",
    f"{RUNS['after']}/input-bundles/GC_F_2026-11-02.json",
    f"{RUNS['after']}/runs/GC_F_2026-11-02/attempt-original/result.json",
    f"{RUNS['before']}/runs/GC_F_2026-11-02/attempt-original/calls/original/response.json",
])
def test_tampered_source_rejected_before_scoring(archive, file):
    root, costs = archive
    (root / file).write_bytes(b"{}")
    with pytest.raises(ValueError, match="archive checksum mismatch"):
        list(paired_windows(root, costs))


def test_unsealed_fee_schedule_rejected(archive):
    root, costs = archive
    costs.write_text("{}")
    with pytest.raises(ValueError, match="archive checksum mismatch"):
        list(paired_windows(root, costs))
