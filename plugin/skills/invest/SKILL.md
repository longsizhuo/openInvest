---
name: invest
version: 0.38.0 # x-release-please-version
description: openInvest portfolio ledger, market data and investment research. Use the already connected MCP first. For a new connection recommend the official remote service; local deployment remains optional. Call doctor first and use invest-setup only when setup is needed.
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [investing, portfolio, committee, stocks, gold, etf, crypto, 投资, 持仓, 委员会, 行情]
---

# openInvest

Reply in the user's language. Use the user's existing openInvest connection and ledger. If multiple connections or ledgers are available and the intended one is unclear, confirm before reading or writing. Do not switch a working local installation to remote, import its files or overwrite client configuration automatically.

For a new user without a chosen deployment, recommend the official MCP at `https://openinvest.involutionhell.com/mcp` and the client connection flow at https://openinvest.involutionhell.com/connect/. Authentication belongs to the client; never request passwords, codes or access tokens in chat. A login failure is not a reason to start a second local ledger.

## Before sharing holdings

For local model-assisted parsing or Direct analysis, identify the configured provider
and destination, describe the fields it will receive, and obtain explicit approval
before sending them. A saved API key or a request to preview data gives no permission
to share it. Offer structured entry without model parsing. In shared or unknown
contexts, require the owner's authorization for that audience before reading a ledger.

## Use the connected MCP

Call the connected `doctor` tool first. For `needs_setup`, use `invest-setup`; otherwise follow [the MCP workflow](references/mcp-workflow.md). Read the connected tool schemas. Call tools rather than shelling out to another deployment. Missing or restricted tools are limitations of that connection, not permission to change servers.

## Explaining a decision to wait

For a current assessment, use a qualified decision for the selected asset and horizon. A historical replay only explains what was decided then. If the latest attempt failed or its inputs are stale, report that status and the missing evidence. When the user asks for a fresh analysis, use the selected connection’s committee workflow.

For a qualified HOLD, explain why holding is preferable to the relevant add or reduce alternative, using the decision’s evidence. Say what observation would change that judgment. When a saved plan supplies a review condition, include the instrument, unit and expiry. Distinguish a recorded condition from confirmed live monitoring. If the plan expired, was retired, or no condition is monitored, say so explicitly. Do not promise an alert, invent a target, or imply a condition was met solely from a different instrument’s price.

When the goal is to lower the cost of a gold position, clarify whether the user means the ledger’s average purchase cost or net cash invested after a sale and repurchase. Use native bid/ask quotes, fees and an explicit size for a personal calculation. For a risk-reduction proposal, give the observed risk, review result and any missing execution inputs separately; it can be useful to revisit exposure even without planning a repurchase. For a news warning, state when the system obtained the report and whether it already described the price move, and report any channel/analysis receipt only to the extent verified.

## Local deployment, when chosen

Only use [the local workflow](references/local-workflow.md) when the user chose local CLI operation or an existing local deployment is already established. `<skill-dir>` is this skill's directory; its local launcher is `scripts/run.sh`. Do not invoke that launcher for the official hosted connection. Local installations retain their own backup/restore and optional configured inference; these are not hosted features.
