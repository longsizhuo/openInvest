"""Offline DSPy rule calibration against sealed CIO trajectories (no LM calls)."""

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from itertools import product
import json
from pathlib import Path
from statistics import mean

from openinvest.calc.regret_utility import regret_precision
from scripts.research.regret_paired import paired_windows
from scripts.research.regret_scoring import score_window
from scripts.research.rl_optimize_prompts_v2 import regret_metric
from scripts.research.regret_window import CalibrationCase, HORIZONS, classify_evidence

HOLDOUT_START = date(2026, 8, 6)  # three calendar months after the sealed campaign began


def evidence_at_cutoff(bundle, side_rate):
    """Use only numeric, as-of market facts archived in the input, before the CIO spoke."""
    provenance = bundle["provenance"]
    if provenance["input_as_of"] != bundle["case"]["information_cutoff"]:
        raise ValueError("archive evidence cutoff mismatch")
    m = provenance["metrics"]
    dist = provenance["path_profile"]["windows"]["60d"]
    # The paired cost scenario buys/sells at close with a per-leg charge.
    median = Decimal(str(dist["median_pct"]))
    edge = (100 + median) * (1 - side_rate) - 100 * (1 + side_rate)
    spot, ma20, ma120 = (m[k] for k in ("current_price", "ma20", "ma120"))
    quantile = Decimal(str(m["price_quantile_2y"]))
    low = bundle["configuration"]["regime"]["low_quantile_threshold"]
    defense = bundle["brief"]["atr_defense_on"]
    return classify_evidence({"60d": edge}, spot, ma20, ma120, quantile, Decimal(str(low)),
                             defense, reliable=not dist["low_confidence"])


@regret_precision()
def split_archive(traces, boundary=HOLDOUT_START):
    """Purge each training label whose entire realization period did not end before holdout."""
    fit, holdout, counts = [], [], Counter()
    for trace, window in traces:
        if trace["arm"] != "before":
            continue  # one original decision per market window; 'after' shares its input and returns
        bundle = trace["sealed_input"]
        case_id = trace["case_id"]
        if case_id != bundle["case"]["id"]:
            raise ValueError("bundle does not belong to the sealed case")
        counts["sealed_cases"] += 1
        if trace["archive_cohort"] == "recorded_tool_brief":
            counts["no_structured_distribution_cases"] += 1
            continue
        info = evidence_at_cutoff(bundle, window.modeled_side_rate)
        decision = date.fromisoformat(bundle["case"]["session_date"])
        for x in HORIZONS:
            scores, missing = score_window(window, x, Decimal(1), Decimal(1))
            if missing:
                counts[f"unscored_D{x}"] += 1
                continue
            example = CalibrationCase(case_id, info, x, trace["action"], scores)
            if decision >= boundary:
                holdout.append(example)
            elif window.future[x - 1].at < boundary:
                fit.append(example)
            else:
                counts[f"purged_D{x}"] += 1
    return fit, holdout, counts


def dspy_dataset(cases):
    import dspy

    return [
        dspy.Example(evidence=c.evidence, scores=c.scores, horizon=c.horizon).with_inputs("evidence")
        for c in cases
    ]


def compile_rules(fit):
    """Enumerate feasible, symmetric alternatives and maximize equally weighted D20/D60 utility."""
    import dspy

    evaluator = dspy.Evaluate(devset=dspy_dataset(fit), metric=regret_metric, num_threads=1, max_errors=1)
    candidates = []
    for pullback, downside in product(("HOLD", "ADD"), ("HOLD", "TRIM")):
        rules = {"supported_pullback": pullback, "downside": downside, "unconfirmed": "HOLD"}

        def predict(evidence):
            return dspy.Prediction(verdict=rules[evidence.state])

        results = evaluator(predict).results
        by_horizon = {x: mean(score for ex, _, score in results if ex.horizon == x) for x in HORIZONS}
        candidates.append((mean(by_horizon.values()), rules))
    _, selected = max(candidates, key=lambda entry: entry[0])  # stable tie favors fewer changes
    return selected, candidates


def summarize(cases, rules):
    out = {}
    for x in HORIZONS:
        group = [c for c in cases if c.horizon == x]
        false_rallies = [c for c in group if c.scores["ADD"].excess_5d > 0 > c.scores["ADD"].excess_xd]
        reversals = [c for c in group if c.scores["ADD"].excess_5d <= 0 < c.scores["ADD"].excess_xd
                     and c.scores["ADD"].utility > max(c.scores[a].utility for a in ("HOLD", "TRIM"))]
        arms = {}
        for arm in ("archived", "all_hold", "compiled"):
            def action(c):
                if arm == "archived":
                    return c.old
                return "HOLD" if arm == "all_hold" else rules[c.evidence.state]

            chosen = [c.scores[action(c)] for c in group]
            arms[arm] = {
                "actions": dict(Counter(action(c) for c in group)),
                "mean_utility_pp": round(float(mean(s.utility for s in chosen)), 6),
                "mean_loss_5d_pp": round(float(mean(s.loss_5d for s in chosen)), 6),
                "mean_miss_xd_pp": round(float(mean(s.miss_xd for s in chosen)), 6),
                "adds_in_false_rallies": sum(action(c) == "ADD" for c in false_rallies),
                "adds_in_reversals": sum(action(c) == "ADD" for c in reversals),
                "old_holds_to_add_in_reversals": sum(c.old == "HOLD" and action(c) == "ADD" for c in reversals),
                "false_rally_mean_loss_5d_pp": (round(float(mean(c.scores[action(c)].loss_5d
                                                               for c in false_rallies)), 6)
                                                if false_rallies else None),
            }
        out[f"D{x}"] = {"n": len(group), "false_rallies": len(false_rallies),
                        "short_loss_to_long_opportunities": len(reversals), **arms}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="sealed research-runs directory")
    parser.add_argument("--costs", type=Path, default=Path("experiments/signal-eval/out/signals_per_asset.json"))
    parser.add_argument("--out", type=Path, help="write aggregate calibration report JSON")
    parser.add_argument("--cohort", choices=("paired", "closed-loop"), default="paired")
    args = parser.parse_args(argv)
    if args.cohort == "closed-loop":
        from scripts.research.regret_chronology import chronological_cases

        fit, holdout, counts = chronological_cases(args.root, args.costs)
        boundary = date(2025, 1, 1)
    else:
        fit, holdout, counts = split_archive(paired_windows(args.root, args.costs, include_input=True))
        boundary = HOLDOUT_START
    rules, candidates = compile_rules(fit)
    demos = {}
    for case in fit:
        state = case.evidence.state
        if state not in demos:
            # Expose only the selected instruction and contemporaneous inputs (no realized returns).
            demos[state] = {
                "evidence": asdict(case.evidence), "verdict": rules[state], "regret_horizon": "60d",
                "opportunity_cost_scenario": "one tranche, ADD minus HOLD at historical conditional median, net of modeled charges",
            }
    holdout_report = summarize(holdout, rules)
    recovered = any(h["compiled"]["old_holds_to_add_in_reversals"] > 0 for h in holdout_report.values())
    protected = all(h["false_rallies"] > 0 and h["compiled"]["adds_in_false_rallies"] == 0
                    for h in holdout_report.values())
    report = {
        "cohort": args.cohort,
        "holdout_start": boundary.isoformat(),
        "coverage": dict(sorted(counts.items())),
        "fit_windows": {f"D{x}": sum(c.horizon == x for c in fit) for x in HORIZONS},
        "fit_candidates": [dict(rules=r, mean_utility_pp=round(s, 6)) for s, r in candidates],
        "selected_rules": rules, "training_examples": demos,
        "holdout": holdout_report,
        "acceptance": {
            "recovers_old_hold_on_short_loss_to_long_opportunity": recovered,
            "zero_adds_in_observed_false_rallies_at_each_horizon": protected,
            "accepted": recovered and protected,
        },
    }
    text = json.dumps(report, default=str, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
