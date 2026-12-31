# CLAUDE.md — openInvest 项目级指引

> 这份文件给 Claude（或任何 AI agent）改代码时看。**核心产品哲学先看完，再动手**。

## 核心产品哲学

openInvest 有三个调用层，每层服务不同对象：

| 层 | 服务对象 | 目的 |
|----|---------|------|
| **MCP**（`src/openinvest/connectors/mcp_server.py`〔console script `openinvest-mcp`；默认 stdio，支持 `--http` streamable-HTTP〕）| **AI agent**（Claude Code / Codex / Hermes / OpenClaw 等）与独立外部前端（如 `openinvest-site`）| 统一能力接入层：高频持仓读写、行情查询、账本记录与委员会流程 |
| **CLI / Skill**（`src/openinvest/cli.py`〔console script `openinvest`；`scripts/skill.py` 只是兼容 shim〕+ `plugin/skills/invest/scripts/run.sh`）| **AI agent / 脚本 / cron**（本地调试、定时任务 `daily_report`、非 MCP 环境）| 跑全链路：查询 + 记账 + 改持仓 + 触发委员会 + 运维 |
| **Web API**（deprecated，`src/openinvest/connectors/web_api/`）| remote hub 模式 | 存量端点服务 INVEST_API_BASE 转发与内部触发；不再新增端点，待 MCP 覆盖 remote 后退役 |

### 关键原则

1. **Agent 必须拥有全部功能**——CLI 不能"只能读不能写"，所有核心能力都要能通过 CLI（以及高频场景通过 MCP）由 agent 完整调用。
2. **本仓库不含前端展示层**——只做核心运行时与协议接口，外部面板（如 `openinvest-site`）通过独立前端直连 MCP。
3. **所有调用层共用底层 service / core**——MCP、CLI 与存量 Web API 同源复用 `PortfolioManager` / `decision_ledger` / `committee_runner`，写操作统一走 `with_portfolio_tx`（fcntl 锁 + atomic write）保证一致性。

### 写代码时

- 加新功能，问自己：**agent 怎么调？** 应补齐 CLI 子命令（`cli.py` / `skill_cmds/`）及对应的高频 MCP 工具（`mcp_server.py`），不要往已废弃的 Web API 加新端点
- CLI 子命令缺写操作时，**优先补 CLI 子命令 / MCP 工具**而不是让 agent 调 web API curl
- 不要在 SKILL.md 写"CLI 只读 / 写操作走 web API"——这是反产品哲学的措辞

## 测试纪律

- **CI 自动跑**（`.github/workflows/ci.yml`）—— pytest 全套 + smoke import + 脱敏字段 grep
- **不要靠 dev 自己想起来跑 pytest**——commit 前 CI 会跑，红就别合
- 加新模块要在 `ci.yml` 的 smoke import 步骤同步加 import 检查

## 公开数据红线

按金融视角 review 决定：

1. 公开 URL（`docs/accuracy_summary.json` / pnl-data 分支 / outperform feed）**绝对不能含** symbol / threshold / verdict 原文 / 任何可反推持仓的字段
2. 命中率统计页 n < 30 不展示具体数字（防小样本被截图误传）
3. README outperform 同时展示 winning + losing 事件（不只 winning，避免 survivorship bias）
4. PATCH executed 必须同步 cash + holdings（账本一致性）。**且必须幂等**——任何"累加语义 + 可重放触发"的账本写入（HTTP 重试 / 邮件轮询 / cron 重跑 / agent 重发 / 双击）必须有原子幂等闸（`state_claim`）或状态机守卫，绝不重复入账。规则 + 全路径审计表见 `docs/wiki/adr/016-ledger-mutation-idempotency.md`。已咬两次（#62 邮件、本轮 PATCH/payday）——加新账本写路径先对照该 ADR。

## 双路径架构（Coordinator vs Direct）

- **Coordinator 路径**：Claude Code 用 `prepare_committee` + spawn 4 subagent。**不需要 DEEPSEEK_API_KEY**
- **Direct 路径**：任意 agent（Gemini / Cursor / 普通脚本）用 `run_committee SYM` 一键 = 后端 DeepSeek 跑 4 角色辩论。**需要 DEEPSEEK_API_KEY**

详见 `docs/wiki/04-execution-paths.md` + `skills/invest/references/two-paths.md`。

## 分层契约（防漂移）

跨 entry 漂移的根因：多个 entry 直接调 core 原语，各自负责"准备参数"，新加参数
时漏 1 处。2026-05-15 wealth_context_view 漂移就是典型 — prompt 层接了 + e2e
测试手动传了，但 daily_report / scripts.skill 没人准备 → 三个月没用到。

### 强制 4 层（2026-05-16 三路径统一架构）

> 2026-06-15：`core/committee_runner.py` 已按职责拆成 `core/runner/` 包（event_brief / loaders / intervention / session / coordinator），`committee_runner.py` 留薄壳 façade re-export 全部符号——`from core.committee_runner import X` 对所有历史 X 仍可用，entry 零改。下面写新位置；旧 façade 路径仍有效。
>
> 2026-06-15（#57）：`core/committee.py` 同款拆成 `core/committee/` 包（agent_io / cio_parse / views / loaders / debate / persist），`__init__.py` 留薄壳 façade re-export 全部历史符号（含下划线名 + 模块常量）——`from core.committee import X` 与 `core.committee.X` 属性访问对所有历史 X 仍可用，entry / service / 测试 / 脚本零改。注意 `run_committee` 在 `debate.py` 命名空间内解析 `_create_agent` / `_persist`，monkeypatch 要钉 `core.committee.debate.*` 而非 façade 属性。

> 2026-06-15：`connectors/web_api/routers/system.py`（#55 漏下的 catch-all）按域拆成 `insights` / `observability` / `verdict_review` / `committee_sessions` / `regime` / `state` 六个 router，装配处 `connectors/web_api/__init__.py` 的 `include_router` 循环同步换成这 6 个模块。所有 @router.get path 逐字不变（含 `/api/regime/{symbol:path}`），/openapi.json paths 零漂移。旧 `system.py` 已删除（全仓无外部 import，纯 router 容器无需保留 façade）。

| 层 | 文件 | 职责 | 禁止 |
|---|---|---|---|
| **Entry** | `src/openinvest/jobs/daily_report.py`, `connectors/web_api/routers/committee.py:_run_committee_task`, `openinvest.cli:cmd_run_committee`（入口 façade，实现在 `src/openinvest/skill_cmds/committee_cmds.py:cmd_run_committee`） | 触发 + 该路径独有的事（cache 检查 / SSE 推送 / 邮件 / Gemini / Dreaming） | ❌ 直接调 `core.committee` 任何函数（必经 `run_committee_session`）|
| **Orchestrator** | `core/runner/session.py:run_committee_session` | **三路径单一可信源**: 解析 symbols + 跨资产 macro 共享 + event_brief 三选一（override/event_ids/multi 召回）+ sentiment 共享 + 并行 dispatch + 聚合返回 | ❌ 邮件 / Gemini / SSE 等 cron/web/skill 特定逻辑 |
| **Service** | `core/runner/session.py:run_committee_for_symbol` | 单资产端到端 prep + 调原语（transcript 落盘实际发生在原语层 `debate.py:_persist`，非本层——issue #179 修表跟代码对齐）| ❌ 跨层直接 IO（必经 PortfolioManager / MemoryStore）|
| **Primitive** | `core/committee/debate.py:run_committee` | 纯函数：prompt 编排 + 4 角色辩论 + LLM 调用 | ❌ 读 user.md / portfolio.md（输入必经参数传入）|

### Shared Input Loaders（单一可信源）

加新的 cross-entry 参数（如 `event_brief`, `sentiment_brief`, `prior_insights`, `intel_bundle`）时**只改 Orchestrator**：

1. `core/runner/session.py:run_committee_session()` 加内部步骤读 loader（或加 `<name>_override` kwarg）
2. `core/runner/loaders.py:load_<name>()` 实现 IO 读取 + graceful 退化空字符串
3. `run_committee_for_symbol` 加 `<name>_override` kwarg，session 一次调好后传进来避免重复
4. `tests/test_committee_contract.py:test_run_committee_session_*` 加 SENTINEL 测试守

**三个 entry 不需要改任何代码** — session 改完三路径自动同步。

### 情报与知识库会话层（`intel.mode`，默认 `kb_and_radar`）

- **单源加载**：Direct（`core/runner/session.py:run_committee_session` / `run_committee_for_symbol`）与 Coordinator（`core/runner/coordinator.py:prepare_committee_brief`）均通过 `core/runner/loaders.py:load_intel_bundle` 获取四角色隔离上下文；默认 `intel.mode = "kb_and_radar"`（支持 `kb_only` / `radar_only` / `none` / `legacy` 消融切换，可经 `openinvest config --set intel.mode ...` 或 `INVEST_INTEL_MODE` 调整）。
- **四角色信息隔离**：`calc/intel_radar.py:filter_for_role` 强制 Macro 仅见 `public_macro` KB 与宏观公开雷达（剥离私库字段）、Quant 仅见当前标的 `public_asset` KB（排除 `kb-lesson`/`kb-accuracy`）与硬事件 `calendar`、Risk 见教训/实证准确率/标的页与风险/异动/日历雷达、CIO 综合全部合资格切片与带 `assessed_relevance_not_a_trade_instruction` 标记的私库交叉打分。
- **合规与前视红线**：KB 导出/检索严格受 `Eligibility` 与顾问模式（`INVEST_ADVISORY_MODE=1` 屏蔽 `private_portfolio`）门控；回测通过 `scripts/backtest_committee.py` 强制 `as_of <= decision_date`、`backtest_cutoff <= 2024-06-30` 及 `use_qmd=False`。

### 机器强制（不靠记忆）

- **`uv run lint-imports`**（CI 跑）：禁止 `jobs/` / `connectors/` / `scripts/` 直接 `from core.committee import ...`，必须走 `committee_runner`。例外只剩 `scripts.backtest_committee`（研究脚本，与 production 不共享 service layer）
- **`uv run pytest tests/test_committee_contract.py`**：SENTINEL 契约测试守 session 内部 event/macro/sentiment 真的注入 run_committee
- 想绕过 → CI 红 → 别合

### 漂移历史

| 时间 | 漂移 | 根因 | 防御 |
|---|---|---|---|
| 2026-05-15 | wealth_context_view 三个月没进 production | entry 各自 prep, 漏一处 | import-linter + contract test 上线 |
| 2026-05-16 | daily_report cron 路径 event_brief 全漏（4 处）：run_macro_view / run_committee for-loop / Gemini prompt 均未注入 event_brief；Gemini prompt 也未注入 wealth_view | daily_report 直调原语，Gemini prompt 是硬编码 f-string，resolve_event_brief_multi 虽已存在但 cron 路径没调用 | resolve_event_brief_multi 调用注入 macro + committee；Gemini prompt 抽 build_gemini_prompt() 纯函数接 wealth_view/event_brief；4 处 SENTINEL 契约测试上线 |
| 2026-05-16 | 三路径（Skill/Web/Cron）各自手搓 multi-asset orchestrator，3 个月连续 4 次跨 entry 参数漂移事故。**根治**: 抽 `run_committee_session` 作为三路径单一可信源；service layer `run_committee_for_symbol` 同时漏接 prior_insights（Web/GUI 永远看不到 Dreaming） | 缺少统一 orchestrator，每个 entry 自己重建 macro 共享 / event multi 召回 / wealth view 注入 | run_committee_session(symbols=, ...) 主入口；run_committee_for_symbol 加 portfolio_summary_override + prior_insights_override + wealth_context_view override kwargs；3 个 entry 全部改走 session；旧 entry-specific contract test 删除，统一 session 契约守 |
| 2026-10-14 | Coordinator 路径（`prepare_committee_brief`）事件层全漏：`load_sentiment_brief()` 不传 event_brief（无 EVENT_STANCE 行）、brief 里没有 event_brief 给 Macro；同标的 cron/Direct 的最强论据来自事件层，Coordinator 永远看不到 | Coordinator 不走 session，`prepare_committee_brief` 自己 prep，event 召回只在 session 里 | 改调同源 `resolve_event_brief_multi([SYM])` + `loaders.append_event_stance_line`（session 也改用它），brief 暴露 `event_brief`，protocol 指导粘进 Macro；`tests/test_prepare_committee.py` SENTINEL 守 |

新增漂移事故 → 在这表加一行 + 加新 contract test。

---

## 发版（release-please）

**4 条独立版本线，靠 commit 改的路径自动分流**：

| Component | Tag 格式 | 控制文件 | 触发路径 |
|---|---|---|---|
| 后端 | `v0.1.x` | `pyproject.toml` `version` | 改 `core/` / `capabilities/` / `jobs/` / `connectors/` / `services/` / `scripts/` 等根目录代码（`plugin/` / `skills/` 已 exclude-paths 排除） |
| invest skill | `invest-skill-v0.9.x` | `plugin/skills/invest/SKILL.md` `version:` | 改 `plugin/skills/invest/**` |
| invest-setup skill | `invest-setup-skill-v0.1.x` | `plugin/skills/invest-setup/SKILL.md` `version:` | 改 `plugin/skills/invest-setup/**` |
| invest-backup skill | `invest-backup-skill-v0.1.x` | `plugin/skills/invest-backup/SKILL.md` `version:` | 改 `plugin/skills/invest-backup/**` |

注意：`skills/invest*` 是指向 `plugin/skills/*` 的符号链接（顶层便捷入口）；release-please
按**真实路径** `plugin/skills/...` 分流，改文件时两条路径等价，但配置引用要写真实路径。

**改代码时不需要做任何事**——`release-please.yml` 监听 `main` push，自动开 Release PR、生成 `CHANGELOG.md`、merge 后打 tag。invest-skill 发版会同 run 自动 publish 到 ClawHub（skill + bundle-plugin 双条目，`scripts/publish_clawhub.sh`）。**main 头的 `ci.yml` 不绿就整轮不合并、不发版**（workflow 首步最多等 20 分钟，红/超时直接 fail；门检后 main 又进了人类 commit 则本轮不合并，PyPI 只从 release tag 的 sha 构建）——CI 红了先修 main，修绿后下一次 push 或每日 cron 自动接上。例外：ClawHub 那步在 tag 已打之后若发现 main 又进了人类 commit 会直接 fail 且不会自动重试（下一轮 paths_released 里不再有这个版本）——看到这条红就手动跑 `scripts/publish_clawhub.sh` 补发。

### 唯一要守的纪律：commit message 严格 conventional commits

| 想要 | commit 怎么写 | bump |
|---|---|---|
| 新功能 → minor bump | `feat(scope): ...` | 0.1.0 → 0.2.0 |
| Bug fix → patch bump | `fix(scope): ...` | 0.1.0 → 0.1.1 |
| 破坏性变更 → major | `feat(scope)!: ...` 或 footer 加 `BREAKING CHANGE:` | 0.1.0 → 1.0.0 |
| 不进 CHANGELOG | `chore:` / `test:` / `ci:` / `build:` | 不 bump |
| 进 CHANGELOG 但不 bump | `docs:` / `refactor:` / `perf:` | 取决于类型 |

**误用 `feat:` 写琐碎改动 = 假版本跳跃**。fix 一个 typo 别 `feat:`。

### 一次 commit 跨组件（推荐拆开）

`feat(skill+web-api): ...` 这种 commit 触摸了 `skills/invest/` 和 `connectors/`——会同时触发 invest-skill 和后端两个 Release PR，但 CHANGELOG 文案是同一条。**推荐拆成两个 commit**，scope 清晰，CHANGELOG 也清晰。

### SKILL.md 的 version 字段是 release-please 管的

不要手改 `skills/invest/SKILL.md` 第 3 行的 `version: 0.9.0 # x-release-please-version`——release-please 靠那个注释锚定位置，merge Release PR 时会自动同步。手改了下次发版会被覆盖。`plugin/.codex-plugin/plugin.json` 的 `version` 同理，挂在 invest-skill 版本线的 extra-files 上随 SKILL.md 一起 bump。`plugin/.claude-plugin/plugin.json` **故意不写 `version`**：Claude Code 对 marketplace 里相对路径的插件不写 version 时按 commit SHA 计版本，每个 commit 都能推到用户；写死反而把 invest-setup / invest-backup / `.mcp.json` 的改动冻在用户缓存里（两条都由 `tests/test_plugin_manifest_version.py` 守着）。

### 第一次发版会怎样

`main` 第一次 push 后，release-please 会扫所有历史 commit，开 3 个巨大的 Release PR（CHANGELOG 含全部历史 `feat`/`fix`）。可以在 PR 里手动编辑 `CHANGELOG.md` 截到合理起点再 merge。或者先 `bootstrap-sha: <current-main-HEAD>` 跳过历史——见 [release-please 文档](https://github.com/googleapis/release-please/blob/main/docs/manifest-releaser.md#bootstrapping)。

---

## 关键文件速查

> 2026-07-04（issue #133 PyPI 路线）：全部后端包物理挪到 `src/openinvest/`（`openinvest.*`
> 命名空间，hatchling 打包，console scripts `openinvest` / `openinvest-mcp`）。数据目录
> （memory/ db/ docs/ static/ logs/）留在仓库根，代码统一经 `openinvest.paths.INVEST_ROOT`
> 解析（INVEST_HOME env > 仓库标记探测 > cwd）——**新代码禁止再用 `__file__` 相对路径
> 找数据目录**（#55 拆 routers 时这么干过，task store 静默漂进 web_api/memory/）。
> 旧入口留 shim：`scripts/skill.py`、`python -m connectors.mcp_server`、
> `uvicorn connectors.web_api:app` 仍可用（shim 只在 git clone 形态存在，不进 wheel）。
> lint-imports 必须带 `--no-cache`（grimp 缓存对 src/ editable 布局丢函数级 import 边）。

```
skills/invest/SKILL.md             agent 触发指引（写"agent 怎么用"，不是"用户怎么用"）
src/openinvest/cli.py              CLI 入口（console script `openinvest`；旧 scripts/skill.py 是兼容 shim）
src/openinvest/skill_cmds/         skill 各 cmd 实现子包（_helpers/analysis/committee/portfolio/lifecycle/config/intel_cmds）
src/openinvest/connectors/web_api/ FastAPI 端点包（**deprecated**，只服务 remote hub 模式）；不再新增端点
src/openinvest/connectors/mcp_server.py  MCP adapter（工具集以 `tests/test_mcp_server.py` 快照为准；stdio 默认 / `--http` remote streamable-HTTP，console script `openinvest-mcp`）
src/openinvest/core/portfolio_manager.py 持仓 façade，with_portfolio_tx fcntl 锁
src/openinvest/calc/               计算层 T0（纯计算，域中立；禁 IO，机器强制见 ADR-026；含 `intel_radar.py` 四角色隔离与交叉打分；旧路径留 façade）
src/openinvest/services/kb_export.py     OKF 知识库 Wiki（`memory/kb/`）编译器 + `@tobilu/qmd` 混合检索与确定性回测 fallback
src/openinvest/services/radar_adapter.py TrendRadar 只读 SQLite + `memory/kb/calendar.yml` 适配与私库交叉打分
src/openinvest/jobs/kb_sync.py     每日定时编译 `memory/kb/` + 校验 + `qmd` 索引同步（替代默认停用的 `event_watch`）
src/openinvest/core/committee/     委员会编排（包：agent_io/cio_parse/views/loaders/debate/persist + __init__ façade）
src/openinvest/core/decision_ledger.py   决策账本读时 join（issue #133 Decision 9）
src/openinvest/db/trades_db.py     内部账本 SQLite WAL（不连真实支付；数据文件在仓库根 db/）
src/openinvest/paths.py            INVEST_ROOT 数据目录单一可信源
docs/wiki/                 完整文档
docs/wiki/adr/             关键决策记录（v1 退场 / daily_report 拆 / 双路径）
```
