"""Source-bound report display must not create account facts or permissions."""
import copy
import hashlib
import json

import pytest

from openinvest.core.committee.cio_parse import parse_cio_memo
from openinvest.core.committee.scenarios import (
    apply_scenario_validation,
    decision_display_memo,
    market_citation_catalog,
    render_market_citations,
    validate_market_citations,
    validate_scenarios,
)


CONTEXT='synthetic-analysis-context'
REPORT='高盛称布伦特原油周内涨约6%至117美元。'
FED_RUNOFF_REPORT = (
    "The FOMC cut the federal funds target by 25 basis points to 4.50%–4.75%, "
    "continued balance-sheet runoff, and said inflation remained somewhat elevated."
)
FED_TARIFF_REPORT = (
    "美联储褐皮书综合地区联系人反馈称，美国经济活动整体变化不大，就业基本稳定、劳动力需求偏弱，"
    "价格继续上涨，关税成本向终端价格的传导程度不一。"
)
FED_RATE_STANCE = (
    "波士顿联储行长柯林斯表示，招聘明显放缓而通胀仍偏高；若劳动力市场没有显著转弱的证据，"
    "她个人对近期进一步降息持谨慎态度。"
)
FUTURE_BUYBACK_FEE_CAUTION = (
    "中间价回落也不代表未来客户买入价会低于当前客户卖出价，并足以覆盖适用费用"
)
BANK_ENTRY_HURDLE = "银行买入价即使恢复到近五场同侧高位，也不足以覆盖按最近银行卖出价入场的成本"
QUOTED_ENTRY_CONDITION = "按最新银行卖出价假设入场的新增仓位仍未覆盖挂牌买入成本"
BANK_REENTRY_CONDITION = "须以卖出时的银行买入价和回补时的银行卖出价比较，并扣除额外费用"


def test_dated_ask_premium_may_exclude_unknown_charges_only_with_matching_market_formula():
    report = "For the 2024-05-09 posting, the ask premium uses its own sides: (541.45000 - 533.80000) / 533.80000 = +1.433%."
    statement = ("以五月九日已完成挂牌为例，卖出价减去同盘买入价，再除以该盘买入价，"
                 "溢价为1.433%，未计额外费用。[premium] 这个例子只说明挂牌关系。")

    def check(text, source=report, scope="market"):
        source_field = {"market": "market_data", "macro": "macro_data"}[scope]
        return validate_scenarios(None, [], memo=text, context_id=CONTEXT,
            fields={"market_citations": [{"citation_id": "premium", "source_id": scope, "source_quote": source}]},
            market_sources=market_citation_catalog({source_field: source}))["errors"]

    assert not check(statement)
    assert not check(statement.replace("五月九日", "2024-05-09"))
    assert not check(statement.replace("五月九日", "5月9日"))
    for text, source, scope in (
        (statement.replace("五月九日", "五月十日"), report, "market"),
        (statement.replace("五月九日", "五月一一十日"), report.replace("2024-05-09", "2024-05-10"), "market"),
        (statement.replace("五月九日", "2025-05-09"), report, "market"),
        (statement.replace("1.433%", "1.434%"), report, "market"),
        (statement, report.replace("/ 533.80000", "/ 540.00000"), "market"),
        (statement, report.replace("541.45000", "544.45000"), "market"),
        (statement, report, "macro"),
        ("我的实际赎回费用为[premium]。", report, "market"),
        ("以该笔挂牌为例，已计入实际成交费用。[premium]", report, "market"),
    ):
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in check(text, source, scope)}


def catalog(text=REPORT):
    return market_citation_catalog({'event_brief':text})


def citation(**changes):
    return {'citation_id':'oil_report','source_id':'events','source_quote':REPORT,**changes}


def validate(items=None,**kwargs):
    return validate_scenarios(None,[],fields={'market_citations':[citation()] if items is None else items},
                              context_id=CONTEXT,market_sources=catalog(),**kwargs)


def test_catalog_selects_only_original_market_inputs_and_hashes_exact_bytes():
    facts={'market_data':'  Shares rose to USD 117.\n','macro_data':'DXY -0.8%',
           'event_brief':REPORT,'portfolio_summary':'账户损失117美元',
           'analyst_MACRO':'SIGNAL: risk_on','model_plans':'purchase USD 117'}
    sources=market_citation_catalog(facts)
    assert set(sources)=={'market','macro','events'}
    assert sources['market']['text']==facts['market_data']
    assert sources['market']['source_sha256']==hashlib.sha256(facts['market_data'].encode()).hexdigest()
    assert sources['events']['kind']=='normalized_reports_not_verified_truth'
    assert market_citation_catalog({'market_data':None,'macro_data':' ','event_brief':'not_provided'})=={}


@pytest.mark.parametrize('key,source_id,text',[
    ('event_brief','events',REPORT),
    ('market_data','market','Company shares rose to AUD 23.40.'),
    ('macro_data','macro','Gold was quoted at USD 2000/oz.'),
    ('event_brief','events','Bank of America reported gold at USD 2000/oz.'),
    ('event_brief','events','银行报道黄金现价2000美元/盎司。'),
])
def test_report_prices_are_generic_and_never_native_position_quotes(key,source_id,text):
    result=validate_scenarios(None,[],fields={'market_citations':[citation(source_id=source_id,source_quote=text)]},
                              context_id=CONTEXT,market_sources=market_citation_catalog({key:text}))
    assert not result['errors'] and result['results']==[]
    receipt=result['market_citation_validation'];row=receipt['citations'][0]
    assert row['context_ref']==CONTEXT and row['source_quote']==text
    assert row['source_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert row['quote_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert receipt['native_position_quote_qualification_granted'] is False
    assert receipt['source_validity_changed'] is False
    assert receipt['trading_or_learning_permission_granted'] is False
    assert result['trading_or_learning_permission_granted'] is False


@pytest.mark.parametrize('override',[
    {'source_quote':REPORT.replace('117','118')},
    {'source_quote':REPORT.replace('美元','澳元')},
    {'source_id':'market'},
    {'source_id':'account'},
    {'source_id':'analyst_MACRO'},
    {'source_id':'model_plans'},
    {'source_id':[]},
    {'context_ref':'different-context'},
    {'context_ref':{}},
    {'source_quote':''},
    {'source_quote':True},
    {'citation_id':'117'},
    {'citation_id':'money USD 117'},
    {'citation_id':'a'*65},
    {'price':117},
    {'status':'qualified'},
    {'source_sha256':'model-provided-hash'},
])
def test_bad_citation_is_rejected_without_formal_display(override):
    result=validate([citation(**override)])
    assert result['errors'] and not render_market_citations(result)
    verdict={'verdict':'ACCUMULATE','alloc_cny':1000}
    apply_scenario_validation(verdict,result)
    assert verdict['verdict']=='ACCUMULATE' and verdict['alloc_cny']==0
    assert verdict['decision_status']=='REVIEW_REQUIRED'


@pytest.mark.parametrize('items',[None,{},'117美元',[None],[{}]])
def test_citation_collection_schema_is_strict(items):
    result=validate_scenarios(None,[],fields={'market_citations':items},market_sources=catalog())
    assert result['errors']


def test_duplicate_ids_grant_no_exemptions_or_display():
    result=validate([citation(),citation()])
    assert any(e['code']=='market_citation_id_duplicate' for e in result['errors'])
    assert not result['market_citation_validation']['citations']
    assert not render_market_citations(result)


@pytest.mark.parametrize('memo',[
    '账户现金为[oil_report]。',
    '我的持仓账面损失为[oil_report]。',
    'Account cash is oil_report.',
    'My unrealized loss: [OIL_REPORT].',
    '账户现金：\n[oil_report]',
    '我的持仓账面损失，等于[oil_report]。',
    'Cash balance:\n[oil_report]',
    '[oil_report] equals account cash.',
])
def test_market_citation_id_cannot_substitute_for_a_personal_amount(memo):
    result=validate(memo=memo)
    assert any(e['code']=='market_citation_account_reference_forbidden' for e in result['errors'])
    assert not validate(memo='市场能源报道见[oil_report]。')['errors']


@pytest.mark.parametrize('memo',[
    '当前持仓的市场风险来自[oil_report]所述能源冲击。',
    'Current holdings face market risk from [oil_report].',
    '账面波动受到[oil_report]所述市场冲击影响。',
    'Account cash is not reported; market risk comes from [oil_report].',
])
def test_qualitative_market_causality_does_not_assign_a_report_price_to_the_account(memo):
    assert not validate(memo=memo)['errors']


def test_account_value_relationship_across_support_items_stays_visible():
    fields={'market_citations':[citation()], 'market_assessment':{'support':['账户现金：','[oil_report]']}}
    result=validate_scenarios(None,[],fields=fields,market_sources=catalog())
    assert any(e['code']=='market_citation_account_reference_forbidden' for e in result['errors'])


def test_overlapping_value_words_are_scanned_without_exponential_backtracking():
    from openinvest.core.committee.scenarios import _value_link
    assert _value_link('约为'*2000) is True
    assert _value_link('约为'*2000+'市场风险来自') is False
    assert _value_link('equal '*2000+'because') is False


def test_text_protocol_citation_id_has_the_same_account_scope_boundary():
    memo='MARKET_CITATIONS_JSON: '+json.dumps([citation()],ensure_ascii=False)+'\n账户现金为[oil_report]。'
    result=validate_scenarios(None,[],memo=memo,market_sources=catalog())
    assert any(e['code']=='market_citation_account_reference_forbidden' for e in result['errors'])


@pytest.mark.parametrize('text',[
    '布伦特117美元，账户现金为1000美元。',
    '油价117美元，账面亏损为零。',
    '持仓数量20份，成本95美元。',
    '预算117美元，单笔金额100美元。',
    '个人止损为117美元。',
    'Oil USD 117; my account PnL is zero.',
    'Gold USD 2000/oz; position quantity 20.',
])
def test_original_source_cannot_launder_account_numbers(text):
    result=validate_scenarios(None,[],fields={'market_citations':[citation(source_quote=text)]},
                              market_sources=catalog(text))
    assert any(e['code']=='market_citation_account_scope_forbidden' for e in result['errors'])
    assert not render_market_citations(result)


def test_only_exact_source_quote_slot_is_exempt():
    for fields in [
        {'market_citations':[citation()],'market_assessment':{'support':REPORT}},
        {'market_citations':[citation()],'alternatives':[{'counterevidence':REPORT}]},
        {'market_citations':[citation()],'memo':REPORT},
        {'market_citations':[citation(extra={'source_quote':'账户亏损0 CNY'})]},
    ]:
        result=validate_scenarios(None,[],fields=fields,market_sources=catalog())
        assert result['errors']
    assert validate(memo='账户亏损为0 CNY。')['errors']
    assert validate(memo=REPORT)['errors']
    assert not validate(memo='油价报道见[oil_report]；RSI 35、市场波动2%。')['errors']


def test_source_kind_and_hash_are_bound_and_no_extra_authority_is_accepted():
    for changes in [{'kind':'model_assessment_not_raw_fact_or_user_instruction'},
                    {'source_sha256':'forged'}, {'text':'different report'}]:
        sources=copy.deepcopy(catalog());sources['events'].update(changes)
        result=validate_market_citations([citation()],market_sources=sources)
        assert result['errors'] and not result['citations']


@pytest.mark.parametrize('context_ref',[None,CONTEXT])
def test_optional_context_is_derived_even_when_not_provided_by_model(context_ref):
    result=validate([citation(context_ref=context_ref)])
    assert not result['errors']
    assert result['market_citation_validation']['citations'][0]['context_ref']==CONTEXT
    engineering=validate_scenarios(None,[],fields={'market_citations':[citation()]},market_sources=catalog())
    assert not engineering['errors']
    assert engineering['market_citation_validation']['context_ref'] is None
    assert engineering['market_citation_validation']['trading_or_learning_permission_granted'] is False


def test_json_and_text_protocol_retain_and_validate_the_same_citations():
    items=[citation(context_ref=CONTEXT)]
    fields={'verdict':'HOLD','confidence':.6,'suggested_alloc_cny':0,'market_citations':items}
    text='VERDICT: HOLD\nCONFIDENCE: 0.6\nSUGGESTED_ALLOC_CNY: 0\nMARKET_CITATIONS_JSON: '+json.dumps(items,ensure_ascii=False)
    json_parsed=parse_cio_memo('市场报道见[oil_report]',fields=fields)
    text_parsed=parse_cio_memo(text)
    receipts=[]
    for memo,parsed in [('市场报道见[oil_report]',json_parsed),(text,text_parsed)]:
        assert parsed['market_citations']==items
        assert '_unrecognized_json_fields' not in parsed
        result=validate_scenarios(None,[],memo=memo,fields=parsed['_raw_proposal'],
                                  context_id=CONTEXT,market_sources=catalog())
        assert not result['errors']
        receipts.append(result['market_citation_validation'])
    assert receipts[0]==receipts[1]
    primitive=validate_scenarios(None,[],memo=text,context_id=CONTEXT,market_sources=catalog())
    assert not primitive['errors'] and primitive['market_citation_validation']==receipts[0]


@pytest.mark.parametrize('payload',['{"source_quote":"117美元"}','not-json','[]\nMARKET_CITATIONS_JSON: []'])
def test_bad_or_duplicate_text_protocol_is_not_displayable(payload):
    text='VERDICT: HOLD\nMARKET_CITATIONS_JSON: '+payload
    parsed=parse_cio_memo(text)
    result=validate_scenarios(None,[],memo=text,fields=parsed['_raw_proposal'],market_sources=catalog())
    assert result['errors'] and not render_market_citations(result)


def test_legacy_output_without_citations_keeps_its_old_checks():
    for memo,fields in [('VERDICT: HOLD',None),('qualitative',{'verdict':'HOLD'})]:
        parsed=parse_cio_memo(memo,fields=fields)
        assert 'market_citations' not in parsed
        result=validate_scenarios(None,[],memo=memo,fields=parsed['_raw_proposal'])
        assert not result['errors'] and not render_market_citations(result)
    assert validate_scenarios(None,[],memo=REPORT)['errors']


def test_display_separates_reports_from_advice_and_suppresses_untrusted_inputs():
    result=validate()
    for status in ['READY','REVIEW_REQUIRED','DATA_UNTRUSTED']:
        verdict={'verdict':'HOLD','decision_status':status,'reasoning_review':{'status':'passed'}}
        display=decision_display_memo(verdict,'油价报道见[oil_report]',result)
        if status=='DATA_UNTRUSTED':assert REPORT not in display
        else:
            assert REPORT in display and '仅核对原文存在' in display
            assert '不是持仓原生报价' in display
        if status=='REVIEW_REQUIRED':assert '油价报道见[oil_report]' not in display


@pytest.mark.parametrize(("lang", "message"), [
    ("zh", "方向初判为 TRIM。等待下一笔已核双边报价复核。"),
    ("en", "Provisional direction is TRIM. Review awaits the next verified two-sided bank quotation."),
])
def test_pending_reassessment_preserves_only_checked_evidence(lang, message):
    from openinvest.core.config import set_config_override

    set_config_override({"language": {"invest_lang": lang}})
    verdict = {"verdict": "TRIM", "decision_status": "REVIEW_REQUIRED", "alloc_cny": 0,
               "reassessment_plan": {"next_bank_posting": True}, "bank_reassessment_basis": "advice",
               "qualification_reason": "bank_posting_reassessment", "reasoning_review": {"status": "passed"}}
    original = "Original suggestion for an unchecked CNY 999,123 amount"
    validation = validate()
    memo = decision_display_memo(verdict, original, validation)
    assert memo.startswith("[REASSESSMENT_PENDING] " + message)
    assert REPORT in memo and original not in memo and "999,123" not in memo

    untrusted = decision_display_memo({**verdict, "decision_status": "DATA_UNTRUSTED"}, original, validation)
    assert untrusted.startswith("[QUALITY_ALERT]") and REPORT not in untrusted and original not in untrusted


def test_source_markdown_is_displayed_as_report_text_not_executable_formatting():
    text='Oil USD 117 [click](https://invalid.example)\n# heading <script>'
    result=validate_scenarios(None,[],fields={'market_citations':[citation(source_quote=text)]},
                              market_sources=catalog(text))
    assert not result['errors']
    rendered=render_market_citations(result)
    assert '[click](' not in rendered and '<script>' not in rendered
    assert '\n  > # heading' in rendered


@pytest.mark.parametrize('lang',['zh','en'])
def test_cio_prompt_declares_currency_report_channel_in_both_languages(monkeypatch,lang):
    monkeypatch.setenv('INVEST_LANG',lang)
    from openinvest.capabilities.committee.cio.cio import build_cio_prompt
    prompt=build_cio_prompt({'symbol':'TEST','display_name':'Synthetic'},json_mode=True)
    assert 'market_citations' in prompt and 'source_quote' in prompt and '[citation_id]' in prompt
    assert 'Market statistics may be cited' not in prompt


@pytest.mark.parametrize("memo", [
    "调仓可能产生执行成本。[market_a][market_b]",
    "减持会减少后续反弹参与，并可能产生执行成本。[market_a][market_b]",
    "调整订单时或许会涉及交易费用。 [market_b]",
    "再平衡也许会增加额外的交易手续费。[market_b]",
    "Rebalancing could incur additional transaction costs. [market_a]",
    "Trading may involve execution fees. [market_b]",
])
def test_bound_sources_may_follow_a_qualitative_execution_cost_caveat(memo):
    cites = [citation(citation_id=key) for key in ("market_a", "market_b")]
    result = validate(items=cites, memo=memo)
    assert not result["errors"]
    assert not result["market_citation_validation"]["trading_or_learning_permission_granted"]
    assert not result["market_citation_validation"]["native_position_quote_qualification_granted"]


@pytest.mark.parametrize("memo", [
    "本账户余额采用段末唯一的报价。减仓可能涉及交易成本。[market_a]",
    "可能产生执行成本。\n[market_a]",
    "执行成本为[market_a]。", "可能产生的交易费用：[market_b]", "手续费。[market_a]",
    "账户执行成本。\n[market_a]", "[market_a] equals transaction cost.",
    "下单可能产生交易成本，等于[market_b]。",
    "计划减仓20%，可能产生执行成本。[market_a]",
    "计划减仓三成，可能产生执行成本。[market_b]",
    "账户余额为[market_a]，下单可能产生执行成本。[market_b]",
    "本账户的费用由该报道确定，可能产生执行成本。[market_a]",
    "可能产生执行成本。[market_a]；实际费用就按该报道金额。",
    "可能产生执行成本。[market_a][missing_id]",
    "Cash balance:\n[market_a]. Rebalancing might incur additional trading costs. [market_b]",
    "The transaction fee is [market_b].", "[market_b]为交易费用", "[market_b]等于执行成本",
])
def test_fee_caveat_never_grants_an_account_amount_or_reference_assignment(memo):
    cites = [citation(citation_id=key) for key in ("market_a", "market_b")]
    result = validate(items=cites, memo=memo)
    assert "market_citation_account_reference_forbidden" in {e["code"] for e in result["errors"]}


def test_explicit_fee_amount_remains_untyped_even_with_a_cost_caveat_later():
    text = "费用为120 CNY。随后调仓可能增加执行成本。[market_a]"
    result = validate(items=[citation(citation_id="market_a")], memo=text)
    assert "untyped_financial_narrative" in {e["code"] for e in result["errors"]}


@pytest.mark.parametrize("report", [
    "Gold ETF inflows slow to US$2.7B in October as holdings hit record",
    "Central banks’ gold holdings rose during the quarter",
    "黄金ETF总持仓在本周增加。",
])
def test_public_inventory_is_attributed_only_to_the_bound_event(report):
    fields = {"market_citations": [citation(source_quote=report)]}
    result = validate_scenarios(None, [], fields=fields, market_sources=catalog(report))
    assert result["errors"] == []
    assert result["market_citation_validation"]["status"] == "bound"
    assert not result["market_citation_validation"]["native_position_quote_qualification_granted"]


def test_fed_balance_sheet_runoff_is_a_quoted_public_macro_report():
    sources = market_citation_catalog({"macro_data": "Federal Reserve Board | " + FED_RUNOFF_REPORT})
    item = citation(source_id="macro", source_quote=FED_RUNOFF_REPORT)
    result = validate_scenarios(None, [], fields={"market_citations": [item]}, market_sources=sources)
    assert result["errors"] == []
    receipt = result["market_citation_validation"]
    assert receipt["citations"][0]["source_quote"] == FED_RUNOFF_REPORT
    assert receipt["native_position_quote_qualification_granted"] is False
    assert receipt["trading_or_learning_permission_granted"] is False


@pytest.mark.parametrize("report", [FED_TARIFF_REPORT, FED_RATE_STANCE])
def test_fed_public_tariffs_and_rate_stance_bind_with_separate_market_quotes(report):
    quote = "Bank gold passbook posted quotes: bank bid 936.70000 CNY/g; bank ask 947.95000 CNY/g."
    sources = market_citation_catalog({"macro_data": report, "market_data": quote})
    items = [
        citation(citation_id="fed_report", source_id="macro", source_quote=report),
        citation(citation_id="bank_posting", source_id="market", source_quote=quote),
    ]
    result = validate_scenarios(None, [], fields={"market_citations": items}, market_sources=sources)
    assert result["errors"] == []
    receipt = result["market_citation_validation"]
    assert [item["source_quote"] for item in receipt["citations"]] == [report, quote]
    assert receipt["status"] == "bound"
    assert not receipt["native_position_quote_qualification_granted"]
    assert not receipt["trading_or_learning_permission_granted"]


@pytest.mark.parametrize("report", [FED_TARIFF_REPORT, FED_RATE_STANCE])
@pytest.mark.parametrize("private_clause", [
    "账面成本为 USD 900", "账户关税成本为 USD 900", "她的个人邮箱是 test@example.test",
    "她个人已实现损失为 USD 900", "你的止损价为 USD 900",
])
def test_fed_public_scope_cannot_hide_private_claims_in_source_record(report, private_clause):
    source = report.removesuffix("。") + "，" + private_clause + "。"
    sources = market_citation_catalog({"macro_data": source})
    item = citation(source_id="macro", source_quote=report.removesuffix("。"))
    result = validate_market_citations([item], market_sources=sources)
    assert result["status"] == "invalid"
    assert "market_citation_account_scope_forbidden" in {error["code"] for error in result["errors"]}


@pytest.mark.parametrize("report", [FED_TARIFF_REPORT, FED_RATE_STANCE])
def test_fed_public_scope_is_limited_to_macro_reports(report):
    result = validate_market_citations([citation(source_quote=report)], market_sources=catalog(report))
    assert result["status"] == "invalid"
    assert "market_citation_account_scope_forbidden" in {error["code"] for error in result["errors"]}


@pytest.mark.parametrize(("source", "fragment"), [
    (FED_RUNOFF_REPORT + " Current account balance: CNY 2000.", FED_RUNOFF_REPORT),
    (FED_RUNOFF_REPORT + " 当前持仓数量为 100 克。", FED_RUNOFF_REPORT),
    ("The FOMC continued my balance-sheet runoff.", "my balance-sheet runoff."),
    ("The Federal Reserve maintained rates. Continued balance-sheet runoff.", "Continued balance-sheet runoff."),
    ("The FOMC maintained rates; continued balance-sheet runoff.", "continued balance-sheet runoff."),
    ("The FOMC maintained rates。continued balance-sheet runoff.", "continued balance-sheet runoff."),
])
def test_fed_public_policy_scope_does_not_extend_to_other_claims(source, fragment):
    sources = market_citation_catalog({"macro_data": source})
    item = citation(source_id="macro", source_quote=fragment)
    result = validate_market_citations([item], market_sources=sources)
    assert result["status"] == "invalid"
    assert "market_citation_account_scope_forbidden" in {error["code"] for error in result["errors"]}


@pytest.mark.parametrize("report", [
    "Your ETF holdings are USD 300",
    "Gold ETF inflows pause as holdings hit record; portfolio balance: USD 15",
    "黄金ETF总持仓增加，我的账户余额为30元。",
    "Private account holdings reached a record.",
    "ETF holdings exceed my cash.",
])
def test_public_subject_cannot_authorize_another_financial_claim(report):
    result = validate_market_citations([citation(source_quote=report)], market_sources=catalog(report))
    assert any(e["code"] == "market_citation_account_scope_forbidden" for e in result["errors"])


@pytest.mark.parametrize(("source","fragment"), [
    ("Your ETF total holdings were USD 300.", "ETF total holdings were USD 300."),
    ("Our gold ETF inflows rose while holdings hit a record.", "ETF inflows rose while holdings hit a record."),
    ("Alice’s ETF total holdings reached USD 300.", "ETF total holdings reached USD 300."),
    ("客户的黄金ETF总持仓达到500克。", "黄金ETF总持仓达到500克"),
    ("账户现金：\nUSD 3500", "USD 3500"),
    ("My holdings cost USD 300.", "USD 300"),
    ('{"title":"行业ETF总持仓创新高。","other":"我的黄金ETF总持仓为45克。"}', "黄金ETF总持仓为45克"),
])
def test_substring_retains_private_source_owner(source,fragment):
    result=validate_scenarios(None, [], fields={"market_citations":[citation(source_quote=fragment)]},
                              market_sources=catalog(source))
    assert "market_citation_account_scope_forbidden" in {e["code"] for e in result["errors"]}
    assert not render_market_citations(result)


def test_public_fund_quote_in_separate_report_keeps_its_own_scope():
    public="Gold ETF aggregate holdings rose during the week."
    source=json.dumps({"reports":[{"title":public},{"title":"My ETF holdings cost USD 300."}]},separators=(",",":"))
    result=validate_scenarios(None,[],fields={"market_citations":[citation(source_quote=public)]},
                              market_sources=catalog(source))
    assert result["market_citation_validation"]["status"] == "bound"


@pytest.mark.parametrize(('report','fragment'), [
    ('Client’s gold ETF aggregate holdings rose.\nPrices steadied.', 'gold ETF aggregate holdings rose.\nPrices steadied.'),
    ('ETF total holdings were USD 300.\nYour ETF total holdings were USD 300.', 'ETF total holdings were USD 300.'),
    ('市场黄金报价117美元/盎司。','117美元/盎司'),
    ('Gold reached USD 1475/oz this week.','USD 1475/oz'),
])
def test_incomplete_or_ambiguously_owned_source_is_not_displayed(report,fragment):
    result=validate_scenarios(None,[],fields={'market_citations':[citation(source_quote=fragment)]},
                              market_sources=catalog(report))
    assert result['errors'] and not render_market_citations(result)


@pytest.mark.parametrize("comment", [
    "若银行卖出挂牌加适用买入费用低于现有含费均价，也可摊低均价。[oil_report]",
    "卖出须以银行买入挂牌为变现参考；单纯卖出通常不降低余仓的加权买入均价。[oil_report]",
    "若实际新购含费单价仍较低，才会拉低均价。[oil_report]",
    "若浅突破反转，先卖出再以更低的含费价格买回，才可能改善再建仓成本。[oil_report]",
    "等待能避免新增仓位的回撤和买入摩擦，但保护不了现有仓位。[oil_report]\n\n近期波动仍待核验。",
    "相关事件尚未自动监测。[oil_report]\n\n账面损失不会因为不卖而消失，也不是卖出时才产生。",
    "单纯卖出通常不改变余仓加权买入均价。[oil_report]",
    "顺势增加不要求买价低于原均价。[oil_report]",
    "假设买入，也不能降低账本含费均价。[oil_report]",
    "先卖再买需覆盖两次成交的摩擦和费用。[oil_report]",
    "已有回升，但未来银行买入价才有望覆盖本场银行卖出价及适用费用[oil_report]。",
    "卖后买回才可能改善往返净成本。[oil_report]",
    "最新银行卖出价高于纸面含费均价，按该挂牌不能摊低成本。[oil_report]",
    "仅重返前高未必足以覆盖新增成本。[oil_report] 波动参照不足，暂无确切预测。",
    "维持不必承担交易成本。[oil_report]",
    "此时维持也不立即支付调整仓位的交易成本。[oil_report]",
    "维持原敞口可完整参与低位反弹，也不产生本轮交易成本。[oil_report][other]",
    "早前低位附近可能反弹。净买回优势须比较退出时银行买入价与未来买回时银行卖出价，"
    "并计入适用额外费用；中点回落不等于能够净省成本。[oil_report][other]",
    "假设银行买入价回到早前低位挂牌，用于比较维持全部敞口的市值敏感度；"
    "不代表预测、损失上限或已实现损益。[oil_report]",
    "同向历史小样本计入双边报价后多数未盈利，[oil_report]、[other]。等待会牺牲潜在增量收益。",
    "可比小样本多数未覆盖双边成本，[oil_report]。该挂牌的客户买入价高于纸面含费均价。",
    "最近挂牌的客户买入价低于账本均价，但只有实际含费买入价仍低于均价才会摊低成本。[oil_report][other]",
    "若明确需要释放资金，退出可以降低价格风险并释放纸面资金。[oil_report]",
    "现在减仓会少参与可能延续的反弹，卖出须看银行买入价及适用费用。[oil_report] [other]",
    f"多期涨势仍在，卖后可能踏空；{FUTURE_BUYBACK_FEE_CAUTION}。[oil_report][other]",
    f"最新挂牌从前一场高位回落，且{BANK_ENTRY_HURDLE}[oil_report][other]。先持有仍能参与上涨。",
    f"若回落延续，先卖后买存在条件性机会，但{BANK_REENTRY_CONDITION}[oil_report][other]。",
    f"即使银行买入价回到近期同侧前高，{QUOTED_ENTRY_CONDITION}。[oil_report][other] 若延续行情强到未来银行买入价超过门槛才有净收益。",
])
def test_citation_attached_to_completed_qualitative_comment_keeps_market_scope(comment):
    result = validate(items=[citation(), citation(citation_id="other")], memo=comment)
    assert not result["errors"]
    assert result["market_citation_validation"]["status"] == "bound"


@pytest.mark.parametrize(("source_id", "prefix", "fees", "references", "allowed"), [
    ("market", "", "额外费用", "[posted_quotes][recent_returns]", True),
    ("events", "", "额外费用", "[posted_quotes][recent_returns]", False),
    ("market", "", "额外费用", "[posted_quotes][missing]", False),
    ("market", "", "我的额外费用", "[posted_quotes]", False),
    ("market", "", "额外费用 120 CNY", "[posted_quotes]", False),
    ("market", "实际费用为[posted_quotes]。", "额外费用", "[posted_quotes]", False),
])
def test_bank_buyback_fee_comparison_is_a_market_caveat(source_id, prefix, fees, references, allowed):
    quote = "Bank gold passbook posted quotes: bank bid 844.90000 CNY/g; bank ask 855.30000 CNY/g."
    returns = "One-session change +1.9305%."
    source_key = "market_data" if source_id == "market" else "event_brief"
    sources = market_citation_catalog({source_key: f"{quote}\n{returns}"})
    items = [
        citation(citation_id="posted_quotes", source_id=source_id, source_quote=quote),
        citation(citation_id="recent_returns", source_id=source_id, source_quote=returns),
    ]
    support = (
        prefix + "若冲高后明显回吐，先卖后买可能改善换回价格，"
        f"但须用卖出时的银行买入价和买回时的银行卖出价比较，并另计{fees}。{references}"
    )
    fields = {"market_citations": items, "alternatives": [{"kind": "trim_buyback", "support": support}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["market_citation_validation"]["status"] == "bound"
    if allowed:
        assert result["errors"] == []
    else:
        protection_codes = {"market_citation_account_reference_forbidden", "untyped_financial_narrative"}
        assert protection_codes.intersection(error["code"] for error in result["errors"])
    assert not result["trading_or_learning_permission_granted"]


@pytest.mark.parametrize("conditional", [
    "若反弹失败，新增仓既承担银行买入价下跌，也要跨越入场点差及额外费用",
    "若反弹失败并出现足够深的回落，才有条件在按银行买入价卖出后，以更低的银行卖出价买回，并覆盖额外费用",
    "急涨后有回踩的可能；若未来客户买入价低于本次客户卖出价，且差额足以覆盖额外交易费用，买回同等敞口才可能改善净成本",
    "已有纸面敞口；若本次修复失败并跌破前低，减少一部分可降低后续下跌影响，理由不依赖以后能否买回，也不取决于历史买入成本",
])
def test_conditional_cost_comparisons_only_allow_bound_market_annotations(conditional):
    quote = "Bank gold passbook posted quotes: bank bid 364.95000 CNY/g; bank ask 370.35000 CNY/g."
    returns = "Five-session change -0.3388%."
    sources = market_citation_catalog({"market_data": f"{quote}\n{returns}", "event_brief": REPORT})
    items = [
        citation(citation_id="posted_quotes", source_id="market", source_quote=quote),
        citation(citation_id="recent_returns", source_id="market", source_quote=returns),
        citation(citation_id="news"),
    ]
    annotated = conditional + "。[posted_quotes][recent_returns]"
    fields = {"market_citations": items, "alternatives": [{"kind": "ADD", "counterevidence": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == []
    assert result["market_citation_validation"]["status"] == "bound"
    assert not result["market_citation_validation"]["native_position_quote_qualification_granted"]
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        conditional + "。[posted_quotes][news]",
        conditional + "。\n[posted_quotes]",
        annotated + " [unbound]",
        annotated + " [",
        "本账户实际费用为[posted_quotes]。" + annotated,
        "本账户实际往返净成本为[posted_quotes]。" + annotated,
        "本账户历史买入成本为[posted_quotes]。" + annotated,
        conditional + "为[posted_quotes]。",
    ):
        fields["alternatives"][0]["counterevidence"] = invalid
        invalid_result = validate_scenarios(None, [], fields=fields, market_sources=sources)
        assert "market_citation_account_reference_forbidden" in {e["code"] for e in invalid_result["errors"]}

    fields["alternatives"][0]["counterevidence"] = "用户已设定止损价为364.95 CNY/g。[posted_quotes]。" + annotated
    invalid_result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert "untyped_financial_narrative" in {e["code"] for e in invalid_result["errors"]}


@pytest.mark.parametrize("comparison", [
    "同银行方向匹配样本中，第五场中间价上涨多于下跌；按原生双边报价比较，加仓和减仓相对维持的中位差均为负",
    "匹配样本中，按银行买入价比较且不买回，减仓相对维持的期末中位差为负0.075%",
])
def test_matched_bank_history_can_exclude_unknown_fees(comparison):
    terminal = (
        "Matching earlier paths (8): fifth midpoint rose 5 times and fell 3 times. "
        "Adding beat keeping exposure 3 times (median -1.086%), and reducing beat keeping exposure 3 times (median -0.075%)."
    )
    sources = market_citation_catalog({"market_data": terminal, "event_brief": REPORT})
    items = [citation(citation_id="match_terminal", source_id="market", source_quote=terminal), citation(citation_id="news")]
    annotation = comparison + "，未计未知额外费用。"
    fields = {"market_citations": items, "alternatives": [{"kind": "HOLD_EXISTING", "support": annotation + "[match_terminal]"}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == []
    assert result["market_citation_validation"]["status"] == "bound"
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        annotation + "\n[match_terminal]",
        annotation + "[match_terminal][news]",
        annotation + "[match_terminal][missing]",
        comparison + "，本账户实际成交费用为[match_terminal]。",
        "本账户实际费用为[match_terminal]。" + annotation + "[match_terminal]",
    ):
        fields["alternatives"][0]["support"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


def test_bank_path_medians_can_qualify_unknown_fees_without_citing_an_account_value():
    outcomes = ("Matching earlier paths (10): fifth midpoint rose 4 times and fell 6 times. "
                "Adding beat keeping exposure 3 times (median -0.716%).")
    declines = ("Median interim difference for adding exposure (lowest posted bid minus first subsequent ask): "
                "-2.051% of each path's decision-time midpoint.")
    sources = market_citation_catalog({"market_data": f"{outcomes}\n{declines}", "event_brief": REPORT})
    items = [citation(citation_id="matched_outcomes", source_id="market", source_quote=outcomes),
             citation(citation_id="interim_bids", source_id="market", source_quote=declines),
             citation(citation_id="news")]
    comparison = (
        "匹配路径中，加仓相对维持的中位结果为−0.716%，"
        "途中记录的最低买入价相对首笔卖出价的中位差为−2.051%，均未计未知额外费用。"
    )
    annotated = comparison + "[matched_outcomes] [interim_bids]"
    fields = {"market_citations": items, "alternatives": [{"kind": "ADD", "counterevidence": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == [] and result["market_citation_validation"]["status"] == "bound"
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        comparison + "\n[matched_outcomes] [interim_bids]",
        comparison + "[matched_outcomes] [news]",
        comparison + "[matched_outcomes] [missing]",
        comparison.replace("均未计未知额外费用。", "实际账户费用为") + "[matched_outcomes]",
        "本账户实际费用为[matched_outcomes]。" + annotated,
        annotated + "。本账户实际费用为[interim_bids]。",
    ):
        fields["alternatives"][0]["counterevidence"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


def test_unpriced_extra_fee_clause_can_annotate_public_results_before_following_prose():
    market = ("Matching earlier paths (8): fifth midpoint rose 4 times and fell 4 times. "
              "Adding beat keeping exposure 1 times (median -1.055%).")
    sources = market_citation_catalog({"market_data": market, "event_brief": REPORT})
    items = [citation(citation_id="matched_results", source_id="market", source_quote=market),
             citation(citation_id="news")]
    base = "同向匹配结果落后于维持，但样本少、对抽样起点敏感，"
    caveat = "也没有计入未知额外费用。"
    attached = "[matched_results] 五场终点收益概率和五场内首次触价概率均未知。"
    fields = {"market_citations": items}
    for phrase in (caveat, "仍未包括未知的附加费用。", "尚未计算未知额外费用。", "也不含未知额外费用。"):
        result = validate_scenarios(None, [], fields=fields, memo=base + phrase + attached, market_sources=sources)
        assert result["errors"] == [] and not result["trading_or_learning_permission_granted"]

    for invalid in (
        base + caveat + "\n[matched_results]",
        base + caveat + "[matched_results] [news]",
        base + caveat + "[matched_results] [missing]",
        base + caveat + "[matched_results] [",
        base + "本账户" + caveat + attached,
        base + "未计入实际额外费用。" + attached,
        base + "也不含未知额外费用。 [news]",
        base + "未计入未知额外费用为[matched_results]。",
        "本账户的实际费用为[matched_results]。" + base + caveat + attached,
        base + caveat + attached + "实际账户费用为[matched_results]。",
    ):
        result = validate_scenarios(None, [], fields=fields, memo=invalid, market_sources=sources)
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in result["errors"]}

    amount = base + "未计未知额外费用120 CNY。" + attached
    result = validate_scenarios(None, [], fields=fields, memo=amount, market_sources=sources)
    assert "untyped_financial_narrative" in {error["code"] for error in result["errors"]}


def test_no_sale_market_value_change_is_qualitative_only():
    historical_returns = "Adding beat keeping exposure 5 times (median +0.734%)."
    historical_bid = "Median interim difference for retaining exposure was -0.473% of the decision-time midpoint."
    sources = market_citation_catalog({"market_data": f"{historical_returns}\n{historical_bid}", "event_brief": REPORT})
    items = [citation(citation_id="matched_outcomes", source_id="market", source_quote=historical_returns),
             citation(citation_id="interim_bids", source_id="market", source_quote=historical_bid),
             citation(citation_id="news")]
    prefix = "保留全部原仓也会继续承担银行买入价下跌，"
    caveat = "不能靠不卖消除市值变化。"
    references = "[matched_outcomes] [interim_bids]"
    fields = {"market_citations": items, "alternatives": [{"kind": "HOLD_EXISTING", "counterevidence": prefix + caveat + references}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == [] and not result["trading_or_learning_permission_granted"]

    for invalid in (
        prefix + caveat + "\n" + references,
        prefix + caveat + references + " [news]",
        prefix + caveat + references + " [missing]",
        prefix + "不能靠不卖消除本账户市值变化。" + references,
        prefix + "不能靠不卖消除市值变化为[matched_outcomes]。",
        "当前账户市值变化为[interim_bids]。" + prefix + caveat + references,
        prefix + caveat + references + "。当前账户市值变化为[interim_bids]。",
    ):
        fields["alternatives"][0]["counterevidence"] = invalid
        result = validate_scenarios(None, [], fields=fields, market_sources=sources)
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in result["errors"]}

    fields["alternatives"][0]["counterevidence"] = prefix + "不卖就能消除市值变化50 CNY。" + references
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert "untyped_financial_narrative" in {error["code"] for error in result["errors"]}


def test_historical_bank_reduction_can_cite_unknown_fees_before_ending_punctuation():
    terminal = (
        "Matching earlier paths (8): fifth midpoint rose 6 times and fell 2 times. "
        "Adding beat keeping exposure 6 times (median +1.113%), and reducing beat keeping exposure 2 times (median -2.294%)."
    )
    market = "Five-session change -0.3388%."
    sources = market_citation_catalog({"market_data": f"{market}\n{terminal}", "event_brief": REPORT})
    items = [citation(citation_id="matched", source_id="market", source_quote=terminal),
             citation(citation_id="range", source_id="market", source_quote=market), citation(citation_id="news")]
    comparison = "近五场区间尚未失守 [range]，匹配旧路径计入对应银行买入侧后，仅两次减仓优于维持，中位差为负2.294%，未计未知额外费用"
    fields = {"market_citations": items, "alternatives": [{"kind": "REDUCE_RISK", "counterevidence": ""}]}
    for tail, accepted in (
        (" [matched]。当前保留反弹参与。", True),
        (" [matched][news]。", False),
        (" [matched][missing]。", False),
        ("\n[matched]。", False),
        ("为[matched]。", False),
        (" [matched]。本账户实际费用为[matched]。", False),
    ):
        fields["alternatives"][0]["counterevidence"] = comparison + tail
        result = validate_scenarios(None, [], fields=fields, market_sources=sources)
        if accepted:
            assert result["errors"] == []
            assert result["market_citation_validation"]["status"] == "bound"
            assert not result["trading_or_learning_permission_granted"]
        else:
            assert "market_citation_account_reference_forbidden" in {error["code"] for error in result["errors"]}


def test_hypothetical_archived_entry_does_not_cite_a_fee_amount():
    hurdle = "If a tranche entered at that ask, its break-even future bank bid would be 926.45000 (+1.191% from the observed bid)."
    sources = market_citation_catalog({"market_data": hurdle, "event_brief": REPORT})
    items = [citation(citation_id="entry_hurdle", source_id="market", source_quote=hurdle), citation(citation_id="news")]
    caveat = (
        "若首个有效卖出价仍接近档案价且反弹延续，"
        "未来银行买入价须较档案买入价回升约1.191%才覆盖挂牌点差，另须覆盖适用费用"
    )
    annotated = f"{caveat}[entry_hurdle]。"
    fields = {"market_citations": items, "alternatives": [{"kind": "ADD", "support": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == []
    assert result["market_citation_validation"]["status"] == "bound"
    assert not result["market_citation_validation"]["native_position_quote_qualification_granted"]
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        f"{caveat}[entry_hurdle][news]。",
        f"{caveat}[entry_hurdle][missing]。",
        f"{caveat}\n[entry_hurdle]。",
        f"{caveat}为[entry_hurdle]。",
        caveat.replace("1.191%", "11.191%") + "[entry_hurdle]。",
        caveat.replace("1.191%", "1.191%1.191%") + "[entry_hurdle]。",
        f"当前账户的实际费用为[entry_hurdle]。{annotated}",
        f"本账户历史买入成本为[entry_hurdle]。{annotated}",
    ):
        fields["alternatives"][0]["support"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


def test_observed_bank_ask_premium_can_exclude_unspecified_fees_within_its_clause():
    premium = "On the entry-bid basis, the quoted ask premium is +1.394%."
    other = "Too few matched paths for a signal-specific comparison."
    sources = market_citation_catalog({"market_data": f"{premium}\n{other}", "event_brief": REPORT})
    items = [
        citation(citation_id="entry_premium", source_id="market", source_quote=premium),
        citation(citation_id="path_gap", source_id="market", source_quote=other),
        citation(citation_id="news"),
    ]
    caveat = (
        "若首笔可成交挂牌沿用历史参考的双边关系，以同一时点银行买入价为分母，"
        "买入溢价约为1.394%，未计额外费用"
    )
    comment = " 此前五场同侧买入价高点未达到假设入场门槛。"
    annotated = caveat + "。[entry_premium]" + comment
    fields = {"market_citations": items, "alternatives": [{"kind": "ADD", "counterevidence": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == [] and result["market_citation_validation"]["status"] == "bound"
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        caveat + "。[path_gap]" + comment,
        caveat + "。[entry_premium][news]" + comment,
        caveat + "。[entry_premium][missing]" + comment,
        caveat + "。\n[entry_premium]" + comment,
        caveat + "为[entry_premium]。" + comment,
        annotated.replace("1.394%", "1.395%"),
        annotated.replace("未计额外费用", "账户已支付额外费用"),
        annotated + "本账户实际成交费用为[entry_premium]。",
        "账户手续费为[entry_premium]。" + annotated,
    ):
        fields["alternatives"][0]["counterevidence"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


@pytest.mark.parametrize(("condition", "book_average"), [
    ("摊低均价是另一项检验，实际含费买入价须低于同产品账面均价。", "同产品账面均价"),
    ("摊低均价则另要求实际每克含费买入成本低于已核账面均价。", "已核账面均价"),
])
def test_public_bank_repair_can_accompany_a_qualitative_average_cost_condition(condition, book_average):
    repair = (
        "Preceding five recorded completed postings, matched by side (CNY/g): "
        "bank bid 466.00000 is above its own prior range 463.50000 to 464.95000; "
        "bank ask 473.05000 is above its own prior range 470.55000 to 472.00000; "
        "midpoint 469.52500 is above its own prior range 467.02500 to 468.47500."
    )
    sources = market_citation_catalog({"market_data": repair, "event_brief": REPORT})
    items = [citation(citation_id="two_sided_repair", source_id="market", source_quote=repair),
             citation(citation_id="news")]
    market_context = "顺势小批增加有市场依据：归档挂牌显示可卖出侧也越过同侧区间，双边均高于回落前。"
    annotated = market_context + condition + "[two_sided_repair]"
    fields = {"market_citations": items, "alternatives": [{"kind": "ADD", "support": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == [] and result["market_citation_validation"]["status"] == "bound"
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        annotated.replace("。[two_sided_repair]", "。\n[two_sided_repair]"),
        annotated + "[news]",
        annotated + "[unbound]",
        annotated.replace("[two_sided_repair]", "[news]"),
        annotated.replace(book_average + "。", book_average + "为"),
        annotated.replace(book_average, "本账户已验证的均价"),
        annotated.replace("须低于", "低于").replace("则另要求", "说明"),
        "本账户当前账面均价为[two_sided_repair]。" + annotated,
        annotated + "。本账户当前账面均价为[two_sided_repair]。",
    ):
        fields["alternatives"][0]["support"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


def test_conditional_reduction_can_consider_unspecified_fees_with_public_quotes():
    bank = ("Preceding five recorded completed postings, matched by side (CNY/g): "
            "bank bid 466.00000 is above its own prior range 463.50000 to 464.95000.")
    shanghai = ("The SHAU PM fixing increased +0.541% versus the previous SGE session "
                "and +0.175% over its five own sessions (Feb 19 PM 480.07 to Feb 26 PM 480.91).")
    sources = market_citation_catalog({"market_data": bank, "macro_data": shanghai, "event_brief": REPORT})
    items = [citation(citation_id="bank_repair", source_id="market", source_quote=bank),
             citation(citation_id="shanghai", source_id="macro", source_quote=shanghai),
             citation(citation_id="news")]
    conditional = "若首笔挂牌保住修复且第五场继续走高，先减掉的部分将错过反弹，还应计入适用费用"
    annotated = "目前可卖出侧已脱离近期区间并向上突破，上海金同向，未见当期下行加速。" + conditional
    annotated += "[bank_repair][shanghai]。"
    fields = {"market_citations": items, "alternatives": [{"kind": "REDUCE_RISK", "counterevidence": annotated}]}
    result = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert result["errors"] == [] and result["market_citation_validation"]["status"] == "bound"
    assert not result["trading_or_learning_permission_granted"]

    for invalid in (
        conditional + "[shanghai]。",
        conditional + "[bank_repair][news]。",
        conditional + "[bank_repair][missing]。",
        conditional + "\n[bank_repair][shanghai]。",
        conditional.replace("还应计入适用费用", "实际账户费用为") + "[bank_repair][shanghai]。",
        "本账户的实际卖出费用为[bank_repair]。" + annotated,
        annotated + "本账户的实际卖出费用为[shanghai]。",
    ):
        fields["alternatives"][0]["counterevidence"] = invalid
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


def test_quote_evidence_can_support_a_qualitative_decision_to_defer_entry_costs():
    quotes = {
        "short_weakness": "One-session change -0.28%.",
        "local_ranges": "Prior five-session high 572.925 and low 566.40.",
        "twenty_gain": "Twenty-session change +4.17%.",
    }
    sources = market_citation_catalog({"market_data": "\n".join(quotes.values()), "event_brief": REPORT})
    cites = [citation(citation_id=name, source_id="market", source_quote=text) for name, text in quotes.items()]
    cites.append(citation(citation_id="news"))
    judgment = "五场内先保留原敞口：最新回落未破近期区间，保留反弹参与；双边修复在最新场中断，不值得仅为较长窗口上涨而先承担新增交易成本。"
    annotated = judgment + "[short_weakness][local_ranges][twenty_gain]"
    fields = {"market_citations": cites, "alternatives": [{"kind": "HOLD_EXISTING", "support": annotated}]}
    reviewed = validate_scenarios(None, [], fields=fields, market_sources=sources)
    assert reviewed["errors"] == [] and reviewed["market_citation_validation"]["status"] == "bound"
    assert not reviewed["trading_or_learning_permission_granted"]

    for unsupported in (
        judgment[:-1] + "为[short_weakness]。",
        judgment + "\n[short_weakness]",
        judgment + "[short_weakness][news]",
        annotated + "本账户实际已付交易成本为[local_ranges]。",
    ):
        fields["alternatives"][0]["support"] = unsupported
        errors = validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]
        assert "market_citation_account_reference_forbidden" in {row["code"] for row in errors}


@pytest.mark.parametrize(("qualitative", "account_claim"), [
    ("当前证据尚不足以支持新增仓位在本期限内覆盖价差和费用", "本账户的实际费用为[other]。"),
    ("只有实际含费买入价仍低于该均价，才会摊低成本", "已结算的实际账户成本为[other]。"),
    ("若反弹失效而银行买入价仍低于门槛，即使中间价较入场时略高，新增批次也可能亏损", "新增批次的已实现亏损为[other]。"),
])
def test_market_references_for_complete_trade_conditions_do_not_supply_account_values(qualitative, account_claim):
    cites = [citation(), citation(citation_id="other")]
    annotated = qualitative + "。[oil_report][other]"
    assert validate(items=cites, memo=annotated + " 等待下一次报价。")["errors"] == []
    for invalid in (
        qualitative + "。\n[oil_report]",
        annotated + " [unbound]",
        annotated + " [",
        annotated + "。 " + account_claim,
    ):
        errors = validate(items=cites, memo=invalid)["errors"]
        assert "market_citation_account_reference_forbidden" in {error["code"] for error in errors}


@pytest.mark.parametrize("claim", [
    "当前账户均价：[oil_report]",
    "账户均价。\n[oil_report]",
    "[oil_report]等于账户均价。",
    "如果减仓导致摊低均价。\n[oil_report]",
    "我的均价为[oil_report]。按较低报价买入可摊低均价。[other]",
    "补仓可以摊低均价。[oil_report] 账户均价为[oil_report]",
    "相关事件尚未自动监测。[oil_report]\n\n等于我的账户均价。",
    "The report is public. [oil_report]\n\nEquals my account cost basis.",
    "相关事件尚未自动监测。[oil_report]\n\n账面损失。",
    "改善再建仓成本：[oil_report]",
    "当前仓位等于[oil_report]。这也保护不了现有仓位。[other]",
    "当前账户均价：\n\n[oil_report]",
    "两次成交的适用费用为[oil_report]",
    "已支付的交易成本：[oil_report]",
    "这笔真实成交已支付交易成本[oil_report]。",
    "这笔真实成交已经释放纸面资金[oil_report]。",
    "改善往返净成本。\n[oil_report]",
    "按该挂牌不能摊低成本。\n[oil_report]",
    "按该挂牌不能摊低成本：[oil_report]",
    "我的均价等于[oil_report]，但按该挂牌不能摊低成本。[other]",
    "按该挂牌不能摊低成本。[oil_report] 实际账户成本为[oil_report]",
    "实际收到的纸面资金等于[oil_report]",
    "单纯卖出通常不改变余仓加权买入均价。[oil_report] 实际买入均价等于[other]",
    "覆盖本场银行卖出价及适用费用[oil_report]。\n\n实际费用等于[oil_report]",
    "实际交易成本为[oil_report]，维持原敞口也不产生本轮交易成本。[other]",
    "这笔已成交的订单不产生交易成本。[oil_report]",
    "中点回落不代表能够净省成本。[oil_report] 实际买回成本等于[other]",
    "不代表预测、损失上限或已实现损益。[oil_report] 这笔已实现损益为[other]",
    "不代表预测、损失上限或已实现损益。\n[oil_report]",
    "我的实际持仓计入双边报价后多数未盈利，[oil_report]。",
    "我的账户历史小样本计入双边报价后多数未盈利，[oil_report]。",
    "本账户多数交易未覆盖双边成本，[oil_report]。",
    "本账户的可比小样本多数未覆盖双边成本，[oil_report]。",
    "历史小样本计入双边报价后多数未盈利，[oil_report]、[unbound]。",
    "已实现亏损为[oil_report]。可比小样本多数未覆盖双边成本，[other]。",
    "可比小样本多数未覆盖双边成本，[oil_report]。\n实际成交费用为[other]。",
    "只有实际含费买入价仍低于均价才会摊低成本。[oil_report] 已结算成本为[other]。",
    "只有实际含费买入价仍低于均价才会摊低成本。\n[oil_report]",
    "卖出须看银行买入价及适用费用。\n[oil_report]",
    "卖出须看银行买入价及适用费用。[oil_report] [unbound]",
    "卖出须看银行买入价及适用费用。[oil_report] [",
    "卖出须看银行买入价及适用费用为[oil_report]。",
    "实际卖出的适用费用为[oil_report]。",
    "卖出须看银行买入价及适用费用。[oil_report]。\n已执行卖出的盈亏为[other]。",
    f"{FUTURE_BUYBACK_FEE_CAUTION}为[oil_report]。",
    f"{FUTURE_BUYBACK_FEE_CAUTION}。\n[oil_report]",
    f"{FUTURE_BUYBACK_FEE_CAUTION}。[oil_report] [unbound]",
    f"{FUTURE_BUYBACK_FEE_CAUTION}。[oil_report] [",
    f"{FUTURE_BUYBACK_FEE_CAUTION}。[oil_report]。\n已实现买回盈亏为[other]。",
    "已经执行的买回低于当初卖出价，并足以覆盖实际费用。[oil_report]",
    f"{BANK_ENTRY_HURDLE}。\n[oil_report]",
    f"{BANK_ENTRY_HURDLE}[oil_report] [unbound]。",
    f"{BANK_ENTRY_HURDLE}[oil_report] [",
    f"{QUOTED_ENTRY_CONDITION}。[oil_report][unbound] 若延续行情强到五盘后走高则再复核。",
    f"{QUOTED_ENTRY_CONDITION}。[oil_report] [",
    f"{QUOTED_ENTRY_CONDITION}。[oil_report]。\n实际账户买入成本为[other]。",
    f"{BANK_REENTRY_CONDITION}。\n[oil_report]",
    f"{BANK_REENTRY_CONDITION}[oil_report] [",
    f"{BANK_REENTRY_CONDITION}[oil_report]。已执行交易的费用为[other]。",
])
def test_public_reports_still_cannot_supply_an_account_average_cost(claim):
    result = validate(items=[citation(), citation(citation_id="other")], memo=claim)
    assert any(e["code"] == "market_citation_account_reference_forbidden" for e in result["errors"])


def test_archived_public_gold_bank_sides_are_not_private_customer_data():
    public = (
        "Bank bids 443.90000 CNY/g to buy gold from its customer and "
        "offers 450.65000 CNY/g to sell gold to its customer."
    )
    market = "Current mid reference 447.27500 CNY/g.\n" + public + "\nFull quoted spread 6.75000 CNY/g."
    fields = {"market_citations": [citation(source_id="market", source_quote=market)]}
    result = validate_scenarios(None, [], fields=fields, market_sources=market_citation_catalog({"market_data": market}))
    assert not result["errors"]
    assert result["market_citation_validation"]["status"] == "bound"
    assert not result["market_citation_validation"]["native_position_quote_qualification_granted"]
    assert not result["market_citation_validation"]["trading_or_learning_permission_granted"]

    for source, excerpt in (
        ("客户的账户余额：\n" + public, public),
        (public + " Customer's balance is CNY 4000.", public),
        (public + "\nCustomer's balance is CNY 4000.", "Customer's balance is CNY 4000."),
        (public.replace("443.90000", "999.00000"), public.replace("443.90000", "999.00000")),
        (public, public.replace("443.90000", "443.91000")),
    ):
        receipt = validate_market_citations(
            [citation(source_id="market", source_quote=excerpt)],
            market_sources=market_citation_catalog({"market_data": source}),
        )
        assert receipt["status"] == "invalid"
        assert not receipt["citations"]


@pytest.mark.parametrize("pattern", [
    "本次银行卖出价也随买入价上涨，未出现买入侧改善而入场侧不涨的组合",
    "最新两场也未见银行买入价修复，或买入价回升而卖出价持平、下降的组合",
])
def test_market_quotation_pair_pattern_is_not_a_personal_portfolio(pattern):
    rows = (
        "2025-10-22  mid 921.35000  bank_bid 915.80000  bank_ask 926.90000",
        "2025-10-27  mid 918.62500  bank_bid 913.10000  bank_ask 924.15000\n"
        "2025-10-28  mid 895.42500  bank_bid 890.00000  bank_ask 900.85000",
    )
    market_sources = market_citation_catalog({"market_data": "\n".join(rows), "macro_data": rows[1]})
    citations = [citation(citation_id=ident, source_id="market", source_quote=text)
                 for ident, text in zip(("oct_rebound", "oct_reversal"), rows)]
    attached = pattern + "。[oct_rebound] [oct_reversal]"

    def validate_counterevidence(text, items=citations):
        fields = {"market_assessment": {"counterevidence": text}, "market_citations": items}
        return validate_scenarios(None, [], fields=fields, market_sources=market_sources)["errors"]

    assert validate_counterevidence(
        "此前相近水平的修复曾较快回落；" + attached + " 本场波动率仍高。"
    ) == []
    for unsafe in (
        "我们的投资组合。[oct_rebound] [oct_reversal]",
        "没有出现上述组合。[oct_rebound] [oct_reversal]",
        pattern + "。\n[oct_rebound] [oct_reversal]",
        attached + " [missing] 本场波动率仍高。",
        attached + "。我的实际投资组合市值为[oct_rebound]。",
        "本账户余额为[oct_rebound]。" + attached,
    ):
        assert "market_citation_account_reference_forbidden" in {
            error["code"] for error in validate_counterevidence(unsafe)
        }
    non_market = [citations[0], {**citations[1], "source_id": "macro"}]
    assert "market_citation_account_reference_forbidden" in {
        error["code"] for error in validate_counterevidence(attached, non_market)
    }


def test_retaining_exposure_has_no_immediate_redemption_fee():
    quote = "The prior session rallied with higher volume."
    catalog = market_citation_catalog({"market_data": quote, "macro_data": quote})
    def errors(text, source="market"):
        fields = {"market_citations": [citation(citation_id="rebound", source_id=source, source_quote=quote)],
                  "alternatives": [{"kind": "HOLD_EXISTING", "support": text}]}
        return {error["code"] for error in validate_scenarios(None, [], fields=fields, market_sources=catalog)["errors"]}

    keep = "保留全部反弹敞口，能参与单场放量反弹可能带来的延续，也不发生当下赎回费用"
    assert not errors(keep + "[rebound]。")
    forbidden = "market_citation_account_reference_forbidden"
    assert forbidden in errors(keep + "[rebound]。", "macro")
    assert forbidden in errors("本账户已经赎回，也不发生当下赎回费用[rebound]。")
    assert forbidden in errors(keep + "为[rebound]。")
    assert forbidden in errors(keep + "[rebound]。实际交易成本为[rebound]。")
    assert forbidden in errors("保留全部敞口，产品没有赎回费用[rebound]。")


def test_future_reduction_tradeoff_can_reference_market_without_assigning_a_redemption_fee():
    weekly = "- **1-Week**: Ret: 2.28%, MaxDD: -2.05%"
    volume = "RVOL(20): 1.12x (当日量 / 前 20 日均量)"
    sources = market_citation_catalog({"market_data": weekly + "\n" + volume, "macro_data": weekly + "\n" + volume})
    citations = [citation(citation_id="weekly_rebound", source_id="market", source_quote=weekly),
                 citation(citation_id="relative_volume", source_id="market", source_quote=volume)]
    conditional = "若反转延续，减掉的仓位会错过对应涨幅，赎回也有费用"
    attached = conditional + "。[weekly_rebound][relative_volume]"

    def errors(text, items=citations):
        fields = {"market_citations": items, "alternatives": [{"kind": "REDUCE_RISK", "counterevidence": text}]}
        return {issue["code"] for issue in validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]}

    assert not errors("周度反弹已发生，已完结观测未见异常放量或波幅扩大。" + attached)
    assert not errors("如果反弹继续，减持部分可能错过后续上涨，卖出仍可能产生手续费。[weekly_rebound]")
    assert not errors("若反弹持续，减持的部分将错过部分反弹，也需计入适用交易费用。[weekly_rebound]")
    assert not errors("若修复延续，减掉的部分将少参与上涨，赎回也可能产生交易成本 [weekly_rebound] [relative_volume]。")
    assert not errors("如果反弹持续，卖出的仓位会错过部分上涨，卖出仍可能产生交易成本。[weekly_rebound]")
    assert not errors(attached, [citations[0], {**citations[1], "source_id": "macro"}])
    forbidden = "market_citation_account_reference_forbidden"
    assert forbidden in errors(attached, [{**item, "source_id": "macro"} for item in citations])
    for text in (
        "实际赎回费用。[weekly_rebound]",
        "已支付的赎回费用为[weekly_rebound]。",
        "赎回也有费用。[weekly_rebound]",
        "若修复延续，减掉的部分将少参与上涨，赎回已经支付的交易成本 [weekly_rebound]。",
        "若修复延续，减掉的部分将少参与上涨，本账户实际交易成本 [weekly_rebound]。",
        conditional + "。\n[weekly_rebound][relative_volume]",
        attached + "[unknown_ref]",
        attached + "。实际到账金额为[weekly_rebound]，账户余额等于[relative_volume]。",
        "本账户已承担费用为[weekly_rebound]。" + attached,
    ):
        assert forbidden in errors(text)
    assert "untyped_financial_narrative" in errors(attached + "。本次已经支付 150 CNY 费用。")


def test_averaging_down_condition_cannot_assign_book_cost_from_market():
    mark = "2024-12-31  mid 614.55000  bank_bid 610.35000  bank_ask 618.75000"
    sources = market_citation_catalog({"market_data": mark, "macro_data": mark})
    posting = citation(citation_id="last_posting", source_id="market", source_quote=mark)
    condition = "若目标是摊低均价，实际含费买价仍须低于原均价"
    safe = condition + "。[last_posting]"

    def errors(text, cite=posting):
        fields = {"alternatives": [{"kind": "ADD", "support": text}], "market_citations": [cite]}
        return {row["code"] for row in validate_scenarios(None, [], fields=fields, market_sources=sources)["errors"]}

    assert not errors("归档银行卖出价低于已核原均价仅是费前比较；" + safe)
    assert not errors("如果要摊低均价，实际每克含费买入价必须低于原均价。[last_posting]")
    assert not errors(
        "旧挂牌卖出价低于纸面含费均价，仅说明存在摊低可能，"
        "实际含费入场价仍须低于该均价。[last_posting] 后续价格仍待核。"
    )
    assert not errors("摊低仍有可能，实际每克含费入场价必须低于账面均价。[last_posting]")
    forbidden = "market_citation_account_reference_forbidden"
    for text in (
        "用户原均价为[last_posting]。",
        "本账户均价为[last_posting]。" + safe,
        safe + "。账户实际已付均价为[last_posting]。",
        condition + "。\n[last_posting]",
        condition + "为[last_posting]。",
        safe + " [missing_source]",
    ):
        assert forbidden in errors(text)
    assert forbidden in errors(safe, {**posting, "source_id": "macro"})
    assert "untyped_financial_narrative" in errors(safe + "。原均价620.70 CNY/g。")


@pytest.mark.parametrize("account_line", [
    "账户账本确认有纸面敞口，但当前市值和未实现盈亏未知。",
    "账户记录显示存在持仓，但市值与浮动盈亏无法核实。",
])
def test_market_paragraph_does_not_supply_a_value_to_a_separate_unknown_account_disclosure(account_line):
    preceding = "公开报告仅用于说明已公布的市场变化。[oil_report]"
    assert not validate(memo=preceding + "\n\n" + account_line + "成交信息也需另核。")["errors"]
    forbidden = "market_citation_account_reference_forbidden"
    for invalid in (
        preceding + "\n\n账户账本确认有纸面敞口，但当前市值按引文确定。",
        preceding + "\n\n账户账本确认有纸面敞口，但当前市值和未实现盈亏未知[oil_report]。",
        preceding + "\n\n账户账本确认有纸面敞口，但当前市值和未实现盈亏未知。\n账户市值为[oil_report]。",
        "账户市值为\n\n[oil_report]。" + account_line,
        preceding + "\n" + account_line,
    ):
        assert forbidden in {error["code"] for error in validate(memo=invalid)["errors"]}


def test_market_paragraph_does_not_supply_the_following_reported_paper_cash():
    market = "等待可能错过双边突破。[Delay][Breakout]"
    account = "资金来自用户提供的纸面现金，不代表真实可用资金或亏损预算；额外费用未知。"
    citations = [citation(citation_id=key) for key in ("Delay", "Breakout")]
    assert not validate(items=citations, memo=market + "\n\n" + account)["errors"]
    forbidden = "market_citation_account_reference_forbidden"
    for memo in (
        market + "\n" + account,
        market + "\n\n资金来自[Breakout]，不代表真实可用资金或亏损预算；",
        market + "\n\n资金来自已确认的真实账户现金，不代表真实可用资金或亏损预算；",
        market + "\n\n" + account + "真实可用资金为[Breakout]。",
        market + "\n\n资金来自用户提供的纸面现金，不代表真实可用资金或亏损预算[Breakout]。",
    ):
        assert forbidden in {error["code"] for error in validate(items=citations, memo=memo)["errors"]}


def test_archived_spread_caveat_leaves_the_next_cost_unknown():
    note = "实际入场须重核首笔卖出价及费用，不能把归档点差当成下一笔成本。[history]"
    report = "The prior bank bid and ask are on the same historical posting."

    def codes(memo, source="market"):
        catalog = market_citation_catalog({"market_data": report, "macro_data": report})
        items = [citation(citation_id="history", source_id=source, source_quote=report)]
        return {error["code"] for error in validate_scenarios(
            None, [], fields={"market_citations": items}, memo=memo, market_sources=catalog)["errors"]}

    assert not codes(note)
    forbidden = "market_citation_account_reference_forbidden"
    assert forbidden in codes(note, "macro")
    assert forbidden in codes(note.replace("不能把", "可以把"))
    assert forbidden in codes(note + "。本账户实际成本为[history]。")


def test_last_completed_ask_premium_needs_an_unambiguous_exact_public_formula():
    statement = ("末场是已完成挂牌，不是可成交报价。该场以当场银行买入价为分母，"
                 "用卖出价减买入价再除以买入价，挂牌溢价为1.318%，未计额外费用。[hurdle]")
    report = ("For the 2025-02-20 posting, the ask premium uses its own sides: "
              "(691.85000 - 682.85000) / 682.85000 = +1.318%.")

    def codes(memo=statement, quote=report, raw_report=None, scope="market"):
        full = raw_report if raw_report is not None else quote
        catalog = market_citation_catalog({"market_data": full, "macro_data": full})
        items = [citation(citation_id="hurdle", source_id=scope, source_quote=quote)]
        return {error["code"] for error in validate_scenarios(
            None, [], fields={"market_citations": items}, memo=memo, market_sources=catalog)["errors"]}

    assert not codes()
    forbidden = "market_citation_account_reference_forbidden"
    assert forbidden in codes(statement.replace("1.318%", "1.319%"))
    assert forbidden in codes(quote=report.replace("691.85000", "690.85000"))
    assert forbidden in codes(raw_report=report + "\n" + report.replace("02-20", "02-19"))
    assert forbidden in codes(scope="macro")
    assert forbidden in codes(statement.replace("未计额外费用", "实际账户费用"))
    assert forbidden in codes(statement + "。本账户费用为[hurdle]。")


@pytest.mark.parametrize("caveat,invalid", [
    ("先比较实际报价条件，也仍需比较买入侧修复与入场成本", "当前实际入场成本"),
    ("回测的两项差额分别为1.443%和0.173%；两者均以各路径判断时的中间价为分母，未计未知费用",
     "以各路径判断时的中间价为分母，计入我已付费用"),
    ("先卖可能失去反弹，或被迫以更高成本恢复仓位", "已按更高成本恢复仓位"),
])
def test_public_path_comparison_does_not_assert_an_account_cost(caveat, invalid):
    source = "The same-bank path compares the two published price sides."

    def codes(statement, scope="market"):
        market = market_citation_catalog({"market_data": source, "macro_data": source})
        refs = [citation(citation_id="path", source_id=scope, source_quote=source)]
        return {error["code"] for error in validate_scenarios(
            None, [], fields={"market_citations": refs, "alternatives": [
                {"kind": "ADD", "counterevidence": statement}
            ]}, market_sources=market)["errors"]}

    expect = caveat + "。[path]"
    forbidden = "market_citation_account_reference_forbidden"
    assert not codes(expect)
    assert forbidden in codes(expect, "macro")
    assert forbidden in codes(invalid + "。[path]")
    assert forbidden in codes(expect + "。本账户费用为[path]。")


@pytest.mark.parametrize("condition", [
    "须有证据表明后续可用银行卖出价能低于首场实际卖出所得，并覆盖适用费用。",
    "需有证据显示未来的银行卖出价可以低于首次卖出的净所得，并足以覆盖额外交易费用。",
    "收益要求回补时银行卖出价低于首次卖出时的银行买入价，并足以覆盖额外费用。",
])
def test_round_trip_condition_does_not_use_market_citation_as_actual_account_proceeds_or_fees(condition):
    posting = "Bank ask and bank bid both remain below their preceding five-session ranges."
    sources = market_citation_catalog({"market_data": posting, "macro_data": posting})

    def errors(text, source="market"):
        return {error["code"] for error in validate_scenarios(
            None, [], fields={
                "alternatives": [{"kind": "TACTICAL_REENTRY", "support": text}],
                "market_citations": [citation(citation_id="sides", source_id=source, source_quote=posting)],
            }, market_sources=sources)["errors"]}

    safe = condition + "[sides]"
    assert not errors("可以考虑未来先减后加，但" + safe)
    forbidden = "market_citation_account_reference_forbidden"
    for invalid in (
        condition + "\n[sides]",
        condition + "[sides][unknown]",
        "这笔交易的卖出所得和适用费用为[sides]。",
        safe + "。账户实际已支付费用为[sides]。",
        safe.replace("费用。", "费用为。"),
    ):
        assert forbidden in errors(invalid)
    assert forbidden in errors(safe, source="macro")
    assert "untyped_financial_narrative" in errors(safe + "。客户实际已支付费用 100 CNY。")


@pytest.mark.parametrize("statement", [
    "低于账面均价则只关系到能否摊低成本。",
    "若是假反弹，新增仓位既承受后续买入价下跌，又承担入场价差和适用费用。",
    "若反弹失败、第五场买入价低于入场卖出价，新增部分承担价差之外的进一步下行及适用费用。",
])
def test_qualified_bank_market_citation_can_follow_a_hypothetical_entry_comparison(statement):
    quote = "Latest public bank bid and ask both fell, and the quoted spread widened."
    catalog = market_citation_catalog({"market_data": quote, "macro_data": quote})

    def errors(text, source="market"):
        fields = {"market_citations": [citation(citation_id="posted", source_id=source, source_quote=quote)],
                  "alternatives": [{"kind": "ADD", "support": text}]}
        return {item["code"] for item in validate_scenarios(None, [], fields=fields,
                                                           market_sources=catalog)["errors"]}

    safe = statement + "[posted]"
    assert not errors(safe)
    forbidden = "market_citation_account_reference_forbidden"
    assert forbidden in errors(safe, source="macro")
    assert forbidden in errors(statement + "\n[posted]")
    assert forbidden in errors(safe + "。已记账的买入成本为[posted]。")
    assert forbidden in errors(safe + "。实际已付费用为[posted]。")


def test_market_rebound_citation_does_not_assert_that_unpriced_round_trip_costs_were_covered():
    quote = "RSI(14, Wilder): 30.58"
    sources = market_citation_catalog({"market_data": quote, "macro_data": quote})
    bound = citation(citation_id="near_oversold", source_id="market", source_quote=quote)
    caveat = "不能证明潜在价差足以覆盖往返成本"
    annotated = caveat + "。[near_oversold]"

    def errors(text, items=(bound,)):
        fields = {"market_citations": list(items),
                  "alternatives": [{"kind": "TRIM_REBUY", "counterevidence": text}]}
        return {error["code"] for error in validate_scenarios(
            None, [], fields=fields, market_sources=sources)["errors"]}

    assert not errors("接近超卖，可能先反弹而不给出有利买回机会；"
                      "没有合格的同银行路径、首次触价或成交证据，" + annotated)
    assert not errors("无法证明价差可以覆盖往返成本 [near_oversold]。")

    forbidden = "market_citation_account_reference_forbidden"
    for text in (
        "已经实际支付的往返成本为[near_oversold]。",
        "潜在价差已经覆盖往返成本。[near_oversold]",
        caveat + "为[near_oversold]。",
        caveat + "。\n[near_oversold]",
        annotated + " [unknown]",
        annotated + "。我的账户实际交易费用为[near_oversold]。",
        "我的账户实际交易费用为[near_oversold]。" + annotated,
    ):
        assert forbidden in errors(text)
    assert forbidden in errors(annotated, ({**bound, "source_id": "macro"},))
    assert "untyped_financial_narrative" in errors(
        "不能证明潜在价差足以覆盖 120 CNY 往返成本。[near_oversold]")


def test_market_citation_can_follow_an_unproven_customer_quote_friction_comparison():
    quote = "RSI(14, Wilder): 30.58"
    sources = market_citation_catalog({"market_data": quote, "macro_data": quote})
    bound = citation(citation_id="near_oversold", source_id="market", source_quote=quote)
    caveat = "没有证据表明同一窗口内的客户报价变动能覆盖双边价差及费用"
    annotated = caveat + "。[near_oversold]"

    def codes(text, items=(bound,)):
        fields = {"market_citations": list(items),
                  "alternatives": [{"kind": "TRIM_REBUY", "counterevidence": text}]}
        return {error["code"] for error in validate_scenarios(
            None, [], fields=fields, market_sources=sources)["errors"]}

    assert not codes(annotated)
    assert not codes("尚无充分证据显示本观察窗口内的客户双边报价变化能够覆盖买卖点差和交易费用[near_oversold]。")
    assert not codes("证据不足以确认潜在价差能覆盖往返交易成本。[near_oversold]")

    forbidden = "market_citation_account_reference_forbidden"
    for text in (
        "客户报价已覆盖双边价差及费用。[near_oversold]",
        "没有证据表明实际已支付的交易费用。[near_oversold]",
        "证据暂缺，费用为[near_oversold]。",
        "本账户实际支付费用为[near_oversold]。" + annotated,
        annotated + "。本账户费用等于[near_oversold]。",
        annotated + "[unbound]",
        caveat + "。\n[near_oversold]",
    ):
        assert forbidden in codes(text)
    assert forbidden in codes(annotated, ({**bound, "source_id": "macro"},))
    assert "untyped_financial_narrative" in codes(caveat + "为 117 CNY。[near_oversold]")


def test_older_public_charts_cannot_prove_unpriced_round_trip_costs_are_recoverable():
    rsi = "RSI(14, Wilder): 30.62"
    chart = "2026-11-21 CZB-JCJ public chart close 756.03 CNY/g.\n2026-11-23 CZB-JCJ public chart close 788.78 CNY/g."
    market_sources = market_citation_catalog({"market_data": rsi + "\n" + chart, "macro_data": chart})
    bound = [citation(citation_id="rsi_rebound_risk", source_id="market", source_quote=rsi),
             citation(citation_id="older_product_bounce", source_id="market", source_quote=chart)]
    caveat = "卖出再买回还须跨越银行双边挂牌及实际费用，较早产品图表不能证明能覆盖这些成本"
    attached = caveat + "。[rsi_rebound_risk] [older_product_bounce]"

    def codes(text, items=bound):
        fields = {"market_citations": items,
                  "alternatives": [{"kind": "TACTICAL_REENTRY", "counterevidence": text}]}
        return {error["code"] for error in validate_scenarios(
            None, [], fields=fields, market_sources=market_sources)["errors"]}

    assert not codes("技术反弹可能先于低价买回机会出现；" + attached)
    assert not codes("先卖出再买回仍需覆盖银行买卖点差和适用交易费用，历史行情无法确认足以覆盖上述成本。[rsi_rebound_risk]")

    forbidden = "market_citation_account_reference_forbidden"
    for text in (
        "较早产品图表不能证明能覆盖这些成本。[rsi_rebound_risk]",
        "我已经付了实际费用，较早产品图表不能证明能覆盖这些成本。[rsi_rebound_risk]",
        caveat.replace("还须跨越", "已经支付") + "。[rsi_rebound_risk]",
        caveat + "为[rsi_rebound_risk]。",
        caveat + "。\n[rsi_rebound_risk]",
        attached + " [unbound]",
        "本账户实际费用为[rsi_rebound_risk]。" + attached,
        attached + "。实际已支付的费用等于[older_product_bounce]。",
    ):
        assert forbidden in codes(text)
    assert forbidden in codes(attached, [bound[0], {**bound[1], "source_id": "macro"}])
    assert "untyped_financial_narrative" in codes(caveat + "为 117 CNY。[rsi_rebound_risk]")


def test_preserving_exposure_without_immediate_redemption_keeps_market_citation_scope():
    text = "RSI(14, Wilder): 30.58"
    sources = market_citation_catalog({"market_data": text, "macro_data": text})
    bound = citation(citation_id="near_oversold", source_id="market", source_quote=text)
    hold = "保留急跌后的反弹敞口，且不产生即时赎回费用"
    attached = hold + "[near_oversold]。"

    def codes(memo, items=(bound,)):
        fields = {"market_citations": list(items), "alternatives": [
            {"kind": "HOLD_EXISTING", "support": memo}]}
        return {error["code"] for error in validate_scenarios(
            None, [], fields=fields, market_sources=sources)["errors"]}

    assert not codes(attached)
    assert not codes("维持当前仓位不变，并不会承担本轮赎回手续费。[near_oversold]")
    assert not codes("继续持有现有敞口，也不会发生即时赎回费用[near_oversold]。")
    assert not codes("保留全部反弹敞口，能参与放量反弹可能带来的延续，也不发生当下赎回费用[near_oversold]。")

    forbidden = "market_citation_account_reference_forbidden"
    for memo in (
        "不产生即时赎回费用[near_oversold]。",
        "保留急跌后的反弹敞口，已经支付即时赎回费用[near_oversold]。",
        "保留急跌后的反弹敞口，未来不存在任何赎回费用[near_oversold]。",
        "保留急跌后的反弹敞口，且不产生任何赎回费用[near_oversold]。",
        hold + "。\n[near_oversold]",
        hold + "[near_oversold] [missing]",
        "本账户实际赎回费用为[near_oversold]。" + attached,
        attached + "。实际已支付的费用为[near_oversold]。",
    ):
        assert forbidden in codes(memo)
    assert forbidden in codes(attached, ({**bound, "source_id": "macro"},))
    assert "untyped_financial_narrative" in codes(hold + "为 117 CNY。[near_oversold]")


def test_unpriced_entry_friction_for_a_hypothetical_failed_rebound_is_market_only():
    moves = "Five-session change -0.68%."
    sides = "Both bank sides moved up from the most recent posting."
    spread = "On the entry-bid basis, the quoted ask premium is +1.355%."
    sources = market_citation_catalog({"market_data": "\n".join((moves, sides, spread)), "macro_data": spread})
    bound = [citation(citation_id=id, source_id="market", source_quote=quote)
             for id, quote in zip(("five_session_decline", "two_sided", "spread_basis"),
                                  (moves, sides, spread), strict=True)]
    caveat = "若反弹失败，增量除承担买入侧下跌，还要承担入场点差及适用费用"
    attached = caveat + "。[five_session_decline][two_sided][spread_basis]"

    def errors(note, refs=bound):
        fields = {"market_citations": refs, "alternatives": [{"kind": "ADD", "counterevidence": note}]}
        return {issue["code"] for issue in validate_scenarios(
            None, [], fields=fields, market_sources=sources)["errors"]}

    assert not errors(attached)
    assert not errors("如果反弹失效，新增仓位既承受银行买入价回落，同时需覆盖入场价差和额外交易费用。[spread_basis]")

    disallowed = "market_citation_account_reference_forbidden"
    for note in (
        caveat.replace("还要承担", "已经支付") + "。[spread_basis]",
        caveat.replace("入场点差及适用费用", "入场点差及我们已支付的费用") + "。[spread_basis]",
        caveat + "为[spread_basis]。",
        caveat + "。\n[spread_basis]",
        attached + " [missing]",
        attached + "。本账户实际支付费用为[spread_basis]。",
        "本次已经支付的交易费用等于[spread_basis]。" + attached,
    ):
        assert disallowed in errors(note)
    assert disallowed in errors(attached, [*bound[:-1], {**bound[-1], "source_id": "macro"}])
    assert "untyped_financial_narrative" in errors(caveat + "为 120 CNY。[spread_basis]")


@pytest.mark.parametrize("observation", [
    "买入价走高而卖出价回落的组合",
    "卖出侧持平但买入侧修复的组合",
    "同量回补的条件才值得讨论：买回相同数量才可能节约现金",
    "须重新比较后续可卖价与含费入场成本",
    "若按挂牌价比较毛收益，净差额应分别扣除两侧适用的每克赎回费用",
    "没有充分证据显示未来的银行卖出价能低于卖出时的银行买入价并覆盖适用费用",
    "仍须由银行买入价覆盖当时银行卖出价及附加费用",
    "此时可以避免立即卖出可能会产生的手续费",
])
def test_public_market_operands_do_not_assign_an_account_amount(observation):
    quote = "Public bank bid and ask series, before unverified fees."
    source = market_citation_catalog({"market_data": quote, "macro_data": quote})

    def codes(text, scope="market"):
        fields = {"market_citations": [citation(citation_id="pair", source_id=scope, source_quote=quote)]}
        return {e["code"] for e in validate_scenarios(None, [], memo=text, fields=fields, market_sources=source)["errors"]}

    annotated = observation + "。[pair]"
    assert not codes(annotated)
    forbidden = "market_citation_account_reference_forbidden"
    for unsupported in (
        observation + "为[pair]", observation + "。\n[pair]", annotated + "[absent]",
        annotated + "。本账户已支付费用为[pair]。", "现金余额为[pair]。" + annotated,
        "我的投资组合匹配这条报告，我的组合为[pair]。", "已收取赎回费用[pair]。",
    ):
        assert forbidden in codes(unsupported)
    assert forbidden in codes(annotated, "macro")


def test_bid_ask_hurdle_disclosure_requires_the_right_formula_and_posting():
    report = ("For the 2031-04-18T17:36:00+08:00 posting, the ask premium uses its own sides: "
              "(505.00000 - 500.00000) / 500.00000 = +1.000%.")
    statement = ("按2031-04-18的17:36挂牌估算，未来银行买入价须较该笔银行买入价回升至少1.00%"
                 "才覆盖挂牌点差，另有未知费用。[sides]")

    def codes(text, evidence=report):
        sources = market_citation_catalog({"market_data": evidence})
        fields = {"market_citations": [citation(citation_id="sides", source_id="market", source_quote=evidence)]}
        return {e["code"] for e in validate_scenarios(None, [], memo=text, fields=fields, market_sources=sources)["errors"]}

    assert not codes(statement)
    assert not codes(statement.replace("1.00%", "+1.000%"))
    forbidden = "market_citation_account_reference_forbidden"
    for text, evidence in (
        (statement.replace("2031-04-18", "2031-05-18"), report),
        (statement.replace("17:36", "16:36"), report),
        (statement.replace("1.00%", "1.01%"), report),
        *((statement.replace("1.00%", sign + "1.00%"), report)
          for sign in ("-", "−", "－", "负", "±")),
        (statement.replace("未知费用", "未知费用为"), report),
        (statement, report.replace("17:36", "17:86")),
        (statement, report.replace("505.00000", "702.00000")),
        (statement, report.replace(" / 500.00000", " / 505.00000")),
    ):
        assert forbidden in codes(text, evidence)


def test_unknown_account_metrics_on_a_new_paragraph_are_not_a_citation_operand():
    sentence = "价格走势属于本产品。[oil_report]"
    disclosure = "账户市值与浮动盈亏均待核实。"
    assert not validate(memo=sentence + "\n\n" + disclosure)["errors"]
    for other in ("账户市值与浮动盈亏已确认。", "账户市值与浮动盈亏均待核实[oil_report]。",
                  "账户市值为[oil_report]。"):
        assert "market_citation_account_reference_forbidden" in {
            error["code"] for error in validate(memo=sentence + "\n\n" + other)["errors"]}


@pytest.mark.parametrize("claim", [
    "银行买入价须覆盖当时银行卖出价及3%的额外费用。[q]",
    "实际额外费用为3%[q]。",
    "赎回费率为百分之三。[q]",
    "本次须承担25个基点的交易费用。[q]",
    "Execution fees of 25 basis points [q].",
    "Our commission is 0.5% [q].",
    "即使未给来源，账户成交费率为万分之五。",
    "另加本账户已付的手续费 3 CNY。",
])
def test_public_quote_cannot_price_a_separate_fee_or_fee_rate(claim):
    quote = "Public bank quote showing the bid and ask only."
    sources = market_citation_catalog({"market_data": quote})
    result = validate_scenarios(None, [], memo=claim, fields={"market_citations": [
        citation(citation_id="q", source_id="market", source_quote=quote)]}, market_sources=sources)
    assert not result["trading_or_learning_permission_granted"]
    assert "untyped_financial_narrative" in {error["code"] for error in result["errors"]}


@pytest.mark.parametrize("statement", [
    "若计划维持现有敞口，终点银行买入价仍须覆盖首次入场卖出价及另计交易费用。",
    "如果按下一笔银行卖出价入场，期末银行买入价必须覆盖入场卖出价及另计费用。",
    "保持原有仓位不变，不会产生新增挂牌成本。",
    "继续持有现有敞口可参与价格回升，而不支付新增挂牌成本。",
])
def test_market_citation_can_annotate_an_unpriced_cost_of_changing_exposure(statement):
    quote = "The public bid and ask moved together."
    sources = market_citation_catalog({"market_data": quote, "macro_data": quote})

    def codes(text, origin="market"):
        fields = {"market_citations": [
            citation(citation_id="pair", source_id=origin, source_quote=quote)]}
        result = validate_scenarios(None, [], memo=text, fields=fields, market_sources=sources)
        return {error["code"] for error in result["errors"]}

    forbidden = "market_citation_account_reference_forbidden"
    assert not codes(statement + "[pair]")
    assert forbidden in codes(statement + "[pair]", "macro")
    assert forbidden in codes(statement + "[pair]。本账户实际成本为[pair]。")
    assert forbidden in codes("本账户实际卖出所付费用为[pair]。")
    assert forbidden in codes("维持原有仓位，不产生任何费用。[pair]")
    assert "untyped_financial_narrative" in codes("期末银行买入价须覆盖入场卖出价及另计3%的费用。[pair]")

@pytest.mark.parametrize("pair", [
    "未见银行买入牌价抬升而银行卖出牌价持平或下行的组合",
    "卖出侧下调、买入侧维持不变的组合",
    "买入报价上移同时卖出价下滑的组合",
    "卖出价仍保持不变且买入价走强的组合",
])
def test_public_price_predicates_require_two_distinct_quote_sides(pair):
    quote = "Bid and ask movements on one public bank tape."
    def codes(statement, source="market"):
        return {e["code"] for e in validate_scenarios(
            None, [], memo=statement, fields={"market_citations": [
                citation(citation_id="tape", source_id=source, source_quote=quote)]},
            market_sources=market_citation_catalog({"market_data": quote, "event_brief": quote}))["errors"]}
    assert not codes(pair + "。[tape]")
    forbidden = "market_citation_account_reference_forbidden"
    for bad in (pair.replace("买入", "卖出"), "账户可用资金就是" + pair, "我的" + pair,
                "实际手续费取" + pair, "现金 45 CNY 由" + pair,
                pair.replace("买入", "我的可用资金"), pair + "为", pair + "。\n"):
        assert forbidden in codes(bad + "[tape]"), bad
    assert forbidden in codes(pair + "。[tape]", "events")


def test_unpriced_fee_comparison_binds_a_whole_public_spread():
    formula = ("For the 2032-08-04T16:57:00+08:00 posting, the ask premium uses its own sides: "
               "(303.00000 - 300.00000) / 300.00000 = +1.000%.")
    template = "同笔买入价需要回升{}才覆盖挂牌溢价，{}。[pair]"
    def codes(percent, fee, evidence=formula):
        return {e["code"] for e in validate_scenarios(None, [], fields={"market_citations": [
            citation(citation_id="pair", source_id="market", source_quote=evidence)]},
            memo=template.format(percent, fee), market_sources=market_citation_catalog({"market_data": evidence}))["errors"]}

    forbidden = "market_citation_account_reference_forbidden"
    for fee in ("另计未知费用", "另行计算尚未核实的费用", "另有尚未核定的费用"):
        assert not codes("+1.000\t％", fee), fee
    for number in ("21.000%", "-1.000%", "A1.000%", "1e1.000%", "9..1.000%",
                   "1.0.1.000%", "11,1.000%", "broken%及1.000%", "1.000%1.000%",
                   "1.000% 1.000%", "±1.000%", "+-1.000%"):
        assert forbidden in codes(number, "另计未知费用"), number
    for bad in ("另按3%收取费用", "本账户已付3 CNY的费用", "另计真实账户实际费用"):
        assert codes("1.000%", bad), bad
    assert forbidden in codes("1.000%", "另计未知费用", formula.replace("/ 300.00000", "/ 301.00000"))


def test_per_unit_average_cost_identity_does_not_bind_a_current_private_cost_relation():
    quote = "The bank bid and ask both rose from the previous quote."
    formula = "只有实际每克含费买价仍低于该均价，才会摊低成本"
    sources = market_citation_catalog({"market_data": quote})
    fields = {"market_citations": [citation(citation_id="sides", source_id="market", source_quote=quote)]}
    def codes(claim):
        return {e["code"] for e in validate_scenarios(None, [], fields=fields, memo=claim + "。[sides]",
                                                      market_sources=sources)["errors"]}
    assert not codes(formula)
    assert not codes("仅当含费入场价低于原持仓均价才能降低成本")
    for separator in ("，", "。", "；", "。 "):
        assert "market_citation_account_reference_forbidden" in codes(
            "本次挂牌卖出价低于已核纸面含费均价" + separator + formula)


def test_citation_error_preserves_an_independent_bound_market_observation():
    result = validate([citation(), citation(citation_id="unbound", source_quote="A different price.")],
                      memo="能源市场压力来自[oil_report]，我的账户现金为[oil_report]。")
    assert [row["citation_id"] for row in result["market_citation_validation"]["citations"]] == ["oil_report"]
    assert "oil_report" in render_market_citations(result)
    assert "A different price" not in render_market_citations(result)
    assert {error["code"] for error in result["errors"]} == {
        "market_citation_quote_not_in_source", "market_citation_account_reference_forbidden"}
    claim, = (error["claim_quote"] for error in result["errors"] if "claim_quote" in error)
    assert claim == "我的账户现金为[oil_report]。"


def test_source_location_selects_the_public_occurrence_without_laundering_a_private_one():
    excerpt = "Gold at USD 39/oz."
    text = f"客户账户：{excerpt}\n{excerpt}"
    sources = market_citation_catalog({"market_data": text})
    item = citation(source_id="market", source_quote=excerpt)
    assert validate_market_citations([item], market_sources=sources)["errors"]
    result = validate_market_citations([{**item, "source_start": text.rindex(excerpt)}], market_sources=sources)
    row, = result["citations"]
    assert not result["errors"]
    assert text[row["source_start"]:row["source_end"]] == excerpt
    assert row["dimensions"]["currency"] == "USD" and row["dimensions"]["unit"] == "oz"
    for invalid in (text.index(excerpt), -1, len(text), True, "0"):
        assert validate_market_citations([{**item, "source_start": invalid}], market_sources=sources)["errors"]


def test_market_observation_dimensions_bind_product_side_time_and_granularity():
    from openinvest.core.evidence_eligibility import digest

    posting = {"bid": 500.0, "ask": 505.0, "symbol": "BOT-CNY-GOLD", "currency": "CNY", "unit": "g",
               "observed_at": "2026-11-09T08:35:00Z", "received_at": "2026-11-09T08:36:00Z"}
    reference = {"status": "qualified", "price": 502.5, "product": "BOT-CNY-GOLD", "currency": "CNY", "unit": "g",
                 "scope": "market_snapshot_not_position_quote", "asof": "2026-11-09T08:35:00Z",
                 "available_at": "2026-11-09T08:36:00Z", "freshness": "observed_quote",
                 "price_basis": "native_bank_bid_ask_midpoint", "source_ref": "market_reference:" + digest(posting)}
    sources = market_citation_catalog({"market_reference": reference, "native_bank_quote": posting})
    assert set(sources) == {"bank_bid", "bank_ask", "market_snapshot"}
    assert not market_citation_catalog({"market_reference": reference, "native_bank_quote": posting,
                                        "analysis_as_of": "2026-11-09T16:35:59+08:00"})
    assert set(market_citation_catalog({"market_reference": reference, "native_bank_quote": posting,
                                        "analysis_as_of": "2026-11-09T16:36:00+08:00"})) == set(sources)
    item = citation(source_id="bank_bid", source_quote='"price": 500.0')
    dims = {"product": "BOT-CNY-GOLD", "currency": "CNY", "unit": "g", "side": "bank_bid",
            "available_at": "2026-11-09T08:36:00Z", "observed_at": "2026-11-09T08:35:00Z",
            "sampling_granularity": "posting"}
    receipt = validate_market_citations([{**item, "dimensions": dims}], market_sources=sources)
    assert receipt["status"] == "bound" and receipt["citations"][0]["dimensions"] == dims
    assert validate_market_citations([item], market_sources=sources)["citations"][0]["dimensions"] == dims
    assert receipt["citations"][0]["evidence_class"] == "public_market"
    for key, value in {"side": "bank_ask", "product": "GC=F", "currency": "USD", "unit": "oz",
                       "available_at": "2026-11-09T08:35:00Z", "observed_at": "2026-11-08",
                       "sampling_granularity": "completed_session_close"}.items():
        assert validate_market_citations([{**item, "dimensions": {key: value}}], market_sources=sources)["errors"] == [
            {"code": "market_citation_dimensions_mismatch", "path": "market_citations.0"}]
    assert validate_market_citations([{**item, "source_id": "bank_ask"}], market_sources=sources)["errors"]
    assert set(market_citation_catalog({"market_reference": reference, "native_bank_quote": {**posting, "bid": 499}})) == {
        "market_snapshot"}


def test_finbert_annotation_is_not_a_public_market_quote():
    from openinvest.core.committee.scenarios import market_citation_prompt
    from openinvest.core.runner.event_format import FINBERT_REPORT_PREFIX

    report = 'Issuer reported a weaker quarter. "Orders declined."'
    score = FINBERT_REPORT_PREFIX + '{"negative": 0.99}'
    sources = market_citation_catalog({"event_brief": report + "\n" + score})
    catalog = json.loads(market_citation_prompt(sources).splitlines()[-1])
    assert catalog["events"]["text"] == report + "\n"
    assert score not in catalog["events"]["text"]
    assert validate_market_citations([citation(source_quote=report)], market_sources=sources)["status"] == "bound"
    assert validate_market_citations([citation(source_quote=score)], market_sources=sources)["errors"][0]["code"] == (
        "market_citation_quote_not_in_source"
    )


def test_completed_session_sample_only_blocks_a_claim_of_an_observed_intraday_extreme():
    quote = "Median interim difference for retaining exposure (lowest posted bid minus first subsequent bid): -0.904%."
    market = "Historical execution clock: each recorded posting in these paths is the last verified posting of a completed session."
    sources = market_citation_catalog({"market_data": market + "\n" + quote})
    fields = {"market_citations": [citation(citation_id="history", source_id="market", source_quote=quote)]}

    def check(memo):
        return validate_scenarios(None, [], memo=memo, fields=fields, market_sources=sources)

    for opinion in ("历史盘中最低挂牌未知。[history]", "无法推断历史盘中最低价。[history]", "完成盘末笔的中位落差更深。[history]"):
        assert not check(opinion)["errors"]
    result = check("价格修复仍可能延续。历史盘中最低挂牌支持这个比较。[history]")
    assert result["errors"] == [{"code": "market_citation_sampling_mismatch", "path": "memo",
                                "claim_quote": "历史盘中最低挂牌支持这个比较。", "citation_ids": ["history"],
                                "sampled": "completed_session_close", "asserted": "intraday_minimum"}]


@pytest.mark.parametrize("market_claim,account_claim", [
    ("The company has no cash needs", "the user has no cash needs"),
    ("发行公司无近期用款需求", "用户无近期用款需求"),
])
def test_attributed_issuer_cash_need_cannot_supply_a_household_cash_need(market_claim, account_claim):
    sources = market_citation_catalog({"event_brief": market_claim})
    fields = {"market_citations": [citation(citation_id="issuer", source_quote=market_claim)]}
    market = market_claim + "[issuer]。"
    assert not validate_scenarios(None, [], fields=fields, memo=market, market_sources=sources)["errors"]
    decision = validate_scenarios(None, [], fields=fields, memo=market + account_claim, market_sources=sources)
    assert any(error.get("field") == "future_cash_need" and error["claim_quote"] == account_claim
               for error in decision["errors"])
    assert decision["market_citation_validation"]["status"] == "bound"


def test_undeclared_citation_cannot_assign_a_personal_balance():
    result = validate_scenarios(None, [], memo="市场趋势向上。账户现金为[missing]。", fields={"market_citations": []})
    assert result["errors"] == [{"code": "market_citation_account_reference_forbidden", "path": "memo",
                               "claim_quote": "账户现金为[missing]。",
                               "reason": "market_report_reference_cannot_supply_an_account_value"}]



def test_timestamped_public_posting_retains_its_clock_in_a_mixed_market_report():
    quote = "2026-11-09T16:35:00+08:00 | bank bid 872.30000 CNY/g | bank ask 882.80000 CNY/g"
    sources = market_citation_catalog({"analysis_as_of": "2026-11-09T08:34:00Z", "market_data": quote + "\nRSI 48"})
    receipt = validate_market_citations([citation(source_id="market", source_quote="bank bid 872.30000 CNY/g"),
                                        citation(citation_id="trend", source_id="market", source_quote="RSI 48")],
                                       market_sources=sources)
    assert receipt["errors"] == [{"code": "market_citation_future_observation", "path": "market_citations.0"}]
    assert [row["citation_id"] for row in receipt["citations"]] == ["trend"]



def test_claim_from_an_independent_intraday_series_keeps_its_sampling_basis():
    history = "Historical execution clock: each recorded posting in these paths is the last verified posting of a completed session."
    tape = "Intraday historical chart, lowest posted bid of all observed ticks: 10 CNY/g."
    text = history + "\nIntraday historical chart (all ticks):\n" + tape
    fields = {"market_citations": [citation(citation_id="Ticks", source_id="market", source_quote=tape,
                                            source_start=text.index(tape))]}
    assert validate_scenarios(None, [], memo="历史盘中最低挂牌见[Ticks]。", fields=fields,
                              market_sources=market_citation_catalog({"market_data": text}))["errors"] == []


def test_market_price_text_cannot_substitute_a_future_observation_for_a_public_citation():
    reference = {"status": "qualified", "scope": "market_snapshot_not_position_quote", "source_ref": "sealed",
                 "product": "GC=F", "currency": "USD", "unit": "oz", "price": 500,
                 "asof": "2026-11-09T16:35:00+08:00", "available_at": "2026-11-09T16:36:00+08:00"}
    for cutoff, delivered in (("2026-11-09T08:35:00Z", False), ("2026-11-09T08:36:00Z", True)):
        result = validate_scenarios(None, [], memo="市场现价500美元/盎司", market_reference=reference, analysis_as_of=cutoff)
        assert (not result["errors"]) is delivered
