---
type: readme
title: "docs/"
tags: [documentation, index, wiki, pnl, 文档]
intent: 文档目录与外键索引（主仓保持轻量，完整 Wiki 与 ADR 托管于独立文档仓）
documents:
  endpoints:
    - "GET /api/pnl_chart.svg"
  config_keys: []
  symbols: []
---

# docs/ — 文档索引

主仓库仅保留快速上手与核心索引，完整架构 Wiki、ADR 决策记录、实验报告与历史归档托管于独立文档仓库，以保持主仓轻量。

## 完整文档仓库（按需拉取）

- **仓库地址**：`https://github.com/longsizhuo/openInvest-docs`
- **拉取命令**（供人类或 AI Agent 按需读取）：

```bash
git clone --depth 1 https://github.com/longsizhuo/openInvest-docs.git
```

### 外部文档目录结构

| 目录 / 文件 | 内容说明 |
|---|---|
| `wiki/01-architecture.md` – `09-troubleshooting.md` | 系统架构、4 角色委员会、Dreaming 记忆固化、双执行路径、数据模型、Web API（deprecated）、扩展指南、生产部署、故障排查 |
| `wiki/11-rl-training.md` – `19-telemetry-and-analytics.md` | Optuna 调参、实测验证与负结果、Sweep Runner、概率路径化、TA 实验、特征契约、治理章程、匿名埋点 |
| `wiki/20-agent-usage-tutorial.md` – `24-ibkr-autopilot.md` | Agent 使用教程、情报哨兵、配置参考、Paper Autopilot、IBKR Autopilot |
| `wiki/notification-delivery-policy.md` & `operational-incident-closure.md` | 通知投递策略、线上事故闭环机制 |
| `wiki/adr/` | 架构决策记录（ADR-001 至 ADR-028+） |
| `wiki/archive/10-design-system.md` | 已退役 Web GUI 的历史设计参考（归档） |
| `plan/` · `testing/` · `training_report.md` | 历史规划、测试记录与训练报告 |

---

## 本仓库保留的核心文档

- **[QUICK_START.md](QUICK_START.md)** — 30 分钟本地安装与自托管上手指南
- **[memory_layout.md](memory_layout.md)** — `memory/` 目录 v2 数据布局与 frontmatter schema
- **[SELF_HOST_ACTIONS.md](SELF_HOST_ACTIONS.md)** — GitHub Actions 自动化日报配置说明

## 运行时产物

- **`pnl_chart.svg`**（`pnl-data` 分支）— `jobs/pnl_snapshot` 定时渲染的 30 天时间加权收益曲线（不含持仓与金额）
- **`verdict_accuracy.md`**（gitignored）— `jobs/verdict_review` 生成的委员会决议命中率审计报告
