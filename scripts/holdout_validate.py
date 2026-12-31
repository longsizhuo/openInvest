"""holdout_validate.py —— 用 Optuna best params 在 hold-out 集上验证

防止 overfit：训练集 (2024-05-13 ~ 11-15) 上 best 的参数，是否在 hold-out
(2024-11-15 ~ 12-31) 上也跑得好？

不在 hold-out 上调任何参数——只跑一次报告 reward + 跑赢基准情况。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run_holdout(
    optuna_workspace: Path,
    holdout_workspace: Path,
    # 这是【参数过拟合】holdout,整段在记忆 cutoff 之内=污染,不是记忆/业绩 holdout(那是 post-2024-12-31)。别拿它 PASS 当业绩证据(ADR-022 要点5)。
    holdout_start: str = "2024-11-18",
    holdout_end: str = "2024-12-31",
    assets: list = None,
):
    """从 Optuna study 拿 best params，在 hold-out 范围跑一次 walk-forward"""
    from scripts.backtest_runner import prepare_workspace, training_summary
    from scripts.run_walk_forward import ENGINE, run_walk_forward, require_rankable

    # Never open the original study for migration/writes or import v1 rewards.
    holdout_workspace = prepare_workspace(holdout_workspace)
    training = training_summary(optuna_workspace)
    protocol = training.get("protocol", {})
    if protocol.get("engine") != ENGINE or protocol.get("mode") != "strict":
        raise ValueError("Holdout requires a strict study from this replay engine")
    if not protocol.get("end") or protocol["end"] >= holdout_start:
        raise ValueError("Training and holdout periods must not overlap")
    assets = assets or protocol["assets"]
    if assets != protocol["assets"] or protocol["response_minutes"] != 120:
        raise ValueError("Incompatible holdout universe or response clock")
    params = training["best_params"]
    from openinvest.core.backtest_reward import compute_strategy_reward

    from scripts.rl_train import trial_parameters
    with trial_parameters(params):
        print(f"\n📅 Hold-out: {holdout_start} → {holdout_end}")
        result = run_walk_forward(
            start=holdout_start, end=holdout_end,
            step_days=protocol["step_days"], assets=assets,
            initial_cash_cny=100_000.0,
            output_path=holdout_workspace / "holdout_result.json",
        )

        require_rankable(result)
        metrics = result["metrics"]
        holdout_reward = compute_strategy_reward(metrics)

    print("\n" + "=" * 70)
    print("📊 Hold-out 验证结果（用 train best params）")
    print(f"   training reward: {training['best_reward']:.4f}")
    print(f"   holdout reward: {holdout_reward:.4f} (research only)")
    print(f"\n   总收益:     {metrics['total_return_pct']:+.2f}%")
    print(f"   年化:       {metrics['annualized_return_pct']:+.2f}%")
    print(f"   最大回撤:   {metrics['max_drawdown_pct']:.2f}%")
    print(f"   Sharpe:     {metrics['sharpe_ratio']:.2f}")
    print(f"   交易:       BUY={metrics['n_buys']}  SELL={metrics['n_sells']}  HOLD={metrics['n_holds']}  SKIP={metrics['n_skips']}")
    print("\n   vs 基准:")
    for name, vs in metrics["vs_benchmarks"].items():
        print(f"   - {name:12}: {vs['alpha_pct']:+.2f}% (赢 {vs['beat_days_pct']:.0f}% 天)")
    print("=" * 70)

    # 落 summary
    summary = {
        "train_reward": training["best_reward"],
        "train_params": params,
        "holdout_reward": holdout_reward,
        "holdout_metrics": metrics,
        "validation": result["validation"],
        "training_protocol": protocol,
        "generalization_ok": None,
    }
    (holdout_workspace / "validation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
    )

    return summary


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("--optuna-workspace", required=True, type=Path,
                   help="独立回测工作区（只读 training_summary.json）")
    p.add_argument("--holdout-workspace", required=True, type=Path,
                   help="hold-out workspace（独立）")
    p.add_argument("--start", default="2024-11-18")
    p.add_argument("--end", default="2024-12-31")
    p.add_argument("--assets", default="NDQ.AX,GC=F")
    args = p.parse_args()

    run_holdout(
        args.optuna_workspace, args.holdout_workspace,
        args.start, args.end,
        assets=[s.strip() for s in args.assets.split(",")],
    )


if __name__ == "__main__":
    main()
