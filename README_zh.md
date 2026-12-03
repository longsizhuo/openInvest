<div align="center">

<img width="120" height="120" alt="owl-02-lineart-gold" src="https://github.com/user-attachments/assets/e4c1efa0-026a-4777-ae62-48b9b0be435c" />

# openInvest

**面向 AI Agent 的自托管投资决策引擎——强制信息隔离、多轮交叉质询，并保留完整可审计的决策记录。**

[![Python](https://img.shields.io/badge/Python-3.13+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Agents](https://img.shields.io/badge/Agents-Claude%20Code%20%7C%20Codex%20%7C%20Hermes%20%7C%20OpenClaw-informational)](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/20-agent-usage-tutorial.md)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/longsizhuo/openInvest?style=social)](https://github.com/longsizhuo/openInvest)
[![Glama MCP server](https://glama.ai/mcp/servers/longsizhuo/openInvest/badges/score.svg)](https://glama.ai/mcp/servers/longsizhuo/openInvest)

[官方网站](https://openinvest.involutionhell.com/) · [架构 Wiki](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/README.md) · [文档仓库](https://github.com/longsizhuo/openInvest-docs) · [快速上手](docs/QUICK_START.md) · [English](README.md)

</div>

---

openInvest 旨在赋能 Claude Code、Codex、Hermes、OpenClaw 等个人 Agent，而不是取代它们。对话交互、长期记忆与个人上下文由你的 Agent 负责；openInvest 专注于提供可验证的投资委员会、长周期回测与基于 Git 的决策审计追踪。

---

## 快速开始

### 1. 连接托管 MCP（推荐）

打开[连接 MCP](https://openinvest.involutionhell.com/connect/)，在客户端添加以下 Streamable HTTP 地址并通过 OAuth 登录：

```text
https://openinvest.involutionhell.com/mcp
```

推理由你的 Agent 完成，服务端负责保存个人账本与决策记录。详见[接入教程](https://openinvest.involutionhell.com/docs/zh/hosted-mcp)与[隐私政策](https://openinvest.involutionhell.com/docs/zh/privacy)。托管账本长期保存。网页告知后，研究记录默认开启，可将去标识化金额及币种用于训练。可在账户设置中关闭记录，保存和删除规则见隐私政策。

### 2. 本地插件或 MCP

插件可使用已有 MCP 连接。选择本地部署时，账本保存在自己的设备上。若客户端已连接多个账本，请选择要使用的账本。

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
openclaw plugins install clawhub:openinvest

# 本地 MCP
claude mcp add openinvest -e INVEST_HOME=~/openInvest -- uvx openinvest-mcp
```

完整自托管部署及 LLM 配置（默认 DeepSeek，支持任意 OpenAI 兼容接口）见 [docs/QUICK_START.md](docs/QUICK_START.md) 与 [docs/wiki/22-configuration.md](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/22-configuration.md)。

### 3. Serverless 自托管（GitHub Actions）

将本仓库 Fork 为 **Private**（工作流会将持仓与决议提交回仓库，**设为 Public 会泄露财务隐私**）。在本地初始化 `memory/` 并推送（`git add -f memory/`），在仓库 Secrets 中配置 `LLM_API_KEY`（或 `DEEPSEEK_API_KEY`）、`EMAIL_SENDER`、`EMAIL_PASSWORD` 和 `DIGEST_EMAIL_TO`，然后启用 `daily-report` 工作流即可（默认每天北京时间 10:00 自动运行）。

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
- [Equibles](https://equibles.com)：可选数据源，提供 A 股 / 港股财报及 Yahoo Finance 缺失时的日线补全（配置 `EQUIBLES_API_KEY` 启用）。
- [Xiaomi MiMo](https://mimo.mi.com/)：感谢 MiMo 量化实验室提供高性能推理算力赞助（支持 `mimo-v2.5-pro` 长周期回测）。
- [OpenClaw Dreaming Guide](https://dev.to/czmilo/openclaw-dreaming-guide-2026-background-memory-consolidation-for-ai-agents-585e)：三阶段记忆固化框架的理论来源。

## 开源协议

MIT License — 详见 [LICENSE](LICENSE)。
