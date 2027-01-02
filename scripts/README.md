# scripts/

CLI 脚本入口 + 维护工具。**不在生产 cron 里跑**（生产 cron 走 `src/openinvest/jobs/`）。

三层结构：根目录 = 活跃工具；`research/` = 离线研究/验证；`archive/` = 已退役/一次性，仅存档。

> ⚠️ 根目录这些模块的 import 路径被 tests/ 和 ci.yml smoke import 锁死
> （`from scripts.<name> import ...`），移动前先改测试。

## 根目录（活跃）

| 脚本 | 用途 | 频率 |
|------|------|------|
| `skill.py` | 兼容 shim → `openinvest.cli`（旧版 plugin run.sh 还按这个路径进来） | 按需 |
| `migrate_profile.py` | 兼容 shim → `openinvest.migrate_profile` | 按需 |
| `migrate_portfolio_to_holdings.py` | v1 → v2 portfolio.md 迁移（幂等，fork 用户用；测试锁死） | 一次 |
| `import_commsec.py` | CommSec 交易手动导入（`jobs/commsec_sync` IMAP 失败时的兜底） | 按需 |
| `backfill_history.py` | 深历史价格回填 MarketStore（商品期货 inception 差异处理） | 按需 |
| `export_accuracy.py` | verdict_review.jsonl → 脱敏 `docs/accuracy_summary.json` | 按需 |
| `snapshot.py` | memory/db/委员会历史打包快照与恢复（hub 迁移/备份） | 按需 |
| `reconcile_dca_phantom.py` | 自动定投幻影买入（周末/节假日）/ 漏记交易日对账；默认 dry-run，`--apply` 经 with_portfolio_tx 幂等修账 | 一次 |
| `purge_close_only_rows.py` | 删行情源没有 bar 的"仅收盘价行"（旧金价现价缓存造的周末/假日行）；默认 dry-run，`--apply` 才删，交易日缺 H/L 的行留给 `backfill_history` | 一次 |
| `refresh_benchmarks.py` | 拉取/缓存外部 benchmark NAV | 周度候选 |
| `check_benchmark_freshness.py` | 硬编码 benchmark 收益率过期告警（cron 友好退出码） | cron 候选 |
| `backtest_committee.py` | 在指定信息时点运行历史委员会 | 研究用 |
| `backtest_runner.py` | 初始化并校验独立研究工作区，分发回测命令 | 研究用 |
| `backtest_market.py` | 按可见时间选取行情版本、汇率和成交依据 | 研究用 |
| `run_walk_forward.py` | walk-forward paper trading 主入口（PaperTradeSimulator + 基准曲线） | 研究用 |
| `holdout_validate.py` | Optuna 调参结果 holdout 窗验证（防过拟合） | 研究用 |
| `rl_train.py` | Optuna 贝叶斯搜索 regime/committee 参数 | 研究用 |

回测链 `backtest_committee ← backtest_runner ← holdout_validate`、`run_walk_forward ← holdout_validate / rl_train` 有交叉 import，整链留在根目录。

## 隔离的逐日回测

在已可导入 `openinvest` 的现有 Python 环境中，从仓库根目录启动新进程。为每组实验指定独立的空目录。入口会在导入应用存储前绑定 `INVEST_HOME`，禁止复用生产目录、未标记的非空目录或链接。不会复制日常账户、策略或凭据。`--reset` 会将已标记的旧目录改名留存。

```bash
python -m scripts.backtest_runner --workspace /tmp/invest-study --init-only
```

在该目录的 `db/replay.jsonl` 中按版本逐行提供行情。以下为两天的合成示例。时间均含时区，`market_at` 是报价采样时间，`visible_at` 是该版本首次到达时间。修订作为独立记录，保留原记录。外币资产另需以相同格式提供对应的人民币汇率。

```jsonl
{"symbol":"510300.SS","day":"2026-01-05","close":100,"source":"synthetic","market_at":"2026-01-05T07:00:00Z","visible_at":"2026-01-05T07:02:00Z"}
{"symbol":"510300.SS","day":"2026-01-06","close":120,"source":"synthetic","market_at":"2026-01-06T07:00:00Z","visible_at":"2026-01-06T07:02:00Z"}
```

将固定决策保存为同一工作区的 `signals.jsonl`。显式的 `notification_accepted_at: null` 表示未收到回执。还可提供 `information_at`、`decision_at`、`notification_accepted_at` 和 `expires_at`。缺省时间采用下述模拟假设。

```jsonl
{"date":"2026-01-05","symbol":"510300.SS","verdict":"BUY","alloc_cny":1000}
{"date":"2026-01-06","symbol":"510300.SS","verdict":"HOLD"}
```

```bash
python -m scripts.backtest_runner --workspace /tmp/invest-study --skip-warmup \
  --walk-forward --start 2026-01-05 --end 2026-01-06 --step 1 \
  --assets 510300.SS --initial-cash 1000 --decisions signals.jsonl --out result.json
```

相对路径按工作区解释。该例按 120 模拟买入，两日净值均为 1000。输出包括每日净值、回撤、基准、覆盖缺口和执行时钟。从模块 `scripts.run_walk_forward` 直接调用时省去 `--skip-warmup --walk-forward`。使用 Python 函数时先调用 `scripts.backtest_runner.prepare_workspace(path)`，再调用 `scripts.run_walk_forward.run_walk_forward(..., decisions_path=Path("signals.jsonl"))`。省略冻结决策时将调用委员会，可能产生模型费用。

- **日历与时钟**。起点落周末顺延至周一，随后按 `--step` 个自然日递增，略过命中周末的日期。按 UTC 日末截取信息，决策和接收延迟分别由 `--decision-seconds`、`--notification-seconds` 指定，默认均为 0。自接收再等 `--response-minutes`（默认 120）分钟，仅取之后交易日的首个合格新报价。成交按该报价可见时记录。日线无法还原恰好两小时后的价格或真实回执。
- **缺价与估值**。采用资产实际有记录的日期并集。没有该资产新报价的决策点略过，已发出的意向等到下一合格报价、过期或样本结束。等待时不重复下发。休市可沿用已知价格估值。没有权威日历时无法区分休市与整行漏采。被动基准为预先安排的等权买入持有。黄金 `GC=F` 按美元每金衡盎司乘可见的美元兑人民币汇率，卖出费假设为 0.38%。未模拟银行点差、其他费用、滑点和现金利息。
- **数据边界**。默认严格模式校验提供的价格版本及时间顺序，不验证外部来源真实性、决策文本的历史可得性或模型记忆。无 JSONL 时仅从工作区 `db/market_data.db` 读取带时间的版本，成交还需匹配的原生收盘时间及接收证据。可选的 `db/kb_versions.jsonl` 每行包含相对 `memory/kb` 的 `path`、原文件 `sha256`、`visible_at`、`source`。历史检索同时检查页面发布时间、取得与编译时间、归档版本和可见时间。无凭据的内容不参与检索。
- **研究限制**。只有显式 `--exploratory` 才读工作区 SQLite 最终快照，输出标为 `unverified_final_snapshot`，禁止用于严格排名。此模式需单独工作区，不与 `replay.jsonl` 混用。默认不下载行情。仅显式 `--warmup --exploratory` 会请求外部数据。训练和留出验证使用分开的已初始化目录，旧研究、缺失决策、时段重叠和协议不一致均不得作为合格结果。历史实验脚本的旧成交规则不会自动变为新时钟。

历史回测中，`get_macro_snapshot` 按决议日 UTC 日末判断数据是否过期，保留每条行情原有的观测时间和来源校验。缺少日线来源证据时，美元指数和 TIP 回报仍不可用。前瞻模式（`--prospective`）和常规调用继续使用实时采集时钟。

历史回测、训练和留出验证在绑定工作区时移除 Jawz 和 Equibles 的凭据和开关，将市场缓存定位到工作区的 `db/`。工作区不得与线上共享缓存重叠。单独运行 `research/full_validation.py` 时，委员会和评分使用临时缓存。今天取得的重算宏观状态和最新财报无法证明决策日已经可见，这些流程均不自动引入它们。

## research/（离线研究 / 验证，standalone）

| 脚本 | 用途 |
|------|------|
| `full_validation.py` | 开卷下限验证：2024-2026 周度重跑真委员会（8-12h，可断点续跑） |
| `sweep_runner.py` | 参数 sweep（arithmetic 纯函数 / pnl 全 walk-forward 两模式），见 wiki/14 |
| `backtest_eval.py` | 已落盘 verdict → 真实 P&L 曲线（CR/AR/Sharpe/MaxDD vs buy-and-hold） |
| `fit_path_calibration.py` | 路径分布校准参数拟合（λ/γ，fit/OOS 分窗），见 wiki/15 |
| `validate_gold_defense.py` | 高 VIX 是否该对黄金 BUY 单独设闸的 fit/OOS 验证 |
| `eval_event_stance.py` | EVENT_STANCE 加权聚合 vs 纯计数的前瞻收益检验 |
| `analyze_news_attribution.py` | miss verdict 根因打标（决定 event-RAG 值不值得开） |
| `audit_convention_diff.py` (+csv) | VIX/价格分位窗口口径差异审计（对冻结 transcript 复算） |
| `build_dspy_trainset_v2.py` | DSPy trainset v2（yfinance + oracle labeling，5565 样本） |
| `build_dspy_trainset_v3.py` | v2 输出重打标（path_c oracle）。⚠️ ADR-022 记录已知 bug：reward 把 cash 锚在 0 |
| `rl_optimize_prompts_v2.py` | MIPROv2 prompt 训练器（配 trainset_v2） |

## archive/（已退役 / 一次性，仅存档不再跑）

| 脚本 | 退役原因 |
|------|------|
| `init_market_db.py` | 已被 yfinance 通用路径取代 |
| `backfill_ohlcv.py` | High/Low/Volume schema 扩列回填，已完成 |
| `backfill_pnl_history.py` | pnl_history.jsonl 一次性回填，已完成 |
| `import_gold_trades.py` | 浙商黄金交易一次性导入（缺私有文件时回落合成 demo 数据） |
| `tune_defense_thresholds.py` | #113 防御参数 scale-independent 化后目标参数已删，仅留方法论参考 |
| `build_dspy_trainset.py` | v1，被 v2 取代（66 样本、symbol 打码等 6 项结构缺陷，从未接入 production） |
| `rl_optimize_prompts.py` | v1（BootstrapFewShot），被 v2 取代，留作历史参考 |

## 与其他目录的关系

- 上游：plugin `run.sh` 调 `scripts/skill.py`（shim）；研究脚本手动跑
- 下游：调用 `openinvest.*` 业务层、`db/` 行情库
