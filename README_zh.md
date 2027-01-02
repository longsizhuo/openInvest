<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="plugin/assets/icon-dark.png">
  <img width="120" height="120" alt="OpenInvest 圆桌雪鸮" src="plugin/assets/icon.png">
</picture>

# openInvest

**面向 AI Agent 的投资决策引擎——托管 MCP 1 分钟 OAuth 接入，强制信息隔离、多轮交叉质询，并保留完整可审计的决策记录。**

[![Python](https://img.shields.io/badge/Python-3.13+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Agents](https://img.shields.io/badge/Agents-Claude%20Code%20%7C%20Codex%20%7C%20Hermes%20%7C%20OpenClaw-informational)](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/20-agent-usage-tutorial.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/longsizhuo/openInvest?style=social)](https://github.com/longsizhuo/openInvest)
[![Glama MCP server](https://glama.ai/mcp/servers/longsizhuo/openInvest/badges/score.svg)](https://glama.ai/mcp/servers/longsizhuo/openInvest)

[官方网站](https://openinvest.involutionhell.com/) · [架构 Wiki](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/README.md) · [文档仓库](https://github.com/longsizhuo/openInvest-docs) · [快速上手](docs/QUICK_START.md) · [English](README.md)

</div>

---

openInvest 旨在赋能 Claude Code、Codex、Hermes、OpenClaw 等个人 Agent，而不是取代它们。对话交互、长期记忆与个人上下文由你的 Agent 负责；openInvest 专注于提供可验证的投资委员会、长周期回测与基于 Git 的决策审计追踪。

---

## 快速开始 — 托管 MCP（推荐）

无需本地安装 Python、`uv` 或配置 API Key。通过 **Streamable HTTP** 添加端点并用 Google / GitHub 1 分钟完成 OAuth 登录，即可在多端共享个人账本与决策审计记录：

```text
https://openinvest.involutionhell.com/mcp
```

**1. 在你的 AI 客户端中添加端点**

```bash
# Claude Code（添加后执行 /mcp 完成 OAuth 登录）
claude mcp add --transport http openinvest https://openinvest.involutionhell.com/mcp

# Codex（按浏览器提示完成 OAuth 授权）
codex mcp add openinvest --url https://openinvest.involutionhell.com/mcp

# Cline CLI（仅新连接使用）
cline mcp add openinvest https://openinvest.involutionhell.com/mcp --transport http --yes
```

[Cline](https://docs.cline.bot/mcp/mcp-overview) 用户可以保留已有的 openInvest 连接。首次接入可用上面的命令，或在
**Remote Servers** 中选择 **Streamable HTTP**，填入同一网址。
添加服务后，运行 `cline mcp`，选择该服务并按提示在浏览器完成 OAuth 授权。
若授权失败，请在已有连接上重新授权。

只读验证时，让 Cline 只调用 `doctor` 并停止。返回 `ready` 表示账本已初始化。
返回 `needs_setup` 表示连接正常，账本尚未初始化。

<details>
<summary>Cursor、ChatGPT、Hermes 及 Bearer Token 客户端配置</summary>

**Cursor / 通用 Streamable HTTP MCP JSON**

```json
{
  "mcpServers": {
    "openinvest": {
      "url": "https://openinvest.involutionhell.com/mcp"
    }
  }
}
```

**Hermes（`config.yaml`）**

```yaml
mcp_servers:
  openinvest:
    url: https://openinvest.involutionhell.com/mcp
    auth: oauth
```

**ChatGPT** — 在 ChatGPT Plugins 中选择 **Add → Add custom MCP server**，填入 `https://openinvest.involutionhell.com/mcp`，选择 **OAuth** 并完成授权。

不支持 OAuth 的客户端可在[账户设置](https://openinvest.involutionhell.com/account/?view=settings)生成个人访问令牌（Personal Access Token）。完整客户端指南见[托管 MCP 接入教程](https://openinvest.involutionhell.com/docs/zh/hosted-mcp)。

</details>

**2. OAuth 登录并初始化账本**

1. 打开[连接 MCP](https://openinvest.involutionhell.com/connect/)用 Google 或 GitHub 登录（或在客户端拉起浏览器时直接完成 OAuth 授权）。
2. 在对话里直接发送第一句指令：
   > 检查 openInvest 的初始化状态；如果需要新建账本，请先问我使用什么基准币种。

推理由你的 Agent 完成，服务端负责持久保存个人账本与决策审计记录。数据保留、删除与研究记录开关可在[账户设置](https://openinvest.involutionhell.com/account/?view=settings)与[隐私政策](https://openinvest.involutionhell.com/docs/zh/privacy)中随时管理。

<details>
<summary>进阶：本地自托管与 GitHub Actions（仅适合需要完全离线部署的开发者）</summary>

**本地插件或 stdio MCP**

```bash
# Claude Code
/plugin marketplace add longsizhuo/openInvest
/plugin install invest@openinvest

# Codex
codex plugin marketplace add longsizhuo/openInvest
codex plugin add invest@openinvest

# Hermes
hermes plugins install openinvest --enable

# OpenClaw
openclaw plugins install clawhub:@longsizhuo/openinvest

# Claude Code 本地 stdio MCP
claude mcp add --env INVEST_HOME="$HOME/openInvest" --transport stdio openinvest -- uvx --from openinvest openinvest-mcp
```

OpenClaw 安装命令中的 `@longsizhuo/` 指定了插件包。省略前缀可能选中同名独立技能。插件包包含托管 MCP 配置，请核对发布者和[所需权限](https://docs.openclaw.ai/cli/plugins/install)后再决定是否授权，并保留已有的本地连接。

完整自托管部署及 LLM 配置（默认 DeepSeek，支持任意 OpenAI 兼容接口）见 [docs/QUICK_START.md](docs/QUICK_START.md) 与 [docs/wiki/22-configuration.md](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/22-configuration.md)。

**Serverless 自托管（GitHub Actions）**

将本仓库 Fork 为 **Private**（工作流会将持仓与决议提交回仓库，**设为 Public 会泄露财务隐私**）。在本地初始化 `memory/` 并推送（`git add -f memory/`），在仓库 Secrets 中配置 `LLM_API_KEY`（或 `DEEPSEEK_API_KEY`）、`EMAIL_SENDER`、`EMAIL_PASSWORD` 和 `DIGEST_EMAIL_TO`，然后启用 `daily-report` 工作流即可（默认每天北京时间 10:00 自动运行）。

</details>

### 接入方式对比：CLI vs 本地 MCP vs Hosted MCP

> **为什么推荐 Hosted MCP？**
> - **多端、多 Agent 共享同一份账本**：同时连上 Claude Code、Codex、Cursor、ChatGPT 或桌面/网页端，所有 Agent 实时读写同一份持仓、流水与决策审计，无需手动同步本地文件。
> - **零部署、免自托管数据**：不用自己装 Python 环境、管数据库或配定时备份，账本隔离持久化在托管卷并自动定时备份到 R2。
> - **开箱即用的服务端增强**：内置 OAuth 2.1 一键登录与网页控制台（可随时吊销任意客户端）、服务端收盘后自动预热的 Chronos-Bolt 只读风险区间，且直接复用你客户端自带的 AI 推理，无需额外配置 LLM API Key。

| 能力类别 | CLI | 本地 MCP | Hosted MCP | 说明 |
| --- | :---: | :---: | :---: | --- |
| 多端 / 多 Agent 共享同一账本（免自托管 & 自动备份） | ❌ | ❌ | ✅ | Hosted MCP 独有：多工具/多设备无缝共用同一账本 |
| 零本地安装 / OAuth 2.1 一键登录 / 网页控制台 | ❌ | ❌ | ✅ | Google / GitHub 登录，支持 PAT 与一键断开客户端 |
| 账本初始化与策略配置（`setup_ledger` / `set_allocations` / `track_asset`） | ✅ | ✅ | ✅ | Hosted 可在网页 `/connect/` 或对话内 `setup_ledger` 建账 |
| 日常记账与资金流水（买卖、出入金、分红、费用、拆股、基金单） | ✅ | ✅ | ✅ | Hosted 写操作带幂等键保护，防止重试重复入账 |
| 持仓总览、行情、推演、纪律与再平衡（`status` / `what_if` / `rebalance_plan`） | ✅ | ✅ | ✅ | 全端一致的确定性计算引擎 |
| 新手一步行动方案 & 行为阿尔法成绩单（`user_action_plan` / `user_alpha_scoreboard`） | ✅ | ✅ | ✅ | 自动附带仓位偏离与只读风险区间 |
| 四阶段投委会与事实核查（`prepare_committee` + `submit_committee`） | ✅ | ✅ | ✅ | Hosted 复用你的 Agent 推理，免配额外 LLM Key |
| Chronos-Bolt 只读风险区间（自动无感附带） | ✅ | ✅ | ✅ | Hosted 由服务端收盘后自动预热，客户端零 PyTorch 依赖 |
| 账户绩效统计、持仓相关性与紧凑摘要（`performance` / `correlate` / `portfolio_brief`） | ✅ | ✅ | ✅ | 纯只读：收益率/回撤、相关性矩阵与一跳全局摘要 |
| 批量导入外部历史持仓与流水（`import_holdings`） | ✅ | ✅ | ✅ | 支持粘贴 CSV / 结构化账单批量迁移，默认 `dry_run` 预览 |
| 误录持仓强制删除（`delete_holding`） | ✅ | ✅ | ✅ | 强制 `confirm=true` 才删除，带审计留痕与幂等保护 |
| 新闻采集与本地 FinBERT 情绪打分（`collect_news` / `ingest_event`） | ✅ | ✅ | ❌ | Hosted 暂不开放自建新闻源（规划中：公共新闻池） |
| 研究包发布与本地预览（`research_bundle publish/preview`） | ✅ | ❌ | ❌ | MCP 仅支持消费研究包引用（Hosted 提供 `cache_research_bundle`） |
| 模拟盘 / IBKR 自动执行（`autopilot_daily` / `ibkr_autopilot`） | ✅ | ❌ | ❌ | Hosted MCP 定位纯决策支持，不托管券商密钥或代客下单 |
| 系统运维、配置修改与后台调度（`config` / `maintenance` / `service`） | ✅ | ❌ | ❌ | 属于宿主机/机房运维职责，Hosted 由服务端统一管理 |

---

## 系统架构

openInvest 不在单个 Prompt 里模拟多角色对话，而是在 `core/committee/` 层通过四个独立 LLM 阶段强制实施**信息隔离契约**：

```
                [ 宏观数据注入 ]
                       │
             ▼ 1. 宏观基调对齐
         ┌──────────────────────────┐
         │    Macro Strategist      │ (VIX / 利率利差 / 汇率)
         └─────────────┬────────────┘
                       │
             ▼ 2. 并行隔离分析
         ┌─────────────┴────────────┐
         ▼                          ▼
 ┌──────────────────┐      ┌──────────────────┐
 │  Quant Analyst   │      │   Risk Officer   │
 │ (RSI / 动量指标) │      │ (集中度 / 敞口)  │
 │ 🛑 不知晓持仓     │      │ 🛑 不知晓技术面   │
 └────────┬─────────┘      └────────┬─────────┘
          └────────────┬────────────┘
                       ▼
             3. Round 2 交叉质询
                       ▼
 ┌────────────────────────────────────────────┐
 │         Chief Investment Officer (CIO)     │
 └─────────────────────┬──────────────────────┘
                       ▼
       [ BUY / ACCUMULATE / HOLD / TRIM / SELL ]
```

- **严格信息隔离**：量化分析师无法看到持仓（避免损失厌恶偏差），风控官无法看到技术指标；双方在第二轮互相审阅第一轮报告并质询，最后由 CIO 输出结构化决议。
- **可选自动交易执行**：默认关闭，支持按既定规则自动记账的模拟盘执行（[Paper Autopilot](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/23-paper-autopilot.md)）以及带代码硬闸兜底的盈透实盘/模拟限价单执行（[IBKR Autopilot](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/24-ibkr-autopilot.md)）。
- **Markdown 即数据库**：所有状态以 YAML Frontmatter + Markdown 存储，通过 `fcntl.flock` 原子写入，原生依托 Git 形成不可篡改的审计流。
- **Dreaming 记忆固化**：每日夜间复盘历史决策与实际市场表现，提炼长期经验，防止长周期上下文漂移。
- **架构决策记录（ADR）**：关键设计取舍（包括否决早期方案的 [ADR-007](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/007-few-shot-retirement.md) 与 [ADR-009](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/009-no-ta-style-analyst-agents.md)）均记录在 [docs/wiki/adr/](https://github.com/longsizhuo/openInvest-docs/tree/main/wiki/adr/)。

---

## 实盘表现与实证审计

<div align="center">
  <img src="https://raw.githubusercontent.com/longsizhuo/openInvest/pnl-data/docs/pnl_chart.svg" alt="PnL chart" width="100%"/>
  <sub>作者生产账户 30 天时间加权收益与 4 类共 8 条基准的对照（由 <a href="https://github.com/longsizhuo/openInvest/tree/pnl-data">pnl-data 分支</a>定时更新）。公开图表不含任何持仓与数量；自托管部署后将自动绘制你自己的账本曲线。</sub>
</div>

<br/>

**诚实定位**：openInvest 是**决策审计与纪律约束工具**，而非预测超额收益的黑盒。
- **决议命中率审计**（[docs/verdict_accuracy.md](docs/verdict_accuracy.md)）：剔除 `HOLD` 后，方向性决议命中率为 **42.2%**（n=56）；`HOLD` 占比 **56%**。系统的核心价值在于保持纪律与低换手，而非方向预测。
- **信号证伪实验**（[experiments/signal-eval/README.md](experiments/signal-eval/README.md)）：对横截面特征、多变量 GBM 及多类择时信号族进行的预注册统计检验（Newey-West HAC、Holm 校正、Deflated Sharpe Ratio）显示，扣除成本后**无一通过显著性检验**。详见 [ADR-022](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/022-backtest-memory-contamination-and-holdout-discipline.md) 与 [ADR-023](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/023-honest-positioning-not-alpha.md)。

---

## 声明与回测限制

- **非投资建议**：本系统输出的备忘录仅基于确定性数据的模拟推理，不构成任何资产配置或投资建议。
- **回测前视偏差防护**：`scripts/backtest_runner.py` 默认拒绝 `decision_date > 2024-06-30` 的回测请求（需显式传入 `--allow-lookahead` 才会放行），以避免主流大模型在 2024 年中之后的预训练记忆污染回测结果。

---

## 致谢

- **Jawz**、**Tencent Cloud**：感谢对 openInvest 持续发展的支持。
- [Jawz](https://jawz.ai/) 提供可选宏观分类。设置 `OPENINVEST_JAWZ_ENABLED=1` 后，`live_prices` 和两种委员会路径按 UTC 日共享摘要。指定日期重算的资料不参与回测。
- [Equibles](https://equibles.com)：可选数据源，提供 A 股 / 港股财报及 Yahoo Finance 缺失时的日线补全（配置 `EQUIBLES_API_KEY` 启用）。
- [Xiaomi MiMo](https://mimo.mi.com/)：感谢 MiMo 量化实验室提供高性能推理算力赞助（支持 `mimo-v2.5-pro` 长周期回测）。
- [OpenClaw Dreaming Guide](https://dev.to/czmilo/openclaw-dreaming-guide-2026-background-memory-consolidation-for-ai-agents-585e)：三阶段记忆固化框架的理论来源。

## 开源协议

MITNC-1.0（源码可用协议） — 详见 [LICENSE](LICENSE)。原有 MIT 授权、第三方贡献和独立插件的许可不变，参见 [许可说明](NOTICE.md)。
