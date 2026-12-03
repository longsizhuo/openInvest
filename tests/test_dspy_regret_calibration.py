from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from openinvest.calc.cashflow import Posting
from scripts.research.regret_chronology import asof_evidence
from scripts.research.regret_scoring import score_window
from scripts.research.regret_window import CalibrationCase, ResearchWindow, classify_evidence
from scripts.research.rl_optimize_regret import (
    compile_rules, dspy_dataset, evidence_at_cutoff, regret_metric, split_archive, summarize,
)


D = Decimal


def bundle(day):
    return {
        "case": {"id": str(day), "session_date": str(day), "information_cutoff": str(day)},
        "brief": {"atr_defense_on": False}, "configuration": {"regime": {"low_quantile_threshold": .2}},
        "provenance": {"input_as_of": str(day),
                       "metrics": {"current_price": 100, "ma20": 102, "ma120": 99, "price_quantile_2y": .5},
                       "path_profile": {"windows": {"60d": {"median_pct": 2, "low_confidence": False}}}},
    }


def trace(day, recovery):
    data = {"arm": "before", "case_id": str(day), "sealed_input": bundle(day),
            "action": "HOLD", "archive_cohort": "reconstructed"}
    def mark(i, price):
        return Posting("SYM", "session_close", day + timedelta(days=i), D(price), D(price))
    paths = [mark(i + 1, 99 if recovery else 103) if i <= 5 else mark(i + 1, 112 if recovery else 85)
             for i in range(1, 61)]
    return data, ResearchWindow(mark(1, 100), tuple(paths), D(1), D(1), "modeled_cost", modeled_side_rate=D(".001"))


def test_cutoff_inputs_distinct_from_scoring_and_boundary_purged_per_horizon():
    boundary = date(2026, 8, 6)
    before = trace(boundary - timedelta(days=61), True)  # D60 closes ON the boundary
    after = trace(boundary, False)
    fit, holdout, counts = split_archive([before, after, (before[0] | {"arm": "after"}, before[1])])
    assert [c.horizon for c in fit] == [20]
    assert [c.horizon for c in holdout] == [20, 60] and counts["purged_D60"] == 1
    assert fit[0].evidence == holdout[0].evidence
    assert fit[0].scores["ADD"].excess_xd > 0 > holdout[0].scores["ADD"].excess_xd
    b = bundle(boundary)
    b["provenance"]["input_as_of"] = str(boundary + timedelta(days=1))
    with pytest.raises(ValueError, match="cutoff"):
        evidence_at_cutoff(b, D(".001"))


def test_asof_distribution_excludes_analog_whose_label_has_not_matured():
    idx = pd.date_range("2024-01-01", periods=121)
    day = idx[-1]
    f = pd.DataFrame({"regime": "range_bound", "close": 100, "ma20": 101, "ma120": 95,
                      "quantile": .5, "fwd_20d": .02, "fwd_60d": .04}, index=idx)
    evidence = asof_evidence(f, day, D(".001"), .2)
    assert evidence.state == "supported_pullback"
    for x in (20, 60):
        f.loc[f.index > day - pd.Timedelta(days=x), f"fwd_{x}d"] = -999
    assert asof_evidence(f, day, D(".001"), .2) == evidence
    f.loc[:day - pd.Timedelta(days=60), "fwd_60d"] = -.20
    assert asof_evidence(f, day, D(".001"), .2).state == "unconfirmed"


def test_weak_evidence_and_defense_cannot_be_classified_as_supported_pullback():
    params = {"edges": {"60d": D(4)}, "spot": 99, "ma20": 100, "ma120": 95,
              "quantile": D(".3"), "low": D(".2"), "defense": False}
    assert classify_evidence(**params).state == "supported_pullback"
    assert classify_evidence(**params, reliable=False).state == "unconfirmed"
    assert classify_evidence(**(params | {"defense": True})).state == "downside"
    assert classify_evidence(**(params | {"edges": {"20d": D(-1), "60d": D(3)}})).state == "unconfirmed"


def test_metric_and_false_rally_counts_use_real_per_action_regret():
    info = evidence_at_cutoff(bundle(date(2026, 1, 1)), D(".001"))
    cases = []
    for x in (20, 60):
        for recovery in (True, False):
            _, window = trace(date(2026, 3, 1), recovery)
            scores, _ = score_window(window, x, D(1), D(1))
            case = CalibrationCase(str(recovery), info, x, "HOLD", scores)
            assert regret_metric(case, SimpleNamespace(verdict="HOLD")) == float(scores["HOLD"].utility)
            for verdict, action in (("BUY", "ADD"), ("ACCUMULATE", "ADD"), ("SELL", "TRIM")):
                assert regret_metric(case, SimpleNamespace(verdict=verdict)) == float(scores[action].utility)
            cases.append(case)
    result = summarize(cases, {"supported_pullback": "ADD"})
    for h in result.values():
        assert h["false_rallies"] == h["short_loss_to_long_opportunities"] == 1
        assert h["compiled"]["old_holds_to_add_in_reversals"] == h["compiled"]["adds_in_false_rallies"] == 1
        assert h["all_hold"]["actions"] == {"HOLD": 2}


def test_real_dspy_compiler_only_receives_asof_inputs(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    pytest.importorskip("dspy")
    data, window = trace(date(2026, 1, 1), True)
    info = evidence_at_cutoff(data["sealed_input"], D(".001"))
    fit = [CalibrationCase("case", info, x, "HOLD", score_window(window, x, D(1), D(1))[0])
           for x in (20, 60)]
    assert all(set(example.inputs().keys()) == {"evidence"} for example in dspy_dataset(fit))
    rules, scores = compile_rules(fit)
    assert rules == {"supported_pullback": "ADD", "downside": "HOLD", "unconfirmed": "HOLD"}
    assert len(scores) == 4
