---
type: reference
title: Memory 目录布局 (OpenClaw-style)
tags: [memory, portfolio, schema, dreaming, concurrency]
intent: 记忆目录布局与数据模型
schema_source:
  - src/openinvest/core/memory_store.py:MemoryStore
  - src/openinvest/core/portfolio_manager.py:PortfolioManager
documents:
  endpoints:
    - GET /api/committee_sessions
    - GET /api/llm/usage
    - GET /api/committee/live/{task_id}
  config_keys: []
  symbols:
    - MemoryStore
    - PortfolioManager
---

# Memory 目录布局 (OpenClaw-style)

仿 [OpenClaw 2026.4.9](https://github.com/openclaw/openclaw) 的 Markdown + frontmatter 持久化设计。
Memory 整个目录 git-ignored（含个人资产、工资、交易历史），新部署需自己跑迁移脚本生成。

## 目录结构

```
memory/
├── MEMORY.md                  # 索引文件（人类 + agent 都读）
├── DREAMS.md                  # Dreaming 写出的叙事性梦日记（P3 后启用）
├── user.md                    # 用户身份 / 风险偏好 / 月薪月支
├── strategy.md                # 投资策略 / target_assets 数组
├── portfolio.md               # 当前持仓（v2 schema：cash dict + holdings list）
├── portfolio_history.jsonl    # 交易流水 (append-only)
├── llm_usage.jsonl            # LLM 调用 telemetry（v3 透明化）
├── insights/                  # Deep Sleep 通过阈值门的长期洞察
│   └── *.md
├── daily/                     # 每日委员会决议（v3 多资产 = 多文件）
│   └── YYYY-MM-DD/<SYMBOL>.md
├── .committee/                # 委员会异步任务状态（task_id → status.json）
│   └── <task_id>/
├── .runs/                     # （预留）run/session 数据模型
├── .dreams/                   # Dreaming 子系统私有
│   ├── short-term-recall.json # Light Sleep 摄入信号
│   ├── candidates.json        # REM Sleep 候选模式
│   ├── confidence_lookup.json # verdict_review 每日写：裁决旁展示的同类决议查表（live + 前瞻纸面舰队，每格记 n_live/n_fleet）
│   ├── verdict_neutrality.json # verdict_review 每日写：裁决分布 vs 市场实际方向分布的聚合 + 一句人话（日报「裁决中性度」一行读它）
│   └── events.jsonl           # 三阶段审计日志
└── .state/                    # 简单 KV (已处理邮件 ID 等)
    └── processed_emails.json
```

## user.md 的账户约束

委员会从 frontmatter 的 `future_cash_need` 和 `loss_budget` 读取用户明确声明的用款需求与损失预算。每项的 `scope` 记录适用资产、用途或明确日期范围。以下为字段格式示例。

```yaml
future_cash_need:
  status: explicitly_absent
  scope: 2026-12-01 至 2026-12-15 的计划提款
loss_budget:
  status: reported
  scope: 2026 年 12 月的新增投资
  value: 0
  currency: CNY
```

上述声明只覆盖各自的范围。明确报告的零金额产生 `verified_zero`。省略字段或提供 null 产生 `unknown`。账户截图、市场流动性、风险偏好和模型压力情景均不能替代用户声明。委员会用 `source_ref` 标识字段及其内容，并保留文件记录的可见时间。

## portfolio.md 文件格式（v2，2026-05+）

```markdown
---
name: portfolio
type: portfolio
schema_version: 2
updated: 2026-05-06T18:03:15+08:00
cash:
  CNY: 50000.00
  AUD: 1000.00
  USD: 0.00
holdings:
  - symbol: NDQ.AX
    kind: etf
    units: 50
    unit_label: 股
    avg_cost: 38.50
    cost_currency: AUD
    channel: CommSec
    display_name: BetaShares Nasdaq 100 ETF
    proxy_kind: direct
  - symbol: GC=F
    kind: metal
    units: 30.5
    unit_label: 克
    avg_cost: 750.00
    cost_currency: CNY
    channel: 浙商积存金
    display_name: 伦敦金 (浙商积存金)
    yfinance_proxy: GC=F
    proxy_kind: gold_cny_per_gram
    sell_fee_pct: 0.0038
---

# 当前持仓
- CNY 现金: ¥50,000 / AUD 现金: $1,000
- NDQ.AX: 50 股 @ A$38.50 (CommSec)
- 黄金: 30.5 g @ ¥750.00/g (浙商积存金)
```

- **frontmatter**：结构化数据的 source of truth（代码读写）
- **body**：自然语言版本（agent 直接看，每次写入由模板重新渲染）

### v2 schema 核心设计

| 字段 | 类型 | 含义 |
|------|------|------|
| `cash` | `dict[str, float]` | 多币种现金（CNY / AUD / USD / ...）|
| `holdings` | `list[dict]` | 任意 yfinance symbol 的持仓 |
| `holdings[].symbol` | str | yfinance ticker（NDQ.AX / GC=F / AAPL）|
| `holdings[].kind` | str | etf / stock / metal / crypto / bond / fund / other |
| `holdings[].units` | float | 持仓数量（unit_label 单位）|
| `holdings[].unit_label` | str | 股 / 克 / oz / 个 |
| `holdings[].avg_cost` | float | 加权均价 |
| `holdings[].cost_currency` | str | 均价币种 |
| `holdings[].channel` | str | 渠道（CommSec / 浙商积存金）|
| `holdings[].yfinance_proxy` | str? | 行情代理（如黄金用 GC=F + USDCNY 反推）|
| `holdings[].is_tracking_only` | bool? | 仅追踪不计 PnL |

### v1 → v2 迁移

旧 v1 schema（`cash_cny` / `aud_cash` / `ndq_shares` / `gold_grams` 扁平字段）依然能跑：
`PortfolioManager` 在 read-time 自动 fallback，写入时清理旧字段并标记 `schema_version: 2`。

## 类型分类

| type | 含义 | 更新频率 | 例子 |
|------|------|---------|------|
| `user` | 用户身份与偏好 | 几乎不变 | `user.md` |
| `strategy` | 投资策略配置 | 偶尔（CLI / MCP 调） | `strategy.md` |
| `portfolio` | 当前持仓 | 高频（每次交易后） | `portfolio.md` |
| `log` | 日志 | append-only | `daily/<date>/<symbol>.md`, `*.jsonl` |
| `insight` | 长期洞察 | Deep Sleep 写入 | `insights/*.md` |
| `committee` | 委员会任务状态 | 异步任务期间高频 | `.committee/<task_id>/status.json` |

## 初始化

```bash
# 从旧 user_profile.json 迁移（兼容 v0.1 用户）
uv run python scripts/migrate_profile.py

# v1 portfolio.md → v2 (cash dict + holdings list)
uv run python scripts/migrate_portfolio_to_holdings.py

# 导入黄金交易历史（按需；读 git-ignored 私有文件，缺失时用合成 demo 数据）
uv run python scripts/archive/import_gold_trades.py

# 手动导入 CommSec 邮件成交（替代旧 cron 自动模式，2026-05+）
uv run python scripts/import_commsec.py --lookback 30 --apply
```

## 手工快照与恢复

在 hub 上使用 `python -m scripts.snapshot` 导出或恢复前，先停止所有账本写入。
保留原始账本，使用 `--force` 覆盖前另做独立备份。恢复仅接受可信的 v2 快照，
其中必须有 `memory/portfolio.md`、`memory/portfolio_history.jsonl`（可为空）和已初始化的 `db/trades.db`。
v1 缺少可核验的流水，恢复工具会拒绝，请从原始账本重新生成 v2。

若恢复中断，保持停写，保留目标目录及残留的 `.openinvest-restore-*` 目录。
人工核对两处文件，必要时用原件或独立备份重建。确认持仓与流水一致后再恢复写入，切勿直接重试覆盖。

## 并发安全

`core.memory_store.MemoryStore` 用 `fcntl.LOCK_EX` 文件锁保证：
- 同进程多线程（agent ThreadPool）安全
- 跨进程（scheduler runner + CLI / MCP server / invest-web 同时跑）也安全

`PortfolioManager.with_portfolio_tx()` 在锁内提供 RMW（read-modify-write）闭包：
所有写操作（deposit / gold_buy / gold_sell / record_external_trade）必须走它，
异常时整个 tx 回滚不落盘。

## Dreaming 整合

`jobs/dreaming.py` 每天 03:00 跑三阶段（实际实现见 `jobs/dreaming.py`）：

1. **Light Sleep** — 读 `memory/.dreams/verdict_review.jsonl`（委员会 verdict + 事后行情，由 `jobs/verdict_review.py` 产），每条补决议日 regime → `.dreams/short-term-recall.json`。**2026-05-26 换源**：从学"用户成交"改成学"委员会自己的 verdict vs 实际盘"（交易量小学不到东西）
2. **REM Sleep** — 按 `(asset, verdict, regime)` 聚合事后命中率；HOLD 用波动率感知阈值 + 机会成本方向区分（踏空 vs 躲跌）→ `.dreams/candidates.json`
3. **Deep Sleep** — 阈值门 `score≥0.8 / count≥3` 通过的 → 写 `insights/*.md` + 更新 `MEMORY.md` 索引

> 完整设计见 [docs/wiki/03-dreaming.md](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/03-dreaming.md)。改源/阈值/窗口请同步更新该文档，避免脱节。

详见 [OpenClaw Dreaming Guide](https://dev.to/czmilo/openclaw-dreaming-guide-2026-background-memory-consolidation-for-ai-agents-585e)。

## v3 透明化产物（2026-05）

每次委员会跑会落盘到：

| 文件 | 内容 | 端点 |
|------|------|------|
| `daily/<date>/<symbol>.md` | 完整 4 角色 transcript + CIO verdict | `/api/committee_sessions` |
| `llm_usage.jsonl` | 每次 LLM 调用的 token / latency / cost | `/api/llm/usage` |
| `.committee/<task_id>/tool_calls.jsonl` | agent 调 tool 的 audit trail | `/api/agents/run/{run_id}/tool_calls` |
| `.committee/<task_id>/status.json` | 异步任务 progress（SSE 推送源）| `/api/committee/live/{task_id}` |

## 知识库 Wiki 与热点雷达（`memory/kb/` + TrendRadar）

自 2026-12 起，`intel.mode` 默认切换为 `kb_and_radar`，以结构化 OKF Markdown Wiki 作为可编译/可审计的唯一事实源，配合外部 `@tobilu/qmd` 混合检索与 `TrendRadar` 只读 SQLite：

```
memory/kb/
├── INDEX.md              # 原子生成的知识库索引
├── LOG.md                # 编译与入库追加日志
├── calendar.yml          # 可选财报/宏观硬事件日历
├── tickers/*.md          # 标的策略、近期委员会决议与已核验洞察（kb-ticker）
├── accuracy/*.md         # 经 Eligibility 门控的实证准确率汇总（kb-accuracy，n<30 显式警告）
├── lessons/*.md          # 确定性规则拦截与反事实教训（kb-lesson）
├── reports/*.md          # 人工/Agent 录入的研报与标的分析笔记（kb-report）
└── themes/*.md           # 宏观/行业主题页面（kb-theme）
```

- **每日自动编译与索引**：`src/openinvest/jobs/kb_sync.py`（`03:15 Asia/Shanghai`）调用 `export_kb()` → `lint_kb()` → `sync_qmd_index()`，并通过 `openinvest kb {export,sync,search,ingest,lint}` 与 MCP 工具（`kb_search`、`kb_ingest_note`）对 Agent 暴露。
- **热点情报源（TrendRadar）**：openInvest 通过 `src/openinvest/services/radar_adapter.py` 以只读模式挂载外部 `TrendRadar` 的 SQLite 数据库（由 `INVEST_INTEL_TRENDRADAR_PATH` / `intel.trendradar_path` 指定），执行去重聚类、时间衰减与私库交叉打分（`openinvest radar {brief,status}` / MCP `radar_brief`），不再依赖旧 `event_watch` 轮询写入 `events.db`。
- **前视与角色隔离契约**：每篇 OKF 页面均携带 `visibility`（`public_macro` / `public_asset` / `private_portfolio`）、`published_at`、`acquired_at`、`compiled_at` 与 `decay_half_life_days`；委员会各角色通过 `calc/intel_radar.py:filter_for_role` 获取严格隔离的上下文切片，回测强制锁定 `as_of <= 2024-06-30` 且禁用 `qmd` 外部进程。
