import csv
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from openinvest.calc.cashflow import Posting
from openinvest.calc.regret_utility import HorizonPair, HorizonSession
from openinvest.calc.user_alpha import HorizonInputs
from scripts.research import regret_scoring as replay
from scripts.research.regret_window import ResearchWindow


def window(bids=(100, 100, 100, 100, 99, 110, 90)):
    def mark(i, price):
        return Posting("asset", "session_close", date(2026, 1, 1) + timedelta(days=i), Decimal(price), Decimal(price))
    return ResearchWindow(mark(0, 100), tuple(mark(i, p) for i, p in enumerate(bids, 1)),
                          Decimal(1), Decimal(1), "modeled_cost", modeled_side_rate=Decimal(".001"))


def trace(arm, verdict="HOLD"):
    return {"cohort": "paired", "arm": arm, "case_id": "case", "product": "asset",
            "proposal": {"verdict": verdict, "alternatives": [{"kind": "ADD", "applicability": "applicable",
                         "support": "当前量能支持加仓"}]},
            "action": verdict, "model_output_valid": True, "source": "source.json", "disposition": "READY"}


def test_configurable_horizon_flips_regret_and_preserves_short_term_loss():
    up, down, immature = replay.rescore([(trace("before"), window())], [HorizonPair(5, x) for x in (6, 7, 20)])
    assert up["candidate"] == "applicable" and up["short_to_long_reversal"]
    assert up["ADD_excess_long"] == Decimal("9.79")
    assert down["best_utility_actions"] == "TRIM" and down["candidate"] == ""
    assert down["HOLD_loss_short"] == up["HOLD_loss_short"]
    assert up["bid_return_long_pct"] == 10 and down["bid_return_long_pct"] == -10
    assert immature["missing"] == "missing_D20" and "ADD_utility" not in immature


def test_keep_incomplete_path_entry_and_unknown_cio_separate():
    complete = window()
    gap = replace(complete, future=(None,) + complete.future[1:])
    unknown = trace("before") | {"action": None, "proposal": {}}
    rows = replay.rescore([(trace("after"), gap), (unknown, replace(complete, origin=None, unavailable="expired"))],
                          [HorizonPair(5, 6)])
    assert [r["missing"] for r in rows] == ["missing_D1_to_D5", "expired"]
    assert rows[1]["action"] is None and not any(r["candidate"] for r in rows)


def test_tied_net_actions_and_zero_weights_never_create_candidates():
    flat = replace(window([100] * 6), modeled_side_rate=Decimal(0))
    row, = replay.rescore([(trace("before"), flat)], [HorizonPair(5, 6)], Decimal(0), Decimal(0))
    assert row["best_utility_actions"] == "ADD|HOLD|TRIM" and not row["candidate"]


@pytest.mark.parametrize("horizons", [[], [None, None], [HorizonPair(5, 20)] * 2])
def test_invalid_horizon_rejected(horizons):
    with pytest.raises(ValueError, match="horizon"):
        replay.rescore([], horizons)


def test_reject_duplicate_trajectories_and_invalid_weights():
    t = trace("before"), window()
    with pytest.raises(ValueError, match="duplicate"):
        replay.rescore([t, t], [HorizonPair(5, 20)])
    with pytest.raises(ValueError, match="weights"):
        replay.rescore([], [HorizonPair(5, 20)], lambda_loss=Decimal("NaN"))


def test_cli_emits_identical_reports_and_all_pair_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "paired_windows", lambda *_: [(trace("before"), window()), (trace("after", "TRIM"), window())])
    monkeypatch.setattr(replay, "bank_windows", lambda *_: [])
    monkeypatch.setattr(replay, "shanghai_windows", lambda *_: [])
    output = tmp_path / "reports"
    args = ["--root", str(tmp_path), "--out", str(output), "--horizons", "6", "7", "20"]
    replay.main(args)
    result = (output / "REPORT.md").read_text()
    data = (output / "scores.csv").read_bytes()
    replay.main(args)
    assert (output / "scores.csv").read_bytes() == data and (output / "REPORT.md").read_text() == result
    assert "D5/D6" in result
    rows = list(csv.DictReader(data.decode().splitlines()))
    assert len(rows) == 6 and rows[0]["candidate"] == "applicable"
    assert (rows[2]["missing"], rows[2]["HOLD_utility"]) == ("missing_D20", "")
    assert all(r["source"] == "source.json" for r in rows)
    assert all(not r["candidate"] for r in rows if r["action"] == "TRIM")


def test_missing_modeled_rate_and_unrecorded_bank_charge_are_distinct():
    w = replace(window(), modeled_side_rate=None)
    with pytest.raises(ValueError, match="registered side rate"):
        replay.rescore([(trace("before"), w)], [HorizonPair(5, 6)])
    bank = replace(w, cost_basis="quoted_spread_only")
    row, = replay.rescore([(trace("before"), bank)], [HorizonPair(5, 6)])
    assert row["modeled_side_rate"] is None and row["ADD_excess_long"] == 10


def test_caller_precision_does_not_change_fees_scores_or_report():
    from decimal import Inexact, localcontext

    args = [(trace("before"), window())], [HorizonPair(5, 6), HorizonPair(5, 7)], Decimal("1.1"), Decimal("0.75")
    expected = replay.rescore(*args)
    expected_report = replay.report(expected, *args[1:], "..")
    with localcontext(prec=2) as caller:
        caller.clear_flags()
        caller.traps[Inexact] = True
        actual = replay.rescore(*args)
        assert actual == expected and replay.report(actual, *args[1:], "..") == expected_report
        assert not caller.flags[Inexact]


def test_endogenous_rows_keep_derivation_and_match_same_original_hold():
    w = window()
    cutoff = w.origin.at - timedelta(days=1)
    states = ["down"] + (["up"] * 6 + ["down"]) * 4 + ["up"]
    history = tuple(HorizonSession(cutoff - timedelta(days=len(states) - i - 1), Decimal(100 + i % 2), regime)
                    for i, regime in enumerate(states))
    w = replace(w, horizon_inputs=HorizonInputs(cutoff, replace(w.origin, at=cutoff), history))
    fixed = HorizonPair(2, 7)
    endogenous, control = replay.rescore([(trace("before"), w)], (None, fixed))
    assert (endogenous["h_short"], endogenous["h_long"], endogenous["completed_regime_runs"]) == (1, 6, 4)
    assert endogenous["as_of"] == endogenous["quote_at"] == cutoff
    assert endogenous["candidate"] == "applicable" and not control["economic_hold"]
    assert "0→1 | 0→1 | 1／0" in replay.report([endogenous, control], (None, fixed), 1, 1, "..")
    unobserved, control = replay.rescore([(trace("before"), replace(w, horizon_inputs=None))], (None, fixed))
    assert unobserved["missing"] == "decision cutoff quote unavailable" and not control["missing"]
