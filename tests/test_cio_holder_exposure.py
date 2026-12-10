"""CIO exposure direction and executable amount have distinct contracts in both formats."""
import pytest

from openinvest.capabilities.committee.cio import build_cio_prompt
from openinvest.core.committee import parse_cio_memo
from openinvest.core.config import set_config_override


@pytest.mark.parametrize("lang,definition,sizing", [
    ("en", "VERDICT is your exposure recommendation for that holder", "Report zero when an amount cannot be sized"),
    ("zh", "VERDICT 表示对该持有人的敞口建议", "金额无法核定填0"),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_holder_exposure_is_defined_in_each_rendered_prompt(lang, definition, sizing, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    prompt = build_cio_prompt({"symbol": "SYNTHETIC"}, json_mode=json_mode)
    assert definition in prompt and sizing in prompt
    assert "{{EXPOSURE_VERDICT}}" not in prompt
    assert "无优势或执行资料不足时可合理 HOLD" not in prompt


@pytest.mark.parametrize(("lang", "qualification"), [
    ("zh", "只有当前账户估值已核实时"),
    ("en", "Only use a current account value when it has been verified"),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_comparison_can_start_from_exposure_with_no_verified_valuation(lang, qualification, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    prompt = build_cio_prompt({"symbol": "GC=F"}, json_mode=json_mode)
    assert qualification in prompt
    assert "从当前市值起点比较" not in prompt


@pytest.mark.parametrize("lang,book_cost,break_even,waiting", [
    ("zh", "当前买价高于原均价不否决顺势加仓",
     "未来银行买入价覆盖入场卖出价和已知费用", "哪一条当时的具体反证令等待优于先做小批"),
    ("en", "An entry above book cost does not defeat the case for adding",
     "future bid that covers the entry ask and known fees", "specific counterevidence that makes waiting preferable"),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_add_compares_incremental_cost_and_waiting_in_both_formats(lang, book_cost, break_even, waiting, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    prompt = build_cio_prompt({"symbol": "SYNTHETIC"}, json_mode=json_mode)
    assert all(text in prompt for text in (book_cost, break_even, waiting))
    assert "{{ADD_DECISION}}" not in prompt


@pytest.mark.parametrize(("lang", "requirements"), [
    ("zh", (
        "回踩时已观察到守住参考位",
        "双边挂牌持续修复",
        "银行买入价回升而银行卖出价持平或下降",
        "点差须至少收窄买入价的涨幅",
        "双边同时上涨时，仍单独评估摊低均价和顺势增持",
        "若继续等待，写明具体反证或尚缺的成交后收益证据",
        "仅由银行卖出价升高带来的中点上涨",
        "全样本只作背景",
        "不能从终点收益反推",
        "没有新增信息的突破或二次确认无需等待",
        "成交前已发生的涨跌不算本次加减仓的收益",
        "共同终点是原判断之后第五盘的银行买入价",
        "放过首次可成交报价的理由",
        "明确给出条件式加仓方向",
        "反证充分时可以继续 HOLD",
        "风险减仓无需买回",
        "建议与复核计划均不授权交易",
        "第一、第二个后续完成盘的末笔挂牌",
        "完成盘历史净差只作背景",
    )),
    ("en", (
        "a pullback that already held an observed reference level",
        "a sustained two-sided recovery",
        "An improving bid with a flat or lower ask",
        "the spread must narrow by at least the increase in the bid",
        "When both sides rise, evaluate averaging down and a trend addition independently",
        "If waiting, identify the specific contrary evidence or missing post-entry payoff evidence",
        "A midpoint increase driven only by a higher ask",
        "Keep pooled history as background",
        "Terminal returns do not supply interim downside",
        "A breakout or second confirmation that adds no information is unnecessary",
        "Pre-execution movement is excluded from the action's payoff",
        "keep the original fifth bank bid fixed for every alternative",
        "explain passing on the first executable quotation",
        "give that direction when no additional market evidence is needed",
        "Substantive counterevidence can justify HOLD",
        "Risk reduction requires no buyback",
        "Advice and review plans grant no trading authority",
        "last postings of the first and second later completed sessions",
        "Treat completed-session payoffs as background",
    )),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_bank_gold_compares_pre_breakout_paths_and_evidence_from_waiting(lang, requirements, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    bank_prompt = build_cio_prompt({"symbol": "BOT-CNY-GOLD"}, json_mode=json_mode)
    for text in (*requirements, "ADD.support", "ADD.counterevidence", "HOLD_EXISTING.counterevidence"):
        assert text in bank_prompt
    assert "change_reason" in bank_prompt
    assert 'entry_quote_condition="at_or_below_observed_ask"' in bank_prompt

    other_prompt = build_cio_prompt({"symbol": "SYNTHETIC"}, json_mode=json_mode)
    assert requirements[0] not in other_prompt
    assert "at_or_below_observed_ask" not in other_prompt


@pytest.mark.parametrize(("lang", "terms"), [
    ("zh", ("同一克数按人民币/克", "首个可成交挂牌的银行买入价扣除当期每克赎回费",
            "共同终点银行买入价扣除期末每克适用费", "任一费用未知时只比较两端挂牌毛价并将净差记为未知",
            "期末银行买入价减入场银行卖出价", "卖出时银行买入价减回补时银行卖出价",
            "两侧挂牌已经计入点差", "入场价格及适用费用决定回本价", "流动性需求记为未知")),
    ("en", ("the same grams in CNY per gram", "the first executable bank bid net of its redemption fee per gram",
            "the bank bid at the same terminal posting net of its applicable fee per gram",
            "if either fee is unknown compare the two gross posted bids and leave the net difference unknown",
            "terminal bank bid minus entry bank ask minus incremental fees",
            "sale bank bid minus repurchase bank ask minus incremental fees", "quoted sides already account for the spread",
            "entry price and applicable fees determine break-even", "account liquidity needs unknown")),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_bank_gold_action_comparisons_use_each_quoted_side_once(lang, terms, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    bank_prompt = build_cio_prompt({"symbol": "BOT-CNY-GOLD"}, json_mode=json_mode)
    locations = [bank_prompt.index(text) for text in terms]
    assert locations == sorted(locations)
    futures_prompt = build_cio_prompt({"symbol": "GC=F"}, json_mode=json_mode)
    assert all(text not in futures_prompt for text in terms)


@pytest.mark.parametrize(("lang", "requirements"), [
    ("zh", (
        "仅当机会裁决为 HOLD",
        "首笔新的有效台银双边挂牌",
        "要区分触发复核和改变方向",
        "不得晚于此机会判断的有效期限",
        "当前挂牌的截止只约束该笔价格",
        "当前复核请求的截止只限制本轮分析",
        "只有计划依据或用户时限本身要求相同截止时才沿用",
        "新挂牌可以晚于当前挂牌到期",
        "只有新的依据确实改变了复核理由，才登记后续计划",
        "普通 HOLD 不默认登记此计划",
        "风险条件仍填 risk_review_plan",
        "新挂牌只触发复核，不授权交易",
        "若依据成立或失效，均须重评方向",
        "原价格计划及风险计划各自独立",
        "只是下单时需要新报价确认成交价",
        "先对照原前提与新报价",
    )),
    ("en", (
        "only for an opportunity HOLD",
        "first new valid two-sided Bank of Taiwan posting",
        "Separate what warrants a review from what warrants a change in direction",
        "timezone-aware expires_at within the opportunity's stated horizon",
        "applies to that price only",
        "The current review request deadline limits only this analysis",
        "Use the same deadline only when the plan premise or the user's time limit independently requires it",
        "A new posting can arrive after the current one expires",
        "Register a successor only if genuinely new evidence changes the reason for review",
        "Do not use this as a fallback for an ordinary HOLD",
        "keep risk conditions in risk_review_plan",
        "with no trading authority or predetermined direction",
        "Reassess the direction whether that premise holds or fails",
        "Existing price and risk plans are independent",
        "a fresh quote is needed only to price an order",
        "compare the new quote with that stated premise",
    )),
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_next_posting_review_is_an_explicit_native_opportunity_plan(lang, requirements, json_mode):
    set_config_override({"language": {"invest_lang": lang}})
    bank_prompt = build_cio_prompt({"symbol": "BOT-CNY-GOLD"}, json_mode=json_mode)
    for text in (*requirements, '"next_bank_posting": true', '"conditions": []', '"logic": "all"',
                 "REVIEW_PLAN_JSON", "review_plan", "REASSESSMENT_PLAN_JSON", "reassessment_plan",
                 "change_reason", "replaces_plan_id"):
        assert text in bank_prompt

    other_prompt = build_cio_prompt({"symbol": "SYNTHETIC"}, json_mode=json_mode)
    assert "next_bank_posting" not in other_prompt
    assert "reassessment_plan" not in other_prompt


@pytest.mark.parametrize("direction", ["ACCUMULATE", "TRIM"])
def test_zero_sizing_preserves_otherwise_unconstrained_direction(direction):
    proposal = {"verdict": direction, "confidence": 0.6, "dominant_view": "quant",
                "suggested_alloc_cny": 0, "exit_intent": "risk_reduction" if direction=="TRIM" else None}
    value = parse_cio_memo("synthetic research memo", fields=proposal)
    assert value["verdict"] == direction
    assert value["alloc_cny"] == 0
