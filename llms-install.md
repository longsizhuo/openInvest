# openInvest — agent install guide (llms-install.md)

## Recommended: Hosted MCP (Zero Local Setup)

Use the official Hosted MCP over **Streamable HTTP** — no local Python, `uv`, or LLM API keys required:

```text
https://openinvest.involutionhell.com/mcp
```

1. Open [Connect MCP](https://openinvest.involutionhell.com/connect/) and sign in with Google or GitHub.
2. Add the Streamable HTTP endpoint to the user's client and complete OAuth authorization:

```bash
# Claude Code (then run /mcp to sign in)
claude mcp add --transport http openinvest https://openinvest.involutionhell.com/mcp

# Codex (complete browser OAuth when prompted)
codex mcp add openinvest --url https://openinvest.involutionhell.com/mcp
```

Only if Codex authorization has not completed automatically, run:

```bash
codex mcp login openinvest --scopes invest:read,invest:write,invest:analyze,offline_access
```

For Cursor or any generic Streamable HTTP MCP client:

```json
{
  "mcpServers": {
    "openinvest": {
      "url": "https://openinvest.involutionhell.com/mcp"
    }
  }
}
```

For Hermes (`config.yaml`):

```yaml
mcp_servers:
  openinvest:
    url: https://openinvest.involutionhell.com/mcp
    auth: oauth
```

For clients without OAuth support, create a personal access token at `https://openinvest.involutionhell.com/account/?view=settings` and pass `Authorization: Bearer <token>`. Full client instructions (including ChatGPT): https://openinvest.involutionhell.com/docs/hosted-mcp (ZH: https://openinvest.involutionhell.com/docs/zh/hosted-mcp).

### First-Time Setup After Connecting

1. Call `doctor` (and `ledger_settings` if needed). A `needs_setup` result is normal for a new account.
2. Confirm the user's base currency before initializing the ledger. Risk tolerance, tracked assets, and holdings can be added later.
3. Record positions the user already held before onboarding with `record_existing_position` (does not deduct cash; `buy` is for a new purchase paid from cash). Never re-add a symbol already listed in `status`.
4. If the client already has a working `openinvest` connection, reuse it — do not register a duplicate connection or overwrite a local/private server.

---

## Optional: Local Self-Hosted Deployment

Only use local deployment if the user explicitly wants an offline, self-managed ledger on their own machine. Prerequisite: [`uv`](https://docs.astral.sh/uv/). Do not clone the repository into `~/openInvest` (that is the default data directory).

```bash
# Register local stdio MCP server
claude mcp add openinvest -e INVEST_HOME=~/openInvest -- uvx openinvest mcp

# Initialize local ledger and verify
INVEST_HOME=~/openInvest uvx openinvest init
INVEST_HOME=~/openInvest uvx openinvest doctor
```

Agents can initialize non-interactively via `uvx openinvest init --from-stdin` with a JSON object nested under `"profile"` (and optional `"env"`). Full self-hosting docs: `docs/QUICK_START.md`.
