"""Bind typed position inputs to supplied account and market observations.

This module never fetches prices, reads an account, or infers a balance from
prose. Qualification describes individual supplied fields, not permission to
trade, learn, or treat a reference proxy as a native account quotation.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from decimal import Decimal

from openinvest.core.evidence_eligibility import digest
from openinvest.calc.position_scenarios import canonical_unit as _unit, number


SCHEMA = 'openinvest.position_facts.v1'
BANK_ENTRY_COST_BASIS = 'bank_entry_cost'
BANK_ENTRY_COST_CONDITION = 'all_in_entry_cost_below_book_cost'


def _number(value, *, positive=False):
    if isinstance(value, bool) or value is None or value == '':
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and (value > 0 if positive else value >= 0) else None


def _currency(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z]{3}', value) and value not in {'GBX', 'ZAC', 'ILA'} else None


def _native_quote(symbol, frame, current_price, holding):
    """Use only the latest price actually observed in this supplied frame."""
    from openinvest.services.symbol_map import canonical_symbol
    from openinvest.utils.market_observation import frame_observation
    from openinvest.utils.quotes import _native_contract, _fx_contract
    unknown = {'price': None, 'currency': None, 'unit': None, 'asof': None,
               'status': 'unknown', 'source_ref': None, 'price_basis': None}
    if frame is None or frame.empty or 'Close' not in frame:
        return unknown
    price = _number(frame['Close'].iloc[-1], positive=True)
    supplied = _number(current_price, positive=True)
    if price is None or supplied is None or supplied != price:
        return unknown
    source = frame_observation(frame)
    asof = source.get('quote_asof')
    if (source.get('quote_fresh') is not True or source.get('latest_price_observed') is not True
            or not asof
            or not source.get('symbol') or canonical_symbol(source['symbol']) != canonical_symbol(symbol)):
        return unknown
    try:
        import pandas as pd
        if not source.get('bar_asof') or pd.Timestamp(source['bar_asof']) != pd.Timestamp(frame.index[-1]):
            return unknown
    except (TypeError, ValueError):
        return unknown
    if holding:
        if (canonical_symbol(holding.get('native_instrument') or symbol) != canonical_symbol(symbol)
                or canonical_symbol(holding.get('yfinance_proxy') or symbol) != canonical_symbol(symbol)):
            return unknown
    contract = _native_contract(source, symbol)
    fx = _fx_contract(symbol)
    if fx is not None:
        base, currency = fx
        if _currency(source.get('currency')) != currency:
            return unknown
        if any(source.get(key) and canonical_symbol(source[key]) != canonical_symbol(symbol)
               for key in ('symbol', 'provider_symbol')):
            return unknown
        contract = (currency, base, {base})
    if contract is None:
        return unknown
    currency, unit, _ = contract
    unit = _unit(unit)
    if _currency(currency) is None or unit is None:
        return unknown
    # A bank-gold gram balance cannot borrow a futures USD/oz mark, even
    # though both happen to use the runtime's GC=F booking symbol.
    declared = _unit(holding.get('unit_label')) if holding else None
    if declared is not None and declared != unit:
        return unknown
    try:
        reference = 'market_observation:' + digest({'symbol': symbol, 'price': price,
            'bar': str(frame.index[-1]), 'source_observation': source})
    except (TypeError, ValueError):
        return unknown
    return {'price': price, 'currency': currency, 'unit': unit, 'asof': asof, 'visible_at': source.get('received_at'),
            'status': 'qualified', 'source_ref': reference, 'price_basis': source.get('price_basis')}


def bank_entry_cost_from_posting(facts, posting, reference):
    """Compare a public buy-side price with a held, source-qualified book basis."""
    from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL

    if facts['symbol'] != _BANK_GOLD_SYMBOL:
        return None
    if (not isinstance(posting, dict) or posting.get('source_id') != _BANK_GOLD_SOURCE
            or posting.get('origin') != 'live' or posting.get('symbol') != _BANK_GOLD_SYMBOL
            or posting.get('currency') != 'CNY' or posting.get('unit') != 'g'
            or reference.get('source_ref') != 'market_reference:' + digest(posting)):
        return None
    bid = _number(posting.get('bid'), positive=True)
    ask = _number(posting.get('ask'), positive=True)
    cost = _number(facts['cost'].get('value'), positive=True)
    if bid is None or ask is None or cost is None or bid > ask:
        return None
    comparison = {
        'posted_customer_buy_price': ask, 'currency': 'CNY', 'unit': 'g',
        'observed_at': posting.get('observed_at'), 'posting_ref': reference.get('source_ref'),
        'cost_ref': facts['cost'].get('source_ref'), 'extra_fees': 'unknown',
        'pre_fee_relation': 'below' if Decimal(str(ask)) < Decimal(str(cost)) else 'at_or_above',
    }
    return comparison if _bank_entry_cost_consistent(facts, comparison, reference) else None


def _bank_entry_cost_consistent(facts, comparison, reference):
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
    from openinvest.utils.market_observation import utc_time

    quantity, cost = facts.get('quantity') or {}, facts.get('cost') or {}
    ask = _number(comparison.get('posted_customer_buy_price'), positive=True)
    book = _number(cost.get('value'), positive=True)
    return bool(
        facts.get('symbol') == _BANK_GOLD_SYMBOL and facts.get('ledger_domain') in ('client_reported', 'broker_live')
        and quantity.get('status') == cost.get('status') == 'qualified' and quantity.get('unit') == cost.get('unit') == 'g'
        and _number(quantity.get('value'), positive=True) is not None and ask is not None and book is not None
        and comparison.get('cost_ref') and comparison['cost_ref'] == cost.get('source_ref')
        and comparison.get('currency') == cost.get('currency') == reference.get('currency') == 'CNY'
        and comparison.get('unit') == reference.get('unit') == 'g'
        and reference.get('status') == 'qualified' and reference.get('freshness') == 'observed_quote'
        and reference.get('is_fresh') is True and reference.get('price_basis') == 'native_bank_bid_ask_midpoint'
        and reference.get('scope') == 'market_snapshot_not_position_quote'
        and comparison.get('posting_ref') and comparison['posting_ref'] == reference.get('source_ref')
        and utc_time(comparison.get('observed_at')) is not None and comparison['observed_at'] == reference.get('asof')
        and comparison.get('extra_fees') == 'unknown'
        and comparison.get('pre_fee_relation') == ('below' if Decimal(str(ask)) < Decimal(str(book)) else 'at_or_above')
    )


def qualified_bank_entry_cost(facts, reference):
    comparison = facts.get('bank_entry_cost')
    return (isinstance(comparison, dict) and comparison.get('pre_fee_relation') == 'below'
            and _bank_entry_cost_consistent(facts, comparison, reference))


def bank_cost_balances_confirmed(grade):
    actual = {'client_recorded', 'client_observed_balance', 'broker_recorded'}
    return (all(grade.get(field) in actual for field in ('current_quantity', 'cost_basis'))
            and (grade.get('valuation_unit_mapping') or {}).get('qualified') is True)


def _account_fact(value=None, source_ref=None, **dimensions):
    return {'value': value, 'source_ref': source_ref,
            'status': 'unknown' if value is None else 'verified_zero' if value == 0 else 'qualified',
            **dimensions}


def account_fact_at(fact, analysis_as_of):
    """A snapshot's unknown timestamp does not override an explicit future timestamp."""
    from openinvest.utils.portfolio_summary import unavailable_at_cutoff
    if fact and any(unavailable_at_cutoff(fact.get(key), analysis_as_of) for key in ('visible_at', 'as_of', 'asof')):
        value_key = 'price' if 'price' in fact else 'value'
        return {value_key: None, 'status': 'unknown', 'source_ref': None, 'reason': 'unavailable_at_analysis_cutoff',
                **{key: fact[key] for key in ('product', 'currency', 'unit', 'visible_at', 'as_of', 'asof') if key in fact}}
    return fact


def position_inputs_at(position, analysis_as_of):
    """Project field eligibility after checking the sealed original's position_ref."""
    from openinvest.utils.portfolio_summary import unavailable_at_cutoff
    if not position or analysis_as_of is None:
        return position
    view = dict(position)
    for field in ('quantity', 'cost', 'quote', 'valuation', 'future_cash_need', 'loss_budget'):
        if field in position:
            view[field] = account_fact_at(position[field], analysis_as_of)
    if 'cash' in position:
        view['cash'] = {ccy: account_fact_at(fact, analysis_as_of) for ccy, fact in position['cash'].items()}
    if (view.get('valuation') or {}).get('granularity') == 'quantity_times_native_mark' and any(
            (view.get(k) or {}).get('reason') == 'unavailable_at_analysis_cutoff' for k in ('quantity', 'quote')):
        view['valuation'] = _account_fact(reason='unavailable_at_analysis_cutoff')
    comparison = view.get('bank_entry_cost')
    if comparison and (unavailable_at_cutoff(comparison.get('observed_at'), analysis_as_of) or any(
            (view.get(k) or {}).get('reason') == 'unavailable_at_analysis_cutoff' for k in ('quantity', 'cost'))):
        del view['bank_entry_cost']
    return view


def _declared_constraint(field, constraints, visible_at):
    from openinvest.core.schemas import DeclaredAccountConstraint
    from pydantic import ValidationError

    record = constraints.get(field)
    if record is None:
        return _account_fact()
    try:
        declared = DeclaredAccountConstraint.model_validate(record)
    except ValidationError:
        return _account_fact(reason=f'invalid_user_declaration:{field}')
    ref = f'user.md:{field}:' + digest({'declaration': declared.model_dump(exclude_none=True), 'visible_at': visible_at})
    fact = _account_fact(declared.value, ref, currency=declared.currency, unit=declared.currency,
                         scope=declared.scope, visible_at=visible_at, granularity='user_declaration')
    if declared.status == 'explicitly_absent':
        fact['status'] = declared.status
    return fact


def _account_valuation(quantity, quote, grade, product, visible_at):
    observation = (grade.get('balance_observations') or {}).get('current_value') or {}
    if (grade.get('current_value') == 'client_observed_balance'
            and observation.get('status') == 'client_reported_balance_confirmed'
            and observation.get('temporal_status') == 'current'):
        reported = observation['reported']
        return _account_fact(reported['value'], 'account_observation:' + observation['observation_id'] + ':current_value',
                             currency=reported['currency'], unit=reported['currency'], product=product,
                             as_of=observation['as_of'], visible_at=observation.get('observed_at'),
                             granularity='account_observation')
    if (quantity['value'] is not None and quote['status'] == 'qualified'
            and quantity['unit'] == quote['unit']):
        parents = [quantity['source_ref'], quote['source_ref']]
        value = quantity['value'] * quote['price']
        if math.isfinite(value):
            from openinvest.utils.market_observation import utc_time
            times = (utc_time(visible_at), utc_time(quote['visible_at']))
            return _account_fact(value, 'marked_position:' + digest(parents),
                                 source_refs=parents, product=product, currency=quote['currency'], unit=quote['currency'],
                                 as_of=quote['asof'], visible_at=max(times).isoformat() if all(times) else None,
                                 granularity='quantity_times_native_mark')
    return _account_fact(product=product)


def build_position_facts(symbol, *, holding=None, ledger_evidence=None, frame=None, current_price=None,
                         cash=None, cash_currency=None, user_constraints=None, ledger_visible_at=None,
                         user_visible_at=None, analysis_as_of=None):
    """Build one content-addressed snapshot; unknown values are never zero-filled."""
    from openinvest.services.symbol_map import canonical_symbol
    from openinvest.services.ledger_evidence import valuation_unit_mapping
    from openinvest.utils.quotes import _fx_contract
    from openinvest.utils.portfolio_summary import unavailable_at_cutoff, balance_field_qualified, holding_source_grade, source_status_readable
    symbol = str(symbol)
    holding = dict(holding) if isinstance(holding, Mapping) else None
    evidence = ledger_evidence if isinstance(ledger_evidence, Mapping) else {}
    readable = source_status_readable(evidence) and not unavailable_at_cutoff(ledger_visible_at, analysis_as_of)
    fingerprint = evidence.get('content_sha256')
    bound = readable and isinstance(fingerprint, str) and re.fullmatch(r'[a-f0-9]{64}', fingerprint)
    grade = holding_source_grade(evidence, symbol, cutoff=analysis_as_of) if readable else {}
    mapping = grade.get('valuation_unit_mapping') or {}
    if holding and canonical_symbol(holding.get('symbol') or '') != canonical_symbol(symbol):
        holding = None
    product = (holding or {}).get('native_instrument') or symbol
    quantity = _account_fact(unit=None, product=product)
    cost = {'value': None, 'currency': None, 'unit': None, 'status': 'unknown', 'source_ref': None}
    if (holding and bound and not holding.get('is_tracking_only')
            and isinstance(mapping, Mapping) and mapping.get('qualified') is True
            and valuation_unit_mapping(holding)[0]):
        unit = _unit(holding.get('unit_label'))
        pair = _fx_contract(symbol)
        if (unit not in {'share', 'g', 'oz'} and not (pair and unit == pair[0])
                and not (unit and symbol.upper().startswith(unit + '-'))):
            unit = None
        value = _number(holding.get('units'))
        if unit is not None and value is not None and balance_field_qualified(grade, 'current_quantity'):
            quantity = _account_fact(value, f'ledger:{fingerprint}:holdings:{symbol}:current_quantity',
                                     unit=unit, product=product, visible_at=ledger_visible_at,
                                     granularity='ledger_snapshot')
            if grade.get('current_quantity') == 'client_observed_balance':
                observation = grade['balance_observations']['current_quantity']
                quantity.update(as_of=observation['as_of'], visible_at=observation.get('observed_at'),
                                observation_ref='account_observation:' + observation['observation_id'] + ':current_quantity')
        value = _number(holding.get('avg_cost'))
        currency = _currency(holding.get('cost_currency'))
        if unit is not None and currency is not None and value is not None and balance_field_qualified(grade, 'cost_basis'):
            cost = {'value': value, 'currency': currency, 'unit': unit, 'status': 'qualified', 'visible_at': ledger_visible_at,
                    'source_ref': f'ledger:{fingerprint}:holdings:{symbol}:cost_basis'}
    quote = _native_quote(symbol, frame, current_price, holding)
    balances = {}
    cash = cash or {}
    for ccy in sorted(set(cash) | ({cash_currency} if cash_currency else set())):
        value = cash.get(ccy)
        if not (bound and evidence.get('allocation_cash_eligible') is True and _currency(ccy) and number(value)):
            value = None
        balances[ccy] = _account_fact(value, f'ledger:{fingerprint}:cash:{ccy}' if value is not None else None,
                                      currency=ccy, unit=ccy, visible_at=ledger_visible_at, granularity='ledger_snapshot')
    snapshot = {'schema': SCHEMA, 'symbol': symbol,
                'ledger_domain': (evidence.get('ledger_domain') or 'unknown') if readable else 'unknown',
                'quantity': quantity, 'quote': quote, 'cost': cost, 'cash': balances,
                'valuation': _account_valuation(quantity, quote, grade if bound else {}, product, quantity.get('visible_at')),
                **{field: _declared_constraint(field, user_constraints or {}, user_visible_at)
                   for field in ('future_cash_need', 'loss_budget')}}
    attrs = getattr(frame, 'attrs', {})
    comparison = (bank_entry_cost_from_posting(snapshot, attrs.get('native_bank_quote'),
                                                attrs.get('native_bank_market_reference') or {})
                  if bank_cost_balances_confirmed(grade) else None)
    if comparison is not None:
        snapshot['bank_entry_cost'] = comparison
    snapshot = position_inputs_at(snapshot, analysis_as_of)
    return {**snapshot, 'position_ref': digest(snapshot)}


def build_market_reference(symbol, *, frame=None, current_price=None, as_of=None):
    """Describe a supplied native market snapshot, independently of a wallet.

    A completed close is a dated reference, not a fresh executable quotation.
    No holdings, costs, account currency, source grants or network IO enter this
    snapshot. It is deliberately outside the position content-address.
    """
    from openinvest.services.symbol_map import canonical_symbol
    from openinvest.utils.market_observation import frame_observation, observation_now, utc_time
    from openinvest.utils.quotes import _native_contract, _fx_contract
    unknown = {'price': None, 'currency': None, 'unit': None, 'asof': None,
               'status': 'unknown', 'source_ref': None,
               'scope': 'market_snapshot_not_position_quote', 'price_basis': None,
               'freshness': 'unknown', 'market_state': 'unknown', 'is_fresh': False}
    symbol = str(symbol)
    if frame is None or frame.empty or 'Close' not in frame:
        return unknown
    price = _number(frame['Close'].iloc[-1], positive=True)
    if price is None or _number(current_price, positive=True) != price:
        return unknown
    source = frame_observation(frame)
    if (source.get('contract') != 'openinvest.market_observation.v1'
            or not isinstance(source.get('fetch_status'), str) or source['fetch_status'] not in {'ok', 'cached'}
            or source.get('latest_price_observed') is not True
            or source.get('history_basis_qualified') is not True
            or not isinstance(source.get('price_basis'), str) or source['price_basis'] not in {'adjusted_close', 'raw_close', 'fx_rate'}
            or not source.get('symbol') or canonical_symbol(source['symbol']) != canonical_symbol(symbol)):
        return unknown
    try:
        import pandas as pd
        if not source.get('bar_asof') or pd.Timestamp(source['bar_asof']) != pd.Timestamp(frame.index[-1]):
            return unknown
    except (TypeError, ValueError):
        return unknown
    contract = _native_contract(source, symbol)
    fx = _fx_contract(symbol)
    if fx is not None:
        base, currency = fx
        if _currency(source.get('currency')) != currency:
            return unknown
        if any(source.get(key) and canonical_symbol(source[key]) != canonical_symbol(symbol)
               for key in ('symbol', 'provider_symbol')):
            return unknown
        contract = (currency, base, {base})
    if contract is None:
        return unknown
    currency, unit, _ = contract
    unit = _unit(unit)
    if _currency(currency) is None or unit is None:
        return unknown
    now = utc_time(observation_now() if as_of is None else as_of)
    received = utc_time(source.get('received_at'))
    if now is None or received is None or received > now:
        return unknown
    state = source.get('market_state')
    state = state if isinstance(state, str) and state in {'open', 'closed', 'unknown'} else 'unknown'
    fresh = source.get('quote_fresh') is True and state == 'open'
    stamp = utc_time(source.get('quote_asof')) if fresh else None
    if not fresh:
        label = frame.index[-1].date().isoformat()
        dates = source.get('completed_session_dates')
        ends = source.get('completion_ends')
        if (source.get('interval') != '1d' or source.get('latest_bar_completed') is not True
                or source.get('session_date') != label or not isinstance(dates, list) or label not in dates
                or not isinstance(ends, Mapping)):
            return unknown
        stamp = utc_time(ends.get(label))
    if stamp is None or not stamp <= received:
        return unknown
    from openinvest.calc.timeframe_analysis import display_market_price
    literal=display_market_price(price)
    try:
        reference = 'market_reference:' + digest({'symbol': symbol, 'price': price,
            'display_price_literal':literal,
            'currency': currency, 'unit': unit, 'asof': stamp.isoformat(),
            'scope': unknown['scope'], 'bar': str(frame.index[-1]), 'source_observation': source})
    except (TypeError, ValueError):
        return unknown
    return {**unknown, 'product': symbol, 'available_at': received.isoformat(),
            'price': price, 'display_price_literal':literal, 'currency': currency, 'unit': unit,
            'asof': stamp.isoformat(), 'status': 'qualified', 'source_ref': reference,
            'price_basis': source['price_basis'], 'is_fresh': fresh,
            'freshness': 'observed_quote' if fresh else 'completed_session_reference',
            'market_state': state}


def market_reference_context(reference):
    """Keep a dated market-price reference separate from position money."""
    import json
    if isinstance(reference, Mapping) and reference.get('price_basis') == 'native_bank_bid_ask_midpoint':
        description = ('This is the midpoint of published bid and ask prices for this bank product at the stated time. '
                       'Use the separate posted customer buy price for an entry comparison. A personal valuation, fill, '
                       'cash allocation and order size require separate account evidence.')
    else:
        description = ('This is only an asof market snapshot, not a position/bank quotation, PnL, '
                       'loss budget or trade permission. is_fresh=false never means a current executable price; '
                       'retain the stated asof when describing a completed-session reference. '
                       'Do not infer wallet quantity, cost, currency conversion or realized loss from this price.')
    return ('=== TYPED MARKET REFERENCE ===\n' + json.dumps(reference, ensure_ascii=False, sort_keys=True)
            + '\n' + description)


def position_scenario_context(facts, market_reference):
    """Explain the two price units when COMEX is a proxy for a gram-denominated holding."""
    quantity = (facts or {}).get('quantity') or {}
    market = market_reference or {}
    if ((facts or {}).get('symbol') != 'GC=F' or quantity.get('status') != 'qualified'
            or quantity.get('unit') != 'g' or not quantity.get('source_ref')
            or _number(quantity.get('value'), positive=True) is None
            or market.get('status') != 'qualified' or market.get('scope') != 'market_snapshot_not_position_quote'
            or (market.get('currency'), market.get('unit')) != ('USD', 'oz')):
        return ''
    return (
        '\n\n=== GOLD HOLDER SCENARIO UNITS ===\n'
        'COMEX USD/oz levels are market evidence only. Keep futures targets in the market assessment. '
        'For a position-bound no_trade scenario, use currency="CNY" and unit="g" for target_price. '
        'Use a qualified source for this holding or state a verifiable CNY/g price assumption in reason '
        '(for example, a hypothetical mark at the recorded unit cost). Identify the supplied facts behind that assumption. '
        "A futures/FX estimate or another bank's quote cannot establish this holding's bid, ask, current mark, or execution. "
        'An account price or PnL without evidence remains unknown. Leave all amount calculations to the backend. '
        'If no supportable CNY/g assumption is available, return scenario_analysis=[] (SCENARIO_ANALYSIS_JSON: [] in text). '
        'Choose the direction using the qualified evidence; omitting a financial scenario does not require HOLD. '
        'An assumption confers no trading permission.'
    )


def position_facts_context(facts):
    """Render sealed facts and computed baselines without granting authority."""
    import json
    from openinvest.calc.position_scenarios import no_trade_price_scenario,number
    quote=facts.get('quote') or {};cost=facts.get('cost') or {}
    baselines=[]
    if quote.get('currency') and quote.get('unit'):
        for name,value in [('current_mark',quote.get('price') if quote.get('status')=='qualified' else None),('cost_reference',cost.get('value') if cost.get('status')=='qualified' and cost.get('currency')==quote.get('currency') and cost.get('unit')==quote.get('unit') else None)]:
            if number(value) and value>=0:
                result=no_trade_price_scenario(facts,value,quote['currency'],quote['unit'])
                baselines.append({'reference':name,**result})
    unverified_mark = (
        'The current account mark and unrealized PnL are unknown. A last posted public bid or midpoint only '
        'supports a conditional estimate at that price. Do not assert an existing gain or loss.'
        if quote.get('status') != 'qualified' else ''
    )
    bank_entry = (
        '\nThe bank_entry_cost fields compare the posted customer buy price with this product’s qualified book cost. '
        'An addition lowers the recorded average only if the actual all-in entry cost per gram, including any '
        'separate charges, is below that book cost. The comparison cannot establish future profit or order size.'
        if facts.get('bank_entry_cost') else ''
    )
    return ('=== TYPED POSITION FACTS ===\n' + json.dumps(facts, ensure_ascii=False, sort_keys=True)
            + '\nThese fields describe the supplied ledger and explicit user declarations. '
              'Cash covers only the named currencies. Each user declaration applies only within its stated scope. '
              'verified_zero is a recorded zero; explicitly_absent records a declaration of absence. '
              'An absent budget supplies no tolerance amount. Require the corresponding account source_ref '
              'for claims about balances, future cash needs or loss budgets. Market liquidity, cash and '
              'hypothetical stress losses cannot establish personal cash needs or ability to absorb losses. '
              'Unknown values are unknown, not zero. Do not substitute a realized-PnL delta for a change '
              'in current market value; a no-trade assumption does not eliminate mark-to-market loss.'
            + ('\n' + unverified_mark if unverified_mark else '')
            + bank_entry
            + '\nBACKEND_FINANCIAL_BASELINES_JSON: '+json.dumps(baselines,ensure_ascii=False,sort_keys=True))
