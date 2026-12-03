"""CIO - 综合 Quant / Macro / Risk Officer 三人输出，给最终客户备忘

CIO 不重做分析，只综合 + 决策 + 输出执行方案。
强制读三方的 SIGNAL/ONE_LINER + 用户上下文，给完整的投行级 memo。

⚠️ Prompt 本体在 `capabilities/committee/cio/cio.md`。

2026-05-18: DSPy v2 few-shot demos 经 sandbox A/B + MIPROv2 train 双重验证后**不接入**
production——zero-shot baseline 已接近天花板 (67% verdict accuracy)，random demos
压制 reasoning quality (REGIME mention 64%→1.8%)，DSPy optimized 也 0pp improvement。
few-shot 注入路线已退役（ADR-007，v1-v4 均输 zero-shot；loader 删于 2026-07-05 #141）。
未来若做校准目标（Brier）的 prompt 优化，是新实验新接线——门槛与判据见 issue #141。
"""
from typing import Any, Dict

from openinvest.capabilities.committee.i18n import (
    bilingual,
    build_field_value_language_directive,
    build_output_language_directive,
    get_invest_lang,
    localize_prompt_output_requirements,
)
from openinvest.capabilities.loader import apply_lens_blocks, load_skill


# DeepSeek JSON Output 模式追加段——覆盖 SKILL.md 的 VERDICT: 文本格式，要求吐单个
# JSON 对象。字段名与 cio_parse.parse_cio_memo 的 fields 抽取一一对应；额外 memo 字段
# 承载完整 prose（GUI/transcript 展示用，不丢分析）。必含 "json" 字样（DeepSeek 要求）。
def _json_output_addendum() -> str:
    from openinvest.utils.base_currency import base_currency
    # 金额字段名带基准币种（suggested_alloc_cny / _aud …），cio_parse 接受任意三字母币种
    return ("\n\n" + bilingual(
        """=== 输出格式覆盖（本次仅此一种）===
忽略上方 `VERDICT: / CONFIDENCE: ...` 文本格式。只输出**一个 JSON 对象**（不要 markdown 代码围栏、不要任何额外文字），字段如下：
{
  "verdict": "BUY|ACCUMULATE|HOLD|TRIM|SELL|UNCLEAR",
  "confidence": 0.0~1.0 的数字,
  "dominant_view": "quant|macro|risk",
  "suggested_alloc_cny": 可核定的执行金额（整数；暂不能核定填0，可执行的 SELL/TRIM 为负数）,
  "trim_reason": "concentration|stop_loss|bearish"（非 TRIM 用 null）,
  "exit_intent": "risk_reduction|thesis_invalidated|liquidity_need|tactical_reentry" 或 null,
  "hold_reason": "maintain_position|wait_for_entry_quote|wait_for_market_evidence|wait_for_edge|user_constraint|data_untrusted" 或 null,
  "holder_direction": {"basis": "market_only_for_holder|bank_entry_cost|account_specific|unknown", "support_citation": "exact ID of the market quote supporting the chosen action", "counter_citation": "different exact ID of substantive counterevidence"},
  "market_assessment": {"event": "terminal_return", "direction": "bullish|bearish|uncertain|unknown", "horizon": "判断期限或未知", "support": "本次市场支持证据", "counterevidence": "实质反证及局限", "execution_data_gaps": "只列执行资料缺口，不作为市场看空证据"},
  "alternatives": 数组；必须分别列 HOLD_EXISTING、ADD、REDUCE_RISK、THESIS_EXIT、TACTICAL_REENTRY，可增加 LIQUIDITY_EXIT；每项含 kind、applicability（applicable|not_applicable|unknown，依据持仓、可用资金与明确约束；不偏好不等于不适用）、market_evaluation（每项必填 favorable|unfavorable|mixed|unknown，只衡量市场依据）、exit_intent、support、counterevidence、constraint_refs、assumptions、data_gaps；每项都须写明支持与反证，退出项按各自目的举证；低位或中期分布占优时所选项另填 regret_horizon、opportunity_cost，并在 support 引用市场原文 [citation_id]；TRIM/SELL 的 exit_intent 绑定所选退出项，择时再入场须单列 reentry_condition 和 expected_path,
  "review_plan": 按上述结构给出条件、单位、带时区有效期和变更理由的对象，或 null,
  "scenario_analysis": 数组或空数组；每项只给 scenario_id、position_ref（逐字引用 typed position facts）、target_price、currency、unit、assumption="no_trade"、reason。金额由后端复算，不自填损失、未实现或已实现盈亏；缺数据保持未知，不以缺少场景为方向门槛,
  "market_citations": 数组或[]；每项必填citation_id（ASCII字母开头，仅字母/数字/下划线/连字符，最长64字符）、source_id（market|macro|events|market_snapshot|bank_bid|bank_ask）、source_quote（逐字引用本次原始市场来源，保留发行人或市场主语；私人账户字段只能引用各自账户事实）；context_ref可省略或null，有值必须逐字等于本次context_id。可用source_start指定原文字符偏移（从0计），dimensions仅填有来源的product/currency/unit/side/observed_at/available_at/sampling_granularity；逐笔、完成盘末笔与盘中极值不可互替,
  "risk_review_plan": 独立的下行风险复核计划，同 review_plan 结构，或 null；不得只在 memo 中承诺监控,
  "reentry_price": 择时退出用低于现价的数字，资产报价币种、与现价同单位；stop_loss / concentration 或 risk_reduction / thesis_invalidated / liquidity_need 退出及未择时的动作可用 null,
  "reentry_condition": 择时买回条件；stop_loss / concentration 或 risk_reduction / thesis_invalidated / liquidity_need 退出及未择时的动作可用 null,
  "expected_path": 择时退出的回补路径依据；非择时动作可用 null,
  "memo": "多段定性市场分析；个人资金金额、持仓数量、成本及损益数字只放对应结构化字段/后端表，不写自由财务计算。市场百分比、RSI等可描述；含货币数值的市场报道只放market_citations的逐字source_quote，memo/support/counterevidence用[citation_id]引用，不在其中重复货币数值"
}
市场引用只证明原文存在，不证明来源真实、时效或独立性；不能成为持仓原生报价、账户算术、用户授权或交易/学习许可。不得引用账户上下文、分析员模型意见或生成计划。没有来源catalog时用[]；不可凭空编造来源或把引用数字变成个人资金金额。
上方所有规则照旧（sanity / TRIM 约束 / 集中度 / 输入失败保留未知，由后端处理资格，不把输入失败当成市场HOLD），只是承载在 JSON 字段里。""",
        """=== Output format override (this is the only format for this call) ===
Ignore the `VERDICT: / CONFIDENCE: ...` text format above. Output **a single JSON object only** (no markdown code fences, no extra text), with the following fields:
{
  "verdict": "BUY|ACCUMULATE|HOLD|TRIM|SELL|UNCLEAR",
  "confidence": a number between 0.0 and 1.0,
  "dominant_view": "quant|macro|risk",
  "suggested_alloc_cny": executable integer amount (zero when it cannot be sized; negative for a sized SELL/TRIM),
  "trim_reason": "concentration|stop_loss|bearish" (null when not TRIM),
  "exit_intent": "risk_reduction|thesis_invalidated|liquidity_need|tactical_reentry" or null,
  "hold_reason": "maintain_position|wait_for_entry_quote|wait_for_market_evidence|wait_for_edge|user_constraint|data_untrusted" or null,
  "holder_direction": {"basis": "market_only_for_holder|bank_entry_cost|account_specific|unknown", "support_citation": "exact ID of the market quote supporting the chosen action", "counter_citation": "different exact ID of substantive counterevidence"},
  "market_assessment": {"event": "terminal_return", "direction": "bullish|bearish|uncertain|unknown", "horizon": "horizon or unknown", "support": "market support", "counterevidence": "material counterevidence and limitations", "execution_data_gaps": "execution gaps, not bearish market evidence"},
  "alternatives": an array with separate HOLD_EXISTING, ADD, REDUCE_RISK, THESIS_EXIT and TACTICAL_REENTRY entries; optional LIQUIDITY_EXIT. Each includes kind, applicability (applicable|not_applicable|unknown based on holdings, available funds and stated constraints; an unchosen option may be applicable), market_evaluation (required for each option; favorable|unfavorable|mixed|unknown based on market evidence only), exit_intent, support, counterevidence, constraint_refs, assumptions and data_gaps. Supply support and counterevidence for every option, addressing each exit’s own purpose. At a low price rank or with a favorable medium-term distribution include regret_horizon and opportunity_cost in the selected option and cite [citation_id] in its support. Bind a TRIM or SELL to the selected exit_intent. A tactical exit requires its own reentry_condition and expected_path,
  "review_plan": conditions, units, timezone-aware expiry and explicit replacement reason using the structure above, or null,
  "scenario_analysis": array or []; each entry contains scenario_id, position_ref (exact sealed typed position ref), target_price, currency, unit, assumption="no_trade", reason. The backend calculates amounts; do not supply loss/unrealized/realized PnL. Missing scenario data does not select an action,
  "market_citations": array or []; each entry requires citation_id (ASCII letter first, letters/digits/underscore/hyphen, maximum 64 characters), source_id (market|macro|events|market_snapshot|bank_bid|bank_ask), source_quote (verbatim public input retaining the issuer or market subject; personal account assertions require the corresponding account source); context_ref may be omitted or null, otherwise it must exactly match the current context_id. Optional source_start selects the zero-based character offset; optional dimensions must match the source product/currency/unit/side/observed_at/available_at/sampling_granularity. A session-final posting cannot establish an intraday extreme,
  "risk_review_plan": a separate downside-risk review plan using the same structure, or null; monitoring promised in prose must have structured conditions,
  "reentry_price": number below the current price for a tactical exit, in the asset's quote currency and unit; null is allowed for stop_loss / concentration or risk_reduction / thesis_invalidated / liquidity_need exits and other non-tactical actions,
  "reentry_condition": tactical reentry condition; null is allowed for stop_loss / concentration or risk_reduction / thesis_invalidated / liquidity_need exits and other non-tactical actions,
  "expected_path": path evidence for tactical reentry; null is allowed for non-tactical actions,
  "memo": "multi-paragraph qualitative analysis; personal funds, position quantities, cost and PnL belong only in their typed fields/backend tables, never free prose. Market percentages and RSI may be described. Currency-valued market reports belong only in verbatim market_citations.source_quote; memo/support/counterevidence refer to [citation_id] without repeating those monetary figures"
}
Market citations prove quotation existence only, not truth, freshness or evidence independence. They cannot become native position quotes, account arithmetic, user authority or trade/learning permission. Do not cite account context, analyst model opinions or generated plans. Use [] without a source catalog; never invent a source or turn a cited number into a personal financial amount.
All rules above still apply (sanity checks / TRIM constraints / concentration / input failure remains unknown and is qualified separately, not evidence for a market HOLD) -- they are just carried in the JSON fields.""",
    )).replace("suggested_alloc_cny", f"suggested_alloc_{base_currency().lower()}")


def build_cio_prompt(asset: Dict[str, Any], json_mode: bool = False) -> str:
    """渲染 CIO prompt（含 asset 占位符 + config 阈值条件注入）。

    json_mode=True 追加 JSON 输出段（DeepSeek JSON Output，门控见 utils.llm.supports_json_output）。
    """
    from openinvest.core.config import load_config
    asset_name = asset.get("display_name", asset.get("symbol"))
    verdict_cfg = load_config().verdict

    # Historical P&L bands are retained in configuration/audit snapshots, not
    # injected as investment rules. A configured number is not user authority.
    trim_constraint = ""

    # 集中度 lens 关闭时（单资产/刻意集中策略）压掉 CIO 的超配规则。空串=开启时零改动
    # （str.replace 空串为 no-op）。这是 prompt 软层；硬兜底在 cio_parse.py Sanity 4。
    concentration_directive = ""
    if not verdict_cfg.concentration_lens_enabled:
        concentration_directive = bilingual(
            "**集中度分析当前未启用（配置状态）**：输入可能只有部分资产，缺少完整总资产分母，"
            "不得编造 CONCENTRATION_PCT、据此断言超配或新增持仓比例限制。"
            "这不证明用户选择了单资产或刻意集中策略，也不是用户禁止减仓。"
            "仍须独立评估当前敞口的波动、回撤、投资依据、宏观与流动性风险。",
            "**Concentration analysis is currently disabled (configuration state)**: the input may cover only part of the assets, "
            "so do not invent a total-portfolio denominator, CONCENTRATION_PCT, overweight conclusion or position-share limit. "
            "This does not establish that the user chose a single-asset or deliberately concentrated strategy, and is not a user ban on reducing exposure. "
            "Independently evaluate volatility, drawdown, investment thesis, macro and liquidity risk.",
        )

    # 现金仓位机会成本规则关闭时（默认）压掉"低集中度不许 HOLD、默认至少 ACCUMULATE"。
    # 空串=开启时零改动。纯 prompt 软层（无确定性后处理强制 ACCUMULATE，所以不需要硬兜底）。
    cash_opp_cost_directive = ""
    if not verdict_cfg.cash_opportunity_cost_rule_enabled:
        cash_opp_cost_directive = bilingual(
            "**现金比例强制动作规则已关闭**：不得仅因现金充足而强制加仓，也不得把 HOLD 当成默认正确。"
            "分别比较买入、持有和退出的证据、反证与用户约束，再给出裁决。",
            "**Cash-ratio action forcing is disabled**: sufficient cash does not force accumulation, and HOLD is not presumed correct. "
            "Compare evidence, counterevidence and user constraints for buying, holding and exiting.",
        )

    prompt = load_skill(
        "cio",
        asset_name=asset_name,
        asset_symbol=asset["symbol"],
        EXPOSURE_VERDICT=bilingual(
            "如果持仓已知，或用户明确要求假设已有持仓，VERDICT 表示对该持有人的敞口建议："
            "在其目标、已知约束和同一期限下，比较维持、增加、减少敞口，说明哪种选择更合适及其反证。"
            "以已核持仓或明确假设的敞口为起点。只有当前账户估值已核实时，才引用该市值；"
            "估值未知时仍可定性比较改变敞口的影响，账户市值和盈亏保持未知。"
            "持仓假设只用于这次比较。现金、数量、渠道买卖价或授权未知时，列明实施缺口，"
            "金额无法核定填0；不要仅因此把方向写成 HOLD。market_evaluation 的 favorable 也不自动产生任何买卖裁决。"
            "市场证据不足以区分选择时，明确说方向未定，并写出影响判断的缺失或冲突证据。",
            "For a known holding or a position the user explicitly asks you to assume, VERDICT is your exposure "
            "recommendation for that holder. Compare maintaining, adding to and reducing exposure over the same horizon "
            "against the stated objectives and known constraints. Explain the preferred choice and its counterevidence. "
            "Start from the confirmed or explicitly assumed exposure. Only use a current account value when it has been verified. "
            "If it is unknown, compare the change in exposure qualitatively and leave the account value and P&L unknown. "
            "Use a hypothetical holding only for this comparison. Unknown cash, quantity, executable quotes or authorization "
            "are implementation gaps. Report zero when an amount cannot be sized. Do not select HOLD solely for those gaps. "
            "A favorable market_evaluation does not mechanically imply any trade direction. When the market evidence "
            "does not distinguish the options, say that direction is unresolved and identify the missing or conflicting evidence.",
        ),
        ADD_DECISION=bilingual(
            "**中期分批比较**：在 ADD、HOLD_EXISTING 和各退出项分别提供该项的支持与反证。"
            "当 ALLOCATION_REVIEW_JSON 给出低位实证或正的中期期末中位收益，"
            "在所选项填写 regret_horizon（从正中位收益的期限中选20d或60d；仅低位触发时任选一个）及 opportunity_cost 对象。"
            "这两个期限均为日历天。opportunity_cost.versus 在 HOLD 时填 ADD，其余方向填 HOLD_EXISTING。分别在 on_recovery 和 on_failure 说明反弹延续和失败时相对它的代价。"
            "HOLD 须交代反弹延续时相对首批加仓的踏空代价，ADD 须交代假反弹相对等待的新增下行，减仓须衡量放弃反弹与避免下行。"
            "所选项的 support 用 [citation_id] 绑定实质支持事实：选择等待时必须说明哪一条当时的反证使首批加仓不合适。用款退出在 constraint_refs 绑定已核实的 account.future_cash_need。"
            "有研究分位可据以说明条件情景；无含费可成交收益时定性说明并明确净差未知。"
            "五盘内覆盖双边点差属于短线来回交易的检验，不能作为20d/60d分批配置的否决条件；按选定期限评估费用与下行。\n"
            "**加仓判断**\n"
            "- 分别评估顺势增加敞口与摊低历史买入均价。低于原均价仅是摊低均价的条件；"
            "除非用户明确规定只在低于均价时买入，否则当前买价高于原均价不否决顺势加仓，低于原均价也不证明值得买。"
            "从现在起比较新增敞口的收益和风险。\n"
            "- 在同一期限比较现在小批加仓、等待和假反弹。已知原生双边价时，用当前可见的银行卖出价"
            "作为假设入场参考，比较同一期限内延续与失效情景下的银行买入价及已知费用。"
            "增量仓位回本要求未来银行买入价覆盖入场卖出价和已知费用。"
            "未来实际入场卖出价可能变化。过去同侧买入价高点低于目前入场门槛，只说明挂牌条件下还需要多大变化。"
            "如果据此主张等待，必须另列当前证据说明为什么本期限内的延续空间不足，不能把过去高点当成未来上限。"
            "已发生的一日涨幅和今天的点差不能决定未来这段交易能否覆盖成本。"
            "只给证据支持的条件情景，未来的买卖价、金额或概率未知时保留未知，不用代理行情冒充原生报价。\n"
            "- 区分已有证据和等待的价值。比较已观察到的收复、守位或持续改善，与同时期的失败信号。"
            "若资料支持小批增加比保留原敞口更符合目标，直接给 ACCUMULATE，并给出失效条件。"
            "选择 HOLD 时，指出哪一条当时的具体反证令等待优于先做小批，以及下一项观察如何改变结论。"
            "旧机会线已满足时，用本次实际证据比较继续等的价值与错过一段延续的代价。"
            "若仍等待，说明新条件会补足哪条证据。当前报价已经满足的比较条件不能当成未来确认。"
            "已有足够证据时，缺成交量、未见第二次突破或未来报价未知都不是单独的否决条件。"
            "已达旧复核条件须交代结果；新价位属于模型提出的复核条件。偏多仍可对应 HOLD，资金和风险约束分别核对。",
            "**Medium-term tranches.** Give each ADD, HOLD_EXISTING and exit alternative its own support and counterevidence. "
            "When ALLOCATION_REVIEW_JSON identifies a qualified low price rank or a positive 20d/60d "
            "terminal median, record regret_horizon and opportunity_cost in the chosen alternative. Select a "
            "positive-median horizon if supplied, otherwise use 20d or 60d at a low price rank. Both use calendar days. Set opportunity_cost.versus to ADD for HOLD and HOLD_EXISTING for other actions. Describe the two conditional consequences in on_recovery and on_failure. "
            "Compare the cost of being wrong against another action at that horizon: the upside a HOLD misses versus a "
            "first tranche, the extra downside an ADD carries in a failed rebound, or the rebound a reduction gives up "
            "versus the downside avoided. In support, bind a material fact to [citation_id]; for HOLD explain the current "
            "counterevidence against adding a first tranche. For a liquidity exit, bind its qualified account.future_cash_need in constraint_refs. Use supplied quantiles as conditional scenarios, and leave "
            "an unmeasured net difference qualitative. Five-session spread coverage is a short round-trip test and cannot "
            "veto medium-term tranches. Assess actual fees and downside at the chosen horizon.\n"
            "**Adding exposure**\n"
            "- Evaluate adding on a supported recovery and lowering the historical average entry cost separately. "
            "An entry above book cost does not defeat the case for adding unless the user explicitly sets that condition. "
            "An entry below book cost does not establish an advantage. Compare incremental risk and reward from now.\n"
            "- Over the same horizon, compare a small tranche now, waiting, and a failed rebound. When native sides are supplied, "
            "use the observed ask as a hypothetical entry reference and compare the conditional future bid and known fees under "
            "continuation and failure. Break-even requires a future bid that covers the entry ask and known fees. "
            "The actual future entry ask can change. The previous peak bid falling short of the current hurdle shows the size of the gap. "
            "If this motivates waiting, identify separate current evidence against continuation over the stated horizon; do not use the past peak as a future cap. "
            "A past daily move versus today's spread cannot determine prospective cost coverage. "
            "Use evidence-supported scenarios. Keep unknown future quotes, sizing or probabilities unknown and respect native quote units.\n"
            "- Weigh observed recovery, support holding or continued improvement against specific current evidence of failure. "
            "Choose ACCUMULATE with an invalidation condition when a small addition is better supported than keeping the current exposure. "
            "For HOLD, give the specific counterevidence that makes waiting preferable to a small first tranche and identify what observation "
            "would change that choice. After a prior opportunity condition has been met, weigh the value of waiting for new evidence against "
            "missing a possible continuation. Explain what a new condition would establish. Conditions already met at the observed posting "
            "do not supply future confirmation. Missing volume, a second breakout or future quotes cannot alone veto an otherwise supported addition. "
            "Reassess any old condition that has fired and mark new levels as proposed review points. Bullish can still justify HOLD. "
            "Assess actual budget and risk constraints separately.",
        ),
        TRIM_CONSTRAINT=trim_constraint,
        CONCENTRATION_DIRECTIVE=concentration_directive,
        CASH_OPP_COST_DIRECTIVE=cash_opp_cost_directive,
        ACCUMULATE_DEFINITION=("建议分批建仓 / 加仓，比较本次证据及已配置的现金运用偏好；实际金额依已核实预算"
                               if verdict_cfg.cash_opportunity_cost_rule_enabled else "建议分批建仓 / 加仓，说明本次依据；实际金额依已核实预算"),
        HOLD_DEFINITION=("维持现状，说明本次证据与现金运用偏好的权衡；配置不构成强制买入" if verdict_cfg.cash_opportunity_cost_rule_enabled
                         else "维持现状，可在任意仓位选择，但须说明为何优于买入或退出"),
    )
    prompt = apply_lens_blocks(prompt, "concentration", verdict_cfg.concentration_lens_enabled)
    prompt = apply_lens_blocks(prompt, "cash_opportunity", verdict_cfg.cash_opportunity_cost_rule_enabled)
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
    is_native_bank_gold = asset["symbol"].upper() == _BANK_GOLD_SYMBOL
    if asset["symbol"].upper() == "GC=F":
        prompt += "\n\n" + bilingual(
            "黄金期货的 quote_price 以 USD/oz 计。若依据是期货和汇率换算的人民币克价，"
            "复核条件使用 futures_fx_cny_per_gram，单位 CNY/g。该条件只启动市场复核。"
            "客户银行的认购价、赎回价及费用须使用该产品自己的资料。",
            "GC=F quote_price is in USD/oz. A review based on the futures price converted using USD/CNY "
            "uses futures_fx_cny_per_gram in CNY/g and triggers market analysis only. "
            "Bank subscription and redemption quotes and fees require evidence from the held product.",
        )
    if is_native_bank_gold:
        prompt += "\n\n" + bilingual(
            "台银人民币黄金复核计划支持 bank_ask（客户买入价）、bank_bid（客户卖出价）和 quote_price 或 "
            "price_cny_per_gram（双边挂牌中点），单位均为 CNY/g。按条件的含义选择对应一侧。"
            "可把 VIX、RSI、均线和新闻列为分析依据，相关条件目前只供人工复核。"
            "已核 bank_entry_cost 显示挂牌买入价低于账面均价时，也要先用市场支持和反证决定加仓方向。"
            "若选择基于此成本条件的加仓，用 bank_entry_cost 标记，实际含费价须低于已核均价，订单金额仍按账户及执行资料核对。",
            "Bank of Taiwan CNY gold plans support bank_ask (customer buy), bank_bid (customer sell), and quote_price or "
            "price_cny_per_gram (posted midpoint), all in CNY/g. Use the side that matches the condition. "
            "VIX, RSI, moving averages and news can inform the analysis. Related conditions require manual review. "
            "When typed bank_entry_cost shows an ask below book cost, use independent market support and counterevidence to choose whether "
            "to add. Use bank_entry_cost for a conditional addition that requires the actual all-in entry price per gram "
            "to be below verified book cost. Sizing still requires account and execution evidence.",
        )
        prompt += "\n\n" + bilingual(
            "**台银黄金：比较当前行动与等下一场**\n"
            "- 分开判断从上次挂牌到下一次报价的变化，以及从首次可成交报价到既定期限终点的变化。"
            "当前有效挂牌可用于条件估算；只有已完成盘时，前一盘仅提供参考。"
            "买入使用首个可取得的银行卖出价，减仓使用银行买入价。"
            "成交前已发生的涨跌不算本次加减仓的收益。"
            "写回本或终值比较时，把首次可成交报价对应的入场时点与到期结算时点写明。"
            "对五盘比较，共同终点是原判断之后第五盘的银行买入价。晚一盘才买也保持这个终点。提供固定延迟对照时，分别说明稍后仍买与等条件、可能一直不买的区别。"
            "完成盘历史对照的两笔入场价分别取第一、第二个后续完成盘的末笔挂牌，期末用第五个完成盘的银行买入价。"
            "评估本次盘内行动时，按另行提供的同盘可用报价比较，完成盘历史净差只作背景。"
            "比较减仓与维持时，对同一克数按人民币/克比较首个可成交挂牌的银行买入价扣除当期每克赎回费，与共同终点银行买入价扣除期末每克适用费，任一费用未知时只比较两端挂牌毛价并将净差记为未知。"
            "同一家银行按每克比较相对持有的收益。加仓用期末银行买入价减入场银行卖出价，再减另外发生的费用。"
            "卖出后买回同等克数用卖出时银行买入价减回补时银行卖出价，再减另外发生的费用。两侧挂牌已经计入点差。"
            "先前区间可以判断趋势，入场价格及适用费用决定回本价。缺少账户证据时，流动性需求记为未知。"
            "旧线触发后，说明是执行价格尚未可用，还是首个可用报价之外仍需更多市场证据。"
            "若裁决是 HOLD，已知只等符合成本条件的银行报价时用 wait_for_entry_quote；"
            "即使银行报价符合条件仍需新市场证据时用 wait_for_market_evidence。"
            "在 HOLD_EXISTING.support 给出理由，并在 counterevidence 说明等待会放弃的机会或继续承担的下行。"
            "若建议等待更多证据，说明放过首次可成交报价的理由。"
            "在 ADD 与 REDUCE_RISK 中分别比较首次可成交报价下的延续和反向情景。\n"
            "- 使用银行买入价为同一分母，把当前卖出价的溢价与可核历史路径中回本所能承受的溢价比较。"
            "报告某笔挂牌的溢价时，引用带日期或时刻的同盘公式，明确分母是哪天哪一笔买入价。"
            "四分位只用来说明既往续涨与失败的差异，不能据此单独设为买卖门槛。"
            "若独立市场证据支持按可见卖出价分批加仓，且无需再等一项市场证据，明确给出条件式加仓方向。"
            "首个可用卖出价更高时，重新比较成本与上行空间。执行金额未知时填零。\n"
            "- 在 ADD.support 中检视两条可在突破前成立的路径：回踩时已观察到守住参考位；"
            "双边挂牌持续修复，且按客户当前买入价、已知费用与有证据支持的后续银行买入价情景，仍有新增敞口的空间。"
            "分别引用实际观察，证据不足就说明缺口。低于账面均价只用于判断能否摊低成本。\n"
            "- 用已核盘中挂牌分别比较银行买入价（可卖出的一侧）、银行卖出价（入场的一侧）和点差。"
            "银行买入价回升而银行卖出价持平或下降时，点差须至少收窄买入价的涨幅。"
            "若选择等这种组合，核对当前可见挂牌中它出现过几次，并说明为什么本次入场需要点差收窄。"
            "双边同时上涨时，仍单独评估摊低均价和顺势增持。按更高的入场卖出价和适用费用重算有证据支持的净上行空间。"
            "两侧同涨本身不否决顺势增持，也不能用已经发生的上涨代替后续证据。"
            "若继续等待，写明具体反证或尚缺的成交后收益证据。"
            "仅由银行卖出价升高带来的中点上涨，不能证明持有人可卖出价已经修复。仍须列出支持和反证。\n"
            "- 在 ADD.counterevidence 写明反弹失败时新增敞口承担的下行。用同一期限比较 ADD、HOLD_EXISTING 与 REDUCE_RISK。"
            "有合格的同银行匹配路径时，分别引用按双边挂牌逐腿计价并计入已知价外费用的增减仓相对结果，以及已提供的途中下行幅度。"
            "全样本只作背景；途中幅度缺失时保持未知，不能从终点收益反推。\n"
            "- 如选择 HOLD，在 HOLD_EXISTING.counterevidence 写明等待会放弃的当前入场机会或继续承担的下行。"
            "新增或更换复核线时，在对应计划的 change_reason 说明它会提供哪条当前缺少的证据，以及这条证据会怎样改变建议。"
            "核对等待条件如何影响入场：银行买入价不高于中点，且中点不高于银行卖出价。由买入侧或中点门槛推出的卖出价下限"
            "只用于比较等待成本。相互推出的条件只能计作一次证据。与已知买入成本比较时分开说明额外费用。"
            "没有新增信息的突破或二次确认无需等待；反证充分时可以继续 HOLD。"
            "比较部分减仓减少的下行和放弃的反弹，风险减仓无需买回。建议与复核计划均不授权交易。",
            "**Bank of Taiwan gold: compare acting now with waiting for another posting**\n"
            "- Separate the move from the last posting to the next quotation and the move from the first executable "
            "quotation to the horizon endpoint. A currently valid posting supports a conditional estimate; completed "
            "postings provide a reference. For entry use the first available bank ask; for reduction use the bank bid. "
            "Pre-execution movement is excluded from the action's payoff. After a prior review condition fires, distinguish "
            "waiting for an executable quote from needing more market evidence beyond it. If waiting for more evidence, "
            "explain passing on the first executable quotation. Compare continuation and reversal "
            "from the first available quotation in ADD and REDUCE_RISK.\n"
            "In any break-even or terminal payoff comparison, name the first hypothetical execution and the terminal bank quote explicitly. "
            "When comparing alternatives, keep the original fifth bank bid fixed for every alternative over a five-posting horizon. A later entry leaves fewer postings. Distinguish buying one posting later from waiting for a condition that might never occur.\n"
            "For the historical completed-session comparison, the entry prices are the last postings of the first and "
            "second later completed sessions. The terminal bank bid is from the fifth completed session. Use separately "
            "supplied same-session quotes for an intraday decision. Treat completed-session payoffs as background for it.\n"
            "For a trim-versus-hold comparison of the same grams in CNY per gram, compare the first executable bank bid net of its redemption fee per gram with the bank bid at the same terminal posting net of its applicable fee per gram, and if either fee is unknown compare the two gross posted bids and leave the net difference unknown. "
            "For an addition versus holding, compute the per-gram difference as terminal bank bid minus entry bank ask minus incremental fees. "
            "For selling and subsequently buying back the same grams, use sale bank bid minus repurchase bank ask minus incremental fees. "
            "The two quoted sides already account for the spread. Prior price ranges inform the trend assessment. The entry price and applicable fees determine break-even. "
            "Keep account liquidity needs unknown unless established by account evidence. "
            "For a HOLD waiting for a bank quote that meets the entry condition, use wait_for_entry_quote when price is the only remaining uncertainty. "
            "Use wait_for_market_evidence if more evidence is required even at an eligible quote. In HOLD_EXISTING.support state the reason, "
            "and in counterevidence explain the entry opportunity forfeited or downside retained.\n"
            "- Put the observed ask premium and the premium that comparable historical outcomes could cover on the same "
            "entry bid basis. When reporting a posted premium, cite the dated or timestamped formula and identify the bid "
            "from that same posting as its denominator. Quartiles distinguish earlier continuation and failure; they do not set an action threshold "
            "by themselves. If independent market evidence supports a conditional small addition at the visible ask, "
            "give that direction when no additional market evidence is needed. Reassess the cost and upside if the first "
            "eligible ask rises. Leave the execution amount at zero when it cannot be established.\n"
            "- In ADD.support, consider two paths that can support adding before a breakout: a pullback that already held an observed "
            "reference level, and a sustained two-sided recovery whose evidence-supported future bid scenarios leave room after the "
            "customer's current entry ask and known charges. Cite observations separately or name the evidence gap. "
            "An entry below book cost is relevant to averaging down.\n"
            "- Compare the bank bid, the bank ask and their spread separately when approved intraday postings are supplied. "
            "An improving bid with a flat or lower ask means the spread must narrow by at least the increase in the bid. "
            "If waiting for that combination, check how often it occurred in the visible quotes and explain why this entry requires a narrower spread. "
            "When both sides rise, evaluate averaging down and a trend addition independently. Recalculate the evidence-supported "
            "net upside using the higher entry ask and applicable fees. Both sides rising alone does not veto a trend addition "
            "or establish continuation after entry. If waiting, identify the specific contrary evidence or missing post-entry payoff evidence. "
            "A midpoint increase driven only by a higher ask does not establish a recovery in the bid. Cite support and counterevidence.\n"
            "- In ADD.counterevidence, describe the added downside if the rebound fails. Compare ADD, HOLD_EXISTING and REDUCE_RISK "
            "over the same horizon. Use qualified matched paths from the same bank when available. Compare adding or reducing "
            "against holding using each leg's posted side and known outside fees. Include observed interim downside. Keep pooled history as background and "
            "unknown interim downside unknown. Terminal returns do not supply interim downside.\n"
            "- For HOLD, use HOLD_EXISTING.counterevidence to state the entry opportunity forfeited or downside retained by waiting. "
            "For a new or replacement review level, state in the plan's change_reason which missing evidence it would add and how it "
            "would change the recommendation. Bank bid <= midpoint <= bank ask. A lower bound implied by the conditions is evidence "
            "about the cost of waiting. Count an implied condition only once and consider additional fees separately. "
            "A breakout or second confirmation that adds no information is unnecessary. "
            "Substantive counterevidence can justify HOLD. Weigh the downside avoided by a partial reduction against rebound "
            "participation forfeited. Risk reduction requires no buyback. Advice and review plans grant no trading authority.",
        )
    prompt = localize_prompt_output_requirements(prompt)
    contract = (
        "Start your first line exactly with `VERDICT:` and fill every required field in order. "
        "Do not write any prose before the structured fields."
        if get_invest_lang() == "en"
        else "第一行必须直接从 `VERDICT:` 开始，并按顺序填写所有必填字段。不要在结构化字段前写任何散文说明。"
    )
    prompt = (
        f"{build_output_language_directive(artifact='analysis memo', keep_verbatim_headers=True)}\n"
        f"{build_field_value_language_directive()}\n"
        f"{contract}\n\n{prompt}"
    )
    if json_mode:
        prompt += _json_output_addendum()
    if is_native_bank_gold:
        prompt += "\n\n" + bilingual(
            "台银下一笔挂牌复核：仅当机会裁决为 HOLD、本轮明确决定在首笔新的有效台银双边挂牌到来时复核，"
            "且该报价值得重新比较增减仓和维持时，在 review_plan（文本格式为 REVIEW_PLAN_JSON）"
            '设置 "next_bank_posting": true、"conditions": []、"logic": "all"。'
            "要区分触发复核和改变方向。若补充证据只是改变方向所需，仍可在首笔挂牌时复核，结果仍可为 HOLD。"
            "若必须先满足某个具体价格条件才值得复核，则使用普通机会计划。"
            "将 expires_at 设为带时区的时间，且不得晚于此机会判断的有效期限。"
            "当前挂牌的截止只约束该笔价格。等待新挂牌的计划有自己的有效期限，按待核实的判断前提和用户时限设置。"
            "当前复核请求的截止只限制本轮分析。新建或接续的计划有自己的截止，只有计划依据或用户时限本身要求相同截止时才沿用。"
            "新挂牌可以晚于当前挂牌到期，但仍须落在计划期限内。"
            "若市场资料给出台银下一盘营业窗口，机会复核和方向重评的 expires_at 都须晚于该窗口起点。"
            "若判断期限允许，应覆盖到该窗口收盘。若既有限制与下一盘不重合，则说明冲突并省略该首笔挂牌计划。"
            "在 change_reason 说明新挂牌能补足什么信息。替换同一用途的已有计划时填写其 replaces_plan_id。"
            "新建机会计划时，该字段填 null；承接另一类已复核计划的理由写在 change_reason。"
            "只复核一次。只有新的依据确实改变了复核理由，才登记后续计划。"
            "普通 HOLD 不默认登记此计划。具体价格条件沿用常规机会计划，风险条件仍填 risk_review_plan。"
            "新挂牌只触发复核，不授权交易，也不预定复核后的方向。"
            "旧计划是否触发以 bank_plan_event_status 为准。引用新行情时区分已核验的实时报价触发、归档研究触发和等待中的计划。"
            "没有触发记录时仍可用新行情改变方向。同条件同截止的待触发计划无需重建，新的判断依据写在本轮备忘。"
            "若本次方向为 BUY、ACCUMULATE、TRIM 或 SELL，但必须在首笔新的有效台银双边挂牌上重核其依据，"
            "才可视为当前可采取的建议，用 reassessment_plan（文本格式为 REASSESSMENT_PLAN_JSON）登记一次性复核。"
            '沿用相同计划结构，设置 "next_bank_posting": true、"conditions": []、"logic": "all"。'
            "在 change_reason 写明必须重核的决策前提。若依据成立或失效，均须重评方向。"
            "这里只能替换先前的 reassessment_plan，原价格计划及风险计划各自独立。"
            "区分两种情况：若已有市场依据支持本轮方向，只是下单时需要新报价确认成交价，直接给持有人方向，金额未知填零，省略 reassessment_plan。若新报价是决定方向的必要市场证据，在 change_reason 写出它要区分的两种情形。触线后的这一轮先对照原前提与新报价，给出本轮结论。",
            "Review on the next Bank of Taiwan posting only for an opportunity HOLD that explicitly calls for "
            "reassessment on the first new valid two-sided Bank of Taiwan posting because it can change the comparison "
            "of adding, holding, or reducing. In review_plan (REVIEW_PLAN_JSON in text format), set "
            '"next_bank_posting": true, "conditions": [], and "logic": "all". '
            "Separate what warrants a review from what warrants a change in direction. A review can still conclude HOLD "
            "when an action requires additional evidence. If a specific price condition is needed before a review "
            "is worthwhile, use a regular opportunity plan. "
            "Set a timezone-aware expires_at within the opportunity's stated horizon. The current posting's expiry "
            "applies to that price only. Set the review plan's own deadline from the decision premise and the user's time limits. "
            "The current review request deadline limits only this analysis. Set a separate deadline for a new or successor plan. "
            "Use the same deadline only when the plan premise or the user's time limit independently requires it. "
            "A new posting can arrive after the current one expires and still be within the plan deadline. "
            "When market data gives the next "
            "scheduled window, expires_at for either kind of next-posting review must be later than its opening. "
            "Cover it through the close when the thesis horizon allows. If an existing deadline precludes the next window, "
            "state the conflict and omit the next-posting plan. Use change_reason to explain "
            "what information the new posting would provide. Supply replaces_plan_id only when replacing a prior plan "
            "of the same purpose. Set it to null for a new opportunity plan and describe a related reassessment in change_reason. "
            "Review once. Register a successor only if genuinely new evidence changes the reason for review. "
            "Do not use this as a fallback for an ordinary HOLD. Use a regular opportunity plan for a specific "
            "price condition, and keep risk conditions in risk_review_plan. A new posting triggers review only, "
            "with no trading authority or predetermined direction. "
            "Use bank_plan_event_status for prior plan events. Distinguish a verified live posting trigger, a research-only "
            "archival trigger, and a plan still waiting. New market evidence can change the recommendation even without "
            "a trigger record. Keep an active plan with unchanged conditions and expiry and explain new reasoning in the memo. "
            "If the direction is BUY, ACCUMULATE, TRIM, or SELL and its premise must be checked at the first new "
            "valid two-sided Bank of Taiwan posting before presenting it as current actionable advice, use reassessment_plan "
            "(REASSESSMENT_PLAN_JSON in text format) for a single review. Use the same plan shape with "
            '"next_bank_posting": true, "conditions": [], and "logic": "all". '
            "Name the decision premise in change_reason. Reassess the direction whether that premise holds or fails. "
            "Only replace a previous reassessment_plan in this field. Existing price and risk plans are independent. "
            "If the market evidence supports a direction now and a fresh quote is needed only to price an order, give the holder that direction, report zero for an unknown amount and omit reassessment_plan. When the next quote is needed to decide the direction itself, name the competing market outcomes in change_reason. On a triggered review, compare the new quote with that stated premise and give the current verdict.",
        )
        prompt += "\n\n" + bilingual(
            "台银条件式方向可用 holder_direction（文本格式为 HOLDER_DIRECTION_JSON）的可选字段 "
            "entry_quote_condition=\"at_or_below_observed_ask\"。"
            "只在已确认持有、已有独立市场依据支持 BUY 或 ACCUMULATE，且建议仅在首个可用银行卖出价不高于当前核准挂牌时成立的情况下使用。"
            "依据选择 market_only_for_holder，金额填零，由后端从当前核准挂牌读取价格条件。"
            "仅有历史盘或其他代理报价时省略该字段。不要自行输出价格上限。",
            "For Bank of Taiwan conditional holder guidance, holder_direction (HOLDER_DIRECTION_JSON in text format) "
            "allows the optional field entry_quote_condition=\"at_or_below_observed_ask\". Use it for an independently "
            "supported BUY or ACCUMULATE for a confirmed holder when the recommendation applies only if the first "
            "available bank ask is no higher than the currently approved posting. Select market_only_for_holder "
            "and allocate zero. The backend derives the limit from the current approved quote. Omit the field "
            "if only historical or proxy prices are supplied. Do not provide a numeric limit yourself.",
        )
    return prompt


__all__ = ["build_cio_prompt"]
