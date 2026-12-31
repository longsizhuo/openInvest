"""Read-only, quotation-backed guidance for a holder when execution size is unknown."""
from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal

from openinvest.core.evidence_eligibility import digest


DIRECTIONS = {'BUY', 'ACCUMULATE', 'HOLD', 'TRIM', 'SELL'}
FORMAT = 'openinvest.holder_direction.v1'
_DISPLAY_FIELDS = {'schema', 'scope', 'direction', 'support', 'counterevidence', 'context_id',
                   'trade_authorized', 'market_valid_until'}
_ENTRY_ACTIONS = {'BUY', 'ACCUMULATE'}
ENTRY_QUOTE_CONDITION = 'at_or_below_observed_ask'


def entry_quote_condition_declared(verdict):
    # Even an invalid or old declaration must not become unconditional advice.
    raw = verdict.get('_raw_proposal')
    original = raw.get('holder_direction') if isinstance(raw, dict) else None
    return any(isinstance(selected, dict) and 'entry_quote_condition' in selected
               for selected in (verdict.get('holder_direction'), original))


def native_entry_quote_condition(posting, reference, *, cutoff):
    """Use a bound public bank ask as an advice condition, never a fill."""
    from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL
    from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

    if not isinstance(posting, dict) or not isinstance(reference, dict):
        return None
    bid, ask = posting.get('bid'), posting.get('ask')
    observed = utc_time(posting.get('observed_at'))
    received = utc_time(posting.get('received_at'))
    cutoff = utc_time(cutoff)
    if (posting.get('source_id') != _BANK_GOLD_SOURCE or posting.get('symbol') != _BANK_GOLD_SYMBOL
            or posting.get('origin') != 'live' or posting.get('currency') != 'CNY' or posting.get('unit') != 'g'
            or not isinstance(posting.get('snapshot_sha256'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', posting['snapshot_sha256'])
            or type(bid) not in (int, float) or type(ask) not in (int, float)
            or not 0 < bid <= ask < float('inf') or observed is None or received is None or cutoff is None
            or not observed <= received <= cutoff
            or reference.get('source_ref') != 'market_reference:' + digest(posting)
            or reference.get('status') != 'qualified' or reference.get('freshness') != 'observed_quote'
            or reference.get('is_fresh') is not True or reference.get('price_basis') != 'native_bank_bid_ask_midpoint'
            or reference.get('scope') != 'market_snapshot_not_position_quote'
            or reference.get('asof') != posting.get('observed_at')
            or reference.get('currency') != 'CNY' or reference.get('unit') != 'g'):
        return None
    try:
        if cutoff >= native_bank_posting_deadline(observed):
            return None
    except ValueError:
        return None
    return {'kind': ENTRY_QUOTE_CONDITION, 'ask': ask, 'currency': 'CNY', 'unit': 'g',
            'posting_ref': reference['source_ref']}


def _holder_scope(health):
    # A simulation stays conditional even when it supplies a complete paper ledger.
    if health.get('hypothetical_holder') is True:
        return 'hypothetical_holder'
    position = health.get('position_facts') or {}
    if position:
        from openinvest.services.position_facts import SCHEMA
        account = health.get('ledger_evidence') or {}
        symbol = health.get('target_symbol')
        quantity = position.get('quantity') or {}
        fingerprint = account.get('content_sha256')
        if (position.get('schema') == SCHEMA and symbol and position.get('symbol') == symbol
                and position.get('position_ref') == digest({k:v for k,v in position.items() if k != 'position_ref'})
                and isinstance(fingerprint, str) and re.fullmatch('[a-f0-9]{64}', fingerprint)
                and quantity.get('status') == 'qualified'
                and quantity.get('source_ref') == f'ledger:{fingerprint}:holdings:{symbol}:current_quantity'
                and type(quantity.get('value')) in (int, float)):
            return 'confirmed_holder' if quantity['value'] > 0 else None
    return None


def qualify_holder_direction(verdict, health):
    """Evaluate before the account-size gate. No old/missing review is promoted."""
    direction = verdict.get('verdict')
    scope = _holder_scope(health)
    if not scope or direction not in DIRECTIONS or health.get('has_df') is not True:
        return None
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    expires_at = None
    ref = None
    cutoff = None
    if scope == 'confirmed_holder':
        from openinvest.utils.market_observation import (
            DEFAULT_QUOTE_MAX_AGE, native_bank_posting_deadline, observation_now, utc_time,
        )
        ref = health.get('market_reference') or {}
        observed = utc_time(ref.get('asof'))
        cutoff = utc_time(health.get('prepared_at')) or observation_now()
        if (ref.get('status')!='qualified' or ref.get('scope')!='market_snapshot_not_position_quote'
                or not isinstance(ref.get('source_ref'),str) or not ref['source_ref'].startswith('market_reference:')
                or observed is None or cutoff < observed):
            return None
        if ref.get('freshness')=='observed_quote':
            if (health.get('target_symbol') or '').upper() == _BANK_GOLD_SYMBOL:
                try:
                    expires_at = native_bank_posting_deadline(observed)
                except ValueError:
                    return None
                if cutoff >= expires_at:
                    return None
            else:
                expires_at=observed+DEFAULT_QUOTE_MAX_AGE
        elif ref.get('freshness')=='completed_session_reference':
            expires_at=observed+timedelta(days=1)  # Daily reference, no new intraday quote implied.
        if expires_at is None or cutoff>expires_at:
            return None
    evidence = verdict.get('holder_direction')
    required = {'basis', 'support_citation', 'counter_citation'}
    if not isinstance(evidence, dict) or set(evidence) not in (required, required | {'entry_quote_condition'}):
        return None
    from openinvest.services.position_facts import (
        BANK_ENTRY_COST_BASIS, BANK_ENTRY_COST_CONDITION, bank_cost_balances_confirmed, qualified_bank_entry_cost,
    )
    basis = evidence['basis']
    raw_direction = (verdict.get('_raw_proposal') or {}).get('verdict')
    position = health.get('position_facts') or {}
    symbol = health.get('target_symbol')
    declares_quote_condition = entry_quote_condition_declared(verdict)
    defense_buy_reduction = (
        verdict.get('_defense_downgrade') == 'buy_to_accumulate'
        and verdict.get('constraint_reason') == 'defense_buy_to_accumulate'
        and verdict.get('decision_status') == 'CONSTRAINED'
    )
    bank_quote_condition = None
    if symbol == _BANK_GOLD_SYMBOL and scope == 'confirmed_holder' and (declares_quote_condition or defense_buy_reduction):
        bank_quote_condition = native_entry_quote_condition(health.get('native_bank_quote'), ref, cutoff=cutoff)
    # A backend cut to an allowed smaller batch preserves the reviewed growth direction.
    # A blocked tranche or a change to the opposite side never inherits that review.
    smaller_gold_addition = (
        raw_direction == verdict.get('_original_verdict') == 'BUY' and direction == 'ACCUMULATE'
        and scope == 'confirmed_holder'
        and (position.get('quantity') or {}).get('unit') == 'g' and (position.get('quote') or {}).get('status') == 'unknown'
        and (
            (symbol == 'GC=F' and basis == 'market_only_for_holder'
             and (defense_buy_reduction or (verdict.get('_defense_dca') == 'tranche'
                  and type(verdict.get('_defense_dca_tranche_idx')) is int
                  and verdict['_defense_dca_tranche_idx'] > 0)))
            or (symbol == _BANK_GOLD_SYMBOL and defense_buy_reduction and bank_quote_condition is not None)
        )
    )
    if basis not in ('market_only_for_holder', BANK_ENTRY_COST_BASIS) or (raw_direction != direction and not smaller_gold_addition):
        return None
    entry_quote_condition = None
    if declares_quote_condition:
        if (direction not in _ENTRY_ACTIONS or evidence.get('entry_quote_condition') != ENTRY_QUOTE_CONDITION
                or scope != 'confirmed_holder' or symbol != _BANK_GOLD_SYMBOL):
            return None
        entry_quote_condition = bank_quote_condition
        if entry_quote_condition is None:
            return None
    if basis == BANK_ENTRY_COST_BASIS:
        from openinvest.utils.portfolio_summary import holding_source_grade

        account = health.get('ledger_evidence') or {}
        grade = holding_source_grade(account, health.get('target_symbol'))
        expected_cost = f"ledger:{account.get('content_sha256')}:holdings:{health.get('target_symbol')}:cost_basis"
        if (scope != 'confirmed_holder' or direction not in ('BUY', 'ACCUMULATE')
                or position.get('ledger_domain') != account.get('ledger_domain')
                or not bank_cost_balances_confirmed(grade)
                or (position.get('cost') or {}).get('source_ref') != expected_cost
                or not qualified_bank_entry_cost(position, health.get('market_reference') or {})):
            return None
    if direction in ('TRIM','SELL') and verdict.get('exit_intent') not in ('risk_reduction','thesis_invalidated'):
        return None
    review = verdict.get('reasoning_review') or {}
    from openinvest.core.committee.reasoning_quality import POLICY
    checks = review.get('checks') or {}
    if (review.get('policy') != POLICY or review.get('status') != 'passed' or review.get('issues')
            or not all(checks.get(k) == 'passed' for k in ('source_attribution','constraint_authority','internal_consistency'))
            or verdict.get('decision_status','READY') not in ('READY','CONSTRAINED')
            or health.get('input_errors') or health.get('model_output_errors') or health.get('worker_unavailable')):
        return None
    if basis == BANK_ENTRY_COST_BASIS and not all(checks.get(k) == 'passed' for k in ('arithmetic', 'time_and_units')):
        return None
    validation = verdict.get('scenario_validation') or {}
    catalog = validation.get('market_citation_validation') or {}
    context_id = health.get('context_id')
    if (validation.get('errors') or validation.get('status') not in ('not_requested','evaluated')
            or catalog.get('status') != 'bound' or not context_id or catalog.get('context_ref') != context_id or catalog.get('errors')):
        return None
    citations = {row['citation_id']:row for row in catalog.get('citations', [])}
    refs = [evidence['support_citation'], evidence['counter_citation']]
    if any(not isinstance(ref,str) or ref not in citations for ref in refs) or refs[0] == refs[1]:
        return None
    quotes = [citations[ref].get('source_quote') for ref in refs]
    if any(citations[ref].get('context_ref') != context_id for ref in refs) or any(
        not isinstance(quote,str) or not quote.strip() or len(quote)>800 for quote in quotes
    ):
        return None
    if quotes[0].strip() == quotes[1].strip():
        return None
    display = {'schema':FORMAT,'scope':scope,'direction':direction,'support':quotes[0],
            'counterevidence':quotes[1],'context_id':context_id,'trade_authorized':False,
            'market_valid_until':expires_at.isoformat() if expires_at else None}
    if basis == BANK_ENTRY_COST_BASIS:
        display['entry_cost_condition'] = BANK_ENTRY_COST_CONDITION
    if entry_quote_condition:
        display['entry_quote_condition'] = entry_quote_condition
    return display


def direction_projection(verdict, *, personal_only=False):
    """Return a validated allowlist; do not expose raw model amounts or memos."""
    p = verdict.get('holder_direction_display')
    if (not isinstance(p,dict) or not _DISPLAY_FIELDS <= p.keys()
            or p.keys() - (_DISPLAY_FIELDS | {'entry_cost_condition', 'entry_quote_condition'})
            or not all(isinstance(p.get(k),str) and p[k].strip() for k in ('support','counterevidence','context_id'))
            or p.get('schema') != FORMAT or p.get('direction') not in DIRECTIONS
            or p.get('direction') != verdict.get('verdict') or p.get('trade_authorized') is not False
            or p.get('scope') not in ('confirmed_holder','hypothetical_holder')
            or (personal_only and p['scope'] != 'confirmed_holder')
            or verdict.get('decision_status') != 'REVIEW_REQUIRED' or verdict.get('alloc_cny') != 0
            or not verdict.get('account_execution_unverified')
            or verdict.get('qualification_reason') != 'account_execution_only'
            or (verdict.get('reasoning_review') or {}).get('status') != 'passed'):
        return None
    from openinvest.services.position_facts import BANK_ENTRY_COST_BASIS, BANK_ENTRY_COST_CONDITION
    evidence = verdict.get('holder_direction') or {}
    basis = evidence.get('basis')
    if basis == BANK_ENTRY_COST_BASIS or 'entry_cost_condition' in p:
        if (basis != BANK_ENTRY_COST_BASIS or p.get('entry_cost_condition') != BANK_ENTRY_COST_CONDITION
                or p['direction'] not in ('BUY', 'ACCUMULATE') or p['scope'] != 'confirmed_holder'):
            return None
    if entry_quote_condition_declared(verdict) or 'entry_quote_condition' in p:
        condition = p.get('entry_quote_condition')
        if (evidence.get('entry_quote_condition') != ENTRY_QUOTE_CONDITION or p['direction'] not in _ENTRY_ACTIONS
                or p['scope'] != 'confirmed_holder' or not isinstance(condition, dict)
                or set(condition) != {'kind', 'ask', 'currency', 'unit', 'posting_ref'}
                or condition['kind'] != ENTRY_QUOTE_CONDITION or condition['currency'] != 'CNY'
                or condition['unit'] != 'g' or type(condition['ask']) not in (int, float)
                or not 0 < condition['ask'] < float('inf')
                or not isinstance(condition['posting_ref'], str)
                or not re.fullmatch(r'market_reference:[a-f0-9]{64}', condition['posting_ref'])):
            return None
    return dict(p)


def display_text(verdict):
    p = direction_projection(verdict)
    if not p:
        return ''
    from openinvest.capabilities.committee.i18n import bilingual
    actions = {'BUY':'增加敞口','ACCUMULATE':'分批加仓','HOLD':'继续持有','TRIM':'部分减仓','SELL':'退出敞口'}
    label = '若已持有' if p['scope']=='hypothetical_holder' else '已有持仓'
    en = 'For a hypothetical holder' if p['scope']=='hypothetical_holder' else 'For the confirmed holding'
    # Raw quotes are data. Escape Markdown active formatting on every output surface.
    def literal(s):
        return re.sub(r'([\\`*_{}\[\]()<>#!|~])',r'\\\1',' '.join(s.split()))
    detail, counter = literal(p['support']), literal(p['counterevidence'])
    condition_zh = '\n条件为实际买入价加额外费用后的每克成本低于已核均价。' if 'entry_cost_condition' in p else ''
    condition_en = '\nThe actual all-in entry cost per gram must be below the recorded book cost.' if 'entry_cost_condition' in p else ''
    if 'entry_quote_condition' in p:
        cap = format(Decimal(str(p['entry_quote_condition']['ask'])), 'f')
        condition_zh += f"\n首个可用银行卖出价须不高于 ¥{cap}/克，额外费用待核。"
        condition_en += f"\nThe first available bank ask must be no higher than {cap} CNY/g. Additional fees are unverified."
    qualifier = '满足以下条件时' if 'entry_quote_condition' in p else '满足成本条件时' if condition_zh else ''
    lead_zh = f"{label}，{qualifier}建议{actions[p['direction']]}。"
    lead_en = f"{en}: conditional {p['direction']}." if condition_en else f"{en}: {p['direction']}."
    return bilingual(f"{lead_zh}{condition_zh}\n依据：{detail}\n反证：{counter}\n执行数量待核。",
                     f"{lead_en}{condition_en}\nSupporting evidence: {detail}\nCounterevidence: {counter}\nExecution size is unverified.")


def public_verdict(verdict, *, current=True):
    """Use the projection instead of the entire trace on user-facing endpoints."""
    from openinvest.core.decision_evidence import context_rejection_reason

    projection = direction_projection(verdict)
    status = verdict.get('decision_status')
    context_reason = context_rejection_reason(verdict)
    condition_unqualified = not projection and entry_quote_condition_declared(verdict)
    if context_reason or not current or (not projection and status in ('REVIEW_REQUIRED','DATA_UNTRUSTED')) or condition_unqualified:
        if not context_reason and (status not in ('REVIEW_REQUIRED', 'DATA_UNTRUSTED') or not current):
            status = 'REVIEW_REQUIRED'
        if context_reason:
            reason = context_reason
        elif condition_unqualified and verdict.get('verdict') not in _ENTRY_ACTIONS:
            reason = 'entry_quote_condition_invalid_for_direction'
        elif current:
            reason = verdict.get('qualification_reason', 'review_required')
        else:
            reason = 'superseded_or_stale'
        return {'verdict':'UNCLEAR','decision_status':status,
                'current_advice_valid':False,'trade_authorized':False,'alloc_cny':0,
                'qualification_reason':reason,
                'holder_direction_display':None,'cio_memo':''}
    if not projection:
        return verdict
    if verdict.get('jd_gold_quote_valid_until') and projection['market_valid_until']:
        from openinvest.utils.market_observation import utc_time

        market_expiry = utc_time(projection['market_valid_until'])
        jd_expiry = utc_time(verdict['jd_gold_quote_valid_until'])
        if market_expiry is not None and jd_expiry is not None:
            projection['market_valid_until'] = min(market_expiry, jd_expiry).isoformat()
    return {'verdict': verdict['verdict'],
            'decision_status': 'REVIEW_REQUIRED', 'alloc_cny': 0,
            'current_advice_valid': False,'trade_authorized': False,
            'qualification_reason': 'account_execution_only',
            'holder_direction_display': projection,
            'cio_memo': display_text(verdict)}



def current_public_verdict(root, symbol, verdict):
    """Fresh results can already be superseded by a concurrent, newer analysis."""
    if verdict.get('decision_id') and (direction_projection(verdict) or verdict.get('decision_status') in ('READY','CONSTRAINED')):
        from openinvest.core.decision_evidence import current_decision
        return public_verdict(verdict,current=current_decision(root,verdict,symbol,purpose='display'))
    return public_verdict(verdict)
