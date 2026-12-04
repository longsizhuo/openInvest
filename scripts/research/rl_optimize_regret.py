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

from openinvest.calc.regret_utility import HorizonPair, HorizonUnavailable, regret_precision
from scripts.research.regret_paired import paired_windows
from scripts.research.rl_optimize_prompts_v2 import regret_metric
from scripts.research.regret_window import (
    LEGACY_CONTROL, CalibrationCase, classify_evidence, score_window, window_policy,
)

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
def split_archive(traces, boundary=HOLDOUT_START, policies=(None,)):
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
        for horizons in policies:
            policy = window_policy(horizons)
            try:
                result = score_window(window, horizons)
            except HorizonUnavailable as exc:
                counts[f"unscored_{policy}: {exc}"] += 1
                continue
            if result.missing:
                counts[f"unscored_{policy}: {result.missing}"] += 1
                continue
            example = CalibrationCase(case_id, info, policy, result.horizons, trace["action"], result.scores)
            if decision >= boundary:
                holdout.append(example)
            elif window.future[result.horizons.h_long - 1].at < boundary:
                fit.append(example)
            else:
                counts[f"purged_{policy}"] += 1
    return fit, holdout, counts


def dspy_dataset(cases):
    import dspy

    return [
        dspy.Example(evidence=c.evidence, scores=c.scores, policy=c.policy).with_inputs("evidence")
        for c in cases
    ]


def compile_rules(fit):
    """Maximize mean utility, giving equal weight to each requested window policy."""
    import dspy

    policies = sorted({c.policy for c in fit})
    if not policies:
        raise ValueError("no mature calibration cases in the fitting period")
    evaluator = dspy.Evaluate(devset=dspy_dataset(fit), metric=regret_metric, num_threads=1, max_errors=1)
    candidates = []
    for pullback, downside in product(("HOLD", "ADD"), ("HOLD", "TRIM")):
        rules = {"supported_pullback": pullback, "downside": downside, "unconfirmed": "HOLD"}

        def predict(evidence):
            return dspy.Prediction(verdict=rules[evidence.state])

        results = evaluator(predict).results
        by_policy = [mean(score for ex, _, score in results if ex.policy == policy) for policy in policies]
        candidates.append((mean(by_policy), rules))
    _, selected = max(candidates, key=lambda entry: entry[0])  # stable tie favors fewer changes
    return selected, candidates


def summarize(cases, rules):
    out = {}
    for policy in sorted({c.policy for c in cases}):
        group = [c for c in cases if c.policy == policy]
        false_rallies = [c for c in group if c.scores["ADD"].excess_short > 0 > c.scores["ADD"].excess_long]
        reversals = [c for c in group if c.scores["ADD"].excess_short <= 0 < c.scores["ADD"].excess_long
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
                "mean_loss_short_pp": round(float(mean(s.loss_short for s in chosen)), 6),
                "mean_miss_long_pp": round(float(mean(s.miss_long for s in chosen)), 6),
                "adds_in_false_rallies": sum(action(c) == "ADD" for c in false_rallies),
                "adds_in_reversals": sum(action(c) == "ADD" for c in reversals),
                "old_holds_to_add_in_reversals": sum(c.old == "HOLD" and action(c) == "ADD" for c in reversals),
                "false_rally_mean_loss_short_pp": (round(float(mean(c.scores[action(c)].loss_short
                                                                   for c in false_rallies)), 6)
                                                   if false_rallies else None),
            }
        out[policy] = {"n": len(group), "selected_windows": dict(sorted(Counter(str(c.horizons) for c in group).items())),
                       "false_rallies": len(false_rallies), "short_loss_to_long_opportunities": len(reversals), **arms}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="sealed research-runs directory")
    parser.add_argument("--costs", type=Path, default=Path("experiments/signal-eval/out/signals_per_asset.json"))
    parser.add_argument("--out", type=Path, help="write aggregate calibration report JSON")
    parser.add_argument("--cohort", choices=("paired", "closed-loop"), default="paired")
    parser.add_argument("--horizons", nargs="+", type=int, metavar="H_LONG",
                        help="fixed terminal session offsets for a control; default derives both offsets")
    parser.add_argument("--short-horizon", type=int, default=LEGACY_CONTROL.h_short, metavar="H_SHORT")
    args = parser.parse_args(argv)
    policies = tuple(HorizonPair(args.short_horizon, x) for x in args.horizons) if args.horizons else (None,)
    if len(set(policies)) != len(policies):
        parser.error("specify distinct horizon policies")
    if args.cohort == "closed-loop":
        from scripts.research.regret_chronology import chronological_cases

        fit, holdout, counts = chronological_cases(args.root, args.costs, policies)
        boundary = date(2025, 1, 1)
    else:
        fit, holdout, counts = split_archive(paired_windows(args.root, args.costs, include_input=True), policies=policies)
        boundary = HOLDOUT_START
    labels = [window_policy(p) for p in policies]
    fit_sizes = Counter(c.policy for c in fit)
    empty = [label for label in labels if not fit_sizes[label]]
    if empty:
        raise ValueError(f"no mature fitting labels for {', '.join(empty)}")
    rules, candidates = compile_rules(fit)
    demos = {}
    for case in fit:
        state = case.evidence.state
        if state not in demos:
            # Expose only the selected instruction and contemporaneous inputs (no realized returns).
            demos[state] = {
                "evidence": asdict(case.evidence), "verdict": rules[state],
                "opportunity_cost_scenario": "one tranche, ADD minus HOLD at historical conditional median, net of modeled charges",
            }
    holdout_report = summarize(holdout, rules)
    recovered = any(h["compiled"]["old_holds_to_add_in_reversals"] > 0 for h in holdout_report.values())
    protected = all(label in holdout_report and holdout_report[label]["false_rallies"] > 0
                    and holdout_report[label]["compiled"]["adds_in_false_rallies"] == 0 for label in labels)
    report = {
        "cohort": args.cohort,
        "holdout_start": boundary.isoformat(),
        "coverage": dict(sorted(counts.items())),
        "fit_windows": {label: fit_sizes[label] for label in labels},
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
