<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="plugin/assets/icon-dark.png">
  <img width="120" height="120" alt="OpenInvest roundtable owl" src="plugin/assets/icon.png">
</picture>

# openInvest

**An investment decision engine for AI agents — connect in 1 minute via Hosted MCP, with strict information isolation, cross-challenge debate, and an auditable decision trail.**

[![Python](https://img.shields.io/badge/Python-3.13+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Agents](https://img.shields.io/badge/Agents-Claude%20Code%20%7C%20Codex%20%7C%20Hermes%20%7C%20OpenClaw-informational)](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/20-agent-usage-tutorial.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/longsizhuo/openInvest?style=social)](https://github.com/longsizhuo/openInvest)
[![Glama MCP server](https://glama.ai/mcp/servers/longsizhuo/openInvest/badges/score.svg)](https://glama.ai/mcp/servers/longsizhuo/openInvest)

[Website](https://openinvest.involutionhell.com/) · [Architecture Wiki](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/README.md) · [Docs Repo](https://github.com/longsizhuo/openInvest-docs) · [Quick Start](docs/QUICK_START.md) · [中文版](README_zh.md)

</div>

---

openInvest powers existing personal agents (Claude Code, Codex, Hermes, OpenClaw) rather than replacing them. Your agent handles conversation, memory, and user context; openInvest provides a verifiable investment committee, long-horizon backtesting, and Git-backed audit records.

---

## Quick Start — Hosted MCP (Recommended)

Zero local Python, `uv`, or API keys required. Connect over **Streamable HTTP** with 1-minute OAuth sign-in (Google or GitHub) and share your portfolio ledger and decision trail across devices:

```text
https://openinvest.involutionhell.com/mcp
```

**1. Add the endpoint to your AI client**

```bash
# Claude Code (then run /mcp to complete OAuth sign-in)
claude mcp add --transport http openinvest https://openinvest.involutionhell.com/mcp

# Codex (complete browser OAuth when prompted)
codex mcp add openinvest --url https://openinvest.involutionhell.com/mcp
```

**Cline CLI** (new connections only)

```bash
cline mcp add openinvest https://openinvest.involutionhell.com/mcp --transport http --yes
```

If you already have an openInvest connection in [Cline](https://docs.cline.bot/mcp/mcp-overview), keep it.
For a new connection, use the command above or choose **Remote Servers** and
**Streamable HTTP** with the same URL. Run `cline mcp`, select the server
and complete OAuth in your browser. Retry authorization on the existing
connection if sign-in fails.

For a read-only check, ask Cline to call only `doctor` and stop.
`ready` means the ledger is initialized. `needs_setup` confirms the connection
works and the ledger still needs initialization.

<details>
<summary>Cursor, ChatGPT, Hermes &amp; Bearer-token clients</summary>

**Cursor / Generic Streamable HTTP MCP JSON**

```json
{
  "mcpServers": {
    "openinvest": {
      "url": "https://openinvest.involutionhell.com/mcp"
    }
  }
}
```

**Hermes (`config.yaml`)**

```yaml
mcp_servers:
  openinvest:
    url: https://openinvest.involutionhell.com/mcp
    auth: oauth
```

**ChatGPT** — In ChatGPT Plugins, choose **Add → Add custom MCP server**, enter `https://openinvest.involutionhell.com/mcp`, select **OAuth**, and authorize.

For clients without OAuth support, generate a personal access token in [Account Settings](https://openinvest.involutionhell.com/account/?view=settings). Full setup instructions: [Hosted MCP Guide](https://openinvest.involutionhell.com/docs/hosted-mcp).

</details>

**2. Sign in & initialize**

1. Open [Connect MCP](https://openinvest.involutionhell.com/connect/) and sign in with Google or GitHub (or finish OAuth directly when your client opens the browser).
2. Send your agent your first prompt:
   > Check openInvest's setup state. If a ledger is needed, ask me which base currency to use.

Your agent runs the reasoning; openInvest persists your ledger and auditable decision trail. Data retention, deletion, and research-recording preferences can be managed anytime in [Account Settings](https://openinvest.involutionhell.com/account/?view=settings) and the [Privacy Policy](https://openinvest.involutionhell.com/docs/privacy).

<details>
<summary>Advanced: Local Self-Hosting &amp; Serverless (GitHub Actions)</summary>

Only needed if you want to keep the ledger fully on your own machine or run unattended via a private GitHub repository.

**Local Plugin or stdio MCP**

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

# Claude Code (stdio MCP)
claude mcp add --env INVEST_HOME="$HOME/openInvest" --transport stdio openinvest -- uvx --from openinvest openinvest-mcp
```

For OpenClaw, the `@longsizhuo/` prefix selects the plugin bundle. The unqualified name can select a standalone skill. The bundle includes a hosted MCP configuration. Check the publisher and [requested permissions](https://docs.openclaw.ai/cli/plugins/install) before approving. Keep any existing local connection.

For full self-hosting setup and LLM provider configuration (DeepSeek by default, or any OpenAI-compatible API), see [docs/QUICK_START.md](docs/QUICK_START.md) and [docs/wiki/22-configuration.md](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/22-configuration.md).

**Serverless (GitHub Actions)**

Fork this repository as **Private** (workflow commits holdings and verdicts back to the repo—a public fork will leak your financial data). Initialize `memory/` locally (`git add -f memory/`), add `LLM_API_KEY` (or `DEEPSEEK_API_KEY`), `EMAIL_SENDER`, `EMAIL_PASSWORD`, and `DIGEST_EMAIL_TO` to repository Secrets, then enable the `daily-report` workflow (runs daily at 10:00 CST).

</details>

### Mode Comparison: CLI vs Local MCP vs Hosted MCP

> **Why Hosted MCP?**
> - **One ledger across multiple agents & devices**: Connect Claude Code, Codex, Cursor, ChatGPT, and desktop/web clients to the exact same live holdings, cash ledger, and decision audit trail—no manual file syncing.
> - **Zero self-hosting overhead**: No Python/uv environment, local database maintenance, or backup scripts to manage; your ledger lives in an isolated volume with automated R2 backups.
> - **Managed extras out of the box**: Built-in OAuth 2.1 login & web portal (revoke any client anytime), server-warmed read-only Chronos-Bolt risk ranges attached automatically with zero local PyTorch setup, and zero extra LLM API keys required (runs on your own agent's reasoning).

| Capability | CLI | Local MCP | Hosted MCP | Notes |
| --- | :---: | :---: | :---: | --- |
| Multi-agent / multi-device shared ledger (zero self-hosting & auto backups) | ❌ | ❌ | ✅ | Hosted MCP exclusive: share one live ledger across all your agents |
| Zero local install / OAuth 2.1 login / Web portal | ❌ | ❌ | ✅ | Google / GitHub sign-in, PAT support, one-click client revocation |
| Ledger setup & strategy config (`setup_ledger`, `set_allocations`, `track_asset`) | ✅ | ✅ | ✅ | Hosted initializes via `/connect/` or `setup_ledger` in chat |
| Bookkeeping & cashflows (buy/sell, deposits, dividends, fees, splits, fund orders) | ✅ | ✅ | ✅ | Hosted writes enforce idempotency keys against duplicate retries |
| Portfolio status, quotes, what-if, discipline & rebalancing (`rebalance_plan`) | ✅ | ✅ | ✅ | Same deterministic calculation engine across all modes |
| One-shot action plan & behavioral alpha (`user_action_plan`, `user_alpha_scoreboard`) | ✅ | ✅ | ✅ | Surfaces target drift and read-only risk ranges |
| 4-stage committee & fact verification (`prepare_committee` + `submit_committee`) | ✅ | ✅ | ✅ | Hosted reuses your agent's LLM—no extra API key needed |
| Chronos-Bolt read-only risk ranges (auto-attached, zero config) | ✅ | ✅ | ✅ | Hosted warms popular tickers after market close; zero local PyTorch |
| Performance analytics, correlation & compact brief (`performance`, `correlate`, `portfolio_brief`) | ✅ | ✅ | ✅ | Account returns and drawdown, pairwise daily-return correlation, and an offline ledger digest |
| Bulk import of external holdings (`import_holdings`) | ✅ | ✅ | ✅ | Paste CSV or provide structured rows. The MCP tool previews by default |
| Delete mis-entered holding row (`delete_holding`) | ✅ | ✅ | ✅ | Preview the ledger correction with `confirm=false`. Deletion requires `confirm=true` |
| News collection & local FinBERT scoring (`collect_news`, `ingest_event`) | ✅ | ✅ | ❌ | Hosted omits per-user scrapers (shared public news pool planned) |
| Research bundle publishing & preview (`research_bundle publish/preview`) | ✅ | ❌ | ❌ | MCP consumes signed refs only (Hosted exposes `cache_research_bundle`) |
| Paper / IBKR automated execution (`autopilot_daily`, `ibkr_autopilot`) | ✅ | ❌ | ❌ | Hosted MCP is decision-support only; never holds broker credentials |
| System ops, config & background scheduler (`config`, `maintenance`, `service`) | ✅ | ❌ | ❌ | Host/operator responsibilities managed by the hosted control plane |

---

## Architecture

Instead of simulating a debate in a single prompt, `core/committee/` enforces an **Information Isolation Contract** across four independent LLM stages:

```
                [ Macro Data Injection ]
                           │
                 ▼ 1. Macro Context
             ┌──────────────────────────┐
             │    Macro Strategist      │ (VIX, yield spread, FX)
             └─────────────┬────────────┘
                           │
                 ▼ 2. Parallel Isolated Analysis
             ┌─────────────┴────────────┐
             ▼                          ▼
   ┌──────────────────┐        ┌──────────────────┐
   │  Quant Analyst   │        │   Risk Officer   │
   │ (RSI / Momentum) │        │ (Concentration)  │
   │ 🛑 No Holdings   │        │ 🛑 No Indicators │
   └─────────┬────────┘        └─────────┬────────┘
             └─────────────┬─────────────┘
                           ▼
                 3. Round 2 Cross-Challenge
                           ▼
   ┌──────────────────────────────────────────────┐
   │         Chief Investment Officer (CIO)       │
   └───────────────────────┬──────────────────────┘
                           ▼
         [ BUY / ACCUMULATE / HOLD / TRIM / SELL ]
```

- **Strict Role Isolation**: Quant Analysts cannot see portfolio holdings (preventing loss-aversion bias); Risk Officers cannot see technical indicators. Both review each other's Round 1 output in Round 2 before the CIO issues a structured verdict.
- **Opt-In Trade Execution**: Disabled by default. Supports automated paper ledger execution ([Paper Autopilot](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/23-paper-autopilot.md)) and live/paper Interactive Brokers limit orders with hard risk guards ([IBKR Autopilot](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/24-ibkr-autopilot.md)).
- **Markdown-as-a-Database**: State lives in YAML frontmatter + Markdown files with atomic writes (`fcntl.flock`), giving you a Git-tracked audit trail.
- **Dreaming Memory Consolidation**: Nightly consolidation compares past decisions against market outcomes to distill long-term insights and prevent context drift.
- **Architecture Decision Records**: Key design trade-offs (including retired experiments like [ADR-007](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/007-few-shot-retirement.md) and [ADR-009](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/009-no-ta-style-analyst-agents.md)) are documented in [docs/wiki/adr/](https://github.com/longsizhuo/openInvest-docs/tree/main/wiki/adr/).

---

## Live Performance & Empirical Audit

<div align="center">
  <img src="https://raw.githubusercontent.com/longsizhuo/openInvest/pnl-data/docs/pnl_chart.svg" alt="PnL chart" width="100%"/>
  <sub>Author's live account: 30-day time-weighted return vs. 8 benchmarks across 4 categories (updated on the <a href="https://github.com/longsizhuo/openInvest/tree/pnl-data">pnl-data branch</a>). No holdings or quantities are exposed; self-hosted instances plot their own ledger.</sub>
</div>

<br/>

**Honest Positioning**: openInvest is an **auditing and discipline tool**, not an alpha generator.
- **Verdict Audit** ([docs/verdict_accuracy.md](docs/verdict_accuracy.md)): Directional verdicts (excluding `HOLD`) have a **42.2%** hit rate (n=56); **56%** of all decisions are `HOLD`. The system's value is enforcing discipline and low turnover, not directional forecasting.
- **Signal Falsification** ([experiments/signal-eval/README.md](experiments/signal-eval/README.md)): Pre-registered tests across cross-sectional features, multivariate GBM, and per-asset timing families (evaluated with Newey-West HAC, Holm correction, and Deflated Sharpe Ratio) found **no tradable alpha** after transaction costs. See [ADR-022](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/022-backtest-memory-contamination-and-holdout-discipline.md) and [ADR-023](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/adr/023-honest-positioning-not-alpha.md).

---

## Disclaimers

- **Not Financial Advice**: Output memos are simulated reasoning over deterministic market data and do not constitute investment advice.
- **Backtest Lookahead Guard**: `scripts/backtest_runner.py` rejects `decision_date > 2024-06-30` by default (override with `--allow-lookahead`) to prevent LLM pre-training data leakage during backtests and parameter sweeps.

---

## Acknowledgments

- **Jawz** & **Tencent Cloud** — Supporting openInvest's continued development.
- [Jawz](https://jawz.ai/) supplies optional daily macro classifications. Set `OPENINVEST_JAWZ_ENABLED=1` to share the UTC-day summary across `live_prices` and both committee paths. Reconstructed reads are excluded from backtests.
- [Equibles](https://equibles.com) — Optional data provider for A-share/HK financial statements and daily price fallback (`EQUIBLES_API_KEY`).
- [Xiaomi MiMo](https://mimo.mi.com/) — Sponsoring high-performance LLM inference (`mimo-v2.5-pro`) for long-horizon backtest sweeps.
- [OpenClaw Dreaming Guide](https://dev.to/czmilo/openclaw-dreaming-guide-2026-background-memory-consolidation-for-ai-agents-585e) — Theoretical basis for the three-phase memory consolidation framework.

## License

MITNC-1.0 (source-available) — see [LICENSE](LICENSE). Existing MIT grants, third-party contributions and the separately licensed plugin retain their terms; see [licensing notices](NOTICE.md).
