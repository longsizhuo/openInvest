# Invest Setup Skill

> Replace `<skills-dir>` with the absolute path to the folder containing both `invest`
> and `invest-setup`. For local commands, use Bash with the launcher at
> `<skills-dir>/invest/scripts/run.sh`. The ClawHub bundle omits the setup skill's
> symbolic links. If the launcher is missing, check the plugin installation first.

**Single responsibility**: turn an empty openInvest deployment into a working one.
**Triggers only on the user's first-time setup** — run once, then step aside (the
`invest` skill takes over all day-to-day interaction).

## When to Use

- User explicitly says "set up invest" / "initialize invest" / "帮我初始化 invest"
- The `invest` skill's `doctor` returns `status: "needs_setup"` (memory / user_profile missing)
- User wants to reconfigure (explicitly says "reset" / "重新配置"; requires `--force`): on an existing install `--force` only updates name and risk tolerance in user.md — holdings, tracking, strategy and history stay as they are; change allocations with `set_allocations`, caps and tracking with `track_asset` / `untrack_asset`
- v1 → v2 schema migration: `doctor`'s `portfolio_schema` check says `needs_migration` (an
  install made by an older version; `status` shows cash 0). Run the exact command in that
  check's `hint` — it backs up portfolio.md and converts it. Do **not** rerun `init` for this

## When NOT to Use

- User is already onboarded (`doctor` returns `status: "ready"`) → **switch to the `invest` skill**
- User wants to view holdings / P&L / run the committee → use the `invest` skill
- User wants to track a new asset but is already onboarded → the `invest` skill's `POST /api/holdings` endpoint
- User wants to commit / push code → that's a git operation, unrelated to setup

If you (the agent) entered this skill by mistake, **exit immediately** and tell the
user to use the `invest` skill instead.

## Two onboarding paths

| Path | Scenario | Flow |
|------|------|------|
| **A. Fresh deployment** (default) | User's first time with openInvest; data lives on this machine | "Flow (4 steps)" below |
| **B. Connect to an existing hub** | User already runs openInvest on another machine (a server) and wants this machine to share the same data (multi-device) | "Path B" below, 2 minutes |

Phrasings that trigger Path B: "connect to my hub / 连接我的 hub" / "it's already
installed on my server / 我服务器上已经装好了" / "share one portfolio across
machines / 多台电脑共用持仓" / "connect to my existing deployment".

## Path B: connect to an existing hub (no init)

1. Ask two questions:
   - Hub address? (e.g. `https://invest.example.com` or `http://10.0.0.6:8765`)
   - Does the hub have auth enabled (an `INVEST_API_TOKEN`, or a Cloudflare Access
     service token)? Ask only yes/no — **never ask for the token itself in chat**.
2. Write the address into `$INVEST_HOME/.env`; if auth is on, have the user add the token
   line to the same file with their own editor (**no** DeepSeek key / Gmail / onboarding
   questions — those all live on the hub):
   ```env
   INVEST_API_BASE=https://invest.example.com
   # the user adds this one themselves, if the hub has auth
   INVEST_API_TOKEN=...
   ```
3. Verify: run `run.sh doctor` → it should return `status: "ready"` plus a `remote`
   section (api_base / auth method). If it can't connect, the error JSON's hint
   tells you whether the problem is the address, the token, or the hub service
   not running.
4. Done — hand over to the `invest` skill.

**Note**: Path B **must not run `init`** (init is disabled in remote mode and will
error); no `memory/` is created on this machine — all data stays on the hub.

## Flow (4 steps, plus step 0 on Hermes)

### 0. Hermes only: check local MCP registration

Hermes plugins cannot register an MCP server directly. The two optional cron jobs in step 4
require the local `openinvest` MCP entry (agent scope). Keep both agent and ledger entries
`trust: untrusted` by default. If a user explicitly approves running jobs unattended and their
host requires persistent agent-scope trust for that, explain what that grants and ask for
separate approval before changing it. Never elevate trust on the ledger scope for these jobs.

For a local deployment explicitly chosen by the user, set `hermes config set plugins.entries.openinvest.settings.connection_mode local`. Keep any existing MCP configuration; do not replace a remote connection with the snippets below.

Run `hermes mcp list`. Offer to add missing local entries only with the user's approval. Keep
existing entries. Use the same local data directory for both scopes and the optional digest.
The digest setting `plugins.entries.openinvest.settings.invest_home` does not set the MCP
servers' `INVEST_HOME`. For the Hermes SDK local digest, set it explicitly to the selected ledger in the active profile (for example `hermes config set plugins.entries.openinvest.settings.invest_home /home/YOU/openInvest`). Without it, the SDK keeps only routing and does not fall back to the process-global ledger.

#### Windows (native Hermes)

In the active profile's `config.yaml`, merge only the approved missing entries under
`mcp_servers`. Replace `YOU` and use the actual paths to Git for Windows, the installed
`invest` skill and the selected ledger. Keep the forward slashes. A bare `bash` may launch
WSL, and Windows checkouts can turn the setup skill's launcher symlink into a text file.
Use the real script under `skills/invest` for local setup commands as well.

```yaml
mcp_servers:
  openinvest:
    command: "C:/Program Files/Git/bin/bash.exe"
    args: ["C:/Users/YOU/.hermes/plugins/openinvest/skills/invest/scripts/run.sh", "mcp"]
    env: {INVEST_MCP_SCOPE: agent, INVEST_HOME: "C:/Users/YOU/openInvest"}
    trust: untrusted
  openinvest_ledger:
    command: "C:/Program Files/Git/bin/bash.exe"
    args: ["C:/Users/YOU/.hermes/plugins/openinvest/skills/invest/scripts/run.sh", "mcp"]
    env: {INVEST_MCP_SCOPE: ledger, INVEST_HOME: "C:/Users/YOU/openInvest"}
    trust: untrusted
```

#### Linux, macOS or Hermes running inside WSL

Run only the commands for each approved missing entry. These commands are
non-interactive (`hermes mcp add` requires a TTY). For a custom ledger, set `INVEST_HOME`
to its absolute path in the corresponding server's `env` as well.

```bash
R="<skills-dir>/invest/scripts/run.sh"
hermes config set mcp_servers.openinvest.command bash
hermes config set mcp_servers.openinvest.args "[\"$R\", \"mcp\"]"
hermes config set mcp_servers.openinvest.env.INVEST_MCP_SCOPE agent
hermes config set mcp_servers.openinvest.trust untrusted
hermes config set mcp_servers.openinvest_ledger.command bash
hermes config set mcp_servers.openinvest_ledger.args "[\"$R\", \"mcp\"]"
hermes config set mcp_servers.openinvest_ledger.env.INVEST_MCP_SCOPE ledger
hermes config set mcp_servers.openinvest_ledger.trust untrusted
```

#### Check the connection

Check configured entries with `hermes mcp test openinvest` and `hermes mcp test openinvest_ledger`. The tools appear in the
next session; in this one keep using `run.sh`.

### 1. Run `doctor` first to confirm setup is really needed

```bash
bash "<skills-dir>/invest/scripts/run.sh" doctor
```

Returns `status: "ready"` -> do not reinitialize or add jobs automatically. Exit and use the
`invest` skill. If the user separately asks for scheduled jobs, apply the opt-in in step 4.

### 2. Ask the user 3 questions, plus 1 optional (use `AskUserQuestion` on the Coordinator path, your conversational tool on the Direct path)

| # | Ask | Notes |
|---|------|------|
| Q1 | What should we call you? | display name; `Anonymous` if they'd rather not say |
| Q2 | Risk tolerance? | `Conservative` / `Balanced` / `Aggressive` |
| Q3 | **What do you currently hold?** (free-form description) | natural language, see below |
| Q4 | Do you want unattended daily runs or emailed reports? | **Optional. Never ask for keys in chat** — the user adds `LLM_API_KEY` / `EMAIL_*` to `$INVEST_HOME/.env` themselves (see below). Not needed on the Coordinator path |

#### Q3 natural language (key change 2026-05)

**Do not ask field by field**. Let the user describe their holdings in one sentence:

> "510300 CSI 300 ETF, 3000 shares at 4.2 CNY; 80k in CMB Zhaozhaobao; 50 grams of ICBC gold accumulation at 750 average cost"
> "AAPL 100 shares at 150 USD cost, 0.3 BTC, 50k CNY cash"
> "Nothing at all, just 10k CNY"

When the backend `cmd_init` sees a `holdings_description` field it calls the LLM to
parse it into the v2 schema, using the key in `$INVEST_HOME/.env`. **Without a key there it falls back to
`profile.current_assets`** (only `cash_cny` / `aud_cash` get written into the portfolio) —
so always copy the cash amounts the user mentioned into `current_assets` too, and
**tell the user about this**.

Boundary rules to tell the user (not enforced):
- For A-shares, just say the code (`510300`) — no `.SS` suffix needed
- For HK / US stocks, say the ticker (`0700.HK` or "Tencent")
- For crypto, just say the coin (`BTC` / `ETH`)
- Yu'ebao / Zhaozhaobao / money-market funds → the parser routes them into cash, not holdings

### 3. Assemble the payload + run init

**Keys never go through the chat or this payload.** An API key or password typed into the chat,
or put into a command you run, lands in the transcript and the model provider's logs. If the user
wants the Direct path or emailed reports, tell them to add `LLM_API_KEY=...` (optional
`LLM_BASE_URL`, `EMAIL_SENDER`, `EMAIL_PASSWORD`) to `$INVEST_HOME/.env` with their own editor —
`run.sh doctor` prints the path — or to run `run.sh init` in their own terminal. `init` reads the key
from `.env`, so if they add it first, Q3 is parsed right away.

The payload **must** be nested as `{"profile": {...}}` — a flat object
(no top-level `"profile"`) is rejected with `status: "error"` and an `expected_shape` field.
Fill it with the user's real answers (the numbers below are placeholders):

Prefer `profile.holdings_v2` for structured cash and positions without model parsing.
Use a JSON serializer and a private file with owner-only permissions. Never paste
user answers into a shell command. Delete the temporary file after use.

```json
{"profile":{"name":"Example","risk_tolerance":"Balanced","holdings_v2":{"cash":{"CNY":500},"holdings":[]}}}
```

```bash
bash "<skills-dir>/invest/scripts/run.sh" init --from-stdin < "/absolute/path/to/private-onboarding.json"
```

If the user prefers `holdings_description`, the configured model service receives
the entire text, including quantities, costs and cash. The CLI reports the destination
before writing or sending when approval is missing. Show the user the origin and
request permission for this transfer. Only after explicit approval, add
`--allow-llm-origin ORIGIN` to this invocation. Never store approval in the profile.
A configured key alone gives no permission to send holdings.


- `current_assets.cash_cny` / `aud_cash`: the cash the user mentioned in Q3 — this is what
  gets recorded when there is no LLM key (or the parse fails) on a fresh install. Positions are
  never paid out of it: without a key they are added later with `buy --existing-position`.

Returns JSON:
```json
{
  "status": "ok",
  "completion": "completed_full | completed_partial",
  "holdings_parse_note": "...",  // natural-language parse result, **show it to the user**
  "parsed_holdings_for_user_review": { ... },  // present when the LLM parsed holdings
  "next_step": "..."
}
```

### 4. Confirm + hand over

After it finishes:
1. Render `holdings_parse_note` to the user (so they can confirm the parse is correct)
2. Run `doctor` again to confirm status: "ready". Its `scheduler` check tells you whether the
   background scheduler (news queue, price sentinel, NAV snapshots, backup) is running: the
   openInvest MCP server starts one by itself within ~5 minutes of onboarding while the host runs.
   If the user wants it to keep running when the host is closed, run `run.sh service install`.
3. Make sure every holding is tracked: for each symbol `status` lists, run
   `run.sh track_asset --symbol <S>` (idempotent; keeps the strategy's per-trade cap). The daily
   committee, the price sentinel and news-triggered re-runs only cover tracked assets (`target_assets`),
   and `init` does not track the positions added with `--existing-position`.
4. **Hermes only: offer scheduled jobs as an explicit opt-in.** Before any creation,
   use the [cron templates and consent checklist](hermes-cron.md) to name
   `openinvest-daily` and `openinvest-sentinel`, show each proposed schedule and time zone,
   and estimate each job's model cost for this setup. Explain which provider/data and private
   delivery destination will be used and how to remove the jobs. Wait for explicit consent
   for the named job(s) on those terms. Installing or setting up the plugin is not consent.
   If the user declines, is silent, or approves only one, leave all unapproved jobs unchanged.
   List existing jobs first and skip any whose name already exists. If the host cannot run
   an approved job with the current permissions, stop rather than silently broadening trust.
5. **Tell the user** that interactive setup is complete and report only which jobs were
   actually created, skipped or left disabled. Declining jobs does not prevent interactive
   portfolio use.

## Error handling

- **`"existing portfolio left unchanged"` / `"v2 write failed"`** (check first; it wins over the item below): the portfolio already had holdings or trades, so this run wrote no cash and no holding (with `--force`, name and risk tolerance may still have been updated — see `profile_note`). Run `status` first; add only the positions missing there, with `--existing-position`. Never re-add a symbol that `status` already lists
- **DeepSeek parse timeout / no key** on a fresh install: report it to the user; the cash in `current_assets` (`cash_cny` / `aud_cash`) is still recorded (`cash_recorded` in the init JSON shows what this run wrote). Add the positions the user **already held** afterwards, one per call, with `run.sh buy --symbol S --units N --price P [-c CCY] --existing-position` (MCP: the `record_existing_position` tool; an older MCP server answers `Unknown tool` — don't fall back to `buy`) — that does not touch cash. Run `status` first and skip any symbol it already lists. A plain `buy` is a new purchase paid from ledger cash
- **`status: "error"` with `expected_shape`**: the payload wasn't nested under `"profile"` — rebuild it as shown in step 3
- **schema validation fail**: usually a wrong field type — check the error field in the `init` response
- **user_profile.json already exists**: refuse to overwrite; have the user add `--force` to confirm explicitly

## FAQ

### Q: I swapped DeepSeek for Qwen / Zhipu and it doesn't work
A: When editing `.env`, **the model name must change too**:

```env
LLM_API_KEY=...
LLM_BASE_URL=...
LLM_MODEL=qwen-max         # ← don't forget this
```

Changing only the API key + base_url while the model stays `deepseek-chat` → the
upstream returns 400 "model not found". Every provider names its models differently —
check the provider's own site.

### Q: The committee decision replay is blank after a run
A: Check whether the `memory/.committee/<today>/<asset>.md` file was generated. If
not, something failed during the call — run `run.sh doctor` and see which item's
hint is red.

### Q: The code seems older than the demo site
A: Update the plugin through the agent's plugin manager (the backend version is pinned in
`run.sh` and moves with each plugin release; for a git-clone install, `git pull`). openInvest is still
iterating quickly.

## References

The [detailed local onboarding guide](../../invest/references/onboarding.md) lives alongside the launcher in the `invest` skill.
