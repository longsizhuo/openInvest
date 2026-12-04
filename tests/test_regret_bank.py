"""Bank replay archive joins, source identity and native quote clocks."""

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from scripts.research.regret_bank import BASELINE, BATCH, COVERAGE_SEAL, DENOMINATOR, OFFICIAL, PRIMARY, bank_windows
from scripts.research.regret_paired import RUNS


@pytest.fixture
def bank_archive(tmp_path):
    def store(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        path.write_bytes(data)
        return {"sha256": sha256(data).hexdigest()}

    batch = tmp_path / BATCH
    score_dir = batch / "strategy-batch/scoring-only-primary"
    case = "2026-06-01-1648"
    folder = batch / "strategy-batch/real-results/windows" / case
    cio = folder / "decision/06-cio"
    source = store(cio / "reply.json", {"text": json.dumps({"verdict": "TRIM", "memo": "original"})})
    receipt = store(cio / "receipt.json", {"reply": source})
    attempt = store(folder / "first-output.json", {
        "case": case, "phase_receipts": {"cio/cio": receipt}, "first_result": {"decision_status": "REVIEW_REQUIRED"},
    })
    packet_path = f"asof-packets/{case}.json"
    packet = store(batch / packet_path, {"input": {
        "instrument": {"symbol": "BOT-CNY-GOLD"}, "account": {"quantity": 100, "cash": 20000},
        "as_of": "2026-06-01T16:49:01+08:00",
        "intraday": [{"symbol": "BOT-CNY-GOLD", "currency": "CNY", "unit": "g",
                      "observed_at": "2026-06-01T16:48:00+08:00", "received_at": "2026-06-01T16:49:00+08:00",
                      "bid": "104", "ask": "106"}],
    }})
    header = "date,bid,ask,market,currency,unit\n"
    old = "data/bot-cny-afterhours-archived.csv"
    baseline = store(tmp_path / BASELINE / old, header)
    store(tmp_path / BASELINE / "audit.json", {"archived_input_files_sha256": {old: baseline["sha256"]}})
    secondary = store(tmp_path / OFFICIAL / "bot-cny-secondary-gap.csv", header)
    store(tmp_path / OFFICIAL / "provenance.json", {"secondary_gap": secondary})
    daily = store(tmp_path / OFFICIAL / "bot-cny-official-afterhours.csv",
                  header + "2026-05-29,104,105,BOT_CNY_GOLD_PASSBOOK_AFTER,CNY,g\n")
    study = tmp_path / RUNS["before"]
    config = store(study / "frozen-config.json", {"tunable": {"regime": {}}})
    store(study / "study-seal.json", {"files": {"frozen-config.json": config["sha256"]}})
    original = store(batch / "registration.json", {"daily": daily, "control_only_cases": [{
        "primary_first_three_postings": case, "session": "2026-06-01",
        "windows": [{"case": case, "packet_path": packet_path, "packet_file_sha256": packet["sha256"]}],
    }]})
    reg = store(score_dir / "score-registration.json", {
        "original_source_registration": original, "selection": [case], "size_g": 20,
    })
    sessions = ["01", "02", "03", "04", "05", "08", "09"]
    coverage = store(tmp_path / DENOMINATOR / "availability-manifest.json", {
        "days": [{"date": "2026-06-" + day, "daily_close_available": day != "04"} for day in sessions],
    })
    store(tmp_path / COVERAGE_SEAL, {"source_coverage": coverage})
    marks = store(tmp_path / DENOMINATOR / "SCORING-ONLY-D5-pairs.json", {
        "all_calendar_complete_daily_pairs": [
            {"D5_date": "2026-06-" + day, "scheduled_close_for_replay": f"2026-06-{day}T20:00:00+08:00",
             "D5_bid": "101.25", "D5_ask": "104.75"} for day in sessions if day != "04"
        ],
    })
    path = score_dir / PRIMARY
    horizon = "next five quoted sessions"
    primary = store(path, {"score_registration": reg, "independent_terminal_marks": {"evidence": marks}, "rows": [{
        "case": case, "attempt_record": attempt, "raw_as_returned": "TRIM", "raw": "TRIM", "review": "failed",
        "business_disposition": "six_role_deterministic_rejection", "published": None, "cohort": "strict",
        "anchor_bid": "104", "terminal_bid": "101.25", "terminal_date": "2026-06-08",
        "market_forecast": {"direction": "bearish", "horizon": horizon, "formal_target_bound": False,
                            "matched_five_sessions": False},
        "raw_direction_only": {
            "first_quote_available_before_deadline": True, "completed_at": "2026-06-01T16:51:00+08:00",
            "effective_deadline": "2026-06-01T17:13:00+08:00", "first_quote_after_completion": {
                "observed_at": "2026-06-01T16:55:00+08:00", "available_at": "2026-06-01T16:56:00+08:00",
                "bid": "98.75", "ask": "100.25",
            },
        },
    }]})
    store(score_dir / "forecast-D5-verified.json", {"initial_report": primary, "rows": [{
        "case": case, "first_output": attempt, "direction": "bearish", "horizon": horizon,
        "exact_five_quoted_sessions": True, "forecast_horizon_evidence": horizon, "anchor_bid": "104", "hit": True,
    }]})
    return tmp_path, path, cio / "reply.json"


def test_original_review_rejection_and_native_clock_preserved(bank_archive):
    root, _, source = bank_archive
    (trace, window), = bank_windows(root)
    assert trace["action"] == "TRIM" and trace["published"] is None
    assert trace["review_status"] == "failed" and trace["disposition"] == "REVIEW_REQUIRED"
    assert trace["source"] == str(source.relative_to(root))
    assert trace["proposal"] == {"verdict": "TRIM", "memo": "original"}
    assert window.origin.at == datetime.fromisoformat("2026-06-01T16:55:00+08:00")
    assert (window.origin.bid, window.origin.ask) == (Decimal("98.75"), Decimal("100.25"))
    assert window.future[2] is None
    assert window.future[4].at == datetime.fromisoformat("2026-06-08T20:00:00+08:00")
    assert window.origin.clock_basis != window.future[4].clock_basis
    assert (window.opening_quantity, window.tranche_quantity, window.cost_basis) == (100, 20, "quoted_spread_only")
    assert window.horizon_inputs.quote.bid == Decimal("104")
    assert window.horizon_inputs.quote.at < window.horizon_inputs.as_of < window.origin.at
    visible_sessions = [s for s in window.horizon_inputs.history if s.available_at <= window.horizon_inputs.as_of]
    assert [s.midpoint for s in visible_sessions] == [Decimal("104.5")]


def test_rejected_posting_retains_case_and_missing_origin(bank_archive):
    root, path, _ = bank_archive
    data = json.loads(path.read_bytes())
    data["rows"][0]["raw_direction_only"]["first_quote_available_before_deadline"] = False
    path.write_text(json.dumps(data))
    forecast_path = path.with_name("forecast-D5-verified.json")
    forecast = json.loads(forecast_path.read_bytes())
    forecast["initial_report"]["sha256"] = sha256(path.read_bytes()).hexdigest()
    forecast_path.write_text(json.dumps(forecast))
    (trace, window), = bank_windows(root)
    assert trace["proposal"]["verdict"] == "TRIM"
    assert window.origin is None and window.unavailable


@pytest.mark.parametrize("exact", [True, False])
def test_market_forecast_uses_cutoff_bid_and_verified_horizon(bank_archive, exact):
    root, path, _ = bank_archive
    forecast_path = path.with_name("forecast-D5-verified.json")
    forecast = json.loads(forecast_path.read_bytes())
    forecast["rows"][0].update(exact_five_quoted_sessions=exact, hit=True if exact else None)
    forecast_path.write_text(json.dumps(forecast))
    (trace, window), = bank_windows(root)
    assert trace["archived_d5_cutoff_bid"] == "104" and window.origin.bid == Decimal("98.75")
    assert trace["archived_d5_direction"] == ("bearish" if exact else None)
    assert trace["archived_d5_hit"] is (True if exact else None)
    assert not trace["archived_d5_formal_target_bound"] and not trace["archived_d5_initial_protocol_matched"]


def test_changed_cio_reply_fails_closed(bank_archive):
    root, _, source = bank_archive
    source.write_text('{"text":"changed"}')
    with pytest.raises(ValueError, match="archive checksum mismatch"):
        list(bank_windows(root))


def test_unrepresented_official_settlement_fails_closed(bank_archive):
    root, _, _ = bank_archive
    path = root / DENOMINATOR / "availability-manifest.json"
    coverage = json.loads(path.read_bytes())
    coverage["days"][3]["daily_close_available"] = True
    path.write_text(json.dumps(coverage))
    (root / COVERAGE_SEAL).write_text(json.dumps({"source_coverage": {"sha256": sha256(path.read_bytes()).hexdigest()}}))
    with pytest.raises(ValueError, match="official daily coverage"):
        list(bank_windows(root))
