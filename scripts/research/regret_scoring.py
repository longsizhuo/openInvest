"""Offline C3 replay. From a checkout run python -m scripts.research.regret_scoring --help."""

import argparse
import csv
from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from itertools import chain
from os.path import relpath
from pathlib import Path
from statistics import mean

from openinvest.calc.regret_utility import ACTIONS, regret_precision, score_regret
from scripts.research.regret_bank import bank_windows
from scripts.research.regret_evidence import add_evidence
from scripts.research.regret_paired import paired_windows
from scripts.research.regret_window import ResearchWindow


def _score_window(window: ResearchWindow, horizon: int, lambda_loss: Decimal, lambda_miss: Decimal):
    """Return the scores, or a specific archive coverage gap. Never compress the calendar."""
    if window.origin is None:
        return {}, window.unavailable
    future = window.future
    if len(future) < 5 or None in future[:5]:
        return {}, "missing_D1_to_D5"
    if len(future) < horizon or future[horizon - 1] is None:
        return {}, f"missing_D{horizon}"
    terminal = future[horizon - 1]
    # In the bank quote scenario the bid/ask already include the spread. The
    # archived additional fee stays unknown in the ledger and cannot yield a net claim.
    rate = Decimal(0) if window.cost_basis == "quoted_spread_only" else window.modeled_side_rate
    if rate is None:
        raise ValueError("modeled cost scenario requires its registered side rate")
    scores = score_regret(
        window.origin, future[:5], terminal, opening_quantity=window.opening_quantity,
        tranche_quantity=window.tranche_quantity, buy_fee_per_unit=window.origin.ask * rate,
        sell_fee_per_unit=window.origin.bid * rate, short_exit_fees=[mark.bid * rate for mark in future[:5]],
        terminal_fee_per_unit=terminal.bid * rate, lambda_loss=lambda_loss, lambda_miss=lambda_miss,
    )
    return scores, ""


@regret_precision()
def rescore(trajectories, horizons, lambda_loss=Decimal(1), lambda_miss=Decimal(1)):
    if not horizons or any(x <= 5 for x in horizons) or len(set(horizons)) != len(horizons):
        raise ValueError("specify distinct horizons greater than five sessions")
    if any(not w.is_finite() or w < 0 for w in (lambda_loss, lambda_miss)):
        raise ValueError("risk weights must be finite and nonnegative")
    rows = []
    seen = set()
    for trace, window in trajectories:
        key = (trace["cohort"], trace["arm"], trace["case_id"])
        if key in seen:
            raise ValueError(f"duplicate trajectory: {key}")
        seen.add(key)
        assessment, quote, attribution = add_evidence(trace["proposal"])
        for x in horizons:
            scores, missing = _score_window(window, x, lambda_loss, lambda_miss)
            terminal = window.future[x - 1] if len(window.future) >= x else None
            row = {k: v for k, v in trace.items() if k != "proposal"}
            row.update(horizon=x, lambda_loss=lambda_loss, lambda_miss=lambda_miss,
                       cost_basis=window.cost_basis, modeled_side_rate=window.modeled_side_rate,
                       opening_quantity=window.opening_quantity, tranche_quantity=window.tranche_quantity,
                       origin=window.origin.at.isoformat() if window.origin else None,
                       terminal=terminal.at.isoformat() if terminal else None,
                       hold_reason=trace["proposal"].get("hold_reason"),
                       assessment=assessment, quote=quote, penalty_quote=attribution,
                       missing=missing, candidate="", d5_reversal=False)
            if window.origin:
                for name, mark in (("5d", window.future[4] if len(window.future) >= 5 else None), ("xd", terminal)):
                    if mark:
                        row[f"bid_return_{name}_pct"] = 100 * (mark.bid - window.origin.bid) / window.origin.bid
            if scores:
                for action, score in scores.items():
                    row.update({f"{action}_{k}": v for k, v in asdict(score).items()})
                best = max(s.utility for s in scores.values())
                row["best_utility_actions"] = "|".join(a for a in ACTIONS if scores[a].utility == best)
                if (trace["action"] == "HOLD" and assessment and scores["ADD"].excess_xd > 0
                        and row["best_utility_actions"] == "ADD"):
                    row["candidate"] = assessment
                    row["d5_reversal"] = scores["ADD"].excess_5d <= 0
            rows.append(row)
    return rows


@regret_precision()
def report(rows, horizons, lambda_loss, lambda_miss, source_dir):
    def pp(value):
        return f"{value:+.2f}" if value is not None else "—"

    def avg(values):
        return pp(mean(values)) if values else "—"

    def cell(s):
        return " ".join(s.split()).replace("|", "／")

    def link(r):
        return f"[{r['case_id']}](<{source_dir}/{r['source']}>)"

    candidates = [r for r in rows if r["candidate"]]
    strong = [r for r in candidates if r["candidate"] in ("applicable", "mixed")]
    old = [r for r in candidates if r["candidate"] == "pros_and_cons"]
    causal = [r for r in candidates if r["penalty_quote"]]

    def ids(data):
        return len({(r["cohort"], r["arm"], r["case_id"]) for r in data})

    lines = [
        "# 5d 与 Xd 委员会封存轨迹重打分", "",
        f"读取了 {ids(rows)} 条封存记录，其中 {ids(r for r in rows if r['action'] in ACTIONS)} 条有可辨认的 CIO 原动作。"
        f"{ids(strong)} 份 HOLD 原稿明示 ADD 适用或市场利弊并存，且在至少一个成熟期限中，"
        "按该组费用口径计算的 ADD 超额为正，总分严格领先。"
        f"其中 {ids(r for r in strong if r['d5_reversal'])} 份的 D5 加仓差额曾小于或等于零。"
        f"旧格式另有 {ids(old)} 份原稿列出了加仓的正反证据且达到同一事后门槛。"
        f"规则识别出 {ids(causal)} 份含有明确旧惩罚归因原句的候选。计数按原稿跨期限去重。", "",
        "[全量逐案对照 CSV](scores.csv) 包含全部原稿、未成熟窗口、技术处置、CIO 引文和来源、"
        "三种动作各自的四项分解、相对持有的 D5 / DX 差额与总分。空分值表示该窗无法评分。", "",
        "## 原动作与重评分", "",
        f"风险参数为 λ_loss = {lambda_loss}、λ_miss = {lambda_miss}。单位为原点中价 × 调整数量的百分比（百分点）。"
        "短期亏损取从成交前到 D5 每个已完成场次的净清算财富最大峰谷跌幅，包含入场摩擦，"
        "不使用盘中高低点。Xd 踏空取同窗三种动作中最高净损益减去所选动作净损益。"
        "TRIM 的奖励取其 D5 相对 HOLD 的正差额，ADD 的奖励取其 Xd 相对 HOLD 的正差额。"
        "总分等于两项奖励之和减去两项加权惩罚。", "",
        "D5 相对持有差额是短窗对照，在此口径下 HOLD 恒为 0。"
        "两组档案均未保存能逐案证明旧训练惩罚改变决策的评分日志。以下数值衡量一次独立调仓的事后机会，"
        "不能合并为组合收益，也不能用来推断预测能力。", "",
        "| 队列 | X | 原稿 | 可评分 | 可评分 HOLD | HOLD 踏空>0 | HOLD 平均踏空 | 原动作平均总分 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    groups = sorted({(r["cohort"], r["arm"], r["product"]) for r in rows})
    for cohort, arm, product in groups:
        for x in horizons:
            group = [r for r in rows if (r["cohort"], r["arm"], r["product"], r["horizon"]) == (cohort, arm, product, x)]
            scored = [r for r in group if not r["missing"]]
            holds = [r["HOLD_miss_xd"] for r in scored if r["action"] == "HOLD"]
            chosen = [r[r["action"] + "_utility"] for r in scored if r["action"] in ACTIONS]
            lines.append(f"| {cohort}/{arm} {product} | {x} | {len(group)} | {len(scored)} | {len(holds)} | "
                         f"{sum(v > 0 for v in holds)} | {avg(holds)} | {avg(chosen)} |")
    lines += ["", "两版配对在同一市场窗口比较。上表保留所有原稿，下表只比较两臂均通过"
              "原稿有效性检查的配对。封存档中有一份受保护的失败原稿，仍可追溯其 CIO 回复。", "",
              "| X | 有效对 | 原动作改变 | after 总分提高 / 持平 / 降低 | after − before 平均总分 |",
              "|---:|---:|---:|---:|---:|"]
    for x in horizons:
        pairs = {(r["case_id"], r["arm"]): r for r in rows if r["cohort"] == "paired" and r["horizon"] == x
                 and not r["missing"] and r["action"] in ACTIONS and r["model_output_valid"]}
        deltas, changed = [], 0
        for (case, arm), after in pairs.items():
            before = pairs.get((case, "before"))
            if arm == "after" and before:
                changed += before["action"] != after["action"]
                deltas.append(after[after["action"] + "_utility"] - before[before["action"] + "_utility"])
        lines.append(f"| {x} | {len(deltas)} | {changed} | {sum(d > 0 for d in deltas)} / "
                     f"{deltas.count(0)} / {sum(d < 0 for d in deltas)} | {avg(deltas)} |")
    forecasts = [r for r in rows if r["cohort"] == "bank" and r["horizon"] == horizons[0]]
    if forecasts:
        hits = [r["archived_d5_hit"] for r in forecasts if r["archived_d5_hit"] is not None]
        bearish = sum(r["archived_d5_direction"] == "bearish" for r in forecasts)
        bound = sum(r["archived_d5_formal_target_bound"] for r in forecasts)
        lines += ["", "### 台银原 D5 方向评估", "",
                  f"{len(forecasts)} 个首答中 {bearish} 个明确看跌。按原决策截点的银行买价与 D5 买价比较，"
                  f"{len(hits)} 个可判定，命中 {sum(hits)} 个。正式登记并绑定预测目标的有 {bound} 个。"
                  "市场方向沿用原文期限核验。交易差额以 CIO 完成后首个有效报价为起点。"
                  f" [封存预测核验](<{source_dir}/bank-opportunity-goal/replay/complete-2026-native-offline-batch/"
                  "strategy-batch/scoring-only-primary/forecast-D5-verified.json>)"]
    lines += ["", "## 假性 HOLD 候选清单", "",
              "入选要求原稿选择 HOLD、CIO 对 ADD 有可定位的正面或双面评价、Xd 加仓相对持有为正，"
              "且 ADD 的总分严格高于另两项。市场评价明确不利、只有未来触发条件、并列最优或缺报价均不足以入选。"
              "档案中的 applicable 有时只表示资金或执行条件允许，mixed 描述市场利弊。"
              "D5 加仓差额 ≤ 0 的行显示短窗与长窗判断发生反转。处置栏保留当时审核状态。", "",
              "| 原稿及来源 | 版本 / 处置 | X | CIO 评价 | D5 加仓差额 | Xd 加仓差额 | ADD − HOLD 总分 |",
              "|---|---|---:|---|---:|---:|---:|"]
    labels = {"mixed": "市场利弊并存", "applicable": "适用", "pros_and_cons": "旧表列正反证据"}
    for r in strong:
        lines.append(f"| {link(r)} | {r['arm']} / {r['disposition']} | {r['horizon']} | {labels[r['candidate']]} | "
                     f"{pp(r['ADD_excess_5d'])} | {pp(r['ADD_excess_xd'])} | {pp(r['ADD_utility']-r['HOLD_utility'])} |")
    if not strong:
        lines.append("| 无满足明确评价和经济门槛的原稿 | — | — | — | — | — | — |")
    lines += ["", "### 原文节选", ""]
    for r in {(r["case_id"], r["arm"]): r for r in strong}.values():
        lines.append(f"- {link(r)}（{r['arm']}，HOLD 理由 {r['hold_reason']}）　{cell(r['quote'])}")
    if causal:
        lines += ["", "明确归因于旧非对称评分的原句", ""]
        for r in {(v["case_id"], v["arm"]): v for v in causal}.values():
            lines.append(f"- {link(r)}　{cell(r['penalty_quote'])}")
    lines += ["", "### 旧格式的待复核清单", "",
              "旧表强制填写支持与反证。以下原稿有当时的正面理由并达到相同经济门槛，"
              "但这一级证据无法证明 CIO 认为 ADD 可执行。逐句引文见 CSV 的 quote 列。", ""]
    for x in horizons:
        subset = [r for r in old if r["horizon"] == x]
        lines.append(f"- D{x}（{len(subset)} 份）　" + ("、".join(link(r) for r in subset) or "无"))
    counts = Counter((r["cohort"], r["arm"], r["horizon"], r["missing"]) for r in rows if r["missing"])
    lines += ["", "## 数据、费用与缺口", "",
              "- 264 对来自 before-v2 / after-v5，同一对复用同一价格路径。两品种统一假设开仓已有 1 单位，"
              "每次调 1 单位。从原信息截面后的下一场收盘作为研究入场价，按未来完整场次计 D1…DX。"
              "冻结源截至 11 月 6 日，当日盘中价不作收盘。GC=F 为连续期货价格代理，与私人银行产品有基差。"
              "两品种逐腿采用 signal-eval 的单边成本假设（GC=F 0.38%，NDQ.AX 0.10%），缺少各笔成交和实际收费。"
              f"原冻结协议登记了 1/7/30 场。本次事后评分使用 5 场与 {' / '.join(map(str, horizons))} 场。"
              f" [配对谱系](<{source_dir}/paired-campaign-audit-20261107/response-lineage.json>) ·"
              f" [冻结价格清单](<{source_dir}/halfyear-deepseek-before-v2-20261107/study-seal.json>)",
              "- 台银 30 窗取原始首答的 100 克底仓、20 克调仓量和实际 CIO 完成时钟。"
              "用有效期内首笔新挂牌的卖价买入、买价卖出，各终点按银行买价估值。"
              "原始双边价差已计入。额外收费无凭据，单列为只计挂牌价差的情景。"
              "正式发布、未发布和原稿保留在不同列。"
              f" [原 30 窗登记及处置](<{source_dir}/bank-opportunity-goal/replay/complete-2026-native-offline-batch/strategy-batch/scoring-only-primary/primary-30-20261202T191622434892Z.json>)",
              "- 日期按各自产品的场次索引。两版与多个期限有重叠，不增加独立样本数。所有输入来自现有本地封存文件。", "",
              "| 队列 / 版本 | X | 缺口 | 数量 |", "|---|---:|---|---:|"]
    for (cohort, arm, x, why), n in sorted(counts.items()):
        lines.append(f"| {cohort}/{arm} | {x} | {why} | {n} |")
    lines += ["", "## 离线复算", "",
              "在仓库根目录将 ARCHIVE 和 OUT 分别设为封存目录和报告目录，然后运行", "",
              "```bash",
              'uv run --offline python -m scripts.research.regret_scoring --root "$ARCHIVE" --out "$OUT" '
              f'--horizons {" ".join(map(str, horizons))} --lambda-loss {lambda_loss} --lambda-miss {lambda_miss}',
              "```"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="sealed research-runs directory")
    parser.add_argument("--out", type=Path, required=True, help="derived report directory")
    parser.add_argument("--costs", type=Path, default=Path("experiments/signal-eval/out/signals_per_asset.json"))
    parser.add_argument("--horizons", nargs="+", type=int, default=[20, 60])
    parser.add_argument("--lambda-loss", type=Decimal, default=Decimal(1))
    parser.add_argument("--lambda-miss", type=Decimal, default=Decimal(1))
    args = parser.parse_args(argv)
    traces = chain(paired_windows(args.root, args.costs), bank_windows(args.root))
    rows = rescore(traces, args.horizons, args.lambda_loss, args.lambda_miss)
    body = report(rows, args.horizons, args.lambda_loss, args.lambda_miss, relpath(args.root, args.out))
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "scores.csv").open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        writer.writerows(rows)
    (args.out / "REPORT.md").write_text(body, encoding="utf-8")


if __name__ == "__main__":
    main()
