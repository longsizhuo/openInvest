"""Offline comparison of endogenous and explicit regret horizons on sealed trajectories."""

import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import asdict
from decimal import Decimal
from itertools import chain
from os.path import relpath
from pathlib import Path
from statistics import median

from openinvest.calc.regret_utility import (
    ACTIONS, MAX_SHORT_SESSIONS, MIN_REGIME_RUNS, MIN_VOLATILITY_RETURNS, VOLATILITY_LOOKBACK,
    HorizonPair, HorizonUnavailable, regret_precision,
)
from scripts.research.regret_bank import BASELINE, OFFICIAL, bank_windows
from scripts.research.regret_chronology import CLOSED_LOOP, SNAPSHOT, shanghai_windows
from scripts.research.regret_evidence import add_evidence
from scripts.research.regret_paired import AUDIT, RUNS, paired_windows
from scripts.research.regret_window import LEGACY_CONTROL, score_window, window_policy


@regret_precision()
def rescore(trajectories, policies=(None, LEGACY_CONTROL), lambda_loss=Decimal(1), lambda_miss=Decimal(1)):
    if not policies or len(set(policies)) != len(policies):
        raise ValueError("specify distinct horizon policies")
    if any(not w.is_finite() or w < 0 for w in (lambda_loss, lambda_miss)):
        raise ValueError("risk weights must be finite and nonnegative")
    rows = []
    seen = set()
    for trace, window in trajectories:
        key = (trace["cohort"], trace["arm"], trace["case_id"])
        if key in seen:
            raise ValueError(f"duplicate trajectory: {key}")
        seen.add(key)
        proposal = trace["proposal"]
        assessment, quote, attribution = add_evidence(proposal)
        for requested in policies:
            row = {k: v for k, v in trace.items() if k != "proposal"}
            row.update(policy=window_policy(requested), lambda_loss=lambda_loss, lambda_miss=lambda_miss,
                       cost_basis=window.cost_basis, modeled_side_rate=window.modeled_side_rate,
                       opening_quantity=window.opening_quantity, tranche_quantity=window.tranche_quantity,
                       origin=window.origin.at.isoformat() if window.origin else None,
                       hold_reason=proposal.get("hold_reason"), cio_alternatives=bool(proposal.get("alternatives")),
                       assessment=assessment, quote=quote, penalty_quote=attribution,
                       candidate="", economic_hold=False, short_to_long_reversal=False)
            try:
                result = score_window(window, requested, lambda_loss, lambda_miss)
            except HorizonUnavailable as exc:
                row["missing"] = str(exc)
                rows.append(row)
                continue
            row.update(asdict(result.horizons))
            row["missing"] = (window.unavailable or result.missing) if result.missing == "missing_origin" else result.missing
            if result.friction:
                row.update(asdict(result.friction), **asdict(result.strategic))
            for label, offset in (("short", result.horizons.h_short), ("long", result.horizons.h_long)):
                mark = window.future[offset - 1] if len(window.future) >= offset else None
                if mark is not None:
                    row[f"end_{label}"] = mark.at.isoformat()
                    if window.origin:
                        row[f"bid_return_{label}_pct"] = 100 * (mark.bid / window.origin.bid - 1)
            if result.scores:
                for action, score in result.scores.items():
                    row.update({f"{action}_{k}": v for k, v in asdict(score).items()})
                best = max(s.utility for s in result.scores.values())
                row["best_utility_actions"] = "|".join(a for a in ACTIONS if result.scores[a].utility == best)
                if (trace["action"] == "HOLD" and result.scores["ADD"].excess_long > 0
                        and row["best_utility_actions"] == "ADD"):
                    row.update(economic_hold=True, candidate=assessment,
                               short_to_long_reversal=result.scores["ADD"].excess_short <= 0)
            rows.append(row)
    return rows


@regret_precision()
def report(rows, policies, lambda_loss, lambda_miss, source_dir):
    def span(values):
        return f"{min(values)}–{max(values)}（中位 {median(values)}）" if values else "—"

    def candidates(data):
        if not any(r["cio_alternatives"] for r in data):
            return "—"
        return str(sum(bool(r["candidate"]) for r in data))

    groups = defaultdict(list)
    for r in rows:
        groups[r["product"], r["cohort"], r["arm"]].append(r)
    lines = [
        "# C3-v2 封存轨迹重打分", "",
        f"短窗用截至决策时点最近 {VOLATILITY_LOOKBACK} 场的一场中价收益样本标准差 σ，"
        f"至少 {MIN_VOLATILITY_RETURNS} 个相邻收益。"
        f"从第 1 场起，取 σ√h 首次覆盖买入全价相对卖出净价所需涨幅的场次，最多 {MAX_SHORT_SESSIONS} 场。"
        f"长窗取同状态已完成段的场次中位数向上取整，至少 {MIN_REGIME_RUNS} 段且长窗至少比短窗多 1 场。"
        "状态按冻结阈值从已完成中价计算，尚未结束的段落和边界不明的段落不进入中位数。", "",
        f"风险权重 λ_loss={lambda_loss}、λ_miss={lambda_miss}。短窗计成交前至短窗末的最大净清算回撤及减仓相对 HOLD 的正差额。"
        "长窗计 ADD 相对 HOLD 的正差额，以及所选动作距离最佳可行动作净损益的差额。量纲为入场中价调仓名义金额的百分点。", "",
        "经济门槛要求原始动作是 HOLD，ADD 长窗净超额为正且总分独优。"
        "假性 HOLD 候选还要求 CIO 原稿留有加仓适用、利弊并存或旧格式的明确正反证据。"
        "短负／长正表示短窗 ADD 相对 HOLD 差额 ≤ 0 且触及经济门槛。"
        "逐案表保留 CIO 证据类型、引文、处置、缺口和评分。", "",
        "[逐案窗口推导与四项损益](scores.csv)", "",
        "## 窗口与覆盖", "",
        "| 标的／原稿 | 窗口策略 | 原稿 | 可选窗口 | H_short | H_long | 可评分 | 可评分 HOLD | 经济门槛 | 假性 HOLD 候选 | 短负／长正 |",
        "|---|---|---:|---:|---|---|---:|---:|---:|---:|---:|",
    ]
    for (product, cohort, arm), group in sorted(groups.items()):
        for requested in policies:
            policy = window_policy(requested)
            subset = [r for r in group if r["policy"] == policy]
            selected = [r for r in subset if "h_short" in r]
            scored = [r for r in subset if not r["missing"]]
            holds = [r for r in scored if r["action"] == "HOLD"]
            lines.append(f"| {product} {arm} | {policy} | {len(subset)} | {len(selected)} | "
                         f"{span([r['h_short'] for r in selected])} | {span([r['h_long'] for r in selected])} | "
                         f"{len(scored)} | {len(holds)} | {sum(r['economic_hold'] for r in holds)} | "
                         f"{candidates(holds)} | {sum(r['short_to_long_reversal'] for r in holds)} |")

    if None in policies and len(policies) > 1:
        lines += ["", "## 同一原稿在两种窗口下的差异", "",
                  "| 标的／原稿 | 固定对照 | 两窗均可评分 | 其中 HOLD | 窗口改变 | 经济门槛 固定→内生 | 假性 HOLD 固定→内生 | 候选新增／移除 | 短负／长正 固定→内生 |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
        for (product, cohort, arm), group in sorted(groups.items()):
            scored = {(r["case_id"], r["policy"]): r for r in group if not r["missing"]}
            for requested in (p for p in policies if p is not None):
                fixed = window_policy(requested)
                matched = [(r, scored[case_id, "endogenous"]) for (case_id, policy), r in scored.items()
                           if policy == fixed and (case_id, "endogenous") in scored]
                changed = sum((a["h_short"], a["h_long"]) != (b["h_short"], b["h_long"]) for a, b in matched)
                holds = [(a, b) for a, b in matched if a["action"] == "HOLD"]
                left = [a for a, _ in holds]
                right = [b for _, b in holds]
                added = sum(bool(b["candidate"]) and not a["candidate"] for a, b in holds)
                removed = sum(bool(a["candidate"]) and not b["candidate"] for a, b in holds)
                old_candidates, new_candidates = candidates(left), candidates(right)
                changes = f"{added}／{removed}" if old_candidates != "—" else "—"
                lines.append(f"| {product} {arm} | {fixed} | {len(matched)} | {len(holds)} | {changed} | "
                             f"{sum(r['economic_hold'] for r in left)}→{sum(r['economic_hold'] for r in right)} | "
                             f"{old_candidates}→{new_candidates} | {changes} | "
                             f"{sum(r['short_to_long_reversal'] for r in left)}→{sum(r['short_to_long_reversal'] for r in right)} |")
    counts = Counter((r["product"], r["arm"], r["policy"], r["missing"]) for r in rows if r["missing"])
    if counts:
        lines += ["", "## 覆盖缺口", "", "| 标的／原稿 | 窗口策略 | 原因 | 数量 |", "|---|---|---|---:|"]
        lines.extend(f"| {sym} {arm} | {policy} | {reason} | {n} |"
                     for (sym, arm, policy, reason), n in sorted(counts.items()))
    forecasts = [r for r in rows if r["cohort"] == "bank" and r["policy"] == window_policy(policies[0])]
    if forecasts:
        hits = [r["archived_d5_hit"] for r in forecasts if r["archived_d5_hit"] is not None]
        lines += ["", f"台银封存的五场方向预测仍按原协议核对，{len(hits)} 份可判定，命中 {sum(hits)} 份。"]
    lines += [
        "", "## 回放口径", "",
        f"- GC=F 与 NDQ.AX 沿用 264 对冻结输入及原 CIO 两臂。下一档案场次收盘为入场价。"
        "逐腿成本分别按 38 和 10 bp。GC=F 连续期货保留原有换月口径。"
        f" [CIO 谱系](<{source_dir}/{AUDIT}/response-lineage.json>)"
        f" · [冻结行情及参数清单](<{source_dir}/{RUNS['before']}/study-seal.json>)",
        "- 台银沿用 30 条首答、100 克底仓与 20 克单次调仓。以截点前最后可见挂牌推导摩擦，"
        "以 CIO 完成后首笔有效挂牌评分。点差进入两边实际报价。额外收费未知，回放按只计挂牌点差情景。"
        "中价历史拼接封存的同产品旧档、二手缺口段与一手日档，2026 年沿原银行日历。"
        f" [旧档指纹](<{source_dir}/{BASELINE}/audit.json>) · [来源分级](<{source_dir}/{OFFICIAL}/provenance.json>)",
        f"- 510300.SS 沿用日频档中的原 CIO 动作，使用 11 月 7 日冻结 SQLite 中的复权收盘及 10 bp 单边成本。"
        "原稿未登记结构化 ADD 对照，表中只可判经济门槛。"
        f" 封存原稿位于 `{CLOSED_LOOP}`。[冻结行情指纹](<{source_dir}/{SNAPSHOT.parents[2]}/primary-raw-manifest.json>)",
        "- 收盘价按当地场次取样，档案未保存每个历史截点的数据版本。台银二手段只作历史中价估计。"
        "各窗重叠，计数用于事后比较，不能据此推断当时可预测或可交易的超额收益。",
        "", "## 离线复算", "",
        "将 ARCHIVE 和 OUT 分别设为封存目录和报告目录，在仓库根目录运行", "", "```bash",
    ]
    flags = " --endogenous" if None in policies else ""
    explicit = [p for p in policies if p is not None]
    if explicit:
        flags += f" --short-horizon {explicit[0].h_short} --horizons " + " ".join(str(p.h_long) for p in explicit)
    lines += ['uv run --offline python -m scripts.research.regret_scoring --root "$ARCHIVE" --out "$OUT"'
              f'{flags} --lambda-loss {lambda_loss} --lambda-miss {lambda_miss}', "```"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="sealed research-runs directory")
    parser.add_argument("--out", type=Path, required=True, help="derived report directory")
    parser.add_argument("--costs", type=Path, default=Path("experiments/signal-eval/out/signals_per_asset.json"))
    parser.add_argument("--endogenous", action="store_true", help="derive horizons from decision-time evidence")
    parser.add_argument("--horizons", nargs="+", type=int, metavar="H_LONG", help="explicit terminal session offsets")
    parser.add_argument("--short-horizon", type=int, default=LEGACY_CONTROL.h_short, metavar="H_SHORT")
    parser.add_argument("--lambda-loss", type=Decimal, default=Decimal(1))
    parser.add_argument("--lambda-miss", type=Decimal, default=Decimal(1))
    args = parser.parse_args(argv)
    policies = (None,) if args.endogenous or args.horizons is None else ()
    if args.horizons or not args.endogenous:
        policies += tuple(HorizonPair(args.short_horizon, end) for end in (args.horizons or [LEGACY_CONTROL.h_long]))
    traces = chain(paired_windows(args.root, args.costs), bank_windows(args.root), shanghai_windows(args.root, args.costs))
    rows = rescore(traces, policies, args.lambda_loss, args.lambda_miss)
    body = report(rows, policies, args.lambda_loss, args.lambda_miss, relpath(args.root, args.out))
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "scores.csv").open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        writer.writerows(rows)
    (args.out / "REPORT.md").write_text(body, encoding="utf-8")


if __name__ == "__main__":
    main()
