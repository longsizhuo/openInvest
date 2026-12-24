"""Read-only, single-currency, long-only sizing of a locally resolved advice view."""
from __future__ import annotations

from datetime import datetime
from fractions import Fraction


def _amount(value, field):
    """Decimal JSON numbers or an exact internally computed account balance."""
    if value is None:
        return None
    if isinstance(value, Fraction) and value >= 0:
        return value
    if type(value) not in (int, float) or value < 0:
        raise ValueError(f'{field} must be a nonnegative finite number')
    return Fraction(str(value))


def preview_constrained_plan(view: dict, account_snapshot: dict, user_policy: dict) -> dict:
    """Preview a whole universe once. All money, including the budget, is in currency.

    Snapshot: observed_at is the time the complete snapshot first became available
    locally. Qualification flags apply at the view's as_of. Equity includes cash
    and unmanaged holdings. available_cash excludes
    unsettled/frozen funds. positions maps symbols to qualified native price and
    currency, history_price_basis/history_basis_qualified, units, sellable_units
    and lot_size. Use None for an unqualified amount, explicit zero for no holding.
    fee_rate is the snapshot's proportional transaction cost (0 for fee-free).
    Alternatively fee_rates maps symbols to explicit buy/sell all-in proportions.
    Per-symbol trade_amount_caps include buy fees; risk_value_caps bound notional.

    Policy: cash_floor, remaining_loss_budget for *additional* exposure, and
    stress_loss_fraction for the common downside scenario. prohibited_buys and
    prohibited_sells are explicit symbol lists. execution_authorized is the local
    authority for the proposed trades. The stress estimate covers new buy notional
    times the scenario drop, plus buy fees. It is neither volatility nor a forecast.
    Feasible weights use equity after fees. execution_permitted is true only if at
    least one nonzero row has local permission. Planning never writes or places orders.
    """
    if view['use'] != 'advice':
        raise ValueError('sizing requires an advice research view')
    available = view['status'] == 'available'
    targets = {symbol: asset['target_weight'] for symbol, asset in view['assets'].items()
               if available and 'target_weight' in asset}
    result = {'currency': account_snapshot.get('currency'), 'raw_market_proposal': targets,
              'decision_status': 'NO_PROPOSAL' if available else 'RESEARCH_UNAVAILABLE',
              'data_status': 'not_assessed', 'constraints': [], 'rows': {},
              'allocatable_amount': 0.0, 'estimated_incremental_stress_loss': None,
              'execution_permitted': False}
    if not available:
        result['constraints'].append(view['reason'])
    if not targets:
        return result

    observed_at = account_snapshot.get('observed_at')
    if observed_at is None:
        result['constraints'].append('account_snapshot_observation_time_unknown')
    else:
        observed = datetime.fromisoformat(observed_at)
        if observed.tzinfo is None:
            raise ValueError('account_snapshot.observed_at requires an explicit timezone')
        if observed > datetime.fromisoformat(view['as_of']):
            result['constraints'].append('account_snapshot_not_yet_available')
    if result['constraints']:
        result.update(decision_status='REVIEW_REQUIRED', data_status='account_unverified')
        return result

    positions = account_snapshot['positions']
    prices = {}
    for symbol in sorted(targets):
        position = positions.get(symbol, {})
        prices[symbol] = _amount(position.get('price'), 'price')
        if position.get('quote_qualified') is not True or not prices[symbol]:
            result['constraints'].append(f'{symbol}:native_quote_unverified')
        if (position.get('history_basis_qualified') is not True
                or position.get('history_price_basis') != view['price_basis']):
            result['constraints'].append(f'{symbol}:history_price_basis_unqualified')
        if position.get('currency') != view['currency']:
            result['constraints'].append(f'{symbol}:quote_currency_mismatch')
    if result['constraints']:
        result.update(decision_status='DATA_UNTRUSTED', data_status='UNCLEAR')
        return result

    equity = _amount(account_snapshot.get('equity'), 'equity')
    rate = _amount(account_snapshot.get('fee_rate'), 'fee_rate')
    schedules = account_snapshot.get('fee_rates')
    if not equity:
        result['constraints'].append('equity_unverified_or_zero')
    if rate is None and schedules is None:
        result['constraints'].append('fee_rate_unknown')
    if account_snapshot.get('currency') != view['currency']:
        result['constraints'].append('account_currency_mismatch')
    if result['constraints']:
        result.update(decision_status='REVIEW_REQUIRED', data_status='account_unverified')
        return result
    if rate is not None and rate >= 1:
        raise ValueError('fee_rate must be less than one')
    cash_eligible = account_snapshot.get('allocation_cash_eligible') is True
    cash = _amount(account_snapshot.get('available_cash'), 'available_cash')
    reserve = _amount(user_policy.get('cash_floor'), 'cash_floor')
    budget = _amount(user_policy.get('remaining_loss_budget'), 'remaining_loss_budget')
    stress = _amount(user_policy.get('stress_loss_fraction'), 'stress_loss_fraction')
    if stress is not None and not 0 < stress <= 1:
        raise ValueError('stress_loss_fraction must be in (0, 1]')

    prohibited = {}
    for action, key in [('BUY', 'prohibited_buys'), ('SELL', 'prohibited_sells')]:
        symbols = user_policy[key]
        if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
            raise ValueError(f'{key} must be a list of symbols')
        prohibited[action] = set(symbols)

    rows = result['rows']
    buy_needs = {}
    sell_values = {}
    values_after = {}
    lots = {}
    rates = {}
    review = False
    for symbol, weight in sorted(targets.items()):
        position = positions[symbol]
        units = _amount(position.get('units'), 'units')
        price = prices[symbol]
        row = rows[symbol] = {'market_action': None, 'units': 0.0, 'amount': 0.0,
                              'feasible_weight': None, 'constraints': [], 'execution_permitted': False}
        if units is None:
            row['constraints'].append('holding_quantity_unverified')
            review = True
            continue
        current = values_after[symbol] = units * price
        gap = Fraction(str(weight)) * equity - current
        action = row['market_action'] = 'BUY' if gap > 0 else 'SELL' if gap < 0 else 'HOLD'
        if action == 'HOLD':
            continue
        reasons = row['constraints']
        if symbol in prohibited[action]:
            reasons.append(f'{action.lower()}_prohibited')
            continue
        rates[symbol] = (rate if schedules is None else
                         _amount(schedules.get(symbol, {}).get(action.lower()), 'fee_rate'))
        if rates[symbol] is None:
            reasons.append('fee_rate_unknown')
            review = True
            continue
        if rates[symbol] >= 1:
            raise ValueError('fee_rate must be less than one')
        cap = _amount(user_policy.get('trade_amount_caps', {}).get(symbol), 'trade_amount_caps')
        if cap is not None and action == 'BUY':
            cap /= 1 + rates[symbol]
        if cap is not None and abs(gap) > cap:
            gap = cap if action == 'BUY' else -cap
            reasons.append('committee_amount_limit')
        risk_cap = _amount(user_policy.get('risk_value_caps', {}).get(symbol), 'risk_value_caps')
        if risk_cap is not None and abs(gap) > risk_cap:
            gap = risk_cap if action == 'BUY' else -risk_cap
            reasons.append('risk_budget_limit')
        lots[symbol] = _amount(position.get('lot_size'), 'lot_size')
        if not lots[symbol]:
            reasons.append('lot_size_unverified')
            review = True
            continue
        if action == 'SELL':
            sellable = _amount(position.get('sellable_units'), 'sellable_units')
            if sellable is None or sellable > units:
                reasons.append('sellable_quantity_unverified')
                review = True
                continue
            sell_values[symbol] = min(-gap, sellable * price)
            if sell_values[symbol] < -gap:
                reasons.append('sellable_quantity_limit')
        else:
            if not cash_eligible or cash is None:
                reasons.append('allocation_cash_unverified')
            if reserve is None:
                reasons.append('cash_floor_unknown')
            if budget is None or stress is None:
                reasons.append('loss_budget_or_stress_unknown')
            if not cash_eligible or cash is None or reserve is None or budget is None or stress is None:
                review = True
            else:
                buy_needs[symbol] = gap

    known_value = sum(values_after.values()) + (cash if cash_eligible and cash is not None else 0)
    if known_value > equity:
        result.update(decision_status='REVIEW_REQUIRED', data_status='account_unverified')
        result['constraints'].append('balances_exceed_account_equity')
        return result

    # One proportion for all eligible buys. Unexecuted sales cannot fund them.
    requested = sum(buy_needs.values())
    buy_scale = 1
    if requested:
        buy_fees = sum(gap * rates[symbol] for symbol, gap in buy_needs.items())
        cash_scale = max(cash - reserve, 0) / (requested + buy_fees)
        risk_scale = budget / (stress * requested + buy_fees)
        buy_scale = min(1, cash_scale, risk_scale)
        for symbol in buy_needs:
            if cash_scale == buy_scale < 1:
                rows[symbol]['constraints'].append('available_cash_limit')
            if risk_scale == buy_scale < 1:
                rows[symbol]['constraints'].append('loss_budget_limit')

    planned = {**sell_values, **{s: gap * buy_scale for s, gap in buy_needs.items()}}
    spent = fees = buy_fees = Fraction(0)
    for symbol, amount in planned.items():
        row = rows[symbol]
        lot, price = lots[symbol], prices[symbol]
        units = (amount // (lot * price)) * lot
        value = units * price
        if value < amount:
            row['constraints'].append('lot_rounding')
        buying = row['market_action'] == 'BUY'
        values_after[symbol] += value if buying else -value
        fees += value * rates[symbol]
        if buying:
            spent += value
            buy_fees += value * rates[symbol]
        row.update(units=float(units), amount=float(value),
                   execution_permitted=bool(units) and user_policy.get('execution_authorized') is True)
    for symbol, value in values_after.items():
        rows[symbol]['feasible_weight'] = float(value / (equity - fees))
    result.update(decision_status='REVIEW_REQUIRED' if review else
                  'CONSTRAINED' if any(row['constraints'] for row in rows.values()) else 'READY',
                  data_status='account_unverified' if review else 'qualified',
                  allocatable_amount=float(spent),
                  estimated_incremental_stress_loss=float(spent * stress + buy_fees) if stress is not None else None,
                  execution_permitted=any(row['execution_permitted'] for row in rows.values()))
    return result
