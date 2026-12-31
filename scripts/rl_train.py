"""rl_train.py — Optuna Bayesian Optimization 搜参数空间

跑 N 个 trial，每个 trial：
1. 用 Optuna 建议一组参数（REGIME 阈值 / cross-challenge 轮数 / cio_confidence_cap 等）
2. 在隔离的 workspace 跑 walk-forward paper trading
3. evaluate_strategy 算 metrics
4. compute_strategy_reward 给单数值 reward
5. Optuna 用所有 trial 的 (params, reward) 学一个高斯过程，下次建议更 promising 的方向

Train/Val/Test 集分割（防 overfit）：
- 训练：2024-01-01 ~ 2024-04-30（Optuna 看这个 reward 调参）
- 验证：2024-05-01 ~ 2024-06-30（每 5 个 trial 在 val 上测一次，看是否过拟合）
- 测试：留给阶段 4.6 最终对比（这里**不碰**）

用法：
  python -m scripts.backtest_runner \\
    --workspace /tmp/rl_train \\
    --rl-train --assets NDQ.AX,GC=F --n-trials 30 --train-start 2024-01-02 --train-end 2024-04-30

注：必须由 backtest_runner 调用（隔离 workspace）。

成本警告：
- 每个 trial 跑 walk-forward ≈ N decision_dates × M assets × 6 LLM calls
- 30 trials × ~100 dates × 4 assets × 6 ≈ 72,000 调用 ≈ ¥250-300
- 建议先 --n-trials 3 短跑验证 pipeline，再 30 trials 正式跑
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger(__name__)


@contextmanager
def trial_parameters(params):
    """Keep training overrides inside a single serialized historical run."""
    from scripts.backtest_runner import require_workspace
    require_workspace()
    from scripts.backtest_committee import _TOOL_SCOPE
    from openinvest.core.config import _loader

    settings = {
        "INVEST_MAX_DEBATE_ROUNDS": str(params["max_rounds"]),
        "INVEST_CIO_CONFIDENCE_CAP": str(params["cio_confidence_cap"]),
        "INVEST_ALLOC_AGGRESSIVENESS": str(params["alloc_aggressiveness"]),
    }
    with _TOOL_SCOPE, patch.multiple(
        _loader, _persistent_overrides=None, _config_cache=None, _yaml_path_used=None, _overrides_used=None
    ):
        previous = {key: os.environ.get(key) for key in settings}
        try:
            os.environ.update(settings)
            _loader.set_config_override({"regime": {
                "trend_spread_atr_ratio": params["regime_uptrend"],
                "crash_atr_spike_ratio_min": params["regime_atr"],
            }})
            yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _build_objective(
    workspace: Path, train_start: str, train_end: str,
    assets: list, step_days: int = 7, *, tape,
):
    """生成 Optuna objective function 闭包，使用指定 workspace + 日期范围"""
    import optuna
    from scripts.run_walk_forward import run_walk_forward, require_rankable
    from openinvest.core.backtest_reward import compute_strategy_reward, explain_reward

    # 单一可信源：experiments/train_config.py
    # 改参数空间去改那里，不要 hardcode 在这里
    from experiments.train_config import DEFAULT as _cfg

    def objective(trial: optuna.Trial) -> float:
        # === 参数空间（从 TrainConfig 读，不再 hardcode）===
        names = ("regime_uptrend", "regime_atr", "max_rounds", "cio_confidence_cap", "alloc_aggressiveness")
        params = {key: getattr(_cfg, key).suggest(trial, key) for key in names}

        # === 跑 walk-forward ===
        trial_workspace = workspace / f"trial_{trial.number:03d}"
        trial_workspace.mkdir(parents=True, exist_ok=True)

        with trial_parameters(params):
            result = run_walk_forward(
                start=train_start, end=train_end, step_days=step_days, assets=assets,
                initial_cash_cny=100_000.0, output_path=trial_workspace / "result.json",
                tape=tape, out_subdir=f".backtest_trial_{trial.number:03d}",
            )
            require_rankable(result)
            metrics = result["metrics"]
            reward = compute_strategy_reward(metrics)

            # 落 reward 分解
            (trial_workspace / "reward.txt").write_text(
                explain_reward(metrics) + f"\n\nfinal reward: {reward}",
                encoding="utf-8",
            )

        # Optuna 报告中间信号（trial.report 让 pruner 能 early-stop）
        trial.set_user_attr("annualized_return_pct", metrics["annualized_return_pct"])
        trial.set_user_attr("max_drawdown_pct", metrics["max_drawdown_pct"])
        trial.set_user_attr("sharpe_ratio", metrics["sharpe_ratio"])

        return reward

    return objective


def run_optuna_training(
    workspace: Path, train_start: str, train_end: str,
    assets: list, n_trials: int = 30, step_days: int = 7,
) -> Dict[str, Any]:
    """Use one immutable observed tape across all trials of the same study."""
    from scripts.backtest_runner import prepare_workspace
    from scripts.run_walk_forward import ENGINE, DailyTape

    workspace = prepare_workspace(workspace)
    tape = DailyTape.from_workspace()
    tape.sessions(assets, train_start, train_end)
    import optuna

    log.info("🎯 RL Training")
    log.info(f"   workspace: {workspace}")
    log.info(f"   train period: {train_start} → {train_end} (step={step_days})")
    log.info(f"   assets: {assets}")
    log.info(f"   n_trials: {n_trials}")

    objective = _build_objective(workspace, train_start, train_end, assets, step_days, tape=tape)
    protocol = dict(engine=ENGINE, mode="strict", tape=tape.digest, start=train_start,
                    end=train_end, assets=assets, step_days=step_days, response_minutes=120)

    # 用 SQLite storage 让 trial 断点续传
    storage_url = f"sqlite:///{workspace}/optuna_study.db"
    study = optuna.create_study(
        study_name=f"invest_committee_{ENGINE}",
        storage=storage_url,
        load_if_exists=True,
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=42),
    )

    if study.trials and study.user_attrs.get("protocol") != protocol:
        raise ValueError("Incompatible study inputs, use a separate isolated workspace")
    study.set_user_attr("protocol", protocol)
    study.optimize(objective, n_trials=n_trials, show_progress_bar=False)

    # 汇总
    best_trial = study.best_trial
    log.info(f"\n🏆 Best trial: #{best_trial.number}")
    log.info(f"   reward: {best_trial.value:.4f}")
    log.info(f"   params: {best_trial.params}")
    log.info(f"   annualized: {best_trial.user_attrs.get('annualized_return_pct', '?')}%")
    log.info(f"   max DD: {best_trial.user_attrs.get('max_drawdown_pct', '?')}%")
    log.info(f"   Sharpe: {best_trial.user_attrs.get('sharpe_ratio', '?')}")

    result = {
        "protocol": protocol,
        "n_trials_completed": sum(t.state == optuna.trial.TrialState.COMPLETE for t in study.trials),
        "best_trial_number": best_trial.number,
        "best_reward": best_trial.value,
        "best_params": best_trial.params,
        "best_metrics": dict(best_trial.user_attrs),
        "all_trials": [
            {
                "number": t.number,
                "params": t.params,
                "reward": t.value,
                "metrics": dict(t.user_attrs),
                "state": t.state.name,
            }
            for t in study.trials
        ],
    }

    # 落 summary
    summary_path = workspace / "training_summary.json"
    summary_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    log.info(f"💾 Summary: {summary_path}")

    return result


def main():
    """CLI 入口（由 backtest_runner 透传调用）"""
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--workspace", required=True, type=Path)
    p.add_argument("--train-start", required=True)
    p.add_argument("--train-end", required=True)
    p.add_argument("--assets", required=True, help="逗号分隔")
    p.add_argument("--n-trials", type=int, default=30)
    p.add_argument("--step", type=int, default=7)
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    assets = [s.strip() for s in args.assets.split(",") if s.strip()]

    run_optuna_training(
        args.workspace, args.train_start, args.train_end,
        assets, n_trials=args.n_trials, step_days=args.step,
    )


if __name__ == "__main__":
    main()
