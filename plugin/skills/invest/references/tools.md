# Tool Catalog (CLI subcommands, MCP account tools and Web API endpoints)

> This file is the **tool documentation** — SKILL.md only covers workflow (issue #133 Decision 6:
> Tool Usage is delegated to MCP schema auto-discovery; the Skill shrinks to the orchestration protocol).
>
> - **MCP users** (Claude Code plugin / Codex MCP) get auto-discovered schemas. Use them with the notes below.
> - **CLI/REST agents** (Gemini / Cursor / scripts) can use the command and endpoint references in this file.

## MCP account analytics and corrections

| MCP tool | Arguments and result |
| --- | --- |
| `performance` | Account TWR for 30 days, year to date and since inception, XIRR, drawdown, benchmark and valuation boundaries. Check `status` and `data_quality` for missing or insufficient history. |
| `correlate` | Optional `symbols` defaults to holdings and watchlist. Up to 30 symbols and 30–365 calendar days, with 90 days by default. Returns the Pearson matrix, sample counts, pairs with absolute correlation at least 0.7, and reasons for unavailable results. Each pair needs 20 shared return dates. |
| `portfolio_brief` | Offline digest with holdings, watchlist, recent verdicts, pending work and discipline counts. Allocation drift is measured against the strategy's invested and cash targets using cached valuations. |
| `delete_holding` | Pass `symbol` and `confirm=false` to preview. Pass `confirm=true` to delete the row, including a positive balance. An optional `reason` is recorded in the private ledger history. Pending fund orders block deletion. |
| `import_holdings` | Supply `rows` or literal `csv_text` with a header. Each position requires `symbol` and positive finite `units`. Optional fields include `kind`, `avg_cost`, `cost_currency`, `unit_label`, `channel` and `display_name`. The limit is 500 rows and 256 KiB. The default `dry_run=true` previews additions, conflicts and row errors. Explicit `dry_run=false` adds missing symbols atomically after validation. Check `skipped_zero_units` against the ledger, watchlist and pending orders before correcting older records. |

The three read tools use SQLite read transactions, including committed updates still in the write-ahead log. SQLite may create coordination sidecars in writable directories. If read-only permissions block WAL access, a checkpointed database with an empty or absent WAL can still be read. For a queue with a nonempty inaccessible WAL, `portfolio_brief` marks `pending_stale` and returns a null count.

For Hosted calls to the two write tools, use distinct `idempotency_key` values for previews and commits. Reuse a key when retrying the same call. Local MCP accepts the same keys as optional arguments.

## Supply-chain discovery

Run `openinvest discover-supply-chain "800G optical transceiver" --json` or call `discover_supply_chain(theme="800G optical transceiver")` on the local MCP server. Use headlines from `radar_brief` as themes. Discovery can also return related local TrendRadar headlines when the feed is configured.

Both entry points require `OPENINVEST_SEC_USER_AGENT` in the process environment, with a printable ASCII application identifier and a monitored contact email address for SEC EDGAR Fair Access. Missing or invalid configuration stops the request before any SEC calls.

The SEC search covers up to five years of filings. An ISO date includes that Eastern filing day, capped at the current Eastern date. An ISO timestamp with a time zone admits only completed Eastern filing days. Historical queries require a cached SEC company directory observed by the cutoff and return `directory_unavailable_as_of` if none is available. Live searches exclude current holdings and tracked symbols by default. Passing `as_of` skips all current-ledger reads. Without a historical portfolio and watchlist snapshot, a requested exclusion returns unfiltered candidates with `watchlist_status="unavailable_as_of"`, `watchlist_excluded=false` and a degraded status. To request an unfiltered list explicitly, use `exclude_watchlist=false` or `--no-exclude-watchlist`.

The optional USD screen checks up to eight candidates for market capitalization and estimated daily dollar volume. The estimate multiplies the quote price by average daily share volume, and `liquid` starts at USD 1 million. Explicit `as_of` uses only cached quotes observed by that cutoff. Missing values appear as null, and provider or storage failures appear in `errors` and `degraded`.

Discovery uses the local account and is unavailable in advisory mode. Each discovery with candidates attempts to append an audit snapshot of the returned evidence and available quote observations to the account's `db/supply-chain-discovery.sqlite3`. The result reports `audit_snapshot_status` and an `audit_snapshot_id` when available. For a selected candidate, use `track_asset` if it is outside the strategy, then `prepare_committee` or `run_committee` for fundamental and risk review.

## Subcommand overview

| Command | Path | Use for | Returns |
|------|------|------|------|
| `quality_status` | Read only | Inspect evidence eligibility, prolonged HOLD, failed inputs and review-plan alerts | JSON health and alerts |
| `operational_reconcile --plan-file FILE [--apply --operator NAME] [--bootstrap-dispatches]` | Owner maintenance | Preview or apply hash-bound historical incident dispositions; never grant source, learning or trade eligibility | JSON actions and evidence |
| `collect_news` | Source capture only | Capture immutable original responses, resume per-source coverage and enqueue versioned raw news; `--since` with timezone required on first use; `--inspect-pending` lists unresolved source locators without fetching | Source coverage, unresolved inputs and handoff state; no model calls |
| `event_history` | Read only | Query this instance's qualified current events and original sources without raw SQL; never treat last ingestion or keyword matches as coverage or a duplicate veto | Current source versions, truncation flag and no claimed scan watermark |
| `source_snapshot SNAPSHOT_ID` | Read only | Verify an exact captured source version and its application-issued locator in this instance | Original input, acquisition proof and processing state; no learning approval |
| `committee_review CONTEXT_ID` | Read only | Recover the exact saved transcript and issued review packet after a task boundary; no model call or completion acknowledgement | Bound provider/model, request hash and resume status; an absent original is audit-only and cannot be guessed |
| `doctor` (MCP: `doctor` tool) | Universal | Mandatory first step | JSON, `status: "ready"` or `"needs_setup"`. `needs_setup` only when memory isn't initialized (or `portfolio.md` is still v1). A missing LLM key / mail credentials / `.env` never changes it: those `checks` carry `optional_for_coordinator` / `optional_for_email` (Coordinator needs no key; `direct_ready` says whether Direct does). A `warning` check (`gold_booking`: legacy GC=F row not in CNY per gram, which also makes the daily DCA fail) is a data fix, not an onboarding gap — it never changes `status` |
| `init [--from-stdin] [--force]` | Universal | **Not used in this skill** — first-time installation goes through the `invest-setup` skill | — |
| `status` | Universal | View portfolio | cash + holdings + live prices + P&L + `performance` (same block as below); each `all_holdings[]` row carries `alerts` (the user's per-asset alert lines with `distance_pct` / `breached` / a ready-made `text` such as "距 price_below 还有 3.2%"; empty list = none set; a tracked asset with lines but no holding row shows as an `is_tracking_only` row) |
| `performance` | Universal | Real-account performance: "how am I doing / 我的收益率 / 跑赢大盘没" | TWR 30d / YTD / since inception, XIRR (money-weighted, needs ≥30 days), max drawdown with peak→trough dates, annualised volatility, return vs the configured benchmark (`portfolio.benchmark_symbol`, default 510300.SS) and `data_quality` (forward-filled days, cost-fallback symbols, `unreconciled` = opening position inferred from `portfolio.md` − ledger) plus `price_basis` per symbol (`raw` = split-adjusted price without dividend adjustment, used once `close_raw` is backfilled so ledger dividends aren't counted twice; `adjusted` = fallback, also always for gold-per-gram and OTC funds). `{"status": "insufficient_history"}` until the ledger spans 2 trading days. Base currency, zero LLM |
| `strategy` | Universal | View strategy | target_assets + Dreaming insights |
| `user_action_plan [--research-bundle-ref FILE]` | Read only | What should I do now? | Proposed whole lots, fees, risk changes and blockers. A cache hit adds read-only Chronos-Bolt intervals. Signed references take precedence. Use the row's `plan_ref` when recording the user's response. |
| `confirm_position_limits SYMBOL --held-units N --sellable-units N --lot-size N --kind equity\|etf --currency CCY --observed-at TIME` | Account write | Confirm the share count, sale availability and board lot displayed by the user's broker | Provide the original observation time with timezone. Explicit zero can confirm an empty tracked position. |
| `set_allocations --action-plan-policy FILE` | Strategy write | Save the user's confirmed limits and brokerage charges for the plan | Replace the policy with JSON containing `currency` (e.g. USD), `cash_floor` and `remaining_loss_budget` in that currency, `stress_loss_fraction`, explicit `prohibited_buys` and `prohibited_sells` ticker lists, and `fee_rates` by exact ticker. Each fee entry has `buy` and `sell` fractions of trade value (0.001 = 0.1%). Omit tickers with unknown, flat or minimum charges. Optional `risk_budgets` are target portfolio risk contribution shares by ticker and must sum to one. |
| `user_alpha_scoreboard [--days N] [--window-days 1\|7\|30]` | Read only | How did my choices compare with the plan? | System, user and passive net results by evidence and currency. Missing results are null. |
| `history [-n N]` | Universal | View the transaction log | last N trades + committee verdicts |
| `live_prices` | Universal | Background market data | VIX / TNX / USDCNY / AUDCNY / NDQ / GC=F |
| `discipline` | Universal | "what did the committee block / how is my discipline" (委员会拦了什么/纪律如何) | inaction rate (HOLD share of **live** verdicts) + count of blocked impulsive actions + counterfactual money saved/lost (read-only, zero LLM, aligned with ADR-023). Equivalent to `GET /api/discipline` |
| `decisions [--days N] [--symbol S] [--verdict V] [--limit N]` | Universal | "how many recommendations did I follow / which ones weren't executed" (我听了几次建议/哪些没执行) | verdict↔intervention↔execution↔outcome join + adoption rate (read-only, zero LLM). Lists the newest 20 by default (`--limit 0` = all); `count` / `summary` cover every match. Same data as `GET /api/decisions` (issue #133 Decision 9) |
| `explain_decision DECISION_ID` | Universal | "why was today's verdict HOLD / why did it tell me to sell" (为什么今天是 HOLD/为什么让我卖) — replay one past verdict. `DECISION_ID` is the UUID printed by `decisions`; unique legacy day/symbol references also work. For a UUID on a remote hub use the MCP transport | verdict / confidence / alloc_cny + `confidence_lookup` (quote this next to the verdict, not the self-reported confidence) + the full 4-role debate `transcript_markdown` with the CIO memo (render it) + `path_snapshot` (may be null; always null in REST remote mode, whose hub endpoint doesn't serve it). Read-only, zero LLM. Same output as MCP `explain_decision` |
| `ingest_event` | Write | Agent feeds news into the event ledger (severity grading, idempotent). Pass your own `--claim --stance --severity` to normalize without a backend model. For a release with quoted actual and consensus values, supply their source comparison as JSON. Holding-relevant severity ≥ mid non-neutral items auto-trigger a rate-limited committee re-run (`committee_task_id` in the result; `queued:<id>` in agent mode); disabled in advisory mode | `--title --url [--snippet --source --ts --claim --stance --severity --symbols --entities --event-type --source-snapshot-id --release-comparison JSON]` |
| `pending_news` | Read/write | Agent mode (keyless backend): news the backend fetched but did not normalize. `ingest_event` the relevant ones with your own claim/stance/severity; pass the rest to `--dismiss`. Items expire after 48h | `[--limit N] [--dismiss URL ...]` |
| `pending_committees` | Read | Agent mode: committee re-runs that events / price moves requested. For each: `prepare_committee` → roles → `save_committee`; done once a newer verdict is saved. Expire after 24h | — |
| `record_feedback DECISION_ID FEEDBACK_STATUS [--reason ENUM] [--display-confirmed] [--idempotency-key KEY]` | Universal, write | Record acceptance, partial acceptance, decline, deferral or no response | Reuse a key for retries and a fresh key for corrections |
| `record_execution DECISION_ID [--rejected] [--reason "..."]` | Universal, write | Write back when the user says "I didn't buy / I bought it" (我没买/我买了) | Pass the original `--plan-ref` to register the priced plan. Cite `--trade-ids` or pass `--reported-fills JSON` with each fill’s side, units, price, currency, actual total fee and timezone-aware executed_at. Use `--fill-status partial` for a partial fill. Self-reports record execution evidence without booking money. Equivalent to `POST /api/decisions/execution` |
| `what_if [--symbol X --pct N \| --gold-pct N \| --ndq-pct N]` | Universal | "how much do I lose if X drops Y%" (X 跌 Y% 我亏多少) | Arithmetic scenario, no LLM |
| `rebalance_plan [--mode hybrid\|cash_only\|sell_to_rebalance] [--band-pct N]` | Universal | "do I need to rebalance / what should I buy or sell to get back to target" (要不要再平衡/该买卖多少) — compares holdings with `strategy.md` targets (`target_assets[].target_pct`; assets without one split `target_allocation_stock` equally, marked `target_source: equal_split`). Equivalent to MCP `rebalance_plan` | List only, places no order: `rows` (per asset: current/target/drift pct, `action` BUY/SELL/NONE, `amount` in base currency, `units` rounded down to whole lots — A-share 100, convertible bond 10, off-exchange fund by amount, HK/others 1 with `lot_note`, `reason`), `totals` (cash_after / turnover / n_trades), `unmanaged`, `warnings`. Within ±band (default 5pp) → NONE. Modes: `cash_only` spends only cash above the target cash ratio and never sells; `hybrid` (default) uses that cash first and sells overweights only to cover the gap; `sell_to_rebalance` sells every overweight back to target. Read-only, zero LLM |
| `rebalance_plan --target-vol V --fee-bps B [--frequency daily\|weekly] [--shrinkage L]` | Universal | Preview scaling today's held positions to an annual volatility (0.10 = 10%). Uses the same mode and drift band as above. Supply a one-way proportional transaction cost in basis points. A recorded sell fee overrides that estimate on sales. | Compare `risk.current.volatility`, `risk.theoretical.volatility` and `risk.achievable.volatility`. The last uses projected orders, native cash settlement, fees and post-fee NAV. `gap` is requested minus estimated volatility. The response contains the input snapshot. Coverage needs 20 common, completed, exact-duration intervals. Different exchange closes or missing FX can leave the account without an estimate. |
| `correlate --symbols A,B[,C...] [--period 6mo] [--with-llm]` | "btw" side-query | The user **asks in passing** "do A and B move alike?" (A 跟 B 像不像) (no writes to memory/.committee; pure query, returns results) | pairwise correlation matrix + sector + macro linkage |
| `research_bundle get\|resolve\|preview` | Local research | Fetch a signed public universe, resolve its point-in-time use, or size its reviewed weights against local account and policy JSON. Each operation requires an explicit `--as-of` with timezone | Pinned reference, qualified view, or read-only feasible plan |
| `research_bundle publish ARCHIVE` | Research publisher | Build from the public universe's local close archive and sign an immutable release in a local mirror | Pinned reference with the canonical payload SHA-256 |
| `research-cache warm --symbols SYM ...` | Server operator | Warm the shared Chronos-Bolt cache after market close. Requires the `research-models` extra. Use the same `OPENINVEST_SHARED_CACHE_DIR` as the service workers | Per-symbol cache status or skip reason |
| `prepare_committee SYM [--research-bundle-ref FILE]` | Coordinator | Get the brief for the 4 subagents. An explicit reference from `research_bundle get` takes precedence over an available shared Chronos-Bolt interval | brief JSON + 6 prompt sections |
| `save_committee SYM [--provider P] [--model M]` | Coordinator | Persist the transcript to disk. Pass `--provider` (your brand) and `--model` (the model that plays the 4 roles); the scorecard buckets by `<provider>:<model>`, omitted model = `unknown` | 4-section output via stdin → markdown |
| `run_committee SYM [--force] [--research-bundle-ref FILE]` | Direct | One-shot full committee. When using research, pass the reference cached on the account instance | verdict JSON + CIO memo |
| `deposit -c CCY -a N` | Universal, write | Deposit cash (any currency) | JSON new balance |
| `withdraw -c CCY -a N` | Universal, write | Withdraw cash; errors on insufficient balance | JSON new balance |
| `buy --symbol S --units N --price P [-c CCY] [--kind etf/equity/...] [--existing-position]` | Universal, write | Add to / open a position (weighted average cost), paid from ledger cash (refuses if cash is short). `--existing-position` (MCP: separate tool `record_existing_position`; an older MCP server answers `Unknown tool` — don't fall back to `buy`): record a position the user held **before** onboarding that `status` doesn't list yet (re-adding a listed symbol counts it twice) — cash unchanged, history `funding_source: external_funding`, `source: skill_cli:existing_position`; refused in REST remote mode. Does not add the symbol to `target_assets` (that's `track_asset`). **Gold = `GC=F` only in CNY per gram** (`-c CNY --kind metal --unit-label 克`, `--units` = grams, `--price` = CNY/gram); any other currency/unit is rejected with the correct form | JSON action + estimated cost + `funding_source` |
| `sell --symbol S --units N --price P` | Universal, write | Reduce a position (returns cash per the holding's cost_currency) | JSON remaining units |
| `record_dividend --amount N -c CCY [--symbol S] [--kind dividend\|interest] [--tax-withheld T] [--reinvest [--reinvest-price P]] [--trade-date D] [--note T]` | Universal, write | Record reported dividend/interest data. A real-book reinvestment requires the reported fill price; without it, save an observation/projection and leave cash, holdings and the execution journal unchanged. Only an explicitly simulated book may use a market reference for a simulated fill. Internal income is not an external deposit. Pass the real date when back-filling | JSON reported income, actual write status or pending confirmation |
| `record_fee --amount N -c CCY [--kind fee\|tax] [--symbol S] [--trade-date D] [--note T]` | Universal, write | Record a fee (account fee, remittance, standalone commission) or `--kind tax` (e.g. dividend tax settled afterwards): cash − N, an account cost not a withdrawal. Errors if the currency's cash is lower than N. Trade commissions need no entry (buy/sell already book the trade) | JSON new balance |
| `record_split --symbol S --ratio R [--trade-date D] [--ledger-only]` | Universal, write | Record a split / reverse split: units × R, average cost ÷ R, cash unchanged. `R` = new/old (10-for-1 → 10; 1-for-10 → 0.1). `--trade-date` = ex-date: account performance restates earlier trades to post-split units from it. **Refused** when the ledger already has trades/corrections for S on or after `--trade-date` (they were booked in post-split units, so multiplying the whole snapshot would invent shares); if the snapshot units are already post-split, add `--ledger-only` (writes the ledger row only, units/cost untouched). Not idempotent without `--idempotency-key` (a second call multiplies again). Afterwards run `backfill_raw_close --symbols S` if the account is older than 2 years | JSON new units + average cost + `follow_up` |
| `record_return_of_capital --symbol S --amount N -c CCY [--trade-date D]` | Universal, write | Record a return of capital: cash + N, average cost − N/units (a cost reduction, not income), units unchanged; cost floors at 0 (`excess_over_cost` reports the rest). Currency must equal the holding's cost currency | JSON new average cost |
| `place_fund_order --symbol FUND:NNNNNN --amount N [-c CNY] [--order-ts ISO] [--note T]` | Universal, write | Off-exchange fund purchase, step 1: cash − N now, the order is tracked as in transit (`holding.extra.pending_orders`, listed in `status.pending_fund_orders`). Total assets are unchanged (in-transit counts at face value). `--order-ts` = when the order was placed, Beijing time ISO (default now): before 15:00 on a trading day → priced at that day's NAV, otherwise the next trading day's (`nav_date`); expected confirm date = pricing day + lag trading days (QDII / FOF slower, from the fund profile; `fund.confirm_lag_days`), Mon–Fri calendar, no holiday table → an estimate (`calendar`, `lag_source` say so). A `510300.SS`-style exchange code is refused (use `buy`). Takes `--idempotency-key` | JSON `order_id`, `nav_date`, `expected_confirm_date`, new cash balance |
| `confirm_fund_order --order-id ID [--nav N] [--fee F]` | Universal, write | Confirm reported execution only with explicit actual NAV and fee; use `--fee 0` for a known zero fee. Missing details or the automatic job only save a NAV projection and return `pending_execution_confirmation`; no shares are minted. Already terminal requests remain idempotent. NAV not yet available returns `pending_nav` | JSON confirmed client record or pending observation |
| `record_balance_observation --reference-symbol S --as-of ISO --source-text-file FILE --source-locator LOC --idempotency-key K [--reported-value V --value-currency CCY] [--reported-quantity Q --quantity-unit U --native-instrument S] [--reported-cost C --cost-currency CCY]` | Universal, write | Record original client balance evidence. Value, native quantity and average cost per native unit are independent; never infer quantity from value/proxy price. Historical or mismatched observations stay audit-only. A current native quantity/cost observation may update the absolute field, never cash or old execution/return eligibility. `--source-text` is an alternative to the private source file | JSON sealed observation and field-specific status |
| `cancel_fund_order --order-id ID` | Universal, write | Cancel an order still in transit (cash returns). A confirmed order is refused — use `sell` | JSON cash returned |
| `backfill_raw_close [--symbols A,B]` | Operator (run once after upgrading) | Backfill `daily_prices.close_raw` (raw close, split-adjusted but not dividend-adjusted) for existing market-DB rows: networked yfinance `period=max`, UPDATE-only, idempotent. Default = holdings + `target_assets`; OTC funds and the gold-per-gram proxy are skipped (no dividend-free series / no dividends). Without it every symbol stays `price_basis: adjusted` | JSON per-symbol `updated` / `null_rows` |
| `delete_holding --symbol S [--force]` | Universal, write | Delete a holding row (units must be 0, or use --force) | JSON deleted |
| `import --allow-llm-origin ORIGIN [--file F \| --text T] [--commit]` | Universal, read/write | Free-text/CSV holdings description → LLM-parsed structured holdings (broker-position paste, bulk entry). Preview-only by default; `--commit` performs a non-destructive write (only adds new symbols; cash only fills currencies currently at 0; re-importing is idempotent). Equivalent to POST /api/holdings/import. `parsed.warnings` (present only when non-empty) names funds whose amounts could not be converted. Rows without a positive quantity are skipped. Check `parsed.rejected_holdings` and the commit summary before confirming additions | JSON `{parsed, committed, summary?}` |
| `config [--set KEY VALUE] [--clear KEY]` | Universal, read/write | Read/modify the whitelist of API-configurable parameters (concentration_lens / **cash_opportunity_cost_rule** (opportunity-cost rule, default OFF, ADR-024) / risk_profile / gold_defense_dca / dreaming.llm_verify / **dca.auto_dca_enabled / dca.auto_dca_amount_cny** — auto-DCA switch and amount, ADR-018 / **event.watch_schedule** — event_watch scan-window crontab (interpreted in Asia/Shanghai; default Beijing 8:00 to 2:30 next day; the scheduler picks changes up automatically within ≤10 minutes, no restart needed) / **event.sentinel_enabled / event.sentinel_atr_mult / event.sentinel_cooldown_min / event.sentinel_schedule** — price-anomaly sentinel (vertical-move detection; sends an alert email first, then triggers the committee, ADR-025): master switch / trigger multiple (× daily ATR, default 0.8) / cooldown minutes for the same symbol + same direction (default 120) / scan-window crontab (default every 5 minutes). There are also several event.*/staleness.* keys — see GET /api/config for the full list). No args = read everything. Equivalent to GET/PUT /api/config (ADR-017) | JSON of all effective values |
| `maintenance cleanup [--dry-run\|--apply] [--keep N] [--days D]` | Operator (not for daily agent use) | Prune `memory/*.bak.<timestamp>` backups (keep newest N per family OR younger than D days; defaults 20 / 7) and stale `*.lock` sidecars. **Dry-run by default** (counts only); `--apply` deletes. Local only — works on this machine's data dir even when `INVEST_API_BASE` is set | JSON with per-category counts |
| `brief [--text]` | Host hooks (read-only) | Offline ledger digest for the host agent: holdings, watchlist, today's committee verdicts, pending news / committee runs, whether the background scheduler is running. No network, does not mark queues as drained, hides holdings in advisory mode. Plugin hooks inject `--text` at session start so the agent knows a question about a held symbol belongs here | JSON (default) or one paragraph of text |
| `service install\|uninstall\|status` | Operator (optional) | Run the background scheduler (news queue / price sentinel / NAV snapshot / auto-backup) as a user-level service that starts at boot: systemd `--user` on Linux, launchd on macOS (macOS not field-tested). **Not required**: a stdio `openinvest-mcp` starts an embedded scheduler on its own while the host agent runs and stops with it; the service just makes it independent of the host. Only one scheduler runs per data dir (`db/.scheduler.lock`) — the service evicts the embedded one. Rerun `install` after a backend upgrade. Disabled in remote mode (the hub runs it) | JSON `unit_path` / `steps`; `status` → `installed` / `running` (mode, pid, version) |
| `track_asset --symbol S [--display-name N] [--channel C] [--max-single-invest-cny N] [--price-offset-pct P] [--sell-fee-pct P] [--target-pct W] [--alert-price-above P] [--alert-price-below P] [--alert-day-drop-pct X] [--alert-day-rise-pct X] [--alert-drawdown-from-cost-pct X]` | Universal, write | Add or update a tracked asset in `target_assets` (committee coverage; places no order, touches no holdings). A new asset without `--max-single-invest-cny` inherits the strategy's single-entry cap; on an update, pass only the fields you change. `--target-pct W` (MCP `target_pct`) = this asset's target weight as a 0–1 share of **total** assets, read by `rebalance_plan`; the weights of all tracked assets must sum to ≤ `target_allocation_stock`, otherwise the write is rejected and the error shows the current sum. `--alert-*` (MCP `alert_price_above` / `alert_price_below` / `alert_day_drop_pct` / `alert_day_rise_pct` / `alert_drawdown_from_cost_pct`) = per-asset alert lines the price sentinel checks every few minutes (price lines re-alert at most once per 24h; `day_*` lines once per market trading day — on a closed market they still describe the last session), stored in `target_assets[].alerts`: `price_*` in `status.current_price`'s unit, `*_pct` in percentage points (3 = 3%), `drawdown_from_cost` only for held assets; each flag overwrites just that line (clear with `set_allocations --alert`). **Delivery needs `INVEST_EVENT_ALERT=1` on the server (default off — otherwise a hit is only logged, nothing is sent); a hit never starts a committee run** | JSON |
| `untrack_asset --symbol S` | Universal, write | Stop tracking an asset (removes it from `target_assets`; holdings are not touched) | JSON |
| `set_allocations [--stock X --cash Y] [--target-pct SYMBOL=W ...] [--alert SYMBOL:RULE=V ...]` | Universal, write | Set the target stock / cash ratios (0–1 each, pass both) and/or per-asset target weights (`--target-pct`, repeatable; MCP `target_pcts` map; `SYMBOL=none` clears one; the symbol must already be tracked) and/or per-asset alert lines (`--alert GC=F:price_below=900`, repeatable; RULE ∈ `price_above` / `price_below` / `day_drop_pct` / `day_rise_pct` / `drawdown_from_cost_pct`; MCP `alerts` map `{symbol: {rule: value}}`; `SYMBOL:RULE=none` clears one line, `SYMBOL=none` clears all of that symbol's; unnamed lines are left alone). Everything in one call is validated and written atomically — lower the stock target and the weights together, or the intermediate sum would exceed it and be rejected | JSON |
| `news_sources [--add NAME URL] [--remove NAME_OR_URL]` | Universal, read/write | No args: list news sources (built-in + your extra RSS feeds). `--add` adds a feed after a live probe; `--remove` deletes one of your extra feeds | JSON source list |
| `event_check [--live] [--recall SYMBOL]` | Universal | Run one news-sentinel scan. Dry-run by default (no email, no committee); `--live` sends alerts and triggers the committee; `--recall SYMBOL` only tests event recall for that symbol | JSON summary |
| `kb {export,sync,search,ingest,lint} [...]` | Universal | Compile (`export`), index via `qmd` (`sync`), hybrid-search (`search`), ingest (`ingest`), or validate (`lint`) the OKF Knowledge Base Wiki under `memory/kb/` | JSON result |
| `radar {brief,status} [...]` | Universal | Query read-only TrendRadar + `calendar.yml` hot-topic brief with optional role isolation & private cross-scoring (`brief`), or inspect `intel` / TrendRadar / `qmd` status (`status`) | JSON result |
| `discover-supply-chain THEME [--no-exclude-watchlist] [--max-candidates N] [--as-of ISO] [--json]` | Local discovery (MCP: `discover_supply_chain`) | Find US-listed companies in SEC EDGAR 10-K, 10-Q and 8-K filings. Use a theme from the user or from `radar_brief`. Only live queries filter current holdings and tracked assets. | JSON candidates, filing evidence, market screen, audit snapshot and committee handoff |
| `import-form4 FILE.jsonl` | Local CLI only | Import explicitly selected filings. For one complete submission use `--edgar FILE.txt` or `--from-sec CIK ACCESSION` with a verified `--filed-at ISO`. Only the latter fetches from SEC and requires `OPENINVEST_SEC_USER_AGENT`. | Local SQLite import counts |
| `scan-form4 YYYY-MM-DD [--index FILE --filings-dir DIR] [--filed-times FILE] [--caps FILE] [--limit N]` | Local CLI only | Process a completed Eastern filing day. For offline daily backfill, replace `--index FILE` with `--index-archive YYYY-MM-DD.idx.gz` and supply the accompanying `.idx.json` plus original filings. Archive times require explicit opt-in during backtests. Without local inputs, the command requests the SEC daily master and filings using the declared SEC contact. Only use `--refresh-caps` with consent for SEC and Yahoo requests. | Resumable counts and a 7-day screen for USD 300M to under 10B. Exit 2 indicates incomplete coverage. |
| `backfill-form4 ZIP ... --start DAY --end DAY [--filed-times FILE] [--index-dir DIR] [--filings-dir DIR] [--plan-originals]` | Local CLI only | Use `--plan-originals` to list SEC documents without importing. For import supply verified times or daily indexes. Prefer original filings to check rounded values. Use a separate research INVEST_HOME. | Deduplicated counts, missing originals, missing times and provenance. Exit 2 flags a partial import. |
| `backtest-form4 --start DAY --end DAY --as-of DAY --sessions FILE --prices FILE --caps FILE [--details]` | Local read-only CLI | Measure 30/90 calendar-day returns from the next session close versus IWM or --benchmark. Pass --all-caps instead of --caps for the control. Use --allow-index-times only for conservative daily research. Add --amendment-quarters ZIP... and --index-dir DIR for a separate Form 4/A sensitivity check. | Gross excess distributions in percentage points, exclusions and optional filing links. Review amendment gaps on exit code 2. |
| `discovery-radar [--as-of ISO] [--window-days N] [--min-score N] [--min-cap-usd N] [--max-cap-usd N]` | Local read-only discovery (MCP `get_discovery_radar`) | Find clusters among imported filings visible at the cutoff. Optional USD market-cap bounds include the lower bound and exclude the upper bound. | JSON research leads with filing links and coverage counts when filtered |
| `daily_report` | cron | Full daily report over all tracked assets, with email. Burns LLM tokens — **do not run it proactively in conversation** (see SKILL.md constraints) | report |
| `autopilot_daily` | cron (operator, separate `INVEST_HOME` only) | Paper-account daily flow: `daily_report` (no email) → `paper_autopilot` (books today's directional verdicts on the local ledger at the day's close; **no-op unless `autopilot.enabled`**, never places real orders) → `verdict_review`. Burns LLM tokens and writes the ledger — **never run it in conversation or against a real account's `INVEST_HOME`**; see `experiments/paper_autopilot/` | JSON per stage |
| `ibkr_autopilot {pick,decide,submit,reconcile,daily,committee,status,news,news_check,brief} [--force] [--picks JSON\|--picks-file F] [--orders JSON\|--orders-file F] [--batch N] [--kind decide\|pick] [--symbols A,B] [--days N] [--article PROVIDER:ID]` | cron (operator, separate IBKR `INVEST_HOME` only) | **Places REAL orders** in the configured Interactive Brokers account when `ibkr.enabled` is on and `ibkr.dry_run` is off (default dry run = `whatIfOrder` only; `ibkr.*` is not settable through `config`). `pick` = LLM picks ≤5 US stocks/ETFs into `target_assets` (Mondays; `--force` now); `decide` = LLM writes today's orders, with the committee's verdicts as reference input only; `submit` = today's orders → capped DAY limit orders (+ sells holdings no longer picked; buying power = IBKR AvailableFunds, IBKR auto-converts the base currency in a cash account, commission-free — there is no explicit FX phase); `reconcile` = books the last 7 days' fills (stocks + FX legs, broker-confirmed negative cash allowed), halts on position drift; `daily` = pick → `daily_report` (no email) → decide → submit → `verdict_review`; `committee` = `daily_report` (no email) + `verdict_review` only; `status` / `news` / `brief` = **read-only** (broker snapshot / IBKR news headlines or one article / the full decision context) — safe to run in conversation; a resident agent session submits its own JSON with `pick --picks` / `decide --orders [--batch N]` (same validation as the LLM path). **Never run the other phases in conversation** — they need the local IB Gateway (weekly IB Key approval by the account holder) and move real money; see `docs/wiki/24-ibkr-autopilot.md` | JSON per stage |

**The subcommand names are a closed set — any command not in the table above does not exist.**
When you catch yourself wanting to call `get_committee_context` / `analyze_asset` / `pull_brief`
or names like that, stop and check against the table — you are most likely hallucinating a
nonexistent command name and should pick `prepare_committee` or `run_committee` instead.

All output is JSON. **Always quote numbers from the JSON**, never from the `memory/*.md`
markdown (the markdown body is rendered from the frontmatter and may lag slightly behind).

### Publishing a research bundle from archived closes

The archive is a JSON object. This excerpt shows one observation. Supply historical daily closes for every listed symbol, in the same currency and price basis.

```json
{
  "universe_id": "public-us",
  "universe_version": "us-v1",
  "universe_available_at": "2024-01-02T14:00:00Z",
  "symbols": ["AAA", "BBB"],
  "currency": "USD",
  "price_basis": "adjusted_close",
  "periods_per_year": 252,
  "observations": [
    {"symbol": "AAA", "closed_at": "2024-01-02T21:00:00Z", "available_at": "2024-01-02T21:15:00Z", "close": 102.75}
  ]
}
```

`closed_at` is the session close instant. `available_at` is when this exact price vintage first became available, including any adjustment or correction. The signed source digest binds every vintage visible at the release cutoff. The final fit uses the latest visible revision for each close. Each historical fit replays the revisions and mature labels available at that origin, beginning after declared universe membership became available.

```bash
openinvest research_bundle publish archive.json --as-of "$TRAINING_CUTOFF" \
  --version v1 --author research-team --expires-at "$EXPIRY" \
  --signing-key /private/research-key.pem --output-dir /data/public-research
openinvest research_bundle get public-us v1 --as-of "$DECISION_AT" > ref.json
openinvest research_bundle resolve ref.json --use audit --as-of "$DECISION_AT" > audit.json
openinvest research_bundle preview ref.json account.json policy.json --as-of "$DECISION_AT"
```

Use timezone-aware ISO instants. The v3 payload records the requested cutoff as `input_as_of`, the latest selected close as `training_cutoff` and the latest selected input's availability as `data_available_at`. `EXPIRY` must be later than publication. `DECISION_AT` must be at or after first publication to fetch the release, including when the training cutoff is historical. The signing key is a local, unencrypted Ed25519 PKCS#8 PEM file.

Configure the client's `$INVEST_HOME/integrity/research_authority.json` before `get`. Set `origin` to the mirror's absolute path, `public_key` to the raw public key in hex, `universes` to a map such as `{"public-us":"us-v1"}`, and `feature_version` to `regime-risk-v2`. The required `revoked_sha256` array and `approvals` object can start empty for fetch and audit.

The signed v3 `research_audit` includes unconditional, raw Regime, calibrated Regime, technical and blended forecasts for 5, 20 and 60 calendar days. The Regime model uses effective-sample shrinkage and wider quantile bands, and reports historical in-window dips, peaks and path shapes. The technical model uses trailing returns, ATR and four exposure rules (trend, mean reversion, volatility target and breakout) to fit scikit-learn quantile and downside probability models. The released distribution averages the calibrated Regime and technical forecasts. Returns are fractions and each forecast's training `n` includes overlapping label windows.

Select a v4 comparison by repeating `--model` with `internal_calibrated_regime`, `sklearn_quantile`, `chronos_bolt` or `alpha158_lgbm`. The first model supplies `return_distribution`. The signed audit keeps the parallel distributions, statistics and eligibility for every selected model. Install the CPU research dependencies from the checkout with `uv sync --locked --extra research-models` for Chronos or LightGBM. Chronos loads the pinned official checkpoint and measures only origins on or after July 1, 2025 in the comparison.

For v4, provide `execution` keyed by symbol with `basis`, `buy_fee_rate`, `sell_fee_rate` and a fee schedule `source`. Use `close_fee_schedule` for close marks, or `quoted_fee_schedule` when every vintage has a paired `bid` and `ask`. `quoted_spread_only` uses the recorded spread and zero additional charges as an evaluation scenario. Include observed `open`, `high`, `low`, `vwap` and `volume` when available for Alpha158, all prices in the declared price basis. For Chronos `n` counts context bars.

The risk audit compares diagonal shrinkage, Ledoit–Wolf shrinkage and their equal-weight covariance blend. All three use aligned 24-hour close-to-close returns shared by the universe and the archive's `periods_per_year`. Published weights target equal Euler risk under the blended covariance. A v4 release can publish separate asset forecasts when the markets lack common observations for allocation.

The OOS audit reports the paired nonoverlapping sample, Brier and pinball loss, interval coverage, Newey–West HAC rank-IC tests and cost-adjusted Deflated Sharpe across the declared trials. Risk weights carry their own prediction errors and OOS statistics against an equal-weight portfolio. Trade-return simulations enter at a later close and include round-trip costs. Each forecast uses the actual first close at or after its calendar horizon, with realized price vintages fixed when all required legs first become available.

Reviewers can reproduce both signed input hashes from the archive, the original training instant, and the publisher's code and dependency versions. The `snapshot` below contains the exact observations selected for review.

```bash
python - <<'PY'
import json
from pathlib import Path
from openinvest.core.evidence_eligibility import digest
from openinvest.services.research_publisher import build_research_snapshot, research_protocol
from openinvest.services.research_price_models import PriceModels

audit = json.loads(Path("audit.json").read_text())
snapshot = build_research_snapshot(Path("archive.json"), as_of=audit["input_as_of"])
source_hash = digest(snapshot)
assert audit["parent_hashes"][f"public_closes:{source_hash}"] == source_hash
selected = audit["research_audit"].get("selected_models")
models = PriceModels(selected) if selected else None
assert audit["protocol_sha256"] == digest(research_protocol(periods_per_year=snapshot["periods_per_year"], models=models))
PY
```

Advice requires qualified parent evidence and independent field approvals bound to the payload hash. The resolver verifies the statistical stage from the signed audit. Both predictive fields require at least 30 paired OOS observations, 80% sample completeness, positive rank IC with a Newey–West t-statistic above 2, and DSR above 0.95. Return distributions additionally require 75–85% interval coverage and at least 2% Brier skill against the as-of unconditional baseline in all three horizons. Regime-conditioned distributions also require an effective conditional training `n` of 10. Fields graded `shadow_only` are visible in `evaluate` and `audit`. Predictions from the older `regime-risk-v1` publisher have evaluation use.

Both `prepare_committee` and `run_committee` accept `--research-bundle-ref ref.json` on the instance with the verified cache. The preview sizes qualified weights against available cash, the cash floor, loss budget, fees, tradable units and lot sizes. It returns a plan without placing orders.

### Importing holdings

For screenshots, transcribe the rows and offer structured MCP `import_holdings` with
`rows` or a CSV header. This route skips the separate parsing model. Confirm the
selected ledger and any write with the user.

Local free-text and CSV parsing sends the entire input, including quantities, costs
and cash, to the configured model service. This also happens for a preview. Prefer
stdin or a private file to putting holdings in shell arguments. Remove unrelated
account identifiers first.

1. Read `GET /api/holdings/import/recipient` or use the origin reported by the CLI
   when approval is missing. Show the user the origin and fields. Never print keys.
2. Ask permission for this send. Only after approval, pass `--allow-llm-origin ORIGIN`
   to `import` or set `allow_llm_origin` in the POST body. Use the exact scheme,
   hostname and port shown. Stop if the origin changes.
3. Review the preview with the user. A new call with `--commit` sends the input
   again and writes new positions. Obtain approval for both actions.

## Web API write endpoints (agents can call these too)

**Product philosophy**: the agent (you) has access to ALL of openInvest's functionality.
**Prefer CLI subcommands / MCP tools**; only curl the endpoints below (default :8765) for
long-tail operations not covered by CLI/MCP. The Web API is marked deprecated (the GUI is
retired; the remaining endpoints serve remote hub mode, and no new endpoints will be added).
For remote scenarios, prefer the hub's remote MCP (`openinvest-mcp --http`, all tools direct);
REST forwarding only backfills the long tail MCP doesn't cover.
If the hub sets `INVEST_API_TOKEN`, every `/api/*` call (except `/api/health`) must carry
`-H "Authorization: Bearer $INVEST_API_TOKEN"` — loopback included; otherwise it returns 401.

For remote CLI `deposit`, `withdraw`, `buy` and `sell`, `write_outcome: "unknown"`
means the hub may already have recorded the transaction. Keep the original request
and `idempotency_key`, check the same ledger with the user, and never retry automatically.
The hub remembers only the last 500 keys and does not compare parameters. Even a
retry with the original key can post twice after that key expires. Use a new key
for a different transaction.

Call these when the user says "record a trade" (记一笔交易) / "I plan to buy X" (我打算买 X) /
"mark as executed" (标记成交) / "add a new asset" (加新资产):

| Endpoint | Use for | Example body |
|------|------|-----------|
| `POST /api/trades/record` | **Record an intended trade** (no real payment connection; internal ledger only) | `{symbol, direction: "BUY"\|"SELL", units, price?, intended_date?, note?}` |
| `GET /api/trades?limit=N` | View the last N intended / executed trades | — |
| `PATCH /api/trades/{id}/status` | **Mark as executed** (status: "executed") → auto-syncs portfolio.md (updates holdings + deducts cash) | `{status: "executed"}` |
| `POST /api/holdings` | Add a yfinance-tracked asset (places no order; only records holding data) | `{symbol, kind, units, avg_cost, cost_currency, channel?}` |
| `POST /api/holdings/import` | Requires per-request `allow_llm_origin` even to preview.  Free-text/CSV holdings description → LLM parse (broker-position paste, bulk entry). `commit:false` previews only, no write; `commit:true` non-destructive write (only adds new symbols; cash only fills currencies currently at 0). Requires backend LLM key | `{content, commit?}` |
| `PUT /api/holdings/{symbol}` | Modify holding fields | `{units?, avg_cost?, channel?}` |
| `POST /api/skill/deposit` / `/withdraw` | Adjust cash (same implementation as CLI/MCP `deposit`/`withdraw`; optional `idempotency_key` in body or `Idempotency-Key` header) | `{currency: "CNY"\|"AUD"\|..., amount}` |
| `POST /api/skill/buy` / `/sell` | Record a buy/sell of any holding, gold (`GC=F`) included (same implementation as CLI/MCP `buy`/`sell`; optional idempotency key as above) | `{symbol, units, price, currency?}` |
| `POST /api/strategy/asset` | Add a target_assets entry. **Native equivalents already exist**: MCP `track_asset` / CLI `track_asset` (plus `untrack_asset`, `set_allocations`) — prefer the native ones; stop curling this | `{symbol, channel?, max_single_invest_cny}` |
| `GET /api/events/recent?hours=24&min_severity=low&limit=50` | List news perceived by the event layer in the last N hours (ADR-006). For debugging / "what is the system currently aware of" (系统现在感知到什么) | — |
| `GET /api/discipline` | Committee discipline ledger: inaction rate (HOLD share of live verdicts) + count of blocked impulsive actions + counterfactual P&L (aligned with ADR-023; lets the agent show "what it blocked") | — |
| `GET /api/verdict_review/summary` | Verdict hit rates split into `live` / `backtest` / `contaminated` buckets (ADR-022). Only `live` is performance; never sum buckets; a `null` rate means n<30; weekend duplicates (weekend-closed assets, Friday's close reused) are excluded and counted in `weekend_dup_excluded` | — |
| `GET /api/user_action_plan` | Read the account's constrained, rounded plan and risk review | — |
| `POST /api/decisions/feedback` | Record the user's response to a decision | `decision_id`, `feedback_status`, optional `plan_ref`, `context_id` and `idempotency_key` |
| `GET /api/user_alpha_scoreboard?days=90&window_days=30` | Compare system, actual and passive outcomes by execution evidence | — |
| `GET /api/decisions?days=90` | Unified decision view: verdict↔intervention↔execution↔outcome join + adoption rate (issue #133 Decision 9) | — |
| `POST /api/decisions/execution` | Write back the user's execution/rejection of a verdict + the reason (idempotent, ADR-016) | `{decision_id: "2026-07-03/GC=F", executed: false, reason?: "..."}` |
| `POST /api/events/check` | Manually run event_watch once (fetch news + normalize + store + trigger the committee on hits). Synchronous, 30-90s | — |
| `GET /api/config` | View the current effective values of the API-configurable whitelist parameters (+ whether overridden + metadata) | — |
| `PUT /api/config` | Set one whitelist override (persisted to disk, shared across processes, takes precedence over env; ADR-017) | `{key, value}`, e.g. `{"key":"verdict.concentration_lens_enabled","value":false}` |
| `DELETE /api/config/{key}` | Delete an override, reverting to the default | — |

**Typical flow**: the user says "I plan to..." (我打算...) / "just bought X" (刚买了 X) / "my
position in Y grew" (我的持仓多了 Y) → use `POST /api/trades/record` (with intended_date to
distinguish planned vs executed) → once actually executed, use `PATCH .../status executed`;
the backend **automatically updates portfolio.md** (weighted average cost + cash deduction) —
you don't need to call anything else.

**Full OpenAPI**: `http://127.0.0.1:8765/openapi.json` lists every endpoint + Pydantic schema.
