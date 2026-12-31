"""Bind proposed price scenarios to sealed facts; retain mistakes for audit."""
from __future__ import annotations

import hashlib
from bisect import bisect_right
from datetime import date, datetime
from decimal import Decimal
import json
import math
import re

from openinvest.calc.position_scenarios import no_trade_price_scenario,number,canonical_unit
from openinvest.core.committee.account_claims import mask_public_cash_fields, unsupported_account_claims
from openinvest.core.committee.cio_parse import proposal_text_fields
from openinvest.core.committee.evidence import external_evidence_json
from openinvest.core.evidence_eligibility import digest
from openinvest.utils.market_observation import utc_time

# This legacy protocol field mixed prose, different PnL bases and scenario
# amounts. Financial scenarios now use typed requests and backend arithmetic.
LEGACY_STRESS=re.compile(r'(?im)^\s*(?:[-*]\s*)?(?:\*\*)?stress_scenario_loss_[a-z]{3}(?:\*\*)?\s*:')
# Narrative is qualitative. Prices/amounts/quantities belong in their typed
# fields; the backend owns financial arithmetic and the official scenario block.
_CURRENCY=r'(?:CNY|CNH|USD|AUD|EUR|GBP|JPY|HKD|CAD|CHF|NZD|SGD|INR|KRW|TWD|THB|IDR|MYR|PHP|VND|ZAR|BRL|MXN|RUB|TRY|AED|SAR|ILS|SEK|NOK|DKK|PLN|CZK|HUF|ISK|人民币|澳元|美元|港元|日元|欧元|元|块|円)'
_CURRENCY_PREFIX=r'(?:CNY|CNH|USD|AUD|EUR|GBP|JPY|HKD|CAD|CHF|NZD|SGD|INR|KRW|TWD|THB|IDR|MYR|PHP|VND|ZAR|BRL|MXN|RUB|TRY|AED|SAR|ILS|SEK|NOK|DKK|PLN|CZK|HUF|ISK|人民币|澳元|美元|港元|日元|欧元|円)'
_NUMBER=r'[-+−]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)'
_MONEY=re.compile(r'(?:[$¥￥€£]\s*'+_NUMBER+r'|(?<![A-Za-z_])'+_CURRENCY_PREFIX+r'\s*'+_NUMBER+r'|'+_NUMBER+r'\s*'+_CURRENCY+r'(?![A-Za-z_])|'+_NUMBER+r'\s*[$¥￥€£])')
_NUMERIC=re.compile(r'(?<![A-Za-z0-9_])'+_NUMBER+r'|(?:归|为|等于|约为)\s*[零〇]|[零〇]\s*(?:元|损失|回撤|盈亏)|\bzero\b',re.I)
_NEGATED_WORD_ZERO=re.compile(r'(?:不(?:为|等于|是)|并非|不是|非)\s*[零〇]|\b(?:not|never)(?:\s+equal\s+to)?\s+zero\b',re.I)
_ACCOUNT_METRIC=re.compile(r'账面|浮盈|浮亏|已实现|未实现|持仓成本|平均成本|均价|成本基准|持仓数量|持仓市值|现金|预算|金额|限额|市值变化|盈亏|压力测试|情景损失|损失金额|\b(?:pnl|p&l|realized|unrealized|cash|budget|cost[ -]basis|position[ -](?:value|size|quantity)|portfolio[ -]value|mark[ -]to[ -]market|scenario[ -]loss|stress[ -]test)\b',re.I)
_PNL_METRIC=re.compile(r'账面|浮盈|浮亏|已实现|未实现|盈亏|\b(?:pnl|p&l|realized|unrealized|book[ -]drawdown|mark[ -]to[ -]market)\b',re.I)
_MARKET_SOURCES={'market':('market_data','market_input'),'macro':('macro_data','macro_input'),
                 'events':('event_brief','normalized_reports_not_verified_truth')}
# Quotes are a narrow market-report channel. Select a shorter source span if
# surrounding text discusses an account, funds, quantities, costs or PnL.
_CITATION_ACCOUNT_SCOPE=re.compile(r'账户|帐户|余额|你的|我的|个人|持仓|仓位|组合|资金|成本|止损|交易金额|数量|份额|股数|手数|损益|亏损|盈利|'
    r'\b(?:account|balance|your|my|personal|portfolio|position|holdings?|quantity|cost|profit|loss|stop[ -]loss)\b',re.I)
_REFERENCE_FINANCIAL_LABEL=re.compile(_ACCOUNT_METRIC.pattern+'|'+_PNL_METRIC.pattern+
    r'|账户|帐户|余额|持仓|仓位|组合|资金|成本|数量|份额|股数|手数|损益|亏损|盈利|'
    r'\b(?:account|balance|portfolio|position|holdings?|quantity|cost|profit|loss)\b',re.I)
_VALUE_TOKEN=re.compile(r'(?:[\s,，:：=;；.。\[\]()（）"\'“”‘’*_`<>-]|'
    r'(?:等于|约为|为|是)[ \t]*(?:我的|你的|您的|本人的|本人|本)|'
    r'\b(?:equals?|is)[ \t]+(?:my|your|our)[ \t]+|'
    r'等于|不等于|约为|低于|高于|小于|大于|不少于|不超过|不为|不是|为|是|约|值|的|见|参考|'
    r'金额|数额|余额|数量|成本|市值|损失|亏损|盈亏|'
    r'\b(?:is|are|equals?|equal|to|not|about|approximately|value|amount|total|balance|loss|pnl|of|at|see|reference|above|below)\b)',re.I)


_PRICE_SOURCES = {"market_snapshot", "bank_bid", "bank_ask"}
_CITATION_KINDS = {**{key: kind for key, (_, kind) in _MARKET_SOURCES.items()},
                   **dict.fromkeys(_PRICE_SOURCES, "public_price_observation")}
_DIMENSIONS = ("product", "currency", "unit", "side", "observed_at", "available_at", "sampling_granularity")
_CONSTRAINT_REF = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.:/#-]*"
    r"|(?:ledger:[a-f0-9]{64}:)?holdings:[A-Z0-9^][A-Z0-9.^=_/-]*:(?:cost_basis|current_quantity)"
)


def visible_market_reference(reference, analysis_as_of, native_bank_quote=None):
    """Project a sealed reference at the decision cutoff. Missing clocks stay missing."""
    if not reference:
        return reference
    cutoff = utc_time(analysis_as_of)
    clocks = [(reference.get("asof"), reference.get("available_at"))]
    if native_bank_quote and reference.get("source_ref") == "market_reference:" + digest(native_bank_quote):
        clocks.append((native_bank_quote.get("observed_at"), native_bank_quote.get("received_at")))
    for observation, receipt in clocks:
        observed, available = utc_time(observation), utc_time(receipt)
        if ((observed and available and observed > available)
                or (cutoff and any(stamp > cutoff for stamp in (observed, available) if stamp))):
            return None
    return reference


def market_citation_catalog(facts):
    """Project only original market inputs; hashes bind bytes, never truth."""
    from openinvest.core.runner.event_format import FINBERT_REPORT_PREFIX

    facts=facts if isinstance(facts,dict) else {}
    result = {}
    cutoff = utc_time(facts.get("analysis_as_of"))
    for source_id, (key, kind) in _MARKET_SOURCES.items():
        if source_id == "macro" and "jawz" in facts:
            # Never bind a quote against the combined role message.
            key = "native_macro_data"
        text = facts.get(key)
        if source_id == "events" and isinstance(text, str):
            text = "".join(line for line in text.splitlines(keepends=True) if not line.startswith(FINBERT_REPORT_PREFIX))
        if isinstance(text, str) and text.strip() and text.strip() != "not_provided":
            result[source_id] = {"kind": kind, "text": text, "evidence_class": "public_market",
                                 "analysis_as_of": cutoff.isoformat() if cutoff else None,
                                 "source_sha256": hashlib.sha256(text.encode()).hexdigest()}

    posting = facts.get("native_bank_quote")
    reference = visible_market_reference(facts.get("market_reference"), cutoff, posting) or {}
    if (reference.get("status") != "qualified" or reference.get("scope") != "market_snapshot_not_position_quote"
            or not reference.get("source_ref") or not number(reference.get("price")) or reference["price"] <= 0):
        return result
    bank = reference.get("price_basis") == "native_bank_bid_ask_midpoint"
    completed = reference.get("freshness") == "completed_session_reference"
    dimensions = {"product": reference.get("product"), "currency": reference.get("currency"), "unit": reference.get("unit"),
                  "observed_at": reference.get("asof"), "available_at": reference.get("available_at"),
                  "sampling_granularity": "completed_session_close" if completed else "posting" if bank else "quote"}
    side = "midpoint" if bank else "close" if completed else None
    prices = {"market_snapshot": (reference["price"], side)}
    if bank and posting and reference["source_ref"] == "market_reference:" + digest(posting):
        dimensions.update(product=posting["symbol"], currency=posting["currency"], unit=posting["unit"],
                          observed_at=posting["observed_at"], available_at=posting["received_at"], sampling_granularity="posting")
        prices.update(bank_bid=(posting["bid"], "bank_bid"), bank_ask=(posting["ask"], "bank_ask"))
    for key in ("observed_at", "available_at"):
        if not utc_time(dimensions[key]):
            dimensions[key] = None
    for source_id, (price, side) in prices.items():
        observation = {**dimensions, "side": side, "price": price, "source_ref": reference["source_ref"]}
        text = json.dumps(observation, ensure_ascii=False, sort_keys=True, allow_nan=False)
        result[source_id] = {"kind": "public_price_observation", "evidence_class": "public_market", "value": observation,
                             "text": text, "source_sha256": hashlib.sha256(text.encode()).hexdigest()}
    return result


def market_citation_prompt(sources):
    if not sources:
        return ""
    catalog = {key: {"kind": item["kind"], "text": item["text"]} for key, item in sources.items()}
    return "\n\n=== MARKET CITATION CATALOG ===\n" + external_evidence_json(catalog)


# A bound price, by itself, cannot tell a reader whose money the number denotes.
# Check the source record surrounding the selected span as well as the span.
_SOURCE_BOUNDARY = re.compile(r'\r?\n|(?<="),\s*(?="[^"\n]+":)|(?<=\}),\s*(?=\{)')
_PRIVATE_OWNER = re.compile(r"\b(?:my|mine|your|yours|our|ours|his|her|client['’]s|customers?['’]?s?|private)\b"
                            r"|我的|我们的|您的|你的|本人的|客户|客戶|私人|私人的|您持有|我持有|我方", re.I)
_PUBLIC_INVENTORY = re.compile(
    r"""(?:^|[\s:："'])(?:central banks?(?:['’]s|['’])?\s+(?:(?:total|gold|aggregate)\s+)*holdings?"""
    r"|(?:gold\s+)?(?:ETFs?|investment funds?)(?:['’]s|['’])?\s+(?:total|aggregate|combined)\s+(?:gold\s+)?holdings?)\b"
    r"|(?:央行|中央银行)(?:的)?(?:黄金|合计|总)?持仓|(?:黄金基金|黄金ETF|ETF)(?:的)?(?:合计|总)持仓", re.I)
_PUBLIC_FLOW = re.compile(
    r"(?P<flow>\b(?:gold\s+)?ETFs? (?:inflows?|outflows?)\b[^.!?;。；\n]*?(?:\.\d[^.!?;。；\n]*)?"
    r"\b(?:as|while) )holdings?(?= (?:hit|reach|rise|fall|rose|fell)\b)", re.I)
_POSSESSIVE_OWNER = re.compile(r"\b[A-Za-z][\w-]*['’]s\s+(?:(?:gold|total|aggregate)\s+)*(?:ETF|investment fund|central bank)", re.I)
_PUBLIC_FED_RUNOFF = re.compile(
    r"(?P<policy>\b(?:FOMC|Federal Reserve(?: Board)?)\b"
    r"(?:[^.!?;。！？；|\r\n]|(?<=\d)\.(?=\d)){0,240}?\bcontinued[ \t]+)"
    r"balance(?:-|[ \t]+)sheet[ \t]+runoff\b", re.I
)


# Normalize only the ambiguous terms in these attributed public macro reports.
_PUBLIC_FED_TARIFF_PASS_THROUGH = re.compile(
    r"(?P<report>美联储褐皮书[^。！？；|\r\n]{0,240}?)关税成本(?=向终端价格的传导)"
)
_PUBLIC_FED_RATE_STANCE = re.compile(
    r"(?P<speaker>联储行长[\u3400-\u9fff]{1,8}(?:表示|称|指出)[^。！？|\r\n]{0,240}?[他她])"
    r"个人(?=对(?:近期)?(?:进一步)?(?:加息|降息|利率调整)持谨慎态度)"
)

# The original public bank tape used a generic description of the two sides.
# Match the whole record so an account-specific sentence still keeps its scope.
_PUBLIC_BANK_GOLD_SIDES = re.compile(
    r"^Bank bids (?P<bid>\d+(?:\.\d+)?) CNY/g to buy gold from its customer and "
    r"offers (?P<ask>\d+(?:\.\d+)?) CNY/g to sell gold to its customer\.[ \t]*\r?$",
    re.MULTILINE,
)


def _public_bank_quote_description(match):
    bid, ask = float(match["bid"]), float(match["ask"])
    return "public bank gold bid and ask" if 0 < bid <= ask and math.isfinite(ask) else match.group()


def _quote_mentions_account(quote, source_id):
    text = quote.replace("_", " ")
    if source_id == 'market':
        text = _PUBLIC_BANK_GOLD_SIDES.sub(_public_bank_quote_description, text)
    if _PRIVATE_OWNER.search(text) or _POSSESSIVE_OWNER.search(text):
        return True
    if source_id == 'macro':
        text = _PUBLIC_FED_RUNOFF.sub(r"\g<policy>public monetary runoff", text)
        text = _PUBLIC_FED_TARIFF_PASS_THROUGH.sub(r"\g<report>关税", text)
        text = _PUBLIC_FED_RATE_STANCE.sub(r"\g<speaker>", text)
    elif source_id == 'events':
        text = _PUBLIC_INVENTORY.sub(" public inventory", text)
        text = _PUBLIC_FLOW.sub(r"\g<flow>public inventory", text)
    text = mask_public_cash_fields(text)
    return any(pattern.search(text) for pattern in (_ACCOUNT_METRIC, _PNL_METRIC, _CITATION_ACCOUNT_SCOPE))


def _private_source_span(source, quote, source_id, source_start=None):
    """A substring cut out of a private statement retains its source scope."""
    if not quote or _quote_mentions_account(quote, source_id):
        return True
    # Check all matching occurrences, including multi-record quotes and
    # repeated public/private wording. Record-boundary searches are monotone.
    starts = [0] + [bound.end() for bound in _SOURCE_BOUNDARY.finditer(source)]
    starts.append(len(source))
    checked = set()
    start = source.find(quote) if source_start is None else source_start
    while start >= 0:
        first = bisect_right(starts, start) - 1
        last = bisect_right(starts, start + len(quote) - 1) - 1
        if first and source[starts[first-1]:starts[first]].rstrip().endswith((':', '：', '=')):
            first -= 1
        for index in range(first, last + 1):
            if index not in checked:
                context = source[starts[index]:starts[index+1]]
                if _quote_mentions_account(context, source_id):
                    return True
                checked.add(index)
        if source_start is not None:
            break
        start = source.find(quote, start + 1)
    return False


_CURRENCY_UNIT = re.compile(rf"\b([A-Z]{{3}})(?:[ \t]+{_NUMBER})?/(g|oz|share|barrel)\b")
_BANK_TIMESTAMP_ROW = re.compile(
    r"(?P<stamp>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d) \| (?P<bid>bank bid \d+(?:\.\d+)? CNY/g) \| (?P<ask>bank ask \d+(?:\.\d+)? CNY/g)"
)


def public_quote_dimensions(source_id, source, quote, source_start=None):
    """Describe the sampled record containing the selected public excerpt."""
    if source_id in _PRICE_SOURCES:
        return {key: source["value"][key] for key in _DIMENSIONS}
    dims = dict.fromkeys(_DIMENSIONS)
    units = set(_CURRENCY_UNIT.findall(quote))
    if len(units) == 1:
        dims["currency"], dims["unit"] = units.pop()
    if source_id == "market":
        text = source["text"]
        start = text.index(quote) if source_start is None else source_start
        left = text.rfind("\n", 0, start) + 1
        right = text.find("\n", start + len(quote))
        record = text[left:right if right >= 0 else len(text)]
        posting = _BANK_TIMESTAMP_ROW.fullmatch(record)
        if posting and utc_time(posting["stamp"]):
            sides = [side for side in ("bid", "ask") if start < left + posting.end(side) and
                     start + len(quote) > left + posting.start(side)]
            dims.update(currency="CNY", unit="g", observed_at=posting["stamp"], sampling_granularity="posting",
                        side=("bank_" + "_and_".join(sides)) if sides else None)
        elif record.startswith("Median interim difference for retaining exposure (lowest posted bid minus first subsequent bid):"):
            section = text[:left].rsplit("\n\n", 1)[-1]
            if "each recorded posting in these paths is the last verified posting of a completed session." in section:
                dims["sampling_granularity"] = "completed_session_close"
    return dims


def validate_market_citations(citations, *, market_sources=None, context_id=None):
    """Bind exact report quotations without granting any financial authority."""
    errors=[];rows=[]
    def fail(code,index=None):
        errors.append({'code':code,'path':'market_citations'+('' if index is None else f'.{index}')})
    if not isinstance(citations,list):
        fail('market_citations_schema_invalid');citations=[]
    sources=market_sources if isinstance(market_sources,dict) else {}
    ids=[item.get('citation_id') for item in citations if isinstance(item,dict) and isinstance(item.get('citation_id'),str)]
    for index,item in enumerate(citations):
        before=len(errors)
        if not isinstance(item,dict):fail('market_citation_schema_invalid',index);continue
        if (not {'citation_id','source_id','source_quote'}<=set(item)
                or set(item)-{'citation_id','source_id','source_quote','context_ref','source_start','dimensions'}):
            fail('market_citation_schema_invalid',index)
        ident=item.get('citation_id');source_id=item.get('source_id');quote=item.get('source_quote')
        if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}',ident):
            fail('market_citation_id_invalid',index)
        elif ids.count(ident)!=1:fail('market_citation_id_duplicate',index)
        if (item.get('context_ref') is not None
                and (not isinstance(item['context_ref'],str) or not context_id or item['context_ref']!=context_id)):
            fail('market_citation_context_binding_invalid',index)
        source = sources.get(source_id) if isinstance(source_id, str) else None
        kind = _CITATION_KINDS.get(source_id) if isinstance(source_id, str) else None
        if (not kind or not isinstance(source, dict) or source.get("kind") != kind
                or not isinstance(source.get("text"), str) or not source["text"].strip()):
            fail("market_citation_source_invalid", index)
            source = None
        if source is not None:
            source_hash=hashlib.sha256(source['text'].encode()).hexdigest()
            if source.get('source_sha256')!=source_hash:fail('market_citation_source_binding_invalid',index)
            if source_id in _PRICE_SOURCES:
                observation = source.get("value")
                if (not isinstance(observation, dict) or not set(_DIMENSIONS) <= observation.keys()
                        or json.dumps(observation, ensure_ascii=False, sort_keys=True) != source["text"]):
                    fail("market_citation_source_binding_invalid", index)
                    source = None
        if not isinstance(quote,str) or not quote.strip():fail('market_citation_quote_invalid',index)
        elif not re.search(r'[A-Za-z\u3400-\u9fff]', re.sub(_CURRENCY+r'|\b(?:oz|grams?|shares?|tonnes?)\b|盎司|克|吨|股', '', quote, flags=re.I)):
            fail('market_citation_quote_lacks_subject',index)
        if isinstance(quote, str) and quote and source is not None:
            start = item.get("source_start", source["text"].find(quote))
            if type(start) is not int or start < 0 or not source["text"].startswith(quote, start):
                fail("market_citation_quote_not_in_source", index)
            elif _private_source_span(source["text"], quote, source_id, item.get("source_start")):
                fail("market_citation_account_scope_forbidden", index)
            else:
                dimensions = public_quote_dimensions(source_id, source, quote, start)
                cutoff = utc_time(source.get("analysis_as_of"))
                observed = utc_time(dimensions["observed_at"])
                if cutoff and observed and observed > cutoff:
                    fail("market_citation_future_observation", index)
                if "dimensions" in item:
                    claimed = item["dimensions"]
                    if not isinstance(claimed, dict) or any(
                            not isinstance(value, str) or dimensions.get(key) != value for key, value in claimed.items()):
                        fail("market_citation_dimensions_mismatch", index)
        if len(errors)==before:
            rows.append({'citation_index':index,'citation_id':ident,'source_id':source_id,'source_quote':quote,'source_kind':source['kind'],
                         'source_sha256':source_hash,'quote_sha256':hashlib.sha256(quote.encode()).hexdigest(),
                         'source_start': start, 'source_end': start + len(quote), 'evidence_class': 'public_market',
                         'dimensions': dimensions, 'context_ref':context_id,'scope':'quoted_market_report_not_verified_truth'})
    return {'schema':'openinvest.market_citation_validation.v1','status':'invalid' if errors else 'bound' if rows else 'not_requested',
            'context_ref':context_id,'citations':rows,'errors':errors,'source_validity_changed':False,
            'native_position_quote_qualification_granted':False,'trading_or_learning_permission_granted':False}


def render_market_citations(validation):
    """Display only bound reports, separately from advice and account math."""
    receipt=validation.get('market_citation_validation') or {}
    if not receipt.get('citations'):return ''
    from openinvest.capabilities.committee.i18n import bilingual
    lines=['\n\n### '+bilingual('来源报道（仅核对原文存在）','Source reports (quotation existence only)'),
           bilingual('以下为输入来源的逐字报道，不证明其真实、时效或独立性；不是持仓原生报价、账户计算、交易或学习许可。',
                     'These are verbatim input reports, not verified truth, freshness or independent evidence. They are not native position quotes, account calculations, trade authority or learning permission.')]
    def escape(text):return re.sub(r'([\\`*_{}\[\]<>~|$])',r'\\\1',text)
    for row in receipt.get('citations') or []:
        lines.append(f"- [{row['citation_id']}] {row['source_id']} ({row['source_kind']})")
        lines.extend('  > '+escape(line) for line in row['source_quote'].splitlines())
    return '\n'.join(lines)


def _text_shape(value):
    return value is None or isinstance(value,str) or (isinstance(value,list) and all(isinstance(item,str) for item in value))


def _has_numeric_value(text):
    # "Opportunity cost is not zero" is qualitative; it does not assert a
    # zero account value. Keep digits, money and positive zero assertions.
    presentation=_NEGATED_WORD_ZERO.sub(lambda m:' '*len(m.group(0)),text)
    return _NUMERIC.search(presentation) is not None


def narrative_schema_errors(fields):
    """Only declared numeric/reference slots are exempt from prose checking."""
    errors=[]
    def fail(path):errors.append({'code':'proposal_schema_invalid','path':path})
    holder_direction = fields.get('holder_direction')
    if isinstance(holder_direction, dict) and 'entry_quote_condition' in holder_direction:
        from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION

        if (('verdict' in fields and fields['verdict'] not in ('BUY', 'ACCUMULATE'))
                or holder_direction['entry_quote_condition'] != ENTRY_QUOTE_CONDITION):
            fail('holder_direction.entry_quote_condition')
    for name in ('market_assessment','review_plan','risk_review_plan','reassessment_plan'):
        value=fields.get(name)
        if value is not None and not isinstance(value,dict):fail(name);continue
        if value is None or (not value and name != 'reassessment_plan'):
            continue
        allowed=({'event','direction','horizon','support','counterevidence','execution_data_gaps','forecast_target'} if name=='market_assessment'
                 else {'conditions','logic','expires_at','replaces_plan_id','change_reason'})
        if name in ('review_plan','reassessment_plan'):
            allowed.add('next_bank_posting')
        if set(value)-allowed:fail(name+'.unknown_fields')
        if name=='market_assessment':
            if any(not _text_shape(v) for k, v in value.items() if k != 'forecast_target'):
                fail(name + '.text_shape')
            if value.get('forecast_target') is not None:
                from openinvest.core.evaluation_protocol import valid_forecast_target
                if not valid_forecast_target(value['forecast_target']):
                    fail(name + '.forecast_target')
        else:
            conditions=value.get('conditions',[])
            if not isinstance(conditions,list):fail(name+'.conditions');continue
            if name == 'review_plan' and 'next_bank_posting' in value and (
                    value['next_bank_posting'] is not True or value.get('conditions') != []
                    or value.get('logic', 'all') != 'all'
                    or ('verdict' in fields and fields['verdict'] != 'HOLD')):
                fail(name+'.next_bank_posting')
            if name == 'reassessment_plan':
                if (value.get('next_bank_posting') is not True or value.get('conditions') != []
                        or value.get('logic') != 'all'
                        or ('verdict' in fields and fields['verdict'] not in ('BUY','ACCUMULATE','TRIM','SELL'))):
                    fail(name+'.next_bank_posting')
                reason = value.get('change_reason')
                if not isinstance(reason, str) or not reason.strip():
                    fail(name+'.change_reason')
            if name == 'reassessment_plan' or 'expires_at' in value:
                expiry = value.get('expires_at')
                try:
                    if not isinstance(expiry, str) or datetime.fromisoformat(expiry).utcoffset() is None:
                        fail(name+'.expires_at')
                except ValueError:
                    fail(name+'.expires_at')
            for i,item in enumerate(conditions):
                if not isinstance(item,dict) or set(item)-{'metric','op','value','unit'}:fail(name+f'.conditions.{i}')
            if any(not _text_shape(value.get(k)) for k in ('expires_at','replaces_plan_id','change_reason')):fail(name+'.text_shape')
    alternatives=fields.get('alternatives')
    if alternatives is not None:
        if not isinstance(alternatives,list):fail('alternatives')
        else:
            allowed={'kind','applicability','market_evaluation','exit_intent','support','counterevidence','constraint_refs','assumptions','data_gaps','regret_horizon','opportunity_cost'}
            for i,item in enumerate(alternatives):
                if not isinstance(item,dict):fail(f'alternatives.{i}');continue
                if set(item)-allowed or any(not _text_shape(v) for k,v in item.items() if k != 'opportunity_cost'):
                    fail(f'alternatives.{i}.shape')
                if 'opportunity_cost' in item:
                    cost = item['opportunity_cost']
                    if (not isinstance(cost, dict) or set(cost) != {'versus','on_recovery','on_failure'}
                            or any(not isinstance(value, str) or not value.strip() for value in cost.values())):
                        fail(f'alternatives.{i}.opportunity_cost')
                refs = item.get('constraint_refs', [])
                if not isinstance(refs, list) or any(not isinstance(ref, str) or not _CONSTRAINT_REF.fullmatch(ref) for ref in refs):
                    fail(f'alternatives.{i}.constraint_refs')
    for path in fields.get('_invalid_json_fields', ()):
        fail(path)
    return errors


def _reference_groups(value,path):
    """Keep multiline/list value relationships together, before clause splitting."""
    if isinstance(value,str):yield path,value
    elif isinstance(value,list) and all(isinstance(item,str) for item in value):yield path,'\n'.join(value)
    elif isinstance(value,dict):
        for key,item in value.items():yield from _reference_groups(item,path+'.'+str(key))
    elif isinstance(value,list):
        for index,item in enumerate(value):yield from _reference_groups(item,path+'.'+str(index))


def _terminal_cost_caveat(text, identifiers):
    """Recognize a complete possibility statement followed only by bound citations."""
    term = re.search(
        r"(?:(?:可能|或许|也许)(?:会)?(?:产生|涉及|增加|带来)(?:额外的?)?"
        r"(?P<zh>(?:执行|交易|成交|换汇)?(?:成本|手续费|费用))|"
        r"\b(?:may|might|could)\s+(?:incur|involve|increase|entail)\s+(?:additional\s+)?"
        r"(?P<en>(?:execution|trading|transaction)\s+(?:costs?|fees?))\b)"
        r"[。.!?！？][ \t]*(?P<refs>(?:\[[A-Za-z][A-Za-z0-9_-]{0,63}\][ \t]*)+)[。.]?[ \t]*\Z",
        text, re.I)
    if not term:
        return None
    cited = re.findall(r"\[([^\]]+)\]", term["refs"])
    if not all(ref in identifiers for ref in cited):
        return None
    # Do not relax the check if another account label might borrow the same
    # references, including a cross-sentence or multiline assignment.
    prefix = text[:term.start()]
    if _REFERENCE_FINANCIAL_LABEL.search(prefix) or re.search(r"手续费|费用|\bfees?\b", prefix, re.I):
        return None
    leading = re.split(r"[。！？!?]|(?<!\d)\.(?!\d)", prefix)[-1]
    if _NUMERIC.search(leading) or re.search(r"[零〇一二两三四五六七八九十百千万亿]+(?:成|倍|元|手|股|克)", leading):
        return None
    return term.span("zh" if term["zh"] else "en")


_CITATION_TAG = r"\[([A-Za-z][A-Za-z0-9_-]{0,63})\]"
_CITATION_CHAIN = rf"(?P<refs>(?:{_CITATION_TAG}[ \t]*)+)"
_SENTENCE_CITATIONS = rf"[。.!?！？][ \t]*{_CITATION_CHAIN}"
_ATTACHED_MARKET_REFERENCES = (
    rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
    r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
)
_PARAGRAPH_BREAK = r"\r?\n[ \t]*\r?\n[ \t]*"
_BANK_ASK_PREMIUM_REPORT = re.compile(r"On the entry-bid basis, the quoted ask premium is \+(\d+(?:\.\d+)?)%\.")
_BANK_BREAKEVEN_REPORT = re.compile(
    r"If a tranche entered at that ask, its break-even future bank bid would be \d+(?:\.\d+)? "
    r"\(\+(\d+(?:\.\d+)?)% from the observed bid\)\."
)
_BANK_DATED_ASK_PREMIUM_REPORT = re.compile(
    r"For the (?P<date>\d{4}-\d{2}-\d{2})(?P<intraday>T\d\d:\d\d:\d\d[+-]\d\d:\d\d)? "
    r"posting, the ask premium uses its own sides: "
    r"\((?P<ask>\d+\.\d+) - (?P<bid>\d+\.\d+)\) / (?P=bid) = \+(?P<premium>\d+\.\d{3})%\."
)
_POSTING_DAY = r"(?:\d{4}-\d{2}-\d{2}|(?:\d{1,2}|[一二三四五六七八九十]{1,3})月(?:\d{1,2}|[一二三四五六七八九十]{1,3})日)"
_FEE_REFERENCE_LABEL = re.compile(
    r"(?:执行|交易|成交|换汇)(?:成本|手续费|费用)|手续费|费用|"
    r"\b(?:(?:execution|trading|transaction)\s+(?:costs?|fees?)|costs|fees?)\b", re.I
)
# Include the numeric operand itself, so a market citation cannot substitute
# for a customer's charge merely by placing the number between label and ID.
_RATE_NUMBER = r"(?:[+＋−–－\-负正]?[ \t]*(?:\d+(?:\.\d+)?|\.\d+))"
_RATE_UNIT = r"(?:[%％‰]|个?基点|bps?\b|basis[ -]points?\b|per[ -]cent\b|percent\b)"
_RATE = rf"(?:{_RATE_NUMBER}[ \t]*{_RATE_UNIT}|(?:百分之|千分之|万分之)[零〇一二两三四五六七八九十百千万\d点.]+)"
_CHARGE = r"(?:(?:额外|附加|实际|适用|赎回|成交|交易|执行|账户)*(?:费率|手续费|费用)|\b(?:fee[ -]rates?|fees?|commissions?)\b)"
_QUANTIFIED_FEE = re.compile(
    rf"(?:{_RATE}[ \t]*(?:的|in[ \t]+)?[ \t]*{_CHARGE}|"
    rf"{_CHARGE}[ \t]*(?:为|是|约为?|等于|共|收取|按|[:：=]|(?:is|are|of|at)[ \t]+)?[ \t]*{_RATE})",
    re.I,
)
_QUALITATIVE_CITATION_CONTEXTS = (
    # Recognize causal or hypothetical predicates, never a bare account label
    # followed by a reference. References must be attached on the same line.
    re.compile(
        r"(?:(?:(?:摊低|拉低|降低|不改变)(?:余仓(?:的)?|账本|纸面)?(?:加权)?(?:含费)?(?:买入)?"
        r"|不要求买价低于(?:原|既有))(?P<average>均价)"
        r"|(?:改善|降低)(?:再建仓|持有|往返净)?(?P<reentry>成本)"
        r"|按(?:该|本次|当前)挂牌(?:报价|价)?(?:不能|无法)摊低(?P<posted_cost>成本)"
        r"|(?:\A|[，,。；;！？!?])[ \t]*(?:但)?只有实际含费买入价仍低于均价才(?:会|能)摊低(?P<weighted_cost>成本)"
        r"|覆盖(?:新增)?(?P<hurdle>成本)"
        r"|(?:不必|无需)(?:现在)?(?:在[^，,。；;！？!?\r\n]{1,22}?中)?(?:为[^，,。；;！？!?\r\n]{1,22}?)?"
        r"(?:扩大敞口或)?(?:承担|支付)(?:新增|调整仓位的)?(?P<avoidable_cost>交易成本)"
        r"|不立即(?:承担|支付)(?:新增|调整仓位的)?(?P<deferred_cost>交易成本)"
        r"|不值得仅为[^\d$¥￥€£\[\]，,。；;！？!?\r\n]{1,28}而先(?:承担|支付)新增(?P<deferred_entry_tradeoff_cost>交易成本)"
        r"|(?:维持|保持)(?:原|现有|当前)(?:全部)?敞口"
        r"(?:可(?:完整|继续)?参与[^，,。；;！？!?\[\]\r\n]{1,28}[，,])?"
        r"也?不(?:会)?产生(?:本轮|本次)?(?P<hold_cost>交易成本)"
        r"|(?:挂牌)?中点(?:回落|下跌)不(?:等于|代表)(?:能够|可以|能)?净省(?P<net_reentry_cost>成本)"
        r"|不代表(?:预测、)?(?:损失上限或)?(?P<disclaimed_realized_pnl>已实现损益)"
        r"|覆盖(?:两次成交的摩擦和|(?:入场|本场(?:银行)?)卖出价及)(?:适用)?(?P<fee>费用)"
        r"|(?:可以|可能|可|能|会)(?:降低价格风险并)?释放(?P<release>纸面资金)"
        r"|保护不了现有(?P<exposure>仓位))"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}(?=[。.!?！？\r\n]|[ \t]+\S|\Z)"
    ),
    re.compile(
        r"(?:\A|[，,。；;！？!?\r\n])[ \t]*(?:(?:加上)?(?:同向)?历史小样本计入双边报价后多数未(?P<path_profit>盈利)"
        r"|可比小样本多数未覆盖双边(?P<path_cost>成本))"
        + rf"[，,][ \t]*(?P<refs>{_CITATION_TAG}(?:[ \t]*(?:、[ \t]*)?{_CITATION_TAG})*)"
        r"(?=[ \t]*(?:[。.!?！？\r\n]|\Z))"
    ),
    re.compile(
        r"(?:\A|[，,。；;！？!?])[ \t]*(?:卖出须看银行买入价及适用(?P<sale_fee_prerequisite>费用)"
        r"|中间价回落也不代表未来客户买入价会低于当前客户卖出价[，,][ \t]*"
        r"并足以覆盖适用(?P<buyback_fee_prerequisite>费用))"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]?[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[，,。；;！？!?\r\n])[ \t]*(?:(?:且)?银行买入价即使恢复到近五场同侧高位[，,][ \t]*"
        r"也不足以覆盖按最近银行卖出价入场的(?P<entry_cost_hurdle>成本)"
        r"|按最新银行卖出价假设入场的新增仓位仍未覆盖挂牌买入(?P<quoted_entry_cost>成本)"
        r"|(?:但)?须以卖出时的银行买入价和回补时的银行卖出价比较[，,][ \t]*"
        r"并扣除额外(?P<buyback_fee_condition>费用)"
        r"|(?:但)?须用卖出时的银行买入价和买回时的银行卖出价比较[，,][ \t]*"
        r"并另计额外(?P<market_buyback_fee>费用))"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+若延续行情)"
    ),
    re.compile(
        r"(?:\A|[，,。；;！？!?\r\n])[ \t]*(?:当前证据尚不足以支持新增仓位在本期限内覆盖价差和(?P<unproven_entry_fee>费用)"
        r"|(?:但)?只有实际含费买入价仍低于该均价[，,][ \t]*才(?:会|能)摊低(?P<conditional_weighted_cost>成本)"
        r"|若反弹失效而银行买入价仍低于门槛[，,][ \t]*即使中间价较入场时略高[，,][ \t]*新增批次也可能(?P<conditional_entry_loss>亏损))"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[。.!?！？；;\r\n])[ \t]*(?:低于账面均价(?:则)?只关系到能否摊低(?P<market_book_cost_effect>成本)"
        r"|(?:若(?:是)?假反弹[，,][ \t]*新增仓位既承受后续(?:银行)?买入价下跌[，,][ \t]*"
        r"又承担入场(?:价差|点差)(?:和|及)"
        r"|若反弹失败[、，,][ \t]*(?:未来|第[一二三四五六七八九十0-9]{1,3}(?:个)?场)"
        r"(?:的)?(?:银行)?买入价低于入场(?:的)?(?:银行)?卖出价[，,][ \t]*"
        r"新增(?:部分|仓位)承担(?:价差|点差)之外的(?:进一步)?下行(?:以及|及|和))"
        r"(?:适用|额外)(?P<market_failed_rebound_fee>费用|手续费))"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:(?:\A|[。.!?！？\r\n])[ \t]*摊低均价"
        r"(?:是另一项检验[，,][ \t]*实际(?:每克)?含费买入(?:价|成本)须"
        r"|则另要求实际(?:每克)?含费买入(?:价|成本))"
        r"低于(?:同产品|已核)账面"
        r"|(?:\A|[。.!?！？；;\r\n])[ \t]*(?:若目标是|如果要)摊低均价[，,][ \t]*"
        r"实际(?:每克)?含费买(?:入)?价(?:仍)?(?:须|必须)低于原"
        r"|(?:\A|[，,。.!?！？；;\r\n])[ \t]*"
        r"(?:(?:仅|只)(?:说明|表示)(?:存在|有)摊低(?:均价)?(?:的)?可能|摊低(?:均价)?仍有可能)[，,][ \t]*"
        r"实际(?:每克)?含费(?:入场价|买入价|买入成本)(?:仍)?(?:须|必须)低于(?:该|原|账面|该账面))"
        r"(?P<market_relative_book_average>均价)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*若首笔挂牌保住修复且第五场继续走高[，,][ \t]*"
        r"先减掉的部分将错过反弹[，,][ \t]*还应计入适用(?P<conditional_reduction_fee>费用)[ \t]*"
        + _CITATION_CHAIN
        + r"[。.!?！？](?=[ \t]*\Z)"
    ),
    re.compile(
        r"(?:\A|[。.!?！？；;\r\n])[ \t]*(?:保留|维持|保持|继续持有)"
        r"(?:(?:全部|现有|原有|当前)(?:反弹|上涨)?|(?:急跌|下跌|回撤)后(?:的)?(?:反弹|上涨))"
        r"(?:敞口|仓位)(?:不变)?[，,]?[ \t]*"
        r"(?:(?:能|可)(?:完整|继续)?参与[^，,。；;！？!?\d\[\]\r\n]{1,28}[，,][ \t]*)?"
        r"(?:且|并且|并|也|而)?不(?:会)?(?:发生|产生|支付|承担)"
        r"(?P<unchanged_exposure_fee>(?:当下|本次|本轮|即时)(?:赎回费用|赎回手续费)|新增挂牌成本)"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*(?:若|如果)(?:反转|反弹|修复)(?:延续|持续|继续)[，,][ \t]*"
        r"(?:(?:减掉|减持|卖出)(?:的)?(?:仓位|部分)|减少的敞口)(?:可能(?:会)?|将|会)"
        r"(?:错过|少参与)(?:对应|后续|部分)?(?:涨幅|上涨|反弹)[，,][ \t]*"
        r"(?:(?:赎回|卖出|减仓)(?:也|仍)?(?:有|(?:可能(?:会)?|会|将)(?:产生|涉及|承担)|(?:须|需)(?:考虑|计入))"
        r"|(?:也|还)?(?:应|须|需)计入)(?P<conditional_reduction_charge>(?:适用|额外的?)?(?:(?:赎回|交易)?费用|手续费|交易成本))"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*(?:(?:若|如果)反弹(?:失败|失效)[，,][ \t]*"
        r"(?:新增(?:仓(?:位)?|批次)|增量(?:仓(?:位)?)?)(?:既|除)(?:承担|承受|面临)"
        r"(?:银行)?(?:买入价|买入侧(?:报价)?)(?:下跌|回落)(?:风险)?[，,][ \t]*"
        r"(?:也|还|同时)(?:要|须|需)(?:跨越|承担|覆盖)入场(?:点差|价差)"
        r"(?:以及|及|和|与)(?P<market_rebound_entry_fee>(?:额外|适用)(?:交易)?费用)"
        r"|若反弹失败并出现足够深的回落[，,][ \t]*才有条件在按银行买入价卖出后[，,][ \t]*"
        r"以更低的银行卖出价买回[，,][ \t]*并覆盖额外(?P<market_rebound_buyback_fee>费用))"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]?[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[。.!?！？；;\r\n])[ \t]*若未来客户买入价低于本次客户卖出价[，,][ \t]*"
        r"且差额足以覆盖额外交易费用[，,][ \t]*买回同等敞口才可能改善净(?P<market_roundtrip_net_cost>成本)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]?[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[。.!?！？；;\r\n])[ \t]*若本次修复失败并跌破前低[，,][ \t]*"
        r"减少一部分可降低后续下跌影响[，,][ \t]*理由不依赖以后能否买回[，,][ \t]*"
        r"也不取决于历史买入(?P<market_risk_exit_ignores_book_cost>成本)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]?[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*若首个有效卖出价仍接近档案价且反弹延续[，,][ \t]*"
        r"未来银行买入价须较档案买入价回升约(?P<quoted_premium>\d+(?:\.\d+)?)%才覆盖挂牌点差[，,][ \t]*"
        r"另须覆盖适用(?P<market_archived_entry_fee>费用)"
        + _CITATION_CHAIN
        + r"[。.!?！？](?=[ \t]*(?:\r?\n|\Z))"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*若首笔可成交挂牌沿用历史参考的双边关系[，,][ \t]*"
        r"以同一时点银行买入价为分母[，,][ \t]*买入溢价约为(?P<quoted_premium>\d+(?:\.\d+)?)[%％]"
        r"[，,][ \t]*未计额外(?P<market_premium_excluded_fee>费用)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        rf"(?:\A|[。.!?！？\r\n])[ \t]*以(?P<quoted_posting_day>{_POSTING_DAY})(?:的)?已完成挂牌为例[，,][ \t]*"
        r"(?:银行)?卖出价减去同盘(?:银行)?买入价[，,][ \t]*再?除以该盘(?:银行)?买入价[，,][ \t]*"
        r"(?:买入)?溢价(?:约)?为(?P<quoted_premium>\d+(?:\.\d+)?)[%％][，,][ \t]*"
        r"(?:未计(?:入)?|不含)额外(?P<market_dated_premium_excluded_fee>费用)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*(?:也|均|仍|尚)?"
        r"(?:(?:未|没有)(?:计(?:入|算)?|包括|包含)|不含)"
        r"未知(?:的)?(?:额外|附加)(?P<unpriced_additional_fee>费用)"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*"
        r"(?:(?:不能|无法)(?:靠|通过)不卖(?:出)?消除|不卖(?:出)?(?:也)?(?:不能|无法|不会)消除)"
        r"(?P<no_sale_market_value_change>市值变化)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]?[ \t]*\Z)"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*"
        r"(?:(?:不能|无法|证据不足以)(?:证明|确认)|"
        r"(?:尚)?(?:没有|无|未见)(?:足够|充分)?证据(?:证明|表明|显示))"
        r"(?:(?:同一|该|本)(?:观察|评估|交易)?(?:窗口|期限)(?:内)?(?:的)?)?"
        r"(?:(?:潜在)?(?:价差|点差)|客户(?:双边)?报价(?:变动|变化))(?:能(?:够)?|足以|可以)覆盖"
        r"(?P<unproven_market_friction>往返(?:交易)?成本|"
        r"(?:双边|买卖|挂牌)(?:价差|点差)(?:以及|及|和|与)(?:适用|额外)?(?:交易)?费用)"
        + rf"[ \t]*(?:[。.!?！？][ \t]*)?{_CITATION_CHAIN}"
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*"
        r"(?:先)?卖出(?:后)?再(?:买回|回补)(?:还|仍)?(?:须|需)(?:跨越|覆盖)"
        r"(?:银行)?(?:双边挂牌|(?:双边|买卖)(?:价差|点差))(?:以及|及|和|与)(?:实际|适用|额外)?(?:交易)?费用[，,][ \t]*"
        r"(?:较早|历史|先前)(?:的)?(?:同款)?(?:产品)?(?:图表|日线|行情)(?:仍|也)?"
        r"(?:不能|无法)(?:证明|确认)(?:能(?:够)?|足以|可以)覆盖(?:这些|上述)(?P<unproven_chart_roundtrip_cost>成本)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*(?:但)?(?:(?:须|需)有证据(?:表明|显示|证明)"
        r"(?:后续|未来)(?:可用|可成交|的)?银行卖出价(?:能(?:够)?|可以)低于"
        r"(?:首场|首笔|首次)(?:实际)?卖出(?:的)?(?:净)?所得"
        r"|收益要求回补时(?:的)?银行卖出价低于首次卖出时(?:的)?银行买入价)[，,][ \t]*"
        r"(?:并|且)(?:足以)?覆盖(?:适用|额外)(?P<future_buyback_fee>(?:交易)?费用|手续费)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        _SENTENCE_CITATIONS + _PARAGRAPH_BREAK
        + r"(?P<unknown_valuation>账户)(?:估值|市值)(?:[、和与及](?:未实现盈亏|浮动盈亏|恢复时间))*"
        r"(?:均|都)?(?:未知|待核实|无法核实)[。.!?！？]"
    ),
    # An aside about the effect of not selling cannot take its value from
    # the previous paragraph's completed market citation.
    re.compile(
        _SENTENCE_CITATIONS + _PARAGRAPH_BREAK
        + r"(?P<loss>账面)损失不会(?:因为|因)不卖而消失(?=[，。,.])"
    ),
    re.compile(
        _SENTENCE_CITATIONS + _PARAGRAPH_BREAK
        + r"(?P<unknown_account>账户)(?:账本|记录)(?:确认|显示)(?:有|存在)(?:纸面)?(?:敞口|持仓)[，,]"
        r"(?:但|而)(?:当前)?市值(?:和|与|及)(?:未实现|浮动)盈亏(?:均)?(?:未知|无法核实|待核实)[。.!?！？]"
    ),
    re.compile(
        _SENTENCE_CITATIONS + _PARAGRAPH_BREAK
        + r"(?P<reported_paper_cash>资金)来自用户(?:提供|申报)的纸面现金[，,]"
        r"[ 	]*不代表真实可用资金(?:或|和)亏损预算[。.!?！？；;]"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*"
        r"不能把(?:归档|历史)(?:挂牌)?(?:点差|价差)当成(?:下一笔|下一场)(?:交易|入场)?"
        r"(?P<archived_spread_is_not_future_cost>成本)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[。.!?！？\r\n])[ \t]*末场是已完成挂牌[，,][ \t]*不是可成交报价[。.!?！？]"
        r"[ \t]*该场以(?:当场|同场)银行买入价为分母[，,][ \t]*"
        r"用卖出价减买入价再除以买入价[，,][ \t]*挂牌溢价为(?P<quoted_premium>\d+(?:\.\d+)?)[%％]"
        r"[，,][ \t]*未计额外(?P<market_last_completed_premium_excluded_fee>费用)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*"
        r"(?:也)?(?:仍)?(?:需|须)比较(?:银行)?买入侧(?:的)?修复(?:以及|及|和|与)入场"
        r"(?P<market_entry_comparison_cost>成本)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*(?:两者均)?以各路径判断时的(?:中间价|中点)为分母"
        r"[，,][ \t]*未计未知(?:额外)?(?P<market_matched_path_excluded_fee>费用)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
    re.compile(
        r"(?:\A|[，,；;。.!?！？\r\n])[ \t]*先卖(?:出)?可能(?:错过|失去)反弹[，,][ \t]*"
        r"或被迫以更高成本恢复(?P<market_hypothetical_reentry>仓位)"
        + _SENTENCE_CITATIONS
        + r"(?=[。.!?！？]|[ \t]*(?:\r?\n|\Z)|[ \t]+[^ \t\[\r\n])"
    ),
)


def _account_value_labels(text):
    text = mask_public_cash_fields(text)
    return [*_REFERENCE_FINANCIAL_LABEL.finditer(text), *_FEE_REFERENCE_LABEL.finditer(text),
            *_QUANTIFIED_FEE.finditer(text)]


def _posted_on(claimed, source):
    if '-' in claimed:
        return claimed == source.isoformat()

    def chinese_number(value):
        if value.isdecimal():
            return int(value)
        digits = {digit: i for i, digit in enumerate('一二三四五六七八九', 1)}
        tens, ten, units = value.partition('十')
        if ten and all(not part or part in digits for part in (tens, units)):
            return 10 * digits.get(tens, 1) + digits.get(units, 0)
        return digits.get(value)

    month, _, day = claimed.removesuffix('日').partition('月')
    return (chinese_number(month), chinese_number(day)) == (source.month, source.day)


# A terminal citation may annotate an observed relationship or an operand in a
# hypothetical calculation. Its scope is just that operand, never a second
# claim in the same memo. Independent review verifies the market conclusion.
_MARKET_OPERAND = re.compile(r"(?P<term>组合|现金|成本|(?:交易|赎回)?费用|手续费)" + _ATTACHED_MARKET_REFERENCES)
_SENTENCE_END = re.compile(r"[。！？!?\r\n]|(?<!\.)\.(?![\d.])")
_CLAIM_END = re.compile(r"[。！？!?，；;\r\n]|(?<!\d),(?!\d)|(?<!\.)\.(?![\d.])")
# Only movements of the two different sides of a public quote count as a
# price pattern. Never treat an owner's portfolio or charge as a quote side.
_QUOTE_RISE = r"上(?:涨|升|行|调|移|扬)|抬(?:升|高)|走(?:高|强)|回(?:升|暖)|改善|修复"
_QUOTE_FALL = r"下(?:跌|降|行|调|移|滑)|回(?:落|吐)|走(?:低|弱)"
_QUOTE_FLAT = r"持平|不(?:变|涨|动)|走平|维持不变|保持不变"
_QUOTE_MOVE = rf"(?:同步|继续|仍然|仍|保持)?(?:{_QUOTE_RISE}|{_QUOTE_FALL}|{_QUOTE_FLAT})"
_SIDE_NAME = r"买入|卖出|入场"
_SIDE_NOUN = r"(?:报价|牌价|价|侧)"
_QUOTE_PATTERN = re.compile(
    rf"(?P<first>{_SIDE_NAME}){_SIDE_NOUN}{_QUOTE_MOVE}(?:而|但是|但|且|同时|并|[、，,])"
    rf"(?:银行)?(?P<second>{_SIDE_NAME}){_SIDE_NOUN}{_QUOTE_MOVE}(?:(?:、|或){_QUOTE_MOVE})?的$"
)
_PRIVATE_PRICE_PATTERN = re.compile(r"账户|帐户|账本|投资组合|持仓|仓位|现金|资金|余额|金额|成本|费用|手续费|费率|盈亏")
_SPREAD = re.compile(r"点差|价差|差价|溢价")
_UNPRICED_CHARGE = re.compile(
    r"(?:另(?:行)?(?:计(?:入|算)?|核算)(?:尚?[未待]核实的?|未知的?)?"
    r"|另有(?:未知的?|尚未核(?:实|定)的?))$"
)
_PURE_AVERAGING_CONDITION = re.compile(
    r"(?:只有|仅当|若|如果)(?:实际)?(?:每克|每单位)?含费(?:买入价|买价|单价|入场价)"
    r"(?:仍|确实)?低于(?:该|原|现有|既有)?(?:账面|持仓)?均价[，,]?"
    r"(?:才(?:会|能|可)|方可)(?:摊低|拉低|降低)$"
)
# A bare conditional identity can cite a market report. A claim about the
# actual account's cost in the same paragraph needs its own evidence.
_PARAGRAPH_SEPARATOR = re.compile(_PARAGRAPH_BREAK)
_CURRENT_BOOK_COMPARISON = re.compile(
    r"(?:本次|当前|本笔|当笔|本场|最新|最近)[\u3400-\u9fff]{0,12}?"
    r"(?:卖出价|客户买入价|卖出挂牌|入场卖价)(?:仍|已|也|确实|明显|略)?(?:低于|高于|等于)"
    r"[\u3400-\u9fff]{0,10}?(?:均价|成本基准)"
)
_BUY_SIDE = re.compile(r"买入(?:侧|价)")
_SELL_SIDE = re.compile(r"卖出(?:侧|价)")
_REQUIREMENT = re.compile(r"(?:必须|需要|还需|还须|应当|仍需|应|须|需)")
_UNPROVEN = re.compile(r"(?:没有|尚无|无|缺乏|缺少)(?:充分|足够|确切)?证据(?:表明|显示|证明)")
_PERSONAL_OR_SETTLED = re.compile(r"账户|帐户|已付|已支付|已扣|已收|已成交|已结算|已实现|已覆盖|已承担|已产生|已经")
_PERCENT = re.compile(
    rf"(?<![\d.A-Za-z_+＋−–－±%％负正-])(?<!\d,)([±]?{_RATE_NUMBER})[ \t]*[%％]"
)
_PERCENT_SIGN = str.maketrans({"＋": "+", "正": "+", "−": "-", "–": "-", "－": "-", "负": "-"})


def _market_operand(text, term):
    """Classify the operand by the relation it participates in, without using its value as an account fact."""
    if term == "组合":
        quote = _QUOTE_PATTERN.search(text)
        return bool(quote and (quote["first"] == "买入") != (quote["second"] == "买入")
                    and not _PRIVATE_OWNER.search(text) and not _PRIVATE_PRICE_PATTERN.search(text)
                    and not _MONEY.search(text))
    if _PERSONAL_OR_SETTLED.search(text):
        return False
    if term == "现金":
        return bool(re.search(r"(?:买回|回补)(?:同等|相同)(?:克数|数量|敞口)才(?:有可能|可能)(?:节约|节省)$", text))
    if term == "成本":
        if _PURE_AVERAGING_CONDITION.fullmatch(text.strip()):
            return True
        return bool(_REQUIREMENT.search(text) and re.search(
            r"(?:比较|重比)[^，,；;]{0,24}(?:可卖价|买入价)[与和](?:含费)?入场$", text))
    if (_UNPRICED_CHARGE.search(text) and _BUY_SIDE.search(text)
            and _SPREAD.search(text) and _PERCENT.search(text)):
        return True
    if re.search(r"避免(?:立即|现在|当下)?(?:赎回|卖出|减仓)可能(?:会)?产生的?$", text):
        return True
    if re.search(r"(?:净差额?|净值差)(?:还|仍)?(?:须|需|应)(?:分别)?扣除(?:两端|两侧)?适用的?(?:每克)?$", text):
        return True
    # A public gross-to-net threshold compares both sides. The fee is an
    # unpriced term; a sentence asserting that costs have been covered does
    # not qualify. Match the modality in the same clause as the comparison.
    clause = re.split(r"[，,；;]", text)[-1]
    return bool(_BUY_SIDE.search(clause) and _SELL_SIDE.search(clause)
                and (_REQUIREMENT.search(clause) or _UNPROVEN.search(clause))
                and re.search(r"覆盖[^，,；;]{0,36}(?:额外|附加|适用|另计)(?:交易)?$", clause))


def _market_operand_links(text, citation_sources, bound_bank_premiums):
    links = set()
    sentence_starts = [0, *(m.end() for m in _SENTENCE_END.finditer(text))]
    for match in _MARKET_OPERAND.finditer(text):
        refs = list(re.finditer(_CITATION_TAG, match["refs"]))
        if any(citation_sources.get(ref[1]) != {"market"} for ref in refs):
            continue
        start = sentence_starts[bisect_right(sentence_starts, match.start()) - 1]
        statement = text[start:match.start()]
        if not _market_operand(statement, match["term"]):
            continue
        if match["term"] == "成本" and _PURE_AVERAGING_CONDITION.fullmatch(statement.strip()):
            paragraph = _PARAGRAPH_SEPARATOR.split(text[:match.start()])[-1]
            if _CURRENT_BOOK_COMPARISON.search(paragraph):
                continue
        # If the cost comparison quantifies a spread, verify the number
        # against the bid/ask formula in the very citations used here.
        if _SPREAD.search(statement):
            matches = list(_PERCENT.finditer(statement))
            # Every percent sign must belong to a whole numeric expression.
            # Do not accept a valid suffix of a malformed or joined figure.
            if (len(matches) != statement.count("%") + statement.count("％")
                    or any("±" in m[1] for m in matches)
                    or any(not statement[left.end():right.start()].strip() for left, right in zip(matches, matches[1:]))):
                continue
            claims = [m[1] for m in matches]
            if claims:
                reports = [bound_bank_premiums.get(ref[1]) for ref in refs]
                days = re.findall(r"\d{4}-\d\d-\d\d", statement)
                times = re.findall(r"(?<!\d)(\d\d:\d\d)(?!\d)", statement)
                premiums = set()
                for report in reports:
                    if report is None:
                        continue
                    value, at = report if isinstance(report, tuple) else (report, None)
                    if days and (at is None or any(at.strftime("%Y-%m-%d") != d for d in days)):
                        continue
                    if times and (not isinstance(at, datetime) or any(at.strftime("%H:%M") != t for t in times)):
                        continue
                    premiums.add(Decimal(value))
                if any(Decimal(pct.translate(_PERCENT_SIGN).replace(" ", "").replace("\t", "")) not in premiums
                       for pct in claims):
                    continue
        for label in _account_value_labels(match["term"]):
            span = (match.start("term") + label.start(), match.start("term") + label.end())
            links.update((span, match.start("refs") + ref.start(1)) for ref in refs)
    return links


def _qualitative_annotation_links(text, citation_sources, bound_bank_premiums, completed_premium_day):
    """Exempt specific report annotations linked to complete qualitative prose."""
    links = _market_operand_links(text, citation_sources, bound_bank_premiums)
    for pattern in _QUALITATIVE_CITATION_CONTEXTS:
        for match in pattern.finditer(text):
            refs = list(re.finditer(_CITATION_TAG, match["refs"]))
            if any(ref[1] not in citation_sources for ref in refs):
                continue
            label = next(name for name in match.groupdict()
                         if name not in {"refs", "quoted_premium", "quoted_posting_day"} and match[name])
            if label in {
                "market_buyback_fee", "market_rebound_entry_fee", "market_rebound_buyback_fee",
                "market_roundtrip_net_cost", "market_risk_exit_ignores_book_cost", "market_archived_entry_fee",
                "unpriced_additional_fee", "no_sale_market_value_change",
                "unproven_market_friction",
                "unproven_chart_roundtrip_cost",
                "future_buyback_fee",
                "deferred_entry_tradeoff_cost", "market_relative_book_average",
                "unchanged_exposure_fee",
                "archived_spread_is_not_future_cost",
                "market_entry_comparison_cost", "market_matched_path_excluded_fee",
                "market_hypothetical_reentry",
                "market_book_cost_effect", "market_failed_rebound_fee",
            } and any(citation_sources[ref[1]] != {"market"} for ref in refs):
                continue
            if label == "market_archived_entry_fee" and not any(
                bound_bank_premiums.get(ref[1]) == match["quoted_premium"] for ref in refs
            ):
                continue
            if label == "market_premium_excluded_fee" and any(
                    citation_sources[ref[1]] != {"market"}
                    or bound_bank_premiums.get(ref[1]) != match["quoted_premium"] for ref in refs):
                continue
            if label == "market_dated_premium_excluded_fee":
                reports = [bound_bank_premiums.get(ref[1]) for ref in refs]
                if any(citation_sources[ref[1]] != {"market"} or not isinstance(report, tuple)
                       or type(report[1]) is not date or report[0] != match["quoted_premium"] or not _posted_on(match["quoted_posting_day"], report[1])
                       for ref, report in zip(refs, reports, strict=True)):
                    continue
            if label == "market_last_completed_premium_excluded_fee":
                if completed_premium_day is None or any(
                    citation_sources[ref[1]] != {"market"}
                    or bound_bank_premiums.get(ref[1]) != (match["quoted_premium"], completed_premium_day)
                    for ref in refs
                ):
                    continue
            if label in {"conditional_reduction_fee", "conditional_reduction_charge"}:
                sources = [citation_sources[ref[1]] for ref in refs]
                if {"market"} not in sources or any(source not in ({"market"}, {"macro"}) for source in sources):
                    continue
            start, end = match.span(label)
            # A compound object can be matched by more than one account label,
            # such as 交易成本 and its suffix 成本. Other labels are still checked.
            spans = [(start + part.start(), end) for part in _account_value_labels(match[label])
                     if start + part.end() == end]
            reference_offsets = [match.start("refs") + ref.start(1) for ref in refs]
            links.update((span, offset) for span in spans for offset in reference_offsets)
    return links


def _account_citation_value(text, citation_sources, bound_bank_premiums, completed_premium_day=None):
    labels = _account_value_labels(text)
    caveat = _terminal_cost_caveat(text, citation_sources) if citation_sources else None
    qualitative_links = (_qualitative_annotation_links(text, citation_sources, bound_bank_premiums, completed_premium_day)
                         if citation_sources else set())
    for ident in sorted(set(citation_sources) | set(re.findall(_CITATION_TAG, text))):
        for reference in re.finditer(r'(?<![A-Za-z0-9_-])'+re.escape(ident)+r'(?![A-Za-z0-9_-])',text,re.I):
            for label in labels:
                if label.end()<=reference.start():between=text[label.end():reference.start()]
                elif reference.end()<=label.start():between=text[reference.end():label.start()]
                else:continue  # A financial word inside the ID is not an account assertion.
                if _value_link(between):
                    if (label.span(), reference.start()) in qualitative_links:
                        continue
                    if caveat and caveat[0] <= label.start() and label.end() == caveat[1] and reference.start() > label.end():
                        continue
                    start = min(label.start(), reference.start())
                    end = max(label.end(), reference.end())
                    previous = list(_CLAIM_END.finditer(text, 0, start))
                    following = _CLAIM_END.search(text, end)
                    return text[previous[-1].end() if previous else 0:following.end() if following else len(text)].strip()
    return None


def _value_link(text):
    """Consume one token at a time; overlapping words must not backtrack exponentially."""
    offset=0
    while offset<len(text):
        token=_VALUE_TOKEN.match(text,offset)
        if token is None:return False
        offset=token.end()
    return True


def _only_completed_premium_day(market_sources):
    """Resolve an undated 'last completed posting' against an unambiguous report."""
    market = market_sources.get("market") if isinstance(market_sources, dict) else None
    source = market.get("text") if isinstance(market, dict) else None
    if not isinstance(source, str):
        return None
    days = {match["date"] for line in source.splitlines()
            if (match := _BANK_DATED_ASK_PREMIUM_REPORT.fullmatch(line)) and not match["intraday"]}
    if len(days) == 1:
        try:
            return date.fromisoformat(days.pop())
        except ValueError:
            return None
    return None


def _market_price_reference_text(text, reference):
    """Recognize a supplied market mark, never a coincident account amount."""
    reference=reference or {}
    if (reference.get('status')!='qualified' or not number(reference.get('price')) or reference['price']<=0 or not reference.get('source_ref')
            or not reference.get('asof') or reference.get('scope')!='market_snapshot_not_position_quote'):
        return text
    if _ACCOUNT_METRIC.search(text) or _PNL_METRIC.search(text) or re.search(r'银行|账户|你的|我的|bank|account',text,re.I):
        return text
    aliases={'CNY':('CNY','人民币','元'),'USD':('USD','美元'),'AUD':('AUD','澳元'),
             'HKD':('HKD','港元'),'JPY':('JPY','日元'),'EUR':('EUR','欧元'),'GBP':('GBP','英镑')}
    currency=reference.get('currency');names=aliases.get(currency,(currency,))
    names=[re.escape(name) for name in names if isinstance(name,str)]
    if not names:return text
    marker=re.compile(r'(?:现价|市场价格|行情快照价格|current[ -]price|market[ -]price)\s*(?:约|为|是|about|=|:|：)?\s*$',re.I)
    pattern=re.compile(r'(?P<value>'+_NUMBER+r')\s*(?P<currency>'+('|'.join(names))+
        r')(?:(?:/|每)\s*(?P<unit>[A-Za-z_\u4e00-\u9fff]+))?(?!\s*(?:/|每))')
    def replace(match):
        if not marker.search(text[:match.start()]):return match.group(0)
        try:value=float(match['value'].replace(',',''))
        except ValueError:return match.group(0)
        # Only the original mark or its sealed, shared source display can
        # round-trip. This is not an arbitrary price-rounding tolerance.
        from openinvest.calc.timeframe_analysis import display_market_price
        literal=reference.get('display_price_literal')
        display_matches=(isinstance(literal,str) and literal==display_market_price(reference['price'])
                         and value==float(literal))
        if value<=0 or (value!=reference['price'] and not display_matches):return match.group(0)
        if match['unit'] and canonical_unit(match['unit'])!=canonical_unit(reference.get('unit')):return match.group(0)
        return 'MARKET_QUOTE_REFERENCE'
    return pattern.sub(replace,text)


_INTRADAY_MIN = re.compile(r"历史(?:样本)?(?:盘中|盘内|日内)(?:的)?最(?:低|小)(?:挂牌|报价|价|点)?|"
                           r"historical intraday (?:minimum|low)s?", re.I)
_MIN_UNAVAILABLE = re.compile(r"(?:未知|不明|未(?:知|提供|记录|核实)|不可(?:知|得)|"
                              r"(?:are|is) (?:unknown|unavailable|unverified))", re.I)


def _sampling_errors(text, path, session_minimum_ids):
    # A trailing group of references can support the two clauses of a single
    # assertion. Keep other sentences (and their statistical populations) separate.
    for match in _INTRADAY_MIN.finditer(text):
        previous = list(_SENTENCE_END.finditer(text, 0, match.start()))
        start = previous[-1].end() if previous else 0
        end_marker = _SENTENCE_END.search(text, match.end())
        end = end_marker.end() if end_marker else len(text)
        claim = text[start:end]
        clause = re.split(r"[，,；;。.!?！？]", text[match.end():end], maxsplit=1)[0]
        before = re.split(r"[，,；;。.!?！？]", text[start:match.start()])[-1]
        if (_MIN_UNAVAILABLE.search(clause)
                or re.search(r"(?:无法|不能|不足以|尚未)(?:得到|确认|判断|证明|推断|反映|知晓)?$|(?:未提供|未记录)$", before)
                or re.search(r"(?:若|如果|假如|whether|if)\s*$", before, re.I)):
            continue
        attached = re.match(r"(?:[ \t]*" + _CITATION_TAG + ")+", text[end:])
        refs = set(re.findall(_CITATION_TAG, claim + (attached.group() if attached else "")))
        implicated = sorted(refs & session_minimum_ids)
        if implicated:
            yield {"code": "market_citation_sampling_mismatch", "path": path, "claim_quote": claim.strip(),
                   "citation_ids": implicated, "sampled": "completed_session_close", "asserted": "intraday_minimum"}


def untyped_financial_statements(memo, fields=None, *, currencies=(), market_reference=None, market_sources=None, context_id=None):
    """Check every retained prose leaf; only schema-shaped slots are exempt.

    This is an output-format contract, not a claim that a natural-language
    parser can prove every possible sentence. Official amounts are backend
    calculations; original model bytes remain audit evidence.
    """
    from openinvest.core.committee.cio_parse import strict_cio_json, protocol_field,STRUCTURED_CIO_FIELDS
    fields=fields if isinstance(fields,dict) else {}
    structure=narrative_schema_errors(fields)
    structure.extend({'code':'invalid_protocol_json','path':name}
        for name in STRUCTURED_CIO_FIELDS if fields.get('_'+name+'_error'))
    exempt = {}
    bound_citation_sources = {}
    bound_bank_premiums = {}
    session_minimum_ids = set()
    def bind_citations(value,path):
        receipt=validate_market_citations(value,market_sources=market_sources,context_id=context_id)
        structure.extend(receipt['errors'])
        for item in receipt["citations"]:
            if item["dimensions"]["sampling_granularity"] == "completed_session_close":
                session_minimum_ids.add(item["citation_id"])
            exempt[f'{path}.{item["citation_index"]}.source_quote'] = item["source_quote"]
            bound_citation_sources.setdefault(item["citation_id"], set()).add(item["source_id"])
            if item["source_id"] == "market" and (
                    premium := _BANK_ASK_PREMIUM_REPORT.fullmatch(item["source_quote"])
                    or _BANK_BREAKEVEN_REPORT.fullmatch(item["source_quote"])):
                bound_bank_premiums[item["citation_id"]] = premium[1]
            elif item["source_id"] == "market" and (premium := _BANK_DATED_ASK_PREMIUM_REPORT.fullmatch(item["source_quote"])):
                ask, bid = Decimal(premium["ask"]), Decimal(premium["bid"])
                try:
                    day = (datetime.fromisoformat(premium["date"] + premium["intraday"]) if premium["intraday"]
                           else date.fromisoformat(premium["date"]))
                except ValueError:
                    continue
                if 0 < bid <= ask and f"{100 * (ask - bid) / bid:.3f}" == premium["premium"]:
                    bound_bank_premiums[item["citation_id"]] = (premium["premium"], day)
    if 'market_citations' in fields:bind_citations(fields['market_citations'],'fields.market_citations')
    fragments=list(proposal_text_fields(fields,'fields'))
    for line in str(memo or '').splitlines():
        matched=protocol_field(line)
        if matched:
            header,value=matched
            if header.endswith('_JSON'):
                name=header[:-5].lower()
                try:
                    parsed=strict_cio_json(value)
                    structure.extend(narrative_schema_errors({name:parsed}))
                    if name=='market_citations':bind_citations(parsed,'protocol.market_citations')
                    fragments.extend(proposal_text_fields(parsed,'protocol.'+name))
                    continue
                except (ValueError,TypeError):
                    error = {'code':'invalid_protocol_json','path':name}
                    if error not in structure:
                        structure.append(error)
            elif re.fullmatch(r'[A-Za-z_]+|N/A|null|[-+]?\d+(?:\.\d+)?',value):
                continue
        fragments.append(('memo',line))
    clauses=[(path,part.strip()) for path,text in fragments if exempt.get(path)!=text
             for part in re.split(r'[，；。！？;!?\n]|(?<!\d),(?!\d)|(?<!\d)\.(?!\d)',text) if part.strip()]
    clauses=[(path,_market_price_reference_text(text,market_reference)) for path,text in clauses]
    groups=[('memo',str(memo or '')),*_reference_groups(fields,'fields')]
    completed_premium_day = _only_completed_premium_day(market_sources)
    for path,text in groups:
        if path in exempt:
            continue
        claim = _account_citation_value(text, bound_citation_sources, bound_bank_premiums, completed_premium_day)
        if claim:
            structure.append({'code':'market_citation_account_reference_forbidden','path':path,
                              'claim_quote':claim,'reason':'market_report_reference_cannot_supply_an_account_value'})
        if session_minimum_ids:
            structure.extend(_sampling_errors(text, path, session_minimum_ids))
    native=[re.escape(c) for c in currencies if isinstance(c,str) and re.fullmatch('[A-Z]{3}',c)]
    native_money=(re.compile(r'(?:'+('|'.join(native))+r')\s*'+_NUMBER+r'|'+_NUMBER+r'\s*(?:'+('|'.join(native))+r')') if native else None)
    return structure+[{'code':'untyped_financial_narrative','path':path,'claim_sha256':hashlib.sha256(text.encode()).hexdigest(),
             'claim_quote':text,'reason':'financial_quantities_require_typed_source_or_backend_calculation'}
            for path,text in clauses if _MONEY.search(text) or _QUANTIFIED_FEE.search(text) or (native_money is not None and native_money.search(text))
            or any(_has_numeric_value(text[m.end():]) for m in _ACCOUNT_METRIC.finditer(text))
            or (_PNL_METRIC.search(text) and _has_numeric_value(text))]


BASES={'current_market_value':'quantity_times_current_mark','scenario_market_value':'quantity_times_scenario_mark',
       'mark_to_market_change':'scenario_mark_minus_current_mark','current_unrealized_pnl':'current_mark_minus_cost',
       'scenario_unrealized_pnl':'scenario_mark_minus_cost','realized_pnl_change':'assumed_no_trade_increment',
       'realized_pnl_total':'execution_history_required','maximum_drawdown':'price_path_required'}


def validate_scenarios(position, requests, *, memo='', context_id=None, fields=None, market_reference=None,
                       market_sources=None, analysis_as_of=None):
    market_reference = visible_market_reference(market_reference, analysis_as_of)
    supplied=position if isinstance(position,dict) else {}
    currencies=[(supplied.get('quote') or {}).get('currency'),(supplied.get('cost') or {}).get('currency')]
    errors=untyped_financial_statements(memo,{**(fields or {}),'scenario_analysis':requests},currencies=currencies,
        market_reference=market_reference,market_sources=market_sources,context_id=context_id);results=[]
    if (fields or {}).get('reassessment_plan') is not None and supplied.get('symbol') != 'BOT-CNY-GOLD':
        errors.append({'code':'proposal_schema_invalid','path':'reassessment_plan.native_symbol'})
    citations=(fields or {}).get('market_citations',[])
    if 'market_citations' not in (fields or {}):
        # Primitive callers can provide the same text protocol as Coordinator.
        # Never make an unparsed/duplicate collection displayable.
        from openinvest.core.committee.cio_parse import protocol_field
        lines = [field[1] for line in str(memo).splitlines()
                 if (field := protocol_field(line)) and field[0] == 'MARKET_CITATIONS_JSON']
        if len(lines)>1:citations={'duplicate_protocol':True}
        elif lines:
            from openinvest.core.committee.cio_parse import strict_cio_json
            try:citations=strict_cio_json(lines[0].removesuffix('**').strip())
            except ValueError:citations={'parse_error':True}
    citation_validation=validate_market_citations(citations,market_sources=market_sources,context_id=context_id)
    for error in citation_validation['errors']:
        if error not in errors:errors.append(error)
    if (fields or {}).get('_duplicate_protocol_fields'):
        errors.append({'code':'duplicate_protocol_fields','fields':fields['_duplicate_protocol_fields']})
    if (fields or {}).get('_unrecognized_json_fields'):
        errors.append({'code':'unrecognized_cio_json_fields','fields':sorted(fields['_unrecognized_json_fields'])})
    presentation=str(memo).replace('**','')
    for line in presentation.splitlines():
        if LEGACY_STRESS.search(line) and line.split(':',1)[-1].strip().lower() not in {'n/a','unknown','null','未知','未提供'}:
            errors.append({'code':'untyped_financial_statement','reason':'legacy_stress_loss_prose_is_not_a_verified_amount'})
            break
    if requests is None:requests=[]
    if not isinstance(requests,list):
        errors.append({'code':'scenario_schema_invalid'});requests=[]
    position=supplied;expected_ref=position.get('position_ref')
    if position and expected_ref!=digest({k:v for k,v in position.items() if k!='position_ref'}):
        errors.append({'code':'position_snapshot_binding_invalid'});position={};expected_ref=None
    from openinvest.services.position_facts import position_inputs_at
    position = position_inputs_at(position, analysis_as_of)
    errors.extend(unsupported_account_claims(memo, fields or {}, position))
    seen=set()
    for request in requests:
        if not isinstance(request,dict):errors.append({'code':'scenario_schema_invalid'});continue
        ident=request.get('scenario_id');row_errors=[]
        if set(request)-{'scenario_id','position_ref','context_ref','target_price','currency','unit','assumption','reason','claimed_metrics'}:
            row_errors.append('scenario_unknown_field')
        errors.extend(untyped_financial_statements(request.get('reason',''),currencies=currencies))
        if not isinstance(ident,str) or not ident.strip() or ident in seen:
            row_errors.append('scenario_id_invalid_or_duplicate')
        else:seen.add(ident)
        if not expected_ref or request.get('position_ref')!=expected_ref:row_errors.append('scenario_position_binding_invalid')
        if request.get('context_ref') is not None and request['context_ref']!=context_id:row_errors.append('scenario_context_binding_invalid')
        if request.get('assumption')!='no_trade':row_errors.append('unsupported_scenario_assumption')
        target=request.get('target_price');currency=request.get('currency');unit=request.get('unit')
        if isinstance(unit,str) and '/' in unit:
            prefix,denominator=unit.split('/',1)
            if prefix!=currency:row_errors.append('scenario_unit_currency_prefix_mismatch')
            unit=denominator
        if not number(target) or target<0:row_errors.append('scenario_target_price_invalid')
        quote=position.get('quote') or {};quantity=position.get('quantity') or {}
        if not isinstance(currency,str) or not re.fullmatch('[A-Z]{3}',currency):row_errors.append('scenario_currency_invalid')
        if canonical_unit(unit) is None:row_errors.append('scenario_unit_invalid')
        if quote.get('currency') and currency!=quote['currency']:row_errors.append('scenario_currency_mismatch')
        if ((quote.get('unit') and canonical_unit(unit)!=canonical_unit(quote['unit'])) or (quantity.get('unit') and canonical_unit(unit)!=canonical_unit(quantity['unit']))):
            row_errors.append('scenario_unit_mismatch')
        if row_errors:
            errors.extend({'code':code,'scenario_id':ident} for code in row_errors);continue
        unit=quote.get('unit') or unit
        result=no_trade_price_scenario(position,target,currency,unit)
        result.update(scenario_id=ident,position_ref=expected_ref,context_ref=context_id,
                      model_reason=request.get('reason') or '')
        claims=request.get('claimed_metrics',[])
        if not isinstance(claims,list):errors.append({'code':'scenario_claims_invalid','scenario_id':ident});claims=[]
        for claim in claims:
            if not isinstance(claim,dict):errors.append({'code':'scenario_claim_invalid','scenario_id':ident});continue
            if set(claim)-{'metric','value','basis','currency'}:
                errors.append({'code':'scenario_claim_unknown_field','scenario_id':ident})
            metric=claim.get('metric');expected=result['metrics'].get(metric)
            reason=None
            if expected is None:reason='scenario_metric_unknown'
            elif claim.get('basis')!=expected['basis']:reason='scenario_metric_basis_mismatch'
            elif claim.get('currency')!=currency:reason='scenario_metric_currency_mismatch'
            elif expected['value'] is None:
                if claim.get('value') is not None:reason='scenario_unknown_metric_claimed_as_known'
            elif (not number(claim.get('value')) or not math.isclose(claim['value'],expected['value'],rel_tol=1e-9,abs_tol=.005)):
                # Half a native cent is a rounding check, never a market rule.
                reason='scenario_amount_mismatch'
            if reason:errors.append({'code':reason,'scenario_id':ident,'metric':metric})
        results.append(result)
    return {'schema':'openinvest.scenario_validation.v1','status':'invalid' if errors else 'not_requested' if not requests else 'evaluated',
            'position_ref':expected_ref,'results':results,'errors':errors,'market_citation_validation':citation_validation,
            'memo_sha256':hashlib.sha256(str(memo).encode()).hexdigest(),
            'source_validity_changed':False,'trading_or_learning_permission_granted':False}


def apply_scenario_validation(verdict, validation):
    verdict['scenario_validation']=validation
    if not validation['errors']:return
    verdict.setdefault('raw_market_verdict',(verdict.get('_raw_proposal') or {}).get('verdict',verdict.get('verdict')))
    verdict.setdefault('_original_alloc',verdict.get('alloc_cny'))
    verdict['alloc_cny']=0
    if verdict.get('decision_status')!='DATA_UNTRUSTED':
        verdict.update(decision_status='REVIEW_REQUIRED',qualification_reason='financial_scenario_invalid')


def render_scenarios(validation):
    rows=validation.get('results') or []
    if not rows:return ''
    lines=['\n\n### 场景金额（后端复算，原生币种）',
           '固定数量、不交易的假设；不含费用、分红或汇率变化。金额未知时不填零。']
    for row in rows:
        def amount(name):
            value=row['metrics'][name]['value']
            return '未知' if value is None else (f"{value:+.6g} {row['currency']}" if 0<abs(value)<.005 else f"{value:+.2f} {row['currency']}")
        lines.extend([f"- 目标价 {row['target_price']:g} {row['currency']}/{row['unit']}；报价时点 {row.get('quote_asof') or '未知'}",
                      f"  相对当前市值变化：{amount('mark_to_market_change')}；场景未实现盈亏：{amount('scenario_unrealized_pnl')}。",
                      '  不交易时的已实现盈亏增量为 0；历史累计已实现盈亏未知。'])
    lines.append('上述为价位假设，不是最大回撤、损失上限、发生概率或交易指令。')
    return '\n'.join(lines)


def proposed_scenarios(verdict):
    if verdict.get('_scenario_analysis_error'):
        return {'parse_error':verdict['_scenario_analysis_error']}
    return verdict.get('scenario_analysis')


def decision_display_memo(verdict, original, validation):
    """Display checked amounts; keep unqualified model prose only in evidence."""
    from openinvest.core.decision_evidence import advice_qualified, review_plan_parent_qualified
    from openinvest.capabilities.committee.i18n import bilingual
    from openinvest.core.holder_direction import display_text

    direction = verdict.get('verdict')
    if (verdict.get('decision_status') == 'REVIEW_REQUIRED'
            and direction in ('BUY', 'ACCUMULATE', 'TRIM', 'SELL')
            and review_plan_parent_qualified(verdict, 'reassessment')):
        pending = bilingual(
            f"[REASSESSMENT_PENDING] 方向初判为 {direction}。等待下一笔已核双边报价复核。当前不提供可执行金额。",
            f"[REASSESSMENT_PENDING] Provisional direction is {direction}. Review awaits the next verified "
            "two-sided bank quotation. No executable amount is available.",
        )
        return pending + render_scenarios(validation) + render_market_citations(validation)

    direction_text = display_text(verdict)
    if direction_text:
        return direction_text
    if advice_qualified(verdict):
        from openinvest.core.committee.cio_parse import single_invest_cap_note
        note=single_invest_cap_note(verdict)
        if note and note not in original:original+='\n\n⚠️ '+note
        return original+render_scenarios(validation)+render_market_citations(validation)
    status=verdict.get('decision_status','REVIEW_REQUIRED')
    raw=(verdict.get('_raw_proposal') or {}).get('verdict') or verdict.get('raw_market_verdict')
    if raw not in {'BUY','ACCUMULATE','HOLD','TRIM','SELL'}:raw='UNCLEAR'
    text=bilingual(
        f"[QUALITY_ALERT] {status}：当前没有已核验的执行建议。原始市场判断：{raw}（未通过完整资格核验）。\n"
        "执行金额为零；未核验的财务数字不进入正式报告，完整原文已封存供审计。",
        f"[QUALITY_ALERT] {status}: no qualified executable advice. Original market proposal: {raw} (unqualified).\n"
        "Executable allocation is zero. Unchecked financial prose is withheld from the report; original bytes remain in audit evidence.")
    return text+(render_scenarios(validation)+render_market_citations(validation) if status!='DATA_UNTRUSTED' else '')
