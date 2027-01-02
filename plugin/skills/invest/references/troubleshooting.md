# Troubleshooting (read when doctor is all green but things still fail)

## Hermes keeps an older openInvest plugin

Check `hermes --version` and the plugin's `requires_hermes` field. The
[SDK](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/sdk-guide/)
entry needs Hermes 1.1.0 or later. Older hosts can keep their existing plugin.
After upgrading Hermes, retry `hermes plugins update openinvest` if the catalog
has a newer compatible release. Keep the existing connection and ledger.
The MCP server can still be used independently of the plugin.

## The local Hermes digest is missing on Windows

The optional digest runs only in a local CLI session with local mode selected
and digest injection enabled. Check that the Windows host can find `uvx.exe`
and a native Bash on its PATH. A standard Git for Windows installation with
its `cmd` directory on PATH also works. The hook skips the Windows Subsystem
for Linux launchers in system directories because they use a different path
format. If no native Bash is available, the session continues without the
digest. Remote sessions never launch this local command.

## `status` succeeds but live prices are 0 or missing

**Cause**: yfinance is rate-limited, or the asset's market is closed and the DB cache fallback
hasn't been built.

Look at the returned quotes — each carries an `is_stale` flag. `true` means the price came from
the local DB cache (`db/market_data.db`), not live data.

**Fix**: tell the user "the live data source is unreachable; showing cached data (X days old).
Try again in a few minutes, or check whether `db/market_data.db` is being updated regularly."

## `prepare_committee X` returns `{"error": "asset X not in strategy.target_assets"}`

`prepare_committee` only works on assets in `strategy.target_assets`. To analyze an untracked
symbol, add it with `run.sh track_asset --symbol X --max-single-invest-cny N` (MCP `track_asset`)
— see `references/adding-assets.md`. A holding row does not do this: neither `buy` nor a
tracking-only `POST /api/holdings` touches `target_assets`. If the user holds X but `run.sh status`
doesn't list it, also record it with `buy ... --existing-position` (no cash deducted); if `status`
already lists it, don't — that would count it twice.

The committee can analyze an asset whether or not it's held, but it needs the `target_assets`
config (cap / fee / channel info).

## Worker (`Agent` call) errors with "no such tool"

You are not inside Claude Code (or the current context has no `Agent` tool). Skill mode requires
an orchestrator that can spawn workers.

**Degraded fallback**: single-conversation 6-role output. Read `prompts.{macro_strategist, quant_round1,
risk_round1, quant_round2_after_risk, risk_round2_after_quant, cio}` from the brief, then write
all 6 sections inline (you play every role yourself). Use the same `=== MACRO ===` /
`=== QUANT_R1 ===` / ... separators. `save_committee` accepts both formats.

The fallback loses true context isolation (information bleeds across roles inside your single
context) but at least produces a verdict.

## `save_committee` rejects the input

Most common causes:
- One of the 6 section headers is missing (`=== MACRO ===` etc.)
- A header is misspelled
- The CIO section is empty (you forgot to write it)

The parser is strict because the saved file is consumed by Dreaming and by the `decisions` /
`explain_decision` decision replay. Check that all 6 sections are present, then resend.

## Same-day check says a verdict exists but you never ran one

Check who wrote it:

```bash
head -5 "$INVEST_HOME/memory/.committee/$(date +%F)/<SYMBOL>.md"
```

The frontmatter contains `Provider: claude (skill mode)` or `Provider: deepseek`. If it's
`deepseek`, the cron `daily_report` has already run and written a verdict — you should read that
one and present it to the user. Only rerun if the user explicitly wants the Claude perspective.

## Remote mode (INVEST_API_BASE) forwarding errors / can't reach the hub

`.env` has `INVEST_API_BASE` set but subcommand forwarding fails. Check the hub machine:

1. `ps aux | grep uvicorn` — is web_api running on :8765 on the hub?
2. `curl $INVEST_API_BASE/api/health` — does it return 200? (If the hub has auth enabled,
   include `Authorization: Bearer $INVEST_API_TOKEN`)

## `.env` has a DeepSeek key but `daily_report` still returns 401

The key is most likely mistyped or revoked. Have the user check it on
https://platform.deepseek.com/api_keys (the key list shows whether it is still active) and
reissue one if needed, then put the new key in `.env`.

## Deeper failures

[docs/wiki/09-troubleshooting.md](https://github.com/longsizhuo/openInvest/blob/main/docs/wiki/09-troubleshooting.md)
(in the project repository) has a complete catalog of 10 symptom classes → fixes.
