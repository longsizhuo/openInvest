# invest — openInvest Claude Code plugin

Self-hosted multi-asset **AI investment committee** for Claude Code. View your
portfolio and live prices, track any `yfinance` symbol (A-share / HK / US /
ETF / crypto / commodity, any currency), and run a 4-role LLM committee that
debates and returns a BUY / ACCUMULATE / HOLD / TRIM / SELL verdict with a
written memo.

> 中文完整文档见仓库根 [README.md](https://github.com/longsizhuo/openInvest#readme)
> 与 [docs/wiki](https://github.com/longsizhuo/openInvest/tree/main/docs/wiki)。

## Connect (recommended)

The recommended new connection is the official remote MCP at `https://openinvest.involutionhell.com/mcp`, using OAuth. [Connect](https://openinvest.involutionhell.com/connect/) · [Client guide](https://openinvest.involutionhell.com/docs/hosted-mcp).

The same openInvest skills use the already selected MCP connection. No local ledger is uploaded automatically. Hosting retains personal ledger data; after the webpage notice, de-identified research recording defaults on and may retain precise amounts/currencies for research and model training. It can be stopped in account settings. See the [privacy policy](https://openinvest.involutionhell.com/docs/privacy). Model providers handle the context sent by your Agent under their own rules.

## Local deployment (optional)

The plugin installation commands below remain the local deployment option. Existing local configurations are not replaced by a remote URL. Choose the intended ledger if both are connected.

### Install the local plugin

**Claude Code:**
```
/plugin marketplace add longsizhuo/openInvest
/plugin install invest@openinvest
```

**Codex** (same plugin, via the Codex marketplace):
```
codex plugin marketplace add longsizhuo/openInvest
codex plugin add invest@openinvest
```
Codex reads the same `SKILL.md` (agentskills.io). Keep any working connection.
To add a new local MCP server, use the `openinvest-mcp` executable from the `openinvest` package.

```
codex mcp add openinvest --env INVEST_HOME="$HOME/openInvest" -- uvx --from openinvest openinvest-mcp
```

**Hermes Agent:**
```
hermes plugins install openinvest --enable
```
That local option installs the version listed in Hermes's official plugin catalog (a reviewed,
pinned commit), and the backend version that `run.sh` pins comes with it — so a
catalog install can lag `main` in both skills and MCP tools. For the newest commit
on `main` instead, install by repo path:
`hermes plugins install longsizhuo/openInvest/plugin --enable`.
For the MCP tools, first run `hermes mcp list`. See the [local setup guide](skills/invest-setup/references/local-onboarding.md)
for native Windows paths and onboarding commands. On Linux, add only approved missing entries
to `~/.hermes/config.yaml` using the example below. It runs the plugin's own `run.sh`, which pins the backend
to the version this plugin release was built with (the plugin is installed in
`$HERMES_HOME/plugins/openinvest`; replace `YOU`, and adjust the path if `HERMES_HOME` is not `~/.hermes`).
The two scopes are registered separately. Both default to `trust: untrusted`.
Unattended jobs and any persistent change to agent-scope trust require separate explicit
approval. Do not elevate ledger-scope trust for scheduler use.
```yaml
mcp_servers:
  openinvest:
    command: bash
    args: ["/home/YOU/.hermes/plugins/openinvest/skills/invest/scripts/run.sh", "mcp"]
    env: {INVEST_MCP_SCOPE: agent}
    trust: untrusted
  openinvest_ledger:
    command: bash
    args: ["/home/YOU/.hermes/plugins/openinvest/skills/invest/scripts/run.sh", "mcp"]
    env: {INVEST_MCP_SCOPE: ledger}
    trust: untrusted
```

Then in chat say **"set up invest" / 帮我初始化 invest** — a short
onboarding (name, risk tolerance, current holdings) writes your config. On Hermes, the
two optional jobs (`openinvest-daily` and `openinvest-sentinel`) use your model quota.
They are created only after you approve each job's schedule, time zone, estimated cost,
provider/data and private destination. Use `hermes cron remove <id>` to turn either off.
When `connection_mode: local` is explicitly selected and `plugins.entries.openinvest.settings.invest_home`
is set to this profile’s selected ledger, the SDK plugin can inject a one-paragraph ledger digest at session start.
A missing ledger setting keeps only routing; the SDK does not inherit another profile’s ambient `INVEST_HOME`.
Only local CLI sessions receive this digest. Gateways, group chats and unknown platforms skip it.
`plugins.entries.openinvest.settings.inject_digest: false` keeps only the routing rule.
While the host runs, the MCP server keeps a background scheduler alive (news queue, price sentinel,
NAV snapshots, daily backup); `run.sh service install` keeps it running when the host is closed.
API keys never go through the chat: add `LLM_API_KEY` (and optional `EMAIL_*`)
to `~/openInvest/.env` yourself; the Coordinator path needs no key at all. After that just ask things like *"show my portfolio"*,
*"how's my P&L"*, *"should I buy AAPL"*, or *"run committee on gold"*.

## What actually gets installed

The plugin ships the **agent skill layer** (`invest` + `invest-setup`) plus an
**MCP server** (`.mcp.json`, auto-registered on install — tools include `status`,
`live_prices`, `decisions`, `explain_decision`, `record_execution`, `buy`,
`sell`, `run_committee`, …). The backend ships on **PyPI**
([`openinvest`](https://pypi.org/project/openinvest/)): on first call `run.sh`
fetches it via `uvx` (cached by uv, no clone, no venv juggling) and keeps your
data in `~/openInvest` (portfolio, ledgers, `.env`). The backend version is pinned in
`run.sh` and moves with each plugin release, so updating the plugin updates the backend.
Nothing is installed system-wide.

> **First-run note**: the very first call downloads the package from PyPI
> (a few seconds); if the first MCP connect times out, just retry once — after
> that uvx serves from cache and MCP starts in ~1s.

> **Remote hub? (BETA)** If your data lives on a central hub running `openinvest-mcp --http`,
> skip the local server and connect over HTTP instead:
> `claude mcp add --transport http openinvest https://<hub>/mcp --header "Authorization: Bearer $INVEST_API_TOKEN"`

Division of labor (per [issue #133](https://github.com/longsizhuo/openInvest/issues/133)):
**MCP tools** = what the agent can call; **skills** = how to orchestrate the
committee (Coordinator protocol, decision discipline). Your agent keeps
conversation, memory, and personalization; openInvest keeps the investing.

Two ways to run the committee:

- **Coordinator** (default in Claude Code): Claude spawns the 4 roles as
  subagents — **no API key needed, no third-party LLM token cost**.
- **Direct** (any agent / script): `run.sh run_committee <SYM>` runs the 4
  roles via a backend LLM — needs `DEEPSEEK_API_KEY`.

The 4 roles: **Macro Strategist** (VIX / rates / FX), **Quant Analyst**
(technicals, blind to your holdings), **Risk Officer** (concentration / tail
risk, blind to the signals), then a **CIO** synthesizes a verdict + confidence.
The system never places orders — decisions stay with you.

## Requirements

- Claude Code
- [`uv`](https://docs.astral.sh/uv/) — the launcher checks for it and tells you
  how to install if missing (backend + Python come from PyPI via uvx)
- Optional: `DEEPSEEK_API_KEY` (only for the Direct path / cron daily report)

## Disclaimer

LLM-driven decision-support tool. **Not investment advice.** LLMs make
mistakes, get overconfident, and miss things. The system never auto-trades — try
`what_if` on a small amount for two weeks before using real money. The internal
ledger (`db/trades_db.py`) is a local SQLite record and **does not connect to
any real payment or brokerage**. Any public hit-rate / PnL data is the author's
own account history; **past performance does not predict future returns**.

## Links

- Repository & full docs: <https://github.com/longsizhuo/openInvest>
- Wiki: <https://github.com/longsizhuo/openInvest/tree/main/docs/wiki>
- License: [MIT](https://github.com/longsizhuo/openInvest/blob/main/LICENSE)
