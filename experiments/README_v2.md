# DSPy v2 Training Pipeline

2026-05-18 加入。v1 训出来的 demos 因为 6 个结构问题（verdict 塌缩、symbol 丢失、portfolio_state 单一、单 regime、reward 过粗、任务定义错位）从未接入 production。v2 修了这些。

## 6 个修复 vs v1

| v1 | v2 |
|----|----|
| 训练集 66 样本 | 5565 样本 |
| Verdict 只 HOLD + ACCUMULATE | 5 种全有：BUY/ACC/HOLD/TRIM/SELL |
| Symbol = `'?'` 抹掉 | 保留 10 个 symbol（NDQ/GC/QQQ/AAPL/TSLA/BTC/TLT/IWM/EEM/SPY）|
| portfolio_state 全 100% 现金 | 5 种 portfolio_state × 5 种 solvency |
| 2024-05~2024-12 单 regime | 2024-05~2026-05 跨 regime |
| Reward = 7d return ±2% 阈值 | `forward_30d_sharpe - λ·|forward_30d_mdd_pct|/100` |
| Input 2 字段 (mkt_ctx, portfolio_state) | 3 字段 (macro / market / portfolio) |
| Optimizer: BootstrapFewShotWithRandomSearch | **MIPROv2** (Bayesian Opt) |

## 关键文件

| 文件 | 用途 |
|------|------|
| `scripts/research/build_dspy_trainset_v2.py` | yfinance 多 symbol × 2 年 → oracle labeling → forward-window metrics → trainset_v2.json |
| `core/backtest_reward.py:forward_window_reward()` | per-sample reward 公式 |
| `core/backtest_reward.py:verdict_oracle_accuracy()` | DSPy metric: verdict 与 forward outcome 一致性 |
| `scripts/research/rl_optimize_prompts_v2.py` | MIPROv2 训练器 |
| `capabilities/dspy_few_shot_loader.py` | 把 v2 optimized demos format 成 markdown，注入 CIO prompt |
| `experiments/dspy_trainset_v2.json` | 5565 样本训练集 |
| `experiments/dspy_optimized_v2.json` | MIPROv2 优化后的 program（含 demos）|

## 重新跑训练

```bash
# 1. 重建 trainset (yfinance 拉数据，~5min)
uv run --with dspy python -m scripts.research.build_dspy_trainset_v2 \
    --output experiments/dspy_trainset_v2.json

# 2. smoke test (50 train / 20 dev, ~3min)
DEEPSEEK_API_KEY=$(grep '^DEEPSEEK_API_KEY=' .env | cut -d= -f2-) \
DEEPSEEK_BASE_URL=$(grep '^DEEPSEEK_BASE_URL=' .env | cut -d= -f2-) \
uv run --with dspy python -m scripts.research.rl_optimize_prompts_v2 \
    --trainset experiments/dspy_trainset_v2.json \
    --output experiments/dspy_optimized_v2_smoke.json \
    --smoke-test

# 3. 正式训练 (5565 train / dev, auto=light ~20min, medium ~1h)
DEEPSEEK_API_KEY=$(grep '^DEEPSEEK_API_KEY=' .env | cut -d= -f2-) \
DEEPSEEK_BASE_URL=$(grep '^DEEPSEEK_BASE_URL=' .env | cut -d= -f2-) \
uv run --with dspy python -m scripts.research.rl_optimize_prompts_v2 \
    --trainset experiments/dspy_trainset_v2.json \
    --output experiments/dspy_optimized_v2.json \
    --auto light
```

## .env 用法注意

不要用 `set -a && source .env`——`EMAIL_PASSWORD` 含空格 bash 解析会炸。
用上面命令行的 `grep | cut` 方式，或者 python `dotenv.load_dotenv()`。

## 接入 production

`capabilities/committee/cio/cio.py:build_cio_prompt` 已经在用 `load_skill("cio")` 读 SKILL.md。
接入 v2 demos 的两步：

1. 改 `capabilities/committee/cio/cio.md`，末尾加 `{{few_shot_examples}}` 占位符
2. 改 `capabilities/committee/cio/cio.py:build_cio_prompt`，调 `load_v2_few_shot_examples()` 拿 demos，作为 `few_shot_examples=...` 传给 `load_skill()`

graceful 退化：v2 artifact 不存在时 `load_v2_few_shot_examples()` 返回 ""，
SKILL.md 渲染时 `{{few_shot_examples}}` 替换成空字符串，CIO 用纯 SKILL.md prompt 跑。

## 已知限制

- Verdict 分布偏 HOLD (66%)，BUY 只 114 样本，stratified split 后 dev BUY 只 ~23 个，
  BUY 维度的 accuracy 信噪比较弱。后续可 oversample 少数类。
- 训练时 `asset_pct` 没启用进 `verdict_oracle_accuracy`（保留接口），未来调阈值用。
- DSPy 没装进 pyproject.toml 依赖，要用 `uv run --with dspy`。

## C3 后悔值与封存轨迹校准

`scripts.research.rl_optimize_regret` 用 DSPy Evaluate 编译确定性的 ADD/HOLD/TRIM 规则。将 `ARCHIVE` 设为本地封存的 research-runs 根目录，在仓库根目录运行。依赖来自本地 uv 缓存。

```bash
export LITELLM_LOCAL_MODEL_COST_MAP=true
for cohort in paired closed-loop; do
  uv run --offline --with dspy==3.2.1 python -m scripts.research.rl_optimize_regret \
    --root "$ARCHIVE" --cohort "$cohort" --out "/tmp/regret-$cohort.json"
done
```

DSPy 的输入只有决策截面上的证据。评分使用 C3 的同一笔假设调仓，按每个动作取四象限总效用（百分点）。两种手续费假设与 C3 封存研究一致。D20 与 D60 均按交易场次计，每个期限先取训练均值，再给两期限等权。四个候选指令分别决定有支撑的回撤是否加一批、已确认的下行是否减一批，其余维持 HOLD。并列时保留改动较少的动作。报告中的示例只解释研究候选，生产 CIO 仍需针对当次证据列出 `support`、`counterevidence`、`regret_horizon` 和 `opportunity_cost`。

- **paired** 取 C3 已核验的 before-v2 配对原稿，每个市场窗口只入组一次。分割点为 2026-08-06，跨界成熟的训练标签逐期限剔除。取封存输入的 60 日历日同状态中位数、MA20、MA120、历史分位与防御状态。30 个原工具简报无该结构化分布，单列覆盖缺口。
- **closed-loop** 使用 DSPy v1 的 2024 年 66 份归档编译，训练终点须早于 2025-01-01。在 Git 封存的闭环实验基线原稿中，完整取 2025 年与 C3 冻结价格和费用均能对齐的两个标的。取 C4 同状态已成熟的 20/60 日历日中位数，仅纳入类比窗终点在决策日或之前的价格。以下一场次收盘作为入场价，买卖两腿分别扣费。缺失值沿原日历保留。旧五档动作按方向统一为 C3 一单位场景。冻结价格与 regime 参数来自较晚保存的同一版本，无法证明当时的数据修订版本。
- **验收** 分别计算短窗加仓净差额不大于零但长窗转正且 ADD 总效用独优的机会，以及 D5 加仓净差额为正、Xd 转负的假反弹。严格通过要求找回至少一次前一类窗口中的原 HOLD，且每个期限有假反弹样本并且其中零 ADD。逐期输出原稿、全 HOLD 对照和候选的动作数、四象限效用与风险。两个期限的窗口重叠，样本数与效用均不可相加为组合表现。
- **结果** 两次封存验证的 `acceptance.accepted` 均为 `false`。2026 年候选通过假反弹检查，未找回原 HOLD 的机会。2025 年候选在 D60 找回 1 次原 HOLD，但分别在 47 个 D20 假反弹中加仓 10 次、36 个 D60 假反弹中加仓 18 次。候选作为研究结果存档。两组历史均无可逐条核验的 C5 新闻预期差字段，实测范围限于行情与研究分布的决策校准。[2026 配对结果](sandbox/regret_calibration_paired.json) · [独立 2025 结果](sandbox/regret_calibration_closed_loop.json)
