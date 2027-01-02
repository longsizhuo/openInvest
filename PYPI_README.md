# openInvest

<!-- mcp-name: io.github.longsizhuo/openinvest -->

**An investment runtime built for AI agents.** Your agent knows you — openInvest knows investing.

openInvest runs a 4-role LLM investment committee (Macro Strategist, Quant Analyst, Risk Officer, CIO) that debates any asset and returns a BUY / ACCUMULATE / HOLD / TRIM / SELL verdict with a written memo — plus portfolio tracking, a decision ledger, and full decision-accounting (which advice you followed, what happened after).

It is **not a chatbot**. Conversation, memory, and personalization stay in your agent (Claude Code, Codex, Cursor, ChatGPT, Hermes, OpenClaw); openInvest provides the investing capabilities behind it.

## Quick Start — Hosted MCP (Recommended)

Zero local Python, `uv`, or API keys required. Connect over **Streamable HTTP** with 1-minute OAuth sign-in (Google or GitHub) at [Connect MCP](https://openinvest.involutionhell.com/connect/):

```text
https://openinvest.involutionhell.com/mcp
```

**Add to your AI client:**

```bash
# Claude Code (then run /mcp to complete OAuth sign-in)
claude mcp add --transport http openinvest https://openinvest.involutionhell.com/mcp

# Codex (complete browser OAuth when prompted)
codex mcp add openinvest --url https://openinvest.involutionhell.com/mcp
```

**Cursor / Generic Streamable HTTP MCP JSON:**

```json
{
  "mcpServers": {
    "openinvest": {
      "url": "https://openinvest.involutionhell.com/mcp"
    }
  }
}
```

For ChatGPT, Hermes, and Bearer-token clients, see the [Hosted MCP Guide](https://openinvest.involutionhell.com/docs/hosted-mcp) ([中文指南](https://openinvest.involutionhell.com/docs/zh/hosted-mcp)).

After connecting, ask your agent:
> Check openInvest's setup state. If a ledger is needed, ask me which base currency to use.

Your agent performs the reasoning; openInvest persists your portfolio ledger and auditable decision trail across devices. Data retention, deletion, and research-recording preferences can be managed anytime in [Account Settings](https://openinvest.involutionhell.com/account/?view=settings) and the [Privacy Policy](https://openinvest.involutionhell.com/docs/privacy).

## What it does

- **Investment committee** — 4 isolated LLM roles debate any `yfinance` symbol (equities, ETFs, crypto, commodities, any currency).
- **Portfolio management** — multi-currency cash + holdings with an append-only, auditable ledger. Never places real orders.
- **Decision accounting** — every verdict is joined at read time with rule interventions, your executions (or refusals, with reasons), and post-hoc PnL. Ask it: *"How often did I actually follow the committee?"*
- **Discipline ledger** — counterfactual PnL of what the safety rules blocked.

## Optional: Local Self-Hosted Deployment

Only needed if you want to keep the ledger fully on your own machine (`INVEST_HOME` defaults to `~/openInvest`):

```bash
# Local stdio MCP
claude mcp add --env INVEST_HOME="$HOME/openInvest" --transport stdio openinvest -- uvx --from openinvest openinvest-mcp

# CLI usage
uvx openinvest init
uvx openinvest doctor
uvx openinvest status
uvx openinvest run_committee GC=F
```

Read tools carry `readOnlyHint`; money-moving tools (`buy`, `sell`, `deposit`, `withdraw`) carry `destructiveHint`, so MCP clients gate them behind confirmation.

## Disclaimer

LLM-driven decision support — **not investment advice**. LLMs make mistakes and get overconfident. openInvest never auto-trades; bookkeeping does not execute brokerage orders or payments. Past performance does not predict future returns.

## Links

- [Website & Hosted MCP](https://openinvest.involutionhell.com/)
- [Hosted MCP Guide](https://openinvest.involutionhell.com/docs/hosted-mcp)
- [GitHub Repository](https://github.com/longsizhuo/openInvest)
- [Architecture Wiki](https://github.com/longsizhuo/openInvest-docs/blob/main/wiki/README.md)
- License: MITNC-1.0; retained MIT material and previous grants remain under MIT. See the [license text](https://github.com/longsizhuo/openInvest/blob/main/LICENSE) and [licensing notices](https://github.com/longsizhuo/openInvest/blob/main/NOTICE.md).
